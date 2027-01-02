"""`npd setup-server`: sets up a server from the laptop, or upgrades npd on one.

All that needs root is done by root/setup.sh, which this copies there and runs once,
after asking everything. Every step goes to the login it is given, and never to the
server in the laptop's settings, which may be another one."""

import ipaddress
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import tempfile
from argparse import Namespace
from dataclasses import dataclass, field
from importlib.metadata import distribution, version
from pathlib import Path
from typing import Callable

from npd import github_token, settings
from npd.repos import address_of_url
from npd.runner import Runner

SETUP = Path(__file__).parent / "root/setup.sh"
INCLUDE = "include /etc/nginx/npd.d/*.conf;"

# What the first connection reads. None of it needs root, so sudo asks once, later.
_LOOK = r"""
echo "uid=$(id -u)"
echo "os=$(. /etc/os-release && echo "$PRETTY_NAME")"
echo "python=$(/usr/bin/python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)"
echo "apt=$(command -v apt-get)"
echo "ips=$(hostname -I 2>/dev/null)"
echo "host_key=$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"
echo "npd=$(/opt/npd/venv/bin/python -I -c 'from importlib.metadata import version; print(version("npd"))' 2>/dev/null)"
echo "config=$(tr '\n' ' ' 2>/dev/null </srv/npd/config.toml)"
for file in /etc/nginx/sites-enabled/* /etc/nginx/conf.d/*; do
  [ -f "$file" ] && echo "file=$file" && sed 's/^/>/' "$file"
done
exit 0
"""


@dataclass(frozen=True)
class Login:
    user: str
    host: str

    def __str__(self) -> str:
        return f"{self.user}@{self.host}"


def parse_login(text: str) -> Login:
    match = re.fullmatch(r"([a-z_][a-z0-9_-]*)@([A-Za-z0-9][A-Za-z0-9.-]*)", text)
    if not match:
        raise ValueError(
            f"{text!r} is not a login on a server; a new one usually has only root, as in "
            "`npd setup-server root@203.0.113.7`"
        )
    login = Login(*match.groups())
    if login.user == "npd":
        raise ValueError(
            "the npd user can't become root, which setup needs; use root, or your own user if "
            "it can use sudo"
        )
    return login


def source_of(direct_url: str | None) -> str | None:
    """What to install on the server to have the same npd as here, from pip's record of
    where this one came from, or None if that isn't a commit on a git host. Over https,
    as the server has no key for GitHub."""
    found = json.loads(direct_url) if direct_url else {}
    commit = found.get("vcs_info", {}).get("commit_id")
    address = address_of_url(found.get("url", ""))
    return f"git+https://{address}@{commit}" if commit and address else None


def is_older(mine: str, theirs: str) -> bool:
    def numbers(text: str) -> list[int]:
        return [int(n) for n in re.findall(r"\d+", text)]

    return numbers(mine) < numbers(theirs)


def nginx_site(files: dict[str, str], host: str) -> tuple[str, str | None]:
    """Whether nginx has a site for this address with npd's line in it: "ready", "no
    line" or "none", and the site's file."""
    found = None
    for file, text in files.items():
        text = re.sub(r"#.*", "", text)
        names = " ".join(re.findall(r"\bserver_name\s+([^;]+);", text)).lower().split()
        if host.lower() in names:
            if re.search(r"\binclude\s+/etc/nginx/npd\.d/\*\.conf\s*;", text):
                return "ready", file
            found = found or file
    return ("no line", found) if found else ("none", None)


def is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@dataclass
class Found:
    """What the server looked like before anything was changed."""

    values: dict[str, str] = field(default_factory=dict)
    nginx: dict[str, str] = field(default_factory=dict)
    backups: bool = False
    token: bool = False

    @classmethod
    def parse(cls, text: str) -> "Found":
        found, file = cls(), None
        for line in text.splitlines():
            if line.startswith(">") and file:
                found.nginx[file] += line[1:] + "\n"
                continue
            key, _, value = line.partition("=")
            if key == "file":
                file = value
                found.nginx[file] = ""
            else:
                found.values[key] = value.strip()
        return found

    def setting(self, key: str) -> str | None:
        """One of the server's own settings, from its config.toml on one line."""
        match = re.search(rf'\b{key} = \[?"([^"]*)"', self.values.get("config", ""))
        return match.group(1) if match else None


class Connection:
    """One ssh connection, shared by every step, so a password is typed once. ssh asks
    for it on the terminal itself, and npd never sees it."""

    def __init__(self, login: Login, folder: Path, *, runner: Runner, call: Callable[..., int]):
        self.login = login
        self._runner, self._call = runner, call
        self.options = [
            "-o", "ControlMaster=auto", "-o", f"ControlPath={folder}/ssh", "-o", "ControlPersist=120",
            "-o", "ConnectTimeout=20", "-o", "ForwardAgent=no", "-o", "LogLevel=ERROR",
        ]  # fmt: skip

    def open(self) -> None:
        if self._call(["ssh", *self.options, "--", str(self.login), "true"]) != 0:
            raise ValueError(f"could not log in as {self.login}; nothing was changed")

    def read(self, command: str) -> str:
        return self._runner.run(["ssh", *self.options, "--", str(self.login), command]).stdout

    def write(self, path: str, text: str) -> None:
        """On ssh's input, as an argument shows in the process list."""
        command = f"umask 077; cat > {shlex.quote(path)}"
        self._runner.run(["ssh", *self.options, "--", str(self.login), command], input=text)

    def copy(self, file: Path, path: str) -> None:
        self._runner.run(["scp", "-q", *self.options, "--", str(file), f"{self.login}:{path}"])

    def show(self, command: str) -> int:
        """With a terminal, for sudo to ask on. -q: without "Shared connection closed"."""
        return self._call(["ssh", "-q", "-t", *self.options, "--", str(self.login), command])

    def close(self) -> None:
        self._runner.run(["ssh", *self.options, "-O", "exit", "--", str(self.login)], check=False)


# --- keys -------------------------------------------------------------------


def _body(public: str) -> str:
    return " ".join(public.split()[:2])


def _laptop_key(named: str | None, login: Login, *, runner: Runner, call) -> Path:
    """The public half of a key ssh would use for this server, a modern one if there is one."""
    if named:
        file = Path(os.path.expanduser(named))
        public = file if file.suffix == ".pub" else Path(f"{file}.pub")
        if not public.is_file():
            raise ValueError(f"there is no public key at {public}")
        return public
    asked = runner.run(["ssh", "-G", "--", f"npd@{login.host}"]).stdout
    found = []
    for line in asked.splitlines():
        if line.startswith("identityfile "):
            file = Path(os.path.expanduser(line.partition(" ")[2]))
            if file.is_file() and Path(f"{file}.pub").is_file():
                found.append(Path(f"{file}.pub"))
    if found:
        # ssh lists an old id_rsa first, and tries them all.
        return min(found, key=lambda key: "ed25519" not in key.read_text().split()[0])
    file = Path.home() / ".ssh/id_ed25519"
    if file.exists():
        raise ValueError(f"{file} has no {file.name}.pub beside it; `ssh-keygen -y -f {file}` prints it")
    _say(f"You have no ssh key yet, so this makes one, {file}")
    if call(["ssh-keygen", "-t", "ed25519", "-f", str(file)]) != 0:
        raise ValueError("no key was made; nothing was changed")
    return Path(f"{file}.pub")


def _deploy_key(file: Path, *, runner: Runner) -> str:
    """The public half of the key GitHub will hold, which is made if it isn't there."""
    if not file.exists():
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        runner.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "npd-deploy", "-f", str(file)])
    shown = runner.run(["ssh-keygen", "-y", "-P", "", "-f", str(file)], check=False)
    if shown.returncode != 0:
        raise ValueError(f"{file} can't be used as the deploy key: it must be a private key with no "
                         "passphrase, as GitHub can't type one")  # fmt: skip
    return f"{_body(shown.stdout)} npd-deploy"


# --- asking -----------------------------------------------------------------


def _say(text: str = "") -> None:
    print(text, flush=True)


def _yes(ask: Callable[..., str], question: str, *, default: bool = True) -> bool:
    answer = ask(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return answer in ("y", "yes") or (default and not answer)


def _ask_for_token(owner: str, ask, check, *, upgrade: bool) -> tuple[str, github_token.Checked] | None:
    _say(
        "\nGitHub token\n"
        "  The server downloads your apps from GitHub, and needs a read-only token for private ones.\n"
        f"  Make one here: {github_token.NEW_TOKEN_URL}"
    )
    while True:
        token = ask("  Paste it (it isn't shown), or press Enter to skip: ", secret=True).strip()
        if not token:
            _say(
                "  Skipped. If the server has a token, it was left as it is" if upgrade
                else "  Skipped, so only public repositories can be deployed"
            )  # fmt: skip
            return None
        try:
            checked = check(token, owner)
        except (github_token.TokenRefused, OSError) as exc:
            _say(f"  {exc}")
            continue
        many = "repository" if checked.private == 1 else "repositories"
        expires = "never expires" if checked.expires == "never" else f"expires on {checked.expires}"
        _say(f"  It can read {checked.private} private {many}, and can't push. It {expires}")
        return token, checked


def _ask_for_email(host: str, ask) -> str:
    """Of Let's Encrypt's own questions: its terms, and who to write to."""
    _say(
        "\nhttps certificate\n"
        f"  The certificate for {host} comes from Let's Encrypt, which is free. It can write to you if\n"
        "  something is wrong with it. Carrying on agrees to its terms: https://letsencrypt.org/repository/"
    )
    while True:
        email = ask("  Your email address for Let's Encrypt, or press Enter for none: ").strip()
        if not email:
            return "none"
        if re.fullmatch(r"[^@\s-][^@\s]*@[^@\s]+", email):
            return email
        _say("  That isn't an email address")


def _points_here(host: str, login: Login, found: Found) -> bool:
    def addresses(name: str) -> set[str]:
        try:
            return {str(a[4][0]) for a in socket.getaddrinfo(name, None)}
        except OSError:
            return set()

    here = set(found.values.get("ips", "").split()) | addresses(login.host)
    return bool(addresses(host) & here)


# --- the command ------------------------------------------------------------


def _site_host(site: str) -> str:
    match = re.fullmatch(r"https?://([A-Za-z0-9][A-Za-z0-9.-]*)/?", site)
    if not match:
        raise ValueError(f"--site must be an address like https://example.com, not {site!r}")
    return match.group(1)


def _usable(found: Found, login: Login) -> None:
    python = found.values.get("python", "")
    if not found.values.get("apt"):
        raise ValueError(f"{login} doesn't have apt, and npd's setup is for Ubuntu and Debian")
    if not python or is_older(python, "3.12"):
        raise ValueError(f"{login} has Python {python or 'missing'}, and npd needs 3.12, as in Ubuntu 24.04")
    theirs = found.values.get("npd", "")
    if theirs and is_older(version("npd"), theirs):
        raise ValueError(
            f"{login} has npd {theirs}, which is newer than {version('npd')} here; run "
            "`uv tool upgrade npd` first"
        )


def _stop(number, frame):
    raise KeyboardInterrupt


def setup_server(
    args: Namespace, *, runner: Runner, ask: Callable[..., str], call=subprocess.call,
    check_token=github_token.check,
) -> int:  # fmt: skip
    login = parse_login(args.login)
    source = args.source or source_of(distribution("npd").read_text("direct_url.json"))
    if source is None:
        raise ValueError(
            "this npd wasn't installed from GitHub, so it can't tell what to install on the "
            "server; say with --source, as in `--source git+https://github.com/gnatpat/npd`"
        )
    wheel = Path(source) if source.endswith(".whl") else None
    if wheel and not wheel.is_file():
        raise ValueError(f"there is no file {wheel}")
    # A closed terminal is like Ctrl-C: what was copied to the server is still deleted.
    for number in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(number, _stop)
    with tempfile.TemporaryDirectory(prefix="npd-") as folder:
        ssh = Connection(login, Path(folder), runner=runner, call=call)
        ssh.open()
        try:
            return _setup(args, ssh, source, wheel, runner, ask, call, check_token)
        finally:
            ssh.close()


def _setup(args, ssh: Connection, source, wheel, runner, ask, call, check_token) -> int:
    login = ssh.login
    found = Found.parse(ssh.read(_LOOK))
    _usable(found, login)
    upgrade = bool(found.values.get("config"))

    laptop = _laptop_key(args.laptop_key, login, runner=runner, call=call)
    npd = ["ssh", *(["-i", str(laptop.with_suffix(""))] if args.laptop_key else []),
           "-o", "ForwardAgent=no", "-o", "LogLevel=ERROR"]  # fmt: skip
    if upgrade:
        status = runner.run([*npd, "-o", "BatchMode=yes", "--", f"npd@{login.host}", "setup-status"], check=False)
        try:
            known = json.loads(status.stdout)
            found.backups, found.token = known["backups"], known["token"]
        except (ValueError, KeyError, TypeError):
            pass  # an older npd, or this laptop's key isn't there yet

    # What it will be.
    site = args.site or found.setting("site_url")
    if not site:
        raise ValueError("--site says where nginx will serve your apps, as in `--site https://example.com`")
    if upgrade and site.rstrip("/") != (found.setting("site_url") or "").rstrip("/"):
        raise ValueError(
            f"{login.host} already serves {found.setting('site_url')}; to change that, edit "
            "site_url in /srv/npd/config.toml there"
        )
    host = _site_host(site)
    allowed = found.setting("allowed_repos")
    owner = allowed.partition("/")[2] if allowed else settings.GITHUB_USER
    while not owner:
        owner = ask("Your account on GitHub, whose repositories may be deployed: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner):
        raise ValueError(f"{owner!r} is not the name of a GitHub account")
    if args.https:
        if is_address(host):
            raise ValueError("--https needs a domain; a certificate can't be for an IP address")
        if not _points_here(host, login, found):
            raise ValueError(
                f"{host} doesn't point at {login.host} yet, and a certificate can only be made once "
                "it does; run this without --https for now"
            )
    state, site_file = nginx_site(found.nginx, host)

    deploy_file = Path(os.path.expanduser(args.deploy_key)) if args.deploy_key else settings.DEPLOY_KEY_FILE
    # A new one would lock out every repository that has the old one.
    keep_deploy_key = upgrade and not deploy_file.exists() and not args.replace_deploy_key
    about_deploy_key = (
        "the one the server has" if keep_deploy_key
        else str(deploy_file) + (" (already there)" if deploy_file.exists() else " (new)")
    )  # fmt: skip
    secure = "ssl_certificate" in found.nginx.get(site_file or "", "")
    get_certificate = args.https and not secure
    about_nginx = {
        "ready": f"{site_file} is ready",
        "no line": f"{site_file} needs a line, which you add later",
        "none": f"a new site for {host}",
    }[state]
    if get_certificate:
        about_nginx += ", with https from Let's Encrypt"
    elif site.startswith("https:") and not secure:
        about_nginx += ", without https (add --https once the domain points here)"
    theirs = found.values.get("npd")
    _say(
        f"\nThis will {'upgrade' if theirs else 'set up'} npd on {login} ({found.values.get('os')}):\n"
        f"  npd             {theirs + ' -> ' if theirs else ''}{version('npd')}, from {source}"
        + (", which will have root there" if args.source else "")
        + f"\n  deploys from    github.com/{owner}\n"
        f"  serves apps at  {site}\n"
        f"  your key        {laptop}\n"
        f"  GitHub's key    {about_deploy_key}\n"
        f"  nginx           {about_nginx}"
    )
    if not _yes(ask, "Continue?"):
        _say("Nothing was changed")
        return 1

    deploy_key = None if keep_deploy_key else _deploy_key(deploy_file, runner=runner)
    laptop_key = laptop.read_text().strip()
    if deploy_key and _body(deploy_key) == _body(laptop_key):
        raise ValueError(
            f"{deploy_file} is your own key, and GitHub would hold a copy of it; use another for "
            "--deploy-key"
        )
    token = None
    if not found.token or args.replace_github_token:
        token = _ask_for_token(owner, ask, check_token, upgrade=upgrade)
    email = _ask_for_email(host, ask) if get_certificate else None

    _say(f"\nSetting up {login.host}")
    there = ssh.read("mktemp -d").strip()
    if not re.fullmatch(r"(/[A-Za-z0-9._-]+)*/tmp\.[A-Za-z0-9]+", there):  # it is deleted at the end
        raise ValueError(f"{login} gave no folder to copy the setup script to")
    try:
        options = ["--allow", f"github.com/{owner}", "--site", site]
        ssh.write(f"{there}/setup.sh", SETUP.read_text())
        ssh.write(f"{there}/laptop.pub", laptop_key + "\n")
        options += ["--laptop-key", f"{there}/laptop.pub"]
        if deploy_key:
            ssh.write(f"{there}/deploy.pub", deploy_key + "\n")
            options += ["--deploy-key", f"{there}/deploy.pub"]
        if args.replace_deploy_key:
            options += ["--replace-deploy-key", "yes"]
        if wheel:
            ssh.copy(wheel, f"{there}/{wheel.name}")
        options += ["--source", f"{there}/{wheel.name}" if wheel else source]
        if token:
            ssh.write(f"{there}/token", token[0] + "\n")
            options += ["--github-token-file", f"{there}/token", "--github-token-expires", token[1].expires]
        if state == "none":
            options += ["--nginx-site", host]
        if email:
            options += ["--https", host, "--https-email", email]
        sudo = [] if found.values.get("uid") == "0" else ["sudo"]
        if ssh.show(shlex.join([*sudo, "bash", f"{there}/setup.sh", *options])) != 0:
            raise ValueError("the server isn't fully set up, as above; running this again carries on from there")
    finally:
        # It has the token in it.
        runner.run(["ssh", *ssh.options, "--", str(login), f"rm -rf -- {shlex.quote(there)}"], check=False)

    if state == "no line":
        _wait_for_line(ssh, host, site_file, ask)
    _save_settings(login, found, owner, deploy_file if deploy_key else None, ask)

    there_npd = [*npd, "-t", "--", f"npd@{login.host}"]
    if not found.backups:
        _say(
            "\nBackups\n"
            "  npd can send an encrypted copy of each app's data to storage of yours, every night."
        )
        if not _yes(ask, "  Set that up now?") or call([*there_npd, "backup setup"]) != 0:
            _say("  Not set up. `npd backup setup` does it later")
    _say(f"\nDone. The apps on {login.host}, from `npd list`:")
    if call([*npd, "--", f"npd@{login.host}", "list"]) != 0:
        raise ValueError(f"the server is set up, but `npd list` doesn't answer as npd@{login.host}")
    if not upgrade:
        _say("  none yet; `npd init <name>` starts one")
    return 0


def _wait_for_line(ssh: Connection, host: str, file: str | None, ask) -> None:
    _say(
        f"\nYour nginx site\n"
        f"  Add this line to {file} on the server, inside the server {{ }} block for {host}:\n\n"
        f"    {INCLUDE}\n\n"
        "  then run there: sudo nginx -t && sudo systemctl reload nginx"
    )
    while ask("  Press Enter when it is done, or type `later`: ").strip().lower() != "later":
        if nginx_site(Found.parse(ssh.read(_LOOK)).nginx, host)[0] == "ready":
            _say("  Found it")
            return
        _say(f"  The line isn't in {file} yet")
    _say("  Your apps can't be reached until it is there")


def _save_settings(login: Login, found: Found, owner: str, deploy_file: Path | None, ask) -> None:
    file, server = settings.CONFIG_FILE, f"npd@{login.host}"
    values = {
        "github_user": settings.GITHUB_USER or owner,
        "server": server,
        "host_key": f"{login.host} {found.values['host_key']}",
    }
    if deploy_file and deploy_file != settings.DEPLOY_KEY_FILE:
        values["deploy_key_file"] = str(deploy_file)
    now = settings.SERVER
    if now and now.partition("@")[2] != login.host:
        _say(f"\nThis computer\n  npd commands that you run here go to {now} at the moment.")
        if not _yes(ask, f"  Send them to {server} from now on?", default=False):
            file = file.parent / f"{login.host}.toml"
            settings.save(file, values)
            _say(
                f"  They still go to {now}. To run one on {login.host}, put this before it:\n"
                f"    NPD_CONFIG_FILE={file} npd list"
            )
            return
    settings.save(file, values)
    _say(f"\nnpd commands that you run here now go to {server}. That is saved in {file}")
