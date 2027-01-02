import io
import shlex
import subprocess
import sys

import pytest

from npd import cli, server_cli


class Terminal(io.StringIO):
    def __init__(self, yes):
        super().__init__()
        self.yes = yes

    def isatty(self):
        return self.yes


@pytest.fixture
def ssh(monkeypatch):
    """What ssh was asked to run."""
    asked = []
    monkeypatch.setattr(subprocess, "call", lambda argv, **_: asked.append(argv) or 7)
    return asked


def received(argv):
    """The arguments as the server sees them."""
    words = shlex.split(argv[-1])
    assert words[:2] == ["--client-version", server_cli.VERSION]
    return words[2:]


def test_a_command_about_the_server_goes_there_as_it_was_typed(ssh):
    typed = ["run", "garden", "say", "it's", "a b", "$(id)", "--flag", ""]
    assert cli.main(typed) == 7
    assert ssh[0][0] == "ssh" and ssh[0][-3:-1] == ["--", "npd@example.com"]
    assert received(ssh[0]) == typed


@pytest.mark.parametrize("here, out, terminal", [(True, True, True), (False, True, False), (True, False, False)])
def test_the_server_gets_a_terminal_only_if_you_have_one(ssh, monkeypatch, here, out, terminal):
    monkeypatch.setattr(sys, "stdin", Terminal(here))
    monkeypatch.setattr(sys, "stdout", Terminal(out))
    cli.main(["list"])
    assert ("-t" in ssh[0]) == terminal


def test_a_mistake_is_found_without_connecting(ssh):
    for typed in (["lgos", "garden"], ["logs"], ["restart", "garden", "--now"]):
        with pytest.raises(SystemExit):
            cli.main(typed)
    assert ssh == []


def repository(folder, origin=None):
    def git(*args):
        identity = ["-c", "user.name=a", "-c", "user.email=a@b"]
        done = subprocess.run(
            ["git", "-C", str(folder), *identity, *args], check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "first")
    if origin:
        git("remote", "add", "origin", origin)
    return git("rev-parse", "HEAD")


def test_deploy_in_a_repository_deploys_the_commit_you_are_on(ssh, tmp_path, monkeypatch):
    commit = repository(tmp_path, "git@github.com:me/garden.git")
    monkeypatch.chdir(tmp_path)
    cli.main(["deploy"])
    assert received(ssh[0]) == ["deploy", "github.com/me/garden", commit]
    cli.main(["deploy", "weeds"])
    assert received(ssh[1]) == ["deploy", "weeds"]


def test_deploy_outside_a_repository_says_to_name_an_app(ssh, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["deploy"]) == 1
    repository(tmp_path)
    assert cli.main(["deploy"]) == 1
    assert "npd deploy garden" in capsys.readouterr().err
    assert ssh == []


def test_a_missing_server_setting_says_what_to_add(ssh, monkeypatch, capsys):
    monkeypatch.setattr("npd.settings.SERVER", None)
    assert cli.main(["list"]) == 1
    assert 'server = "npd@example.com"' in capsys.readouterr().err


def test_dev_and_check_stay_on_the_laptop(ssh, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "npd.toml").write_text(
        '[app]\nname = "x"\n[service]\nstart = "x"\n[nginx]\npath = "/x/"\n[check]\nsteps = ["true"]\ntools = { uv = "latest" }\n'
    )
    monkeypatch.setattr(cli, "run_checks", lambda config, repo: 3)
    monkeypatch.setattr(cli, "run_dev", lambda config, repo, **kwargs: kwargs["port"])
    assert cli.main(["check"]) == 3
    assert cli.main(["dev", "--port", "9000"]) == 9000
    assert ssh == []
