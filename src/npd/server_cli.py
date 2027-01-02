"""npd-server: the server's half of npd. `npd` on a laptop runs it over SSH, and so
do the nightly backups.

npd-deploy, at the end, is all that GitHub's key can run."""

import argparse
import getpass
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path

from npd import backup, commands, releases, restic, restore, server_settings
from npd.asuser import AppDataError
from npd.config import ConfigError
from npd.lock import exclusive
from npd.paths import Paths, app_name_error
from npd.releases import DeployFailed
from npd.runner import RealRunner
from npd.server import Server

VERSION = version("npd")


def add_commands(sub) -> None:
    """Every command of the server. The laptop's parser has them too, so that --help
    shows them all and a mistake is found before connecting."""
    p = sub.add_parser("deploy", help="put a commit online, or go back to an older one")
    p.add_argument("target", nargs="?", metavar="app",
                   help="an app or a repository; leave out to deploy the one you are in")  # fmt: skip
    p.add_argument("commit", nargs="?", help="the newest on the default branch if left out")

    p = sub.add_parser("list", help="show every app")
    p.add_argument("--fetch", action="store_true", help="also how many commits each is behind")

    p = sub.add_parser("diff", help="show what a deploy would change; changes nothing")
    p.add_argument("app")

    p = sub.add_parser("restart", help="restart an app")
    p.add_argument("app")

    p = sub.add_parser("logs", help="show an app's log")
    p.add_argument("app")
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("--build", action="store_true", help="the log of its builds instead")

    p = sub.add_parser("run", help="run one of the app's own [commands]")
    p.add_argument("app")
    p.add_argument("app_command", nargs="?", metavar="command", help="leave out to list them")
    p.add_argument("args", nargs=argparse.REMAINDER, help="passed on to the command")

    p = sub.add_parser("remove", help="take an app offline")
    p.add_argument("app")
    p.add_argument("--purge", action="store_true", help="also delete its data and secrets")

    p = sub.add_parser("secret", help="store or show an app's secret values")
    secret = p.add_subparsers(dest="secret_command", required=True)
    p = secret.add_parser("set", help="ask for one secret and store it")
    p.add_argument("app")
    p.add_argument("secret")
    p.add_argument("--stdin", action="store_true",
                   help="read the value from stdin (one newline at its end is removed)")  # fmt: skip
    p = secret.add_parser("show", help="print the secrets npd.toml says how to show")
    p.add_argument("app")

    p = sub.add_parser("backup", help="back up an app's data to restic",
                       usage="npd backup [--dry-run] <app> | list <app> | setup")  # fmt: skip
    # config.RESERVED_APP_NAMES keeps an app from being called setup or list.
    p.add_argument("target", metavar="app")
    p.add_argument("app", nargs="?", help=argparse.SUPPRESS)
    p.add_argument("--dry-run", action="store_true",
                   help="list every file the backup would cover, and how, and run nothing")  # fmt: skip

    p = sub.add_parser("restore", help="put an app's data back from a backup")
    p.add_argument("app")
    p.add_argument("snapshot", nargs="?", default="latest",
                   help="an id from `npd backup list <app>`; the newest if left out")  # fmt: skip
    p.add_argument("--to", type=Path,
                   help="a new folder on the server to restore into, leaving the app alone")  # fmt: skip


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="npd")
    parser.add_argument("--client-version", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    add_commands(sub)
    sub.add_parser("setup-status")  # for `npd setup-server`: what it needn't ask for
    return parser


# --- asking a person --------------------------------------------------------


def _prompt(name: str, description: str, *, secret_input: bool = True) -> str:
    if not sys.stdin.isatty():
        raise ValueError(f"{name} ({description}) has to be typed, and there is no terminal")
    return (getpass.getpass if secret_input else input)(f"{name} ({description}): ")


def _confirm(message: str) -> bool:
    if not sys.stdin.isatty():
        raise restore.NoTerminal("there is no terminal to confirm on")
    try:
        return input(f"{message}type 'yes' to confirm: ").strip() == "yes"
    except EOFError:
        return False


# --- running a command ------------------------------------------------------


def _changes_something(args: argparse.Namespace) -> bool:
    """Whether a command has to wait its turn. Not `run`, which may wait for a person,
    nor a backup, whose first upload can take hours: it has a lock of its own."""
    return (
        args.command in ("deploy", "restart", "remove", "restore")
        or (args.command == "secret" and args.secret_command == "set")
        or (args.command == "backup" and args.target == "setup")
    )


def _finishes_alone(args: argparse.Namespace) -> bool:
    """Whether a command goes on when whoever started it has gone."""
    return _changes_something(args) or args.command == "backup"


class _Lossy:
    """Output that nobody may be reading any more: a deploy must not stop halfway
    because the connection that started it dropped."""

    def __init__(self, stream):
        self._stream = stream

    def _try(self, do, *args):
        try:
            return do(*args)
        except OSError:
            # What is still in its buffer then has somewhere to go too.
            os.dup2(os.open(os.devnull, os.O_WRONLY), self._stream.fileno())

    def write(self, text):
        self._try(self._stream.write, text)
        return len(text)

    def flush(self):
        self._try(self._stream.flush)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _outlive_the_connection() -> None:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    sys.stdout, sys.stderr = _Lossy(sys.stdout), _Lossy(sys.stderr)


def _run(args: argparse.Namespace, server: Server) -> int:
    for name in (getattr(args, "app", None), args.target if args.command == "backup" else None):
        error = app_name_error(name) if name is not None else None
        if error:  # before it is part of any path
            raise ValueError(error)
    with exclusive(server.paths.lock_file) if _changes_something(args) else nullcontext():
        return _dispatch(args, server)


def _dispatch(args: argparse.Namespace, server: Server) -> int:
    match args.command:
        case "deploy":
            if args.target is None:
                raise ValueError("name an app or a repository, or run this inside one")
            prompt = _prompt if sys.stdin.isatty() else None
            return commands.deploy(args.target, args.commit, push=False, prompt=prompt, server=server)
        case "list":
            code = _list(commands.list_apps(server, fetch=args.fetch))
            warning = token_warning(server.settings.github_token_expires, date.today())
            if warning:
                print(f"warning: {warning}", file=sys.stderr, flush=True)
            return code
        case "setup-status":
            return _setup_status(server)
        case "diff":
            return commands.diff(args.app, server)
        case "restart":
            return commands.restart(args.app, server)
        case "logs":
            return commands.logs(args.app, follow=args.follow, build=args.build, server=server)
        case "run":
            return commands.run_command(args.app, args.app_command, args.args, server=server)
        case "remove":
            if args.purge and not sys.stdin.isatty():
                # Before the app is taken offline.
                raise ValueError("--purge asks first, and there is no terminal to ask on")
            return commands.remove(args.app, purge=args.purge, confirm=_confirm, server=server)
        case "secret" if args.secret_command == "show":
            return commands.show_secrets(args.app, server)
        case "secret":
            prompt = (lambda *_: sys.stdin.read().removesuffix("\n")) if args.stdin else _prompt
            return commands.set_secret(args.app, args.secret, prompt=prompt, server=server)
        case "backup":
            return _backup(args, server)
        case "restore":
            return restore.restore(
                args.app, server, confirm=_confirm, snapshot=args.snapshot, to=args.to
            )
    raise AssertionError(args.command)


def _list(apps: list[commands.AppStatus]) -> int:
    if not apps:
        print("No apps yet. `npd init <name>` starts one")
    for app in apps:
        line = (
            f"{app.name:<12} {app.port or '-':<6} {app.route or '-':<14} "
            f"{app.active:<13} {app.backup:<14} {app.commit}"
        )
        line += f"  ({app.behind} behind)" if app.behind else ""
        print(line + (f"  [{app.note}]" if app.note else ""))
    return 0


def token_warning(expires: str, today: date) -> str | None:
    """Two weeks ahead, as nothing else shows it until a deploy can't read its repository."""
    try:
        day = date.fromisoformat(expires)
    except ValueError:  # never, or something typed by hand
        return None
    if today < day - timedelta(days=14):
        return None
    when = f"expires on {day}" if today < day else f"expired on {day}"
    return (
        f"the server's GitHub token {when}, and private repositories can't be deployed without "
        "one; run `npd setup-server <login> --replace-github-token`"
    )


def _setup_status(server: Server) -> int:
    token = server.paths.root / "home/git-credentials"
    found = {
        "backups": server.paths.backup_env.exists(),
        "token": token.exists() and token.stat().st_size > 0,
    }
    print(json.dumps(found))
    return 0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _backup(args: argparse.Namespace, server: Server) -> int:
    if args.target == "setup":
        return backup.setup(paths=server.paths, prompt=_prompt)
    if args.target == "list":
        if args.app is None:
            raise ValueError("name the app, as in `npd backup list garden`")
        return restore.list_backups(args.app, server)
    if args.app is not None:
        raise ValueError(f"npd backup takes one app's name, not {args.target} {args.app}")
    app = args.target
    release = releases.live(app, server)
    if release is None:
        raise ValueError(f"there is no app {app!r} on this server; `npd list` shows them")
    try:
        config = release.config
    except (ConfigError, OSError) as exc:
        # Recorded, so a nightly run that can't even start shows as failed.
        if not args.dry_run:
            backup.write_status(app, server.paths, ok=False, when=_now(), error=str(exc))
        raise
    if args.dry_run and config.backup:
        for file, how in backup.describe(config, server)["files"]:
            print(f"{how:<16} {file}")
        return 0
    return backup.run_backup(config, server, now=_now)


_ERRORS = (
    AppDataError, ConfigError, DeployFailed, OSError, ValueError,
    restic.BackupNotSetUp, restic.ResticFailed, restore.NoTerminal,
)  # fmt: skip


def report_errors(do) -> int:
    """Run something, with what can go wrong as a message and not a traceback."""
    try:
        code = do()
        return 128 - code if code < 0 else code  # stopped by a signal, as a shell has it
    except _ERRORS as exc:
        print(f"error: {exc}", file=sys.stderr)
    except subprocess.CalledProcessError as exc:
        command = exc.cmd if isinstance(exc.cmd, str) else shlex.join(map(str, exc.cmd))
        print(f"error: `{command}` failed (exit {exc.returncode})", file=sys.stderr)
        if exc.stderr:
            print(exc.stderr.strip(), file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


def _server() -> Server:
    # Over SSH it starts in npd's home, which an app's user can't enter, and some
    # programs run as that user (find, for one) fail if they can't.
    os.chdir("/")
    paths = Paths()
    return Server(paths, server_settings.load(paths.root / "config.toml"), RealRunner())


def main(argv: list[str] | None = None, *, server: Server | None = None) -> int:
    os.umask(0o022)  # whatever the login's was: an app's user must be able to read its release
    if argv is None:
        # The laptop's key is locked to npd-server, and sshd puts what was asked here.
        argv = sys.argv[1:] or shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    args = build_parser().parse_args(argv)
    if _finishes_alone(args):
        _outlive_the_connection()
    if args.client_version not in (None, VERSION):
        print(
            f"warning: npd is version {args.client_version} on your laptop and {VERSION} on the "
            "server; update the laptop's with `uv tool upgrade npd` and the server's with "
            "`npd setup-server <login>`",
            file=sys.stderr, flush=True,
        )  # fmt: skip
    return report_errors(lambda: _run(args, server or _server()))


_REQUEST = re.compile(r"(\S+) ([0-9a-f]{40})")


def deploy_main(*, server: Server | None = None) -> int:
    """npd-deploy: deploys one commit of one repository, and can do nothing else. The
    request is all that whoever has GitHub's key can choose."""
    os.umask(0o022)
    request = _REQUEST.fullmatch(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    if not request:
        print(
            "npd-deploy: expected a repository and a whole commit, like "
            "`github.com/me/garden 3f2a…`",
            file=sys.stderr,
        )
        return 2
    _outlive_the_connection()
    os.environ["NPD_ANNOTATE"] = "github"  # warnings go at the top of the run

    def deploy() -> int:
        here = server or _server()
        with exclusive(here.paths.lock_file):
            return commands.deploy(*request.groups(), push=True, prompt=None, server=here)

    return report_errors(deploy)
