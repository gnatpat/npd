import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from npd.envfile import ENV_NAME
from npd.paths import app_name_error, expand_data_dir, expand_public_url, uses_public_url

VALID_TYPES = ("service", "static")
# For fullmatch, always: `$` would let a line break through at the end.
NGINX_PATH_PATTERN = re.compile(r"[A-Za-z0-9/_.~-]+")
BODY_SIZE_PATTERN = re.compile(r"[0-9]+[kKmMgG]?")
HEALTH_PATH_PATTERN = re.compile(r"/[!-~]*")
RESERVED_ENV_KEYS = ("PORT", "PATH", "NPD_DATA_DIR", "NPD_PUBLIC_URL", "NPD_COMMIT")
MIN_UNPRIVILEGED_PORT = 1024
MAX_PORT = 65535


def _has_invalid_chars(value: str) -> str | None:
    """Check for control chars, double quote, or backslash. Return char description or None."""
    for i, char in enumerate(value):
        if char < "\x20":  # Control character
            if char == "\n":
                return "newline"
            elif char == "\r":
                return "carriage return"
            else:
                return f"control character (U+{ord(char):04X})"
        elif char == '"':
            return "double quote"
        elif char == "\\":
            return "backslash"
    return None


def _check_reserved_names(env: dict[str, str], secrets: dict[str, Any]) -> None:
    """An app that set one of these would silently fight npd's own value."""
    for key in env:
        if key in RESERVED_ENV_KEYS:
            raise ConfigError(
                f"{key!r} may not be set in [env]; npd gives it a value itself"
            )
    for key in secrets:
        if key in RESERVED_ENV_KEYS:
            raise ConfigError(
                f"{key!r} may not be set in [secrets]; npd gives it a value itself"
            )


def _check_value_characters(table: dict[str, str], table_name: str) -> None:
    """systemd reads these from a file of KEY="value" lines, where such a
    character would end a value early or start a variable of its own."""
    for key, value in table.items():
        if not ENV_NAME.fullmatch(key):
            raise ConfigError(
                f"{table_name} key {key!r} is not a valid environment variable name: letters, "
                "digits and underscores only, and not starting with a digit"
            )
        invalid = _has_invalid_chars(value)
        if invalid:
            raise ConfigError(f"{table_name} value for {key!r} contains {invalid}")


class ConfigError(Exception):
    """A npd.toml that cannot be used. The message is shown to the user."""


# Every key npd reads, per table. None means the table's keys are the user's
# own names ([commands], [env], [secrets]). Anything else is a typo or a misplaced key,
# which would otherwise be silently ignored and surface, if at all, as a
# misleading error about something else.
_KNOWN_KEYS: dict[str, tuple[str, ...] | None] = {
    "app": ("name", "type", "after_install"),
    "build": ("steps", "workdir", "output"),
    "service": ("start", "workdir", "health_path", "port"),
    "nginx": ("path", "strip_prefix", "client_max_body_size", "access_log"),
    "dev": ("start",),
    "check": ("steps", "workdir", "tools"),
    "backup": ("paths", "sqlite"),
    "commands": None,
    "env": None,
    "secrets": None,
}


def _check_known_keys(raw: dict[str, Any]) -> None:
    for key in raw:
        if key in _KNOWN_KEYS:
            continue
        homes = [t for t, keys in _KNOWN_KEYS.items() if keys and key in keys]
        hint = f"; it belongs under {' or '.join(f'[{t}]' for t in homes)}" if homes else ""
        raise ConfigError(f"unknown top-level key {key!r} in npd.toml{hint}")
    for table, keys in _KNOWN_KEYS.items():
        section = raw.get(table)
        # A non-table here is reported by _table with a better message.
        if keys is None or not isinstance(section, dict):
            continue
        for key in section:
            if (table, key) == ("service", "sandbox"):
                raise ConfigError(
                    "service.sandbox is gone, as every app now has its own user and that "
                    "protection; delete the line"
                )
            if key not in keys:
                raise ConfigError(
                    f"unknown key {table}.{key}; [{table}] accepts {', '.join(keys)}"
                )


def _table(raw: dict[str, Any], key: str) -> dict[str, Any]:
    """Extract a table from the config, raising ConfigError if it's not a dict."""
    value = raw.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table, got {type(value).__name__}")
    return value


def _string(value: Any, key: str, where: str) -> str:
    """Validate that a value is a string, raising ConfigError if not."""
    if not isinstance(value, str):
        raise ConfigError(f"{where}.{key} must be a string, got {type(value).__name__}")
    return value


def _folder(raw: dict[str, Any], key: str, where: str) -> str:
    """A folder in the repository, or "" for the top of it. npd builds paths and
    a line of the systemd unit from it, and for a static app copies it to where
    nginx serves it, so it must not reach anything else."""
    value = _string(raw.get(key, ""), key, where)
    invalid = _has_invalid_chars(value)
    if invalid:
        raise ConfigError(f"{where}.{key} contains {invalid}")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ConfigError(
            f"{where}.{key} is {value!r}, but it must be a folder inside the repository: "
            "npd runs commands in it or publishes it, and anything outside belongs to "
            "another app or the server"
        )
    return value


# `npd backup <app>` sits beside `npd backup setup` and `npd backup list <app>`,
# so an app with either name could never be backed up by name.
RESERVED_APP_NAMES = ("setup", "list")


def _validate_app_name(name: str) -> None:
    """Validate the app name is a safe single path segment."""
    error = app_name_error(name)
    if error:
        raise ConfigError(error)
    if name in RESERVED_APP_NAMES:
        raise ConfigError(
            f"app name {name!r} is reserved: `npd backup setup` and `npd backup list` "
            f"are commands, so `npd backup {name}` could not mean this app"
        )


@dataclass(frozen=True)
class BuildConfig:
    steps: tuple[str, ...]
    workdir: str = ""
    output: str = ""


# Tools a [check] can ask GitHub to install, each set up by its own action
# in .github/workflows/deploy.yml (a test keeps the two in step).
SUPPORTED_TOOLS = ("node", "python", "uv")
# A version is handed to a setup action through a `name=value` step output,
# so it must be one plain token: "24", "3.12", "latest", "0.5.x".
TOOL_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.*+-]*$")


@dataclass(frozen=True)
class CheckConfig:
    steps: tuple[str, ...]
    workdir: str = ""
    tools: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BackupConfig:
    # As written in npd.toml, so starting with $NPD_DATA_DIR.
    paths: tuple[str, ...] = ()
    sqlite: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceConfig:
    start: str
    workdir: str = ""
    health_path: str | None = None
    port: int | None = None


@dataclass(frozen=True)
class NginxConfig:
    path: str
    strip_prefix: bool = True
    client_max_body_size: str | None = None
    access_log: bool = True


@dataclass(frozen=True)
class SecretConfig:
    """One [secrets] entry. `command` makes the value when there is none yet;
    `show` is what to print for it, with the secret's own $NAME filled in."""

    description: str
    command: str | None = None
    show: str | None = None


@dataclass(frozen=True)
class AppConfig:
    name: str
    type: str
    build: BuildConfig | None = None
    service: ServiceConfig | None = None
    nginx: NginxConfig | None = None
    dev_start: str | None = None
    check: CheckConfig | None = None
    backup: BackupConfig | None = None
    env: dict[str, str] = field(default_factory=dict)
    secrets: dict[str, SecretConfig] = field(default_factory=dict)
    # What `npd run <app> <name>` runs, and which of them an app's first deploy ends with.
    commands: dict[str, str] = field(default_factory=dict)
    after_install: str | None = None

    @property
    def is_static(self) -> bool:
        return self.type == "static"


def parse_config(text: str, *, repo_name: str) -> AppConfig:
    try:
        raw: dict[str, Any] = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"npd.toml is not valid TOML: {exc}") from exc
    _check_known_keys(raw)

    app = _table(raw, "app")
    app_type = app.get("type", "service")
    if app_type not in VALID_TYPES:
        raise ConfigError(
            f"app.type must be one of {', '.join(VALID_TYPES)}, got {app_type!r}"
        )

    name_field = app.get("name")
    if name_field is not None:
        _string(name_field, "name", "app")
    name = name_field or repo_name
    _validate_app_name(name)
    env_table = _table(raw, "env")
    env = {str(k): str(v) for k, v in env_table.items()}
    secrets = {str(k): _parse_secret(str(k), v) for k, v in _table(raw, "secrets").items()}

    _check_reserved_names(env, secrets)
    _check_value_characters(env, "env")
    _check_value_characters({k: s.description for k, s in secrets.items()}, "secrets")

    both = sorted(set(env) & set(secrets))
    if both:
        raise ConfigError(
            f"{', '.join(both)} appears in both [env] and [secrets]; pick one"
        )

    build = _parse_build(_table(raw, "build"))
    nginx = _parse_nginx(_table(raw, "nginx"), app_type)
    if nginx is None:
        _check_public_url_unused(env, secrets)

    if app_type == "static":
        if "service" in raw:
            raise ConfigError("a static app must not declare [service]")
        if secrets:
            raise ConfigError("a static app must not declare [secrets]")
        if "commands" in raw:
            raise ConfigError(
                "a static app must not declare [commands]: they run with the "
                "service's settings, and it has no service"
            )
        if build is None or not build.output:
            raise ConfigError("a static app requires build.output")
        if nginx is None:
            raise ConfigError("a static app requires an [nginx] section with a path")
        service = None
    else:
        service = _parse_service(_table(raw, "service"))

    commands = _parse_commands(_table(raw, "commands"))
    after_install = app.get("after_install")
    if after_install is not None:
        _string(after_install, "after_install", "app")
        if after_install not in commands:
            raise ConfigError(
                f"app.after_install is {after_install!r}, which is not in [commands]; "
                "it names the one the first deploy ends with"
            )

    dev = _table(raw, "dev")
    dev_start = dev.get("start")
    if dev_start is not None:
        dev_start = _string(dev_start, "start", "dev")
        if "'" in dev_start:
            raise ConfigError(
                "dev.start may not contain a single quote; it is embedded the same "
                "way service.start is when it runs"
            )
        invalid = _has_invalid_chars(dev_start)
        if invalid:
            raise ConfigError(f"dev.start contains {invalid}")

    return AppConfig(
        name=name,
        type=app_type,
        build=build,
        service=service,
        nginx=nginx,
        dev_start=dev_start,
        check=_parse_check(_table(raw, "check")),
        backup=_parse_backup(_table(raw, "backup") if "backup" in raw else None),
        env=env,
        secrets=secrets,
        commands=commands,
        after_install=after_install,
    )


COMMAND_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _parse_commands(raw: dict[str, Any]) -> dict[str, str]:
    commands: dict[str, str] = {}
    for name, value in raw.items():
        if not COMMAND_NAME.fullmatch(name):
            raise ConfigError(
                f"[commands] has {name!r}; a name may only hold letters, digits, - and _, "
                "as it is typed after `npd run <app>`"
            )
        commands[name] = _string(value, name, "commands")
        if not commands[name].strip():
            raise ConfigError(f"commands.{name} is empty, so there is nothing to run")
    return commands


def _check_public_url_unused(env: dict[str, str], secrets: dict[str, SecretConfig]) -> None:
    values = {f"env.{k}": v for k, v in env.items()}
    values |= {f"secrets.{k}.show": s.show for k, s in secrets.items() if s.show}
    for where, value in values.items():
        if uses_public_url(value):
            raise ConfigError(
                f"{where} uses $NPD_PUBLIC_URL, but there is no [nginx] section: "
                "without a public route the app has no public address"
            )


_SECRET_KEYS = ("description", "command", "show")
VARIABLE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


def _parse_secret(name: str, value: Any) -> SecretConfig:
    """A description on its own, or a table that can also say how to make the
    value and what to show for it. Neither reaches the generated unit, so they
    may hold characters an [env] value may not."""
    if not isinstance(value, dict):
        return SecretConfig(str(value))
    where = f"secrets.{name}"
    for key in value:
        if key not in _SECRET_KEYS:
            raise ConfigError(
                f"unknown key {where}.{key}; a secret accepts {', '.join(_SECRET_KEYS)}"
            )
    fields = {key: _string(v, key, where) for key, v in value.items()}
    if "description" not in fields:
        raise ConfigError(
            f"{where} needs a description; it is what `npd dev` and the prompt "
            "say the secret is for"
        )

    command = fields.get("command")
    if command is not None:
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            raise ConfigError(f"{where}.command cannot be split into words: {exc}") from exc
        if not argv:
            raise ConfigError(f"{where}.command is empty; leave it out to be asked for the value")

    show = fields.get("show")
    if show is not None:
        rest = expand_public_url(show, "", site="")
        names = VARIABLE.findall(rest)
        if set(names) - {name} or "$" in VARIABLE.sub("", rest):
            raise ConfigError(
                f"{where}.show may use only ${name} and $NPD_PUBLIC_URL: npd fills in "
                "nothing else, so any other $ would be printed as it is"
            )
        if name not in names:
            raise ConfigError(
                f"{where}.show must contain ${name}, which is replaced by the value; "
                "without it there is nothing secret to show"
            )
    return SecretConfig(**fields)


def _parse_build(raw: dict[str, Any] | None) -> BuildConfig | None:
    if not raw:
        return None
    steps_raw = raw.get("steps", [])
    if not isinstance(steps_raw, list):
        raise ConfigError(f"build.steps must be a list, got {type(steps_raw).__name__}")
    steps = tuple(str(s) for s in steps_raw)
    for step in steps:
        try:
            argv = shlex.split(step)
        except ValueError as exc:
            raise ConfigError(f"build step {step!r} cannot be split into words: {exc}") from exc
        if not argv:
            raise ConfigError("build.steps has an empty step, so there is nothing to run")
    output = _folder(raw, "output", "build")
    if output and not NGINX_PATH_PATTERN.fullmatch(output):
        raise ConfigError(
            f"build.output {output!r} may only hold letters, digits and / - _ . ~, "
            "as it goes into nginx's config"
        )
    return BuildConfig(
        steps=steps,
        workdir=_folder(raw, "workdir", "build"),
        output=output,
    )


def _parse_check(raw: dict[str, Any] | None) -> CheckConfig | None:
    if not raw:
        return None
    steps_raw = raw.get("steps")
    if steps_raw is None:
        raise ConfigError(
            "check.steps is required; a [check] with nothing to run would pass every push"
        )
    if not isinstance(steps_raw, list) or not all(isinstance(s, str) for s in steps_raw):
        raise ConfigError(f"check.steps must be a list of strings, got {steps_raw!r}")
    if not steps_raw:
        raise ConfigError(
            "check.steps is empty; a [check] with nothing to run would pass every push"
        )
    tools_raw = raw.get("tools", {})
    if not isinstance(tools_raw, dict):
        raise ConfigError(
            f"check.tools must be a table like {{ node = \"24\" }}, got {type(tools_raw).__name__}"
        )
    tools: dict[str, str] = {}
    for tool, version in tools_raw.items():
        if tool not in SUPPORTED_TOOLS:
            raise ConfigError(
                f"check.tools has {tool!r}, which the GitHub check job cannot install; "
                f"supported: {', '.join(SUPPORTED_TOOLS)}"
            )
        if not isinstance(version, str) or not TOOL_VERSION_PATTERN.fullmatch(version):
            raise ConfigError(
                f"check.tools.{tool} must be a version string such as \"24\" or "
                f"\"latest\", got {version!r}"
            )
        tools[tool] = version
    return CheckConfig(
        steps=tuple(steps_raw), workdir=_folder(raw, "workdir", "check"), tools=tools
    )


def _parse_backup(raw: dict[str, Any] | None) -> BackupConfig | None:
    if raw is None:
        return None
    lists: dict[str, tuple[str, ...]] = {}
    for key in ("paths", "sqlite"):
        value = raw.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"backup.{key} must be a list of strings, got {value!r}")
        lists[key] = tuple(value)
    if not lists["paths"] and not lists["sqlite"]:
        raise ConfigError(
            "backup.paths or backup.sqlite must name something; "
            "a [backup] with nothing in it would report success while saving nothing"
        )
    for key, values in lists.items():
        for value in values:
            # What is left is where it is inside the data folder.
            inside = expand_data_dir(value, PurePosixPath("@"))
            path = PurePosixPath(inside)
            if inside == value or path.parts[0] != "@" or ".." in path.parts:
                raise ConfigError(
                    f"backup.{key} has {value!r}, but it must be $NPD_DATA_DIR or something in "
                    "it: that is the only folder an app can write to, so its data has to be there"
                )
    return BackupConfig(paths=lists["paths"], sqlite=lists["sqlite"])


def _parse_service(raw: dict[str, Any] | None) -> ServiceConfig:
    if not raw:
        raise ConfigError("a service app requires a [service] section")
    start = raw.get("start")
    if not start:
        raise ConfigError("service.start is required")
    start = _string(start, "start", "service")
    if "'" in start:
        raise ConfigError(
            "service.start may not contain a single quote; it is embedded in the "
            "unit's ExecStart as /bin/bash -c '...'"
        )
    invalid = _has_invalid_chars(start)
    if invalid:
        raise ConfigError(f"service.start contains {invalid}")
    port = raw.get("port")
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int):
            raise ConfigError(f"service.port must be an integer, got {type(port).__name__}")
        if port < MIN_UNPRIVILEGED_PORT:
            raise ConfigError(
                f"service.port {port} is below {MIN_UNPRIVILEGED_PORT}; privileged "
                "ports are not allowed since services run as a normal user"
            )
        if port > MAX_PORT:
            raise ConfigError(
                f"service.port {port} is above the maximum valid port {MAX_PORT}"
            )
    health_path = raw.get("health_path")
    if health_path is not None and not HEALTH_PATH_PATTERN.fullmatch(
        _string(health_path, "health_path", "service")
    ):
        raise ConfigError(
            f"service.health_path must start with '/' and hold no spaces, got {health_path!r}: "
            "npd asks the app itself for it, at 127.0.0.1"
        )
    return ServiceConfig(
        start=start,
        workdir=_folder(raw, "workdir", "service"),
        health_path=health_path,
        port=port,
    )


def _parse_nginx(raw: dict[str, Any] | None, app_type: str) -> NginxConfig | None:
    if not raw:
        return None
    path = str(raw.get("path", ""))
    if not path.startswith("/"):
        raise ConfigError(f"nginx.path must start with '/', got {path!r}")
    if not NGINX_PATH_PATTERN.fullmatch(path):
        raise ConfigError(
            f"nginx.path {path!r} contains invalid characters; "
            "it may only contain letters, digits, and / - _ . ~"
        )
    if app_type == "static" and "strip_prefix" in raw:
        raise ConfigError("strip_prefix is meaningless for a static app")
    if app_type == "static" and not path.endswith("/"):
        raise ConfigError(
            f'a static app\'s nginx.path must end with "/" (got {path!r})'
        )
    size = raw.get("client_max_body_size")
    size_str = str(size) if size is not None else None
    if size_str is not None and not BODY_SIZE_PATTERN.fullmatch(size_str):
        raise ConfigError(
            f"nginx.client_max_body_size {size_str!r} is invalid; it must be digits "
            "optionally followed by a single k, m, or g (e.g. '10m')"
        )
    access_log = raw.get("access_log", True)
    if not isinstance(access_log, bool):
        raise ConfigError(
            f"nginx.access_log must be true or false, got {access_log!r}; anything else "
            "could leave on a log you meant to turn off"
        )
    return NginxConfig(
        path=path,
        strip_prefix=bool(raw.get("strip_prefix", True)),
        client_max_body_size=size_str,
        access_log=access_log,
    )
