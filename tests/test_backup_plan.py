from pathlib import Path

import pytest

from npd.backup_plan import BackupPlan, check_access, describe, plan_backup, resolve_path
from npd.config import BackupConfig


def test_npd_data_dir_is_expanded_and_relative_paths_are_from_the_clone(tmp_path):
    repo, data = tmp_path / "repo", tmp_path / "data"
    plan = plan_backup(
        BackupConfig(paths=("$NPD_DATA_DIR", "uploads"), sqlite=("$NPD_DATA_DIR/a.db",)),
        repo=repo, data_dir=data,
    )
    assert plan.paths == (data, repo / "uploads")
    assert plan.sqlite == (data / "a.db",)


def test_a_blank_entry_is_refused_naming_its_list(tmp_path):
    with pytest.raises(ValueError, match="backup.sqlite"):
        plan_backup(BackupConfig(paths=("x",), sqlite=("  ",)), repo=tmp_path, data_dir=tmp_path)
    with pytest.raises(ValueError, match="backup.paths"):
        plan_backup(BackupConfig(paths=("",)), repo=tmp_path, data_dir=tmp_path)


def test_a_sqlite_file_inside_a_declared_folder_is_excluded_from_the_plain_copy_with_its_wal_and_shm(tmp_path):
    data = tmp_path / "data"
    plan = plan_backup(
        BackupConfig(paths=("$NPD_DATA_DIR",), sqlite=("$NPD_DATA_DIR/coach.db",)),
        repo=tmp_path, data_dir=data,
    )
    db = data / "coach.db"
    assert plan.excluded == (db, Path(f"{db}-wal"), Path(f"{db}-shm"))


def test_a_sqlite_file_outside_every_declared_folder_excludes_nothing(tmp_path):
    plan = plan_backup(
        BackupConfig(paths=("uploads",), sqlite=("$NPD_DATA_DIR/coach.db",)),
        repo=tmp_path, data_dir=tmp_path / "data",
    )
    assert plan.excluded == ()


def test_missing_paths_are_reported_by_name(tmp_path):
    plan = BackupPlan(paths=(tmp_path / "nope",), sqlite=(), excluded=())
    problems = check_access(plan)
    assert len(problems) == 1 and str(tmp_path / "nope") in problems[0]
    assert "missing" in problems[0]


def test_unreadable_paths_name_the_path_and_owner(tmp_path, monkeypatch):
    import os
    target = tmp_path / "locked"
    target.mkdir()
    real = os.access
    monkeypatch.setattr(os, "access", lambda p, m, **k: False if Path(p) == target else real(p, m, **k))
    problems = check_access(BackupPlan(paths=(target,), sqlite=(), excluded=()))
    assert len(problems) == 1
    assert str(target) in problems[0] and "owned by" in problems[0]
    assert "not readable and writable" in problems[0]


def test_accessible_paths_have_no_problems(tmp_path):
    f = tmp_path / "a.db"
    f.write_text("x")
    assert check_access(BackupPlan(paths=(tmp_path,), sqlite=(f,), excluded=())) == []


def test_dry_run_shows_how_each_file_is_copied(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for n in ("coach.db", "coach.db-wal", "coach.db-shm", "coach-20261006.bak.db"):
        (data / n).write_text("x")
    plan = plan_backup(
        BackupConfig(paths=("$NPD_DATA_DIR",), sqlite=("$NPD_DATA_DIR/coach.db",)),
        repo=tmp_path, data_dir=data,
    )
    lines = describe(plan).splitlines()

    def row(name, how):
        return [l for l in lines if l.split() and l.strip().startswith(name) and how in l]

    assert row("coach.db ", "safe SQLite copy")
    assert row("coach.db-wal, -shm", "skipped (included in coach.db's copy)")
    assert row("coach-20261006.bak.db", "plain copy")
    assert lines[0] == f"{data}/"


def test_resolve_path_normalises_dot_dot(tmp_path):
    repo = tmp_path / "apps/coach"
    assert resolve_path("../coach-data", repo=repo, data_dir=tmp_path / "d") == tmp_path / "apps/coach-data"
    assert resolve_path("$NPD_DATA_DIR/../x", repo=repo, data_dir=tmp_path / "d") == tmp_path / "x"


def test_a_plain_path_that_is_a_declared_sqlite_file_is_left_to_the_safe_copy(tmp_path):
    data = tmp_path / "data"
    plan = plan_backup(
        BackupConfig(paths=("$NPD_DATA_DIR/coach.db", "uploads"), sqlite=("$NPD_DATA_DIR/coach.db",)),
        repo=tmp_path, data_dir=data,
    )
    db = data / "coach.db"
    # A plain copy of a live database can be torn; the safe copy covers it.
    assert plan.paths == (tmp_path / "uploads",)
    assert plan.sqlite == (db,)
    assert plan.excluded == (db, Path(f"{db}-wal"), Path(f"{db}-shm"))


def test_the_data_dir_is_spelled_the_same_ways_as_in_env(tmp_path):
    def resolved(raw):
        return resolve_path(raw, repo=tmp_path / "repo", data_dir=tmp_path / "data")

    assert resolved("${NPD_DATA_DIR}/a.db") == tmp_path / "data" / "a.db"
    assert resolved("$NPD_DATA_DIRECTORY/a.db") == tmp_path / "repo/$NPD_DATA_DIRECTORY/a.db"
