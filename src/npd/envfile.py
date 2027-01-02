"""Files of KEY="value" lines, as systemd's EnvironmentFile= reads them: a
release's settings, an app's secrets and backup.env.

Values are always quoted, as systemd would otherwise take quotes and backslashes
in one as its own. In a quoted value it takes the backslash off these four
characters only, so those are what is escaped.
"""

import os
import re
import tempfile
from pathlib import Path

_ESCAPED = re.compile(r'(["\\$`])')
_UNESCAPED = re.compile(r'\\(["\\$`])')
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def dump(values: dict[str, str]) -> str:
    for key, value in values.items():
        if not ENV_NAME.fullmatch(key):
            raise ValueError(f"{key!r} is not a valid environment variable name")
        # splitlines, as it knows every character some reader takes as a line's end.
        if len(value.splitlines()) > 1 or value[-1:].splitlines() == [""] or "\0" in value:
            raise ValueError(
                f"the value for {key} holds a line break, which a file of KEY=value lines cannot"
            )
    quoted = {key: _ESCAPED.sub(r"\\\1", value) for key, value in values.items()}
    return "".join(f'{key}="{quoted[key]}"\n' for key in sorted(quoted))


def load(text: str) -> dict[str, str]:
    """Also reads a value without quotes, which a person may have written."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, equals, value = line.partition("=")
        if not equals or line.lstrip().startswith("#"):
            continue
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = _UNESCAPED.sub(r"\1", value[1:-1])
        values[key.strip()] = value
    return values


def read(path: Path) -> dict[str, str]:
    try:
        return load(path.read_text())
    except FileNotFoundError:
        return {}


def write(path: Path, values: dict[str, str]) -> None:
    """Only npd can read it, from the moment it exists."""
    write_atomically(path, dump(values), mode=0o600)


def write_atomically(path: Path, text: str, *, mode: int = 0o644) -> None:
    """Nobody ever sees half of the file, and it is on disk before this returns."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    sync_folder(path.parent)


def sync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
