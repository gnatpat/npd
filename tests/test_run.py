"""`npd run`: an app's own commands, with the settings its service has."""
import sys

import pytest

from npd import cli, settings
from npd.commands import install, run_command
from npd.paths import Paths
from npd.runner import RecordingRunner
from npd.secrets import write_env_file

from tests.test_commands import answer, make_repo

NOTES_TOML = """
[app]
name = "notes"
[service]
workdir = "server"
start = "true"
port = 8151
[nginx]
path = "/notes/"
[env]
DATABASE = "$NPD_DATA_DIR/notes.db"
PUBLIC_URL = "$NPD_PUBLIC_URL"
[secrets]
TOKEN = "a token"
[commands]
show = 'printf "%s\\n" "$DATABASE" "$PUBLIC_URL" "$TOKEN" "$PORT" "$NPD_DATA_DIR" "$PWD" "$PATH" >'
args = "printf '<%s>' "
fail = "exit 3;"
"""


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr("npd.commands.wait_healthy", lambda *a, **k: True)
    paths = Paths.under(tmp_path)
    make_repo(paths, "notes", NOTES_TOML)
    write_env_file(paths.env_file("notes"), {"TOKEN": "s3cret"})
    return paths


@pytest.fixture
def installed(paths):
    install("notes", paths=paths, runner=RecordingRunner(), prompt=answer())
    return paths


def test_a_command_gets_the_settings_and_folder_the_service_has(installed, tmp_path):
    paths = installed
    out = tmp_path / "out"
    toml = NOTES_TOML.replace('"$PATH" >', f'"$PATH" > {out}; true ')
    (paths.clone_dir("notes") / "npd.toml").write_text(toml)
    assert run_command("notes", "show", [], paths=paths, runner=RecordingRunner()) == 0
    data = paths.data_dir("notes")
    assert out.read_text().splitlines() == [
        f"{data}/notes.db", f"{settings.SITE_URL}/notes", "s3cret", "8151", str(data),
        str(paths.clone_dir("notes") / "server"), settings.UNIT_PATH]


def test_arguments_reach_the_command_untouched(installed, capfd):
    args = ["two words", "$TOKEN", "a'b\"c", ";ls"]
    assert run_command("notes", "args", args, paths=installed, runner=RecordingRunner()) == 0
    assert capfd.readouterr().out == "<two words><$TOKEN><a'b\"c><;ls>"


def test_a_commands_exit_code_is_npds(installed):
    assert run_command("notes", "fail", [], paths=installed, runner=RecordingRunner()) == 3


def test_an_unknown_command_lists_the_ones_there_are(paths):
    with pytest.raises(ValueError, match="no command 'x'.*args, fail, show"):
        run_command("notes", "x", [], paths=paths, runner=RecordingRunner())


def test_no_command_lists_them(paths, capsys):
    assert run_command("notes", None, [], paths=paths, runner=RecordingRunner()) == 0
    assert "npd run notes args" in capsys.readouterr().out


def test_an_app_that_has_not_been_installed_says_so(paths):
    """Its commands would run against settings that don't exist yet."""
    with pytest.raises(ValueError, match="npd install notes"):
        run_command("notes", "args", [], paths=paths, runner=RecordingRunner())


AFTER = NOTES_TOML.replace('[app]', '[app]\nafter_install = "hello"').replace(
    "[commands]", '[commands]\nhello = "echo hello from the app;"')


def _install_after(paths, monkeypatch, *, terminal=True, toml=AFTER):
    (paths.clone_dir("notes") / "npd.toml").write_text(toml)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal, raising=False)
    return install("notes", paths=paths, runner=RecordingRunner(), prompt=answer())


def test_install_ends_with_the_after_install_command(paths, monkeypatch, capfd):
    assert _install_after(paths, monkeypatch) == 0
    assert capfd.readouterr().out.rstrip().endswith("hello from the app")


def test_with_no_terminal_install_only_names_the_command(paths, monkeypatch, capfd):
    """What it prints may be a sign-in link, and the output may be a public log."""
    assert _install_after(paths, monkeypatch, terminal=False) == 0
    out = capfd.readouterr().out
    assert "hello from the app" not in out
    assert "npd run notes hello" in out


def test_a_failed_after_install_says_the_app_is_running(paths, monkeypatch, capfd):
    toml = AFTER.replace("echo hello from the app;", "exit 3;")
    assert _install_after(paths, monkeypatch, toml=toml) == 1
    err = capfd.readouterr().err
    assert "notes is installed and running" in err and "npd run notes hello" in err


def test_an_unhealthy_app_does_not_run_it(paths, monkeypatch, capfd):
    monkeypatch.setattr("npd.commands.wait_healthy", lambda *a, **k: False)
    monkeypatch.setattr("npd.commands._tail_journal", lambda name: None)
    assert _install_after(paths, monkeypatch) == 1
    out = capfd.readouterr().out
    assert "hello from the app" not in out and "npd run notes hello" in out


def test_npd_run_passes_everything_after_the_command_on(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cli.commands, "run_command",
                        lambda *a, **k: seen.append(a) or 0)
    assert cli.main(["--root", str(tmp_path), "run", "notes", "remove", "sam", "--yes"]) == 0
    assert cli.main(["--root", str(tmp_path), "run", "notes"]) == 0
    assert seen == [("notes", "remove", ["sam", "--yes"]), ("notes", None, [])]


def test_npd_run_takes_no_lock(monkeypatch, tmp_path):
    """A command can wait on a person, and must not hold up deploys."""
    def busy(_path):
        raise AssertionError("took the lock")
    monkeypatch.setattr(cli, "exclusive", busy)
    monkeypatch.setattr(cli.commands, "run_command", lambda *a, **k: 0)
    assert cli.main(["--root", str(tmp_path), "run", "notes", "x"]) == 0
