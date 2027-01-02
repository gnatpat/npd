import io
import json
import os
import signal
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import date

import pytest

from npd import backup, commands, envfile, releases, server_cli
from npd.lock import exclusive
from tests.fake import FakeServer
from tests.test_commands import BACKUP, TOML


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    monkeypatch.setenv("NPD_ANNOTATE", "")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    before = signal.getsignal(signal.SIGHUP), sys.stdout, sys.stderr, os.umask(0o022)
    yield FakeServer(tmp_path, monkeypatch)
    signal.signal(signal.SIGHUP, before[0])
    sys.stdout, sys.stderr = before[1:3]
    os.umask(before[3])


def npd(fake, *argv):
    return server_cli.main(list(argv), server=fake.server)


def github(fake, monkeypatch, request):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", request)
    return server_cli.deploy_main(server=fake.server)


class Terminal(io.StringIO):
    def isatty(self):
        return True


# --- GitHub's key -----------------------------------------------------------


def test_githubs_key_deploys_one_commit_of_one_repository(fake, monkeypatch):
    id = fake.commit("garden", {"npd.toml": TOML, "message": "hello"})
    assert github(fake, monkeypatch, f"github.com/me/garden {id}") == 0
    assert releases.live("garden", fake.server).commit == id


@pytest.mark.parametrize("request_", [
    "", "garden", "github.com/me/garden", "github.com/me/garden main",
    "github.com/me/garden " + "a" * 39, "github.com/me/garden " + "A" * 40,
    "github.com/me/garden " + "a" * 40 + "\n", "github.com/me/garden " + "a" * 40 + " --purge",
    "remove --purge garden", "list",
])  # fmt: skip
def test_githubs_key_can_ask_for_nothing_else(fake, monkeypatch, request_, capsys):
    monkeypatch.setattr(commands, "deploy", pytest.fail)
    assert github(fake, monkeypatch, request_) == 2
    assert "expected a repository and a whole commit" in capsys.readouterr().err


@pytest.mark.parametrize("address", [
    "--upload-pack=x", "github.com/me/../you/garden", "github.com/me-evil/garden", "/etc",
    "https://github.com/me/garden",
])  # fmt: skip
def test_githubs_key_cannot_name_a_repository_that_is_not_allowed(fake, monkeypatch, address, capsys):
    assert github(fake, monkeypatch, f"{address} {'a' * 40}") == 1
    assert capsys.readouterr().err.startswith("error: ")
    assert fake.calls == []


# --- your laptop's key ------------------------------------------------------


def test_what_the_laptop_asked_is_read_from_ssh(fake, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["npd-server"])
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "logs 'no such app'")
    assert server_cli.main(server=fake.server) == 1
    assert "'no such app' cannot be an app's name" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["remove", "--purge", "../x"], ["backup", "../x"], ["backup", "list", "../x"],
    ["restore", "../x"], ["secret", "show", "../x"], ["run", "../x", "y"], ["logs", "../x"],
])  # fmt: skip
def test_a_name_that_is_not_an_apps_is_refused_before_it_is_in_a_path(fake, argv, capsys):
    assert npd(fake, *argv) == 1
    assert "cannot be an app's name" in capsys.readouterr().err


def test_list_shows_a_line_for_each_app(fake, capsys):
    fake.commit("garden", {"npd.toml": TOML, "message": "hello"})
    assert npd(fake, "deploy", "garden") == 0
    capsys.readouterr()
    assert npd(fake, "list") == 0
    assert capsys.readouterr().out.split()[:4] == ["garden", "8200", "/garden/", "active"]


def test_a_piped_secret_loses_one_newline_and_is_not_printed(fake, monkeypatch, capsys):
    fake.commit("garden", {"npd.toml": TOML, "message": "hello"})
    npd(fake, "deploy", "garden")
    monkeypatch.setattr(sys, "stdin", io.StringIO("pass word \n\n"[:-1]))
    assert npd(fake, "secret", "set", "garden", "KEY", "--stdin") == 0
    assert envfile.read(fake.paths.secrets_file("garden")) == {"KEY": "pass word "}
    assert "pass word" not in capsys.readouterr().out


def test_a_secret_without_a_terminal_or_stdin_is_refused(fake, capsys):
    fake.commit("garden", {"npd.toml": TOML, "message": "hello"})
    npd(fake, "deploy", "garden")
    assert npd(fake, "secret", "set", "garden", "KEY") == 1
    assert "no terminal" in capsys.readouterr().err


def test_a_purge_without_a_terminal_leaves_the_app_online(fake):
    fake.commit("garden", {"npd.toml": TOML, "message": "hello"})
    npd(fake, "deploy", "garden")
    assert npd(fake, "remove", "--purge", "garden") == 1
    assert "garden" in fake.running


@pytest.mark.parametrize("answer, deleted", [("yes\n", True), ("y\n", False), ("", False)])
def test_a_purge_needs_the_whole_word(fake, monkeypatch, answer, deleted):
    fake.commit("garden", {"npd.toml": TOML, "message": "hello"})
    npd(fake, "deploy", "garden")
    (fake.paths.data_dir("garden") / "note").write_text("x")
    monkeypatch.setattr(sys, "stdin", Terminal(answer))
    assert npd(fake, "remove", "--purge", "garden") == 0
    assert (fake.paths.data_dir("garden") / "note").exists() != deleted


def test_a_backup_that_cannot_read_the_app_is_recorded_as_failed(fake, capsys):
    fake.commit("garden", {"npd.toml": BACKUP, "message": "hello"})
    npd(fake, "deploy", "garden")
    (releases.live("garden", fake.server).folder / "npd.toml").write_text("[")
    assert npd(fake, "backup", "garden") == 1
    assert backup.read_status("garden", fake.paths).ok is False


def test_a_dry_run_lists_the_files_and_runs_no_backup(fake, capsys):
    fake.commit("garden", {"npd.toml": BACKUP, "message": "hello"})
    npd(fake, "deploy", "garden")
    (fake.paths.data_dir("garden") / "note").write_text("x")
    capsys.readouterr()
    assert npd(fake, "backup", "garden", "--dry-run") == 0
    assert capsys.readouterr().out.split() == ["copy", "note"]
    assert backup.read_status("garden", fake.paths) is None


def test_another_version_on_the_laptop_is_a_warning(fake, capsys):
    assert npd(fake, "--client-version", "0.0.1", "list") == 0
    assert "0.0.1 on your laptop" in capsys.readouterr().err
    npd(fake, "--client-version", server_cli.VERSION, "list")
    assert capsys.readouterr().err == ""


def test_a_command_stopped_by_a_signal_has_the_code_a_shell_gives_it():
    assert server_cli.report_errors(lambda: -15) == 143


# --- taking turns, and going on alone ---------------------------------------


@pytest.mark.parametrize("argv, waits", [
    (["deploy", "garden"], True), (["restart", "garden"], True), (["remove", "garden"], True),
    (["restore", "garden"], True), (["secret", "set", "garden", "KEY", "--stdin"], True),
    (["secret", "show", "garden"], False), (["list"], False), (["run", "garden"], False),
    (["backup", "garden"], False),
])  # fmt: skip
def test_commands_that_change_something_take_turns(fake, argv, waits, monkeypatch):
    monkeypatch.setattr(server_cli, "_dispatch", lambda args, server: 0)
    args = server_cli.build_parser().parse_args(argv)
    with exclusive(fake.paths.lock_file):
        thread = threading.Thread(target=server_cli._run, args=(args, fake.server))
        thread.start()
        thread.join(0.3)
        assert thread.is_alive() == waits
    thread.join()


def test_a_deploy_goes_on_when_nobody_reads_its_output_any_more(tmp_path):
    script = f"""
import os, subprocess, sys, time
from npd import server_cli
server_cli._outlive_the_connection()
print("started", flush=True)
time.sleep(0.5)
os.kill(os.getpid(), 1)
for _ in range(20000):
    print("more output")
print("and more", flush=True)
subprocess.run(["echo", "a child"])
print("error", file=sys.stderr, flush=True)
open({str(tmp_path / "done")!r}, "w").close()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    assert process.stdout.readline() == b"started\n"
    process.stdout.close()
    process.stderr.close()
    assert process.wait(timeout=20) == 0
    assert (tmp_path / "done").exists()


def test_it_does_not_run_from_a_folder_the_apps_cannot_enter(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(server_cli.server_settings, "load", lambda file: None)
    server_cli._server()
    assert os.getcwd() == "/"


def test_looking_at_a_log_ends_with_the_connection():
    args = server_cli.build_parser().parse_args
    assert not server_cli._finishes_alone(args(["logs", "garden", "-f"]))
    assert not server_cli._finishes_alone(args(["run", "garden", "x"]))
    assert server_cli._finishes_alone(args(["deploy", "garden"]))
    assert server_cli._finishes_alone(args(["backup", "garden"]))


# --- what `npd setup-server` relies on


@pytest.mark.parametrize(
    "expires, says",
    [("2028-01-31", "expires on 2028-01-31"), ("2028-01-17", "expired on"), ("2028-02-01", None),
     ("never", None), ("soon", None)],
)  # fmt: skip
def test_the_github_token_is_warned_about_two_weeks_ahead(expires, says):
    warning = server_cli.token_warning(expires, date(2028, 1, 17))
    assert (says in warning and "--replace-github-token" in warning) if says else warning is None


def test_list_warns_about_the_token_after_the_apps(fake, capsys):
    fake.server = replace(fake.server, settings=replace(fake.server.settings, github_token_expires="2020-01-01"))
    assert npd(fake, "list") == 0
    assert "expired on 2020-01-01" in capsys.readouterr().err


def test_setup_status_says_what_is_already_there(fake, capsys):
    assert npd(fake, "setup-status") == 0
    assert json.loads(capsys.readouterr().out) == {"backups": False, "token": False}
    (fake.paths.root / "home").mkdir()
    (fake.paths.root / "home/git-credentials").write_text("")
    npd(fake, "setup-status")
    assert json.loads(capsys.readouterr().out)["token"] is False
    (fake.paths.root / "home/git-credentials").write_text("password=x\n")
    fake.paths.backup_env.write_text("X=1\n")
    npd(fake, "setup-status")
    assert json.loads(capsys.readouterr().out) == {"backups": True, "token": True}
