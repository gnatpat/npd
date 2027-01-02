"""The commands about apps, as the server carries them out. server_cli.py holds
npd's lock around each one that changes something."""

import difflib
import os
import shutil
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from npd import backup, envfile, releases, render, restore, systemd
from npd.asuser import APP_PATH, app_data, argv_as
from npd.config import RESERVED_ENV_KEYS, VARIABLE, AppConfig, ConfigError, SecretConfig, parse_config
from npd.paths import app_name_error, app_user, build_user, expand_public_url, public_url
from npd.releases import DeployFailed, Release
from npd.repos import FULL_COMMIT, Address, Refused, Repository, parse_address
from npd.server import Server

# Asks for a secret's value: its name, and what it is for. None when there is
# nobody to ask.
Prompt = Callable[[str, str], str]

MIN_FREE_BYTES = 1024**3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _repository(address: Address, server: Server) -> Repository:
    return Repository(server.paths.repository(str(address)), address.url, runner=server.runner)


def _address_of(app: str, server: Server) -> Address | None:
    """Where an app came from. Kept until a purge, as its data is."""
    try:
        text = server.paths.repo_file(app).read_text().strip()
    except FileNotFoundError:
        return None
    return parse_address(text, server.settings.allowed_repos)


def _target(target: str, server: Server) -> Address:
    """An address, an app's name, or the name of a repository of the one owner
    that npd may fetch from."""
    if "/" not in target:
        if app_name_error(target) is None:
            known = _address_of(target, server)
            if known:
                return known
        if len(server.settings.allowed_repos) != 1:
            raise Refused(f"there is no app {target!r}; give its address, like github.com/me/{target}")
        target = f"{server.settings.allowed_repos[0]}/{target}"
    return parse_address(target, server.settings.allowed_repos)


def _live(app: str, server: Server) -> Release:
    release = releases.live(app, server)
    if release is None:
        raise ValueError(f"there is no app {app!r} on this server; `npd list` shows them")
    return release


# --- deploying --------------------------------------------------------------


def _check_name(app: str, address: Address, server: Server) -> None:
    owner = _address_of(app, server)
    if owner is not None and owner != address:
        raise Refused(
            f"{address}'s npd.toml says its name is {app}, but {app} came from {owner}; choose "
            f"another name, or `npd remove --purge {app}` first, which deletes its data"
        )


def _check_route(config: AppConfig, server: Server) -> None:
    """Two apps with one address make nginx refuse the whole config, and here the
    message can name them both."""
    if config.nginx is None:
        return
    for file in server.paths.nginx.glob("*.conf"):
        if file.stem != config.name and f"location {config.nginx.path} {{" in file.read_text():
            raise DeployFailed(f"{config.nginx.path} is already served by {file.stem}")


def _port(config: AppConfig, server: Server) -> int | None:
    """An app keeps the port it has, as read from the live releases."""
    if config.service is None:
        return None
    ports = {app: _live(app, server).port for app in releases.apps(server)}
    mine = ports.pop(config.name, None)
    taken = {port: app for app, port in ports.items()}
    pinned = config.service.port
    if pinned is not None:
        if pinned in taken:
            raise DeployFailed(f"port {pinned} is already used by {taken[pinned]}")
        return pinned
    if mine is not None:
        return mine
    settings = server.settings
    for port in range(settings.port_range_start, settings.port_range_end):
        if port not in taken:
            return port
    raise DeployFailed(
        f"no free port from {settings.port_range_start} to {settings.port_range_end - 1}"
    )


def _check_space(server: Server) -> None:
    free = shutil.disk_usage(server.paths.root).free
    if free < MIN_FREE_BYTES:
        raise DeployFailed(
            f"only {free // 1024**2} MB of disk is free, and a full disk would stop every app, "
            "so nothing was built"
        )


def _ask_for_secrets(config: AppConfig, prompt: Prompt | None, server: Server) -> tuple[list[str], list[str]]:
    """Ask for each secret that has no value yet, or say how to set them. Returns
    the ones just set, and the ones the build has to make."""
    file = server.paths.secrets_file(config.name)
    missing = [name for name in sorted(config.secrets) if name not in envfile.read(file)]
    asked = [name for name in missing if config.secrets[name].command is None]
    if asked and prompt is None:
        raise DeployFailed(
            f"{config.name} needs {'a secret' if len(asked) == 1 else 'secrets'} first. On your "
            "laptop, run:\n"
            + "\n".join(f"  npd secret set {config.name} {name}" for name in asked)
            + "\nthen run this job again"
        )
    if asked:
        assert prompt is not None
        _store(config.name, {n: prompt(n, config.secrets[n].description) for n in asked}, server)
    return asked, [name for name in missing if name not in asked]


def _store(app: str, secrets: dict[str, str], server: Server) -> None:
    file = server.paths.secrets_file(app)
    envfile.write(file, envfile.read(file) | secrets)


def deploy(
    target: str, commit: str | None, *, push: bool, prompt: Prompt | None, server: Server
) -> int:
    """Put a commit online: what GitHub asks for after a push, or a person by hand,
    who may also go back to an older one."""
    address = _target(target, server)
    repo = _repository(address, server)
    if push and not FULL_COMMIT.fullmatch(commit or ""):
        raise Refused("a push has to name the whole commit")
    tip = repo.fetch()
    commit = repo.resolve(commit) if commit else tip
    repo.check_on_branch(commit)
    toml = repo.read_file(commit, "npd.toml")
    config = parse_config(toml, repo_name=address.name)
    app = config.name
    _check_name(app, address, server)

    # First, as it decides what is live.
    releases.settle(app, server)
    live = releases.live(app, server)
    if push:
        repo.check_push(commit, live=live.commit if live else None)
    _check_route(config, server)
    port = _port(config, server)
    _check_space(server)

    # Again for an app that has them, in case npd's setup has changed.
    systemd.start(systemd.user_unit(app), runner=server.runner)
    envfile.write_atomically(server.paths.repo_file(app), f"{address}\n")
    hint = None if live else restore.hint(config, server)
    asked, generate = _ask_for_secrets(config, prompt, server)

    values = render.settings_values(
        config, port=port, commit=commit,
        data_dir=server.paths.data_dir(app), site=server.settings.site_url,
    )  # fmt: skip
    if live and live.commit == commit and generate:
        raise DeployFailed(
            f"{', '.join(generate)} has no value, and is only made in a new build; set it with "
            f"`npd secret set {app} {generate[0]}`"
        )
    if live and not asked and live.settings == values:
        unit = systemd.app_unit(app)
        up = config.is_static or systemd.state(unit, runner=server.runner) == "active"
        if up and _nginx_now(app, server) == releases.nginx_text(config, port, server):
            print(f"{app}: {commit[:12]} is already live", flush=True)
            repo.mark_deployed(commit)
            return 0

    print(f"{app}: deploying {commit[:12]}", flush=True)
    if generate:  # a release that is already built would not make them
        releases.delete(releases._release(app, commit[: releases.ID_LENGTH], server), server)
    release, made = releases.build(
        app, commit, toml, lambda to: repo.archive(commit, to), generate, server
    )
    if made:
        _store(app, made, server)
        for name in made:
            print(f"{app}: made {name}; `npd secret show {app}` prints it", flush=True)
    good = releases.switch(releases.finish(release, values), server)
    now_live = releases.live(app, server)
    if good:
        repo.mark_deployed(commit)
        where = f" at {public_url(config.nginx.path, server.settings.site_url)}/" if config.nginx else ""
        print(f"{app}: {commit[:12]} is live{where}", flush=True)
    previous = live if now_live and live and live.id != now_live.id else None
    if previous is None and live and now_live and live.id == now_live.id:
        previous = _other(app, now_live, server)
    releases.keep_only(app, [now_live, previous], server)
    # Even after a failed health check: its data still needs backing up.
    _set_up_backups(config if good or not live else live.config, server)
    _show_new(config, asked + list(made), server)
    if hint:
        print(f"hint: {hint}", flush=True)
    if live is None and config.after_install:
        return _after_install(config, good, server) or (0 if good else 1)
    return 0 if good else 1


def _nginx_now(app: str, server: Server) -> str | None:
    """The app's nginx file as it is now."""
    file = server.paths.nginx_file(app)
    return file.read_text() if file.exists() else None


def _other(app: str, live: Release, server: Server) -> Release | None:
    """The release kept beside the live one, if there is one."""
    folder = server.paths.releases(app)
    others = [Release(app, p) for p in folder.iterdir() if p.name != live.id]
    complete = [r for r in others if r.complete]
    return max(complete, key=lambda r: (r.folder / "settings").stat().st_mtime, default=None)


def _set_up_backups(config: AppConfig, server: Server) -> None:
    """Start or stop the nightly backup, and say if backups aren't working. Only
    ever warns, as the app is already live."""
    timer = systemd.backup_timer(config.name)
    if config.backup is None:
        systemd.stop_and_disable(timer, runner=server.runner)
        return
    try:
        systemd.enable(timer, runner=server.runner)
        systemd.start(timer, runner=server.runner)
    except subprocess.CalledProcessError as exc:
        _warn(f"{config.name}: its nightly backup could not be turned on: {(exc.stderr or '').strip()}")
    problem = backup.health(config, server, _now())
    if problem:
        _warn(problem)


def _warn(text: str) -> None:
    # Shown at the top of the run on GitHub, and not only in its log.
    github = os.environ.get("NPD_ANNOTATE") == "github"
    print(f"::warning title=npd::{text}" if github else f"warning: {text}", flush=True)


def _after_install(config: AppConfig, good: bool, server: Server) -> int:
    """The command an app's first deploy ends with. Only named without a terminal,
    as it may print a sign-in link and the output may be a public log."""
    assert config.after_install is not None
    again = f"npd run {config.name} {config.after_install}"
    if not good or not sys.stdout.isatty():
        print(f"{config.name}: to finish setting up, run `{again}` on your laptop", flush=True)
        return 0
    if run_command(config.name, config.after_install, [], server=server) == 0:
        return 0
    print(f"error: {config.name} is live, but `{again}` failed", file=sys.stderr)
    return 1


# --- looking ----------------------------------------------------------------


@dataclass(frozen=True)
class AppStatus:
    name: str
    port: int | None = None
    route: str | None = None
    active: str = "unknown"
    backup: str = "-"
    commit: str = ""
    behind: int | None = None
    note: str | None = None


def _status(app: str, server: Server, fetch: bool) -> AppStatus:
    release = _live(app, server)
    config = release.config
    unit = systemd.app_unit(app)
    note = "a deploy was interrupted; deploy again to finish it"
    behind = None
    if fetch:
        address = _address_of(app, server)
        if address:
            repo = _repository(address, server)
            behind = len(repo.log(release.commit, repo.fetch()))
    return AppStatus(
        name=app,
        port=release.port,
        route=config.nginx.path if config.nginx else None,
        active="static" if config.is_static else systemd.state(unit, runner=server.runner),
        backup=backup.status_text(app, server.paths, _now()) if config.backup else "-",
        commit=release.id,
        behind=behind,
        note=note if server.paths.unfinished(app).exists() else None,
    )


def list_apps(server: Server, *, fetch: bool = False) -> list[AppStatus]:
    """One app that can't be read doesn't hide the others: this is the command
    someone uses to find out what is wrong."""
    found = []
    for app in releases.apps(server):
        try:
            found.append(_status(app, server, fetch))
        except (ConfigError, ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
            found.append(AppStatus(app, note=f"error: {exc}"))
    return found


def diff(app: str, server: Server) -> int:
    """What a deploy of the default branch would bring: its commits, and the
    settings npd would make from it. Changes nothing."""
    release = _live(app, server)
    address = _address_of(app, server)
    assert address is not None
    repo = _repository(address, server)
    tip = repo.fetch()
    for line in repo.log(release.commit, tip):
        print(line)
    config = parse_config(repo.read_file(tip, "npd.toml"), repo_name=address.name)
    port = _port(config, server)
    values = render.settings_values(
        config, port=port, commit=tip,
        data_dir=server.paths.data_dir(app), site=server.settings.site_url,
    )  # fmt: skip
    pairs = [
        ("settings", render.settings_text(release.settings), render.settings_text(values)),
        ("start", render.start_text(release.config) if release.config.service else "",
         render.start_text(config) if config.service else ""),
        ("nginx", _nginx_now(app, server) or "", releases.nginx_text(config, port, server) or ""),
    ]  # fmt: skip
    for name, before, after in pairs:
        lines = (before.splitlines(keepends=True), after.splitlines(keepends=True))
        print("".join(difflib.unified_diff(*lines, f"live/{name}", f"new/{name}")), end="")
    if release.commit == tip:
        print(f"{app}: the newest commit is live")
    return 0


def logs(app: str, *, follow: bool, build: bool, server: Server) -> int:
    _known(app, server)
    unit = systemd.build_unit(app) if build else systemd.app_unit(app)
    return systemd.show_logs(unit, lines=200 if build else 50, follow=follow)


def _known(app: str, server: Server) -> None:
    if not server.paths.app(app).is_dir():
        raise ValueError(f"there is no app {app!r} on this server; `npd list` shows them")


# --- running ----------------------------------------------------------------


def restart(app: str, server: Server) -> int:
    release = _live(app, server)
    if release.config.is_static:
        raise ValueError(f"{app} is static, so there is nothing to restart")
    if server.paths.unfinished(app).exists():
        # This restarts it too, and goes back if the new version doesn't answer.
        releases.settle(app, server)
        return 0 if releases.live(app, server) == release else 1
    systemd.restart(systemd.app_unit(app), runner=server.runner)
    print(f"{app}: restarted", flush=True)
    return 0 if releases.healthy(release, server) else 1


def run_command(app: str, command: str | None, args: list[str], *, server: Server) -> int:
    """Run one of the app's [commands] as the app's user with the app's settings, or
    list them. Straight to the terminal, so not through Runner."""
    release = _live(app, server)
    config = release.config
    if command is None:
        for name in sorted(config.commands):
            print(f"npd run {app} {name}")
        if not config.commands:
            print(f"{app}: declares no [commands]")
        return 0
    if command not in config.commands:
        raise ValueError(
            f"{app} has no command {command!r}; its npd.toml has "
            + (", ".join(sorted(config.commands)) or "no [commands]")
        )
    assert config.service is not None
    values = {
        **release.settings,
        "PATH": APP_PATH,
        "HOME": f"/var/cache/npd/{app}",
        "UV_PYTHON_INSTALL_DIR": "/opt/npd/python",
        "UV_PYTHON_DOWNLOADS": "never",
    }
    folder = server.paths.current(app) / "code" / config.service.workdir
    # The folder is an argument, as the shell must not read anything into its name.
    script = f'umask 077; cd -- "$1" || exit 1; shift; {config.commands[command]} "$@"'
    secrets = envfile.read(server.paths.secrets_file(app))
    argv = ["/usr/bin/env", *(f"{k}={v}" for k, v in sorted(values.items())),
            "/bin/bash", "-c", script, command, str(folder), *args]  # fmt: skip
    sys.stdout.flush()
    return subprocess.call(
        argv_as(app_user(app), argv, keep=secrets), env={**os.environ, **secrets}, cwd="/"
    )


# --- secrets ----------------------------------------------------------------


def _shown(secret: SecretConfig, value: str, route: str, site: str) -> str | None:
    """What to print for a secret, or None if it is never printed: a value someone
    typed stays hidden unless npd.toml says how to show it."""
    if secret.show is not None:
        # Once the address is in, config.py allows only the secret's own variable.
        # The value goes in last, so it is never itself expanded.
        return VARIABLE.sub(lambda _: value, expand_public_url(secret.show, route, site))
    return value if secret.command is not None else None


def _line(config: AppConfig, name: str, value: str, server: Server) -> str | None:
    route = config.nginx.path if config.nginx else ""
    return _shown(config.secrets[name], value, route, server.settings.site_url)


def _show_new(config: AppConfig, names: list[str], server: Server) -> None:
    """Print the secrets that were just set, to a person. Without a terminal the
    output is probably GitHub's log, which must never hold them."""
    if not sys.stdout.isatty():
        return
    values = envfile.read(server.paths.secrets_file(config.name))
    for name in names:
        line = _line(config, name, values[name], server) if values.get(name) else None
        if line is not None:
            print(f"{config.name}: {name}: {line}", flush=True)


def set_secret(app: str, name: str, *, prompt: Prompt, server: Server) -> int:
    """Store one value, and restart the app if it uses it. It can be set before
    the commit that needs it, so that commit's push doesn't fail."""
    _known(app, server)
    if not envfile.ENV_NAME.fullmatch(name):
        raise ValueError(
            f"{name!r} is not a valid environment variable name: letters, digits and "
            "underscores only, and not starting with a digit"
        )
    if name in RESERVED_ENV_KEYS:
        raise ValueError(f"{name} is a name npd itself gives a value to, so it can't be a secret")
    _store(app, {name: prompt(name, f"value for {app}")}, server)
    print(f"{app}: stored {name}", flush=True)
    release = releases.live(app, server)
    if release is None or name not in release.config.secrets:
        print(f"{app}: it is used from the next deploy that declares it", flush=True)
        return 0
    result = restart(app, server)
    _show_new(release.config, [name], server)
    return result


def show_secrets(app: str, server: Server) -> int:
    """Print every secret npd.toml says how to show. Without a terminal too, unlike
    a deploy: it was asked to, and GitHub's key can't run it."""
    config = _live(app, server).config
    if not config.secrets:
        print(f"{app}: declares no secrets")
    values = envfile.read(server.paths.secrets_file(app))
    for name in sorted(config.secrets):
        if not values.get(name):
            print(f"{app}: {name} has no value")
            continue
        line = _line(config, name, values[name], server)
        print(f"{app}: {name}: {line}" if line is not None
              else f"{app}: {name} is hidden; its [secrets] entry has no `show`")  # fmt: skip
    return 0


# --- removing ---------------------------------------------------------------


def _last_backup(app: str, release: Release | None, server: Server) -> tuple[bool, str]:
    """Back up an app that has just been stopped for good. Returns whether its data
    may now be deleted, and what to tell the person about to decide."""
    if release is None:
        when = backup.last_success(app, server.paths)
        return True, (
            f"The last backup was {when:%Y-%m-%d %H:%M} UTC." if when
            else "As far as npd knows, this data is not backed up anywhere."
        )  # fmt: skip
    config = release.config
    if config.backup is None:
        return True, f"{app} has no [backup], so this data is not backed up anywhere."
    why = backup.not_set_up(app, server.paths)
    if why:
        return True, f"This data is not backed up anywhere: {why}."
    if backup.nothing_to_save(config, server):
        return True, "Nothing that [backup] names was ever made, so no backup was taken."
    if backup.run_backup(config, server, now=_now) != 0:
        return False, ""
    return True, (
        "What [backup] names was backed up just now, and that stays off this server. "
        "Nothing else here was, including the secrets."
    )


def remove(app: str, *, purge: bool, confirm: Callable[[str], bool], server: Server) -> int:
    """Take an app offline, keeping its secrets and data unless `purge`. A later
    push brings it back."""
    _known(app, server)
    paths, runner = server.paths, server.runner
    data, work, cache = paths.data_dir(app), paths.work_dir(app), paths.build_cache(app)
    release = releases.live(app, server)
    if release is None and not purge:
        raise ValueError(f"{app} is already removed; --purge also deletes its secrets and data")

    for unit in (systemd.backup_timer(app), systemd.app_unit(app)):
        systemd.stop_and_disable(unit, runner=runner)
    # Anything else, and no answer, could mean it is still writing its data.
    if systemd.state(systemd.app_unit(app), runner=runner) not in ("inactive", "failed"):
        raise ValueError(f"{app} may still be running after it was told to stop, so nothing was removed")
    if releases.write_nginx(app, None, server):
        systemd.reload_nginx(runner=runner)
    print(f"{app}: offline", flush=True)

    # After it has stopped, so nothing is written after its last backup.
    may_delete, about = _last_backup(app, release, server)
    if not may_delete:
        # With its release it can still be backed up, which needs its npd.toml.
        print(
            f"error: {app}: its last backup failed, so nothing was deleted. Once `npd backup {app}` "
            f"works, run `npd remove {'--purge ' if purge else ''}{app}` again",
            file=sys.stderr, flush=True,
        )  # fmt: skip
        return 1

    with suppress(FileNotFoundError):
        paths.current(app).unlink()
    paths.unfinished(app).unlink(missing_ok=True)
    releases.keep_only(app, [], server)
    kept = app_data(app_user(app), "count", {"folder": str(data)}, runner=runner)["files"]
    if purge:
        if not confirm(
            f"permanently delete {app}'s secrets and its data ({kept} files in {data})?\n{about}\n"
        ):
            print(f"{app}: removed, and its secrets and data are kept", flush=True)
            return 0
        for folder in (data, work):
            app_data(app_user(app), "empty", {"folder": str(folder)}, runner=runner)
        app_data(build_user(app), "empty", {"folder": str(cache)}, runner=runner)
        paths.secrets_file(app).unlink(missing_ok=True)
        paths.repo_file(app).unlink(missing_ok=True)
        backup.forget_status(app, paths)
        print(f"{app}: removed, and its secrets and data deleted", flush=True)
        return 0
    if kept:
        print(f"{app}: its data is kept in {data}, and not backed up from now on", flush=True)
    print(f"{app}: removed", flush=True)
    return 0
