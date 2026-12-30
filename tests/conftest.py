import os

# Before npd is imported: the tests must not see this machine's own settings.
os.environ["NPD_CONFIG_FILE"] = os.devnull

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _someones_settings(monkeypatch):
    """The settings that have no default, since they are about a person."""
    monkeypatch.setattr("npd.settings.GITHUB_USER", "gnatpat")
    monkeypatch.setattr("npd.settings.SITE_URL", "https://natpat.net")
    monkeypatch.setattr("npd.settings.SERVER", "me@example.com")
    monkeypatch.setattr("npd.settings.HOST_KEY", "example.com ssh-ed25519 AAAA")
