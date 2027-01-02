import subprocess
from pathlib import Path

import pytest

from npd import envfile, render
from npd.config import ConfigError, parse_config

TOML = """
[app]
name = "garden"

[build]
workdir = "web"
steps = ["npm ci", "npx vite build --mode 'a b'"]

[service]
workdir = "server"
start = "uv run --no-sync uvicorn main:app --port $PORT"

[nginx]
path = "/garden/"
client_max_body_size = "10m"

[env]
DATABASE = "$NPD_DATA_DIR/garden.db"
CALLBACK = "$NPD_PUBLIC_URL/auth"
RATE = "50%"

[secrets]
TOKEN = { description = "a token", command = "openssl rand -hex 32" }
"""
STATIC = '[app]\ntype = "static"\n[build]\noutput = "out/site"\n[nginx]\npath = "/"\n'
DATA = Path("/srv/npd/data/garden")
CODE = Path("/srv/npd/apps/garden/current/code")


def app(toml=TOML):
    return parse_config(toml, repo_name="garden")


def test_settings_hold_env_and_what_npd_gives_the_app():
    values = render.settings_values(
        app(), port=8200, commit="a" * 40, data_dir=DATA, site="https://example.com/"
    )
    assert values == {
        "CALLBACK": "https://example.com/garden/auth",
        "DATABASE": "/srv/npd/data/garden/garden.db",
        "RATE": "50%",
        "PORT": "8200",
        "NPD_COMMIT": "a" * 40,
        "NPD_DATA_DIR": "/srv/npd/data/garden",
    }
    assert envfile.load(render.settings_text(values)) == values


def test_start_runs_the_command_in_the_service_folder():
    assert render.start_text(app()) == (
        "# Managed by npd — edits will be overwritten\n"
        "set -e\n"
        "cd -- server\n"
        "exec uv run --no-sync uvicorn main:app --port $PORT\n"
    )
    assert "cd" not in render.start_text(app(TOML.replace('workdir = "server"\n', "")))


def test_a_folder_with_shell_characters_is_only_a_folder():
    toml = TOML.replace('workdir = "server"', "workdir = '$(touch x); y'")
    assert "cd -- '$(touch x); y'\n" in render.start_text(app(toml))


def test_build_works_in_the_real_folder_and_makes_secrets_first():
    text = render.build_text(app(), code=Path("/srv/npd/apps/garden/releases/abc/code"), generate=["TOKEN"])
    assert text == (
        "# Managed by npd — edits will be overwritten\n"
        "set -e\n"
        "cd -- /srv/npd/apps/garden/releases/abc/code\n"
        "tar -xf ../source.tar\n"
        "mkdir .npd-generated\n"
        "echo '[secret] TOKEN'\n"
        "openssl rand -hex 32 > .npd-generated/TOKEN || "
        "{ echo 'TOKEN was not generated: `openssl rand -hex 32` failed'; exit 1; }\n"
        "cd -- web\n"
        "echo '[build] npm ci'\n"
        "npm ci || { echo 'build step failed: npm ci'; exit 1; }\n"
        "echo '[build] npx vite build --mode '\"'\"'a b'\"'\"''\n"
        "npx vite build --mode 'a b' || "
        "{ echo 'build step failed: npx vite build --mode '\"'\"'a b'\"'\"''; exit 1; }\n"
    )


def test_a_build_step_has_no_shell_syntax(tmp_path):
    (tmp_path / "code").mkdir()
    subprocess.run(["tar", "-cf", str(tmp_path / "source.tar"), "-T", "/dev/null"], check=True)
    toml = TOML.replace('workdir = "web"\n', "").replace(
        '"npm ci", "npx vite build --mode \'a b\'"', '"echo a > b; touch c", "echo $HOME"'
    )
    text = render.build_text(app(toml), code=tmp_path / "code", generate=[])
    out = subprocess.run(["bash", "-c", text], capture_output=True, text=True, check=True).stdout
    assert out.splitlines()[1::2] == ["a > b; touch c", "$HOME"]
    assert list((tmp_path / "code").iterdir()) == []


def test_nginx_passes_a_service_on_to_its_port():
    assert render.nginx_text(app(), port=8200, code=CODE) == (
        "# Managed by npd — edits will be overwritten\n"
        "location = /garden { return 301 /garden/; }\n"
        "location /garden/ {\n"
        "    client_max_body_size 10m;\n"
        "    proxy_set_header Host $host;\n"
        "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "    proxy_set_header X-Forwarded-Proto $scheme;\n"
        "    proxy_set_header X-Forwarded-Prefix /garden/;\n"
        "    proxy_pass http://127.0.0.1:8200/;\n"
        "}\n"
    )


def test_nginx_options_change_only_their_own_lines():
    plain = render.nginx_text(app(), port=8200, code=CODE)
    kept = TOML.replace('path = "/garden/"', 'path = "/garden/"\nstrip_prefix = false\naccess_log = false')
    text = render.nginx_text(app(kept), port=8200, code=CODE)
    assert text == plain.replace(":8200/;", ":8200;").replace(
        "location /garden/ {\n", "location /garden/ {\n    access_log off;\n"
    )


def test_an_app_with_no_address_has_no_nginx_file():
    toml = '[service]\nstart = "run"\n'
    assert render.nginx_text(app(toml), port=8200, code=CODE) is None


def test_a_static_app_is_served_from_the_live_release_without_following_links():
    assert render.nginx_text(app(STATIC), port=None, code=CODE) == (
        "# Managed by npd — edits will be overwritten\n"
        "location / {\n"
        "    alias /srv/npd/apps/garden/current/code/out/site/;\n"
        "    disable_symlinks on from=/srv/npd/apps/garden/current/code/out/site/;\n"
        "    try_files $uri $uri/ =404;\n"
        "}\n"
    )


@pytest.mark.parametrize(
    "old, new, match",
    [
        ('output = "out/site"', 'output = "out;}"', "build.output"),
        ('output = "out/site"', 'output = "$uri"', "build.output"),
        ('path = "/"', 'path = "/x/\\n"', "nginx.path"),
        ('path = "/"', 'path = "/x { }/"', "nginx.path"),
        ('path = "/"', 'path = "/"\nclient_max_body_size = "1m;"', "client_max_body_size"),
        ('path = "/"', 'path = "/"\nclient_max_body_size = "1m\\n"', "client_max_body_size"),
    ],
)
def test_nothing_unexpected_can_reach_nginx(old, new, match):
    with pytest.raises(ConfigError, match=match):
        app(STATIC.replace(old, new))
