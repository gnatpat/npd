"""The server's settings, from /srv/npd/config.toml. npd-server never reads your
laptop's, and knows nothing about GitHub beyond the addresses listed here."""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from npd.settings import SettingsError, parse_settings

KEYS: dict[str, type] = {
    "allowed_repos": list,
    "site_url": str,
    "port_range_start": int,
    "port_range_end": int,
    "backup_warn_after_hours": float,
    "github_token_expires": str,
}


@dataclass(frozen=True)
class ServerSettings:
    # Where apps may come from, each as host/owner.
    allowed_repos: tuple[str, ...] = ()
    # Where nginx answers; $NPD_PUBLIC_URL is this and the app's path.
    site_url: str = ""
    port_range_start: int = 8200
    port_range_end: int = 8300  # exclusive
    # How old an app's last good backup may be before npd warns: two missed nights.
    backup_warn_after_hours: float = 48
    # A date, like 2028-01-31, or "never". setup.sh writes it with the token.
    github_token_expires: str = "never"

    @property
    def backup_warn_after(self) -> timedelta:
        return timedelta(hours=self.backup_warn_after_hours)


def load(file: Path) -> ServerSettings:
    try:
        raw = parse_settings(file.read_text(), KEYS)
    except FileNotFoundError:
        raise SettingsError(
            f"{file} does not exist; `npd setup-server` makes it"
        ) from None
    except (SettingsError, OSError, UnicodeDecodeError) as exc:
        raise SettingsError(f"{file}: {exc}") from exc
    for key, example in (("allowed_repos", '["github.com/you"]'), ("site_url", '"https://example.com"')):
        if not raw.get(key):
            raise SettingsError(f"{file} needs a line like `{key} = {example}`")
    raw["allowed_repos"] = tuple(raw["allowed_repos"])
    return ServerSettings(**raw)
