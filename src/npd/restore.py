"""`npd restore <app>` and `npd backup list <app>`: putting an app's data back from
its restic repository.

A restore never deletes anything: what it replaces is moved into a dated folder
first. npd fetches the snapshot into the app's own folder under apps/, where the
app's user can read it and not change it, and that user then puts it in place."""

import json
import os
import re
import shutil
import stat
import sys
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable

from npd import releases, restic, systemd
from npd.appdata import MANIFEST, _inside, _summary, _walk
from npd.asuser import AppDataError, app_data
from npd.backup import AlreadyRunning, only_backup_of, places
from npd.config import AppConfig
from npd.paths import app_user
from npd.server import Server

# `latest` or a (short) snapshot id; anything else could reach restic as a flag.
_SNAPSHOT_ID = re.compile(r"latest|[0-9a-f]{1,64}")


class NoTerminal(Exception):
    """Raised by a confirm function that has nobody to ask."""


class RestoreRefused(Exception):
    """The restore can't go ahead. Raised only before anything live changed."""


def _size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{n} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def _snapshot_time(snapshot: dict) -> datetime:
    # restic writes nanoseconds; datetime takes at most microseconds.
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", snapshot["time"]))


def list_backups(app: str, server: Server) -> int:
    try:
        env = restic.restic_env(app, server.paths)
        snaps = restic.snapshots(env, runner=server.runner)
    except (restic.BackupNotSetUp, restic.ResticFailed) as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1
    if not snaps:
        print(f"no backups of {app} yet", flush=True)
    for snap in sorted(snaps, key=_snapshot_time, reverse=True):
        line = f"{snap['short_id']}  {_snapshot_time(snap).astimezone():%Y-%m-%d %H:%M:%S}"
        # Only newer restic releases record a size in the snapshot itself.
        size = (snap.get("summary") or {}).get("total_bytes_processed")
        print(line + (f"  {_size(size)}" if size is not None else ""), flush=True)
    return 0


def hint(config: AppConfig, server: Server) -> str | None:
    """For an app's first deploy on a server: that its data can be brought back,
    when it has backups and no data here. Only advice, so any failure means none."""
    app = config.name
    if config.backup is None or not server.paths.backup_env.exists():
        return None
    try:
        folder = {"folder": str(server.paths.data_dir(app))}
        if app_data(app_user(app), "count", folder, runner=server.runner)["files"]:
            return None
        env = restic.restic_env(app, server.paths)
        newest = max(map(_snapshot_time, restic.snapshots(env, runner=server.runner)), default=None)
    except (AppDataError, restic.BackupNotSetUp, restic.ResticFailed, ValueError, KeyError, OSError):
        return None
    return newest and (
        f"{app} has backups (the newest from {newest.astimezone():%Y-%m-%d %H:%M}) and no data "
        f"on this server; `npd restore {app}` brings it back"
    )


# --- reading a snapshot -----------------------------------------------------


def _open_up(folder: Path) -> None:
    """Let the app's user read what restic made, which has the modes of the copy.
    Everything here is npd's own, and links are left alone."""
    for path, folders, files in os.walk(folder):
        os.chmod(path, 0o755)
        for name in files:
            file = Path(path, name)
            if not file.is_symlink():
                os.chmod(file, stat.S_IMODE(file.stat().st_mode) | 0o644)
        for name in folders:
            if not Path(path, name).is_symlink():
                os.chmod(Path(path, name), 0o755)


def _clear(folder: Path) -> None:
    if folder.exists():
        _open_up(folder)
        shutil.rmtree(folder)


def _find_manifest(root: Path) -> tuple[Path, dict]:
    """Searched for, as the snapshot may be from a server with other folders. The
    outermost, as an app could have a file of that name in its data."""
    found = sorted(
        (f for f in root.rglob(MANIFEST) if f.is_file() and not f.is_symlink()),
        key=lambda f: len(f.parts),
    )
    if not found:
        raise RestoreRefused(f"the snapshot has no {MANIFEST}, so it was not made by `npd backup`")
    try:
        manifest = json.loads(found[0].read_text())
        if manifest["version"] not in (1, 2):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise RestoreRefused(f"the snapshot's {MANIFEST} is not one this npd understands") from None
    return found[0].parent, manifest


def _safe(place: str) -> str:
    path = PurePosixPath(place)
    if path.is_absolute() or ".." in path.parts:
        raise RestoreRefused(f"the snapshot names {place!r}, which is not inside the data folder")
    return str(path)


def _old_place(path: str, app: str) -> str:
    """Where something from a snapshot of an older npd goes. Those hold whole paths,
    such as /home/me/app-data/garden/garden.db, and the data folder is the part of
    one that is named after the app."""
    parts = PurePosixPath(path).parts
    if app not in parts:
        raise RestoreRefused(
            f"the snapshot was made by an older npd and holds {path}, and nothing in that says "
            f"where {app}'s data folder was; get it with restic and put it in place by hand"
        )
    last = len(parts) - parts[::-1].index(app)
    return _safe(str(PurePosixPath(*parts[last:])) if parts[last:] else ".")


def _checked(path: Path, root: Path) -> Path:
    """`path`, if no folder on the way to it is a link. An app can put any link in its
    snapshot, and npd would follow it to files of its own."""
    parent = path.parent
    while parent != root:
        if parent.is_symlink():
            raise RestoreRefused(f"the snapshot has a link at {parent.relative_to(root)}, in the way")
        parent = parent.parent
    return path


def _move_in(source: Path, target: Path, root: Path) -> None:
    """Move something of an older snapshot to its place in the new layout."""
    _checked(source, root), _checked(target, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, target)


def _from_old(staging: Path, manifest: dict, root: Path, app: str) -> tuple[Path, dict]:
    """Lay an older snapshot out as a new one: everything under one data folder."""
    data = root / "converted" / "data"
    data.parent.mkdir()
    paths = sorted({_old_place(p, app): p for p in manifest["paths"]}.items())
    top = [(place, old) for place, old in paths
           if not any(q != place and _inside(Path(place), Path(q)) for q, _ in paths)]  # fmt: skip
    for place, old in top:
        source = root / PurePosixPath(old).relative_to("/")
        if not os.path.lexists(source):
            raise RestoreRefused(f"the snapshot does not contain {old}")
        if place == ".":
            os.rename(_checked(source, root), data)
    if data.is_symlink():
        raise RestoreRefused("the snapshot has a link where the data folder should be")
    data.mkdir(exist_ok=True)
    for place, old in top:
        if place != ".":
            _move_in(root / PurePosixPath(old).relative_to("/"), data / place, root)
    databases = []
    for entry in manifest["sqlite"]:
        place, source = _old_place(entry["original"], app), staging / _safe(entry["staged"])
        if not source.is_file() or source.is_symlink():
            raise RestoreRefused(f"the snapshot does not contain {entry['original']}")
        for suffix in ("", "-wal", "-shm"):  # a plain copy, which can be torn
            Path(f"{data / place}{suffix}").unlink(missing_ok=True)
        _move_in(source, data / place, root)
        databases.append(place)
    return data, {"paths": [p for p, _ in top], "sqlite": databases}


def _read_snapshot(root: Path, app: str) -> tuple[Path, dict]:
    """The snapshot's data folder, and the places in it that it covers."""
    staging, manifest = _find_manifest(root)
    try:
        if manifest["version"] == 1:
            return _from_old(staging, manifest, root, app)
        covered = {key: [_safe(p) for p in manifest[key]] for key in ("paths", "sqlite")}
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise RestoreRefused(f"the snapshot's {MANIFEST} cannot be read: {exc}") from None
    data = staging / "data"
    if data.is_symlink():
        raise RestoreRefused("the snapshot has a link where the data folder should be")
    for place in (*covered["paths"], *covered["sqlite"]):
        if place != "." and not os.path.lexists(_checked(data / place, root)):
            raise RestoreRefused(f"the snapshot does not contain {place}")
    return data, covered


# --- restoring --------------------------------------------------------------


def _describe(summary: dict) -> str:
    if not summary["files"]:
        return "nothing"
    count = f"{summary['files']} file{'' if summary['files'] == 1 else 's'}"
    newest = datetime.fromisoformat(summary["newest"])
    return f"{count}, {_size(summary['bytes'])}, newest {newest:%Y-%m-%d %H:%M}"


def _question(app: str, snapshot: str, data: Path, covered: dict, declared: dict | None,
              aside: Path, service: bool, server: Server) -> str:  # fmt: skip
    live = server.paths.data_dir(app)
    now = app_data(
        app_user(app), "describe", {"data": str(live), **covered}, runner=server.runner
    )["summaries"]
    lines = [f"restore {app} from snapshot {snapshot}:"]
    for place, summary in now.items():
        there = _summary(list(_walk(data / place)))
        lines += [str(live / place), f"  now:      {_describe(summary)}", f"  snapshot: {_describe(there)}"]
    if declared != covered:
        lines.append(
            f"{app}'s npd.toml now names other things to back up, and only what the snapshot has "
            "is restored."
        )
    lines.append(f"everything now at these places is moved to {aside}, not deleted.")
    if service:
        lines.append(f"{app} is stopped first and started again after.")
    return "\n".join(lines) + "\n"


def _aside(app: str, when: datetime, server: Server) -> Path:
    # To the second, and the swap never replaces a file that is there.
    return server.paths.work_dir(app) / f"before-restore-{when:%Y-%m-%dT%H%M%S}"


def restore(
    app: str,
    server: Server,
    *,
    confirm: Callable[[str], bool],
    snapshot: str = "latest",
    to: Path | None = None,
    now: Callable[[], datetime] = datetime.now,
) -> int:
    incoming = server.paths.app(app) / "restoring"
    try:
        return _restore(app, server, incoming, confirm, snapshot, to, now)
    except (RestoreRefused, AppDataError, restic.BackupNotSetUp, restic.ResticFailed) as exc:
        print(f"error: {exc}. Nothing was changed", file=sys.stderr, flush=True)
        return 1
    finally:
        _clear(incoming)


def _restore(app, server, incoming, confirm, snapshot, to, now) -> int:
    release = releases.live(app, server)
    if release is None:
        raise RestoreRefused(f"{app} is not on this server; deploy it first")
    if not _SNAPSHOT_ID.fullmatch(snapshot):
        raise RestoreRefused(
            f"{snapshot!r} is not a snapshot; use `latest` or an id from `npd backup list {app}`"
        )
    if to is not None and not to.is_absolute():
        raise RestoreRefused(f"{to} has to be a whole path on the server, like /tmp/{app}-old")
    if to is not None and os.path.lexists(to):
        raise RestoreRefused(f"{to} already exists, and npd never overwrites; name a new folder")
    env = restic.restic_env(app, server.paths)
    _clear(incoming)
    incoming.mkdir()
    print(f"fetching snapshot {snapshot} of {app} from {env['RESTIC_REPOSITORY']}", flush=True)
    restic.run(["restore", snapshot, "--target", str(incoming)], env, runner=server.runner)
    _open_up(incoming)
    data, covered = _read_snapshot(incoming, app)

    if to is not None:
        shutil.copytree(data, to, symlinks=True)
        to.chmod(0o700)
        print(f"restored snapshot {snapshot} of {app} into {to}", flush=True)
        return 0

    config = release.config
    service, unit = not config.is_static, systemd.app_unit(app)
    aside = _aside(app, now(), server)
    declared = places(config.backup) if config.backup else None
    question = _question(app, snapshot, data, covered, declared, aside, service, server)
    try:
        if not confirm(question):
            print("nothing was changed", flush=True)
            return 1
    except (NoTerminal, EOFError):
        raise RestoreRefused("a restore asks first, and there is no terminal to ask on") from None

    request = {"data": str(server.paths.data_dir(app)), "incoming": str(data), "aside": str(aside), **covered}
    try:
        # So the nightly backup can't copy a half-restored app. Before the app is
        # stopped, so a refusal leaves it running.
        with only_backup_of(app, server.paths):
            if service:
                systemd.stop(unit, runner=server.runner)
                print(f"{app}: stopped", flush=True)
            try:
                done = app_data(app_user(app), "swap", request, runner=server.runner)
            except AppDataError as exc:
                print(
                    f"error: the restore of {app} {exc}\n  its data may now hold part of the "
                    "snapshot, so check it by hand"
                    + (f"\n  {app} has been left stopped" if service else ""),
                    file=sys.stderr, flush=True,
                )  # fmt: skip
                return 1
    except AlreadyRunning:
        raise RestoreRefused(f"a backup of {app} is running; try again when it finishes") from None
    print(f"{app}: restored snapshot {snapshot}", flush=True)
    print(f"{app}: " + (f"what was there before is in {aside}" if done["moved"]
          else "nothing was there before, so nothing was moved"), flush=True)  # fmt: skip
    if not service:
        return 0
    systemd.start(unit, runner=server.runner)
    print(f"{app}: started", flush=True)
    return 0 if releases.healthy(release, server) else 1
