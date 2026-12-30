"""Everything that is specific to one machine or one person, in one place.

Each setting comes from, in order: the environment variable NPD_<NAME>, the
settings file (~/.config/npd/config.toml), and a default. The file is what
reaches everything npd does: a variable set in a shell does not reach a deploy
on push or the backup timers.

The defaults are chosen so that running npd as the user who owns the apps works.
The settings about a person (whose GitHub account, which site, which server)
have none: `required` says what to add when a command needs one.

Known caveat: SERVICE_USER and the clone location (Paths.default(), under
Path.home()) must agree, because the generated unit's `User=` line runs the
app against a WorkingDirectory derived from that same home. Defaulting
SERVICE_USER to the invoking user keeps those consistent automatically. If
NPD_USER is set to a *different* user than the one running npd, the unit
will run as that user against clones cloned into the invoking user's home --
this module does not try to reconcile that, it is on whoever sets NPD_USER
to also make sure the clones live where that user expects them.
"""

import getpass
import os
import tomllib
from datetime import timedelta
from pathlib import Path


class SettingsError(ValueError):
    """The settings file cannot be used, or a setting a command needs is not set."""


# Every setting, by its name in the file, and what it must be. The environment
# variable is NPD_ and the same name in capitals.
KEYS: dict[str, type] = {
    "user": str,
    "unit_path": str,
    "github_user": str,
    "site_url": str,
    "server": str,
    "host_key": str,
    "deploy_key_file": str,
    "systemctl": str,
    "port_range_start": int,
    "port_range_end": int,
    "etc_env_dir": str,
    "etc_systemd_dir": str,
    "nginx_snippet_dir": str,
    "static_dir": str,
    "build_timeout": float,
    "data_root": str,
    "command": str,
    "etc_backup_unit_dir": str,
    "backup_env_file": str,
    "backup_state_dir": str,
    "backup_warn_after_hours": float,
}
_ACCEPTED = {
    str: ((str,), "a string"),
    int: ((int,), "a whole number"),
    float: ((int, float), "a number"),
}


def file_settings(text: str) -> dict[str, str]:
    """The settings file's values, as the environment would give them."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"not valid TOML: {exc}") from exc
    for key, value in raw.items():
        if key not in KEYS:
            raise SettingsError(f"unknown setting {key!r}; npd reads {', '.join(KEYS)}")
        types, what = _ACCEPTED[KEYS[key]]
        # bool is an int in Python, but `true` is never what was meant.
        if not isinstance(value, types) or isinstance(value, bool):
            raise SettingsError(f"{key} must be {what}, got {value!r}")
    return {key: str(value) for key, value in raw.items()}


# Not under XDG_CONFIG_HOME: a deploy on push would not have that variable, and
# would look somewhere else than your shell does.
CONFIG_FILE = Path(os.environ.get("NPD_CONFIG_FILE") or Path.home() / ".config/npd/config.toml")
# This runs at import, where an exception would be a traceback; cli.py reports it
# before running any command.
FILE_ERROR: str | None = None
try:
    _FILE = file_settings(CONFIG_FILE.read_text())
except FileNotFoundError:
    _FILE = {}
except (SettingsError, OSError, UnicodeDecodeError) as exc:
    _FILE = {}
    FILE_ERROR = f"{CONFIG_FILE}: {exc}"


def _get(key: str) -> str | None:
    assert key in KEYS
    return os.environ.get(f"NPD_{key.upper()}") or _FILE.get(key) or None


def _get_path(key: str) -> str | None:
    """A path, or a `:`-separated list of them. A shell expands `~` in a
    variable, but nothing else would in a file."""
    value = _get(key)
    return value and ":".join(os.path.expanduser(part) for part in value.split(":"))


_EXAMPLES = {
    "GITHUB_USER": "you",
    "SITE_URL": "https://example.com",
    "SERVER": "you@example.com",
    "HOST_KEY": "example.com ssh-ed25519 AAAA...",
}


def required(name: str) -> str:
    """One of the settings with no default, or an error saying how to set it."""
    value = globals()[name]
    if not value:
        raise SettingsError(
            f"npd does not know your {name.lower()}; add a line like "
            f'`{name.lower()} = "{_EXAMPLES[name]}"` to {CONFIG_FILE}, or set NPD_{name}'
        )
    return value


# The user the generated units run as, and whose home holds the clones.
# Defaults to whoever is running npd, which is almost always right and is
# what makes the tool work unmodified on someone else's machine.
SERVICE_USER = _get("user") or getpass.getuser()

# The PATH the generated units use. Explicit rather than a login shell, so a
# unit never depends on a shell profile to locate `uv`.
UNIT_PATH = _get_path("unit_path") or f"{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin"

# These four have no default; read them through required().
GITHUB_USER = _get("github_user")
# Where the server's nginx answers; $NPD_PUBLIC_URL is this plus the app's path.
SITE_URL = _get("site_url")
# For `npd init`, on a laptop: where a pushed app deploys to, and the server's host
# key (public, pinned in each app's workflow).
SERVER = _get("server")
HOST_KEY = _get("host_key")
# The private key locked to npd-deploy, which `npd init` gives to GitHub.
DEPLOY_KEY_FILE = Path(_get_path("deploy_key_file") or Path.home() / ".ssh/npd_deploy")

SYSTEMCTL = _get("systemctl") or "/usr/bin/systemctl"
PORT_RANGE_START = int(_get("port_range_start") or 8200)
PORT_RANGE_END = int(_get("port_range_end") or 8300)  # exclusive

# The on-disk layout. Paths.default() and Paths.under() (paths.py) are the
# only things that read these; a temp-directory root passed via --root or a
# test never touches these at all.
ETC_ENV_DIR = Path(_get_path("etc_env_dir") or "/etc/npd/env")
ETC_SYSTEMD_DIR = Path(_get_path("etc_systemd_dir") or "/etc/npd/systemd")
NGINX_SNIPPET_DIR = Path(_get_path("nginx_snippet_dir") or "/etc/nginx/npd.d")
STATIC_DIR = Path(_get_path("static_dir") or "/var/www/npd")
# The command the nightly backup service runs (`<NPD_COMMAND> backup <app>`).
NPD_COMMAND = _get_path("command") or str(Path.home() / ".local/bin/npd")
# Backup units get their own folder: app discovery and port allocation glob
# ETC_SYSTEMD_DIR/*.service and must never see them.
ETC_BACKUP_UNIT_DIR = Path(_get_path("etc_backup_unit_dir") or ETC_SYSTEMD_DIR / "backup")
# Where each app's data folder lives (<DATA_ROOT>/<app>), handed to the app as
# NPD_DATA_DIR. Outside the clone so a re-clone never takes data with it.
DATA_ROOT = Path(_get_path("data_root") or Path.home() / "app-data")

# How long one build step may run, in seconds, before it is killed and the
# deploy fails. Generous for a normal build (a frontend takes seconds); its job
# is to end a build that has pushed a small box into thrashing, which otherwise
# never finishes and keeps the box unusable until someone kills it by hand.
BUILD_TIMEOUT = float(_get("build_timeout") or 600)

# Backups (`npd backup`). The env file holds restic's repository base, its
# password and the storage keys, written once per server by `npd backup setup`.
BACKUP_ENV_FILE = Path(_get_path("backup_env_file") or "/etc/npd/backup.env")
# Per-app status files (<app>.json) and the staging folder for sqlite copies.
# Outside every data folder, so a status file is never itself backed up or
# restored over.
BACKUP_STATE_DIR = Path(
    _get_path("backup_state_dir") or Path.home() / ".local/state/npd/backup"
)
# Retention, applied with `restic forget --prune` after every backup.
BACKUP_KEEP = {"daily": 7, "weekly": 4, "monthly": 12}
# `npd list` and deploys warn when an app's last successful backup is older
# than this (the timer runs nightly, so 48 hours is two missed nights).
BACKUP_WARN_AFTER = timedelta(hours=float(_get("backup_warn_after_hours") or 48))
