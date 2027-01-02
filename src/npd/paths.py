"""Where everything on the server is, and the rules for the names and variables
that end up in those paths."""

import re
from dataclasses import dataclass
from pathlib import Path

MANAGED_HEADER = "# Managed by npd — edits will be overwritten"

# Linux allows 32 characters in a user name, and an app's build user is npdb-<app>.
MAX_APP_NAME = 27
_APP_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")

_DATA_DIR_VARIABLE = re.compile(r"\$(?:NPD_DATA_DIR(?![A-Za-z0-9_])|\{NPD_DATA_DIR\})")
_PUBLIC_URL_VARIABLE = re.compile(r"\$(?:NPD_PUBLIC_URL(?![A-Za-z0-9_])|\{NPD_PUBLIC_URL\})")


def expand_data_dir(value: str, data_dir: Path) -> str:
    """Fill in $NPD_DATA_DIR (or ${NPD_DATA_DIR}) in an npd.toml value. This
    and $NPD_PUBLIC_URL are the only variables npd expands: every other `$` is
    the app's own. Shared by [env] and [backup], so both always mean the same
    folder."""
    return _DATA_DIR_VARIABLE.sub(lambda _: str(data_dir), value)


def expand_public_url(value: str, route: str, site: str) -> str:
    """Fill in $NPD_PUBLIC_URL (or ${NPD_PUBLIC_URL}) in an [env] value or a
    secret's `show`, for an app served at `route`."""
    return _PUBLIC_URL_VARIABLE.sub(lambda _: public_url(route, site), value)


def uses_public_url(value: str) -> bool:
    return _PUBLIC_URL_VARIABLE.search(value) is not None


def public_url(route: str, site: str) -> str:
    """The address of an app served at `route`. Never ends in a slash: the
    value is written before one, as in "$NPD_PUBLIC_URL/mcp"."""
    return site.rstrip("/") + route.rstrip("/")


def app_name_error(name: str) -> str | None:
    """Why `name` can't be an app's name, or None if it can. It becomes a folder,
    part of a Linux user's name and part of a systemd service's name, so this is
    checked wherever a name comes in. Returns a message and doesn't raise, as each
    caller has its own exception."""
    if not name:
        return "an app's name cannot be empty"
    if not _APP_NAME.fullmatch(name):
        return (
            f"{name!r} cannot be an app's name: each app gets Linux users named after it, so "
            "it may only hold lowercase letters, digits and hyphens, and not start with a hyphen"
        )
    if len(name) > MAX_APP_NAME:
        return (
            f"{name!r} is too long for an app's name: each app gets a Linux user called "
            f"npdb-{name}, and those are limited to 32 characters, so at most {MAX_APP_NAME}"
        )
    return None


def app_user(app: str) -> str:
    """Runs the app, and owns its data."""
    return f"npd-{app}"


def build_user(app: str) -> str:
    """Builds the app, and owns its code."""
    return f"npdb-{app}"


@dataclass(frozen=True)
class Paths:
    """Every location npd uses on the server. Root makes the folders (see root/),
    because only root can give one to another user. `under()` puts it all in a
    temporary folder for the tests."""

    root: Path = Path("/srv/npd")
    nginx: Path = Path("/etc/nginx/npd.d")

    @classmethod
    def under(cls, root: Path) -> "Paths":
        return cls(root=root / "srv/npd", nginx=root / "etc/nginx/npd.d")

    @property
    def apps(self) -> Path:
        return self.root / "apps"

    @property
    def state(self) -> Path:
        """npd's own, which no app can read."""
        return self.root / "state"

    @property
    def lock_file(self) -> Path:
        return self.state / "lock"

    @property
    def backup_env(self) -> Path:
        return self.state / "backup.env"

    @property
    def backup_status(self) -> Path:
        return self.state / "backup"

    def app(self, app: str) -> Path:
        return self.apps / app

    def releases(self, app: str) -> Path:
        return self.app(app) / "releases"

    def current(self, app: str) -> Path:
        return self.app(app) / "current"

    def building(self, app: str) -> Path:
        """A link to the release being built, as the build service can't be told."""
        return self.app(app) / "building"

    def unfinished(self, app: str) -> Path:
        return self.app(app) / "unfinished"

    def repo_file(self, app: str) -> Path:
        return self.app(app) / "repo"

    def secrets_file(self, app: str) -> Path:
        return self.app(app) / "secrets"

    def data_dir(self, app: str) -> Path:
        return self.root / "data" / app

    def work_dir(self, app: str) -> Path:
        """Shared by npd and the app's user: backup copies, and what a restore
        moved aside. Nothing in it is ever trusted."""
        return self.root / "work" / app

    def build_cache(self, app: str) -> Path:
        return self.root / "cache" / app

    def repository(self, address: str) -> Path:
        return self.root / "repos" / f"{address}.git"

    def nginx_file(self, app: str) -> Path:
        return self.nginx / f"{app}.conf"
