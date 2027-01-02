"""npd: starts, runs and checks an app on your laptop, sets up a server, and passes every
other command about the server on to npd-server there, over SSH."""

import argparse
import getpass
import shlex
import subprocess
import sys
from pathlib import Path

from npd import server_cli, settings
from npd.check import github_outputs, run_checks
from npd.config import parse_config
from npd.dev import DEFAULT_DEV_PORT, run_dev
from npd.init import init
from npd.repos import address_of_url
from npd.runner import RealRunner, Runner
from npd.setup_server import setup_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="npd")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="start a new app here, with its GitHub repo")
    p.add_argument("name", nargs="?", help="leave out to add what an existing repo is missing")
    p.add_argument("--static", action="store_true", help="a static site instead of a service")
    p.add_argument("--no-github", action="store_true", help="make only the files")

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

    p = sub.add_parser("setup-server", help="set up a server, or upgrade npd on one")
    p.add_argument("login", help="a login there that is root or can use sudo, like root@203.0.113.7")
    p.add_argument("--site", help="where nginx serves your apps, like https://example.com")
    p.add_argument("--https", action="store_true",
                   help="have certbot get a certificate and change your nginx site to use it")  # fmt: skip
    p.add_argument("--replace-github-token", action="store_true", help="ask for a new one")
    p.add_argument("--laptop-key", help="your key, if not the one ssh would use")
    p.add_argument("--deploy-key", help="the key GitHub holds, if not ~/.ssh/npd_deploy")
    p.add_argument("--replace-deploy-key", action="store_true",
                   help="even if the server has another; every repository then needs the new one")  # fmt: skip
    p.add_argument("--source", help="install this npd, which gets root there, not the same as here")

    server_cli.add_commands(sub)
    return parser


def _this_repository(cwd: Path, runner: Runner) -> list[str]:
    """Where the repository you are in comes from, and the commit you are on."""

    def git(*args: str) -> str:
        result = runner.run(["git", "-C", str(cwd), *args], check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    url = git("remote", "get-url", "origin")
    commit = git("rev-parse", "HEAD")
    address = address_of_url(url)
    if not address or not commit:
        raise ValueError(
            "this is not a repository with an origin to deploy from; name an app, as in "
            "`npd deploy garden`"
        )
    return [address, commit]


def _on_server(argv: list[str]) -> int:
    # With a terminal only if you have one: with `-t`, piped input and output would
    # be treated as if someone were typing and reading.
    terminal = ["-t"] if sys.stdin.isatty() and sys.stdout.isatty() else []
    request = shlex.join(["--client-version", server_cli.VERSION, *argv])
    # Without ssh's own "Connection closed" after every command.
    options = ["-o", "LogLevel=ERROR", *terminal]
    return subprocess.call(["ssh", *options, "--", settings.required("SERVER"), request])


def _ask(question: str, *, secret: bool = False) -> str:
    if not sys.stdin.isatty():
        raise ValueError("npd setup-server asks questions, and there is no terminal to ask on")
    return (getpass.getpass if secret else input)(question)


def _run(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if settings.FILE_ERROR:
        raise settings.SettingsError(settings.FILE_ERROR)
    runner, cwd = RealRunner(), Path.cwd()

    if args.command == "init":
        return init(args.name, cwd=cwd, runner=runner, static=args.static, github=not args.no_github)
    if args.command == "setup-server":
        return setup_server(args, runner=runner, ask=_ask)
    if args.command in ("dev", "check"):
        config = parse_config((cwd / "npd.toml").read_text(), repo_name=cwd.name)
        if args.command == "dev":
            return run_dev(
                config, cwd, port=args.port, build=args.build, prefix=args.prefix, runner=runner
            )
        if args.github_outputs:
            print(github_outputs(config), end="")
            return 0
        return run_checks(config, cwd)
    if args.command == "deploy" and args.target is None:
        argv = [*argv, *_this_repository(cwd, runner)]
    return _on_server(argv)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    return server_cli.report_errors(lambda: _run(argv))
