import getpass
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from npd import cli, restore as restore_module
from npd.backup import MANIFEST_NAME
from npd.config import parse_config
from npd.paths import MANAGED_HEADER, Paths
from npd.restore import NoTerminal, list_backups, restore
from npd.runner import RecordingRunner
from npd.secrets import write_env_file

TOML = """
[app]
name = "coach"
[service]
start = "uv run app"
port = 8160
[nginx]
path = "/coach/"
[backup]
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/coach.db"]
"""
CONFIG = parse_config(TOML, repo_name="coach")

STATIC_TOML = """
[app]
name = "coach"
type = "static"
[build]
steps = []
output = "static"
[nginx]
path = "/coach/"
[backup]
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/coach.db"]
"""

# Local time: the before-restore folder is named for the person reading it.
NOW = datetime(2026, 11, 8, 9, 30)
ASIDE_NAME = "coach.before-restore-2026-11-08T0930"
CURRENT_TIME = datetime(2026, 11, 8, 9, 0).timestamp()
SNAPSHOT_TIME = datetime(2026, 11, 1, 3, 15).timestamp()


def make_db(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("create table t (v text)")
    con.executemany("insert into t values (?)", [(r,) for r in rows])
    con.commit()
    con.close()


def rows(db: Path) -> list[str]:
    con = sqlite3.connect(db)
    try:
        return [r for (r,) in con.execute("select v from t order by v")]
    finally:
        con.close()


def touch_all(folder: Path, when: float) -> None:
    for f in folder.rglob("*"):
        os.utime(f, (when, when))


def tree(folder: Path) -> dict[str, bytes]:
    return {
        str(f.relative_to(folder)): f.read_bytes() for f in sorted(folder.rglob("*")) if f.is_file()
    }


def set_up(tmp_path, *, installed=True):
    """A running app with live data: a database with -wal/-shm beside it, a
    file the snapshot also has, and one it does not."""
    paths = Paths.under(tmp_path)
    data = paths.data_dir("coach")
    make_db(data / "coach.db", rows=["live"])
    (data / "coach.db-wal").write_text("live wal")
    (data / "coach.db-shm").write_text("live shm")
    (data / "notes.txt").write_text("current notes")
    (data / "only-now.txt").write_text("not in the snapshot")
    touch_all(data, CURRENT_TIME)
    paths.clone_dir("coach").mkdir(parents=True)
    write_env_file(
        paths.backup_env,
        {"NPD_BACKUP_REPOSITORY": "s3:https://r2.example/backups", "RESTIC_PASSWORD": "pw"},
    )
    if installed:
        unit = paths.systemd_unit_file("coach")
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(f'{MANAGED_HEADER}\n[Service]\nEnvironment="PORT=8160"\n')
    return paths


def build_snapshot(target: Path, data: Path, *, recorded: list[Path] | None = None) -> None:
    """What `restic restore --target` lays out: every backed-up path under
    the target at its absolute path. The staging folder came from another
    server, so it is somewhere npd could not guess."""
    recorded = recorded if recorded is not None else [data]
    staging = target / "home/olduser/.local/state/npd/backup/coach/staging"
    make_db(staging / "sqlite/0-coach.db", rows=["snap1", "snap2"])
    manifest = {
        "version": 1,
        "app": "coach",
        "paths": [str(p) for p in recorded],
        "sqlite": [{"staged": "sqlite/0-coach.db", "original": str(data / "coach.db")}],
    }
    (staging / MANIFEST_NAME).write_text(json.dumps(manifest))
    for folder in recorded:
        copy = target / folder.relative_to("/")
        (copy / "sub").mkdir(parents=True)
        (copy / "notes.txt").write_text("snapshot notes")
        (copy / "sub/deep.txt").write_text("deep")
    touch_all(target, SNAPSHOT_TIME)


class SnapshotRunner(RecordingRunner):
    """Records every command; `restic restore` lays out a fake snapshot, and
    every systemctl call records what the data folder held at that moment."""

    def __init__(self, data: Path, *, build=None, **kw):
        super().__init__(**kw)
        self.data = data
        self.build = build or (lambda target: build_snapshot(target, data))
        self.seen_at: dict[str, dict] = {}

    def run(self, argv, **kw):
        argv = list(argv)
        if argv[:2] == ["restic", "restore"]:
            self.build(Path(argv[argv.index("--target") + 1]))
        if "systemctl" in " ".join(argv):
            self.seen_at[argv[-2]] = tree(self.data) if self.data.exists() else {}
        return super().run(argv, **kw)


def systemctl_calls(runner):
    return [c for c in runner.calls if any("systemctl" in a for a in c)]


@pytest.fixture
def health(monkeypatch):
    calls = []

    def fake(port, path, **kw):
        calls.append((port, path))
        return True

    monkeypatch.setattr("npd.restore.wait_healthy", fake)
    return calls


def yes(message):
    return True


def do_restore(paths, runner, *, config=CONFIG, confirm=yes, **kw):
    return restore(
        config, paths.clone_dir("coach"), paths=paths, runner=runner, confirm=confirm,
        now=lambda: NOW, **kw,
    )


def leftovers(paths):
    return sorted(p.name for p in paths.data.iterdir() if p.name.startswith(".coach.restore"))


def test_restore_shows_what_changes_and_does_nothing_without_confirmation(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)
    runner = SnapshotRunner(data)
    asked = []

    def decline(message):
        asked.append(message)
        return False

    assert do_restore(paths, runner, confirm=decline) == 1
    (message,) = asked
    assert str(data) in message
    # Current: coach.db, its -wal and -shm, notes.txt, only-now.txt.
    # Snapshot: notes.txt, sub/deep.txt, and the safe copy of coach.db.
    assert "5 files" in message and "3 files" in message
    assert "newest 2026-11-08 09:00" in message and "newest 2026-11-01 03:15" in message
    assert "KB" in message
    assert tree(data) == before
    assert systemctl_calls(runner) == []
    assert health == []
    assert leftovers(paths) == []
    assert not (paths.data / ASIDE_NAME).exists()


def test_restore_moves_everything_at_the_declared_paths_aside_then_places_the_snapshot(
    tmp_path, health, capsys
):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)
    runner = SnapshotRunner(data)

    assert do_restore(paths, runner) == 0

    calls = [" ".join(c) for c in systemctl_calls(runner)]
    assert calls == [f"sudo {cli.commands.SYSTEMCTL} stop coach", f"sudo {cli.commands.SYSTEMCTL} start coach"]
    assert runner.seen_at["stop"] == before  # stopped before anything moved
    aside = paths.data / ASIDE_NAME / data.relative_to("/")
    assert tree(aside) == before  # every current file, including only-now.txt
    assert set(tree(data)) == {"coach.db", "notes.txt", "sub/deep.txt"}
    assert (data / "notes.txt").read_text() == "snapshot notes"
    assert rows(data / "coach.db") == ["snap1", "snap2"]
    assert runner.seen_at["start"] == tree(data)  # started on the restored data
    assert health == [(8160, None)]
    assert str(paths.data / ASIDE_NAME) in capsys.readouterr().out
    assert leftovers(paths) == []


def test_restore_moves_aside_the_live_wal_and_shm(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    assert do_restore(paths, SnapshotRunner(data)) == 0
    aside = paths.data / ASIDE_NAME / data.relative_to("/")
    assert (aside / "coach.db-wal").read_text() == "live wal"
    assert (aside / "coach.db-shm").read_text() == "live shm"
    assert not (data / "coach.db-wal").exists() and not (data / "coach.db-shm").exists()
    assert rows(data / "coach.db") == ["snap1", "snap2"]


def test_restore_moves_aside_the_wal_of_a_database_outside_the_declared_folders(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    db = tmp_path / "elsewhere/app.db"
    make_db(db, rows=["live"])
    Path(f"{db}-wal").write_text("live wal")
    config = parse_config(
        TOML.replace('sqlite = ["$NPD_DATA_DIR/coach.db"]', f'sqlite = ["{db}"]'), repo_name="coach"
    )

    def build(target):
        build_snapshot(target, data)
        staging = next(target.rglob(MANIFEST_NAME)).parent
        manifest = json.loads((staging / MANIFEST_NAME).read_text())
        manifest["sqlite"] = [{"staged": "sqlite/0-coach.db", "original": str(db)}]
        (staging / MANIFEST_NAME).write_text(json.dumps(manifest))

    assert do_restore(paths, SnapshotRunner(data, build=build), config=config) == 0
    aside = paths.data / ASIDE_NAME
    # Read before opening the database: SQLite drops a -wal it cannot use.
    assert Path(f"{aside / db.relative_to('/')}-wal").read_text() == "live wal"
    assert rows(aside / db.relative_to("/")) == ["live"]
    assert not Path(f"{db}-wal").exists()
    assert rows(db) == ["snap1", "snap2"]


def test_a_plain_copy_of_a_database_in_the_snapshot_is_moved_aside_for_the_safe_copy(
    tmp_path, health, capsys
):
    # Snapshots made before npd left a database declared in both `paths`
    # and `sqlite` to the safe copy hold a plain (possibly torn) copy too.
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")

    def build(target):
        build_snapshot(target, data)
        copy = target / data.relative_to("/")
        make_db(copy / "coach.db", rows=["torn"])
        (copy / "coach.db-wal").write_text("snapshot wal")
        touch_all(target, SNAPSHOT_TIME)

    assert do_restore(paths, SnapshotRunner(data, build=build)) == 0
    assert set(tree(data)) == {"coach.db", "notes.txt", "sub/deep.txt"}
    assert rows(data / "coach.db") == ["snap1", "snap2"]
    aside = paths.data / ASIDE_NAME
    assert rows(aside / data.relative_to("/") / "coach.db") == ["live"]
    plain = aside / "snapshot-plain-copies" / data.relative_to("/")
    assert Path(f"{plain / 'coach.db'}-wal").read_text() == "snapshot wal"
    assert rows(plain / "coach.db") == ["torn"]
    assert "snapshot-plain-copies" in capsys.readouterr().out
    assert leftovers(paths) == []


def test_restore_asks_again_when_the_snapshot_paths_differ_from_the_config(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    old = tmp_path / "old-place/coach"
    old.mkdir(parents=True)
    (old / "current.txt").write_text("here now")
    runner = SnapshotRunner(data, build=lambda target: build_snapshot(target, data, recorded=[old]))
    before = tree(tmp_path / "app-data"), tree(old)
    asked = []

    def decline(message):
        asked.append(message)
        return False

    assert do_restore(paths, runner, confirm=decline) == 1
    assert any(str(old) in m and str(data) in m for m in asked)
    assert (tree(tmp_path / "app-data"), tree(old)) == before
    assert systemctl_calls(runner) == []
    assert leftovers(paths) == []


def test_restore_to_the_recorded_paths_after_saying_yes_twice(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    old = tmp_path / "old-place/coach"
    runner = SnapshotRunner(data, build=lambda target: build_snapshot(target, data, recorded=[old]))
    asked = []

    def agree(message):
        asked.append(message)
        return True

    assert do_restore(paths, runner, confirm=agree) == 0
    assert len(asked) == 2
    assert (old / "notes.txt").read_text() == "snapshot notes"
    # The database is recorded at its own path, so it comes back there.
    assert rows(data / "coach.db") == ["snap1", "snap2"]


def test_restore_to_a_folder_touches_nothing_live(tmp_path, health, capsys):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)
    runner = SnapshotRunner(data)
    look = tmp_path / "look"

    def never(message):
        raise AssertionError("--to asked for confirmation")

    assert do_restore(paths, runner, confirm=never, to=look) == 0
    copy = look / data.relative_to("/")
    assert set(tree(copy)) == {"coach.db", "notes.txt", "sub/deep.txt"}
    assert rows(copy / "coach.db") == ["snap1", "snap2"]
    assert tree(data) == before
    assert systemctl_calls(runner) == []
    assert health == []
    assert not (paths.data / ASIDE_NAME).exists()
    assert [p.name for p in look.iterdir()] == [data.parts[1]]  # no temporary folder left
    assert str(look) in capsys.readouterr().out


def test_restore_to_a_folder_never_overwrites_what_is_there(tmp_path, health, capsys):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    look = tmp_path / "look"
    copy = look / data.relative_to("/")
    copy.mkdir(parents=True)
    (copy / "mine.txt").write_text("mine")
    assert do_restore(paths, SnapshotRunner(data), to=look) == 1
    assert tree(copy) == {"mine.txt": b"mine"}
    assert str(copy) in capsys.readouterr().err


def test_restore_needs_a_terminal(tmp_path, health, capsys):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)
    runner = SnapshotRunner(data)

    def no_terminal(message):
        raise NoTerminal("no terminal")

    assert do_restore(paths, runner, confirm=no_terminal) == 1
    assert "terminal" in capsys.readouterr().err
    assert tree(data) == before
    assert systemctl_calls(runner) == []
    assert leftovers(paths) == []


def test_cli_confirm_refuses_without_a_terminal(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(NoTerminal):
        cli._confirm_on_terminal("restore? ")


def test_restore_checks_it_can_write_before_doing_anything(tmp_path, health, capsys):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    runner = SnapshotRunner(data)
    data.chmod(0o500)
    try:
        assert do_restore(paths, runner) == 1
    finally:
        data.chmod(0o700)
    err = capsys.readouterr().err
    assert str(data) in err and getpass.getuser() in err
    assert runner.calls == []


def test_a_missing_declared_folder_is_fine_when_its_parent_is_writable(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    for f in data.iterdir():
        f.unlink()
    data.rmdir()
    assert do_restore(paths, SnapshotRunner(data)) == 0
    assert set(tree(data)) == {"coach.db", "notes.txt", "sub/deep.txt"}
    assert not (paths.data / ASIDE_NAME).exists()  # nothing was there to move aside


def test_a_second_restore_in_the_same_minute_gets_its_own_before_restore_folder(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    assert do_restore(paths, SnapshotRunner(data)) == 0
    first = tree(paths.data / ASIDE_NAME)
    assert do_restore(paths, SnapshotRunner(data)) == 0
    assert tree(paths.data / ASIDE_NAME) == first
    second = paths.data / f"{ASIDE_NAME}-2" / data.relative_to("/")
    assert (second / "notes.txt").read_text() == "snapshot notes"


@pytest.mark.parametrize("manifests", [0, 2])
def test_restore_needs_exactly_one_manifest(tmp_path, health, capsys, manifests):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)

    def build(target):
        build_snapshot(target, data)
        found = next(target.rglob(MANIFEST_NAME))
        if manifests == 0:
            found.unlink()
        else:
            (target / "other").mkdir()
            (target / "other" / MANIFEST_NAME).write_text(found.read_text())

    runner = SnapshotRunner(data, build=build)
    assert do_restore(paths, runner) == 1
    assert MANIFEST_NAME in capsys.readouterr().err
    assert tree(data) == before
    assert systemctl_calls(runner) == []
    assert leftovers(paths) == []


def test_a_failed_restic_restore_changes_nothing_and_leaves_no_temporary_folder(
    tmp_path, health, capsys
):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)

    class Failing(SnapshotRunner):
        def run(self, argv, **kw):
            result = super().run(argv, **kw)
            if argv[:2] == ["restic", "restore"]:
                result.returncode, result.stderr = 1, "no matching ID found"
            return result

    runner = Failing(data)
    assert do_restore(paths, runner) == 1
    assert "no matching ID found" in capsys.readouterr().err
    assert tree(data) == before
    assert systemctl_calls(runner) == []
    assert leftovers(paths) == []


def test_a_static_app_is_restored_without_systemctl_or_a_health_check(tmp_path, health):
    paths = set_up(tmp_path, installed=False)
    data = paths.data_dir("coach")
    runner = SnapshotRunner(data)
    config = parse_config(STATIC_TOML, repo_name="coach")
    assert do_restore(paths, runner, config=config) == 0
    assert systemctl_calls(runner) == []
    assert health == []
    assert (data / "notes.txt").read_text() == "snapshot notes"


def test_restore_rejects_a_snapshot_that_looks_like_a_flag(tmp_path, health, capsys):
    paths = set_up(tmp_path)
    runner = SnapshotRunner(paths.data_dir("coach"))
    assert do_restore(paths, runner, snapshot="--help") == 1
    assert runner.calls == []
    assert "snapshot" in capsys.readouterr().err


def test_restore_passes_the_named_snapshot_to_restic(tmp_path, health):
    paths = set_up(tmp_path)
    runner = SnapshotRunner(paths.data_dir("coach"))
    assert do_restore(paths, runner, snapshot="1edd1b78") == 0
    (call,) = [c for c in runner.calls if c[:2] == ["restic", "restore"]]
    assert call[2] == "1edd1b78"


def test_list_backups_prints_newest_first(tmp_path, capsys):
    paths = set_up(tmp_path)
    snaps = [
        {"time": "2026-11-06T03:15:00Z", "short_id": "aaaa1111", "tags": ["npd"]},
        {
            "time": "2026-11-08T03:15:00.123456789Z",
            "short_id": "cccc3333",
            "tags": ["npd"],
            "summary": {"total_bytes_processed": 2_500_000},
        },
        {"time": "2026-11-07T03:15:00Z", "short_id": "bbbb2222", "tags": ["npd"]},
    ]
    runner = RecordingRunner(stdout={"snapshots --json": json.dumps(snaps)})
    assert list_backups("coach", paths=paths, runner=runner) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == ["cccc3333", "bbbb2222", "aaaa1111"]

    def local(iso):
        return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")

    assert local("2026-11-08T03:15:00+00:00") in lines[0] and "2.4 MB" in lines[0]
    assert local("2026-11-06T03:15:00+00:00") in lines[2]


def test_list_backups_says_when_there_are_none(tmp_path, capsys):
    paths = set_up(tmp_path)
    runner = RecordingRunner(stdout={"snapshots --json": "[]"})
    assert list_backups("coach", paths=paths, runner=runner) == 0
    assert "no backups" in capsys.readouterr().out


def test_list_backups_without_backup_env_says_to_run_setup(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    runner = RecordingRunner()
    assert list_backups("coach", paths=paths, runner=runner) == 1
    assert "npd backup setup" in capsys.readouterr().err
    assert runner.calls == []


def _cli_app(tmp_path, monkeypatch, runner):
    paths = set_up(tmp_path)
    (paths.clone_dir("coach") / "npd.toml").write_text(TOML)
    monkeypatch.setattr(cli, "RealRunner", lambda: runner)
    monkeypatch.setattr(cli, "_confirm_on_terminal", yes)
    return paths


def _recording_lock(monkeypatch):
    held = []

    @contextmanager
    def fake_exclusive(path):
        held.append(path)
        yield

    monkeypatch.setattr(cli, "exclusive", fake_exclusive)
    return held


def test_cli_restore_takes_the_npd_lock(tmp_path, monkeypatch, health):
    held = _recording_lock(monkeypatch)
    paths = Paths.under(tmp_path)
    runner = SnapshotRunner(paths.data_dir("coach"))
    _cli_app(tmp_path, monkeypatch, runner)
    assert cli.main(["--root", str(tmp_path), "restore", "coach"]) == 0
    assert held == [paths.lock_file]
    assert (paths.data_dir("coach") / "notes.txt").read_text() == "snapshot notes"


def test_cli_restore_to_a_folder_does_not_take_the_lock(tmp_path, monkeypatch, health):
    held = _recording_lock(monkeypatch)
    paths = Paths.under(tmp_path)
    runner = SnapshotRunner(paths.data_dir("coach"))
    _cli_app(tmp_path, monkeypatch, runner)
    look = tmp_path / "look"
    assert cli.main(["--root", str(tmp_path), "restore", "coach", "latest", "--to", str(look)]) == 0
    assert held == []
    assert (look / paths.data_dir("coach").relative_to("/") / "notes.txt").exists()


def test_cli_backup_list_lists_the_apps_snapshots(tmp_path, monkeypatch, capsys):
    snaps = [{"time": "2026-11-08T03:15:00Z", "short_id": "cccc3333", "tags": ["npd"]}]
    runner = RecordingRunner(stdout={"snapshots --json": json.dumps(snaps)})
    _cli_app(tmp_path, monkeypatch, runner)
    assert cli.main(["--root", str(tmp_path), "backup", "list", "coach"]) == 0
    assert "cccc3333" in capsys.readouterr().out


def test_cli_backup_list_needs_an_app(tmp_path, capsys):
    assert cli.main(["--root", str(tmp_path), "backup", "list"]) == 2
    assert "npd backup list <app>" in capsys.readouterr().err


def _failing_on_call(monkeypatch, n, exc):
    real = restore_module._move
    count = {"calls": 0}

    def move(src, dst):
        count["calls"] += 1
        if count["calls"] == n:
            raise exc
        real(src, dst)

    monkeypatch.setattr("npd.restore._move", move)


def _every_original_file_survives(paths, data, before):
    aside = paths.data / ASIDE_NAME / data.relative_to("/")
    for name, content in before.items():
        live, kept = data / name, aside / name
        assert (live.exists() and live.read_bytes() == content) or (
            kept.exists() and kept.read_bytes() == content
        ), name


def test_a_restore_that_fails_partway_loses_nothing_and_says_where_things_are(
    tmp_path, health, capsys, monkeypatch
):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)
    runner = SnapshotRunner(data)
    _failing_on_call(monkeypatch, 3, OSError("disk full"))

    assert do_restore(paths, runner) == 1

    err = capsys.readouterr().err
    assert "disk full" in err
    assert str(paths.data / ASIDE_NAME) in err
    assert "left stopped" in err
    calls = [" ".join(c) for c in systemctl_calls(runner)]
    assert calls == [f"sudo {cli.commands.SYSTEMCTL} stop coach"]
    assert health == []
    _every_original_file_survives(paths, data, before)
    assert leftovers(paths) == []


def test_an_interrupted_restore_is_re_raised_and_loses_nothing(
    tmp_path, health, capsys, monkeypatch
):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)
    runner = SnapshotRunner(data)
    _failing_on_call(monkeypatch, 3, KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        do_restore(paths, runner)

    err = capsys.readouterr().err
    assert str(paths.data / ASIDE_NAME) in err
    assert "left stopped" in err
    calls = [" ".join(c) for c in systemctl_calls(runner)]
    assert calls == [f"sudo {cli.commands.SYSTEMCTL} stop coach"]
    _every_original_file_survives(paths, data, before)
    assert leftovers(paths) == []


def test_a_manifest_path_with_dot_dot_restores_to_the_normalised_location(tmp_path, health):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    unnormalised = data.parent / "elsewhere" / ".." / data.name

    def build(target):
        build_snapshot(target, data)
        found = next(target.rglob(MANIFEST_NAME))
        manifest = json.loads(found.read_text())
        manifest["paths"] = [str(unnormalised)]
        manifest["sqlite"][0]["original"] = str(unnormalised / "coach.db")
        found.write_text(json.dumps(manifest))

    asked = []

    def agree(message):
        asked.append(message)
        return True

    assert do_restore(paths, SnapshotRunner(data, build=build), confirm=agree) == 0
    assert len(asked) == 1  # the same paths as the config, once normalised
    assert set(tree(data)) == {"coach.db", "notes.txt", "sub/deep.txt"}
    assert rows(data / "coach.db") == ["snap1", "snap2"]


@pytest.mark.parametrize("which", ["the data root", "a folder holding the data root"])
def test_restore_refuses_a_recorded_path_that_is_or_holds_the_data_root(
    tmp_path, health, capsys, which
):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(paths.data)
    recorded = paths.data if which == "the data root" else paths.data.parent
    asked = []

    def build(target):
        build_snapshot(target, data, recorded=[recorded])

    def confirm(message):
        asked.append(message)
        return True

    runner = SnapshotRunner(data, build=build)
    assert do_restore(paths, runner, confirm=confirm) == 1
    err = capsys.readouterr().err
    assert str(recorded) in err and "data root" in err
    assert asked == []
    assert systemctl_calls(runner) == []
    assert tree(paths.data) == before
    assert not (paths.data / ASIDE_NAME).exists()
    assert leftovers(paths) == []


def test_restore_refuses_while_a_backup_of_the_app_is_running(tmp_path, health, capsys):
    from npd.backup import _only_backup_of

    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    before = tree(data)
    runner = SnapshotRunner(data)
    with _only_backup_of("coach", paths):
        assert do_restore(paths, runner) == 1
    assert "a backup of coach is running; try again when it finishes" in capsys.readouterr().err
    assert systemctl_calls(runner) == []
    assert tree(data) == before
    assert leftovers(paths) == []


def test_restore_holds_the_backup_lock_while_it_swaps(tmp_path, health, monkeypatch):
    from npd.backup import _AlreadyRunning, _only_backup_of

    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    blocked = []
    real_swap = restore_module._swap

    def swap(*args, **kw):
        try:
            with _only_backup_of("coach", paths):
                blocked.append(False)
        except _AlreadyRunning:
            blocked.append(True)
        return real_swap(*args, **kw)

    monkeypatch.setattr(restore_module, "_swap", swap)
    assert do_restore(paths, SnapshotRunner(data)) == 0
    assert blocked == [True]
    with _only_backup_of("coach", paths):  # released afterwards
        pass
