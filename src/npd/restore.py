"""`npd restore <app>` and `npd backup list <app>`: putting an app's data back
from its restic repository.

A restore never deletes anything. Whatever is at the declared paths is moved
into a dated before-restore folder under the data root first, and every move
refuses to overwrite. The snapshot is fetched into a temporary folder on the
same filesystem as the data, so placing it is a rename, and that folder (only
ever a copy of the snapshot) is removed at the end, success or failure."""

from __future__ import annotations

import errno
import json
import os
import pwd
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from npd import commands, restic, settings
from npd.backup import MANIFEST_NAME, _AlreadyRunning, _only_backup_of
from npd.backup_plan import _owner, plan_backup
from npd.config import AppConfig
from npd.health import wait_healthy
from npd.paths import Paths
from npd.ports import ports_in_use
from npd.runner import Runner

# `latest` or a (short) snapshot id; anything else could reach restic as a flag.
_SNAPSHOT_ID = re.compile(r"latest|[0-9a-f]{1,64}")


class NoTerminal(Exception):
    """Raised by a confirm function that has nobody to ask."""


class _Refused(Exception):
    """The restore cannot go ahead. Raised only before anything live changed."""


def _size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{n} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def _parse_time(raw: str) -> datetime:
    # restic writes nanoseconds; datetime takes at most microseconds.
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", raw))


def _snapshot_time(snapshot: dict) -> datetime:
    return _parse_time(snapshot["time"])


def list_backups(app: str, *, paths: Paths, runner: Runner) -> int:
    try:
        env = restic.restic_env(app, paths)
        snaps = restic.snapshots(env, runner=runner)
    except (restic.BackupNotSetUp, restic.ResticFailed) as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1
    if not snaps:
        print(f"no backups of {app} yet", flush=True)
        return 0
    for snap in sorted(snaps, key=_snapshot_time, reverse=True):
        line = f"{snap['short_id']}  {_snapshot_time(snap).astimezone():%Y-%m-%d %H:%M:%S}"
        # Only newer restic releases record a size in the snapshot itself.
        size = (snap.get("summary") or {}).get("total_bytes_processed")
        if size is not None:
            line += f"  {_size(size)}"
        print(line, flush=True)
    return 0


def restore_hint(config: AppConfig, *, paths: Paths, runner: Runner) -> str | None:
    """For `npd install` on a fresh server: a hint that this app's data can
    be brought back, when backups exist and none of its data is here yet.
    Only advice, so any failure means no hint rather than a failed install;
    without backup.env it makes no restic call at all."""
    if config.backup is None or not paths.backup_env.exists():
        return None
    app = config.name
    try:
        plan = plan_backup(config.backup, repo=paths.clone_dir(app), data_dir=paths.data_dir(app))
    except ValueError:
        return None
    if any(os.path.lexists(p) for p in (*plan.paths, *plan.sqlite)):
        return None
    try:
        env = restic.restic_env(app, paths)
        snaps = restic.snapshots(env, runner=runner)
        newest = max((_snapshot_time(s) for s in snaps), default=None)
    except (restic.BackupNotSetUp, restic.ResticFailed, ValueError, KeyError, TypeError, OSError):
        return None
    if newest is None:
        return None
    return (
        f"{app} has backups (the newest from {newest.astimezone():%Y-%m-%d %H:%M}) but none of "
        f"its data is on this server; run `npd restore {app}` to bring it back"
    )


@dataclass(frozen=True)
class _Snapshot:
    """A snapshot fetched into `root`, read through its manifest."""

    root: Path
    # The declared paths recorded at backup time, minus any inside another.
    paths: tuple[Path, ...]
    # (staged copy under root, the database's original path)
    sqlite: tuple[tuple[Path, Path], ...]

    def copy_of(self, original: Path) -> Path:
        return self.root / original.relative_to("/")

    def standalone_sqlite(self) -> list[tuple[Path, Path]]:
        return [(s, o) for s, o in self.sqlite if not any(_inside(o, p) for p in self.paths)]


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _top_level(paths) -> tuple[Path, ...]:
    """Declared folders minus any inside another: those come back with it."""
    return tuple(p for p in paths if not any(q != p and _inside(p, q) for q in paths))


def _recorded(raw: str) -> Path:
    # Normalised: older manifests may record a declared `../x` as written.
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{raw!r} is not an absolute path")
    return Path(os.path.normpath(path))


def _read_manifest(root: Path) -> _Snapshot:
    # Searched for rather than expected at this server's staging path: the
    # snapshot may come from another server or another NPD_BACKUP_STATE_DIR.
    found = sorted(root.rglob(MANIFEST_NAME))
    if not found:
        raise _Refused(
            f"the snapshot has no {MANIFEST_NAME}, so npd cannot tell where its files belong; "
            "it was not made by `npd backup`"
        )
    if len(found) > 1:
        listing = ", ".join(str(f.relative_to(root)) for f in found)
        raise _Refused(
            f"the snapshot has {len(found)} files called {MANIFEST_NAME} ({listing}), "
            "so npd cannot tell which one describes it"
        )
    staging = found[0].parent
    try:
        raw = json.loads(found[0].read_text())
        if raw.get("version") != 1:
            raise ValueError(f"version {raw.get('version')!r} is not one this npd understands")
        recorded = [_recorded(p) for p in raw["paths"]]
        sqlite = []
        for entry in raw["sqlite"]:
            staged = Path(entry["staged"])
            if staged.is_absolute() or ".." in staged.parts:
                raise ValueError(f"staged copy {entry['staged']!r} is outside the staging folder")
            sqlite.append((staging / staged, _recorded(entry["original"])))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise _Refused(f"the snapshot's {MANIFEST_NAME} cannot be read: {exc}") from None
    snap = _Snapshot(root=root, paths=_top_level(recorded), sqlite=tuple(sqlite))
    missing = [str(p) for p in snap.paths if not os.path.lexists(snap.copy_of(p))]
    missing += [str(o) for s, o in snap.sqlite if not s.is_file()]
    if missing:
        raise _Refused(f"the snapshot does not contain {', '.join(missing)}")
    return snap


def _refuse_data_root(snap: _Snapshot, app: str, paths: Paths) -> None:
    """A recorded path that is the data root, or holds it, would have every
    app's live data -- and this restore's own working folder -- moved aside."""
    root = Path(os.path.normpath(os.path.abspath(paths.data)))
    for path in (*snap.paths, *(o for _, o in snap.sqlite)):
        if _inside(root, path):
            how = "is" if path == root else "holds"
            raise _Refused(
                f"the snapshot records {path}, which {how} the data root {root}; restoring "
                "it in place would move every app's data there aside, not just "
                f"{app}'s. Use `npd restore {app} --to <folder>` and move what you need by "
                "hand. Nothing was changed"
            )


def _check_writable(targets: Iterable[Path]) -> None:
    """Every target must be creatable or replaceable: the folder that holds
    it -- for a folder that exists, the folder itself, since its contents are
    what move -- must be writable. A target that does not exist yet (a fresh
    server) is checked at its nearest existing folder."""
    me = pwd.getpwuid(os.getuid()).pw_name
    problems: list[str] = []
    checked: set[Path] = set()
    for target in targets:
        folder = next(c for c in (target, *target.parents) if c.is_dir())
        if folder in checked:
            continue
        checked.add(folder)
        if not os.access(folder, os.W_OK | os.X_OK):
            via = "" if folder == target else f" (for {target})"
            problems.append(f"{folder}{via} is not writable by {me} (owned by {_owner(folder)})")
    if problems:
        raise _Refused("cannot restore, nothing was changed: " + "; ".join(problems))


def _siblings(db: Path) -> tuple[Path, Path, Path]:
    return db, Path(f"{db}-wal"), Path(f"{db}-shm")


def _files(path: Path) -> list[Path]:
    if path.is_symlink() or path.is_file():
        return [path]
    if path.is_dir():
        return [f for f in path.rglob("*") if f.is_symlink() or f.is_file()]
    return []


def _summary(files: list[Path]) -> str:
    if not files:
        return "nothing"
    stats = [f.lstat() for f in files]
    count = f"{len(files)} file{'' if len(files) == 1 else 's'}"
    newest = datetime.fromtimestamp(max(s.st_mtime for s in stats))
    return f"{count}, {_size(sum(s.st_size for s in stats))}, newest {newest:%Y-%m-%d %H:%M}"


def _comparison(snap: _Snapshot) -> str:
    """Each recorded path as it is now against what the snapshot will put
    there (its plain files plus any safe database copy that lands inside)."""
    rows: list[tuple[Path, list[Path], list[Path]]] = []
    for path in snap.paths:
        staged = [s for s, o in snap.sqlite if _inside(o, path)]
        rows.append((path, _files(path), _files(snap.copy_of(path)) + staged))
    for staged, original in snap.standalone_sqlite():
        current = [s for s in _siblings(original) if os.path.lexists(s)]
        rows.append((original, current, [staged]))
    out = []
    for path, now, then in rows:
        shown = f"{path}/" if path.is_dir() or snap.copy_of(path).is_dir() else str(path)
        out += [shown, f"  now:      {_summary(now)}", f"  snapshot: {_summary(then)}"]
    return "\n".join(out)


def _differences(config: AppConfig, snap: _Snapshot, repo: Path, paths: Paths) -> str | None:
    recorded = sorted({*snap.paths, *(o for _, o in snap.sqlite)})
    if config.backup is None:
        declared: list[Path] = []
    else:
        plan = plan_backup(config.backup, repo=repo, data_dir=paths.data_dir(config.name))
        declared = sorted({*_top_level(plan.paths), *plan.sqlite})
    if declared == recorded:
        return None
    now = (
        "\n".join(f"  {p}" for p in declared)
        if declared
        else "  nothing (it has no [backup])"
    )
    return (
        "the snapshot recorded these paths:\n"
        + "\n".join(f"  {p}" for p in recorded)
        + f"\nbut {config.name}'s npd.toml now declares:\n{now}\n"
        "the restore puts the snapshot back at the recorded paths. To restore it somewhere "
        f"else and move it by hand, use `npd restore {config.name} --to <folder>`.\n"
    )


def _move(src: Path, dst: Path) -> None:
    """A rename that never replaces anything."""
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, "refusing to overwrite", str(dst))
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))


class _Aside:
    """The before-restore folder: everything moved out of the way goes here,
    under its original absolute path. Created only once something moves."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.used = False

    # Plain copies of a database that came out of the snapshot itself go in
    # their own subfolder: the live file from the same path is already aside.
    SNAPSHOT_COPIES = "snapshot-plain-copies"

    def move(self, path: Path, *, under: str | None = None) -> Path:
        self.folder.mkdir(mode=0o700, exist_ok=True)
        self.used = True
        dst = (self.folder / under if under else self.folder) / path.relative_to("/")
        _move(path, dst)
        return dst

    def clear(self, path: Path) -> None:
        """Empty a declared path. A folder stays (its parent may not be
        ours to write, e.g. /blog) and its contents move."""
        if path.is_dir() and not path.is_symlink():
            for child in sorted(path.iterdir()):
                self.move(child)
        elif os.path.lexists(path):
            self.move(path)


def _aside_folder(paths: Paths, app: str, when: datetime) -> Path:
    base = paths.data / f"{app}.before-restore-{when:%Y-%m-%dT%H%M}"
    folder, n = base, 1
    while os.path.lexists(folder):
        n += 1
        folder = base.with_name(f"{base.name}-{n}")
    return folder


def _place(src: Path, dst: Path) -> None:
    if dst.is_dir() and not dst.is_symlink() and src.is_dir() and not src.is_symlink():
        for child in sorted(src.iterdir()):
            _move(child, dst / child.name)
    else:
        _move(src, dst)


def _swap(app: str, snap: _Snapshot, aside: _Aside, *, stopped: bool) -> bool:
    """Move what is live aside, then the snapshot into place. On any failure
    say exactly where things stand; nothing has been deleted either way."""
    try:
        for path in snap.paths:
            aside.clear(path)
        # A database's -wal and -shm would be replayed onto the restored,
        # older database and corrupt it.
        for _, original in snap.sqlite:
            for f in _siblings(original):
                if os.path.lexists(f):
                    aside.move(f)
        for path in snap.paths:
            _place(snap.copy_of(path), path)
        # A snapshot made before npd left a database declared in both `paths`
        # and `sqlite` to its safe copy (or one whose -wal escaped the
        # exclude) also holds a plain copy, possibly torn, now just placed
        # where the safe copy goes. Everything live there was moved aside
        # above, so whatever is at these paths now came from the snapshot.
        for _, original in snap.sqlite:
            for f in _siblings(original):
                if os.path.lexists(f):
                    dst = aside.move(f, under=_Aside.SNAPSHOT_COPIES)
                    print(
                        f"{app}: the snapshot also held a plain copy of {f}; "
                        f"moved it to {dst} so the safe copy can go in its place",
                        flush=True,
                    )
        for staged, original in snap.sqlite:
            _move(staged, original)
    except BaseException as exc:
        lines = [f"error: the restore of {app} stopped partway: {exc}"]
        if aside.used:
            lines.append(f"  what was there before is in {aside.folder} (moved, not deleted)")
        lines.append("  the declared paths may now hold part of the snapshot; check them by hand")
        if stopped:
            lines.append(f"  {app} has been left stopped")
        print("\n".join(lines), file=sys.stderr, flush=True)
        if isinstance(exc, OSError):
            return False
        raise
    return True


def _confirmed(confirm: Callable[[str], bool], message: str) -> bool:
    try:
        return confirm(message)
    except (NoTerminal, EOFError):
        raise _Refused(
            "npd restore asks for confirmation and there is no terminal to ask on "
            "(it cannot run from the deploy hook); run it by hand, e.g. over `ssh -t`. "
            "Nothing was changed"
        ) from None


def _remove_temporary(folder: Path) -> None:
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        print(
            f"warning: could not remove {folder}: {exc}; it holds only a copy of the "
            "snapshot and can be deleted by hand",
            file=sys.stderr,
            flush=True,
        )


def _lay_out(snap: _Snapshot, to: Path) -> None:
    moves = [(snap.copy_of(p), to / p.relative_to("/")) for p in snap.paths]
    moves += [(s, to / o.relative_to("/")) for s, o in snap.sqlite]
    clashes = [str(dst) for _, dst in moves if os.path.lexists(dst)]
    if clashes:
        raise _Refused(
            f"{', '.join(clashes)} already exist{'s' if len(clashes) == 1 else ''}; "
            "npd never overwrites, so restore into a folder that does not have them"
        )
    for src, dst in moves:
        _move(src, dst)


def _health_check(config: AppConfig, paths: Paths) -> int:
    app = config.name
    port = ports_in_use(paths).get(app)
    if port is None:
        print(f"{app}: no port recorded in its unit, so its health was not checked", flush=True)
        return 0
    health_path = config.service.health_path if config.service else None
    print(commands._waiting_message(app, port, health_path), flush=True)
    if not wait_healthy(port, health_path):
        print(f"{app}: FAILED health check on port {port}", flush=True)
        commands._tail_journal(app)
        return 1
    print(f"{app}: healthy on port {port}", flush=True)
    return 0


def restore(
    config: AppConfig,
    repo: Path,
    *,
    paths: Paths,
    runner: Runner,
    confirm: Callable[[str], bool],
    snapshot: str = "latest",
    to: Path | None = None,
    now: Callable[[], datetime],
) -> int:
    try:
        return _restore(
            config, repo, paths=paths, runner=runner, confirm=confirm,
            snapshot=snapshot, to=to, now=now,
        )
    except _Refused as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1


def _restore(config, repo, *, paths, runner, confirm, snapshot, to, now) -> int:
    app = config.name
    if not _SNAPSHOT_ID.fullmatch(snapshot):
        raise _Refused(
            f"{snapshot!r} is not a snapshot id; use `latest` or an id from `npd backup list {app}`"
        )
    if to is not None:
        to = Path(os.path.abspath(to))
        if to == Path("/"):
            raise _Refused("--to / would restore over the live paths; name a separate folder")
        _check_writable([to])
    else:
        # Before anything else: a permission problem at a declared path
        # should be reported now, not halfway through moving files.
        targets = [paths.data]
        if config.backup is not None:
            try:
                plan = plan_backup(config.backup, repo=repo, data_dir=paths.data_dir(app))
            except ValueError as exc:
                raise _Refused(str(exc)) from None
            targets += [*plan.paths, *plan.sqlite]
        _check_writable(targets)
    try:
        env = restic.restic_env(app, paths)
    except restic.BackupNotSetUp as exc:
        raise _Refused(str(exc)) from None

    # On the same filesystem as where the files are going, so placing them
    # is a rename rather than a second copy.
    workroot = to if to is not None else paths.data
    workroot.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{app}.restore-", dir=workroot))
    service = not config.is_static and paths.systemd_unit_file(app).exists()
    aside = _Aside(_aside_folder(paths, app, now()))
    try:
        print(f"fetching snapshot {snapshot} of {app} from {env['RESTIC_REPOSITORY']}", flush=True)
        try:
            result = restic.run(["restore", snapshot, "--target", str(temporary)], env, runner=runner)
        except restic.ResticFailed as exc:
            raise _Refused(f"{exc}; nothing was changed") from None
        if result.stdout.strip():
            print(result.stdout.strip(), flush=True)
        snap = _read_manifest(temporary)

        if to is not None:
            _lay_out(snap, to)
            print(f"restored snapshot {snapshot} of {app} into {to}:", flush=True)
            for p in (*snap.paths, *(o for _, o in snap.standalone_sqlite())):
                print(f"  {to / p.relative_to('/')}", flush=True)
            return 0

        _refuse_data_root(snap, app, paths)
        _check_writable([*snap.paths, *(o for _, o in snap.sqlite)])
        differences = _differences(config, snap, repo, paths)
        if differences and not _confirmed(confirm, differences):
            print("nothing was changed", flush=True)
            return 1
        what = "\n".join(
            [
                f"restore {app} from snapshot {snapshot}:",
                _comparison(snap),
                f"everything now at these paths is moved to {aside.folder}, not deleted.",
                *([f"{app} is stopped first and started again after."] if service else []),
                "",
            ]
        )
        if not _confirmed(confirm, what):
            print("nothing was changed", flush=True)
            return 1

        # Held through the swap, so the nightly backup cannot snapshot a
        # half-restored app; taken before the app is stopped, so a refusal
        # leaves it running.
        try:
            with _only_backup_of(app, paths):
                if service:
                    runner.run(["sudo", settings.SYSTEMCTL, "stop", app])
                    print(f"{app}: stopped", flush=True)
                if not _swap(app, snap, aside, stopped=service):
                    return 1
        except _AlreadyRunning:
            raise _Refused(
                f"a backup of {app} is running; try again when it finishes. Nothing was changed"
            ) from None
    finally:
        _remove_temporary(temporary)

    print(f"{app}: restored snapshot {snapshot}", flush=True)
    if aside.used:
        print(f"{app}: what was there before is in {aside.folder}", flush=True)
    else:
        print(f"{app}: nothing was there before, so nothing was moved aside", flush=True)
    if not service:
        return 0
    runner.run(["sudo", settings.SYSTEMCTL, "start", app])
    print(f"{app}: started", flush=True)
    return _health_check(config, paths)
