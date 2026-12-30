"""`npd init`: start an app from npd's own files, and set up its GitHub repo.

Runs on a laptop, not the server. Everything that can go wrong is checked before
anything is created, and it stops short of committing or pushing: a push deploys,
and there is no app yet.
"""

from pathlib import Path

from npd import settings
from npd.config import parse_config
from npd.gitrepo import github_slug
from npd.paths import app_name_error
from npd.runner import Runner
from npd.starter import starter_files


def _check_github(runner: Runner) -> None:
    try:
        status = runner.run(["gh", "auth", "status"], check=False)
    except FileNotFoundError:
        raise ValueError(
            "gh, GitHub's command line tool, is not installed; install it, or pass "
            "--no-github to make only the files"
        ) from None
    if status.returncode != 0:
        raise ValueError(
            "gh is not logged in to GitHub; run `gh auth login`, or pass --no-github to "
            "make only the files"
        )
    if not settings.DEPLOY_KEY_FILE.is_file():
        raise ValueError(
            f"there is no deploy key at {settings.DEPLOY_KEY_FILE}; make one (see \"Deploy "
            "on push\" in npd's README), point NPD_DEPLOY_KEY_FILE at it, or pass --no-github"
        )


def _origin_slug(repo: Path, *, runner: Runner) -> str | None:
    """The repo's owner/name on GitHub, or None if it has no origin yet."""
    result = runner.run(["git", "-C", str(repo), "remote", "get-url", "origin"], check=False)
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    slug = github_slug(url)
    if slug is None:
        raise ValueError(
            f"origin is {url}, which is not on GitHub, so there is nowhere to put the "
            "deploy key; pass --no-github to make only the files"
        )
    return slug


def init(
    name: str | None, *, cwd: Path, runner: Runner, static: bool = False, github: bool = True
) -> int:
    new = name is not None
    if new:
        error = app_name_error(name)
        if error:
            raise ValueError(error)
        repo = cwd / name
        if repo.exists():
            raise ValueError(
                f"{repo} already exists; run `npd init` inside it to add what is missing"
            )
    else:
        repo = cwd
        if not (repo / ".git").exists():
            raise ValueError(
                f"{repo} is not the top of a git repository; give a name, as in "
                "`npd init garden`, to start a new app in a folder of its own"
            )
        toml = repo / "npd.toml"
        name = parse_config(toml.read_text(), repo_name=repo.name).name if toml.exists() else repo.name

    files = starter_files(name, static=static)
    # Refuses, before anything is made, a name npd would refuse to deploy.
    parse_config(files["npd.toml"], repo_name=name)

    slug = None
    if github:
        _check_github(runner)
        slug = None if new else _origin_slug(repo, runner=runner)
    create = github and slug is None
    if create:
        slug = f"{settings.required('GITHUB_USER')}/{repo.name}"
        if runner.run(["gh", "repo", "view", slug], check=False).returncode == 0:
            raise ValueError(
                f"{slug} already exists on GitHub; clone it and run `npd init` inside it, "
                "or choose another name"
            )

    if new:
        repo.mkdir()
        runner.run(["git", "init", "-q", str(repo)])
        # Not `init -b main`, which git before 2.28 does not have.
        runner.run(["git", "-C", str(repo), "symbolic-ref", "HEAD", "refs/heads/main"])
    missing = [path for path in files if not (repo / path).exists()]
    for path in missing:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(files[path])
    if missing:
        print(f"{name}: wrote {', '.join(sorted(missing))} in {repo}", flush=True)
    kept = sorted(set(files) - set(missing))
    if kept:
        print(f"{name}: kept your {', '.join(kept)}", flush=True)

    if slug is None:
        print(f"{name}: no GitHub repo was set up; run `npd init` in it to do that later")
        return 0
    if create:
        runner.run(
            ["gh", "repo", "create", slug, "--private", "--source", str(repo), "--remote", "origin"]
        )
        print(f"{name}: made the private GitHub repo {slug}", flush=True)
    # On stdin: an argument would show in the process list, and in any error.
    runner.run(
        ["gh", "secret", "set", "NPD_DEPLOY_KEY", "-R", slug],
        input=settings.DEPLOY_KEY_FILE.read_text(),
    )
    print(f"{name}: gave {slug} the deploy key", flush=True)

    owner, repo_name = slug.split("/")
    mine = owner.lower() == (settings.GITHUB_USER or "").lower()  # GitHub ignores case
    source = repo_name if mine else f"git@github.com:{slug}.git"
    print(
        "next: build the app, commit and push it, then install it on the server:\n"
        f"  ssh -t {settings.required('SERVER')} npd install {source}"
    )
    return 0
