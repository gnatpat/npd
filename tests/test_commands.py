import subprocess
import sys

import pytest

from npd import backup, commands, envfile, releases, server_cli, systemd
from npd.config import ConfigError
from npd.releases import DeployFailed
from npd.repos import Refused
from tests.fake import FakeRestic, FakeServer, Killed

TOML = """
[app]
name = "garden"
[build]
steps = ["cp message built"]
[service]
start = "run"
[nginx]
path = "/garden/"
"""
SECRETS = TOML + """
[secrets]
API_KEY = "the key from the provider"
TOKEN = { description = "made here", command = "echo tok-123" }
"""
BACKUP = TOML + '[backup]\npaths = ["$NPD_DATA_DIR"]\n'


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.delenv("NPD_ANNOTATE", raising=False)
    fake = FakeServer(tmp_path, monkeypatch)
    fake.restic = FakeRestic(tmp_path / "restic")
    return fake


def commit(fake, toml=TOML, repo="garden", **files):
    return fake.commit(repo, {"npd.toml": toml, "message": f"hello {len(fake.calls)}", **files})


def push(fake, id=None, repo="garden", prompt=None):
    id = id or fake.git(repo, "rev-parse", "HEAD")
    return commands.deploy(f"github.com/me/{repo}", id, push=True, prompt=prompt, server=fake.server)


def by_hand(fake, target="garden", id=None, prompt=None):
    return commands.deploy(target, id, push=False, prompt=prompt, server=fake.server)


def remove(fake, *, purge=False, yes=True):
    fake.asked = []

    def confirm(question):
        fake.asked.append(question)
        return yes

    return commands.remove("garden", purge=purge, confirm=confirm, server=fake.server)


def live(fake, app="garden"):
    release = releases.live(app, fake.server)
    return release and release.commit


def data(fake):
    return fake.paths.data_dir("garden")


def secrets(fake):
    return envfile.read(fake.paths.secrets_file("garden"))


def with_backups(fake):
    envfile.write(fake.paths.backup_env, {"NPD_BACKUP_REPOSITORY": "s3:x", "RESTIC_PASSWORD": "pw"})
    commit(fake, BACKUP)
    assert push(fake) == 0
    (data(fake) / "note").write_text("hello")


# --- deploying --------------------------------------------------------------


def test_the_first_push_installs_an_app(fake, capsys):
    id = commit(fake)
    assert push(fake) == 0
    assert live(fake) == id and fake.running == {"garden": id[:12]}
    assert "https://example.com/garden/" in capsys.readouterr().out
    assert fake.paths.repo_file("garden").read_text() == "github.com/me/garden\n"


def test_a_second_push_replaces_the_first_and_keeps_it_to_go_back_to(fake):
    ids = []
    for _ in range(3):
        ids.append(commit(fake))
        assert push(fake) == 0
    kept = {p.name for p in fake.paths.releases("garden").iterdir()}
    assert kept == {ids[1][:12], ids[2][:12]}


def test_deploying_what_is_live_does_nothing(fake, capsys):
    commit(fake)
    push(fake)
    fake.requests.clear()
    assert push(fake) == 0
    assert "already live" in capsys.readouterr().out
    assert not any("restart" in r or "npd-build" in r for r in fake.requests)


def test_deploying_what_is_live_starts_it_again_if_it_had_stopped(fake):
    commit(fake)
    push(fake)
    fake.running.clear()
    assert push(fake) == 0
    assert "garden" in fake.running
    assert sum(r == "start npd-build@garden.service" for r in fake.requests) == 1


def test_deploying_an_older_commit_by_hand_uses_the_build_that_was_kept(fake):
    first = commit(fake)
    push(fake)
    commit(fake)
    push(fake)
    fake.requests.clear()
    assert by_hand(fake, id=first[:9]) == 0
    assert live(fake) == first
    assert "start npd-build@garden.service" not in fake.requests
    assert len(list(fake.paths.releases("garden").iterdir())) == 2


def test_a_push_of_an_older_commit_is_refused_also_after_going_back(fake):
    first, second = commit(fake), commit(fake)
    push(fake, second)
    with pytest.raises(Refused, match="older than the live version"):
        push(fake, first)
    by_hand(fake, id=first)
    third = commit(fake)
    push(fake, third)
    by_hand(fake, id=first)
    with pytest.raises(Refused, match="deployed before"):
        push(fake, second)
    assert live(fake) == first


def test_a_push_must_name_a_whole_commit_of_an_allowed_repository(fake):
    id = commit(fake)
    for short in (None, id[:12], "main"):
        with pytest.raises(Refused, match="whole commit"):
            commands.deploy("github.com/me/garden", short, push=True, prompt=None, server=fake.server)
    for address in ("github.com/me-evil/garden", "github.com/you/garden", "evil.com/me/garden"):
        with pytest.raises(Refused, match="allowed_repos"):
            commands.deploy(address, id, push=True, prompt=None, server=fake.server)
    assert not fake.paths.app("garden").exists()


def test_a_commit_that_is_only_on_another_branch_is_refused(fake):
    commit(fake)
    push(fake)
    fake.git("garden", "checkout", "-qb", "other")
    other = commit(fake)
    fake.git("garden", "checkout", "-q", "main")
    with pytest.raises(Refused):
        push(fake, other)


def test_a_commit_that_was_taken_off_the_branch_is_refused_by_hand_too(fake):
    commit(fake)
    push(fake)
    gone = commit(fake)
    push(fake)
    fake.git("garden", "reset", "-q", "--hard", "HEAD~1")
    commit(fake)
    with pytest.raises(Refused, match="not on the default branch"):
        by_hand(fake, id=gone)
    with pytest.raises(Refused, match="rewritten"):
        push(fake)
    assert by_hand(fake) == 0
    commit(fake)
    assert push(fake) == 0


def test_a_repository_cannot_take_another_apps_name_even_after_a_remove(fake):
    commit(fake)
    push(fake)
    first = live(fake)
    commit(fake, repo="weeds")
    with pytest.raises(Refused, match="came from github.com/me/garden"):
        push(fake, repo="weeds")
    assert live(fake) == first
    remove(fake)
    with pytest.raises(Refused, match="came from"):
        push(fake, repo="weeds")
    remove(fake, purge=True)
    assert push(fake, repo="weeds") == 0


def test_two_apps_get_different_ports_and_each_keeps_its_own(fake):
    commit(fake)
    push(fake)
    other = TOML.replace('"garden"', '"weeds"').replace("/garden/", "/weeds/")
    commit(fake, other, repo="weeds")
    push(fake, repo="weeds")
    commit(fake)
    push(fake)
    ports = {app: releases.live(app, fake.server).port for app in ("garden", "weeds")}
    assert ports == {"garden": 8200, "weeds": 8201}


def test_a_port_or_an_address_in_use_is_refused_before_the_build(fake):
    commit(fake)
    push(fake)
    other = TOML.replace('"garden"', '"weeds"')
    commit(fake, other, repo="weeds")
    with pytest.raises(DeployFailed, match="already served by garden"):
        push(fake, repo="weeds")
    commit(fake, other.replace("/garden/", "/weeds/").replace("[nginx]", "port = 8200\n[nginx]"), repo="weeds")
    with pytest.raises(DeployFailed, match="8200 is already used by garden"):
        push(fake, repo="weeds")
    assert not fake.paths.app("weeds").exists()


def test_a_nearly_full_disk_stops_a_deploy_before_the_build(fake, monkeypatch):
    commit(fake)
    monkeypatch.setattr(commands, "MIN_FREE_BYTES", 10**18)
    with pytest.raises(DeployFailed, match="full disk"):
        push(fake)


def test_a_broken_npd_toml_changes_nothing(fake):
    commit(fake)
    push(fake)
    first = live(fake)
    commit(fake, TOML + "[unknown]\n")
    with pytest.raises(ConfigError):
        push(fake)
    assert live(fake) == first and fake.running["garden"] == first[:12]


def test_a_version_that_does_not_answer_is_replaced_by_the_one_before(fake):
    commit(fake)
    push(fake)
    first = live(fake)
    bad = commit(fake, broken="x")
    assert push(fake) == 1
    assert live(fake) == first and fake.running["garden"] == first[:12]
    good = commit(fake, broken=None)
    assert push(fake) == 0
    assert live(fake) == good != bad


def test_a_first_version_that_does_not_answer_is_left_to_look_at(fake):
    id = commit(fake, broken="x")
    assert push(fake) == 1
    assert live(fake) == id


def test_a_deploy_finishes_the_one_that_was_interrupted_first(fake):
    commit(fake)
    push(fake)
    commit(fake)
    fake.requests.clear()
    fake.kill_at = 6  # at the restart
    with pytest.raises(Killed):
        push(fake)
    assert fake.paths.unfinished("garden").exists()
    assert "interrupted" in commands.list_apps(fake.server)[0].note
    fake.kill_at = None
    assert push(fake) == 0
    assert not fake.paths.unfinished("garden").exists()


@pytest.mark.parametrize("broken, code", [(False, 0), (True, 1)])
def test_a_restart_finishes_a_deploy_that_was_interrupted(fake, broken, code):
    """It would otherwise leave an app down on a version that was never confirmed."""
    good = commit(fake)
    push(fake)
    new = commit(fake, **({"broken": ""} if broken else {}))
    fake.requests.clear()
    fake.kill_at = 6  # at the restart
    with pytest.raises(Killed):
        push(fake)
    fake.kill_at = None
    assert commands.restart("garden", fake.server) == code
    assert not fake.paths.unfinished("garden").exists()
    assert live(fake) == (good if broken else new)
    assert fake.running["garden"] == live(fake)[:12]


def test_a_warning_reaches_the_top_of_the_run_on_github(fake, capsys, monkeypatch):
    commit(fake, BACKUP)
    push(fake)
    assert "\nwarning: " in capsys.readouterr().out
    monkeypatch.setenv("NPD_ANNOTATE", "github")
    commit(fake, BACKUP)
    push(fake)
    assert "\n::warning title=npd::" in capsys.readouterr().out


def test_the_nightly_backup_follows_npd_toml(fake):
    commit(fake, BACKUP)
    push(fake)
    assert "npd-backup@garden.timer" in fake.enabled
    commit(fake)
    push(fake)
    assert "npd-backup@garden.timer" not in fake.enabled


def test_an_apps_first_deploy_names_its_after_install_command_without_running_it(fake, capsys):
    toml = TOML.replace('name = "garden"', 'name = "garden"\nafter_install = "invite"')
    commit(fake, toml + '[commands]\ninvite = "echo LINK"\n')
    assert push(fake) == 0
    out = capsys.readouterr().out
    assert "npd run garden invite" in out and "LINK" not in out


# --- secrets ----------------------------------------------------------------


def test_a_push_without_its_secrets_stops_with_a_line_for_each(fake, capsys):
    commit(fake, SECRETS.replace("[secrets]", '[secrets]\nOTHER = "another"'))
    with pytest.raises(DeployFailed) as caught:
        push(fake)
    assert "  npd secret set garden API_KEY\n  npd secret set garden OTHER\n" in str(caught.value)
    assert "TOKEN" not in str(caught.value)
    assert live(fake) is None and not any("npd-build" in r for r in fake.requests)


def test_a_secret_set_before_the_first_push_lets_it_through(fake, capsys):
    id = commit(fake, SECRETS)
    with pytest.raises(DeployFailed):
        push(fake)
    assert commands.set_secret("garden", "API_KEY", prompt=lambda *a: "s3cret", server=fake.server) == 0
    assert push(fake) == 0
    assert live(fake) == id
    assert secrets(fake) == {"API_KEY": "s3cret", "TOKEN": "tok-123"}
    out = capsys.readouterr().out
    assert "s3cret" not in out and "tok-123" not in out


def test_a_person_is_asked_for_a_secret_and_shown_one_that_was_made(fake, capsys, monkeypatch):
    commit(fake, SECRETS)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    asked = []
    assert by_hand(fake, prompt=lambda name, text: asked.append((name, text)) or "s3cret") == 0
    assert asked == [("API_KEY", "the key from the provider")]
    out = capsys.readouterr().out
    assert "TOKEN: tok-123" in out and "s3cret" not in out


def test_a_secret_is_made_once(fake):
    commit(fake, SECRETS.replace("echo tok-123", "date +%N"))
    by_hand(fake, prompt=lambda *a: "x")
    before = secrets(fake)
    commit(fake, SECRETS.replace("echo tok-123", "date +%N"))
    push(fake)
    assert secrets(fake) == before


def test_changing_a_secret_restarts_the_app_only_if_it_uses_it(fake):
    commit(fake, SECRETS)
    by_hand(fake, prompt=lambda *a: "x")
    fake.requests.clear()
    commands.set_secret("garden", "LATER", prompt=lambda *a: "y", server=fake.server)
    assert fake.requests == []
    commands.set_secret("garden", "API_KEY", prompt=lambda *a: "y", server=fake.server)
    assert fake.requests == ["restart npd-app@garden.service"]


@pytest.mark.parametrize("name", ["PORT", "NPD_COMMIT", "a-b", "1X"])
def test_a_name_that_cannot_be_a_secret_is_refused_before_asking(fake, name):
    commit(fake)
    push(fake)
    with pytest.raises(ValueError):
        commands.set_secret("garden", name, prompt=pytest.fail, server=fake.server)


def test_showing_secrets_hides_one_that_was_typed(fake, capsys):
    commit(fake, SECRETS + 'LINK = { description = "x", show = "$NPD_PUBLIC_URL/$LINK" }\n')
    by_hand(fake, prompt=lambda *a: "typed")
    capsys.readouterr()
    commands.show_secrets("garden", fake.server)
    out = capsys.readouterr().out
    assert "API_KEY is hidden" in out and "TOKEN: tok-123" in out
    assert "LINK: https://example.com/garden/typed" in out


# --- looking and running ----------------------------------------------------


def test_list_says_what_is_live_and_how_far_behind_it_is(fake):
    id = commit(fake)
    push(fake)
    commit(fake)
    [app] = commands.list_apps(fake.server, fetch=True)
    assert (app.name, app.port, app.route, app.active) == ("garden", 8200, "/garden/", "active")
    assert (app.commit, app.behind, app.note) == (id[:12], 1, None)


def test_list_says_so_when_there_are_no_apps(capsys):
    assert server_cli._list([]) == 0
    assert capsys.readouterr().out == "No apps yet. `npd init <name>` starts one\n"


def test_an_app_that_cannot_be_read_does_not_hide_the_others(fake):
    commit(fake)
    push(fake)
    commit(fake, TOML.replace('"garden"', '"weeds"').replace("/garden/", "/weeds/"), repo="weeds")
    push(fake, repo="weeds")
    (releases.live("garden", fake.server).folder / "npd.toml").write_text("[")
    first, second = commands.list_apps(fake.server)
    assert first.note.startswith("error:") and second.active == "active"


def test_diff_shows_the_commits_and_settings_a_deploy_would_bring(fake, capsys):
    commit(fake)
    push(fake)
    fake.commit("garden", {"npd.toml": TOML + '[env]\nCOLOUR = "red"\n'}, "paint it")
    fake.requests.clear()
    capsys.readouterr()
    assert commands.diff("garden", fake.server) == 0
    out = capsys.readouterr().out
    assert "paint it" in out and '+COLOUR="red"' in out
    assert fake.requests == []


def test_an_unknown_app_is_named(fake):
    for call in (
        lambda: commands.diff("nope", fake.server),
        lambda: commands.restart("nope", fake.server),
        lambda: commands.run_command("nope", None, [], server=fake.server),
        lambda: commands.logs("nope", follow=False, build=False, server=fake.server),
        lambda: commands.remove("nope", purge=True, confirm=pytest.fail, server=fake.server),
    ):
        with pytest.raises(ValueError, match="no app 'nope'"):
            call()


def test_a_command_runs_as_the_app_with_its_settings_and_arguments(fake, monkeypatch, capfd):
    commit(fake, SECRETS + '[commands]\nsay = "echo $PORT $API_KEY"\n')
    by_hand(fake, prompt=lambda *a: "s3cret")
    seen = []

    def call(argv, **kwargs):
        seen.append(argv)
        return subprocess.run(argv[argv.index("--") + 1 :], **kwargs).returncode

    monkeypatch.setattr(subprocess, "call", call)
    capfd.readouterr()
    assert commands.run_command("garden", "say", ["a b", "$(id)"], server=fake.server) == 0
    assert capfd.readouterr().out == "8200 s3cret a b $(id)\n"
    assert seen[0][:5] == ["sudo", "-n", "-u", "npd-garden", "--preserve-env=API_KEY,TOKEN"]
    assert not any("s3cret" in arg for arg in seen[0])
    with pytest.raises(ValueError, match="say"):
        commands.run_command("garden", "sya", [], server=fake.server)


# --- removing ---------------------------------------------------------------


def test_remove_takes_an_app_offline_and_keeps_its_data_and_secrets(fake):
    commit(fake, SECRETS)
    by_hand(fake, prompt=lambda *a: "x")
    (data(fake) / "note").write_text("hello")
    assert remove(fake) == 0
    assert fake.running == {} and fake.served == {} and not any("garden" in u for u in fake.enabled)
    assert live(fake) is None and list(fake.paths.releases("garden").iterdir()) == []
    assert (data(fake) / "note").exists() and secrets(fake)["API_KEY"] == "x"
    with pytest.raises(ValueError, match="already removed"):
        remove(fake)


def test_a_push_after_a_remove_brings_the_app_back_as_it_was(fake):
    id = commit(fake, SECRETS)
    by_hand(fake, prompt=lambda *a: "x")
    (data(fake) / "note").write_text("hello")
    remove(fake)
    assert push(fake, id) == 0
    assert live(fake) == id and (data(fake) / "note").read_text() == "hello"


def test_a_purge_asks_first_and_no_keeps_the_data(fake):
    commit(fake)
    push(fake)
    (data(fake) / "note").write_text("hello")
    assert remove(fake, purge=True, yes=False) == 0
    assert "1 files" in fake.asked[0] and "not backed up anywhere" in fake.asked[0]
    assert (data(fake) / "note").exists()
    assert remove(fake, purge=True) == 0
    assert list(data(fake).iterdir()) == []
    assert not fake.paths.repo_file("garden").exists()


def test_the_last_backup_is_taken_after_the_app_has_stopped(fake, monkeypatch):
    with_backups(fake)
    real, seen = backup.run_backup, []
    monkeypatch.setattr(
        backup, "run_backup", lambda *a, **k: seen.append(dict(fake.running)) or real(*a, **k)
    )
    assert remove(fake, purge=True) == 0
    assert seen == [{}]
    assert "backed up just now" in fake.asked[0]


@pytest.mark.parametrize("purge", [False, True])
def test_a_failed_last_backup_deletes_nothing_and_can_be_tried_again(fake, purge, capsys):
    with_backups(fake)
    fake.restic.fail = "backup"
    assert remove(fake, purge=purge) == 1
    assert "nothing was deleted" in capsys.readouterr().err
    assert fake.asked == [] and fake.running == {} and (data(fake) / "note").exists()
    fake.restic.fail = None
    assert remove(fake, purge=purge) == 0
    assert live(fake) is None


def test_an_app_that_does_not_stop_is_not_removed(fake, monkeypatch):
    commit(fake)
    push(fake)
    monkeypatch.setattr(systemd, "stop_and_disable", lambda *a, **k: None)
    with pytest.raises(ValueError, match="may still be running"):
        remove(fake)
    assert live(fake)


def test_an_app_that_systemd_says_nothing_about_is_not_removed(fake, monkeypatch):
    commit(fake)
    push(fake)
    monkeypatch.setattr(systemd, "state", lambda *a, **k: "unknown")
    with pytest.raises(ValueError, match="may still be running"):
        remove(fake)
    assert live(fake)


def test_a_first_deploy_with_backups_and_no_data_says_how_to_bring_them_back(fake, capsys):
    with_backups(fake)
    remove(fake, purge=True)
    capsys.readouterr()
    push(fake)
    assert "npd restore garden" in capsys.readouterr().out
