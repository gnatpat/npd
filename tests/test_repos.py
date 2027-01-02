import subprocess

import pytest

from npd.repos import Refused, Repository, address_of_url, parse_address
from npd.runner import RealRunner

ALLOWED = ("github.com/me",)


@pytest.mark.parametrize(
    "text", ["github.com/me/garden", "github.com/Me/Garden", "GitHub.com/me/garden.git"]
)
def test_an_allowed_address_becomes_one_url(text):
    address = parse_address(text, ALLOWED)
    assert str(address) == "github.com/me/garden"
    assert address.url == "https://github.com/me/garden.git"


@pytest.mark.parametrize(
    "text",
    [
        "github.com/me-evil/garden",
        "github.com.evil/me/garden",
        "evil/github.com/me",
        "gitlab.com/me/garden",
    ],
)
def test_an_address_that_only_looks_allowed_is_refused(text):
    with pytest.raises(Refused, match="allowed_repos"):
        parse_address(text, ALLOWED)


@pytest.mark.parametrize(
    "text",
    [
        "", "garden", "github.com/me", "github.com/me/../x", "github.com/me/..", "github.com/../me",
        "github.com/me/a/b", "https://github.com/me/garden", "github.com/me/garden\n",
        "--upload-pack=x/me/garden", "github.com/me/-x", "user@github.com/me/garden", "github.com/me/a b",
    ],
)  # fmt: skip
def test_something_that_is_not_an_address_is_refused(text):
    with pytest.raises(Refused, match="not a repository's address"):
        parse_address(text, ALLOWED)


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:me/garden.git",
        "https://github.com/me/garden",
        "https://token@github.com/me/garden.git/",
        "ssh://git@github.com/me/garden.git",
    ],
)
def test_a_remote_gives_its_address(url):
    assert address_of_url(url) == "github.com/me/garden"


def test_a_remote_on_disk_has_no_address():
    assert address_of_url("/home/me/garden") is None


class Origin:
    """A repository to push to, and npd's copy of it."""

    def __init__(self, tmp_path):
        self.work = tmp_path / "work"
        self.git("init", "-q", "-b", "trunk", str(self.work), cwd=tmp_path)
        self.copy = Repository(tmp_path / "copy.git", str(self.work), runner=RealRunner())

    def git(self, *args, cwd=None):
        identity = ["-c", "user.name=a", "-c", "user.email=a@b"]
        return subprocess.run(
            ["git", *identity, *args], cwd=cwd or self.work, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, text, **files):
        for name, body in (files or {"file": text}).items():
            (self.work / name.replace("__", ".")).write_text(body)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def origin(tmp_path):
    return Origin(tmp_path)


def test_fetch_follows_the_default_branch_whatever_it_is_called(origin):
    first = origin.commit("one")
    assert origin.copy.fetch() == first
    second = origin.commit("two")
    assert origin.copy.fetch() == second


def test_the_first_push_is_accepted(origin):
    one = origin.commit("one")
    origin.copy.fetch()
    origin.copy.check_push(one, live=None)


def test_a_push_of_the_live_commit_again_is_accepted(origin):
    one = origin.commit("one")
    origin.copy.fetch()
    origin.copy.mark_deployed(one)
    origin.copy.check_push(one, live=one)


def test_an_older_push_is_refused(origin):
    one, two = origin.commit("one"), origin.commit("two")
    origin.copy.fetch()
    with pytest.raises(Refused, match="older than the live version"):
        origin.copy.check_push(one, live=two)


def test_after_going_back_a_late_push_from_in_between_is_refused(origin):
    one, two, three = (origin.commit(n) for n in ("one", "two", "three"))
    origin.copy.fetch()
    origin.copy.mark_deployed(three)
    origin.copy.mark_deployed(one)
    with pytest.raises(Refused, match="older than one deployed before"):
        origin.copy.check_push(two, live=one)
    origin.copy.check_push(three, live=one)
    four = origin.commit("four")
    origin.copy.fetch()
    origin.copy.check_push(four, live=one)


def test_a_commit_on_another_branch_is_refused(origin):
    one = origin.commit("one")
    origin.git("switch", "-q", "-c", "side")
    side = origin.commit("side")
    origin.git("switch", "-q", "trunk")
    origin.copy.fetch()
    origin.git("push", "-q", str(origin.copy.folder), "side")
    with pytest.raises(Refused, match="not on the default branch"):
        origin.copy.check_push(side, live=one)
    with pytest.raises(Refused, match="not on the default branch"):
        origin.copy.check_on_branch(side)


def test_rewritten_history_needs_one_deploy_by_hand(origin):
    origin.commit("one")
    two = origin.commit("two")
    origin.copy.fetch()
    origin.copy.mark_deployed(two)
    origin.git("reset", "-q", "--hard", "HEAD~1")
    other = origin.commit("other")
    origin.copy.fetch()
    with pytest.raises(Refused, match="rewritten"):
        origin.copy.check_push(other, live=two)
    origin.copy.check_on_branch(other)  # what a deploy by hand checks
    origin.copy.mark_deployed(other)
    later = origin.commit("later")
    origin.copy.fetch()
    origin.copy.check_push(later, live=other)


def test_a_short_commit_is_completed_and_a_made_up_one_refused(origin):
    one = origin.commit("one")
    origin.copy.fetch()
    assert origin.copy.resolve(one[:8]) == one
    for bad in ("f" * 40, "HEAD", "--all", one[:4], "refs/npd/branch"):
        with pytest.raises(Refused, match="no commit"):
            origin.copy.resolve(bad)


def test_the_archive_is_the_whole_commit_whatever_gitattributes_says(origin, tmp_path):
    one = origin.commit(
        "one", __gitattributes="secret export-ignore\nv export-subst\n", secret="s", v="$Format:%H$"
    )
    origin.copy.fetch()
    origin.copy.archive(one, tmp_path / "a.tar")
    (tmp_path / "out").mkdir()
    subprocess.run(["tar", "-xf", str(tmp_path / "a.tar"), "-C", str(tmp_path / "out")], check=True)
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [".gitattributes", "secret", "v"]
    assert (tmp_path / "out/v").read_text() == "$Format:%H$"


def test_a_repository_without_an_npd_toml_is_not_an_app(origin):
    one = origin.commit("one")
    origin.copy.fetch()
    assert origin.copy.read_file(one, "file") == "one"
    with pytest.raises(Refused, match="not an npd app"):
        origin.copy.read_file(one, "npd.toml")
