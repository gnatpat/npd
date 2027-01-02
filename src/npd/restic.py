"""Talking to restic. Only commands and flags that exist in restic 0.9.6 as
well as current releases, and nothing that depends on a version's exit codes.

restic is always run captured, through the Runner; callers print its output.
Its credentials come only from the backup env file, passed in the
environment, never on the command line, so they never appear in an argv that
an error message might print."""

from __future__ import annotations

import json
import os
import subprocess

from npd import envfile
from npd.paths import Paths
from npd.runner import Runner

_REQUIRED = ("NPD_BACKUP_REPOSITORY", "RESTIC_PASSWORD")
# Inherited settings that would change which repository or credentials restic
# uses, behind the back of backup.env.
_INHERITED_PREFIXES = ("RESTIC_", "AWS_")


class BackupNotSetUp(Exception):
    pass


class ResticFailed(Exception):
    """A restic command failed; the message carries restic's own stderr."""


def restic_env(app: str, paths: Paths) -> dict[str, str]:
    """The environment restic runs with for this app: the invoking
    environment minus any RESTIC_*/AWS_*
    settings, plus backup.env, pointed at this app's own repository."""
    values = envfile.read(paths.backup_env)
    if not values:
        raise BackupNotSetUp(
            f"backups are not set up on this server ({paths.backup_env} is missing "
            "or empty); run `npd backup setup` first"
        )
    missing = [key for key in _REQUIRED if not values.get(key)]
    if missing:
        raise BackupNotSetUp(
            f"{paths.backup_env} has no {' or '.join(missing)}; run `npd backup setup` to set it"
        )
    env = {k: v for k, v in os.environ.items() if not k.startswith(_INHERITED_PREFIXES)}
    env.update(values)
    # One repository per app, so a prune, a restore or a stuck lock on one
    # app never touches another.
    env["RESTIC_CACHE_DIR"] = str(paths.state / "restic-cache")
    env["RESTIC_REPOSITORY"] = f"{values['NPD_BACKUP_REPOSITORY'].rstrip('/')}/{app}"
    return env


def _run(argv: list[str], env: dict[str, str], *, runner: Runner) -> subprocess.CompletedProcess:
    try:
        return runner.run(["restic", *argv], env=env, check=False)
    except FileNotFoundError:
        raise ResticFailed(
            "restic is not installed; install it with `sudo apt install restic`"
        ) from None


def run(argv: list[str], env: dict[str, str], *, runner: Runner) -> subprocess.CompletedProcess:
    """Run one restic command; raise ResticFailed with its stderr on failure."""
    result = _run(argv, env, runner=runner)
    if result.returncode != 0:
        detail = (result.stderr or "").strip() or f"exit {result.returncode}"
        raise ResticFailed(f"`restic {argv[0]}` failed: {detail}")
    return result


def ensure_repository(env: dict[str, str], *, runner: Runner) -> None:
    """Create the app's repository on its first backup. If `cat config` fails
    for any other reason (no network, wrong password), `init` fails too --
    restic refuses to init over an existing repository -- and that error is
    the one reported."""
    if _run(["cat", "config"], env, runner=runner).returncode == 0:
        return
    result = run(["init"], env, runner=runner)
    if result.stdout.strip():
        print(result.stdout.strip(), flush=True)


def snapshots(env: dict[str, str], *, runner: Runner) -> list[dict]:
    result = run(["snapshots", "--json"], env, runner=runner)
    return json.loads(result.stdout or "null") or []
