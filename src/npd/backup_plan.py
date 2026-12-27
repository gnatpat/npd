"""Work out which files a backup covers. Pure except for the filesystem reads
in check_access and describe; no subprocesses."""

from __future__ import annotations

import os
import pwd
from dataclasses import dataclass
from pathlib import Path

from npd.config import BackupConfig
from npd.paths import expand_data_dir


def resolve_path(raw: str, *, repo: Path, data_dir: Path, source: str = "backup") -> Path:
    """Expand only $NPD_DATA_DIR; relative paths are from the clone. The result
    is normalised (no `..` or `.`)."""
    if not raw.strip():
        raise ValueError(
            f"{source} has a blank entry; a blank path would silently mean the "
            "whole clone, so name the path you want backed up"
        )
    expanded = expand_data_dir(raw, data_dir)
    path = Path(expanded)
    # Normalised, so `..` never reaches the manifest: a restore puts files
    # back at these exact paths.
    return Path(os.path.normpath(path if path.is_absolute() else repo / path))


@dataclass(frozen=True)
class BackupPlan:
    paths: tuple[Path, ...]
    sqlite: tuple[Path, ...]
    # Each sqlite file and its -wal/-shm siblings that lie inside a declared
    # folder, or were declared as a plain path themselves: the plain copy
    # must skip them.
    excluded: tuple[Path, ...]


def _siblings(db: Path) -> tuple[Path, Path, Path]:
    return db, Path(f"{db}-wal"), Path(f"{db}-shm")


def plan_backup(config: BackupConfig, *, repo: Path, data_dir: Path) -> BackupPlan:
    declared = tuple(
        resolve_path(r, repo=repo, data_dir=data_dir, source="backup.paths") for r in config.paths
    )
    sqlite = tuple(
        resolve_path(r, repo=repo, data_dir=data_dir, source="backup.sqlite") for r in config.sqlite
    )
    # A plain path that IS a declared database is covered by its safe copy: a
    # plain copy of a live database can be torn, and on restore it would land
    # at the same path as the safe copy.
    paths = tuple(p for p in declared if p not in sqlite)
    excluded: list[Path] = []
    for db in sqlite:
        if db in declared or any(folder in db.parents for folder in paths):
            excluded.extend(_siblings(db))
    return BackupPlan(paths=paths, sqlite=sqlite, excluded=tuple(excluded))


def _owner(path: Path) -> str:
    try:
        uid = path.stat().st_uid
    except OSError:
        return "unknown"
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def check_access(plan: BackupPlan) -> list[str]:
    """One problem per declared path that is missing or not readable+writable."""
    me = pwd.getpwuid(os.getuid()).pw_name
    problems = []
    for path in (*plan.paths, *plan.sqlite):
        if not os.path.lexists(path):
            problems.append(f"{path} is missing")
        elif not os.access(path, os.R_OK | os.W_OK):
            problems.append(
                f"{path} is not readable and writable by {me} (owned by {_owner(path)})"
            )
    return problems


def describe(plan: BackupPlan) -> str:
    """The --dry-run listing: every file and how it would be copied."""
    skipped = set(plan.excluded) - set(plan.sqlite)
    rows: list[tuple[str, str]] = []
    out: list[str] = []

    def flush() -> None:
        width = max((len(n) for n, _ in rows), default=0)
        out.extend(f"  {n.ljust(width)}  {how}" for n, how in rows)
        rows.clear()

    for folder in plan.paths:
        out.append(f"{folder}/" if folder.is_dir() or not folder.exists() else str(folder))
        if not folder.is_dir():
            if folder.exists():
                out[-1] = f"{folder}  plain copy"
            continue
        shown: set[Path] = set()
        for f in sorted(p for p in folder.rglob("*") if p.is_file() or p.is_symlink()):
            if f in plan.sqlite:
                rows.append((str(f.relative_to(folder)), "safe SQLite copy"))
            elif f in skipped:
                db = next(d for d in plan.sqlite if f in _siblings(d))
                if db in shown:
                    continue
                shown.add(db)
                found = [s for s in ("-wal", "-shm") if Path(f"{db}{s}").exists()]
                label = f"{db.relative_to(folder)}{found[0]}" + "".join(f", {s}" for s in found[1:])
                rows.append((label, f"skipped (included in {db.name}'s copy)"))
            else:
                rows.append((str(f.relative_to(folder)), "plain copy"))
        flush()
    standalone = [d for d in plan.sqlite if not any(f in d.parents for f in plan.paths)]
    if standalone:
        out.append("SQLite files outside those folders")
        rows.extend((str(d), "safe SQLite copy") for d in standalone)
        flush()
    return "\n".join(out)
