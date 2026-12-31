import argparse
import getpass
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from npd import commands, settings
import npd.backup as backup_module
import npd.restore as restore_module
from npd.backup import run_backup, write_status
from npd.backup_plan import describe, plan_backup
from npd.config import ConfigError, parse_config
from npd.check import github_outputs, run_checks
from npd.dev import DEFAULT_DEV_PORT, run_dev
from npd.gitrepo import DirtyRepo
from npd.init import init
from npd.lock import exclusive
from npd.paths import Paths, app_name_error
from npd.reconcile import ApplyFailed, ForeignFile
from npd.runner import RealRunner

# Every exception a single-app command can let escape, other than
# KeyboardInterrupt: `update --all` catches the same set per app (see below)
# so one broken app cannot abort the rest, and main() catches it once more
# for everything that is not --all.
_COMMAND_ERRORS = (
    ApplyFailed,
    ConfigError,
    ForeignFile,
    DirtyRepo,
    ValueError,
    OSError,
    subprocess.CalledProcessError,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="npd")
    parser.add_argument(
        "--root",
        type=Path,
        help="redirect the whole on-disk layout under this directory (testing)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="start a new app here, with its GitHub repo")
    p.add_argument("name", nargs="?", help="leave out to add what an existing repo is missing")
    p.add_argument("--static", action="store_true", help="a static site instead of a service")
    p.add_argument("--no-github", action="store_true", help="make only the files")

    p = sub.add_parser("install", help="clone, build, wire up and start an app")
    p.add_argument("name")

    p = sub.add_parser("update", help="pull, build, apply changes and restart")
    p.add_argument("name", nargs="?")
    p.add_argument("--all", action="store_true")

    p = sub.add_parser("list", help="show installed apps")
    p.add_argument("--fetch", action="store_true", help="also report commits behind")

    p = sub.add_parser("diff", help="show what would change; writes nothing")
    p.add_argument("name", nargs="?")

    p = sub.add_parser("restart")
    p.add_argument("name")

    p = sub.add_parser("logs")
    p.add_argument("name")
    p.add_argument("-f", "--follow", action="store_true")

    p = sub.add_parser("run", help="run one of the app's own [commands]")
    p.add_argument("name")
    p.add_argument("app_command", nargs="?", metavar="command", help="leave out to list them")
    p.add_argument("args", nargs=argparse.REMAINDER, help="passed on to the command")

    p = sub.add_parser("remove")
    p.add_argument("name")
    p.add_argument("--purge", action="store_true", help="also delete clone and secrets")

    p = sub.add_parser("secret", help="store or show an app's secret values")
    secret_sub = p.add_subparsers(dest="secret_command", required=True)
    p = secret_sub.add_parser("set", help="prompt for one secret and store it")
    p.add_argument("name")
    p.add_argument("secret")
    p.add_argument(
        "--stdin",
        action="store_true",
        help="read the value from stdin instead of prompting (one trailing newline is removed)",
    )

    p = secret_sub.add_parser("show", help="print the secrets npd.toml says how to show")
    p.add_argument("name")

    p = sub.add_parser("dev", help="run this repo locally")
    p.add_argument("--prefix", action="store_true", help="serve under the nginx route")
    p.add_argument("--build", action="store_true", help="run build steps first")
    p.add_argument("--port", type=int, default=DEFAULT_DEV_PORT)

    p = sub.add_parser("check", help="run this repo's [check] steps")
    p.add_argument(
        "--github-outputs",
        action="store_true",
        help="print the tools the checks need, as GitHub step outputs, and run nothing",
    )

    p = sub.add_parser("backup", help="back up an app's data to restic")
    # `npd backup <app>`, or `npd backup setup` / `npd backup list <app>`:
    # config.RESERVED_APP_NAMES keeps an app from being called either.
    p.add_argument("target", metavar="app")
    p.add_argument("app", nargs="?", help=argparse.SUPPRESS)
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="list every file the backup would cover, and how, and run nothing",
    )

    p = sub.add_parser("restore", help="put an app's data back from a backup")
    p.add_argument("name")
    p.add_argument(
        "snapshot",
        nargs="?",
        default="latest",
        help="a snapshot id from `npd backup list <app>`; the newest if left out",
    )
    p.add_argument(
        "--to",
        type=Path,
        help="restore into this folder instead, without stopping or touching the app",
    )

    return parser


def _prompt(name: str, description: str, *, secret_input: bool = True) -> str:
    if not sys.stdin.isatty():
        # e.g. a deploy triggered from CI: there is nobody to type it.
        raise ValueError(
            f"{name} ({description}) has no value yet and there is no terminal "
            "to ask for it; run the same npd command by hand once to enter it"
        )
    ask = getpass.getpass if secret_input else input
    return ask(f"{name} ({description}): ")


def _confirm(message: str) -> bool:
    return input(f"{message}type 'yes' to confirm: ").strip() == "yes"


def _confirm_on_terminal(message: str) -> bool:
    """For a confirmation that must come from a person: never from piped
    input, and never from the deploy hook, which has no terminal."""
    if not sys.stdin.isatty():
        raise restore_module.NoTerminal("there is no terminal to confirm on")
    return _confirm(message)


def _validated(name: str) -> str:
    """Reject a CLI-supplied app name before it ever reaches Paths.

    Without this, a name straight from argparse flows unchecked into
    Paths.clone_dir / env_file, which just concatenate — so e.g. `npd
    remove --purge "../../something"` could construct a path outside
    ~/apps. Raises ValueError, which main() already catches and prints
    cleanly."""
    error = app_name_error(name)
    if error:
        raise ValueError(error)
    return name


# Commands that write config, build or restart; read-only ones never wait.
_LOCKED_COMMANDS = ("install", "update", "remove", "secret")


def _run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if settings.FILE_ERROR:
        raise settings.SettingsError(settings.FILE_ERROR)
    paths = Paths.under(args.root) if args.root else Paths.default()
    # A restore stops and restarts the app; one --to somewhere else touches
    # nothing a deploy does.
    locked = args.command in _LOCKED_COMMANDS or (args.command == "restore" and args.to is None)
    if args.command == "secret" and args.secret_command == "show":
        locked = False
    if locked:
        with exclusive(paths.lock_file):
            return _dispatch(args, paths)
    return _dispatch(args, paths)


def _dispatch(args: argparse.Namespace, paths: Paths) -> int:
    runner = RealRunner()

    if args.command == "init":
        return init(
            args.name,
            cwd=Path.cwd(),
            runner=runner,
            static=args.static,
            github=not args.no_github,
        )

    if args.command == "install":
        # install's argument is a bare app name OR a full git URL
        # (repo_url tells them apart); it is not a lone path segment like
        # the other commands' `name`, so it goes through repo_url's own
        # validation instead of _validated here.
        return commands.install(
            args.name, paths=paths, runner=runner, prompt=_prompt
        )

    if args.command == "update":
        if not args.all:
            if args.name is None:
                print("give an app name or --all", file=sys.stderr)
                return 2
            _validated(args.name)
            return commands.update(args.name, paths=paths, runner=runner, prompt=_prompt)

        # One broken app must not stop every other app from updating: unlike
        # a single named update (whose failure is left to propagate to
        # main()), each app's errors are caught here so the loop always
        # reaches the rest of the list -- the same hardening list_apps
        # already has via status_of.
        failed = False
        for n in commands.installed_apps(paths):
            try:
                if commands.update(n, paths=paths, runner=runner, prompt=_prompt) != 0:
                    failed = True
            except _COMMAND_ERRORS as exc:
                print(f"error: {n}: {exc}", file=sys.stderr)
                failed = True
        return 1 if failed else 0

    if args.command == "secret":
        _validated(args.name)
        if args.secret_command == "show":
            return commands.show_secrets(args.name, paths=paths, runner=runner)
        # A value piped in (ssh without -t has no terminal, which _prompt
        # refuses) keeps everything but the single trailing newline `echo`
        # and here-strings add -- a password may legitimately end in spaces.
        prompt = _prompt
        if args.stdin:
            value = sys.stdin.read()
            value = value[:-1] if value.endswith("\n") else value
            prompt = lambda _name, _description: value  # noqa: E731
        return commands.set_secret(
            args.name, args.secret, paths=paths, runner=runner, prompt=prompt
        )

    if args.command == "list":
        for app in commands.list_apps(paths=paths, runner=runner, fetch=args.fetch):
            port = app.port if app.port is not None else "-"
            behind = "" if app.behind in (None, 0) else f"  ({app.behind} behind)"
            line = (
                f"{app.name:<12} {str(port):<6} {app.route or '-':<14} "
                f"{app.active:<13} {app.backup:<14} {app.commit}{behind}"
            )
            if app.error:
                line += f"  [error: {app.error}]"
            print(line)
        return 0

    if args.command == "diff":
        if args.name is not None:
            _validated(args.name)
        return commands.diff(args.name, paths=paths, runner=runner)

    if args.command == "restart":
        return commands.restart(_validated(args.name), paths=paths, runner=runner)

    if args.command == "logs":
        return commands.logs(_validated(args.name), follow=args.follow)

    if args.command == "run":
        # No lock: a command may wait on a person, and must not hold up deploys.
        return commands.run_command(
            _validated(args.name), args.app_command, args.args, paths=paths, runner=runner
        )

    if args.command == "remove":
        return commands.remove(
            _validated(args.name),
            paths=paths,
            runner=runner,
            purge=args.purge,
            confirm=_confirm,
        )

    if args.command == "backup":
        return _backup(args, paths=paths, runner=runner)

    if args.command == "restore":
        config, repo = commands.load_app(_validated(args.name), paths=paths, runner=runner)
        return restore_module.restore(
            config,
            repo,
            paths=paths,
            runner=runner,
            confirm=_confirm_on_terminal,
            snapshot=args.snapshot,
            to=args.to,
            now=datetime.now,
        )

    if args.command == "dev":
        repo = Path.cwd()
        config = parse_config(
            (repo / "npd.toml").read_text(), repo_name=repo.name
        )
        return run_dev(
            config,
            repo,
            port=args.port,
            build=args.build,
            prefix=args.prefix,
            runner=runner,
        )

    if args.command == "check":
        repo = Path.cwd()
        config = parse_config((repo / "npd.toml").read_text(), repo_name=repo.name)
        if args.github_outputs:
            print(github_outputs(config), end="")
            return 0
        return run_checks(config, repo)

    return 2


def _backup(args: argparse.Namespace, *, paths: Paths, runner: RealRunner) -> int:
    # Takes no deploy lock: a long first upload must not hold up deploys.
    if args.target == "setup":
        with exclusive(paths.lock_file):
            return backup_module.setup(paths=paths, prompt=_prompt)
    if args.target == "list":
        if args.app is None:
            print("usage: npd backup list <app>", file=sys.stderr)
            return 2
        return restore_module.list_backups(_validated(args.app), paths=paths, runner=runner)
    if args.app is not None:
        print(f"npd backup takes one app name, not {args.target} {args.app}", file=sys.stderr)
        return 2
    name = _validated(args.target)
    try:
        config, repo = commands.load_app(name, paths=paths, runner=runner)
    except (ConfigError, ValueError, OSError) as exc:
        # Every run records an outcome, so a timer run that cannot even read
        # the app's npd.toml shows as FAILED rather than as the last good run.
        if not args.dry_run:
            write_status(name, paths, ok=False, when=datetime.now(timezone.utc), error=str(exc))
        raise
    if args.dry_run:
        if config.backup is None:
            print(f"{config.name} has no [backup] in its npd.toml; nothing to back up")
            return 0
        plan = plan_backup(config.backup, repo=repo, data_dir=paths.data_dir(config.name))
        print(describe(plan))
        return 0
    return run_backup(
        config, repo, paths=paths, runner=runner, now=lambda: datetime.now(timezone.utc)
    )


def main(argv: list[str] | None = None) -> int:
    try:
        return _run(argv)
    except ApplyFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        if exc.actions_completed:
            # The failure happened partway. Say what already took effect, so
            # the user knows whether the box is in the old state or a mixed one.
            done = ", ".join(sorted(exc.actions_completed))
            print(f"  these already took effect: {done}", file=sys.stderr)
        if exc.unrestored:
            stuck = ", ".join(str(p) for p in exc.unrestored)
            print(f"  could not roll back: {stuck} — check by hand", file=sys.stderr)
        return 1
    except (ConfigError, ForeignFile, DirtyRepo, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        # A missing SSH key on `git clone`, a `systemctl` refusal, a failed
        # build -- all raise this, and all are first-run-shaped failures an
        # operator needs a clean message for, not a Python traceback.
        cmd = exc.cmd if isinstance(exc.cmd, str) else " ".join(str(c) for c in exc.cmd)
        print(f"error: `{cmd}` failed (exit {exc.returncode})", file=sys.stderr)
        if exc.stderr:
            # Only a captured command (RealRunner) has this; one that
            # streamed straight to the terminal (build steps, journalctl,
            # the dev server) already showed its own output live.
            print(exc.stderr.strip(), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
