import difflib
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from npd import backup, restic, restore, settings
from npd.build import run_step
from npd.config import RESERVED_ENV_KEYS, AppConfig, ConfigError, parse_config
from npd.gitrepo import clone, head_commit, pull_ff_only, remote_url, repo_url
from npd.health import wait_healthy
from npd.paths import (
    ARTIFACT_KINDS,
    BACKUP_SERVICE,
    BACKUP_TIMER,
    ArtifactKind,
    Paths,
    expand_data_dir,
    expand_public_url,
)
from npd.ports import allocate_port, ports_in_use
from npd.reconcile import (
    Change,
    apply_changes,
    owned_artifacts,
    plan_app_changes,
    plan_changes,
)
from npd.render import render
from npd.runner import Runner
from npd.secrets import merge_secrets, missing_secrets, read_env_file, shown
from npd.static import publish, published_commit, published_paths

SYSTEMCTL = settings.SYSTEMCTL
Prompt = Callable[[str, str], str]


def load_app(name: str, *, paths: Paths, runner: Runner) -> tuple[AppConfig, Path]:
    repo = paths.clone_dir(name)
    config_file = repo / "npd.toml"
    if not config_file.exists():
        raise FileNotFoundError(f"{config_file} does not exist")
    return parse_config(config_file.read_text(), repo_name=name), repo


def installed_apps(paths: Paths) -> list[str]:
    names = {p.stem for p in paths.units.glob("*.service")} if paths.units.is_dir() else set()
    if paths.nginx.is_dir():
        names |= {p.stem for p in paths.nginx.glob("*.conf")}
    return sorted(names)


def _backup_unit_name(kind: ArtifactKind, name: str) -> str:
    return f"{kind.prefix}{name}{kind.suffix}"


def _backup_units(name: str) -> list[str]:
    return [_backup_unit_name(kind, name) for kind in (BACKUP_TIMER, BACKUP_SERVICE)]


def _disable_backup_timer(name: str, *, paths: Paths, runner: Runner) -> bool:
    """Stop the nightly timer, if this app has one on disk. Must run BEFORE
    its files are removed: `disable` needs the unit file to find the symlink
    it created, and removing the file first would leave a dangling link.
    Both units are named, since both were linked.

    Stopped first and not with `disable --now`, which removes the links before
    it stops anything. Returns whether there was one, for _forget_units once
    the files are gone."""
    if not BACKUP_TIMER.file(paths, name).exists():
        return False
    for verb in ("stop", "disable"):
        runner.run(["sudo", SYSTEMCTL, verb, *_backup_units(name)], check=False)
    return True


def _forget_units(units: list[str], *, runner: Runner) -> None:
    """systemd goes on listing a unit that failed after its file is gone. This
    fails for a unit that did not, which is fine."""
    runner.run(["sudo", SYSTEMCTL, "reset-failed", *units], check=False)


def _enable_backup_timer(name: str, *, paths: Paths, runner: Runner) -> str | None:
    """Link both backup units and start the timer. Returns why it failed, as
    a warning, rather than raising: backups never fail a deploy."""
    timer = _backup_unit_name(BACKUP_TIMER, name)
    try:
        for kind in (BACKUP_SERVICE, BACKUP_TIMER):
            runner.run(["sudo", SYSTEMCTL, "link", str(kind.file(paths, name))], check=False)
        result = runner.run(["sudo", SYSTEMCTL, "enable", "--now", timer], check=False)
    except OSError as exc:
        why = str(exc)
    else:
        if result.returncode == 0:
            return None
        why = (result.stderr or "").strip() or f"exit {result.returncode}"
    return (
        f"{name}: the nightly backup timer could not be enabled ({why}); its backups will "
        f"not run until it is. Try `sudo systemctl enable --now {timer}`"
    )


def _check_route_free(config: AppConfig, *, paths: Paths) -> None:
    """Two apps claiming one route makes nginx reject the whole config, so
    catch it here where the message can name both."""
    if config.nginx is None or not paths.nginx.is_dir():
        return
    for existing in paths.nginx.glob("*.conf"):
        if existing.stem == config.name:
            continue
        if f"location {config.nginx.path} {{" in existing.read_text():
            raise ValueError(
                f"route {config.nginx.path} is already served by {existing.stem}"
            )


def _run_build(config: AppConfig, repo: Path) -> None:
    """Build before anything is rendered, applied, or restarted, so a
    failure leaves the RUNNING SERVICE untouched — the old code keeps
    serving. This does not mean nothing has touched disk: _collect_secrets
    runs before this and may already have written the env file. That is
    deliberate (see _deploy) — a failed build should not force someone to
    retype a password they already entered, and missing_secrets correctly
    skips re-prompting for it on the next run."""
    if not config.build or not config.build.steps:
        return
    workdir = repo / config.build.workdir if config.build.workdir else repo
    for step in config.build.steps:
        # flush=True: this immediately precedes a subprocess.call, which
        # writes straight to the terminal fd and bypasses Python's stdout
        # buffer -- without it, when stdout isn't a tty, this line could
        # print AFTER the build step's own output.
        print(f"[build] {step}", flush=True)
        # A build step (npm install, a compiler, ...) can run for minutes;
        # its output is for the operator to watch as it happens, not for
        # this tool to consume -- going through Runner would capture it
        # (RealRunner sets capture_output=True) and throw it away, leaving
        # silence followed by a bare "build step failed" with no diagnosis.
        # run_step streams straight to the terminal, as logs(), _deploy's
        # journal tail and run_dev's build loop do, and also keeps the step
        # from swamping a small box (see build.py). Raise CalledProcessError
        # ourselves so the existing failure handling below still fires.
        try:
            returncode = run_step(
                shlex.split(step), cwd=workdir, timeout=settings.BUILD_TIMEOUT
            )
        except subprocess.TimeoutExpired:
            print(
                f"{config.name}: build step did not finish within "
                f"{settings.BUILD_TIMEOUT:g}s and was killed: {step}\n"
                f"  nothing was deployed and the running service is unchanged.\n"
                f"  if the box is short of memory, add swap; if the build is just\n"
                f"  slow, raise the limit with NPD_BUILD_TIMEOUT (seconds).",
                file=sys.stderr,
            )
            raise subprocess.CalledProcessError(-signal.SIGKILL, step) from None
        if returncode != 0:
            print(
                f"{config.name}: build step failed: {step}\n"
                f"  nothing was deployed and the running service is unchanged.\n"
                f"  the working tree in {repo} is now ahead of what is running.",
                file=sys.stderr,
            )
            raise subprocess.CalledProcessError(returncode, step)


def _generate_secret(name: str, command: str, repo: Path, *, runner: Runner) -> str:
    """Run a secret's command in the clone and return the one line it prints.
    An error quotes stderr but never stdout, which may be the value: a deploy
    on push sends its errors to the CI log."""
    failed = f"{name} was not generated, and nothing was deployed: `{command}`"
    try:
        result = runner.run(shlex.split(command), cwd=repo, check=False)
    except UnicodeDecodeError:
        raise ValueError(f"{failed} printed something that is not text") from None
    except OSError as exc:
        raise ValueError(f"{failed} could not be run: {exc.strerror}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise ValueError(
            f"{failed} failed (exit {result.returncode})" + (f"\n{detail}" if detail else "")
        )
    value = result.stdout.removesuffix("\n")
    if not value.strip():
        raise ValueError(f"{failed} printed nothing")
    # splitlines, as read_env_file splits: any line break it honours would
    # truncate the value when it is read back.
    if len(value.splitlines()) != 1:
        raise ValueError(
            f"{failed} printed more than one line, which an EnvironmentFile cannot represent"
        )
    return value


def _collect_secrets(
    config: AppConfig, repo: Path, *, paths: Paths, runner: Runner, prompt: Prompt
) -> list[str]:
    """Give every declared secret a value, and return the ones set just now.
    Commands run first, so one that fails wastes nobody's typing."""
    env_file = paths.env_file(config.name)
    absent = missing_secrets(config.secrets, read_env_file(env_file))
    if not absent:
        return []
    values: dict[str, str] = {}
    for name in absent:
        command = config.secrets[name].command
        if command is not None:
            values[name] = _generate_secret(name, command, repo, runner=runner)
    generated = list(values)
    for name in absent:
        if name not in values:
            values[name] = prompt(name, config.secrets[name].description)
    merge_secrets(env_file, values)
    for name in generated:
        print(
            f"{config.name}: generated {name} (npd secret show {config.name} prints it)",
            flush=True,
        )
    return absent


def _shown(config: AppConfig, name: str, value: str) -> str | None:
    # With no route nothing uses the address: config.py refuses it.
    route = config.nginx.path if config.nginx else ""
    return shown(config.secrets[name], value, route)


def _show_fresh(config: AppConfig, names: list[str], *, paths: Paths) -> None:
    """Print the secrets that were just set, for whoever is at the terminal.
    Without one the output is probably a CI log, which must never hold them."""
    if not sys.stdout.isatty():
        return
    values = read_env_file(paths.env_file(config.name))
    for name in names:
        line = _shown(config, name, values[name]) if values[name] else None
        if line is not None:
            print(f"{config.name}: {name}: {line}", flush=True)


def _tail_journal(name: str) -> None:
    """journalctl's output is for the operator to read right now, not for
    this tool to consume -- going through Runner would capture it
    (RealRunner sets capture_output=True) and throw it away, leaving "FAILED
    health check" on screen with no diagnostics after it. Use
    subprocess.call directly, as logs() does, so the lines reach the
    terminal.

    -q suppresses journalctl's own "Hint: You are currently not seeing
    messages from other users..." preamble, which is noise here: the
    operator just watched this exact unit fail its health check and does
    not need to be told about permissions on messages from OTHER users.
    """
    subprocess.call(["journalctl", "-u", name, "-n", "20", "--no-pager", "-q"])


def _change_symbol(change: Change) -> str:
    if change.before is None:
        return "+"
    if change.after is None:
        return "-"
    return "~"


def _report_changes(name: str, changes: list[Change]) -> None:
    """What is about to be written. Printed BEFORE applying, so that if
    applying fails the operator can see what was being attempted.

    The heading verb is chosen from the change set itself rather than
    hardcoded, so a caller whose changes are all removals (remove()) does
    not print "writing config" over a list of deletions: all removals ->
    "removing", all additions/modifications -> "writing", a mix ->
    "updating". Never called with an empty list by remove() (it reports its
    own "nothing to remove" instead), but install/update still hit the
    empty case here, where "config unchanged" is the right word for them.

    Listed in ARTIFACT_KINDS order (unit, then nginx) rather than the path
    order plan_changes returns them in -- plan_changes sorts by path for its
    own (unrelated) reasons, and on the real filesystem that happens to put
    /etc/nginx/... ahead of /etc/npd/..., which reads backwards here."""
    if not changes:
        print(f"{name}: config unchanged", flush=True)
        return
    removals = [c for c in changes if c.is_removal]
    if len(removals) == len(changes):
        verb = "removing"
    elif not removals:
        verb = "writing"
    else:
        verb = "updating"
    print(f"{name}: {verb} config", flush=True)
    by_kind = {kind: i for i, kind in enumerate(ARTIFACT_KINDS)}
    for change in sorted(changes, key=lambda c: by_kind[c.kind]):
        print(f"  {_change_symbol(change)} {change.path}", flush=True)


def _report_actions(name: str, actions: set[str]) -> None:
    """What apply_changes actually reloaded. Only the lines for actions
    that actually occurred are printed -- that's the whole point: an update
    that only touched the unit must not claim nginx was reloaded."""
    if "nginx" in actions:
        print(f"{name}: nginx -t passed, reloaded nginx", flush=True)
    if "daemon-reload" in actions:
        print(f"{name}: reloaded systemd", flush=True)


def _waiting_message(name: str, port: int, health_path: str | None) -> str:
    if health_path:
        return f"{name}: waiting for 127.0.0.1:{port}{health_path} …"
    return f"{name}: waiting for port {port} to accept connections …"


# A static build directory is named <app>-<first 12 hex of the commit>.
_PUBLISHED_COMMIT_LENGTH = 12


def _deploy(
    config: AppConfig,
    repo: Path,
    *,
    paths: Paths,
    runner: Runner,
    prompt: Prompt,
) -> int:
    _check_route_free(config, paths=paths)

    port = None
    if not config.is_static:
        assert config.service is not None
        port = allocate_port(paths, name=config.name, pinned=config.service.port)

    fresh = _collect_secrets(config, repo, paths=paths, runner=runner, prompt=prompt)
    paths.data_dir(config.name).mkdir(mode=0o700, parents=True, exist_ok=True)
    _run_build(config, repo)

    # There is no state file recording what commit a running process was
    # built from, so it is stamped into the unit itself (see render.py) —
    # this is also what lets commands.update tell a genuine "nothing
    # changed" apart from "the previous build of this same commit failed
    # partway through".
    commit = head_commit(repo, runner=runner)

    if config.is_static:
        assert config.build is not None
        publish(
            repo / config.build.output,
            name=config.name,
            commit=commit[:_PUBLISHED_COMMIT_LENGTH],
            paths=paths,
        )

    # plan_app_changes, not plan_changes: it is the only thing that derives
    # what this app previously owned but no longer wants, so a service that
    # becomes static (or drops its [nginx] section) has its stale file removed
    # instead of left on disk holding a port forever.
    changes = plan_app_changes(config.name, render(config, port, paths, commit), paths)
    _report_changes(config.name, changes)
    timer_dropped = config.backup is None and _disable_backup_timer(
        config.name, paths=paths, runner=runner
    )
    actions = apply_changes(changes, runner=runner)
    _report_actions(config.name, actions)
    if timer_dropped:
        _forget_units(_backup_units(config.name), runner=runner)

    if config.is_static:
        print(f"{config.name}: published")
        _finish_backups(config, paths=paths, runner=runner)
        return 0

    unit = paths.systemd_unit_file(config.name)

    # link and enable are idempotent -- re-linking/re-enabling an
    # already-correct unit is a no-op -- so they run every time, never
    # gated on whether this is a first install. Gating them was the bug:
    # apply_changes above has already written the unit file by the time we
    # get here, so if `link` fails partway through a first install, a retry
    # sees the unit file already in place, looks like there is nothing left
    # to do, and the old code skipped link/enable/start entirely --
    # registering nothing with systemd while still printing success.
    # check=False on link because its only job here is to make sure the
    # symlink exists; re-linking an already-linked unit is not an error we
    # care about.
    runner.run(["sudo", SYSTEMCTL, "link", str(unit)], check=False)
    runner.run(["sudo", SYSTEMCTL, "enable", config.name])
    # A single restart covers both cases systemctl distinguishes: starting a
    # stopped/never-started unit and restarting a running one. It also runs
    # unconditionally for the same reason link/enable do: _deploy only runs
    # at all once install/update has already decided there is something to
    # do, and the partial-failure retry above must end with the service
    # actually running, not merely registered.
    runner.run(["sudo", SYSTEMCTL, "restart", config.name])
    print(f"{config.name}: linked, enabled and restarted {config.name}.service")

    assert port is not None
    health_path = config.service.health_path if config.service else None
    print(_waiting_message(config.name, port, health_path), flush=True)
    healthy = wait_healthy(port, health_path)
    if healthy:
        print(f"{config.name}: healthy on port {port}")
    else:
        print(f"{config.name}: FAILED health check on port {port}", flush=True)
        # The service is deliberately left running either way.
        _tail_journal(config.name)
    # Even after a failed health check: the app's data still needs backing up.
    _finish_backups(config, paths=paths, runner=runner)
    # Even then too: the values are stored, so the next deploy will not show them.
    _show_fresh(config, fresh, paths=paths)
    return 0 if healthy else 1


def _finish_backups(config: AppConfig, *, paths: Paths, runner: Runner) -> None:
    """The last step of a deploy, after the app is live: start the backup
    timer and say if backups are not healthy. Only ever warns; nothing here
    changes a deploy's outcome."""
    if config.backup is None:
        return
    timer_warning = _enable_backup_timer(config.name, paths=paths, runner=runner)
    if timer_warning:
        _print_backup_warning(timer_warning)
    health_warning = backup.health(config, paths, datetime.now(timezone.utc))
    if health_warning:
        _print_backup_warning(health_warning)


def _print_backup_warning(warning: str) -> None:
    if os.environ.get("NPD_ANNOTATE") == "github":
        print(f"::warning title=npd backup::{warning}", flush=True)
    else:
        print(f"warning: {warning}", flush=True)


def _repo_slug(url: str) -> str:
    """The `owner/repo` this URL identifies, lowercased, with a trailing
    `.git` and trailing slash stripped -- so an https origin and an ssh
    origin for the same repo compare equal. ssh shorthand
    (git@host:owner/repo) and https (https://host/owner/repo) both split
    cleanly on '/' and ':', so splitting on either and keeping the last two
    segments works for both forms."""
    url = url.strip().rstrip("/").removesuffix(".git")
    segments = re.split(r"[/:]", url)
    return "/".join(segments[-2:]).lower()


def _existing_clone(url: str, *, paths: Paths, runner: Runner) -> Path | None:
    """Find a clone of `url` already under ~/apps, whatever directory it is
    in. install renames a clone to match [app] name, so on a re-run the
    directory is not necessarily named after the repo any more.

    Compares normalised `owner/repo` slugs, not raw URL strings, so a clone
    whose origin is https (e.g. left over from a manual migration) is still
    recognised against the ssh URL this tool generates -- otherwise a
    second install clones a duplicate that the rename guard below then
    refuses, leaving an orphan. A directory that fails to report an origin
    at all (no `origin` remote configured) is skipped rather than aborting
    install: it is simply not a match, not a reason to fail for an
    unrelated directory under ~/apps.
    """
    if not paths.apps.is_dir():
        return None
    target = _repo_slug(url)
    matches: list[Path] = []
    for d in sorted(paths.apps.iterdir()):
        if not (d / ".git").is_dir():
            continue
        try:
            origin = remote_url(d, runner=runner)
        except subprocess.CalledProcessError:
            continue
        if _repo_slug(origin) == target:
            matches.append(d)
    if len(matches) > 1:
        raise ValueError(
            f"{url} is cloned more than once under {paths.apps}: "
            + ", ".join(str(m) for m in matches)
            + " — remove the one you do not want"
        )
    return matches[0] if matches else None


def install(
    name_or_url: str, *, paths: Paths, runner: Runner, prompt: Prompt
) -> int:
    url = repo_url(name_or_url)
    repo_name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")

    # A clone already renamed to [app] name (by a previous install) will not
    # be found at ~/apps/<repo_name> any more, so look it up by remote
    # before assuming it needs cloning — otherwise a second install of an
    # app whose name differs from its repo clones a duplicate that is never
    # cleaned up (the hard rule is npd never deletes a clone).
    existing = _existing_clone(url, paths=paths, runner=runner)
    if existing is not None:
        config, repo = load_app(existing.name, paths=paths, runner=runner)
    else:
        repo = paths.clone_dir(repo_name)
        if not repo.exists():
            clone(url, repo, runner=runner)
        config, repo = load_app(repo_name, paths=paths, runner=runner)

    # The repo name and the app name can differ (boggle-solver -> boggle). The
    # clone directory must match the app name, because the unit's
    # WorkingDirectory is derived from it.
    if config.name != repo.name:
        wanted = paths.clone_dir(config.name)
        if wanted.exists():
            raise ValueError(f"{wanted} already exists; cannot rename {repo}")
        repo.rename(wanted)
        repo = wanted

    # Worked out before deploying: the deploy creates the data folder, and
    # the app may create an empty database as soon as it starts.
    hint = restore.restore_hint(config, paths=paths, runner=runner)
    result = _deploy(config, repo, paths=paths, runner=runner, prompt=prompt)
    if hint:
        print(f"hint: {hint}", flush=True)
    if config.after_install is None:
        return result
    return _after_install(config, repo, paths=paths, healthy=result == 0) or result


def _after_install(config: AppConfig, repo: Path, *, paths: Paths, healthy: bool) -> int:
    """Run the command install ends with. It runs on every install, not just
    the first, so nothing has to record which was first: the command itself
    can see whether the app still needs it. With no terminal it is only named,
    as what it prints may be a sign-in link and the output a public log."""
    again = f"npd run {config.name} {config.after_install}"
    if not healthy or not sys.stdout.isatty():
        print(f"{config.name}: to finish setting up, run `{again}`", flush=True)
        return 0
    assert config.after_install is not None
    if _call(config, repo, config.after_install, [], paths=paths) == 0:
        return 0
    print(
        f"error: {config.name} is installed and running, but `{again}` failed; "
        "run it again once it is fixed",
        file=sys.stderr,
    )
    return 1


def run_command(
    name: str, command: str | None, args: list[str], *, paths: Paths, runner: Runner
) -> int:
    """Run one of the app's [commands], or list them. Returns its exit code."""
    config, repo = load_app(name, paths=paths, runner=runner)
    names = sorted(config.commands)
    if command is None:
        if not names:
            print(f"{name}: declares no [commands]")
        for known in names:
            print(f"npd run {name} {known}")
        return 0
    if command not in config.commands:
        raise ValueError(
            f"{name} has no command {command!r}; its npd.toml has "
            + (", ".join(names) or "no [commands]")
        )
    if not paths.systemd_unit_file(config.name).exists():
        raise ValueError(f"{name} is not installed yet; run `npd install {name}` first")
    return _call(config, repo, command, args, paths=paths)


def _call(
    config: AppConfig, repo: Path, command: str, args: list[str], *, paths: Paths
) -> int:
    """With the service's settings and folder, straight to the terminal (so
    not through Runner). bash passes the arguments on as they are."""
    assert config.service is not None
    data_dir = paths.data_dir(config.name)
    route = config.nginx.path if config.nginx else ""
    env = dict(os.environ)
    for key, value in config.env.items():
        env[key] = expand_public_url(expand_data_dir(value, data_dir), route)
    env.update(read_env_file(paths.env_file(config.name)))
    env["PATH"] = settings.UNIT_PATH
    env["NPD_DATA_DIR"] = str(data_dir)
    port = ports_in_use(paths).get(config.name)
    if port is not None:
        env["PORT"] = str(port)
    sys.stdout.flush()
    return subprocess.call(
        ["/bin/bash", "-c", f'{config.commands[command]} "$@"', command, *args],
        cwd=repo / config.service.workdir,
        env=env,
    )


def update(name: str, *, paths: Paths, runner: Runner, prompt: Prompt) -> int:
    # remove keeps the clone, so without this the next push to GitHub, which
    # runs this, would quietly put a removed app back online.
    if not owned_artifacts(name, paths):
        raise ValueError(
            f"{name} is not installed on this server, so there is nothing to update: it was "
            f"removed, or its first install did not finish. `npd install {name}` installs it"
        )
    config, repo = load_app(name, paths=paths, runner=runner)
    moved = pull_ff_only(repo, runner=runner)
    # Re-read: the pull may have changed npd.toml itself.
    config, repo = load_app(name, paths=paths, runner=runner)

    port = None
    if not config.is_static:
        assert config.service is not None
        port = allocate_port(paths, name=config.name, pinned=config.service.port)

    # A newly declared secret is work to do even when nothing else changed,
    # so it has to be part of the up-to-date test rather than checked after it.
    needs_secret = bool(
        missing_secrets(config.secrets, read_env_file(paths.env_file(config.name)))
    )
    if not moved and not needs_secret:
        # The commit has to be part of this render too, not just _deploy's:
        # it is the only thing that distinguishes "nothing changed" from
        # "the last update pulled these commits but then failed to build
        # them" -- in both cases the working tree's HEAD is the same right
        # now, and the rendered unit would otherwise be byte-identical to
        # what's already on disk even though disk still carries the OLD
        # commit from the build that failed. Only computed in this branch:
        # when moved or needs_secret is already true a deploy is happening
        # regardless, and _deploy computes its own commit for that.
        commit = head_commit(repo, runner=runner)
        # A static app's rendered config carries no commit, so the same
        # question is answered by the live symlink instead.
        stale_publish = config.is_static and published_commit(
            config.name, paths
        ) != commit[:_PUBLISHED_COMMIT_LENGTH]
        if not stale_publish and not plan_app_changes(
            config.name, render(config, port, paths, commit), paths
        ):
            print(f"{name}: already up to date")
            return 0

    return _deploy(config, repo, paths=paths, runner=runner, prompt=prompt)


@dataclass(frozen=True)
class AppStatus:
    name: str
    port: int | None
    route: str | None
    active: str
    commit: str
    behind: int | None = None
    error: str | None = None
    backup: str = "-"


def status_of(
    name: str,
    *,
    paths: Paths,
    runner: Runner,
    fetch: bool = False,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> AppStatus:
    port = ports_in_use(paths).get(name)
    route = None
    error = None
    backup_column = "-"  # also for a broken npd.toml: its row already shows why
    is_static = False
    config_file = paths.clone_dir(name) / "npd.toml"
    if config_file.exists():
        # A broken npd.toml must not take down the whole `list` command —
        # it is the tool someone reaches for to find out what is wrong, so a
        # bad config for one app is reported on that app's row (route "?")
        # while every other, healthy app still lists normally.
        try:
            config = parse_config(config_file.read_text(), repo_name=name)
        except ConfigError as exc:
            error = str(exc)
        else:
            route = config.nginx.path if config.nginx else None
            is_static = config.is_static
            if config.backup is not None:
                backup_column = backup.status_text(name, paths, now())

    # A static app has no process to ask systemd about: whether it is up is
    # whether its live symlink exists, and the commit worth reporting is the
    # one that link serves rather than whatever the clone has checked out.
    live_commit = published_commit(name, paths)
    active = "unknown"
    if port is not None:
        result = runner.run(
            ["sudo", SYSTEMCTL, "is-active", name], check=False
        )
        active = (result.stdout or "").strip() or "unknown"
    elif live_commit is not None:
        active = "published"
    elif is_static:
        active = "not published"

    commit = ""
    behind = None
    repo = paths.clone_dir(name)
    has_clone = (repo / ".git").exists()
    if live_commit is not None:
        commit = live_commit[:8]
    elif has_clone:
        commit = head_commit(repo, runner=runner)[:8]
    if has_clone and fetch:
        behind = _commits_behind(repo, runner=runner)

    return AppStatus(
        name=name,
        port=port,
        route=route,
        active=active,
        commit=commit,
        behind=behind,
        error=error,
        backup=backup_column,
    )


def _commits_behind(repo: Path, *, runner: Runner) -> int | None:
    """How many commits origin is ahead by. None when there is no upstream."""
    runner.run(["git", "-C", str(repo), "fetch", "--quiet"], check=False)
    result = runner.run(
        ["git", "-C", str(repo), "rev-list", "--count", "HEAD..@{u}"], check=False
    )
    if result.returncode != 0:
        return None
    try:
        return int((result.stdout or "").strip())
    except ValueError:
        return None


def list_apps(*, paths: Paths, runner: Runner, fetch: bool = False) -> list[AppStatus]:
    return [
        status_of(n, paths=paths, runner=runner, fetch=fetch)
        for n in installed_apps(paths)
    ]


def diff(name: str | None, *, paths: Paths, runner: Runner) -> int:
    """Show what would change. Writes nothing and runs nothing."""
    names = [name] if name else installed_apps(paths)
    any_changes = False
    for app in names:
        config, _ = load_app(app, paths=paths, runner=runner)
        port = None
        if not config.is_static:
            assert config.service is not None
            port = allocate_port(paths, name=app, pinned=config.service.port)
        # Deliberately not passed a commit: diff's contract (see docstring
        # and test_diff_writes_nothing) is that it runs no subprocess at
        # all, and computing the current commit would mean calling out to
        # git. The trade-off is that diff on an already-installed service
        # always shows its NPD_COMMIT line as a pending removal -- a
        # known, accepted limitation, not something this pass fixes.
        for change in plan_app_changes(app, render(config, port, paths), paths):
            any_changes = True
            before = (change.before or "").splitlines(keepends=True)
            after = (change.after or "").splitlines(keepends=True)
            print(
                "".join(
                    difflib.unified_diff(
                        before, after, f"a{change.path}", f"b{change.path}"
                    )
                )
            )
    if not any_changes:
        print("no changes")
    return 0


# An EnvironmentFile= key: what the shell and systemd both accept as a name.
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def set_secret(
    name: str, secret: str, *, paths: Paths, runner: Runner, prompt: Prompt
) -> int:
    """Store one secret value for an app, whether or not the app exists yet.

    Storing it ahead of the commit that declares it is the point: a deploy
    triggered from CI cannot prompt, so a newly declared secret would
    otherwise fail that deploy (see cli._prompt). It is also how a value is
    rotated, which is why an app already loading secrets is restarted."""
    if not _ENV_NAME.fullmatch(secret):
        raise ValueError(
            f"{secret!r} is not a valid environment variable name: letters, "
            "digits and underscores only, and not starting with a digit"
        )
    if secret in RESERVED_ENV_KEYS:
        raise ValueError(
            f"{secret} is a name npd itself gives a value to, so it cannot be a secret"
        )

    value = prompt(secret, f"value for {name}")
    if "\n" in value:
        # One KEY=VALUE per line is all an EnvironmentFile can express: the
        # value would come back truncated, and whatever followed the newline
        # would be read as another variable entirely.
        raise ValueError(
            f"the value for {secret} contains a newline, which an "
            "EnvironmentFile cannot represent"
        )

    env_file = paths.env_file(name)
    merge_secrets(env_file, {secret: value})
    print(f"{name}: wrote {secret} to {env_file}", flush=True)

    # Restart only when the running unit actually loads the env file. Before
    # the app declares the secret its unit has no EnvironmentFile= line, so a
    # restart would do nothing and claim otherwise.
    unit = paths.systemd_unit_file(name)
    result = 0
    if unit.exists() and "EnvironmentFile=" in unit.read_text():
        result = restart(name, paths=paths, runner=runner)
    else:
        print(f"{name}: will be used from the next deploy", flush=True)

    # The app may not be cloned yet, or not declare this secret: then nothing
    # says how to show it, and storing it was the job.
    try:
        config, _ = load_app(name, paths=paths, runner=runner)
    except (ConfigError, OSError):
        return result
    if secret in config.secrets:
        _show_fresh(config, [secret], paths=paths)
    return result


def show_secrets(name: str, *, paths: Paths, runner: Runner) -> int:
    """Print every secret npd.toml says how to show. Unlike a deploy it does so
    with no terminal too: it was asked to, and a deploy key cannot run it."""
    config, _ = load_app(name, paths=paths, runner=runner)
    if not config.secrets:
        print(f"{name}: declares no secrets")
        return 0
    values = read_env_file(paths.env_file(config.name))
    for key in sorted(config.secrets):
        if key not in values:
            print(f"{name}: {key} has no value yet; the next `npd update {name}` sets it")
            continue
        line = _shown(config, key, values[key])
        if line is None:
            print(f"{name}: {key} is hidden; its [secrets] entry has no `show`")
        elif not values[key]:
            print(f"{name}: {key} is empty")
        else:
            print(f"{name}: {key}: {line}")
    return 0


def restart(name: str, *, paths: Paths, runner: Runner) -> int:
    runner.run(["sudo", SYSTEMCTL, "restart", name])
    print(f"{name}: restarted {name}.service")
    config, _ = load_app(name, paths=paths, runner=runner)
    port = ports_in_use(paths).get(name)
    if port is None:
        return 0
    health_path = config.service.health_path if config.service else None
    print(_waiting_message(name, port, health_path), flush=True)
    if wait_healthy(port, health_path):
        print(f"{name}: healthy on port {port}")
        return 0
    print(f"{name}: FAILED health check on port {port} after restart", flush=True)
    _tail_journal(name)
    return 1


def logs(name: str, *, follow: bool) -> int:
    """journalctl is a command the USER watches, not one whose output the
    tool consumes — unlike everything else in this module, it must not go
    through Runner (RealRunner captures stdout/stderr, so `npd logs`
    would print nothing, and `-f` would capture an endless stream forever
    with nothing on screen). subprocess.call inherits the terminal directly,
    the same way dev.run_dev does for the foreground dev server."""
    argv = ["journalctl", "-u", name, "-n", "50"]
    if follow:
        argv.append("-f")
    else:
        argv.append("--no-pager")
    return subprocess.call(argv)  # not runner.run: output is for the user, not the tool


def _last_backup(name: str, *, paths: Paths, runner: Runner) -> tuple[bool, str]:
    """Back up an app that has just been stopped for good. Returns whether its
    data may now be deleted, and what to tell the person about to decide."""
    try:
        config, repo = load_app(name, paths=paths, runner=runner)
    except FileNotFoundError:
        # Without npd.toml nothing says what to back up, and never will.
        when = backup.last_success(name, paths)
        return True, (
            "There is no npd.toml left to say what to back up. "
            + (f"The last backup was {when:%Y-%m-%d %H:%M} UTC." if when
               else "As far as npd knows, this data is not backed up anywhere.")
        )
    except (ConfigError, OSError, ValueError) as exc:
        print(f"error: {name}: cannot tell what to back up: {exc}", file=sys.stderr, flush=True)
        return False, ""
    if config.backup is None:
        return True, f"{name} has no [backup], so this data is not backed up anywhere."
    try:
        restic.restic_env(name, paths)
    except restic.BackupNotSetUp as exc:
        return True, f"This data is not backed up anywhere: {exc}."
    if backup.nothing_to_save(config, repo, paths):
        return True, "Nothing that [backup] names was ever created, so no backup was taken."
    if backup.run_backup(
        config, repo, paths=paths, runner=runner, now=lambda: datetime.now(timezone.utc)
    ):
        return False, ""
    return True, (
        "What [backup] names was backed up just now, and that stays off this server. "
        "Nothing else here was, including the secrets."
    )


def _say_what_is_kept(name: str, paths: Paths) -> None:
    data = paths.data_dir(name)
    if data.is_dir() and any(data.iterdir()):
        print(f"{name}: its data is still in {data}, and is not backed up from now on", flush=True)


def remove(
    name: str,
    *,
    paths: Paths,
    runner: Runner,
    purge: bool,
    confirm: Callable[[str], bool],
) -> int:
    unit = paths.systemd_unit_file(name)
    clone = paths.clone_dir(name)
    env_file = paths.env_file(name)

    # owned_artifacts derives the set from ARTIFACT_KINDS, so a kind added
    # later is covered here too without editing this function.
    owned = owned_artifacts(name, paths)

    # Nothing anywhere named `name` -- most likely a typo'd app name. Without
    # this, remove() of an app that was never installed silently no-ops
    # (plan_changes/apply_changes have nothing to do) and still prints
    # "removed" and exits 0, making the typo invisible.
    if not owned and not clone.exists() and not env_file.exists():
        print(f"{name}: nothing to remove", file=sys.stderr)
        return 1

    # The generated config is already gone (a previous non-purge remove, or
    # someone deleted it by hand) but the clone and/or env file are still
    # here. Without --purge there is nothing left for this call to do, and
    # silently printing "removed" (nothing was) would be a lie -- point at
    # --purge instead, since that is exactly what is left to clean up.
    if not owned and not purge:
        print(
            f"{name}: nothing to remove — generated config is already gone "
            "(use --purge to also delete the clone and secrets)",
            file=sys.stderr,
        )
        return 1

    forget = _backup_units(name) if _disable_backup_timer(name, paths=paths, runner=runner) else []

    was_service = unit.exists()
    if was_service:
        runner.run(["sudo", SYSTEMCTL, "stop", name], check=False)
        runner.run(["sudo", SYSTEMCTL, "disable", name], check=False)

        # Confirm the stop actually took effect before deleting the unit
        # that defines it. If it did not, deleting the unit now would leave
        # a running service invisible to `npd list` (no port record, no
        # unit file) and awkward to kill by hand.
        result = runner.run(["sudo", SYSTEMCTL, "is-active", name], check=False)
        active = (result.stdout or "").strip()
        if active == "active":
            raise ValueError(
                f"{name}: still active after systemctl stop; "
                "stop it by hand before removing"
            )

    # Only when there's actually something to remove -- purge with no
    # generated config left (owned == []) has nothing for plan_changes to
    # do, and _report_changes must never print "config unchanged" here:
    # that phrase belongs to install/update, not remove.
    if owned:
        changes = plan_changes((), remove=owned)
        _report_changes(name, changes)
        actions = apply_changes(changes, runner=runner)
        _report_actions(name, actions)
    # One at a time: reset-failed stops at the first it does not know.
    for units in filter(None, (forget, [name] if was_service else [])):
        _forget_units(units, runner=runner)

    # After the app has stopped, so nothing can be written after it, and after
    # the config is gone, so a failure or Ctrl-C here leaves it plainly removed.
    may_delete, about_backup = _last_backup(name, paths=paths, runner=runner)
    if not may_delete:
        if purge:
            print(
                f"error: {name}: not deleting anything without a last backup. It is uninstalled, "
                f"and its files are all kept. Once `npd backup {name}` works, run "
                f"`npd remove --purge {name}` again",
                file=sys.stderr,
                flush=True,
            )
            return 1
        print(f"warning: {name}: the last backup failed; `npd backup {name}` tries again",
              flush=True)

    if purge:
        # published_paths, not a hardcoded pair: a static app also leaves
        # its live symlink and versioned build directories under
        # paths.static, and those are just as much "this app's data" as the
        # clone and env file -- left out, --purge would silently leave the
        # live build and its rollback copy behind forever. published_paths
        # only ever matches this exact name or a "<name>-" prefix, so a
        # differently-named app's files are never at risk.
        targets = [clone, env_file, paths.data_dir(name)] + published_paths(name, paths)
        existing = [t for t in targets if t.exists() or t.is_symlink()]
        listing = "\n".join(f"  {t}" for t in existing)
        if not existing or not confirm(
            f"permanently delete:\n{listing}\n{about_backup}\n"
        ):
            print("keeping the clone, env file, and any published static build")
            _say_what_is_kept(name, paths)
            return 0
        for target in existing:
            if target.is_symlink() or target.is_file():
                target.unlink()
            else:
                shutil.rmtree(target)
        backup.forget_status(name, paths)
    else:
        _say_what_is_kept(name, paths)
    print(f"{name}: removed")
    return 0
