"""Doing something as one of an app's users, which can't reach npd's own files."""

import json
import subprocess
import sys
from typing import Iterable

from npd.runner import Runner

# The PATH and folders its service gives an app (root/units/npd-app@.service).
APP_PATH = "/usr/local/bin:/usr/bin:/bin"


def argv_as(user: str, argv: Iterable[str], *, keep: Iterable[str] = ()) -> list[str]:
    """`keep` names the variables to pass on. Their values stay out of the
    arguments, which every user on the server can read."""
    keep = sorted(keep)
    preserve = [f"--preserve-env={','.join(keep)}"] if keep else []
    return ["sudo", "-n", "-u", user, *preserve, "--", *argv]


def run_as(user: str, argv: Iterable[str], *, runner: Runner, check: bool = True):
    return runner.run(argv_as(user, argv), check=check)


class AppDataError(Exception):
    """Something in an app's data could not be read, copied or moved."""


def app_data(user: str, action: str, request: dict, *, runner: Runner) -> dict:
    """Have appdata.py do `action` as an app's user, and return its answer."""
    argv = [sys.executable, "-I", "-m", "npd.appdata", action]
    done: subprocess.CompletedProcess = runner.run(
        argv_as(user, argv), input=json.dumps(request), check=False
    )
    if done.returncode != 0:
        raise AppDataError((done.stderr or "").strip() or f"exit {done.returncode}")
    return json.loads(done.stdout)
