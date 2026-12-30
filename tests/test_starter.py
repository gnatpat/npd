import re
from pathlib import Path

import pytest

from npd import settings
from npd.config import parse_config
from npd.starter import starter_files

WORKFLOW = ".github/workflows/deploy.yml"


def config(name="garden", **kwargs):
    return parse_config(starter_files(name, **kwargs)["npd.toml"], repo_name="other")


def test_the_starting_files_are_the_four_every_app_needs():
    expected = {"npd.toml", WORKFLOW, ".gitignore", "CLAUDE.md"}
    assert set(starter_files("garden")) == expected
    assert set(starter_files("garden", static=True)) == expected


def test_a_service_starts_with_a_route_checks_data_and_backups():
    c = config()
    assert c.name == "garden"
    assert c.type == "service"
    assert c.nginx.path == "/garden/"
    assert c.service.health_path == "/health"
    assert c.check.steps == ("uv run pytest -q",)
    assert "uv" in c.check.tools
    assert c.backup.sqlite == (c.env["DATABASE"],)


def test_a_static_site_starts_with_a_route_and_an_output_folder():
    c = config(static=True)
    assert c.is_static
    assert c.nginx.path == "/garden/"
    assert c.build.output == "static"


@pytest.mark.parametrize(
    ("name", "module"), [("garden", "garden"), ("my-app", "my_app"), ("2048", "app_2048")]
)
def test_the_start_command_names_a_module_python_can_import(name, module):
    c = config(name)
    assert f"uvicorn {module}.app:app " in c.service.start
    assert f"uvicorn {module}.app:app " in c.dev_start
    assert module.isidentifier()


def test_the_workflow_passes_exactly_the_inputs_npds_own_workflow_needs():
    # The two live in different repositories once written, so keep them in step here.
    ours = (Path(__file__).parent.parent / WORKFLOW).read_text()
    inputs = ours.split("inputs:")[1].split("secrets:")[0]
    required = re.findall(r"^      (\w+):$", inputs, re.M)
    text = starter_files("garden")[WORKFLOW]
    assert re.findall(r"^      (\w+): ", text, re.M) == required == ["app", "server", "host_key"]
    assert "      app: garden\n" in text
    assert f"      server: {settings.SERVER}\n" in text
    assert f"      host_key: {settings.HOST_KEY}\n" in text
    assert "    secrets: inherit\n" in text


def test_secrets_local_data_and_every_sqlite_file_are_ignored():
    ignored = starter_files("garden")[".gitignore"].splitlines()
    assert {".env", ".npd-data/", "*.db", "*.db-wal", "*.db-shm"} <= set(ignored)
