import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from npd import settings
from npd.settings import SettingsError, file_settings, required


def loaded(tmp_path, text, code, **env):
    """What a fresh npd process sees with this settings file. Settings are read
    at import, so only a new process shows what a real run does."""
    file = tmp_path / "config.toml"
    file.write_text(text)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("NPD_")}
    result = subprocess.run(
        [sys.executable, "-c", f"import json\nfrom npd import settings as s\nprint(json.dumps({code}))"],
        env=clean | {"NPD_CONFIG_FILE": str(file)} | env,
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def test_the_file_sets_settings_and_the_environment_wins(tmp_path):
    text = 'github_user = "filed"\nsite_url = "https://filed.test"\nport_range_start = 9000\n'
    assert loaded(
        tmp_path, text, "[s.GITHUB_USER, s.SITE_URL, s.PORT_RANGE_START, s.PORT_RANGE_END]",
        NPD_SITE_URL="https://env.test",
    ) == ["filed", "https://env.test", 9000, 8300]


def test_a_home_folder_can_be_written_as_a_tilde(tmp_path):
    # A shell expands it in an environment variable; nothing does in a file.
    text = 'data_root = "~/data"\nunit_path = "~/bin:/usr/bin"\ncommand = "~/bin/npd"\n'
    assert loaded(
        tmp_path, text, "[str(s.DATA_ROOT), s.UNIT_PATH, s.NPD_COMMAND]", HOME="/home/me"
    ) == ["/home/me/data", "/home/me/bin:/usr/bin", "/home/me/bin/npd"]


def test_with_no_file_everything_not_about_a_person_has_a_default(tmp_path):
    missing = str(tmp_path / "none.toml")
    assert loaded(
        tmp_path, "", "[s.GITHUB_USER, s.SITE_URL, s.SERVER, s.HOST_KEY, s.PORT_RANGE_START, s.FILE_ERROR]",
        NPD_CONFIG_FILE=missing,
    ) == [None, None, None, None, 8200, None]


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ('githubuser = "x"', "unknown setting 'githubuser'.*github_user"),
        ("github_user = 5", "github_user must be a string"),
        ('port_range_start = "x"', "port_range_start must be a whole number"),
        ("port_range_start = true", "port_range_start must be a whole number"),
        ('build_timeout = "x"', "build_timeout must be a number"),
        ("github_user = ", "not valid TOML"),
    ],
)
def test_a_mistake_in_the_file_is_an_error(text, why):
    with pytest.raises(SettingsError, match=why):
        file_settings(text)


def test_a_broken_file_stops_every_command_with_a_message(tmp_path):
    file = tmp_path / "config.toml"
    file.write_text('githubuser = "x"')
    result = subprocess.run(
        [sys.executable, "-c", "import sys; from npd.cli import main; sys.exit(main(['list']))"],
        env=os.environ | {"NPD_CONFIG_FILE": str(file)}, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert str(file) in result.stderr and "githubuser" in result.stderr


def test_a_missing_setting_names_the_line_to_add(monkeypatch):
    monkeypatch.setattr("npd.settings.SITE_URL", None)
    with pytest.raises(SettingsError, match='site_url = "https://example.com".*NPD_SITE_URL'):
        required("SITE_URL")


def test_the_settings_page_lists_every_setting_and_no_others():
    page = (Path(__file__).parent.parent / "docs" / "settings.md").read_text()
    names = re.findall(r"^\| (`\w+`(?:, `\w+`)*) \|", page, re.M)
    listed = {name.strip("`") for row in names for name in row.split(", ")}
    assert listed == set(settings.KEYS)
