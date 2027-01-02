"""`npd backup <app>`: a consistent copy of an app's declared data, sent to the
app's own restic repository, pruned, and recorded in a status file.

The app's user makes the copy, as npd can't read the data, and npd sends it, as
the app must never see the storage's password."""

import fcntl
import json
import os
import secrets as stdlib_secrets
import shutil
import sys
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from npd import envfile, restic
from npd.asuser import AppDataError, app_data
from npd.config import AppConfig, BackupConfig
from npd.paths import Paths, app_user, expand_data_dir
from npd.server import Server

# Applied with `restic forget --prune` after every backup.
KEEP = {"daily": 7, "weekly": 4, "monthly": 12}


@dataclass(frozen=True)
class BackupStatus:
    last_run: datetime
    ok: bool
    last_success: datetime | None
    error: str | None


class AlreadyRunning(Exception):
    pass


def _status_file(app: str, paths: Paths) -> Path:
    return paths.backup_status / f"{app}.json"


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


def health(config: AppConfig, server: Server, now: datetime) -> str | None:
    """A warning when this app's backups are not working, else None. Only
    ever advice: backup health never blocks a deploy."""
    if config.backup is None:
        return None
    app = config.name
    status = _readable_status(app, server.paths)
    if status is None or status.last_success is None:
        if status is not None and not status.ok:
            return f"{app}: backups are failing ({status.error}); run `npd backup {app}` to see why"
        return f"{app}: has never been backed up; run `npd backup {app}`"
    if not status.ok:
        return (
            f"{app}: the last backup failed ({status.error}); "
            f"run `npd backup {app}` to see why"
        )
    if now - status.last_success > server.settings.backup_warn_after:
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
    (paths.backup_status / f"{app}.lock").unlink(missing_ok=True)


def places(backup: BackupConfig) -> dict[str, list[str]]:
    """What [backup] names, relative to the data folder. config.py has checked that
    it all starts with $NPD_DATA_DIR."""
    return {
        key: [
            str(PurePosixPath(expand_data_dir(value, PurePosixPath("@"))).relative_to("@"))
            for value in values
        ]
        for key, values in (("paths", backup.paths), ("sqlite", backup.sqlite))
    }


def describe(config: AppConfig, server: Server) -> dict:
    """What [backup] covers, as appdata.describe has it."""
    assert config.backup is not None
    request = {"data": str(server.paths.data_dir(config.name)), **places(config.backup)}
    return app_data(app_user(config.name), "describe", request, runner=server.runner)


def nothing_to_save(config: AppConfig, server: Server) -> bool:
    """Whether everything [backup] names is missing or empty, as after a first
    deploy that failed."""
    try:
        return not describe(config, server)["files"]
    except AppDataError:
        return False  # the backup itself says what is wrong


def not_set_up(app: str, paths: Paths) -> str | None:
    """Why there are no backups on this server, or None if there are."""
    try:
        restic.restic_env(app, paths)
    except restic.BackupNotSetUp as exc:
        return str(exc)
    return None


def _default_ping(url: str) -> None:
    with urllib.request.urlopen(url, timeout=10):
        pass


@contextmanager
def only_backup_of(app: str, paths: Paths):
    """Two backups of one app at once (the timer and one by hand) would share
    the staging folder, and the second would delete it under the first. Other
    apps, and deploys, are not held up."""
    lock = paths.backup_status / f"{app}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another backup of {app} is already running") from None
        yield


def _back_up(config: AppConfig, server: Server, ping) -> None:
    app, paths, runner = config.name, server.paths, server.runner
    assert config.backup is not None
    env = restic.restic_env(app, paths)
    copy = paths.work_dir(app) / "backup"
    user = app_user(app)
    request = {"app": app, "data": str(paths.data_dir(app)), "to": str(copy), **places(config.backup)}
    try:
        app_data(user, "stage", request, runner=runner)
        print(f"backing up {app} to {env['RESTIC_REPOSITORY']}", flush=True)
        restic.ensure_repository(env, runner=runner)
        _print_output(restic.run(["backup", "--tag", "npd", str(copy)], env, runner=runner))
        keep = [arg for period, n in KEEP.items() for arg in (f"--keep-{period}", str(n))]
        # Grouped by the npd tag, not restic's default of host and paths, so a move
        # to a new server doesn't leave an older group that is never pruned.
        forget = ["forget", "--prune", "--group-by", "tags", *keep]
        _print_output(restic.run(forget, env, runner=runner))
    finally:
        app_data(user, "empty", {"folder": str(copy)}, runner=runner)

    template = envfile.read(paths.backup_env).get("NPD_BACKUP_SUCCESS_URL")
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


def _print_output(result) -> None:
    if result.stdout.strip():
        print(result.stdout.strip(), flush=True)


def run_backup(
    config: AppConfig,
    server: Server,
    *,
    now: Callable[[], datetime],
    ping: Callable[[str], None] = _default_ping,
) -> int:
    app, paths = config.name, server.paths
    if config.backup is None:
        print(f"{app} has no [backup] in its npd.toml; nothing to back up", flush=True)
        return 0
    try:
        with only_backup_of(app, paths):
            try:
                _back_up(config, server, ping)
            except (AppDataError, restic.BackupNotSetUp, restic.ResticFailed, OSError) as exc:
                write_status(app, paths, ok=False, when=now(), error=str(exc))
                print(f"error: backup of {app} failed: {exc}", file=sys.stderr, flush=True)
                return 1
            write_status(app, paths, ok=True, when=now(), error=None)
    except AlreadyRunning as exc:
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
    current = envfile.read(paths.backup_env)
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

    envfile.write(paths.backup_env, values)
    print(f"wrote {paths.backup_env}", flush=True)
    return 0
