import json
import os
import shutil
import stat
from datetime import datetime
from pathlib import Path

import pytest

from npd import backup, envfile, releases, render, restore
from npd.appdata import MANIFEST
from npd.config import parse_config
from tests.test_backup import CONFIG, NOW, TOML, fake, make_db, rows  # noqa: F401

WHEN = datetime(2026, 11, 8, 9, 30)


@pytest.fixture
def app(fake):  # noqa: F811
    """The app, live, and backed up once."""
    deploy(fake)
    assert backup.run_backup(CONFIG, fake.server, now=lambda: NOW, ping=lambda url: None) == 0
    return fake


def deploy(fake, toml=TOML):  # noqa: F811
    commit = fake.commit("coach", {"npd.toml": toml, "x": str(len(fake.calls))})

    def archive(to):
        fake.run(["git", "-C", str(fake.origins / "coach"), "archive", "-o", str(to), commit])

    release, _ = releases.build("coach", commit, toml, archive, [], fake.server)
    config = parse_config(toml, repo_name="coach")
    values = render.settings_values(
        config, port=None if config.is_static else 8200, commit=commit,
        data_dir=fake.paths.data_dir("coach"), site="https://example.com",
    )  # fmt: skip
    assert releases.switch(releases.finish(release, values), fake.server)


def put_back(app, *, yes=True, **kwargs):
    app.asked = []

    def confirm(question):
        app.asked.append(question)
        return yes

    return restore.restore(
        "coach", app.server, **{"confirm": confirm, "now": lambda: WHEN, **kwargs}
    )


def change(app):
    (app.data / "notes.txt").write_text("changed")
    (app.data / "added.txt").write_text("new")
    make_db(app.data / "coach.db", ["c"])
    (app.data / "coach.db-wal").write_text("live")


def aside(app):
    return app.paths.work_dir("coach") / "before-restore-2026-11-08T093000"


def snapshot(app, files: dict, manifest: dict | None, at="srv/npd/work/coach/backup"):
    """Replace the newest snapshot by one with these files, by whole path."""
    where = app.restic.folder / "made"
    for path, text in files.items():
        file = where / path.lstrip("/")
        file.parent.mkdir(parents=True, exist_ok=True)
        if callable(text):
            text(file)
        else:
            file.write_text(text)
    if manifest:
        (where / at).mkdir(parents=True, exist_ok=True)
        (where / at / MANIFEST).write_text(json.dumps(manifest))
    app.restic.repositories["s3:https://x/b/coach"].append(where)


def untouched(app):
    return (
        (app.data / "notes.txt").read_text() == "hello"
        and "coach" in app.running
        and not aside(app).exists()
        and not (app.paths.app("coach") / "restoring").exists()
    )


def test_a_restore_puts_the_snapshot_back_and_moves_what_was_there_aside(app):
    change(app)
    assert put_back(app) == 0
    assert sorted(p.name for p in app.data.iterdir()) == ["coach.db", "notes.txt"]
    assert (app.data / "notes.txt").read_text() == "hello"
    assert rows(app.data / "coach.db") == ["a", "b"]
    assert sorted(p.name for p in aside(app).iterdir()) == [
        "added.txt", "coach.db", "coach.db-wal", "notes.txt",
    ]  # fmt: skip
    assert (aside(app) / "notes.txt").read_text() == "changed"
    assert not (app.paths.app("coach") / "restoring").exists()


def test_the_app_is_stopped_while_its_data_is_swapped_and_started_after(app, capsys):
    app.requests.clear()
    put_back(app)
    assert app.requests == ["stop npd-app@coach.service", "start npd-app@coach.service"]
    swap = next(c for c in app.calls if c[-1] == "swap")
    assert swap[:4] == ["sudo", "-n", "-u", "npd-coach"]
    assert str(aside(app)) in capsys.readouterr().out


def test_the_app_can_read_what_npd_fetched_and_restored_files_are_private(app):
    (app.data / "notes.txt").chmod(0o600)
    backup.run_backup(CONFIG, app.server, now=lambda: NOW, ping=lambda url: None)
    seen = {}

    def confirm(question):
        file = next((app.paths.app("coach") / "restoring").rglob("notes.txt"))
        seen["file"], seen["folder"] = file.stat().st_mode, file.parent.stat().st_mode
        return True

    assert put_back(app, confirm=confirm) == 0
    assert seen["file"] & stat.S_IROTH and seen["folder"] & stat.S_IXOTH
    assert stat.S_IMODE((app.data / "notes.txt").stat().st_mode) == 0o600


def test_what_sqlite_keeps_beside_a_database_is_moved_aside_with_it(app):
    """Its -wal would otherwise be replayed onto the older database."""
    toml = TOML.replace('paths = ["$NPD_DATA_DIR"]', 'paths = ["$NPD_DATA_DIR/notes.txt"]')
    backup.run_backup(
        parse_config(toml, repo_name="coach"), app.server, now=lambda: NOW, ping=lambda url: None
    )
    change(app)
    assert put_back(app) == 0
    assert sorted(p.name for p in app.data.iterdir()) == ["added.txt", "coach.db", "notes.txt"]
    assert (aside(app) / "coach.db-wal").read_text() == "live"
    assert rows(app.data / "coach.db") == ["a", "b"]


def test_the_question_shows_both_sides_and_no_changes_nothing(app):
    (app.data / "added.txt").write_text("new")
    assert put_back(app, yes=False) == 1
    assert "3 files" in app.asked[0] and "2 files" in app.asked[0]
    assert str(aside(app)) in app.asked[0]
    assert untouched(app)


def test_a_restore_without_a_terminal_is_refused(app, capsys):
    def confirm(question):
        raise restore.NoTerminal

    assert put_back(app, confirm=confirm) == 1
    assert "Nothing was changed" in capsys.readouterr().err
    assert untouched(app)


def test_the_question_says_when_npd_toml_names_other_things_now(app):
    deploy(app, TOML.replace('paths = ["$NPD_DATA_DIR"]', 'paths = ["$NPD_DATA_DIR/notes.txt"]'))
    put_back(app, yes=False)
    assert "now names other things" in app.asked[0]


@pytest.mark.parametrize("id", ["--help", "ABC", "latest x"])
def test_something_that_is_not_a_snapshot_is_refused(app, id):
    assert put_back(app, snapshot=id) == 1
    assert untouched(app)


def test_a_failed_fetch_changes_nothing(app, capsys):
    app.restic.fail = "restore"
    assert put_back(app) == 1
    assert "no network" in capsys.readouterr().err
    assert untouched(app)


def test_a_restore_to_a_folder_leaves_the_app_alone(app, tmp_path):
    change(app)
    look = tmp_path / "look"
    assert put_back(app, to=look, yes=False) == 0
    assert app.asked == []
    assert (look / "notes.txt").read_text() == "hello"
    assert stat.S_IMODE(look.stat().st_mode) == 0o700
    assert (app.data / "notes.txt").read_text() == "changed"
    assert put_back(app, to=look) == 1  # never over what is there
    assert put_back(app, to=Path("old")) == 1


def test_a_running_backup_refuses_the_restore_with_the_app_still_running(app):
    with backup.only_backup_of("coach", app.paths):
        assert put_back(app) == 1
    assert untouched(app)


def test_a_restore_that_fails_partway_says_where_everything_is(app, capsys, monkeypatch):
    change(app)
    real = app.run

    def run(argv, **kwargs):
        if argv[-1] == "swap":
            shutil.rmtree(app.paths.app("coach") / "restoring")
        return real(argv, **kwargs)

    monkeypatch.setattr(app, "run", run)
    assert put_back(app) == 1
    error = capsys.readouterr().err
    assert str(aside(app)) in error and "left stopped" in error
    assert (aside(app) / "notes.txt").read_text() == "changed"
    assert "coach" not in app.running


def test_a_static_app_is_restored_without_stopping_anything(app):
    deploy(app, TOML.replace('[service]\nstart = "run"\n', '').replace(
        'name = "coach"', 'name = "coach"\ntype = "static"\n[build]\noutput = "."'))  # fmt: skip
    app.requests.clear()
    assert put_back(app) == 0
    assert app.requests == []


def test_an_app_that_is_not_here_has_to_be_deployed_first(app, capsys):
    assert restore.restore("other", app.server, confirm=lambda q: True) == 1
    assert "deploy it first" in capsys.readouterr().err


# --- what a snapshot may hold -----------------------------------------------

V2 = {"version": 2, "app": "coach", "paths": ["."], "sqlite": []}
AT = "srv/npd/work/coach/backup"


@pytest.mark.parametrize("files, manifest", [
    ({f"{AT}/data/x": "x"}, None),
    ({f"{AT}/data/x": "x"}, V2 | {"version": 3}),
    ({f"{AT}/data/x": "x"}, V2 | {"paths": ["../x"]}),
    ({f"{AT}/data/x": "x"}, V2 | {"paths": ["/etc"]}),
    ({f"{AT}/data/x": "x"}, V2 | {"paths": ["missing"]}),
    ({f"{AT}/data/x": "x"}, V2 | {"paths": 3}),
    ({f"{AT}/data/x": "x"}, {"version": 2}),
    ({f"{AT}/data": lambda f: f.symlink_to("/etc")}, V2),
    ({f"{AT}/data/a": lambda f: f.symlink_to("/etc")}, V2 | {"paths": ["a/passwd"]}),
])  # fmt: skip
def test_a_snapshot_npd_cannot_trust_is_refused_before_anything_changes(app, files, manifest, capsys):
    snapshot(app, files, manifest)
    assert put_back(app) == 1
    assert "Nothing was changed" in capsys.readouterr().err
    assert untouched(app)


def test_a_manifest_that_is_a_link_is_not_read(app, tmp_path):
    (tmp_path / "other").write_text(json.dumps(V2))
    link = lambda f: f.symlink_to(tmp_path / "other")  # noqa: E731
    snapshot(app, {f"{AT}/data/x": "x", f"{AT}/{MANIFEST}": link}, None)
    assert put_back(app) == 1


def test_a_link_in_the_data_is_restored_as_a_link(app):
    os.symlink("/etc/hostname", app.data / "link")
    backup.run_backup(CONFIG, app.server, now=lambda: NOW, ping=lambda url: None)
    assert put_back(app) == 0
    assert os.readlink(app.data / "link") == "/etc/hostname"


def test_a_file_of_the_app_called_like_the_manifest_is_only_data(app):
    (app.data / MANIFEST).write_text("mine")
    backup.run_backup(CONFIG, app.server, now=lambda: NOW, ping=lambda url: None)
    assert put_back(app) == 0
    assert (app.data / MANIFEST).read_text() == "mine"


# --- snapshots of an older npd ----------------------------------------------

OLD = "/home/me/.local/state/npd/backup/coach/staging"


def old_manifest(paths, sqlite=()):
    return {
        "version": 1, "app": "coach", "paths": paths,
        "sqlite": [{"original": o, "staged": s} for o, s in sqlite],
    }  # fmt: skip


@pytest.mark.parametrize("home", ["/home/me/app-data/coach", "/coach"])
def test_an_older_snapshot_goes_into_todays_data_folder(app, home):
    snapshot(
        app,
        {f"{home}/notes.txt": "old", f"{home}/photos/1": "one",
         f"{home}/coach.db-wal": "torn", f"{OLD}/sqlite/0-coach.db": lambda f: make_db(f, ["old"])},
        old_manifest([home], [(f"{home}/coach.db", "sqlite/0-coach.db")]), at=OLD.lstrip("/"),
    )  # fmt: skip
    assert put_back(app) == 0
    assert sorted(p.name for p in app.data.iterdir()) == ["coach.db", "notes.txt", "photos"]
    assert (app.data / "photos/1").read_text() == "one"
    assert rows(app.data / "coach.db") == ["old"]


def test_an_older_snapshot_of_separate_things_restores_only_those(app):
    home = "/home/me/app-data/coach"
    snapshot(
        app,
        {f"{home}/photos/1": "one", f"{OLD}/sqlite/0-coach.db": lambda f: make_db(f, ["old"])},
        old_manifest([f"{home}/photos"], [(f"{home}/coach.db", "sqlite/0-coach.db")]),
        at=OLD.lstrip("/"),
    )
    assert put_back(app) == 0
    assert (app.data / "photos/1").read_text() == "one"
    assert rows(app.data / "coach.db") == ["old"]
    assert (app.data / "notes.txt").read_text() == "hello"


def test_an_older_snapshot_of_a_folder_not_named_after_the_app_says_to_do_it_by_hand(app, capsys):
    snapshot(app, {"/blog-data/x": "x"}, old_manifest(["/blog-data"]), at=OLD.lstrip("/"))
    assert put_back(app) == 1
    assert "by hand" in capsys.readouterr().err
    assert untouched(app)


def test_an_older_snapshot_with_a_link_in_the_way_is_refused(app):
    home = "/home/me/app-data/coach"
    snapshot(
        app,
        {f"{home}/sub": lambda f: f.symlink_to("/etc"), f"{OLD}/sqlite/0-x.db": "x"},
        old_manifest([home], [(f"{home}/sub/x.db", "sqlite/0-x.db")]), at=OLD.lstrip("/"),
    )  # fmt: skip
    assert put_back(app) == 1
    assert untouched(app)


# --- listing and the hint ---------------------------------------------------


def test_backups_are_listed_newest_first(app, capsys):
    backup.run_backup(CONFIG, app.server, now=lambda: NOW, ping=lambda url: None)
    capsys.readouterr()
    assert restore.list_backups("coach", app.server) == 0
    lines = capsys.readouterr().out.splitlines()
    newest, oldest = [datetime.fromisoformat(line.split("  ", 1)[1]) for line in lines]
    assert newest > oldest


def test_listing_backups_says_what_is_wrong(app, capsys):
    app.restic.fail = "snapshots"
    assert restore.list_backups("coach", app.server) == 1
    assert "no network" in capsys.readouterr().err


def test_an_app_with_backups_and_no_data_gets_a_hint_and_never_an_error(app):
    assert restore.hint(CONFIG, app.server) is None
    shutil.rmtree(app.data)
    app.data.mkdir()
    assert "npd restore coach" in restore.hint(CONFIG, app.server)
    app.restic.fail = "snapshots"
    assert restore.hint(CONFIG, app.server) is None


# --- with restic itself -----------------------------------------------------


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed")
def test_a_round_trip_with_real_restic(fake, tmp_path):  # noqa: F811
    envfile.write(
        fake.paths.backup_env,
        {"NPD_BACKUP_REPOSITORY": str(tmp_path / "repo"), "RESTIC_PASSWORD": "correct horse"},
    )
    fake.restic = None
    deploy(fake)
    for _ in range(2):
        assert backup.run_backup(CONFIG, fake.server, now=lambda: NOW) == 0
    change(fake)
    assert put_back(fake) == 0
    assert sorted(p.name for p in fake.data.iterdir()) == ["coach.db", "notes.txt"]
    assert rows(fake.data / "coach.db") == ["a", "b"]
    assert (aside(fake) / "added.txt").read_text() == "new"


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed")
def test_a_snapshot_of_an_older_npd_from_real_restic(fake, tmp_path):  # noqa: F811
    repository = {"NPD_BACKUP_REPOSITORY": str(tmp_path / "repo"), "RESTIC_PASSWORD": "correct horse"}
    envfile.write(fake.paths.backup_env, repository)
    fake.restic = None
    deploy(fake)
    home, staging = tmp_path / "app-data/coach", tmp_path / "state/coach/staging"
    (staging / "sqlite").mkdir(parents=True)
    home.mkdir(parents=True)
    (home / "notes.txt").write_text("old")
    make_db(staging / "sqlite/0-coach.db", ["old"])
    manifest = old_manifest([str(home)], [(f"{home}/coach.db", "sqlite/0-coach.db")])
    (staging / MANIFEST).write_text(json.dumps(manifest))
    env = restore.restic.restic_env("coach", fake.paths)
    restore.restic.ensure_repository(env, runner=fake)
    restore.restic.run(["backup", "--tag", "npd", str(staging), str(home)], env, runner=fake)
    assert put_back(fake) == 0
    assert (fake.data / "notes.txt").read_text() == "old"
    assert rows(fake.data / "coach.db") == ["old"]
