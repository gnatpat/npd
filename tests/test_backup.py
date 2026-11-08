import json
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from npd import cli
from npd.backup import MANIFEST_NAME, describe_status, health, read_status, run_backup, write_status
from npd.config import parse_config
from npd.paths import Paths
from npd.restic import BackupNotSetUp, restic_env, snapshots
from npd.restore import restore
from npd.runner import RealRunner, RecordingRunner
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

NOW = datetime(2026, 11, 8, 3, 15, tzinfo=timezone.utc)
EARLIER = datetime(2026, 11, 7, 3, 15, tzinfo=timezone.utc)
CONFIG = parse_config(TOML, repo_name="coach")


def make_db(path: Path, rows=("a", "b")) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("create table t (v text)")
    con.executemany("insert into t values (?)", [(r,) for r in rows])
    con.commit()
    con.close()


def set_up(tmp_path, *, env: dict | None = None, config=CONFIG):
    """An app's data folder with a live database, and a backup.env."""
    paths = Paths.under(tmp_path)
    make_db(paths.data_dir("coach") / "coach.db")
    (paths.data_dir("coach") / "notes.txt").write_text("hello")
    paths.clone_dir("coach").mkdir(parents=True)
    if env is None:
        env = {"NPD_BACKUP_REPOSITORY": "s3:https://r2.example/backups", "RESTIC_PASSWORD": "pw"}
    if env:
        write_env_file(paths.backup_env, env)
    return paths


def backup(paths, runner, *, config=CONFIG, ping=lambda url: None, now=NOW):
    return run_backup(
        config, paths.clone_dir("coach"), paths=paths, runner=runner, now=lambda: now, ping=ping
    )


def restic_calls(runner, sub):
    return [c for c in runner.calls if c[0] == "restic" and c[1:1 + len(sub)] == sub]


class FailingRunner(RecordingRunner):
    """Fails any command containing one of `fragments`, with stderr like restic's."""

    def __init__(self, *fragments, stderr):
        super().__init__(results={f: 1 for f in fragments})
        self.stderr = stderr

    def run(self, argv, *, cwd=None, env=None, check=True):
        result = super().run(argv, cwd=cwd, env=env, check=check)
        if result.returncode:
            result.stderr = self.stderr
        return result


def test_backup_stages_a_safe_sqlite_copy_and_a_manifest(tmp_path):
    paths = set_up(tmp_path)
    data = paths.data_dir("coach")
    seen = {}

    class Inspecting(RecordingRunner):
        def run(self, argv, **kw):
            if argv[:2] == ["restic", "backup"]:
                staging = Path(argv[4])
                seen["staging"] = staging
                seen["manifest"] = json.loads((staging / MANIFEST_NAME).read_text())
                con = sqlite3.connect(staging / "sqlite/0-coach.db")
                seen["rows"] = [r for (r,) in con.execute("select v from t order by v")]
                con.close()
            return super().run(argv, **kw)

    runner = Inspecting()
    assert backup(paths, runner) == 0

    (call,) = restic_calls(runner, ["backup"])
    staging = paths.backup_state / "coach" / "staging"
    assert call[:5] == ["restic", "backup", "--tag", "npd", str(staging)]
    assert str(data) in call
    db = data / "coach.db"
    for excluded in (db, Path(f"{db}-wal"), Path(f"{db}-shm")):
        i = call.index(str(excluded))
        assert call[i - 1] == "--exclude"
    assert seen["staging"] == staging
    assert seen["rows"] == ["a", "b"]
    assert seen["manifest"] == {
        "version": 1,
        "app": "coach",
        "paths": [str(data)],
        "sqlite": [{"staged": "sqlite/0-coach.db", "original": str(db)}],
    }
    assert not staging.exists()


def test_backup_runs_restic_against_the_apps_own_repository_with_backup_env_credentials(tmp_path):
    paths = set_up(tmp_path)
    envs = []

    class Capturing(RecordingRunner):
        def run(self, argv, *, env=None, **kw):
            envs.append(env)
            return super().run(argv, env=env, **kw)

    backup(paths, Capturing())
    assert envs and all(e["RESTIC_REPOSITORY"] == "s3:https://r2.example/backups/coach" for e in envs)
    assert all(e["RESTIC_PASSWORD"] == "pw" for e in envs)


def test_restic_env_ignores_restic_settings_inherited_from_the_shell(tmp_path, monkeypatch):
    paths = set_up(tmp_path)
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", "/somewhere/else")
    env = restic_env("coach", paths)
    assert "RESTIC_PASSWORD_FILE" not in env and env["RESTIC_PASSWORD"] == "pw"


def test_restic_env_needs_a_repository_and_a_password(tmp_path):
    paths = set_up(tmp_path, env={"NPD_BACKUP_REPOSITORY": "/r"})
    with pytest.raises(BackupNotSetUp, match="RESTIC_PASSWORD"):
        restic_env("coach", paths)


def test_backup_initialises_a_new_repository_once(tmp_path):
    paths = set_up(tmp_path)
    runner = RecordingRunner(results={"cat config": 1})
    assert backup(paths, runner) == 0
    assert restic_calls(runner, ["init"])

    runner = RecordingRunner()
    assert backup(paths, runner) == 0
    assert restic_calls(runner, ["cat", "config"]) and not restic_calls(runner, ["init"])


def test_backup_prunes_with_the_retention_policy(tmp_path):
    paths = set_up(tmp_path)
    runner = RecordingRunner()
    backup(paths, runner)
    (forget,) = restic_calls(runner, ["forget"])
    assert forget == [
        "restic", "forget", "--prune", "--group-by", "tags",
        "--keep-daily", "7", "--keep-weekly", "4", "--keep-monthly", "12",
    ]
    assert runner.calls.index(forget) > runner.calls.index(restic_calls(runner, ["backup"])[0])


def test_a_successful_backup_writes_status_and_pings_the_app_url(tmp_path):
    paths = set_up(tmp_path, env={
        "NPD_BACKUP_REPOSITORY": "/r", "RESTIC_PASSWORD": "pw",
        "NPD_BACKUP_SUCCESS_URL": "https://hc-ping.com/key/{app}?create=1",
    })
    pinged = []
    assert backup(paths, RecordingRunner(), ping=pinged.append) == 0
    assert pinged == ["https://hc-ping.com/key/coach?create=1"]
    status = read_status("coach", paths)
    assert status.ok and status.last_run == NOW and status.last_success == NOW
    assert status.error is None


def test_no_success_url_means_no_ping(tmp_path):
    paths = set_up(tmp_path)
    pinged = []
    assert backup(paths, RecordingRunner(), ping=pinged.append) == 0
    assert pinged == []


def test_a_failed_ping_is_a_warning_not_a_failed_backup(tmp_path, capsys):
    paths = set_up(tmp_path, env={
        "NPD_BACKUP_REPOSITORY": "/r", "RESTIC_PASSWORD": "pw",
        "NPD_BACKUP_SUCCESS_URL": "https://hc-ping.com/key/{app}",
    })

    def ping(url):
        raise OSError("connection refused")

    assert backup(paths, RecordingRunner(), ping=ping) == 0
    assert "https://hc-ping.com/key/coach" in capsys.readouterr().err
    assert read_status("coach", paths).ok


def test_a_failed_backup_keeps_the_last_success_and_records_the_error(tmp_path, capsys):
    paths = set_up(tmp_path)
    write_status("coach", paths, ok=True, when=EARLIER, error=None)
    runner = FailingRunner("restic backup", stderr="Fatal: unable to open repository: 403 Forbidden")
    pinged = []
    assert backup(paths, runner, ping=pinged.append) == 1

    status = read_status("coach", paths)
    assert not status.ok and status.last_run == NOW and status.last_success == EARLIER
    assert "403 Forbidden" in status.error
    assert "403 Forbidden" in capsys.readouterr().err
    assert not restic_calls(runner, ["forget"]) and pinged == []
    assert not (paths.backup_state / "coach" / "staging").exists()


def test_a_failed_prune_fails_the_backup(tmp_path):
    paths = set_up(tmp_path)
    assert backup(paths, FailingRunner("restic forget", stderr="lock held")) == 1
    assert "lock held" in read_status("coach", paths).error


def test_a_failed_repository_init_fails_before_backing_up(tmp_path):
    paths = set_up(tmp_path)
    runner = FailingRunner("cat config", "restic init", stderr="Fatal: no such host")
    assert backup(paths, runner) == 1
    assert not restic_calls(runner, ["backup"])
    assert "no such host" in read_status("coach", paths).error


def test_a_missing_path_fails_before_any_restic_call(tmp_path, capsys):
    paths = set_up(tmp_path)
    (paths.data_dir("coach") / "coach.db").unlink()
    runner = RecordingRunner()
    assert backup(paths, runner) == 1
    assert runner.calls == []
    missing = str(paths.data_dir("coach") / "coach.db")
    assert missing in capsys.readouterr().err
    status = read_status("coach", paths)
    assert not status.ok and missing in status.error


def test_backup_without_backup_env_says_to_run_setup(tmp_path, capsys):
    paths = set_up(tmp_path, env={})
    runner = RecordingRunner()
    assert backup(paths, runner) == 1
    assert "npd backup setup" in capsys.readouterr().err
    assert runner.calls == []
    status = read_status("coach", paths)
    assert not status.ok and "npd backup setup" in status.error


def test_a_file_that_is_not_a_sqlite_database_fails_the_backup(tmp_path):
    paths = set_up(tmp_path)
    (paths.data_dir("coach") / "coach.db").write_text("not a database")
    runner = RecordingRunner()
    assert backup(paths, runner) == 1
    assert not restic_calls(runner, ["backup"])
    assert "coach.db" in read_status("coach", paths).error
    assert not (paths.backup_state / "coach" / "staging").exists()


def test_a_leftover_staging_folder_from_a_killed_run_is_replaced(tmp_path):
    paths = set_up(tmp_path)
    stale = paths.backup_state / "coach" / "staging" / "sqlite" / "0-old.db"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale")
    seen = []

    class Inspecting(RecordingRunner):
        def run(self, argv, **kw):
            if argv[:2] == ["restic", "backup"]:
                seen.extend(sorted(p.name for p in (Path(argv[4]) / "sqlite").iterdir()))
            return super().run(argv, **kw)

    assert backup(paths, Inspecting()) == 0
    assert seen == ["0-coach.db"]


def test_a_second_backup_of_the_same_app_refuses_while_one_is_running(tmp_path, capsys):
    paths = set_up(tmp_path)
    write_status("coach", paths, ok=True, when=EARLIER, error=None)
    results = []

    class Nested(RecordingRunner):
        def run(self, argv, **kw):
            if argv[:2] == ["restic", "backup"] and not results:
                results.append(backup(paths, RecordingRunner()))
            return super().run(argv, **kw)

    assert backup(paths, Nested()) == 0
    assert results == [1]
    assert "another backup of coach is already running" in capsys.readouterr().err


def test_backup_of_an_app_without_backup_says_so_and_succeeds(tmp_path, capsys):
    paths = set_up(tmp_path)
    config = parse_config(TOML.split("[backup]")[0], repo_name="coach")
    runner = RecordingRunner()
    assert backup(paths, runner, config=config) == 0
    assert runner.calls == []
    assert "no [backup]" in capsys.readouterr().out
    assert read_status("coach", paths) is None


def test_status_is_none_before_any_backup(tmp_path):
    assert read_status("coach", Paths.under(tmp_path)) is None


def test_dry_run_prints_the_plan_and_calls_nothing(tmp_path, capsys, monkeypatch):
    paths = set_up(tmp_path)
    (paths.clone_dir("coach") / "npd.toml").write_text(TOML)
    runner = RecordingRunner()
    monkeypatch.setattr(cli, "RealRunner", lambda: runner)
    assert cli.main(["--root", str(tmp_path), "backup", "coach", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "coach.db" in out and "safe SQLite copy" in out and "notes.txt" in out
    assert runner.calls == []
    assert read_status("coach", paths) is None


def test_cli_backup_runs_the_named_app(tmp_path, monkeypatch):
    paths = set_up(tmp_path)
    (paths.clone_dir("coach") / "npd.toml").write_text(TOML)
    runner = RecordingRunner()
    monkeypatch.setattr(cli, "RealRunner", lambda: runner)
    assert cli.main(["--root", str(tmp_path), "backup", "coach"]) == 0
    assert restic_calls(runner, ["backup"])


def test_cli_backup_of_an_app_whose_npd_toml_is_broken_records_a_failed_run(tmp_path, capsys):
    paths = set_up(tmp_path)
    write_status("coach", paths, ok=True, when=EARLIER, error=None)
    (paths.clone_dir("coach") / "npd.toml").write_text("[app\nname = ")
    assert cli.main(["--root", str(tmp_path), "backup", "coach"]) == 1
    status = read_status("coach", paths)
    assert not status.ok and status.last_run > EARLIER and status.last_success == EARLIER
    assert status.error and status.error in capsys.readouterr().err


def test_cli_backup_of_an_app_that_is_not_installed_records_a_failed_run(tmp_path):
    paths = Paths.under(tmp_path)
    assert cli.main(["--root", str(tmp_path), "backup", "coach"]) == 1
    status = read_status("coach", paths)
    assert not status.ok and "npd.toml" in status.error


def test_cli_backup_rejects_an_unsafe_app_name(tmp_path, capsys):
    assert cli.main(["--root", str(tmp_path), "backup", "../etc"]) == 1
    assert "single path segment" in capsys.readouterr().err


def test_cli_backup_does_not_take_the_deploy_lock(tmp_path, monkeypatch):
    paths = set_up(tmp_path)
    (paths.clone_dir("coach") / "npd.toml").write_text(TOML)
    monkeypatch.setattr(cli, "RealRunner", lambda: RecordingRunner())

    def no_lock(_):
        raise AssertionError("npd backup took the deploy lock")

    monkeypatch.setattr(cli, "exclusive", no_lock)
    assert cli.main(["--root", str(tmp_path), "backup", "coach"]) == 0


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed")
def test_round_trip_with_real_restic(tmp_path):
    paths = set_up(tmp_path, env={
        "NPD_BACKUP_REPOSITORY": str(tmp_path / "repo"), "RESTIC_PASSWORD": "correct horse",
    })
    data = paths.data_dir("coach")
    for name in ("coach.db-wal", "coach.db-shm"):
        (data / name).write_text("live")
    runner = RealRunner()
    assert backup(paths, runner) == 0
    assert backup(paths, runner) == 0  # an existing repository is reused, not re-initialised

    env = restic_env("coach", paths)
    snaps = snapshots(env, runner=runner)
    assert len(snaps) == 1  # the same day's two snapshots pruned to one by --keep-daily
    assert all("npd" in s["tags"] for s in snaps)

    listing = subprocess.run(
        ["restic", "ls", "--json", "latest"], env=env, capture_output=True, text=True, check=True
    ).stdout
    files = {json.loads(line).get("path") for line in listing.splitlines() if line.strip()}
    staging = paths.backup_state / "coach" / "staging"
    assert str(staging / MANIFEST_NAME) in files
    assert str(staging / "sqlite/0-coach.db") in files
    assert str(data / "notes.txt") in files
    assert not any(f and f.startswith(str(data / "coach.db")) for f in files)

    # Restore: change a file, add one and write to the database, then put the
    # backed-up state back.
    first = {"notes.txt": "hello"}
    (data / "notes.txt").write_text("changed")
    (data / "added.txt").write_text("new since the backup")
    con = sqlite3.connect(data / "coach.db")
    con.execute("insert into t values ('c')")
    con.commit()
    con.close()
    (data / "coach.db-wal").write_text("live")  # opening the database above dropped it
    when = datetime(2026, 11, 8, 9, 30)
    assert restore(
        CONFIG, paths.clone_dir("coach"), paths=paths, runner=runner,
        confirm=lambda message: True, now=lambda: when,
    ) == 0
    assert {f.name: f.read_text() for f in data.iterdir() if f.name != "coach.db"} == first
    assert sorted(f.name for f in data.iterdir()) == ["coach.db", "notes.txt"]
    con = sqlite3.connect(data / "coach.db")
    assert [r for (r,) in con.execute("select v from t order by v")] == ["a", "b"]
    con.close()
    aside = paths.data / "coach.before-restore-2026-11-08T0930" / data.relative_to("/")
    assert (aside / "notes.txt").read_text() == "changed"
    assert (aside / "added.txt").read_text() == "new since the backup"
    assert (aside / "coach.db-wal").read_text() == "live"
    assert not any(p.name.startswith(".coach.restore") for p in paths.data.iterdir())

    look = tmp_path / "look"
    assert restore(
        CONFIG, paths.clone_dir("coach"), paths=paths, runner=runner,
        confirm=lambda message: False, now=lambda: when, to=look,
    ) == 0
    copy = look / data.relative_to("/")
    assert sorted(f.name for f in copy.iterdir()) == ["coach.db", "notes.txt"]
    assert [p.name for p in look.iterdir()] == [data.parts[1]]


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed")
def test_round_trip_with_real_restic_of_a_database_declared_as_a_path_and_as_sqlite(tmp_path):
    config = parse_config(
        TOML.replace('paths = ["$NPD_DATA_DIR"]', 'paths = ["$NPD_DATA_DIR/coach.db"]'),
        repo_name="coach",
    )
    paths = set_up(tmp_path, env={
        "NPD_BACKUP_REPOSITORY": str(tmp_path / "repo"), "RESTIC_PASSWORD": "correct horse",
    })
    data = paths.data_dir("coach")
    (data / "coach.db-wal").write_text("live")
    runner = RealRunner()
    assert backup(paths, runner, config=config) == 0

    env = restic_env("coach", paths)
    listing = subprocess.run(
        ["restic", "ls", "--json", "latest"], env=env, capture_output=True, text=True, check=True
    ).stdout
    files = {json.loads(line).get("path") for line in listing.splitlines() if line.strip()}
    # Only the safe copy: no plain (possibly torn) copy of the database or its -wal.
    assert not any(f and f.startswith(str(data / "coach.db")) for f in files)

    con = sqlite3.connect(data / "coach.db")
    con.execute("insert into t values ('c')")
    con.commit()
    con.close()
    (data / "coach.db-wal").write_text("live")
    when = datetime(2026, 11, 8, 9, 30)
    assert restore(
        config, paths.clone_dir("coach"), paths=paths, runner=runner,
        confirm=lambda message: True, now=lambda: when,
    ) == 0
    assert sorted(f.name for f in data.iterdir()) == ["coach.db", "notes.txt"]
    assert (data / "notes.txt").read_text() == "hello"  # not declared, so never touched
    con = sqlite3.connect(data / "coach.db")
    assert [r for (r,) in con.execute("select v from t order by v")] == ["a", "b"]
    con.close()
    aside = paths.data / "coach.before-restore-2026-11-08T0930" / data.relative_to("/")
    assert sorted(f.name for f in aside.iterdir()) == ["coach.db", "coach.db-wal"]


def test_health_is_quiet_after_a_recent_success(tmp_path):
    paths = Paths.under(tmp_path)
    write_status("coach", paths, ok=True, when=NOW - timedelta(hours=9), error=None)
    assert health(CONFIG, paths, NOW) is None


def test_health_is_quiet_for_an_app_without_backup(tmp_path):
    config = parse_config(TOML.split("[backup]")[0], repo_name="coach")
    assert health(config, Paths.under(tmp_path), NOW) is None


def test_health_warns_when_the_last_run_failed(tmp_path):
    paths = Paths.under(tmp_path)
    write_status("coach", paths, ok=True, when=NOW - timedelta(hours=30), error=None)
    write_status("coach", paths, ok=False, when=NOW - timedelta(hours=6), error="disk full")
    warning = health(CONFIG, paths, NOW)
    assert "disk full" in warning
    assert "npd backup coach" in warning


def test_health_warns_when_the_last_success_is_older_than_48h(tmp_path):
    paths = Paths.under(tmp_path)
    write_status("coach", paths, ok=True, when=NOW - timedelta(hours=49), error=None)
    warning = health(CONFIG, paths, NOW)
    assert "2d ago" in warning
    assert "npd backup coach" in warning


def test_health_warns_when_never_backed_up(tmp_path):
    warning = health(CONFIG, Paths.under(tmp_path), NOW)
    assert "never" in warning
    assert "npd backup coach" in warning


def test_a_damaged_status_file_counts_as_never_backed_up(tmp_path):
    paths = Paths.under(tmp_path)
    paths.backup_state.mkdir(parents=True)
    (paths.backup_state / "coach.json").write_text("{not json")
    assert "never" in health(CONFIG, paths, NOW)


def test_a_hand_edited_status_file_without_a_timezone_is_read_as_utc(tmp_path):
    from npd.backup import status_text

    paths = Paths.under(tmp_path)
    paths.backup_state.mkdir(parents=True)
    (paths.backup_state / "coach.json").write_text(json.dumps({
        "last_run": "2026-11-08T00:15:00", "ok": True,
        "last_success": "2026-11-08T00:15:00", "error": None,
    }))
    assert health(CONFIG, paths, NOW) is None
    assert describe_status(read_status("coach", paths), NOW) == "3h ago"
    assert status_text("coach", paths, NOW) == "3h ago"


def test_a_success_url_failing_with_any_error_is_only_a_warning(tmp_path, capsys):
    import http.client

    paths = set_up(tmp_path, env={
        "NPD_BACKUP_REPOSITORY": "s3:https://r2.example/backups", "RESTIC_PASSWORD": "pw",
        "NPD_BACKUP_SUCCESS_URL": "https://ping.example.com/{app}",
    })

    def ping(url):
        raise http.client.HTTPException("got more than 100 headers")  # not an OSError

    assert backup(paths, RecordingRunner(), ping=ping) == 0
    assert "could not be reached" in capsys.readouterr().err
    assert read_status("coach", paths).ok


def test_describe_status_is_short(tmp_path):
    paths = Paths.under(tmp_path)
    assert describe_status(None, NOW) == "never"
    write_status("coach", paths, ok=True, when=NOW - timedelta(hours=9), error=None)
    assert describe_status(read_status("coach", paths), NOW) == "9h ago"
    write_status("coach", paths, ok=False, when=NOW - timedelta(days=2), error="x")
    assert describe_status(read_status("coach", paths), NOW) == "FAILED 2d ago"


# --- npd backup setup -------------------------------------------------------

from npd import backup as backup_module  # noqa: E402
from npd.secrets import read_env_file  # noqa: E402


def answering(answers: dict, asked: dict | None = None, secret: dict | None = None):
    def prompt(name, description, *, secret_input):
        if asked is not None:
            asked[name] = description
        if secret is not None:
            secret[name] = secret_input
        return answers.get(name, "")

    return prompt


FULL_ANSWERS = {
    "NPD_BACKUP_REPOSITORY": "s3:https://s3.example.com/bucket",
    "AWS_ACCESS_KEY_ID": "AKIAEXAMPLEKEY",
    "AWS_SECRET_ACCESS_KEY": "supersecretvalue",
    "RESTIC_PASSWORD": "correct horse battery",
    "NPD_BACKUP_SUCCESS_URL": "https://ping.example.com/{app}",
}
HAS_RESTIC = lambda name: "/usr/bin/restic"  # noqa: E731


def test_setup_writes_backup_env_owner_only(tmp_path):
    paths = Paths.under(tmp_path)
    assert backup_module.setup(paths=paths, prompt=answering(FULL_ANSWERS), which=HAS_RESTIC) == 0
    assert paths.backup_env.stat().st_mode & 0o777 == 0o600
    assert read_env_file(paths.backup_env) == FULL_ANSWERS


def test_setup_keeps_existing_values_on_empty_answers_and_shows_them_masked(tmp_path):
    paths = Paths.under(tmp_path)
    write_env_file(paths.backup_env, FULL_ANSWERS)
    asked: dict = {}
    assert backup_module.setup(paths=paths, prompt=answering({}, asked), which=HAS_RESTIC) == 0
    assert read_env_file(paths.backup_env) == FULL_ANSWERS
    assert "s3:https://s3.example.com/bucket" in asked["NPD_BACKUP_REPOSITORY"]
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "RESTIC_PASSWORD"):
        assert f"****{FULL_ANSWERS[key][-4:]}" in asked[key]
        assert FULL_ANSWERS[key] not in asked[key]


def test_setup_generates_a_password_when_asked(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    answers = {**FULL_ANSWERS, "RESTIC_PASSWORD": "generate"}
    assert backup_module.setup(paths=paths, prompt=answering(answers), which=HAS_RESTIC) == 0
    password = read_env_file(paths.backup_env)["RESTIC_PASSWORD"]
    assert len(password) >= 32 and password != "generate"
    out = capsys.readouterr().out
    assert password in out and "password manager" in out


def test_setup_rejects_a_success_url_without_app_placeholder(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    replies = iter(["https://ping.example.com/fixed", "https://ping.example.com/{app}"])

    def prompt(name, description, *, secret_input):
        if name == "NPD_BACKUP_SUCCESS_URL":
            return next(replies)
        return FULL_ANSWERS[name]

    assert backup_module.setup(paths=paths, prompt=prompt, which=HAS_RESTIC) == 0
    assert "{app}" in capsys.readouterr().err
    assert read_env_file(paths.backup_env)["NPD_BACKUP_SUCCESS_URL"] == "https://ping.example.com/{app}"


def test_setup_allows_no_success_url(tmp_path):
    paths = Paths.under(tmp_path)
    answers = {**FULL_ANSWERS, "NPD_BACKUP_SUCCESS_URL": ""}
    assert backup_module.setup(paths=paths, prompt=answering(answers), which=HAS_RESTIC) == 0
    assert "NPD_BACKUP_SUCCESS_URL" not in read_env_file(paths.backup_env)


def test_setup_hides_only_the_secrets_as_they_are_typed(tmp_path):
    paths = Paths.under(tmp_path)
    secret: dict = {}
    assert backup_module.setup(
        paths=paths, prompt=answering(FULL_ANSWERS, secret=secret), which=HAS_RESTIC
    ) == 0
    assert secret == {
        "NPD_BACKUP_REPOSITORY": False,
        "AWS_ACCESS_KEY_ID": True,
        "AWS_SECRET_ACCESS_KEY": True,
        "RESTIC_PASSWORD": True,
        "NPD_BACKUP_SUCCESS_URL": False,
    }


def test_cli_prompt_shows_what_is_typed_unless_it_is_secret(monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda text: "visible")
    monkeypatch.setattr(cli.getpass, "getpass", lambda text: "hidden")
    assert cli._prompt("NPD_BACKUP_REPOSITORY", "repository", secret_input=False) == "visible"
    assert cli._prompt("RESTIC_PASSWORD", "password", secret_input=True) == "hidden"
    assert cli._prompt("COLLECTION_PASSWORD", "password") == "hidden"


def test_cli_prompt_refuses_without_a_terminal_even_for_a_visible_value(monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    with pytest.raises(ValueError, match="no terminal"):
        cli._prompt("NPD_BACKUP_REPOSITORY", "repository", secret_input=False)


def test_setup_says_how_to_install_restic_when_missing(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    assert backup_module.setup(paths=paths, prompt=answering(FULL_ANSWERS), which=lambda n: None) == 1
    assert "apt install restic" in capsys.readouterr().err
    assert not paths.backup_env.exists()


def test_cli_backup_setup_takes_the_npd_lock(tmp_path, monkeypatch):
    held = []
    from contextlib import contextmanager

    @contextmanager
    def fake_exclusive(path):
        held.append(path)
        yield

    monkeypatch.setattr(cli, "exclusive", fake_exclusive)
    monkeypatch.setattr(backup_module, "setup", lambda **kw: 0)
    assert cli.main(["--root", str(tmp_path), "backup", "setup"]) == 0
    assert held == [Paths.under(tmp_path).lock_file]


def test_backup_records_a_dot_dot_path_normalised(tmp_path):
    outside = tmp_path / "apps/coach-data"
    outside.mkdir(parents=True)
    (outside / "f.txt").write_text("x")
    config = parse_config(TOML.replace('paths = ["$NPD_DATA_DIR"]', 'paths = ["$NPD_DATA_DIR", "../coach-data"]'), repo_name="coach")
    paths = set_up(tmp_path)
    seen = {}

    class Inspecting(RecordingRunner):
        def run(self, argv, **kw):
            if argv[:2] == ["restic", "backup"]:
                seen["manifest"] = json.loads((Path(argv[4]) / MANIFEST_NAME).read_text())
                seen["argv"] = list(argv)
            return super().run(argv, **kw)

    assert backup(paths, Inspecting(), config=config) == 0
    assert str(outside) in seen["manifest"]["paths"]
    assert str(outside) in seen["argv"]
    assert not any(".." in p for p in seen["manifest"]["paths"])
