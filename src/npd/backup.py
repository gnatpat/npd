"""`npd backup <app>`: a consistent copy of an app's declared data, sent to
the app's own restic repository, pruned, and recorded in a status file."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import sys
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from npd import restic, settings
from npd.backup_plan import BackupPlan, check_access, plan_backup
from npd.config import AppConfig
from npd.paths import Paths
from npd.runner import Runner
from npd.secrets import read_env_file

MANIFEST_NAME = "npd-backup-manifest.json"


@dataclass(frozen=True)
class BackupStatus:
    last_run: datetime
    ok: bool
    last_success: datetime | None
    error: str | None


class _Failed(Exception):
    pass


class _AlreadyRunning(Exception):
    pass


def _status_file(app: str, paths: Paths) -> Path:
    return paths.backup_state / f"{app}.json"


def read_status(app: str, paths: Paths) -> BackupStatus | None:
    f = _status_file(app, paths)
    if not f.exists():
        return None
    raw = json.loads(f.read_text())
    return BackupStatus(
        last_run=datetime.fromisoformat(raw["last_run"]),
        ok=raw["ok"],
        last_success=datetime.fromisoformat(raw["last_success"]) if raw["last_success"] else None,
        error=raw["error"],
    )


def write_status(app: str, paths: Paths, *, ok: bool, when: datetime, error: str | None) -> None:
    """Record this run. A failure keeps the previous last success, so a
    string of failed nights still shows how old the newest good backup is."""
    try:
        previous = read_status(app, paths)
    except (ValueError, KeyError, TypeError):
        previous = None  # a damaged status file must not stop the next one being written
    last_success = when if ok else (previous.last_success if previous else None)
    body = json.dumps(
        {
            "last_run": when.isoformat(),
            "ok": ok,
            "last_success": last_success.isoformat() if last_success else None,
            "error": error,
        },
        indent=2,
    )
    f = _status_file(app, paths)
    f.parent.mkdir(parents=True, exist_ok=True)
    # Written aside and renamed, so `npd list` never reads half a file.
    tmp = f.with_name(f"{f.name}.tmp")
    tmp.write_text(body + "\n")
    os.replace(tmp, f)


def _default_ping(url: str) -> None:
    with urllib.request.urlopen(url, timeout=10):
        pass


@contextmanager
def _only_backup_of(app: str, paths: Paths):
    """Two backups of one app at once (the timer and one by hand) would share
    the staging folder, and the second would delete it under the first. Other
    apps, and deploys, are not held up."""
    lock = paths.backup_state / f"{app}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _AlreadyRunning(f"another backup of {app} is already running") from None
        yield


def _copy_sqlite(src: Path, dst: Path) -> None:
    """SQLite's online backup API: a consistent copy of a live database,
    including whatever is still only in its -wal."""
    # mode=rw: never create the file, should it vanish after check_access.
    source = sqlite3.connect(f"{src.as_uri()}?mode=rw", uri=True)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def _stage(app: str, plan: BackupPlan, staging: Path) -> None:
    if staging.exists():
        shutil.rmtree(staging)  # left by a run that was killed
    (staging / "sqlite").mkdir(parents=True, mode=0o700)
    staging.chmod(0o700)
    entries = []
    for i, db in enumerate(plan.sqlite):
        staged = f"sqlite/{i}-{db.name}"
        try:
            _copy_sqlite(db, staging / staged)
        except sqlite3.Error as exc:
            raise _Failed(f"could not copy {db} with SQLite's backup API: {exc}") from None
        entries.append({"staged": staged, "original": str(db)})
    # The snapshot's map from staged copies back to where each database
    # lives, so a restore can put every file at its original path.
    manifest = {
        "version": 1,
        "app": app,
        "paths": [str(p) for p in plan.paths],
        "sqlite": entries,
    }
    (staging / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")


def _print_output(result) -> None:
    if result.stdout.strip():
        print(result.stdout.strip(), flush=True)


def _back_up(config: AppConfig, repo: Path, *, paths: Paths, runner: Runner, ping) -> None:
    app = config.name
    try:
        plan = plan_backup(config.backup, repo=repo, data_dir=paths.data_dir(app))
    except ValueError as exc:
        raise _Failed(str(exc)) from None
    problems = check_access(plan)
    if problems:
        raise _Failed("cannot back up: " + "; ".join(problems))
    try:
        env = restic.restic_env(app, paths)
    except restic.BackupNotSetUp as exc:
        raise _Failed(str(exc)) from None

    staging = paths.backup_state / app / "staging"
    try:
        _stage(app, plan, staging)
        print(f"backing up {app} to {env['RESTIC_REPOSITORY']}", flush=True)
        restic.ensure_repository(env, runner=runner)
        argv = ["backup", "--tag", "npd", str(staging), *(str(p) for p in plan.paths)]
        for path in plan.excluded:
            argv += ["--exclude", str(path)]
        _print_output(restic.run(argv, env, runner=runner))
        keep = [
            arg
            for period, count in settings.BACKUP_KEEP.items()
            for arg in (f"--keep-{period}", str(count))
        ]
        # Grouped by the npd tag, not restic's default of host and paths, so
        # a move to a new server or a change to the declared paths does not
        # leave an older group of snapshots that is never pruned.
        forget = ["forget", "--prune", "--group-by", "tags", *keep]
        _print_output(restic.run(forget, env, runner=runner))
    except restic.ResticFailed as exc:
        raise _Failed(str(exc)) from None
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    template = read_env_file(paths.backup_env).get("NPD_BACKUP_SUCCESS_URL")
    if template:
        url = template.replace("{app}", app)
        try:
            ping(url)
        except (OSError, ValueError) as exc:
            print(
                f"warning: {app} backed up, but the success URL {url} could not be reached: {exc}",
                file=sys.stderr,
                flush=True,
            )


def run_backup(
    config: AppConfig,
    repo: Path,
    *,
    paths: Paths,
    runner: Runner,
    now: Callable[[], datetime],
    ping: Callable[[str], None] = _default_ping,
) -> int:
    app = config.name
    if config.backup is None:
        print(f"{app} has no [backup] in its npd.toml; nothing to back up", flush=True)
        return 0
    try:
        with _only_backup_of(app, paths):
            try:
                _back_up(config, repo, paths=paths, runner=runner, ping=ping)
            except (_Failed, OSError) as exc:
                error = str(exc)
                write_status(app, paths, ok=False, when=now(), error=error)
                print(f"error: backup of {app} failed: {error}", file=sys.stderr, flush=True)
                return 1
            write_status(app, paths, ok=True, when=now(), error=None)
    except _AlreadyRunning as exc:
        # Not recorded: the run that holds the lock writes the status.
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1
    print(f"{app} backed up", flush=True)
    return 0
