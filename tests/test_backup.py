import json
import os
import shutil
import sqlite3
import stat
from datetime import datetime, timedelta, timezone

import pytest

from npd import appdata, backup, envfile, restic
from npd.appdata import MANIFEST
from npd.config import parse_config
from tests.fake import FakeRestic, FakeServer

TOML = """
[app]
name = "coach"
[service]
start = "run"
[nginx]
path = "/coach/"
[backup]
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/coach.db"]
"""
CONFIG = parse_config(TOML, repo_name="coach")
NOW = datetime(2026, 11, 8, 3, 15, tzinfo=timezone.utc)
EARLIER = NOW - timedelta(days=1)


def make_db(file, rows=("a", "b")):
    con = sqlite3.connect(file)
    con.execute("create table if not exists t (v text)")
    con.executemany("insert into t values (?)", [(r,) for r in rows])
    con.commit()
    con.close()


def rows(file):
    con = sqlite3.connect(file)
    found = [r for (r,) in con.execute("select v from t order by v")]
    con.close()
    return found


@pytest.fixture
def fake(tmp_path, monkeypatch):
    fake = FakeServer(tmp_path, monkeypatch)
    fake.run(["sudo", "-n", "/usr/local/sbin/npd-root", "start", "npd-user@coach.service"])
    fake.data = fake.paths.data_dir("coach")
    make_db(fake.data / "coach.db")
    (fake.data / "notes.txt").write_text("hello")
    envfile.write(
        fake.paths.backup_env, {"NPD_BACKUP_REPOSITORY": "s3:https://x/b/", "RESTIC_PASSWORD": "pw"}
    )
    fake.restic = FakeRestic(tmp_path / "restic")
    return fake


def run(fake, config=CONFIG, *, now=NOW, ping=lambda url: None):
    return backup.run_backup(config, fake.server, now=lambda: now, ping=ping)


def copy_of(fake):
    return fake.paths.work_dir("coach") / "backup"


def sent(fake):
    """The newest snapshot's staged tree."""
    return fake.restic.repositories["s3:https://x/b/coach"][-1] / copy_of(fake).relative_to("/")



def test_a_backup_sends_a_safe_copy_of_each_database_and_says_what_it_holds(fake):
    (fake.data / "coach.db-wal").write_text("live")
    assert run(fake) == 0
    names = sorted(p.name for p in (sent(fake) / "data").iterdir())
    assert names == ["coach.db", "notes.txt"]
    assert rows(sent(fake) / "data/coach.db") == ["a", "b"]
    assert json.loads((sent(fake) / MANIFEST).read_text()) == {
        "version": 2, "app": "coach", "paths": ["."], "sqlite": ["coach.db"],
    }  # fmt: skip


def test_rows_still_only_in_the_wal_are_in_the_backup(fake):
    con = sqlite3.connect(fake.data / "coach.db")
    con.execute("pragma journal_mode=wal")
    con.execute("insert into t values ('new')")
    con.commit()
    assert run(fake) == 0
    con.close()
    assert rows(sent(fake) / "data/coach.db") == ["a", "b", "new"]


def test_the_copy_is_made_by_the_app_and_sent_by_npd_which_alone_has_the_password(fake):
    run(fake)
    stage = next(c for c in fake.calls if c[-1] == "stage")
    assert stage[:4] == ["sudo", "-n", "-u", "npd-coach"]
    assert all(env["RESTIC_PASSWORD"] == "pw" for env in fake.restic.envs)
    assert not any("pw" in arg for call in fake.calls for arg in call)


def test_npd_can_read_the_copy_of_a_private_file(fake):
    (fake.data / "notes.txt").chmod(0o600)
    run(fake)
    assert stat.S_IMODE((sent(fake) / "data/notes.txt").stat().st_mode) & 0o040


def test_the_copy_is_gone_afterwards_even_when_sending_it_fails(fake):
    run(fake)
    assert list(copy_of(fake).iterdir()) == []
    fake.restic.fail = "backup"
    assert run(fake) == 1
    assert list(copy_of(fake).iterdir()) == []


def test_what_a_killed_backup_left_is_not_in_the_next_one(fake):
    (copy_of(fake) / "data").mkdir(parents=True)
    (copy_of(fake) / "data/old.txt").write_text("old")
    run(fake)
    assert not (sent(fake) / "data/old.txt").exists()


def test_a_repository_is_made_once_and_pruned_every_time(fake):
    run(fake)
    run(fake)
    commands = [c[0] for c in fake.restic.calls]
    assert commands == ["cat", "init", "backup", "forget", "cat", "backup", "forget"]
    assert fake.restic.calls[3] == [
        "forget", "--prune", "--group-by", "tags",
        "--keep-daily", "7", "--keep-weekly", "4", "--keep-monthly", "12",
    ]  # fmt: skip


def test_restic_ignores_settings_from_the_shell(fake, monkeypatch):
    monkeypatch.setenv("RESTIC_REPOSITORY_FILE", "/elsewhere")
    monkeypatch.setenv("AWS_PROFILE", "other")
    env = restic.restic_env("coach", fake.paths)
    assert "RESTIC_REPOSITORY_FILE" not in env and "AWS_PROFILE" not in env
    assert env["RESTIC_REPOSITORY"] == "s3:https://x/b/coach"


def test_a_good_backup_is_recorded_and_pings_the_apps_url(fake):
    values = envfile.read(fake.paths.backup_env)
    envfile.write(fake.paths.backup_env, values | {"NPD_BACKUP_SUCCESS_URL": "https://p/{app}"})
    pinged = []
    assert run(fake, ping=pinged.append) == 0
    assert pinged == ["https://p/coach"]
    assert backup.last_success("coach", fake.paths) == NOW


def test_a_failed_ping_is_only_a_warning(fake, capsys):
    values = envfile.read(fake.paths.backup_env)
    envfile.write(fake.paths.backup_env, values | {"NPD_BACKUP_SUCCESS_URL": "https://p/{app}"})

    def ping(url):
        raise OSError("down")

    assert run(fake, ping=ping) == 0
    assert "warning" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["init", "backup", "forget"])
def test_a_failed_backup_keeps_the_last_success_and_records_why(fake, command):
    run(fake, now=EARLIER)
    if command == "init":
        fake.restic.repositories.clear()
    fake.restic.fail = command
    assert run(fake) == 1
    assert backup.last_success("coach", fake.paths) == EARLIER
    assert "no network" in backup.health(CONFIG, fake.server, NOW)


def test_a_missing_path_fails_before_anything_is_sent(fake, capsys):
    (fake.data / "coach.db").unlink()
    assert run(fake) == 1
    assert "coach.db is missing" in capsys.readouterr().err
    assert fake.restic.calls == []


def test_a_file_that_is_not_a_database_fails_the_backup(fake, capsys):
    (fake.data / "coach.db").write_text("x" * 5000)
    assert run(fake) == 1
    assert "SQLite" in capsys.readouterr().err


def test_a_server_without_backup_settings_says_what_to_run(fake, capsys):
    fake.paths.backup_env.unlink()
    assert run(fake) == 1
    assert "npd backup setup" in capsys.readouterr().err
    assert "npd backup setup" in backup.not_set_up("coach", fake.paths)


def test_a_second_backup_at_once_is_refused_and_not_recorded(fake, capsys):
    with backup.only_backup_of("coach", fake.paths):
        assert run(fake) == 1
    assert "already running" in capsys.readouterr().err
    assert backup.last_success("coach", fake.paths) is None
    assert run(fake) == 0


def test_an_app_without_backup_has_nothing_to_do(fake, capsys):
    config = parse_config(TOML.split("[backup]")[0], repo_name="coach")
    assert run(fake, config) == 0
    assert backup.health(config, fake.server, NOW) is None
    assert fake.restic.calls == []


def test_health_warns_of_an_old_backup_and_of_none(fake):
    assert backup.health(CONFIG, fake.server, NOW)
    run(fake)
    assert backup.health(CONFIG, fake.server, NOW + timedelta(hours=47)) is None
    assert backup.health(CONFIG, fake.server, NOW + timedelta(hours=49))


def test_a_damaged_status_counts_as_no_backup(fake):
    run(fake)
    next(fake.paths.backup_status.glob("coach.json")).write_text("{")
    assert backup.last_success("coach", fake.paths) is None


def test_nothing_to_save_is_true_only_while_everything_declared_is_missing_or_empty(fake):
    assert not backup.nothing_to_save(CONFIG, fake.server)
    shutil.rmtree(fake.data)
    assert backup.nothing_to_save(CONFIG, fake.server)
    fake.data.mkdir()
    assert backup.nothing_to_save(CONFIG, fake.server)


def test_a_named_path_is_relative_to_the_data_folder_however_it_is_written():
    toml = TOML.replace('paths = ["$NPD_DATA_DIR"]', 'paths = ["${NPD_DATA_DIR}/a/./b"]')
    assert backup.places(parse_config(toml, repo_name="coach").backup) == {
        "paths": ["a/b"], "sqlite": ["coach.db"],
    }  # fmt: skip


# --- setup ------------------------------------------------------------------


def answers(*given):
    left = list(given)
    return lambda key, text, *, secret_input: left.pop(0)


def set_up(fake, *given):
    return backup.setup(paths=fake.paths, prompt=answers(*given), which=lambda name: name)


def test_setup_writes_a_file_only_npd_can_read(fake):
    fake.paths.backup_env.unlink()
    assert set_up(fake, "s3:x", "id", "key", "pw", "") == 0
    assert stat.S_IMODE(fake.paths.backup_env.stat().st_mode) == 0o600
    assert envfile.read(fake.paths.backup_env)["AWS_SECRET_ACCESS_KEY"] == "key"


def test_setup_keeps_what_is_there_on_an_empty_answer(fake):
    assert set_up(fake, "", "id", "key", "", "") == 0
    assert envfile.read(fake.paths.backup_env)["RESTIC_PASSWORD"] == "pw"


def test_setup_can_make_the_password(fake, capsys):
    set_up(fake, "", "id", "key", "generate", "")
    password = envfile.read(fake.paths.backup_env)["RESTIC_PASSWORD"]
    assert len(password) > 30 and password in capsys.readouterr().out


def test_setup_asks_again_for_a_url_that_every_app_would_share(fake, capsys):
    set_up(fake, "", "id", "key", "", "https://p/one", "https://p/{app}")
    assert envfile.read(fake.paths.backup_env)["NPD_BACKUP_SUCCESS_URL"] == "https://p/{app}"
    assert "{app}" in capsys.readouterr().err


def test_every_folder_of_the_copy_passes_its_group_on(tmp_path, monkeypatch):
    """The group is npd's. A database copied into a folder without it belongs to the
    app alone, and npd can't read it to send it."""
    # As Linux does for a user who isn't in the folder's group, as an app's is not.
    chmod = os.chmod
    monkeypatch.setattr(os, "chmod", lambda path, mode: chmod(path, mode & ~stat.S_ISGID))
    data, to = tmp_path / "data", tmp_path / "copy"
    (data / "sub").mkdir(parents=True)
    make_db(data / "sub/coach.db")
    to.mkdir()
    chmod(to, 0o2770)
    appdata.stage({"app": "coach", "data": str(data), "to": str(to), "paths": ["."], "sqlite": ["sub/coach.db"]})
    for folder in (to / "data", to / "data/sub"):
        assert folder.stat().st_mode & stat.S_ISGID, folder
