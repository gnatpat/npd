import json
import os
import shlex
import signal
import subprocess
from argparse import Namespace

import pytest

from npd import cli, settings, setup_server
from npd.github_token import Checked, TokenRefused
from npd.runner import RealRunner
from npd.setup_server import Found, Login, is_older, nginx_site, parse_login, source_of

TOKEN = "github_pat_verysecret"
SITE = "server {\n server_name example.com www.example.com;\n %s\n}\n"
LINE = "include /etc/nginx/npd.d/*.conf;"


# --- the parts --------------------------------------------------------------


@pytest.mark.parametrize("text", ["203.0.113.7", "-x@host", "root@-host", "root@a b", "npd@host", "root@h;id", ""])
def test_a_login_that_cannot_work_is_refused_before_connecting(text):
    with pytest.raises(ValueError):
        parse_login(text)


def test_a_login_has_a_user_and_a_host():
    assert parse_login("root@203.0.113.7") == Login("root", "203.0.113.7")


@pytest.mark.parametrize("url", ["https://github.com/me/npd", "ssh://git@github.com/me/npd.git"])
def test_the_server_gets_the_same_commit_over_https(url):
    record = json.dumps({"url": url, "vcs_info": {"vcs": "git", "commit_id": "abc123"}})
    assert source_of(record) == "git+https://github.com/me/npd@abc123"


@pytest.mark.parametrize("record", [None, '{"url": "file:///home/me/npd", "dir_info": {}}'])
def test_an_npd_that_is_not_from_github_has_no_commit_to_install(record):
    assert source_of(record) is None


def test_versions_are_compared_as_numbers():
    assert is_older("0.9.0", "0.10.0") and not is_older("0.10.0", "0.9.0") and not is_older("1.0", "1.0")


@pytest.mark.parametrize(
    "text, state",
    [
        (SITE % LINE, "ready"), (SITE % "", "no line"), (SITE % f"# {LINE}", "no line"),
        ("server { server_name _; %s }" % LINE, "none"),
        ("server { server_name notexample.com; }", "none"), ("# server_name example.com;", "none"),
    ],
)  # fmt: skip
def test_a_site_is_found_by_its_name_and_not_by_a_comment(text, state):
    assert nginx_site({"/a": text}, "example.com")[0] == state


def test_settings_are_filled_in_and_the_rest_is_kept():
    before = '# mine\ngithub_user = "me"\nserver="npd@old"  \n\n# end\n'
    after = settings.updated(before, {"server": "npd@new", "host_key": "new ssh-ed25519 AAAA"})
    assert after == '# mine\ngithub_user = "me"\nserver = "npd@new"\n\n# end\nhost_key = "new ssh-ed25519 AAAA"\n'


# --- the command ------------------------------------------------------------


class World(RealRunner):
    """ssh is stood in for, and ssh-keygen really runs."""

    def __init__(self, tmp_path):
        self.home = tmp_path
        self.look = {
            "uid": "0", "os": "Ubuntu 26.04 LTS", "python": "3.14", "apt": "/usr/bin/apt-get",
            "ips": "203.0.113.7", "host_key": "ssh-ed25519 HOST", "npd": "", "config": "",
        }  # fmt: skip
        self.files = {"/etc/nginx/sites-enabled/default": "server { server_name _; }"}
        self.status = subprocess.CompletedProcess([], 255, "", "")
        self.calls, self.written, self.shown, self.questions = [], {}, [], []
        self.setup_code = 0
        self.answers = {}  # part of a question -> the answer; "" otherwise

    def run(self, argv, *, check=True, input=None, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        out = ""
        if argv[:2] == ["ssh", "-G"]:
            out = f"identityfile {self.home}/none\nidentityfile {self.home}/mine\n"
        elif argv[0] == "ssh" and argv[-1] == "setup-status":
            return self.status
        elif argv[0] == "ssh":
            if argv[-1] == setup_server._LOOK:
                out = "".join(f"{k}={v}\n" for k, v in self.look.items())
                for name, text in self.files.items():
                    out += f"file={name}\n" + "".join(f">{x}\n" for x in text.splitlines())
            elif argv[-1] == "mktemp -d":
                out = "/tmp/tmp.abc\n"
            elif input is not None:
                self.written[shlex.split(argv[-1])[-1]] = input
        elif argv[0] != "scp":
            return super().run(argv, check=check, input=input, **kwargs)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def call(self, argv):
        self.calls.append(list(argv))
        self.shown.append(argv[-1])
        return self.setup_code if "setup.sh" in argv[-1] else 0

    def ask(self, question, *, secret=False):
        self.questions.append(question)
        assert len(self.questions) < 20, "asks for ever"
        return next((a for part, a in self.answers.items() if part in question), "")

    def setup(self, **changed):
        """Run it, and return what setup.sh was given."""
        args = dict(
            login="root@203.0.113.7", site="https://example.com", https=False, source="git+https://x@1",
            replace_github_token=False, laptop_key=None, deploy_key=None, replace_deploy_key=False,
        )  # fmt: skip
        self.code = setup_server.setup_server(
            Namespace(**(args | changed)), runner=self, ask=self.ask, call=self.call,
            check_token=lambda token, owner: Checked(3, "2028-01-02"),
        )  # fmt: skip
        ran = [x for x in self.shown if "setup.sh" in x]
        return shlex.split(ran[0]) if ran else None


def option(words, name):
    return words[words.index(name) + 1] if name in words else None


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CONFIG_FILE", tmp_path / "config/config.toml")
    monkeypatch.setattr(settings, "DEPLOY_KEY_FILE", tmp_path / "npd_deploy")
    monkeypatch.setattr(settings, "GITHUB_USER", "me")
    monkeypatch.setattr(settings, "SERVER", None)
    for name in ("mine",):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", tmp_path / name], check=True)
    before = {n: signal.getsignal(n) for n in (signal.SIGHUP, signal.SIGTERM)}
    yield World(tmp_path)
    for number, handler in before.items():
        signal.signal(number, handler)


def upgrading(world):
    world.look |= {"npd": "0.1.0", "config": 'allowed_repos = ["github.com/me"] site_url = "https://example.com" '}
    world.files = {"/etc/nginx/sites-enabled/example.com": SITE % LINE}
    world.status = subprocess.CompletedProcess([], 0, '{"backups": true, "token": true}', "")


def test_a_new_server_is_set_up_from_start_to_end(world):
    world.answers = {"Paste it": TOKEN}
    words = world.setup()
    assert world.code == 0 and words[:2] == ["bash", "/tmp/tmp.abc/setup.sh"]
    assert option(words, "--allow") == "github.com/me"
    assert option(words, "--site") == "https://example.com"
    assert option(words, "--source") == "git+https://x@1"
    assert option(words, "--nginx-site") == "example.com"
    assert option(words, "--github-token-expires") == "2028-01-02"
    assert "--https" not in words
    assert world.written["/tmp/tmp.abc/laptop.pub"] == (world.home / "mine.pub").read_text()
    made = (world.home / "npd_deploy.pub").read_text().split()[:2]
    assert world.written["/tmp/tmp.abc/deploy.pub"].split()[:2] == made
    assert world.shown[-2:] == ["backup setup", "list"]
    saved = settings.CONFIG_FILE.read_text()
    assert 'server = "npd@203.0.113.7"' in saved and 'host_key = "203.0.113.7 ssh-ed25519 HOST"' in saved


def test_the_token_is_never_in_an_argument_or_the_output(world, capsys):
    world.answers = {"Paste it": TOKEN}
    world.setup()
    assert world.written["/tmp/tmp.abc/token"] == TOKEN + "\n"
    assert all(TOKEN not in word for argv in world.calls for word in argv)
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err


@pytest.mark.parametrize("code", [0, 1])
def test_what_was_copied_is_deleted_even_if_setup_stops(world, code):
    world.setup_code = code
    if code:
        with pytest.raises(ValueError, match="carries on"):
            world.setup()
        assert not settings.CONFIG_FILE.exists()
    else:
        world.setup()
    assert any(argv[-1] == "rm -rf -- /tmp/tmp.abc" for argv in world.calls)


def test_what_was_copied_is_deleted_if_the_terminal_closes(world):
    call = world.call
    world.call = lambda argv: os.kill(os.getpid(), signal.SIGHUP) if "setup.sh" in argv[-1] else call(argv)
    with pytest.raises(KeyboardInterrupt):
        world.setup()
    assert any(argv[-1] == "rm -rf -- /tmp/tmp.abc" for argv in world.calls)


def test_no_changes_nothing(world):
    world.answers = {"Continue?": "n"}
    assert world.setup() is None and world.code == 1
    assert world.written == {} and not (world.home / "npd_deploy").exists()
    assert not settings.CONFIG_FILE.exists()


def test_running_it_again_asks_only_whether_to_continue(world):
    upgrading(world)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", world.home / "other"], check=True)
    (world.home / "other").replace(world.home / "npd_deploy")
    words = world.setup(site=None)
    assert world.questions == ["Continue? [Y/n] "]
    assert "--nginx-site" not in words and "--github-token-file" not in words
    assert world.shown[-1] == "list"


def test_an_expired_token_is_replaced_when_asked(world):
    upgrading(world)
    world.answers = {"Paste it": TOKEN}
    words = world.setup(site=None, replace_github_token=True)
    assert option(words, "--github-token-file") == "/tmp/tmp.abc/token"


def test_a_token_that_is_refused_is_asked_for_again(world, capsys):
    answers = iter(["bad", ""])

    def check(token, owner):
        raise TokenRefused("no good")

    assert setup_server._ask_for_token("me", lambda *a, **k: next(answers), check, upgrade=False) is None
    assert "no good" in capsys.readouterr().out


def test_a_second_laptop_without_the_deploy_key_leaves_the_servers_alone(world):
    """A new one would lock out every repository that has the old one."""
    upgrading(world)
    words = world.setup(site=None)
    assert "--deploy-key" not in words and not (world.home / "npd_deploy").exists()


def test_an_old_rsa_key_is_not_chosen_over_a_modern_one(world):
    """ssh lists it first."""
    subprocess.run(["ssh-keygen", "-q", "-t", "rsa", "-N", "", "-f", world.home / "none"], check=True)
    world.setup()
    assert world.written["/tmp/tmp.abc/laptop.pub"].startswith("ssh-ed25519 ")


def test_skipping_the_token_on_an_older_npd_does_not_say_there_is_none(world, capsys):
    upgrading(world)
    world.status = subprocess.CompletedProcess([], 2, "", "")
    world.setup(site=None)
    assert "left as it is" in capsys.readouterr().out


def test_your_own_key_cannot_be_the_deploy_key(world):
    with pytest.raises(ValueError, match="your own key"):
        world.setup(deploy_key=str(world.home / "mine"))
    assert world.written == {}


def test_a_deploy_key_with_a_passphrase_is_refused(world):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "hello", "-f", world.home / "npd_deploy"], check=True)
    with pytest.raises(ValueError, match="passphrase"):
        world.setup()


def test_an_older_npd_does_not_replace_a_newer_one(world):
    upgrading(world)
    world.look["npd"] = "99.0"
    with pytest.raises(ValueError, match="newer"):
        world.setup()
    assert world.written == {}


@pytest.mark.parametrize("change", [{"python": "3.11"}, {"python": ""}, {"apt": ""}])
def test_a_server_that_npd_cannot_run_on_is_refused(world, change):
    world.look |= change
    with pytest.raises(ValueError):
        world.setup()


def test_a_user_who_is_not_root_uses_sudo_once(world):
    world.look["uid"] = "1000"
    assert world.setup(login="me@203.0.113.7")[:2] == ["sudo", "bash"]
    assert sum("sudo" in x for x in world.shown) == 1


def test_every_step_goes_to_the_server_it_was_given(world, monkeypatch):
    """Not to the one in the settings, which is still the live one during a move."""
    monkeypatch.setattr(settings, "SERVER", "npd@old.example.com")
    settings.CONFIG_FILE.parent.mkdir()
    settings.CONFIG_FILE.write_text('server = "npd@old.example.com"\n')
    world.answers = {"Send them to": ""}
    world.setup()
    assert not any("old.example.com" in word for argv in world.calls for word in argv)
    assert settings.CONFIG_FILE.read_text() == 'server = "npd@old.example.com"\n'
    other = settings.CONFIG_FILE.parent / "203.0.113.7.toml"
    assert 'server = "npd@203.0.113.7"' in other.read_text()


def test_a_site_you_wrote_is_left_to_you(world, capsys):
    file = "/etc/nginx/sites-enabled/example.com"
    world.files = {file: SITE % ""}
    asked = []

    def ask(question, **kwargs):
        if "Press Enter" in question:
            asked.append(question)
            if len(asked) == 2:
                world.files[file] = SITE % LINE
        return ""

    world.ask = ask
    words = world.setup()
    assert "--nginx-site" not in words and len(asked) == 2
    assert LINE in capsys.readouterr().out


def test_https_waits_until_the_domain_points_at_the_server(world, monkeypatch):
    where = {"example.com": "198.51.100.1", "203.0.113.7": "203.0.113.7"}
    monkeypatch.setattr(setup_server.socket, "getaddrinfo", lambda name, port: [(0, 0, 0, "", (where[name], 0))])
    with pytest.raises(ValueError, match="doesn't point"):
        world.setup(https=True)
    assert world.written == {}
    where["example.com"] = "203.0.113.7"
    world.answers = {"Let's Encrypt": "me@example.com"}
    words = world.setup(https=True)
    assert option(words, "--https") == "example.com" and option(words, "--https-email") == "me@example.com"
    # Every question comes before the work starts, which is the only thing with a long wait.
    world.files = {"/etc/nginx/sites-enabled/example.com": SITE % f"{LINE} ssl_certificate x;"}
    world.questions.clear(), world.shown.clear()
    assert "--https" not in world.setup(https=True)
    assert not any("Let's Encrypt" in q for q in world.questions)


def test_https_is_refused_for_an_ip_address(world):
    with pytest.raises(ValueError, match="needs a domain"):
        world.setup(site="http://203.0.113.7", https=True)


def test_a_servers_address_is_not_changed_by_setting_it_up_again(world):
    upgrading(world)
    with pytest.raises(ValueError, match="already serves"):
        world.setup(site="https://other.com")


def test_a_wheel_from_the_laptop_is_copied_over(world, tmp_path):
    wheel = tmp_path / "npd-1.whl"
    wheel.write_bytes(b"PK")
    assert option(world.setup(source=str(wheel)), "--source") == "/tmp/tmp.abc/npd-1.whl"
    assert any(argv[0] == "scp" and argv[-1] == "root@203.0.113.7:/tmp/tmp.abc/npd-1.whl" for argv in world.calls)


def test_it_needs_a_terminal_to_ask_on(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", open("/dev/null"))
    with pytest.raises(ValueError, match="no terminal"):
        cli._ask("Continue?")


def test_what_the_server_has_is_read_from_one_answer():
    found = Found.parse('npd=0.2.0\nconfig=allowed_repos = ["github.com/me"] site_url = "https://x" \nfile=/a\n>b=c\n>\nfile=/d\n')
    assert found.setting("site_url") == "https://x" and found.setting("allowed_repos") == "github.com/me"
    assert found.nginx == {"/a": "b=c\n\n", "/d": ""}


OLD = '# kept\ngithub_user = "me"\nsite_url = "https://example.com"\nbackup_warn_after_hours = 48\nserver = "me@example.com"\n'


def test_settings_of_an_older_npd_that_moved_to_the_server_are_ignored():
    """They shared one file, and refusing it would stop every command after an upgrade."""
    assert settings.laptop_settings(OLD) == {"github_user": "me", "server": "me@example.com"}
    assert settings.updated(OLD, {"server": "npd@new"}) == OLD.replace("me@example.com", "npd@new")


def test_a_misspelt_setting_is_still_refused():
    with pytest.raises(settings.SettingsError, match="unknown setting 'sever'"):
        settings.laptop_settings('sever = "x"\n')


def test_a_certificate_needs_no_email_address():
    assert setup_server._ask_for_email("example.com", lambda *a: "") == "none"
    answers = iter(["-x@y.com", "nonsense", "me@example.com"])
    assert setup_server._ask_for_email("example.com", lambda *a: next(answers)) == "me@example.com"


def test_commands_only_move_to_the_new_server_if_you_say_so(world, monkeypatch):
    monkeypatch.setattr(settings, "SERVER", "npd@old.example.com")
    world.answers = {"Send them to": "y"}
    world.setup()
    assert 'server = "npd@203.0.113.7"' in settings.CONFIG_FILE.read_text()
