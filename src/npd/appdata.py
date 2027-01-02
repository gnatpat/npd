"""What npd does with an app's data, run as the app's own user.

npd can't read that data, and must not act on it itself: the app could put a link
in the way and have npd read or write something else. As the app's user, a link
leads only to what the app could reach anyway.

Run as `python -m npd.appdata <action>`, with a JSON request on stdin and a JSON
answer on stdout. Paths inside the data folder are relative to it."""

import json
import os
import shutil
import sqlite3
import stat
import sys
from datetime import datetime
from pathlib import Path

MANIFEST = "npd-backup-manifest.json"


class Problem(Exception):
    pass


def _siblings(db: Path) -> list[Path]:
    """A database, and the two files SQLite keeps beside one in use."""
    return [db, Path(f"{db}-wal"), Path(f"{db}-shm")]


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _walk(path: Path):
    """Every file and folder from `path` down, without following links."""
    yield path
    if path.is_dir() and not path.is_symlink():
        for child in sorted(path.iterdir()):
            yield from _walk(child)


def _copy(source: Path, target: Path, *, skip: set[Path] = frozenset(), share: bool) -> None:
    """Copy a tree, keeping links as links. `share` lets the target's group read it,
    and without that only its owner can, as in the data folder."""
    allowed, added = (0o7777, 0o040) if share else (0o700, 0)
    if source in skip:
        return
    info = source.lstat()
    if stat.S_ISLNK(info.st_mode):
        target.symlink_to(os.readlink(source))
    elif stat.S_ISDIR(info.st_mode):
        target.mkdir(exist_ok=True)
        for child in sorted(source.iterdir()):
            _copy(child, target / child.name, skip=skip, share=share)
        # A shared folder is right as it was made, and passes its group on to what is
        # put in it later. chmod would end that: this user isn't in the group.
        if not share:
            os.chmod(target, 0o700)
    elif stat.S_ISREG(info.st_mode):
        shutil.copy2(source, target)
        os.chmod(target, stat.S_IMODE(info.st_mode) & allowed | 0o400 | added)
    else:
        print(f"warning: {source} is not a file, folder or link, so it was left out", file=sys.stderr)


def _copy_database(source: Path, target: Path) -> None:
    """SQLite's own copy: consistent while the app is writing, and with whatever
    is still only in its -wal."""
    try:
        # mode=rw, never to create one that is missing.
        old = sqlite3.connect(f"{source.absolute().as_uri()}?mode=rw", uri=True)
        try:
            new = sqlite3.connect(target)
            try:
                old.backup(new)
            finally:
                new.close()
        finally:
            old.close()
    except sqlite3.Error as exc:
        raise Problem(f"could not copy {source} with SQLite's backup: {exc}") from None


def _empty(folder: Path) -> None:
    if not folder.is_dir():
        return
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            for path in _walk(child):
                if path.is_dir() and not path.is_symlink():
                    path.chmod(0o700)
            shutil.rmtree(child)
        else:
            child.unlink()


def _names(data: Path, request: dict) -> tuple[list[Path], list[Path]]:
    return [data / p for p in request["paths"]], [data / p for p in request["sqlite"]]


def stage(request: dict) -> dict:
    """Copy what [backup] names into `to`, for npd to send. Returns whether there
    was nothing there to copy."""
    data, to = Path(request["data"]), Path(request["to"])
    paths, databases = _names(data, request)
    missing = [str(p) for p in (*paths, *databases) if not os.path.lexists(p)]
    if missing:
        raise Problem(f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} missing")
    to.mkdir(exist_ok=True)
    _empty(to)
    # A plain copy of a live database can be torn, so never one of those.
    skip = {f for db in databases for f in _siblings(db)}
    for path in (*paths, *databases):
        target = to / "data" / path.relative_to(data)
        target.parent.mkdir(parents=True, exist_ok=True)
        if path in databases:
            target.unlink(missing_ok=True)
            _copy_database(path, target)
            os.chmod(target, 0o640)
        else:
            _copy(path, target, skip=skip, share=True)
    (to / "data").mkdir(exist_ok=True)
    manifest = {"version": 2, "app": request["app"], "paths": request["paths"], "sqlite": request["sqlite"]}
    (to / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    os.chmod(to / MANIFEST, 0o640)
    return {}


def _summary(files: list[Path]) -> dict:
    infos = [f.lstat() for f in files if f.is_symlink() or not f.is_dir()]
    newest = max((i.st_mtime for i in infos), default=None)
    return {
        "files": len(infos),
        "bytes": sum(i.st_size for i in infos),
        "newest": datetime.fromtimestamp(newest).isoformat() if newest else None,
    }


def describe(request: dict) -> dict:
    """Each path's files, size and newest change, and every file by name."""
    data = Path(request["data"])
    paths, databases = _names(data, request)
    unsafe = {f: db for db in databases for f in _siblings(db)}
    summaries, files = {}, []
    for path in (*paths, *databases):
        found = list(_walk(path)) if os.path.lexists(path) else []
        summaries[str(path.relative_to(data))] = _summary(found)
        for f in found:
            if f.is_symlink() or not f.is_dir():
                how = "safe SQLite copy" if f in databases else "skipped" if f in unsafe else "copy"
                files.append([str(f.relative_to(data)), how])
    return {"summaries": summaries, "files": sorted(set(map(tuple, files)))}


def swap(request: dict) -> dict:
    """Move what is at the snapshot's paths into `aside`, then copy the snapshot in.
    Deletes nothing. `incoming` is npd's, and this can only read it."""
    data, incoming, aside = (Path(request[k]) for k in ("data", "incoming", "aside"))
    paths, databases = _names(data, request)
    moved = False

    def move(path: Path) -> None:
        nonlocal moved
        if os.path.lexists(path):
            target = aside / path.relative_to(data)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(path, target)
            moved = True

    try:
        for path in paths:
            if path == data:  # the folder itself is root's to move
                for child in sorted(data.iterdir()):
                    move(child)
            else:
                move(path)
        # A database's -wal would be replayed onto the older, restored database.
        for db in databases:
            for file in _siblings(db):
                move(file)
        for path in (*paths, *databases):
            source = incoming / path.relative_to(data)
            if any(_inside(path, done) for done in paths if done != path):
                continue  # came with the folder it is in
            path.parent.mkdir(parents=True, exist_ok=True)
            _copy(source, path, share=False)
    except (OSError, Problem) as exc:
        raise Problem(
            f"stopped partway: {exc}"
            + (f"\n  what was there before is in {aside} (moved, not deleted)" if moved else "")
        ) from None
    return {"moved": moved}


def empty(request: dict) -> dict:
    _empty(Path(request["folder"]))
    return {}


def count(request: dict) -> dict:
    folder = Path(request["folder"])
    return _summary(list(_walk(folder))) if folder.is_dir() else _summary([])


ACTIONS = {f.__name__: f for f in (stage, describe, swap, empty, count)}


def main() -> int:
    # Where the app's own files are made, so as private as the service makes them.
    os.umask(0o027 if sys.argv[1] == "stage" else 0o077)
    try:
        answer = ACTIONS[sys.argv[1]](json.load(sys.stdin))
    except (Problem, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
