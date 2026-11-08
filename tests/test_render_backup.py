import zlib
from pathlib import Path

from npd import settings
from npd.config import parse_config
from npd.paths import (
    BACKUP_SERVICE,
    BACKUP_TIMER,
    MANAGED_HEADER,
    NGINX_SNIPPET,
    SYSTEMD_UNIT,
    Paths,
)
from npd.render import backup_time, render, render_backup_service, render_backup_timer

PATHS = Paths.under(Path("/srv/test"))

PLAIN = """
[app]
name = "pokemon"
[service]
start = "run"
[nginx]
path = "/pokemon/"
"""
WITH_BACKUP = PLAIN + '[backup]\npaths = ["$NPD_DATA_DIR"]\n'


def cfg(toml: str):
    return parse_config(toml, repo_name="pokemon")


def test_backup_service_renders_exactly():
    assert render_backup_service(cfg(WITH_BACKUP), PATHS) == (
        f"{MANAGED_HEADER}\n"
        "[Unit]\n"
        "Description=pokemon nightly backup (managed by npd)\n"
        "Wants=network-online.target\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"User={settings.SERVICE_USER}\n"
        f'Environment="PATH={settings.UNIT_PATH}"\n'
        'Environment="NPD_DATA_ROOT=/srv/test/app-data"\n'
        'Environment="NPD_BACKUP_STATE_DIR=/srv/test/state/npd/backup"\n'
        'Environment="NPD_BACKUP_ENV_FILE=/srv/test/etc/npd/backup.env"\n'
        f"ExecStart={settings.NPD_COMMAND} backup pokemon\n"
        "Nice=19\n"
        "IOSchedulingClass=idle\n"
        "TimeoutStartSec=6h\n"
    )


def test_backup_timer_renders_exactly():
    assert render_backup_timer(cfg(WITH_BACKUP)) == (
        f"{MANAGED_HEADER}\n"
        "[Unit]\n"
        "Description=pokemon nightly backup timer (managed by npd)\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {backup_time('pokemon')}:00\n"
        "Persistent=true\n"
        "Unit=npd-backup-pokemon.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def test_backup_time_is_stable_and_spread_over_the_night():
    assert backup_time("pokemon") == backup_time("pokemon")
    minutes = zlib.crc32(b"pokemon") % 300
    assert backup_time("pokemon") == f"{1 + minutes // 60:02d}:{minutes % 60:02d}"
    for name in ("a", "pokemon", "boggle", "x1", "coach", "zzz"):
        hour, minute = map(int, backup_time(name).split(":"))
        assert 1 <= hour <= 5 and 0 <= minute <= 59
    assert backup_time("pokemon") != backup_time("boggle")


def test_an_app_with_backup_renders_the_service_and_timer_files():
    arts = {a.kind: a for a in render(cfg(WITH_BACKUP), 8200, PATHS)}
    assert arts[BACKUP_SERVICE].path == Path(
        "/srv/test/etc/npd/systemd/backup/npd-backup-pokemon.service"
    )
    assert arts[BACKUP_TIMER].path == Path(
        "/srv/test/etc/npd/systemd/backup/npd-backup-pokemon.timer"
    )
    assert arts[BACKUP_SERVICE].contents.startswith(MANAGED_HEADER)
    assert arts[BACKUP_TIMER].contents.startswith(MANAGED_HEADER)


def test_an_app_without_backup_renders_no_timer():
    kinds = {a.kind for a in render(cfg(PLAIN), 8200, PATHS)}
    assert kinds == {SYSTEMD_UNIT, NGINX_SNIPPET}


def test_an_app_without_backup_renders_byte_identically_to_before():
    with_b = render(cfg(WITH_BACKUP), 8200, PATHS)
    without_b = render(cfg(PLAIN), 8200, PATHS)
    plain_of_with = tuple(a for a in with_b if a.kind in (SYSTEMD_UNIT, NGINX_SNIPPET))
    assert plain_of_with == without_b
    unit = [a for a in without_b if a.kind is SYSTEMD_UNIT][0].contents
    assert "backup" not in unit
