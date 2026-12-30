import re
from dataclasses import dataclass
from pathlib import Path

from npd import settings

MANAGED_HEADER = "# Managed by npd — edits will be overwritten"

_SAFE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")

_DATA_DIR_VARIABLE = re.compile(r"\$(?:NPD_DATA_DIR(?![A-Za-z0-9_])|\{NPD_DATA_DIR\})")
_PUBLIC_URL_VARIABLE = re.compile(r"\$(?:NPD_PUBLIC_URL(?![A-Za-z0-9_])|\{NPD_PUBLIC_URL\})")


def expand_data_dir(value: str, data_dir: Path) -> str:
    """Fill in $NPD_DATA_DIR (or ${NPD_DATA_DIR}) in an npd.toml value. This
    and $NPD_PUBLIC_URL are the only variables npd expands: every other `$` is
    the app's own. Shared by [env] and [backup], so both always mean the same
    folder."""
    return _DATA_DIR_VARIABLE.sub(lambda _: str(data_dir), value)


def expand_public_url(value: str, route: str, site: str | None = None) -> str:
    """Fill in $NPD_PUBLIC_URL (or ${NPD_PUBLIC_URL}) in an [env] value or a
    secret's `show`, for an app served at `route`. The address is worked out only
    if the value uses it, so other apps do not need the site to be set."""
    return _PUBLIC_URL_VARIABLE.sub(lambda _: public_url(route, site), value)


def uses_public_url(value: str) -> bool:
    return _PUBLIC_URL_VARIABLE.search(value) is not None


def public_url(route: str, site: str | None = None) -> str:
    """The address of an app served at `route`. Never ends in a slash: the
    value is written before one, as in "$NPD_PUBLIC_URL/mcp"."""
    if site is None:
        site = settings.required("SITE_URL")
    return site.rstrip("/") + route.rstrip("/")


def app_name_error(name: str, what: str = "app name") -> str | None:
    """Why `name` is unsafe as a single path segment, or None if it is fine.
    Returns a message rather than raising so each caller can use its own
    exception type: ConfigError for a bad npd.toml, ValueError for a bad
    command-line argument.

    This is the one place that knows what makes a name safe to concatenate
    into a path (clone_dir, env_file, systemd_unit_file, ...) — config.py and
    gitrepo.py both used to carry their own copy of this rule; a CLI-supplied
    name needs the same check before it ever reaches Paths."""
    if not name or not name.strip():
        return f"{what} cannot be empty"
    if "/" in name or "\\" in name:
        return (
            f"{what} {name!r} contains slashes; "
            "it must be a single path segment (letters, digits, hyphen, underscore, dot)"
        )
    if name in (".", ".."):
        return (
            f"{what} {name!r} is not allowed; "
            "it must be a single path segment (letters, digits, hyphen, underscore, dot)"
        )
    if not _SAFE_NAME_PATTERN.match(name):
        return (
            f"{what} {name!r} contains invalid characters; "
            "it must contain only letters, digits, hyphen, underscore, or dot"
        )
    return None


@dataclass(frozen=True)
class ArtifactKind:
    """The one place that knows what a generated artifact is called, what it
    is named on disk, and where it lives. Everything downstream (rendering,
    reconciling, reload dispatch) travels with a kind instead of re-deriving
    this from a filename or a hardcoded list.

    `directory_attr` names the `Paths` field this kind lives under (rather
    than a callable) so the dataclass stays plain data — comparable and
    hashable by value, not by lambda identity."""

    label: str  # "systemd unit" — for error messages
    suffix: str  # ".service"
    directory_attr: str  # "units" — the Paths field this kind lives under
    prefix: str = ""  # "npd-backup-" — put before the app name in the filename

    def directory(self, paths: "Paths") -> Path:
        return getattr(paths, self.directory_attr)

    def file(self, paths: "Paths", app_name: str) -> Path:
        return self.directory(paths) / f"{self.prefix}{app_name}{self.suffix}"


SYSTEMD_UNIT = ArtifactKind("systemd unit", ".service", "units")
NGINX_SNIPPET = ArtifactKind("nginx snippet", ".conf", "nginx")
# Backup units live in a subfolder AND carry a prefix: app discovery and port
# discovery glob units/*.service, so an unprefixed or unseparated backup unit
# would be mistaken for an app.
BACKUP_SERVICE = ArtifactKind(
    "backup service", ".service", "backup_units", prefix="npd-backup-"
)
BACKUP_TIMER = ArtifactKind(
    "backup timer", ".timer", "backup_units", prefix="npd-backup-"
)
ARTIFACT_KINDS = (SYSTEMD_UNIT, NGINX_SNIPPET, BACKUP_SERVICE, BACKUP_TIMER)


@dataclass(frozen=True)
class Paths:
    """Every location the tool writes to. `under()` exists so tests and
    `--root` can redirect the whole layout into a temp directory."""

    apps: Path
    env: Path
    units: Path
    backup_units: Path
    nginx: Path
    static: Path
    data: Path
    backup_env: Path
    backup_state: Path

    @classmethod
    def default(cls) -> "Paths":
        return cls(
            apps=Path.home() / "apps",
            env=settings.ETC_ENV_DIR,
            units=settings.ETC_SYSTEMD_DIR,
            backup_units=settings.ETC_BACKUP_UNIT_DIR,
            nginx=settings.NGINX_SNIPPET_DIR,
            static=settings.STATIC_DIR,
            data=settings.DATA_ROOT,
            backup_env=settings.BACKUP_ENV_FILE,
            backup_state=settings.BACKUP_STATE_DIR,
        )

    @classmethod
    def under(cls, root: Path) -> "Paths":
        return cls(
            apps=root / "apps",
            env=root / "etc/npd/env",
            units=root / "etc/npd/systemd",
            backup_units=root / "etc/npd/systemd/backup",
            nginx=root / "etc/nginx/npd.d",
            static=root / "var/www/npd",
            data=root / "app-data",
            backup_env=root / "etc/npd/backup.env",
            backup_state=root / "state/npd/backup",
        )

    def systemd_unit_file(self, name: str) -> Path:
        return SYSTEMD_UNIT.file(self, name)

    def nginx_snippet_file(self, name: str) -> Path:
        return NGINX_SNIPPET.file(self, name)

    @property
    def lock_file(self) -> Path:
        return self.apps / ".npd.lock"

    def env_file(self, name: str) -> Path:
        return self.env / f"{name}.env"

    def clone_dir(self, name: str) -> Path:
        return self.apps / name

    def data_dir(self, name: str) -> Path:
        return self.data / name
