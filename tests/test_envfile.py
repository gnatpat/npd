import subprocess

import pytest

from npd import envfile

AWKWARD = {
    "PLAIN": "garden",
    "EMPTY": "",
    "SPACES": "  two  ",
    "PERCENT": "100% %i",
    "QUOTES": """it's "quoted" """,
    "BACKSLASH": r"C:\new\$HOME `id` \\",
    "HASH": "#not a comment; really",
    "ACCENT": "jardín",
}


def test_awkward_values_come_back_as_they_were():
    assert envfile.load(envfile.dump(AWKWARD)) == AWKWARD


def test_a_shell_reads_the_same_values(tmp_path):
    """A shell takes the backslash off the same four characters as systemd does."""
    (tmp_path / "env").write_text(envfile.dump(AWKWARD))
    for key, value in AWKWARD.items():
        script = f'. ./env; printf %s "${key}"'
        out = subprocess.run(["sh", "-c", script], cwd=tmp_path, capture_output=True, text=True)
        assert out.stdout == value


@pytest.mark.parametrize("value", ["a\nB=1", "a\n", "a\r", "a\u2028b", "a\0b"])
def test_a_line_break_is_refused(value):
    with pytest.raises(ValueError, match="line break"):
        envfile.dump({"A": value})


def test_a_name_that_is_not_one_is_refused():
    with pytest.raises(ValueError, match="not a valid"):
        envfile.dump({"A B": "1"})


def test_a_file_written_by_hand_is_read_too():
    assert envfile.load("# mine\nA=b=c\n\nB='x'\n") == {"A": "b=c", "B": "'x'"}


def test_only_its_owner_can_read_a_secrets_file(tmp_path):
    envfile.write(tmp_path / "secrets", {"A": "b"})
    assert (tmp_path / "secrets").stat().st_mode & 0o777 == 0o600
    assert envfile.read(tmp_path / "secrets") == {"A": "b"}
    assert envfile.read(tmp_path / "none") == {}
    assert [p.name for p in tmp_path.iterdir()] == ["secrets"]
