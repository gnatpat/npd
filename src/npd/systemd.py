"""Everything npd asks systemd to do. No other module runs systemctl or
journalctl, so what npd needs from whatever keeps apps running is this list of
functions, along with the unit files render.py writes."""

import subprocess
from pathlib import Path

from npd import settings
from npd.runner import Runner

SYSTEMCTL = settings.SYSTEMCTL


def _systemctl(
    *args: str, runner: Runner, check: bool = True
) -> subprocess.CompletedProcess:
    return runner.run(["sudo", SYSTEMCTL, *args], check=check)


def link(unit_file: Path, *, runner: Runner) -> None:
    """Tell systemd about a unit file kept outside its own folder. Linking one
    that is already linked is not a failure worth reporting."""
    _systemctl("link", str(unit_file), runner=runner, check=False)


def enable(unit: str, *, runner: Runner) -> None:
    _systemctl("enable", unit, runner=runner)


def enable_now(unit: str, *, runner: Runner) -> subprocess.CompletedProcess:
    """Enable and start. Returns the result, as the caller only warns."""
    return _systemctl("enable", "--now", unit, runner=runner, check=False)


def start(unit: str, *, runner: Runner) -> None:
    _systemctl("start", unit, runner=runner)


def restart(unit: str, *, runner: Runner) -> None:
    """Also starts a unit that is not running."""
    _systemctl("restart", unit, runner=runner)


def stop(unit: str, *, runner: Runner) -> None:
    _systemctl("stop", unit, runner=runner)


def stop_and_disable(*units: str, runner: Runner) -> None:
    """Not `disable --now`, which removes the links before it stops anything.
    Failures are ignored: a caller that must know asks for the `state`."""
    for verb in ("stop", "disable"):
        _systemctl(verb, *units, runner=runner, check=False)


def state(unit: str, *, runner: Runner) -> str:
    """"active", "failed" and so on, in systemd's words."""
    # check=False: is-active fails for every state but "active".
    result = _systemctl("is-active", unit, runner=runner, check=False)
    return (result.stdout or "").strip() or "unknown"


def forget(*units: str, runner: Runner) -> None:
    """systemd goes on listing a unit that failed after its file is gone. This
    fails for a unit that did not, which is fine."""
    _systemctl("reset-failed", *units, runner=runner, check=False)


def reread_units(*, runner: Runner) -> None:
    _systemctl("daemon-reload", runner=runner)


def reload(unit: str, *, runner: Runner) -> None:
    """Have a running service read its own config again."""
    _systemctl("reload", unit, runner=runner)


def show_logs(unit: str, *, lines: int, follow: bool = False, quiet: bool = False) -> int:
    """Print a unit's log. Not through Runner, which would capture it
    (RealRunner sets capture_output=True): this is for the person at the
    terminal, and with `follow` it never ends.

    `quiet` leaves out journalctl's hint about not seeing other users'
    messages, which is noise straight after a failed health check."""
    argv = ["journalctl", "-u", unit, "-n", str(lines)]
    argv.append("-f" if follow else "--no-pager")
    if quiet:
        argv.append("-q")
    return subprocess.call(argv)
