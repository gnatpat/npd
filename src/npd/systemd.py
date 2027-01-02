"""Everything npd asks of systemd and nginx. No other module runs systemctl,
journalctl or npd-root, so this is the list of what npd needs from whatever keeps
apps running, along with root's files (root/)."""

import subprocess
import time

from npd.runner import Runner

NPD_ROOT = "/usr/local/sbin/npd-root"


def app_unit(app: str) -> str:
    return f"npd-app@{app}.service"


def build_unit(app: str) -> str:
    return f"npd-build@{app}.service"


def user_unit(app: str) -> str:
    return f"npd-user@{app}.service"


def backup_timer(app: str) -> str:
    return f"npd-backup@{app}.timer"


def _root(*request: str, runner: Runner, check: bool = True) -> subprocess.CompletedProcess:
    return runner.run(["sudo", "-n", NPD_ROOT, *request], check=check)


def start(unit: str, *, runner: Runner) -> None:
    _root("start", unit, runner=runner)


def restart(unit: str, *, runner: Runner) -> None:
    """Also starts a unit that is not running."""
    _root("restart", unit, runner=runner)


def stop(unit: str, *, runner: Runner) -> None:
    _root("stop", unit, runner=runner)


def enable(unit: str, *, runner: Runner) -> None:
    """Have it start when the server does."""
    _root("enable", unit, runner=runner)


def stop_and_disable(unit: str, *, runner: Runner) -> None:
    """Failures are ignored: a caller that must know asks for the `state`."""
    for verb in ("stop", "disable", "reset-failed"):
        _root(verb, unit, runner=runner, check=False)


def state(unit: str, *, runner: Runner) -> str:
    """"active", "failed" and so on, in systemd's words."""
    for attempt in range(20):
        if attempt:
            time.sleep(0.5)
        # check=False: is-active fails for every state but "active".
        answer = (runner.run(["systemctl", "is-active", unit], check=False).stdout or "").strip()
        if answer:
            return answer
        # systemd doesn't answer for a moment while Ubuntu updates it.
    return "unknown"


def run_build(app: str, *, runner: Runner) -> bool:
    """Run the app's build to its end, showing its output as it happens. systemd
    runs it, so it goes on if whoever is watching goes away."""
    unit = build_unit(app)
    log = ["journalctl", "-u", unit, "-o", "cat", "-n", "all", "--since", f"@{int(time.time())}", "-f"]
    try:
        with runner.watch(log):
            return _root("start", unit, runner=runner, check=False).returncode == 0
    except BaseException:  # someone pressed Ctrl-C
        stop_build(app, runner=runner)
        raise


def stop_build(app: str, *, runner: Runner) -> None:
    """Also a build that goes on because the npd that started it was killed."""
    for verb in ("stop", "reset-failed"):
        _root(verb, build_unit(app), runner=runner, check=False)


def test_nginx(*, runner: Runner) -> str | None:
    """What is wrong with nginx's config, or None."""
    result = _root("nginx-test", runner=runner, check=False)
    return None if result.returncode == 0 else (result.stderr or "").strip() or "nginx -t failed"


test_nginx.__test__ = False  # not one of pytest's


def reload_nginx(*, runner: Runner) -> None:
    _root("nginx-reload", runner=runner)


def show_logs(unit: str, *, lines: int, follow: bool = False, quiet: bool = False) -> int:
    """Print a unit's log. Not through Runner.run, which would capture it: this is
    for the person at the terminal, and with `follow` it never ends."""
    argv = ["journalctl", "-u", unit, "-n", str(lines)]
    argv.append("-f" if follow else "--no-pager")
    if quiet:
        argv.append("-q")
    return subprocess.call(argv)
