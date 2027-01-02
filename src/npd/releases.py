"""An app's releases: building one, switching to it, going back, and clearing up.

`current` is a link to the live release, and everything about a release is in its
folder, so there is no other record of what is live. The exception is `unfinished`,
which exists only during a switch and names the release to go back to. If npd is
stopped in the middle, `settle` finishes the job.

A release's `code` was written by the app's build, so npd takes nothing in it on
trust: it reads no file there, and acts on it only as the build user."""

import os
import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from npd import envfile, render, systemd
from npd.asuser import run_as
from npd.config import AppConfig, parse_config
from npd.health import wait_healthy
from npd.paths import MANAGED_HEADER, build_user
from npd.server import Server

ID_LENGTH = 12
_ID = re.compile(rf"[0-9a-f]{{{ID_LENGTH}}}")


class DeployFailed(Exception):
    """A release could not be made or switched to. What was live still is."""


@dataclass(frozen=True)
class Release:
    app: str
    folder: Path

    @property
    def id(self) -> str:
        return self.folder.name

    @property
    def code(self) -> Path:
        return self.folder / "code"

    @property
    def complete(self) -> bool:
        """`settings` is written last, once the build has worked."""
        return (self.folder / "settings").exists()

    @cached_property
    def settings(self) -> dict[str, str]:
        return envfile.read(self.folder / "settings")

    @property
    def commit(self) -> str:
        return self.settings["NPD_COMMIT"]

    @property
    def port(self) -> int | None:
        return int(self.settings["PORT"]) if "PORT" in self.settings else None

    @cached_property
    def config(self) -> AppConfig:
        # npd's own copy, from git: the build could have changed the one in `code`.
        return parse_config((self.folder / "npd.toml").read_text(), repo_name=self.app)


def _release(app: str, id: str, server: Server) -> Release:
    return Release(app, server.paths.releases(app) / id)


def live(app: str, server: Server) -> Release | None:
    try:
        target = Path(os.readlink(server.paths.current(app)))
    except FileNotFoundError:
        return None
    return _release(app, target.name, server) if _ID.fullmatch(target.name) else None


def apps(server: Server) -> list[str]:
    """Every app with a live release."""
    if not server.paths.apps.is_dir():
        return []
    return sorted(p.name for p in server.paths.apps.iterdir() if live(p.name, server))


def _point(link: Path, target: str) -> None:
    """Make or move a link in one step, so it never points nowhere."""
    temporary = link.with_name(f".{link.name}.new")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target)
    os.replace(temporary, link)
    envfile.sync_folder(link.parent)


# --- building ---------------------------------------------------------------


def _inside_code(release: Release, folder: str, key: str) -> None:
    """Where a folder from npd.toml really is, now that the build has run: a link
    in the repository, or made by the build, can point anywhere."""
    if not folder:
        return
    code = release.code.resolve()
    real = (code / folder).resolve()
    if not real.is_dir():
        raise DeployFailed(f"{key} is {folder!r}, which is not a folder after the build")
    if real != code and code not in real.parents:
        raise DeployFailed(
            f"{key} is {folder!r}, which is a link to outside the app's own code, so it was refused"
        )


def _generated(release: Release, names: list[str], server: Server) -> dict[str, str]:
    """The secrets the build made, read as the build user: a link there could
    otherwise have npd read one of its own files into the app's secrets. What
    a command printed is never in an error, which may end up in a public log."""
    user, folder = build_user(release.app), release.code / render.GENERATED_FOLDER
    values = {}
    for name in names:
        done = run_as(user, ["cat", "--", str(folder / name)], runner=server.runner, check=False)
        value = (done.stdout or "").removesuffix("\n")
        command = release.config.secrets[name].command
        if done.returncode != 0 or not value.strip():
            raise DeployFailed(f"{name} was not generated: `{command}` printed nothing")
        try:
            envfile.dump({name: value})
        except ValueError:
            raise DeployFailed(
                f"{name} was not generated: `{command}` printed more than one line"
            ) from None
        values[name] = value
    if names:
        run_as(user, ["rm", "-rf", "--", str(folder)], runner=server.runner)
    return values


def build(app: str, commit: str, toml: str, archive, generate: list[str], server: Server) -> tuple[Release, dict[str, str]]:
    """Make the release's folder and build in it, as the app's build user. Returns
    it, without its `settings` yet, and the secrets the build made.

    `archive(path)` writes the commit's files there as a tar."""
    release = _release(app, commit[:ID_LENGTH], server)
    if release.complete:
        return release, {}
    systemd.stop_build(app, runner=server.runner)
    delete(release, server)  # what a build that was stopped left
    user, folder = build_user(app), release.folder
    # It has the build user's group from `releases`, which lets that user in to make
    # `code`. Closed again before anything from the repository runs.
    folder.mkdir()
    folder.chmod(0o775)
    run_as(user, ["mkdir", "-m", "755", "--", str(release.code)], runner=server.runner)
    folder.chmod(0o755)

    envfile.write_atomically(folder / "npd.toml", toml)
    config = release.config
    archive(folder / "source.tar")
    (folder / "source.tar").chmod(0o644)
    script = render.build_text(config, code=release.code, generate=generate)
    envfile.write_atomically(folder / "build", script)
    building = server.paths.building(app)
    _point(building, f"releases/{release.id}")
    try:
        if not systemd.run_build(app, runner=server.runner):
            raise DeployFailed(
                "the build failed; its output is above, and in `npd logs --build "
                f"{app}`. A build that used too much memory or time is stopped"
            )
        if config.service:
            _inside_code(release, config.service.workdir, "service.workdir")
        if config.is_static:
            assert config.build is not None
            _inside_code(release, config.build.output, "build.output")
        secrets = _generated(release, generate, server)
        if config.service:
            envfile.write_atomically(folder / "start", render.start_text(config))
    except BaseException:
        delete(release, server)
        raise
    finally:
        building.unlink(missing_ok=True)
    (folder / "source.tar").unlink()
    (folder / "build").unlink()
    return release, secrets


def finish(release: Release, values: dict[str, str]) -> Release:
    """Write the release's settings, which makes it one that can be switched to."""
    os.sync()  # the build's files, which must be on disk before this says they are
    envfile.write_atomically(release.folder / "settings", render.settings_text(values))
    return Release(release.app, release.folder)  # without the old cached settings


def delete(release: Release, server: Server) -> None:
    """Delete a release. Its code belongs to the build user, and `find` and `chmod -R`
    don't follow links in it."""
    if not release.folder.exists():
        return
    (release.folder / "settings").unlink(missing_ok=True)  # so it is never half a release
    if release.code.exists():
        user, code = build_user(release.app), str(release.code)
        run_as(user, ["chmod", "-R", "u+rwX", "--", code], runner=server.runner)
        run_as(user, ["find", code, "-mindepth", "1", "-delete"], runner=server.runner)
        release.code.rmdir()
    for file in release.folder.iterdir():
        file.unlink()
    release.folder.rmdir()


def keep_only(app: str, keep: list[Release | None], server: Server) -> None:
    folder = server.paths.releases(app)
    kept = {release.id for release in keep if release}
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        if path.name not in kept:
            delete(Release(app, path), server)


# --- nginx ------------------------------------------------------------------


def nginx_text(config: AppConfig, port: int | None, server: Server) -> str | None:
    code = server.paths.current(config.name) / "code"
    return render.nginx_text(config, port=port, code=code)


def _nginx_file(app: str, server: Server) -> tuple[Path, str | None]:
    file = server.paths.nginx_file(app)
    text = file.read_text() if file.exists() else None
    if text is not None and not text.startswith(MANAGED_HEADER):
        raise DeployFailed(
            f"{file} was not made by npd, so it was left alone; move it if npd should own it"
        )
    return file, text


def _put(file: Path, text: str | None) -> None:
    if text is None:
        file.unlink(missing_ok=True)
    else:
        envfile.write_atomically(file, text)


def write_nginx(app: str, text: str | None, server: Server) -> bool:
    """Write an app's nginx file if nginx accepts the whole config with it, and
    otherwise put back what was there. Returns whether it changed. nginx isn't
    reloaded yet."""
    file, before = _nginx_file(app, server)
    if text == before:
        return False
    _put(file, text)
    problem = systemd.test_nginx(runner=server.runner)
    if problem:
        _put(file, before)
        raise DeployFailed(f"nginx refused the new config, so nothing was changed:\n{problem}")
    return True


# --- switching --------------------------------------------------------------


def _run(release: Release, server: Server) -> None:
    """Have `current` be what runs and is served. Always restarts, so that what
    answers afterwards is this release and not an old process."""
    unit = systemd.app_unit(release.app)
    if release.config.is_static:
        systemd.stop_and_disable(unit, runner=server.runner)
    else:
        systemd.enable(unit, runner=server.runner)
        systemd.restart(unit, runner=server.runner)


def healthy(release: Release, server: Server) -> bool:
    """Whether the app answers, and it is systemd's process that does."""
    if release.port is None:
        return True
    assert release.config.service is not None
    path = release.config.service.health_path
    where = f"127.0.0.1:{release.port}{path}" if path else f"port {release.port}"
    print(f"{release.app}: waiting for {where} to answer", flush=True)
    unit = systemd.app_unit(release.app)
    if wait_healthy(release.port, path) and systemd.state(unit, runner=server.runner) == "active":
        print(f"{release.app}: healthy", flush=True)
        return True
    print(f"{release.app}: FAILED its health check; the end of its log:", flush=True)
    systemd.show_logs(unit, lines=20, quiet=True)
    return False


def switch(to: Release, server: Server) -> bool:
    """Make `to` live. Returns whether it is, as it goes back to the previous
    release if this one doesn't answer. A first release has none, so it is left
    running."""
    app, paths = to.app, server.paths
    previous = live(app, server)
    if previous and previous.id == to.id:
        previous = None  # the same build with new settings, so there is nothing to go back to
    # Before anything changes, and on disk before this returns.
    envfile.write_atomically(paths.unfinished(app), previous.id if previous else "")
    try:
        write_nginx(app, nginx_text(to.config, to.port, server), server)
    except DeployFailed:
        paths.unfinished(app).unlink()
        raise
    _point(paths.current(app), f"releases/{to.id}")
    return _complete(to, previous, server)


def settle(app: str, server: Server) -> None:
    """Finish a switch that was interrupted, at whatever step. It does every step
    again, so it can be interrupted too."""
    marker = server.paths.unfinished(app)
    if not marker.exists():
        return
    print(f"{app}: finishing a deploy that was interrupted", flush=True)
    target = live(app, server)
    if target is None:  # a first release, stopped before it was live
        write_nginx(app, None, server)
        systemd.reload_nginx(runner=server.runner)
        marker.unlink()
        return
    id = marker.read_text()
    previous = _release(app, id, server) if _ID.fullmatch(id) and id != target.id else None
    write_nginx(app, nginx_text(target.config, target.port, server), server)
    _complete(target, previous if previous and previous.complete else None, server)


def _complete(to: Release, previous: Release | None, server: Server) -> bool:
    app = to.app
    systemd.reload_nginx(runner=server.runner)
    _run(to, server)
    good = healthy(to, server)
    if not good and previous:
        print(f"{app}: going back to {previous.id}", flush=True)
        write_nginx(app, nginx_text(previous.config, previous.port, server), server)
        _point(server.paths.current(app), f"releases/{previous.id}")
        systemd.reload_nginx(runner=server.runner)
        _run(previous, server)
        if not healthy(previous, server):
            print(f"{app}: the previous version doesn't answer either; it is left running", flush=True)
    server.paths.unfinished(app).unlink()
    envfile.sync_folder(server.paths.app(app))
    if not good and previous:
        delete(to, server)
    return good
