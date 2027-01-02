"""Root's files. What they do to a real server is tested there."""

import importlib.machinery
import importlib.util
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import npd

ROOT = Path(npd.__file__).parent / "root"
LONGEST = "a" * 27


def load():
    loader = importlib.machinery.SourceFileLoader("npd_root", str(ROOT / "npd-root"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("npd_root", loader))
    loader.exec_module(module)
    return module


npd_root = load()


@pytest.mark.parametrize("verb", ["enable", "disable", "start", "stop", "restart", "reset-failed"])
@pytest.mark.parametrize(
    "unit",
    ["npd-app@pub-signs.service", "npd-build@a.service", "npd-user@2048.service",
     "npd-backup@a.service", "npd-backup@a.timer", f"npd-app@{LONGEST}.service"],
)  # fmt: skip
def test_npd_root_acts_on_npds_own_services(verb, unit):
    assert npd_root.command_for([verb, unit]) == ["/usr/bin/systemctl", verb, unit]


def test_npd_root_tests_and_reloads_nginx():
    assert npd_root.command_for(["nginx-test"]) == ["/usr/sbin/nginx", "-t", "-q"]
    assert npd_root.command_for(["nginx-reload"]) == ["/usr/bin/systemctl", "reload", "nginx.service"]


@pytest.mark.parametrize(
    "request_",
    [
        [],
        [""],
        ["daemon-reload"],
        ["start"],
        ["nginx-test", "-c", "/tmp/mine.conf"],
        ["link", "npd-app@a.service"],
        ["edit", "npd-app@a.service"],
        ["start", "ssh.service"],
        ["start", "npd-app@a.service", "ssh.service"],
        ["start", "npd-app@a"],
        ["start", "npd-app@.service"],
        ["start", "npd-app@-a.service"],
        ["start", "npd-app@A.service"],
        ["start", "npd-app@../a.service"],
        ["start", "npd-app@a\\x2fb.service"],
        ["start", "npd-app@*.service"],
        ["start", "npd-app@a.service\n"],
        ["start", "npd-app@a.timer"],
        ["start", "xnpd-app@a.service"],
        ["start", "--root=/tmp/npd-app@a.service"],
        ["--root=/tmp", "npd-app@a.service"],
        ["start", f"npd-app@{LONGEST}a.service"],
    ],
)
def test_npd_root_refuses_everything_else(request_):
    assert npd_root.command_for(request_) is None


def test_npd_root_says_what_it_refused():
    done = subprocess.run([ROOT / "npd-root", "start", "ssh"], capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (2, "npd-root: refused: 'start ssh'\n")


@pytest.mark.parametrize("name", ["", "-a", "a/b", "..", "A", "a b", "a;b", LONGEST + "a", "a\n"])
def test_users_are_not_made_for_something_that_is_not_an_app_name(name):
    done = subprocess.run([ROOT / "npd-make-users", name], capture_output=True, text=True)
    assert done.returncode == 2
    assert "npd-make-users" in done.stderr


def unit(name):
    return (ROOT / "units" / name).read_text()


def test_a_build_can_write_only_to_its_release_and_its_cache():
    assert re.findall(r"^ReadWritePaths=(.*)", unit("npd-build@.service"), re.M) == [
        "/srv/npd/apps/%i/building/code /srv/npd/cache/%i"
    ]


def test_an_app_can_write_only_to_its_data():
    assert re.findall(r"^ReadWritePaths=(.*)", unit("npd-app@.service"), re.M) == ["/srv/npd/data/%i"]


@pytest.mark.parametrize("name", ["npd-app@.service", "npd-build@.service"])
def test_what_runs_an_apps_own_code_is_shut_in(name):
    lines = unit(name).splitlines()
    for line in ("ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes", "NoNewPrivileges=yes"):
        assert line in lines
    for limit in ("MemoryMax=", "TasksMax=", "CPUQuota="):
        assert any(line.startswith(limit) for line in lines)
    assert re.search(r"^User=npdb?-%i$", unit(name), re.M)


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="needs systemd")
@pytest.mark.parametrize("name", sorted(p.name for p in (ROOT / "units").iterdir()))
def test_systemd_understands_each_service(tmp_path, name):
    for file in (ROOT / "units").iterdir():
        # The programs are only on a server.
        text = re.sub(r"ExecStart=/usr/local/\S+", "ExecStart=/bin/true", file.read_text())
        (tmp_path / file.name.replace("@", "@garden")).write_text(text)
    target = tmp_path / name.replace("@", "@garden")
    done = subprocess.run(["systemd-analyze", "verify", str(target)], capture_output=True, text=True)
    # Newer than some systemds: it only keeps each app's backup at the same time of night.
    known = ("FixedRandomDelay", "ProtectProc")
    problems = [x for x in done.stderr.splitlines() if str(tmp_path) in x and not any(k in x for k in known)]
    assert problems == []


def test_only_systemd_py_asks_anything_of_systemd_and_nginx():
    for file in Path(npd.__file__).parent.glob("*.py"):
        called = re.search(r'"(systemctl|journalctl|\S*/npd-root)"', file.read_text())
        assert bool(called) == (file.name == "systemd.py"), file.name


def test_a_folder_s_group_is_passed_on_with_chmod_as_some_mkdirs_cannot():
    """mkdir -m 2755 makes a 755 folder on Ubuntu 26.04, and then no build can start."""
    script = (ROOT / "npd-make-users").read_text()
    code = "\n".join(line for line in script.splitlines() if not line.startswith("#"))
    assert "chmod 2755" in code
    assert "mkdir -m" not in code


@pytest.mark.parametrize("name", ["npd-app@.service", "npd-build@.service"])
def test_tar_works_in_a_build_and_an_app(name):
    """RestrictSUIDSGID refuses openat2, which Ubuntu 26.04's tar needs to unpack a
    folder. A setuid file gains nothing without it: NoNewPrivileges ignores them, and
    no other app can reach the folders this one can write in."""
    assert "RestrictSUIDSGID=yes" not in unit(name)
    assert "NoNewPrivileges=yes" in unit(name).splitlines()


def setup(*args):
    """It checks what it is given before it checks for root, so it stops either way."""
    return subprocess.run(["bash", ROOT / "setup.sh", *args], capture_output=True, text=True)


FIRST = ["--allow", "github.com/me", "--site", "https://example.com"]


@pytest.mark.parametrize("value", ["a\nb", "a;b", "{ }", "../x", "-x", "a b", "a/b"])
@pytest.mark.parametrize("option", ["--nginx-site", "--https"])
def test_setup_refuses_a_site_that_is_not_a_domain(option, value):
    done = setup(*FIRST, option, value)
    assert done.returncode == 2 and "not a domain" in done.stderr


def test_setup_refuses_a_token_that_could_add_lines_and_does_not_show_it(tmp_path):
    file = tmp_path / "token"
    file.write_text("secret\nusername=evil\n")
    done = setup(*FIRST, "--github-token-file", str(file), "--github-token-expires", "never")
    assert done.returncode == 2 and "secret" not in done.stdout + done.stderr


@pytest.mark.parametrize("expires", ["", "soon", '2028-01-01"\nx = "'])
def test_setup_refuses_an_expiry_that_is_not_a_date(tmp_path, expires):
    file = tmp_path / "token"
    file.write_text("github_pat_x\n")
    done = setup(*FIRST, "--github-token-file", str(file), "--github-token-expires", expires)
    assert done.returncode == 2 and "must be a date" in done.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="would really set this computer up")
def test_setup_accepts_good_options_and_then_needs_root(tmp_path):
    (tmp_path / "token").write_text("github_pat_x\n")
    (tmp_path / "key.pub").write_text("ssh-ed25519 AAAA me\n")
    done = setup(
        *FIRST, "--nginx-site", "example.com", "--https", "example.com", "--https-email", "me@example.com",
        "--laptop-key", str(tmp_path / "key.pub"), "--deploy-key", str(tmp_path / "key.pub"),
        "--github-token-file", str(tmp_path / "token"), "--github-token-expires", "2028-01-31",
    )  # fmt: skip
    assert (done.returncode, done.stderr) == (1, "setup.sh: run it with sudo\n")
    assert not (tmp_path / "token").exists()


def test_setup_makes_files_everyone_can_read_whatever_roots_umask_is():
    """With 077, npd was installed where its own user couldn't run it."""
    assert "\numask 022" in (ROOT / "setup.sh").read_text().partition("step()")[0]


@pytest.mark.parametrize("email", ["", "-x@y.com", "a b@c", "nonsense"])
def test_setup_refuses_an_email_that_certbot_could_misread(email):
    done = setup(*FIRST, "--https", "example.com", "--https-email", email)
    assert done.returncode == 2 and "must be an email" in done.stderr
