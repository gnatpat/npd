import subprocess
from pathlib import Path

import pytest

from npd.config import ConfigError
from npd.gitrepo import github_slug
from npd.init import init
from npd.runner import RealRunner, RecordingRunner
from npd.starter import starter_files

KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nverysecret\n-----END OPENSSH PRIVATE KEY-----\n"


class GitHub(RecordingRunner):
    """gh is recorded; git really runs, in the temp folder."""

    def __init__(self, *, repo_exists=False, **kwargs):
        kwargs.setdefault("results", {})
        kwargs["results"].setdefault("repo view", 0 if repo_exists else 1)
        super().__init__(**kwargs)

    def run(self, argv, **kwargs):
        if argv[0] == "git":
            self.calls.append(list(argv))
            return RealRunner().run(argv, **kwargs)
        return super().run(argv, **kwargs)


@pytest.fixture(autouse=True)
def key_file(tmp_path, monkeypatch):
    path = tmp_path / "keys" / "npd_deploy"
    path.parent.mkdir()
    path.write_text(KEY)
    monkeypatch.setattr("npd.settings.DEPLOY_KEY_FILE", path)
    monkeypatch.setattr("npd.settings.GITHUB_USER", "someone")
    return path


@pytest.fixture
def work(tmp_path):
    path = tmp_path / "work"
    path.mkdir()
    return path


def existing_repo(work: Path, name="garden", origin: str | None = None) -> Path:
    repo = work / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    if origin:
        subprocess.run(["git", "remote", "add", "origin", origin], cwd=repo, check=True)
    return repo


def test_a_new_app_gets_a_folder_with_git_and_every_starting_file(work, capsys):
    assert init("garden", cwd=work, runner=GitHub()) == 0
    for path, text in starter_files("garden").items():
        assert (work / "garden" / path).read_text() == text
    assert (work / "garden/.git/HEAD").read_text() == "ref: refs/heads/main\n"
    assert "npd install garden" in capsys.readouterr().out


def test_a_new_app_can_be_a_static_site(work):
    init("garden", cwd=work, runner=GitHub(), static=True)
    assert (work / "garden/npd.toml").read_text() == starter_files("garden", static=True)["npd.toml"]


def test_the_github_repo_is_private_and_made_before_the_key_is_sent(work):
    runner = GitHub()
    init("garden", cwd=work, runner=runner)
    create = next(c for c in runner.calls if c[:3] == ["gh", "repo", "create"])
    assert "someone/garden" in create and "--private" in create
    secret = ["gh", "secret", "set", "NPD_DEPLOY_KEY", "-R", "someone/garden"]
    assert runner.calls.index(create) < runner.calls.index(secret)


def test_the_key_goes_to_gh_on_stdin_and_is_never_printed(work, capsys):
    runner = GitHub()
    init("garden", cwd=work, runner=runner)
    assert KEY in runner.inputs
    assert "verysecret" not in str(runner.calls)
    captured = capsys.readouterr()
    assert "verysecret" not in captured.out + captured.err


def test_nothing_is_committed_or_pushed(work):
    # A push would deploy an app that does not exist yet.
    runner = GitHub()
    init("garden", cwd=work, runner=runner)
    log = subprocess.run(["git", "log"], cwd=work / "garden", capture_output=True, text=True)
    assert "does not have any commits yet" in log.stderr
    assert not any("push" in word for call in runner.calls for word in call if "/" not in word)


def test_without_github_gh_is_never_run_and_no_key_is_needed(work, key_file, capsys):
    key_file.unlink()
    runner = GitHub()
    assert init("garden", cwd=work, runner=runner, github=False) == 0
    assert not any(c[0] == "gh" for c in runner.calls)
    assert (work / "garden/npd.toml").exists()
    assert "run `npd init` in it" in capsys.readouterr().out


def test_a_missing_gh_is_reported_before_anything_is_made(work):
    class NoGh(GitHub):
        def run(self, argv, **kwargs):
            if argv[0] == "gh":
                raise FileNotFoundError(2, "No such file or directory", "gh")
            return super().run(argv, **kwargs)

    with pytest.raises(ValueError, match="gh.*not installed.*--no-github"):
        init("garden", cwd=work, runner=NoGh())
    assert list(work.iterdir()) == []


@pytest.mark.parametrize(
    ("runner", "why"),
    [
        (GitHub(results={"auth status": 1}), "gh auth login"),
        (GitHub(repo_exists=True), "someone/garden already exists on GitHub"),
    ],
)
def test_a_github_problem_is_reported_before_anything_is_made(work, runner, why):
    with pytest.raises(ValueError, match=why):
        init("garden", cwd=work, runner=runner)
    assert list(work.iterdir()) == []


def test_a_missing_key_file_is_reported_before_anything_is_made(work, key_file):
    key_file.unlink()
    with pytest.raises(ValueError, match="npd_deploy.*NPD_DEPLOY_KEY_FILE"):
        init("garden", cwd=work, runner=GitHub())
    assert list(work.iterdir()) == []


def test_a_folder_that_exists_is_left_alone(work):
    (work / "garden").mkdir()
    with pytest.raises(ValueError, match="already exists"):
        init("garden", cwd=work, runner=GitHub())
    assert list((work / "garden").iterdir()) == []


@pytest.mark.parametrize("name", ["a/b", "..", "", "my app", "setup"])
def test_a_name_npd_could_not_deploy_is_refused(work, name):
    runner = GitHub()
    with pytest.raises((ValueError, ConfigError)):
        init(name, cwd=work, runner=runner)
    assert list(work.iterdir()) == []
    assert not runner.ran("repo create")


def test_no_name_outside_a_git_repository_does_nothing(work):
    # Run in a home folder by accident, it would turn all of it into an app.
    runner = GitHub()
    with pytest.raises(ValueError, match="not the top of a git repository"):
        init(None, cwd=work, runner=runner)
    assert list(work.iterdir()) == []
    assert runner.calls == []


def test_an_existing_repo_gets_only_what_it_is_missing(work, capsys):
    repo = existing_repo(work, "plot", origin="git@github.com:Someone/my-plot.git")
    toml = starter_files("allotment")["npd.toml"]
    (repo / "npd.toml").write_text(toml)
    (repo / "CLAUDE.md").write_text("mine")
    runner = GitHub()
    init(None, cwd=repo, runner=runner)
    assert (repo / "npd.toml").read_text() == toml
    assert (repo / "CLAUDE.md").read_text() == "mine"
    # The name npd.toml gives, not the folder's.
    assert "app: allotment\n" in (repo / ".github/workflows/deploy.yml").read_text()
    assert not runner.ran("repo create")
    assert runner.ran("secret set NPD_DEPLOY_KEY -R Someone/my-plot")
    out = capsys.readouterr().out
    assert "kept your CLAUDE.md, npd.toml" in out
    assert "npd install my-plot" in out


def test_an_existing_repo_not_on_github_yet_gets_a_repo(work):
    repo = existing_repo(work)
    runner = GitHub()
    init(None, cwd=repo, runner=runner)
    assert runner.ran("gh repo create someone/garden --private")


def test_an_existing_repo_hosted_elsewhere_is_refused_unchanged(work):
    repo = existing_repo(work, origin="git@gitlab.com:someone/garden.git")
    with pytest.raises(ValueError, match="not on GitHub.*--no-github"):
        init(None, cwd=repo, runner=GitHub())
    assert [p.name for p in repo.iterdir()] == [".git"]


def test_someone_elses_repo_is_installed_by_its_full_address(work, capsys):
    repo = existing_repo(work, origin="https://github.com/other/garden")
    init(None, cwd=repo, runner=GitHub())
    assert "npd install git@github.com:other/garden.git" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("git@github.com:a/b.git", "a/b"),
        ("https://github.com/a/b", "a/b"),
        ("ssh://git@github.com/a/b.git", "a/b"),
        ("https://github.com/a/b.js/", "a/b.js"),
        ("git@gitlab.com:a/b.git", None),
        ("https://notgithub.com/a/b", None),
        ("/srv/git/b.git", None),
    ],
)
def test_github_slug(url, slug):
    assert github_slug(url) == slug


@pytest.mark.parametrize("setting", ["GITHUB_USER", "SERVER", "HOST_KEY"])
def test_a_missing_setting_is_reported_before_anything_is_made(work, monkeypatch, setting):
    monkeypatch.setattr(f"npd.settings.{setting}", None)
    with pytest.raises(ValueError, match=setting.lower()):
        init("garden", cwd=work, runner=GitHub())
    assert list(work.iterdir()) == []
