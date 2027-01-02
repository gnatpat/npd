"""Your laptop's settings, and the reading of a settings file, which the server's
settings (server_settings.py) share.

Each comes from the environment variable NPD_<NAME>, then ~/.config/npd/config.toml.
They are about a person, so none has a default: `required` says what to add when a
command needs one that isn't set.
"""

import json
import os
import re
import tomllib
from pathlib import Path

from npd import envfile


class SettingsError(ValueError):
    """The settings file cannot be used, or a setting a command needs is not set."""


_ACCEPTED = {
    str: ((str,), "a string"),
    int: ((int,), "a whole number"),
    float: ((int, float), "a number"),
    list: ((list,), "a list of strings"),
}


def parse_settings(text: str, keys: dict[str, type], *, ignored: frozenset[str] = frozenset()) -> dict:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"not valid TOML: {exc}") from exc
    raw = {key: value for key, value in raw.items() if key not in ignored}
    for key, value in raw.items():
        if key not in keys:
            raise SettingsError(f"unknown setting {key!r}; npd reads {', '.join(keys)}")
        types, what = _ACCEPTED[keys[key]]
        # bool is an int in Python, but `true` is never what was meant.
        good = isinstance(value, types) and not isinstance(value, bool)
        if keys[key] is list:
            good = good and all(isinstance(item, str) for item in value)
        if not good:
            raise SettingsError(f"{key} must be {what}, got {value!r}")
    return raw


def updated(text: str, values: dict[str, str]) -> str:
    """A settings file with these in it, and the rest as it was, comments too."""
    lines = text.splitlines()
    for key, value in values.items():
        line = f"{key} = {json.dumps(value, ensure_ascii=False)}"
        where = [n for n, old in enumerate(lines) if re.match(rf"\s*{key}\s*=", old)]
        if where:
            lines[where[0]] = line
        else:
            lines.append(line)
    result = "\n".join(lines) + "\n"
    laptop_settings(result)  # before it replaces one that works
    return result


def save(file: Path, values: dict[str, str]) -> None:
    text = file.read_text() if file.exists() else ""
    file.parent.mkdir(parents=True, exist_ok=True)
    envfile.write_atomically(file, updated(text, values))


KEYS: dict[str, type] = {
    "github_user": str,
    "server": str,
    "host_key": str,
    "deploy_key_file": str,
}
# What npd 0.1 read from this file on the server as well, which has its own now.
_MOVED = frozenset(
    "user unit_path site_url systemctl port_range_start port_range_end etc_env_dir etc_systemd_dir "
    "nginx_snippet_dir static_dir build_timeout data_root command etc_backup_unit_dir "
    "backup_env_file backup_state_dir backup_warn_after_hours".split()
)


def laptop_settings(text: str) -> dict:
    return parse_settings(text, KEYS, ignored=_MOVED)


CONFIG_FILE = Path(os.environ.get("NPD_CONFIG_FILE") or Path.home() / ".config/npd/config.toml")
# This runs at import, where an exception would be a traceback; cli.py reports it
# before running any command.
FILE_ERROR: str | None = None
try:
    _FILE = laptop_settings(CONFIG_FILE.read_text())
except FileNotFoundError:
    _FILE = {}
except (SettingsError, OSError, UnicodeDecodeError) as exc:
    _FILE = {}
    FILE_ERROR = f"{CONFIG_FILE}: {exc}"


def _get(key: str) -> str | None:
    assert key in KEYS
    return os.environ.get(f"NPD_{key.upper()}") or _FILE.get(key) or None


_EXAMPLES = {
    "GITHUB_USER": "you",
    "SERVER": "npd@example.com",
    "HOST_KEY": "example.com ssh-ed25519 AAAA...",
}


def required(name: str) -> str:
    """One of the settings, or an error saying how to set it."""
    value = globals()[name]
    if not value:
        raise SettingsError(
            f"npd does not know your {name.lower()}; add a line like "
            f'`{name.lower()} = "{_EXAMPLES[name]}"` to {CONFIG_FILE}, or set NPD_{name}'
        )
    return value


GITHUB_USER = _get("github_user")
# Where `npd` sends the commands that are about the server, and its host key, which
# `npd init` puts in each app's workflow.
SERVER = _get("server")
HOST_KEY = _get("host_key")
# The private key that can only ask for a deploy, which `npd init` gives to GitHub.
DEPLOY_KEY_FILE = Path(os.path.expanduser(_get("deploy_key_file") or "~/.ssh/npd_deploy"))
