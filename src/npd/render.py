"""The exact text of every file a release is made of. Pure: no disk, no commands.

The systemd services are not here. They are the same for every app and belong to
root (see root/), so nothing in an npd.toml can change what they do."""

import shlex
from pathlib import Path, PurePosixPath

from npd import envfile
from npd.config import AppConfig, NginxConfig
from npd.paths import MANAGED_HEADER, expand_data_dir, expand_public_url

# Where a build leaves the secrets it made, in the release's code folder.
GENERATED_FOLDER = ".npd-generated"


def settings_values(
    config: AppConfig, *, port: int | None, commit: str, data_dir: Path, site: str
) -> dict[str, str]:
    """What the app is given as environment variables, besides its secrets. With no
    route nothing uses the public address: config.py refuses it."""
    route = config.nginx.path if config.nginx else ""
    values = {
        key: expand_public_url(expand_data_dir(value, data_dir), route, site)
        for key, value in config.env.items()
    }
    if port is not None:
        values["PORT"] = str(port)
    values["NPD_COMMIT"] = commit
    values["NPD_DATA_DIR"] = str(data_dir)
    return values


def settings_text(values: dict[str, str]) -> str:
    return f"{MANAGED_HEADER}\n{envfile.dump(values)}"


def _cd(folder: str) -> str:
    return f"cd -- {shlex.quote(folder)}\n"


def start_text(config: AppConfig) -> str:
    """What npd-app@ runs, with bash, in the release's code folder."""
    assert config.service is not None
    cd = _cd(config.service.workdir) if config.service.workdir else ""
    return f"{MANAGED_HEADER}\nset -e\n{cd}exec {config.service.start}\n"


def _words(command: str) -> str:
    """A command as npd.toml means it: split into words, and with no shell syntax."""
    return " ".join(shlex.quote(word) for word in shlex.split(command))


def build_text(config: AppConfig, *, code: Path, generate: list[str]) -> str:
    """What npd-build@ runs, with bash: unpack the code, make the secrets that have
    a command, then the build steps.

    It works in the release's real folder, not through a link, because a Python
    environment keeps the path it was made at."""
    lines = [
        MANAGED_HEADER,
        "set -e",
        _cd(str(code)).rstrip("\n"),
        "tar -xf ../source.tar",
    ]
    if generate:
        lines.append(f"mkdir {GENERATED_FOLDER}")
    for name in generate:
        command = config.secrets[name].command
        assert command is not None
        lines += [
            f"echo {shlex.quote(f'[secret] {name}')}",
            f"{_words(command)} > {GENERATED_FOLDER}/{name} || "
            f"{{ echo {shlex.quote(f'{name} was not generated: `{command}` failed')}; exit 1; }}",
        ]
    if config.build and config.build.steps:
        if config.build.workdir:
            lines.append(_cd(config.build.workdir).rstrip("\n"))
        for step in config.build.steps:
            lines += [
                f"echo {shlex.quote(f'[build] {step}')}",
                f"{_words(step)} || {{ echo {shlex.quote(f'build step failed: {step}')}; exit 1; }}",
            ]
    return "\n".join(lines) + "\n"


def _proxy_lines(nginx: NginxConfig, port: int | None) -> list[str]:
    lines = []
    if nginx.client_max_body_size:
        lines.append(f"    client_max_body_size {nginx.client_max_body_size};")
    # The trailing slash is the whole of strip_prefix: with it nginx
    # replaces the matched prefix, without it the full URI is passed on.
    suffix = "/" if nginx.strip_prefix else ""
    return lines + [
        "    proxy_set_header Host $host;",
        "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "    proxy_set_header X-Forwarded-Proto $scheme;",
        f"    proxy_set_header X-Forwarded-Prefix {nginx.path};",
        f"    proxy_pass http://127.0.0.1:{port}{suffix};",
    ]


def _static_lines(config: AppConfig, code: Path) -> list[str]:
    assert config.build is not None
    folder = code / PurePosixPath(config.build.output)
    return [
        f"    alias {folder}/;",
        # Only past `from`, as the way there goes through the link to the live release.
        f"    disable_symlinks on from={folder}/;",
        "    try_files $uri $uri/ =404;",
    ]


def nginx_text(config: AppConfig, *, port: int | None, code: Path) -> str | None:
    """The app's location blocks, or None if it has no public address. `code` is
    the folder by its lasting name, through `current`."""
    if config.nginx is None:
        return None
    path = config.nginx.path
    lines = [MANAGED_HEADER]
    # nginx treats /x and /x/ as different locations; a trailing-slash route
    # needs an explicit redirect or the bare URL 404s. The site root is the
    # exception: there is no bare form of "/" to redirect from, and
    # `location =  { ... }` would not parse.
    bare = path.rstrip("/")
    if path.endswith("/") and bare:
        lines.append(f"location = {bare} {{ return 301 {path}; }}")
    lines.append(f"location {path} {{")
    if not config.nginx.access_log:
        lines.append("    access_log off;")
    lines += _static_lines(config, code) if config.is_static else _proxy_lines(config.nginx, port)
    lines.append("}")
    return "\n".join(lines) + "\n"
