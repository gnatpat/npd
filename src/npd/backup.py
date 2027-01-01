"""`npd backup <app>`: a consistent copy of an app's declared data, sent to
the app's own restic repository, pruned, and recorded in a status file."""

from __future__ import annotations

import fcntl
import json
import os
import secrets as stdlib_secrets
import shutil
import sqlite3
import sys
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from npd import restic, settings
from npd.backup_plan import BackupPlan, check_access, plan_backup
from npd.config import AppConfig
from npd.paths import Paths
from npd.runner import Runner
from npd.secrets import read_env_file, write_env_file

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


def _timestamp(raw: str) -> datetime:
    # npd writes UTC with an offset; a hand-edited time without one is read
    # as UTC too, rather than failing every comparison with an aware now.
    when = datetime.fromisoformat(raw)
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def read_status(app: str, paths: Paths) -> BackupStatus | None:
    f = _status_file(app, paths)
    if not f.exists():
        return None
    raw = json.loads(f.read_text())
    return BackupStatus(
        last_run=_timestamp(raw["last_run"]),
        ok=raw["ok"],
        last_success=_timestamp(raw["last_success"]) if raw["last_success"] else None,
        error=raw["error"],
    )


def _age(delta: timedelta) -> str:
    seconds = max(delta.total_seconds(), 0)
    if seconds >= 86400:
        return f"{int(seconds // 86400)}d ago"
    if seconds >= 3600:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 60)}m ago"


def describe_status(status: BackupStatus | None, now: datetime) -> str:
    """The short form for `npd list`: how long ago the last run was, or that
    it failed or never happened."""
    if status is None:
        return "never"
    age = _age(now - status.last_run)
    return age if status.ok else f"FAILED {age}"


def _readable_status(app: str, paths: Paths) -> BackupStatus | None:
    # A damaged status file is "never backed up", not an error: it must not
    # break `npd list` or fail a deploy.
    try:
        return read_status(app, paths)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def status_text(app: str, paths: Paths, now: datetime) -> str:
    return describe_status(_readable_status(app, paths), now)


def health(config: AppConfig, paths: Paths, now: datetime) -> str | None:
    """A warning when this app's backups are not working, else None. Only
    ever advice: backup health never blocks a deploy."""
    if config.backup is None:
        return None
    app = config.name
    status = _readable_status(app, paths)
    if status is None or status.last_success is None:
        if status is not None and not status.ok:
            return f"{app}: backups are failing ({status.error}); run `npd backup {app}` to see why"
        return f"{app}: has never been backed up; run `npd backup {app}`"
    if not status.ok:
        return (
            f"{app}: the last backup failed ({status.error}); "
            f"run `npd backup {app}` to see why"
        )
    if now - status.last_success > settings.BACKUP_WARN_AFTER:
        return (
            f"{app}: the last successful backup was {_age(now - status.last_success)}; "
            f"run `npd backup {app}`"
        )
    return None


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


def last_success(app: str, paths: Paths) -> datetime | None:
    status = _readable_status(app, paths)
    return status.last_success if status else None


def forget_status(app: str, paths: Paths) -> None:
    """For an app that is gone for good. Its backups are not touched."""
    _status_file(app, paths).unlink(missing_ok=True)
    (paths.backup_state / f"{app}.lock").unlink(missing_ok=True)
    shutil.rmtree(paths.backup_state / app, ignore_errors=True)


def nothing_to_save(config: AppConfig, repo: Path, paths: Paths) -> bool:
    """Whether everything [backup] names is missing or an empty folder, as
    after a first install that failed."""
    try:
        plan = plan_backup(config.backup, repo=repo, data_dir=paths.data_dir(config.name))
        return not any(
            any(p.iterdir()) if p.is_dir() else os.path.lexists(p) for p in (*plan.paths, *plan.sqlite)
        )
    except (ValueError, OSError):
        return False  # the backup itself says what is wrong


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
        except Exception as exc:  # any failure to ping is only a warning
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


def _mask(value: str) -> str:
    return "****" + value[-4:] if len(value) > 4 else "****"


def setup(
    *,
    paths: Paths,
    prompt: Callable[..., str],
    which: Callable[[str], str | None] = shutil.which,
) -> int:
    """Fill in the backup env file. It is a plain KEY=VALUE file the owner may
    just as well edit or copy between servers by hand; this is a helper.

    `prompt(key, text, secret_input=...)` hides what is typed only for the
    secrets, so a long repository URL can be checked as it is entered."""
    if which("restic") is None:
        print(
            "error: restic is not installed; run `sudo apt install restic` and try again",
            file=sys.stderr,
            flush=True,
        )
        return 1
    current = read_env_file(paths.backup_env)
    values = dict(current)

    def ask(key: str, label: str, *, secret: bool, extra: str = "") -> str:
        old = current.get(key)
        shown = f" [current: {_mask(old) if secret else old}, empty keeps it]" if old else ""
        return prompt(key, f"{label}{shown}{extra}", secret_input=secret).strip()

    def keep_or_set(key: str, answer: str) -> None:
        if answer:
            values[key] = answer
        elif key not in values:
            raise ValueError(f"{key} is required; backups cannot run without it")

    keep_or_set(
        "NPD_BACKUP_REPOSITORY",
        ask(
            "NPD_BACKUP_REPOSITORY",
            "restic repository prefix, each app gets its own folder under it, "
            "e.g. s3:https://s3.eu-central-003.backblazeb2.com/bucket",
            secret=False,
        ),
    )
    keep_or_set("AWS_ACCESS_KEY_ID", ask("AWS_ACCESS_KEY_ID", "storage access key id", secret=True))
    keep_or_set(
        "AWS_SECRET_ACCESS_KEY",
        ask("AWS_SECRET_ACCESS_KEY", "storage secret access key", secret=True),
    )

    generate = (
        "type `generate` to make one"
        if "RESTIC_PASSWORD" not in current
        else "`generate` would replace it, and backups made with the old one would be unreadable"
    )
    password = ask(
        "RESTIC_PASSWORD", "password that encrypts the backups", secret=True, extra=f"; {generate}"
    )
    if password == "generate":
        password = stdlib_secrets.token_urlsafe(32)
        print(
            f"generated backup password: {password}\n"
            "Save it in your password manager now. Without it the backups cannot be read.",
            flush=True,
        )
    keep_or_set("RESTIC_PASSWORD", password)

    while True:
        url = ask(
            "NPD_BACKUP_SUCCESS_URL",
            "optional URL to ping after each successful backup; {app} is replaced by "
            "the app name; `-` clears it",
            secret=False,
        )
        if not url:
            break
        if url == "-":
            values.pop("NPD_BACKUP_SUCCESS_URL", None)
            break
        if "{app}" not in url:
            print(
                "error: the success URL must contain {app}, so each app pings its own "
                "check; a shared URL would hide an app that stopped backing up",
                file=sys.stderr,
                flush=True,
            )
            continue
        values["NPD_BACKUP_SUCCESS_URL"] = url
        break

    write_env_file(paths.backup_env, values)
    print(f"wrote {paths.backup_env}", flush=True)
    return 0
