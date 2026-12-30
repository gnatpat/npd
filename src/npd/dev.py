import os
import shlex
import subprocess
import sys
import threading
from pathlib import Path

from npd.config import AppConfig
from npd.paths import expand_data_dir, expand_public_url, public_url
from npd.proxy import serve
from npd.runner import Runner
from npd.secrets import missing_secrets, read_env_file

DEFAULT_DEV_PORT = 8000
# Inside the checkout (gitignored by the app) so dev data never touches the
# server-style data root.
DEV_DATA_DIR = ".npd-data"


class MissingSecrets(Exception):
    def __init__(self, names: list[str], descriptions: dict[str, str]):
        self.names = names
        detail = "\n".join(f"  {n} — {descriptions[n]}" for n in names)
        super().__init__(
            "missing secrets; add them to a gitignored .env in the repo root:\n"
            + detail
        )


def resolve_env(
    config: AppConfig, dotenv: dict[str, str], *, port: int, repo: Path, prefix: bool = False
) -> dict[str, str]:
    """The environment `npd dev` runs the app with. Fails up front when a
    declared secret has no value, rather than letting the app die confusingly."""
    absent = missing_secrets(config.secrets, dotenv)
    if absent:
        raise MissingSecrets(absent, {n: config.secrets[n].description for n in absent})

    data_dir = repo / DEV_DATA_DIR
    data_dir.mkdir(exist_ok=True)
    env = dict(os.environ)
    route = config.nginx.path if prefix and config.nginx else ""
    url = public_url(route, site=f"http://localhost:{port}")
    for key, value in config.env.items():
        env[key] = expand_public_url(expand_data_dir(value, data_dir), url)
    env.update({name: dotenv[name] for name in config.secrets})
    # Safe to set PORT last and unconditionally: config.py reserves PORT and
    # PATH, so neither [env] nor [secrets] can contain them.
    env["PORT"] = str(port)
    env["NPD_DATA_DIR"] = str(data_dir)
    return env


def dev_command(config: AppConfig) -> str:
    if config.is_static:
        raise ValueError("a static app has no start command")
    assert config.service is not None
    return config.dev_start or config.service.start


def dev_workdir(config: AppConfig, repo: Path) -> Path:
    sub = config.service.workdir if config.service else ""
    return repo / sub if sub else repo


def run_dev(
    config: AppConfig,
    repo: Path,
    *,
    port: int = DEFAULT_DEV_PORT,
    build: bool = False,
    prefix: bool = False,
    runner: Runner,
) -> int:
    """Run the app in the foreground. Returns the child's exit code."""
    env = resolve_env(config, read_env_file(repo / ".env"), port=port, repo=repo, prefix=prefix)

    if build and config.build:
        workdir = repo / config.build.workdir if config.build.workdir else repo
        for step in config.build.steps:
            print(f"[build] {step}")
            # As with the static branch below: this is a long-running
            # foreground step the user watches, not one whose output the
            # tool should consume. runner.run (RealRunner) sets
            # capture_output=True, which would swallow it and leave the
            # terminal silent until a bare failure. Use subprocess.call
            # directly, as commands._run_build does for the same reason,
            # and raise CalledProcessError ourselves so a failed build step
            # still stops `npd dev --build` instead of continuing on to
            # run the app against a half-built tree.
            returncode = subprocess.call(shlex.split(step), cwd=workdir, env=env)
            if returncode != 0:
                raise subprocess.CalledProcessError(returncode, step)

    if config.is_static:
        output = repo / config.build.output
        print(f"[dev] serving {output} on http://127.0.0.1:{port}")
        # sys.executable, not a bare "python": the target server (and some
        # laptops) have only python3 on PATH, but this process is already
        # running under an interpreter that is guaranteed to exist.
        return subprocess.call(
            [sys.executable, "-m", "http.server", str(port), "--directory", str(output)],
        )

    app_port = port
    if prefix:
        if config.nginx is None:
            raise ValueError("--prefix needs an [nginx] section with a path")
        app_port = _free_port()
        env["PORT"] = str(app_port)
        threading.Thread(
            target=serve,
            kwargs={
                "nginx": config.nginx,
                "upstream_port": app_port,
                "listen_port": port,
            },
            daemon=True,
        ).start()

    command = dev_command(config)
    print(f"[dev] {command}  (PORT={app_port})")
    return subprocess.call(
        ["/bin/bash", "-c", f"exec {command}"],
        cwd=dev_workdir(config, repo),
        env=env,
    )


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
