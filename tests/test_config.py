import pytest

from npd.config import (
    RESERVED_APP_NAMES,
    BackupConfig,
    ConfigError,
    SecretConfig,
    parse_config,
)

SERVICE_TOML = """
[app]
name = "pokemon"

[build]
workdir = "pokemon-cards-app"
steps = ["npm install", "npm run build"]

[service]
workdir = "server"
start = "uv run uvicorn main:app --host 127.0.0.1 --port $PORT"
port = 8151

[nginx]
path = "/pokemon/"
strip_prefix = false
client_max_body_size = "10m"

[secrets]
COLLECTION_PASSWORD = "password for the collection upload endpoint"
"""

STATIC_TOML = """
[app]
name = "boggle"
type = "static"

[build]
steps = ["uv run python make_static.py"]
output = "static"

[nginx]
path = "/boggle/"
"""


def test_parses_a_service():
    c = parse_config(SERVICE_TOML, repo_name="pokemon")
    assert c.name == "pokemon"
    assert c.type == "service"
    assert c.service.start.endswith("--port $PORT")
    assert c.service.workdir == "server"
    assert c.service.port == 8151
    assert c.build.steps == ("npm install", "npm run build")
    assert c.build.workdir == "pokemon-cards-app"
    assert c.nginx.path == "/pokemon/"
    assert c.nginx.strip_prefix is False
    assert c.nginx.client_max_body_size == "10m"
    assert c.secrets == {
        "COLLECTION_PASSWORD": SecretConfig("password for the collection upload endpoint")
    }


def test_parses_a_static_app():
    c = parse_config(STATIC_TOML, repo_name="boggle-solver")
    assert c.name == "boggle"
    assert c.type == "static"
    assert c.service is None
    assert c.build.output == "static"
    assert c.nginx.path == "/boggle/"


def test_name_defaults_to_repo_name():
    c = parse_config('[service]\nstart = "run"\n', repo_name="crochet")
    assert c.name == "crochet"


def test_strip_prefix_defaults_to_true():
    c = parse_config(
        '[service]\nstart = "run"\n[nginx]\npath = "/x/"\n', repo_name="x"
    )
    assert c.nginx.strip_prefix is True


def test_absent_sections_are_none():
    c = parse_config('[service]\nstart = "run"\n', repo_name="x")
    assert c.build is None
    assert c.nginx is None
    assert c.dev_start is None
    assert c.env == {}
    assert c.secrets == {}


def test_dev_start_overrides():
    c = parse_config(
        '[service]\nstart = "prod"\n[dev]\nstart = "dev --reload"\n', repo_name="x"
    )
    assert c.service.start == "prod"
    assert c.dev_start == "dev --reload"


def test_service_requires_start():
    with pytest.raises(ConfigError, match="service.start"):
        parse_config('[service]\nworkdir = "x"\n', repo_name="x")


def test_service_type_requires_service_section():
    with pytest.raises(ConfigError, match="service"):
        parse_config('[app]\nname = "x"\n', repo_name="x")


def test_static_rejects_service_section():
    with pytest.raises(ConfigError, match="static"):
        parse_config(
            '[app]\ntype = "static"\n[build]\nsteps = []\noutput = "out"\n'
            '[service]\nstart = "run"\n',
            repo_name="x",
        )


def test_static_rejects_secrets():
    with pytest.raises(ConfigError, match="secrets"):
        parse_config(
            '[app]\ntype = "static"\n[build]\nsteps = []\noutput = "out"\n'
            '[secrets]\nA = "a"\n',
            repo_name="x",
        )


def test_static_rejects_strip_prefix():
    with pytest.raises(ConfigError, match="strip_prefix"):
        parse_config(
            '[app]\ntype = "static"\n[build]\nsteps = []\noutput = "out"\n'
            '[nginx]\npath = "/x/"\nstrip_prefix = true\n',
            repo_name="x",
        )


def test_static_requires_build_output():
    with pytest.raises(ConfigError, match="build.output"):
        parse_config(
            '[app]\ntype = "static"\n[build]\nsteps = ["make"]\n', repo_name="x"
        )


def test_env_and_secrets_name_collision_is_an_error():
    with pytest.raises(ConfigError, match="both"):
        parse_config(
            '[service]\nstart = "run"\n[env]\nA = "1"\n[secrets]\nA = "desc"\n',
            repo_name="x",
        )


def test_nginx_path_must_be_absolute():
    with pytest.raises(ConfigError, match="must start with"):
        parse_config(
            '[service]\nstart = "run"\n[nginx]\npath = "pokemon/"\n', repo_name="x"
        )


def test_start_command_may_not_contain_a_single_quote():
    with pytest.raises(ConfigError, match="single quote"):
        parse_config("""[service]\nstart = "echo 'hi'"\n""", repo_name="x")


def test_unknown_app_type_is_rejected():
    with pytest.raises(ConfigError, match="type"):
        parse_config('[app]\ntype = "worker"\n', repo_name="x")


def test_invalid_toml_raises_config_error():
    with pytest.raises(ConfigError):
        parse_config("this is not toml {{{", repo_name="x")


def test_build_steps_as_string_is_rejected():
    with pytest.raises(ConfigError, match="build.steps"):
        parse_config(
            '[service]\nstart = "run"\n[build]\nsteps = "npm install"\n', repo_name="x"
        )


def test_service_start_as_non_string_is_rejected():
    with pytest.raises(ConfigError, match="service.start"):
        parse_config('[service]\nstart = true\n', repo_name="x")


def test_service_port_as_string_is_rejected():
    with pytest.raises(ConfigError, match="service.port"):
        parse_config(
            '[service]\nstart = "run"\nport = "abc"\n', repo_name="x"
        )


def test_service_port_as_bool_is_rejected():
    with pytest.raises(ConfigError, match="service.port"):
        parse_config('[service]\nstart = "run"\nport = true\n', repo_name="x")


def test_scalar_app_section_is_rejected():
    with pytest.raises(ConfigError, match=r"\[app\]"):
        parse_config('app = "x"\n', repo_name="x")


def test_scalar_env_section_is_rejected():
    with pytest.raises(ConfigError, match=r"\[env\]"):
        parse_config(
            'env = "x"\n[service]\nstart = "run"\n', repo_name="x"
        )


def test_static_app_with_no_build_section_is_rejected():
    with pytest.raises(ConfigError, match="build.output"):
        parse_config(
            '[app]\ntype = "static"\n[nginx]\npath = "/x/"\n', repo_name="x"
        )


def test_a_static_app_may_serve_the_site_root():
    c = parse_config(
        '[app]\ntype = "static"\n[build]\noutput = "out"\n[nginx]\npath = "/"\n',
        repo_name="site",
    )
    assert c.nginx.path == "/"


def test_a_service_may_serve_the_site_root():
    c = parse_config('[service]\nstart = "run"\n[nginx]\npath = "/"\n', repo_name="x")
    assert c.nginx.path == "/"


def test_static_app_without_trailing_slash_on_path_is_rejected():
    with pytest.raises(ConfigError, match='must end with "/"'):
        parse_config(
            '[app]\ntype = "static"\n[build]\nsteps = []\noutput = "out"\n'
            '[nginx]\npath = "/boggle"\n',
            repo_name="x",
        )


def test_static_app_with_trailing_slash_on_path_is_accepted():
    c = parse_config(
        '[app]\ntype = "static"\n[build]\nsteps = []\noutput = "out"\n'
        '[nginx]\npath = "/boggle/"\n',
        repo_name="x",
    )
    assert c.nginx.path == "/boggle/"


def test_static_app_with_no_nginx_section_is_rejected():
    with pytest.raises(ConfigError, match="static app requires.*nginx"):
        parse_config(
            '[app]\ntype = "static"\n[build]\nsteps = []\noutput = "out"\n',
            repo_name="x",
        )


def test_env_value_containing_newline_is_rejected():
    with pytest.raises(ConfigError, match="env.*newline"):
        parse_config(
            '[service]\nstart = "run"\n[env]\nGREET = "hello\\nworld"\n',
            repo_name="x",
        )


def test_env_value_containing_double_quote_is_rejected():
    with pytest.raises(ConfigError, match='env.*double quote'):
        parse_config(
            '[service]\nstart = "run"\n[env]\nGREET = "hello\\"world"\n',
            repo_name="x",
        )


def test_service_start_containing_newline_is_rejected():
    with pytest.raises(ConfigError, match="service.start.*newline"):
        parse_config(
            '[service]\nstart = "hello\\nworld"\n',
            repo_name="x",
        )


def test_app_name_containing_path_traversal_is_rejected():
    with pytest.raises(ConfigError, match="cannot be an app's name"):
        parse_config(
            '[app]\nname = "../../../home/nathan/apps/pokemon"\n[service]\nstart = "run"\n',
            repo_name="x",
        )


def test_app_name_containing_forward_slash_is_rejected():
    with pytest.raises(ConfigError, match="cannot be an app's name"):
        parse_config(
            '[app]\nname = "a/b"\n[service]\nstart = "run"\n',
            repo_name="x",
        )


def test_app_name_of_exactly_parent_dir_is_rejected():
    with pytest.raises(ConfigError, match=r"\.\."):
        parse_config(
            '[app]\nname = ".."\n[service]\nstart = "run"\n',
            repo_name="x",
        )


def test_app_name_of_exactly_dot_is_rejected():
    with pytest.raises(ConfigError, match="cannot be an app's name"):  # Rejects '.'
        parse_config(
            '[app]\nname = "."\n[service]\nstart = "run"\n',
            repo_name="x",
        )


def test_repo_name_containing_path_traversal_is_rejected():
    with pytest.raises(ConfigError, match="cannot be an app's name"):
        parse_config(
            '[service]\nstart = "run"\n',
            repo_name="../../../etc",
        )


def test_app_name_pokemon_is_accepted():
    c = parse_config(
        '[app]\nname = "pokemon"\n[service]\nstart = "run"\n',
        repo_name="x",
    )
    assert c.name == "pokemon"


def test_app_name_boggle_solver_is_accepted():
    c = parse_config(
        '[app]\nname = "boggle-solver"\n[service]\nstart = "run"\n',
        repo_name="x",
    )
    assert c.name == "boggle-solver"


# --- CRITICAL 1: nginx.path and client_max_body_size are injection surfaces


def test_client_max_body_size_injection_is_rejected():
    with pytest.raises(ConfigError, match="client_max_body_size"):
        parse_config(
            '[service]\nstart = "run"\n[nginx]\npath = "/x/"\n'
            'client_max_body_size = "1m; } location /pwn { proxy_pass '
            'http://10.0.0.1;"\n',
            repo_name="x",
        )


@pytest.mark.parametrize("size", ["10m", "1M", "500k", "1g", "1G", "100"])
def test_valid_client_max_body_size_values_are_accepted(size):
    c = parse_config(
        f'[service]\nstart = "run"\n[nginx]\npath = "/x/"\n'
        f'client_max_body_size = "{size}"\n',
        repo_name="x",
    )
    assert c.nginx.client_max_body_size == size


def test_nginx_path_injection_via_brace_is_rejected():
    with pytest.raises(ConfigError, match="invalid characters"):
        parse_config(
            '[service]\nstart = "run"\n'
            '[nginx]\npath = "/x/ { proxy_pass http://10.0.0.1; } location /y"\n',
            repo_name="x",
        )


def test_nginx_path_injection_via_semicolon_is_rejected():
    with pytest.raises(ConfigError, match="invalid characters"):
        parse_config(
            '[service]\nstart = "run"\n[nginx]\npath = "/x;evil"\n',
            repo_name="x",
        )


def test_nginx_path_with_whitespace_is_rejected():
    with pytest.raises(ConfigError, match="invalid characters"):
        parse_config(
            '[service]\nstart = "run"\n[nginx]\npath = "/x y"\n',
            repo_name="x",
        )


@pytest.mark.parametrize("path", ["/pokemon/", "/blog", "/a-b_c.d/"])
def test_normal_nginx_paths_are_accepted(path):
    c = parse_config(
        f'[service]\nstart = "run"\n[nginx]\npath = "{path}"\n',
        repo_name="x",
    )
    assert c.nginx.path == path


# --- CRITICAL 2: PORT/PATH are reserved and cannot be overridden via [env]/[secrets]


def test_port_in_env_is_rejected():
    with pytest.raises(ConfigError, match="PORT"):
        parse_config(
            '[service]\nstart = "run"\n[env]\nPORT = "3000"\n',
            repo_name="x",
        )


def test_path_in_env_is_rejected():
    with pytest.raises(ConfigError, match="PATH"):
        parse_config(
            '[service]\nstart = "run"\n[env]\nPATH = "/tmp"\n',
            repo_name="x",
        )


def test_port_in_secrets_is_rejected():
    with pytest.raises(ConfigError, match="PORT"):
        parse_config(
            '[service]\nstart = "run"\n[secrets]\nPORT = "desc"\n',
            repo_name="x",
        )


def test_npd_data_dir_is_reserved():
    with pytest.raises(ConfigError, match="NPD_DATA_DIR"):
        parse_config(
            '[service]\nstart = "run"\n[env]\nNPD_DATA_DIR = "x"\n',
            repo_name="pokemon",
        )


# --- IMPORTANT 1: service.port must be in the unprivileged range


@pytest.mark.parametrize("port", [-5, 0, 80, 99999])
def test_out_of_range_port_pins_are_rejected(port):
    with pytest.raises(ConfigError, match="service.port"):
        parse_config(
            f'[service]\nstart = "run"\nport = {port}\n',
            repo_name="x",
        )


@pytest.mark.parametrize("port", [8080, 8151, 8152])
def test_in_range_port_pins_are_accepted(port):
    c = parse_config(
        f'[service]\nstart = "run"\nport = {port}\n',
        repo_name="x",
    )
    assert c.service.port == port


# --- MINOR 1: a non-string app name raises ConfigError, not TypeError


def test_non_string_app_name_is_rejected():
    with pytest.raises(ConfigError, match="app.name"):
        parse_config(
            '[app]\nname = 123\n[service]\nstart = "run"\n',
            repo_name="x",
        )


# --- MINOR 2: dev.start gets the same validation as service.start


def test_dev_start_with_single_quote_is_rejected():
    with pytest.raises(ConfigError, match="single quote"):
        parse_config(
            '[service]\nstart = "run"\n[dev]\nstart = "echo \'hi\'"\n',
            repo_name="x",
        )


def test_dev_start_as_non_string_is_rejected():
    with pytest.raises(ConfigError, match="dev.start"):
        parse_config(
            '[service]\nstart = "run"\n[dev]\nstart = true\n',
            repo_name="x",
        )


EVERY_SERVICE_KEY = """
[app]
name = "x"
type = "service"
[build]
workdir = "frontend"
steps = ["make"]
output = "dist"
[service]
workdir = "server"
start = "run"
health_path = "/"
port = 8151
[nginx]
path = "/x/"
strip_prefix = false
client_max_body_size = "10m"
[dev]
start = "run --reload"
[env]
ANYTHING_AT_ALL = "1"
[secrets]
ANY_SECRET_NAME = "what it is for"
"""


def test_every_documented_key_is_accepted():
    parse_config(EVERY_SERVICE_KEY, repo_name="x")


def test_a_top_level_key_that_belongs_in_a_table_says_which_table():
    # The real mistake: name/type written above the tables instead of in [app].
    toml = 'name = "boggle"\n' + STATIC_TOML.replace('name = "boggle"\n', "", 1)
    with pytest.raises(ConfigError, match=r"'name'.*\[app\]"):
        parse_config(toml, repo_name="boggle")


def test_an_unknown_table_is_rejected():
    with pytest.raises(ConfigError, match="servce"):
        parse_config('[servce]\nstart = "run"\n', repo_name="x")


def test_an_unknown_key_inside_a_table_is_rejected():
    with pytest.raises(ConfigError, match=r"service\.healthpath"):
        parse_config('[service]\nstart = "run"\nhealthpath = "/"\n', repo_name="x")


CHECK = """
[check]
workdir = "pokemon-cards-app"
steps = ["npm ci", "npx tsc -b"]
tools = { node = "24" }
"""


def test_parses_a_check_section():
    config = parse_config(SERVICE_TOML + CHECK, repo_name="pokemon")
    assert config.check is not None
    assert config.check.steps == ("npm ci", "npx tsc -b")
    assert config.check.workdir == "pokemon-cards-app"
    assert config.check.tools == {"node": "24"}


def test_check_is_none_when_absent():
    assert parse_config(SERVICE_TOML, repo_name="pokemon").check is None


def test_check_tools_default_to_none_needed():
    toml = SERVICE_TOML + '\n[check]\nsteps = ["sh -c true"]\n'
    assert parse_config(toml, repo_name="pokemon").check.tools == {}


def test_check_requires_steps():
    toml = SERVICE_TOML + '\n[check]\ntools = { node = "24" }\n'
    with pytest.raises(ConfigError, match="check.steps"):
        parse_config(toml, repo_name="pokemon")


def test_check_steps_must_be_a_list_of_strings():
    toml = SERVICE_TOML + '\n[check]\nsteps = "npx tsc -b"\n'
    with pytest.raises(ConfigError, match="check.steps must be a list"):
        parse_config(toml, repo_name="pokemon")


def test_an_unsupported_check_tool_is_rejected_naming_the_supported_ones():
    toml = SERVICE_TOML + CHECK.replace('node = "24"', 'deno = "2"')
    with pytest.raises(ConfigError, match="deno.*node, python, uv"):
        parse_config(toml, repo_name="pokemon")


def test_a_check_tool_version_must_be_a_plain_version_string():
    """The version is handed to a GitHub setup action through a step
    output, one `name=value` line each; a newline or space would break or
    smuggle extra outputs."""
    toml = SERVICE_TOML + CHECK.replace('node = "24"', 'node = "24\\nuv=1"')
    with pytest.raises(ConfigError, match="check.tools.node"):
        parse_config(toml, repo_name="pokemon")
    toml = SERVICE_TOML + CHECK.replace('node = "24"', "node = 24")
    with pytest.raises(ConfigError, match="check.tools.node"):
        parse_config(toml, repo_name="pokemon")


def test_an_unknown_check_key_is_rejected():
    toml = SERVICE_TOML + CHECK.replace("[check]", "[check]\nstep = []")
    with pytest.raises(ConfigError, match="unknown key check.step"):
        parse_config(toml, repo_name="pokemon")


BACKUP = """
[backup]
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/coach.db"]
"""


def test_parses_a_backup_section():
    config = parse_config(SERVICE_TOML + BACKUP, repo_name="pokemon")
    assert config.backup == BackupConfig(
        paths=("$NPD_DATA_DIR",), sqlite=("$NPD_DATA_DIR/coach.db",)
    )


def test_backup_is_none_when_absent():
    assert parse_config(SERVICE_TOML, repo_name="pokemon").backup is None


@pytest.mark.parametrize(
    "body", ["", "paths = []\nsqlite = []", "paths = []"], ids=["absent", "both-empty", "one-empty"]
)
def test_backup_needs_something_to_back_up(body):
    toml = SERVICE_TOML + "\n[backup]\n" + body + "\n"
    with pytest.raises(ConfigError, match=r"backup\.paths or backup\.sqlite"):
        parse_config(toml, repo_name="pokemon")


def test_backup_lists_must_be_lists_of_strings():
    toml = SERVICE_TOML + BACKUP.replace('["$NPD_DATA_DIR"]', '"x"', 1)
    with pytest.raises(ConfigError, match="backup.paths must be a list"):
        parse_config(toml, repo_name="pokemon")
    toml = SERVICE_TOML + BACKUP.replace('["$NPD_DATA_DIR"]', "[1]", 1)
    with pytest.raises(ConfigError, match="backup.paths must be a list of strings"):
        parse_config(toml, repo_name="pokemon")


def test_an_unknown_backup_key_is_rejected():
    toml = SERVICE_TOML + BACKUP.replace("[backup]", "[backup]\npath = []")
    with pytest.raises(ConfigError, match="unknown key backup.path"):
        parse_config(toml, repo_name="pokemon")


@pytest.mark.parametrize("name", RESERVED_APP_NAMES)
def test_an_app_cannot_be_named_after_a_backup_subcommand(name):
    toml = SERVICE_TOML.replace('name = "pokemon"', f'name = "{name}"')
    with pytest.raises(ConfigError, match="npd backup setup"):
        parse_config(toml, repo_name="pokemon")


def test_a_static_app_may_declare_backup():
    config = parse_config(STATIC_TOML + BACKUP, repo_name="boggle")
    assert config.backup is not None


# --- [secrets] entries that say how to make the value and what to show


def secret(entry: str) -> SecretConfig:
    toml = f'[service]\nstart = "run"\n[secrets]\nMCP_TOKEN = {entry}\n'
    return parse_config(toml, repo_name="docs").secrets["MCP_TOKEN"]


def test_a_secret_can_name_a_command_and_what_to_show():
    assert secret(
        '{ description = "connector token", command = "openssl rand -hex 32", '
        'show = "https://natpat.net/docs/mcp/$MCP_TOKEN" }'
    ) == SecretConfig(
        "connector token",
        command="openssl rand -hex 32",
        show="https://natpat.net/docs/mcp/$MCP_TOKEN",
    )


def test_a_plain_string_secret_is_just_a_description():
    assert secret('"connector token"') == SecretConfig("connector token", None, None)


def test_a_secrets_command_may_contain_quotes():
    # Unlike [env] values it never reaches the generated unit.
    command = """python3 -c "print('x')\""""
    assert secret(f"{{ description = 'd', command = '''{command}''' }}").command == command


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ('{ description = "d", comand = "x" }', "unknown key secrets.MCP_TOKEN.comand"),
        ('{ command = "x" }', "needs a description"),
        ('{ description = 5 }', "description must be a string"),
        ('{ description = "d", command = 5 }', "command must be a string"),
        ('{ description = "d", show = 5 }', "show must be a string"),
        ('{ description = "d", command = " " }', "command is empty"),
        ("""{ description = "d", command = "echo 'x" }""", "command cannot be split"),
        ('{ description = "d", show = "https://x/" }', r"must contain \$MCP_TOKEN"),
        ('{ description = "d", show = "https://x/$MCP_TOKEN_2" }', r"only \$MCP_TOKEN"),
        ('{ description = "d", show = "$MCP_TOKEN $HOME" }', r"only \$MCP_TOKEN"),
        ('{ description = "d", show = "$MCP_TOKEN costs $5" }', r"only \$MCP_TOKEN"),
    ],
)
def test_a_secret_table_that_cannot_work_is_rejected(entry, why):
    with pytest.raises(ConfigError, match=why):
        secret(entry)


@pytest.mark.parametrize("value", ['"off"', '"false"', "0"])
def test_nginx_access_log_must_be_true_or_false(value):
    # Read as truthy, "off" would leave on the log someone meant to turn off.
    with pytest.raises(ConfigError, match="access_log must be true or false"):
        parse_config(
            f'[service]\nstart = "run"\n[nginx]\npath = "/x/"\naccess_log = {value}\n',
            repo_name="x",
        )


@pytest.mark.parametrize(
    "table",
    [
        '[env]\nLINK = "$NPD_PUBLIC_URL/"\n',
        '[env]\nLINK = "${NPD_PUBLIC_URL}/"\n',
        '[secrets]\nKEY = { description = "d", show = "$NPD_PUBLIC_URL/$KEY" }\n',
    ],
)
def test_the_public_url_needs_a_public_route(table):
    with pytest.raises(ConfigError, match=r"NPD_PUBLIC_URL.*\[nginx\]"):
        parse_config('[service]\nstart = "run"\n' + table, repo_name="x")


@pytest.mark.parametrize("table", ["env", "secrets"])
def test_the_public_url_cannot_be_set_by_the_app(table):
    with pytest.raises(ConfigError, match="NPD_PUBLIC_URL"):
        parse_config(
            f'[service]\nstart = "run"\n[{table}]\nNPD_PUBLIC_URL = "x"\n', repo_name="x"
        )


@pytest.mark.parametrize("show", ["$NPD_PUBLIC_URL/$KEY", "${NPD_PUBLIC_URL}/$KEY"])
def test_a_shown_secret_may_use_the_public_url(show):
    c = parse_config(
        '[service]\nstart = "run"\n[nginx]\npath = "/x/"\n'
        f'[secrets]\nKEY = {{ description = "d", show = "{show}" }}\n',
        repo_name="x",
    )
    assert c.secrets["KEY"].show == show


def test_a_shown_secret_must_still_contain_its_value_beside_the_public_url():
    with pytest.raises(ConfigError, match=r"must contain \$KEY"):
        parse_config(
            '[service]\nstart = "run"\n[nginx]\npath = "/x/"\n'
            '[secrets]\nKEY = { description = "d", show = "$NPD_PUBLIC_URL/" }\n',
            repo_name="x",
        )


COMMANDS = """
[commands]
invite = "uv run accounts invite"
"""


def test_commands_are_kept_by_name():
    config = parse_config(SERVICE_TOML + COMMANDS, repo_name="x")
    assert config.commands == {"invite": "uv run accounts invite"}
    assert config.after_install is None


def test_after_install_names_a_command():
    toml = (SERVICE_TOML + COMMANDS).replace("[app]", '[app]\nafter_install = "invite"')
    assert parse_config(toml, repo_name="x").after_install == "invite"


def test_after_install_must_name_a_command_there_is():
    toml = SERVICE_TOML.replace("[app]", '[app]\nafter_install = "invite"')
    with pytest.raises(ConfigError, match=r"after_install.*\[commands\]"):
        parse_config(toml, repo_name="x")


@pytest.mark.parametrize("line, message", [
    ('invite = ""', "commands.invite is empty"),
    ("invite = 3", "must be a string"),
    ('"two words" = "true"', "typed after"),
    ('"-h" = "true"', "typed after"),
])
def test_a_command_that_could_not_be_run_is_refused(line, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(SERVICE_TOML + "\n[commands]\n" + line + "\n", repo_name="x")


def test_a_static_app_may_not_declare_commands():
    with pytest.raises(ConfigError, match="static app must not declare"):
        parse_config(STATIC_TOML + COMMANDS, repo_name="x")


FOLDER_KEYS = {
    "service.workdir": ('workdir = "server"', "workdir = {}"),
    "build.workdir": ('workdir = "pokemon-cards-app"', "workdir = {}"),
    "build.output": ('steps = ["npm install", "npm run build"]', "output = {}"),
    "check.workdir": ("[nginx]", '[check]\nsteps = ["true"]\nworkdir = {}\n[nginx]'),
}


def with_folder(key, value):
    old, new = FOLDER_KEYS[key]
    return SERVICE_TOML.replace(old, new.format(value))


@pytest.mark.parametrize("key", FOLDER_KEYS)
@pytest.mark.parametrize("value", ['"../other"', '"a/../../other"', '"/etc"', '".."'])
def test_a_folder_may_not_leave_the_repository(key, value):
    with pytest.raises(ConfigError, match=f"{key} .*inside the repository"):
        parse_config(with_folder(key, value), repo_name="pokemon")


@pytest.mark.parametrize("key", FOLDER_KEYS)
def test_a_folder_may_not_hold_a_line_break(key):
    """In the generated unit it would start a line of its own, such as User=root."""
    with pytest.raises(ConfigError, match=f"{key} contains newline"):
        parse_config(with_folder(key, '"server\\nUser=root"'), repo_name="pokemon")


@pytest.mark.parametrize("key", FOLDER_KEYS)
def test_a_folder_must_be_text(key):
    with pytest.raises(ConfigError, match=f"{key} must be a string"):
        parse_config(with_folder(key, "3"), repo_name="pokemon")


@pytest.mark.parametrize("value", ["web/dist", "./out", "..data"])
def test_an_ordinary_folder_is_kept_as_written(value):
    config = parse_config(with_folder("build.output", f'"{value}"'), repo_name="pokemon")
    assert config.build.output == value


def test_sandbox_says_every_app_has_it_now():
    with pytest.raises(ConfigError, match="every app now has its own user"):
        parse_config('[service]\nstart = "run"\nsandbox = true\n', repo_name="x")


@pytest.mark.parametrize("key", ["paths", "sqlite"])
@pytest.mark.parametrize(
    "value",
    ["/blog", "data/x.db", "$NPD_DATA_DIR/../other", "$NPD_DATA_DIR-other", "x/$NPD_DATA_DIR", "", "@"],
)
def test_only_the_data_folder_can_be_backed_up(key, value):
    with pytest.raises(ConfigError, match=f"backup.{key} .*only folder an app can write to"):
        parse_config(f'[service]\nstart = "run"\n[backup]\n{key} = ["{value}"]\n', repo_name="x")


@pytest.mark.parametrize("value", ["$NPD_DATA_DIR", "${NPD_DATA_DIR}/a/b.db", "$NPD_DATA_DIR/"])
def test_the_data_folder_and_what_is_in_it_can_be_backed_up(value):
    toml = f'[service]\nstart = "run"\n[backup]\npaths = ["{value}"]\n'
    assert parse_config(toml, repo_name="x").backup.paths == (value,)


@pytest.mark.parametrize("table", ["env", "secrets"])
@pytest.mark.parametrize("key", ["A B", "A=B", "1A", "A-B", "A\\nB", ""])
def test_a_variable_needs_a_name_systemd_can_read(table, key):
    with pytest.raises(ConfigError, match="not a valid environment variable name"):
        parse_config(f'[service]\nstart = "run"\n[{table}]\n"{key}" = "x"\n', repo_name="x")


@pytest.mark.parametrize("value", ["health", "@evil.com/", "/a b", "/a\\n"])
def test_a_health_path_is_a_path(value):
    with pytest.raises(ConfigError, match="service.health_path must start with"):
        parse_config(f'[service]\nstart = "run"\nhealth_path = "{value}"\n', repo_name="x")


@pytest.mark.parametrize("step", ["echo 'open", " "])
def test_a_build_step_that_cannot_run_is_refused(step):
    with pytest.raises(ConfigError, match="build"):
        parse_config(f'[service]\nstart = "run"\n[build]\nsteps = ["{step}"]\n', repo_name="x")
