"""The repositories apps come from: whether an address is allowed, npd's own copy
of each, and whether a commit may be deployed.

A copy is a bare repository that nothing from it ever runs in. It keeps two refs:
the default branch as last fetched, and the newest commit a deploy has put live."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from npd.runner import Runner

BRANCH = "refs/npd/branch"
NEWEST = "refs/npd/newest"

_PART = r"[A-Za-z0-9_][A-Za-z0-9._-]*"
_ADDRESS = re.compile(rf"([A-Za-z0-9][A-Za-z0-9.-]*)/({_PART})/({_PART})")
FULL_COMMIT = re.compile(r"[0-9a-f]{40}")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")


class Refused(ValueError):
    """This may not be deployed. The message says why, and what to do."""


@dataclass(frozen=True)
class Address:
    """host/owner/name, in lowercase: hosts ignore case, and so does GitHub."""

    host: str
    owner: str
    name: str

    def __str__(self) -> str:
        return f"{self.host}/{self.owner}/{self.name}"

    @property
    def url(self) -> str:
        return f"https://{self}.git"


def parse_address(text: str, allowed: Iterable[str]) -> Address:
    """The repository at this address, if it is one npd may fetch from. Compared
    part by part: as text, github.com/me would also allow github.com/me-evil."""
    match = _ADDRESS.fullmatch(text)
    if not match:
        raise Refused(f"{text!r} is not a repository's address; it looks like github.com/me/garden")
    host, owner, name = (part.lower() for part in match.groups())
    address = Address(host, owner, name.removesuffix(".git"))
    if not address.name or [host, owner] not in [a.lower().split("/") for a in allowed]:
        raise Refused(
            f"{text} is not in allowed_repos in npd's settings on the server, which has "
            + (", ".join(allowed) or "nothing")
        )
    return address


class Repository:
    """npd's copy of one repository."""

    def __init__(self, folder: Path, url: str, *, runner: Runner):
        self.folder = folder
        self.url = url
        self._runner = runner

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return self._runner.run(["git", "-C", str(self.folder), *args], check=check)

    def fetch(self) -> str:
        """Get the default branch, whatever it is called, and return its commit."""
        if not (self.folder / "HEAD").exists():
            self.folder.mkdir(parents=True, exist_ok=True)
            self._git("init", "-q", "--bare")
            # Over the repository's own .gitattributes, which could otherwise leave
            # files out of a release or change them.
            (self.folder / "info").mkdir(exist_ok=True)
            (self.folder / "info/attributes").write_text("* -export-ignore -export-subst\n")
        self._git("fetch", "-q", "--no-tags", "--end-of-options", self.url, f"+HEAD:{BRANCH}")
        return self._git("rev-parse", BRANCH).stdout.strip()

    def resolve(self, commit: str) -> str:
        """The whole of a commit's id, from at least 7 characters of it."""
        if _COMMIT.fullmatch(commit):
            found = self._git(
                "rev-parse", "-q", "--verify", "--end-of-options", f"{commit}^{{commit}}", check=False
            )
            if found.returncode == 0:
                return found.stdout.strip()
        raise Refused(
            f"{self.url} has no commit {commit!r} on its default branch; push it there first"
        )

    def _has(self, ref: str) -> bool:
        return (
            self._git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False).returncode == 0
        )

    def _contains(self, newer: str, older: str) -> bool:
        """Whether `older` is `newer` or one of the commits it was built on."""
        result = self._git("merge-base", "--is-ancestor", older, newer, check=False)
        return result.returncode == 0

    def check_on_branch(self, commit: str) -> None:
        if not self._contains(BRANCH, commit):
            raise Refused(
                f"{commit[:12]} is not on the default branch of {self.url}, and only that is deployed"
            )

    def check_push(self, commit: str, *, live: str | None) -> None:
        """A push may only move forward: GitHub can deliver two out of order, and
        an old job can be run again."""
        self.check_on_branch(commit)
        for what, known in (("the live version", live), ("one deployed before", NEWEST)):
            if known is None or (known == NEWEST and not self._has(NEWEST)):
                continue
            if self._has(known):
                if self._contains(commit, known):
                    continue
                if self._contains(known, commit):
                    raise Refused(
                        f"{commit[:12]} is older than {what}, so this push was not deployed; "
                        "to go back to it, run `npd deploy <app> <commit>` yourself"
                    )
            raise Refused(
                f"the history of {self.url} has been rewritten, and {what} is no longer in it, "
                "so npd can't tell which is newer; run `npd deploy <app>` yourself once"
            )

    def mark_deployed(self, commit: str) -> None:
        """Remember the newest commit deployed, which going back does not change. A
        mark that is no longer on the branch means its history was rewritten."""
        if (
            not self._has(NEWEST)
            or self._contains(commit, NEWEST)
            or not self._contains(BRANCH, NEWEST)
        ):
            self._git("update-ref", NEWEST, commit)

    def read_file(self, commit: str, path: str) -> str:
        found = self._git("show", "--end-of-options", f"{commit}:{path}", check=False)
        if found.returncode != 0:
            raise Refused(f"{self.url} has no {path} at {commit[:12]}, so it is not an npd app")
        return found.stdout

    def archive(self, commit: str, to: Path) -> None:
        self._git("archive", "--format=tar", "-o", str(to), commit)

    def log(self, old: str, new: str) -> list[str]:
        """The commits in `new` that are not in `old`, newest first, one line each."""
        result = self._git("log", "--format=%h %s", f"{old}..{new}", check=False)
        return result.stdout.splitlines() if result.returncode == 0 else []


def address_of_url(url: str) -> str | None:
    """host/owner/name from a git remote's URL, or None if it has no such form."""
    match = re.fullmatch(
        rf"(?:https?://(?:[^@/]+@)?|ssh://(?:[^@/]+@)?|[^@/:]+@)([^/:]+)[:/]({_PART}/{_PART}?)/?", url
    )
    return f"{match.group(1)}/{match.group(2).removesuffix('.git')}" if match else None
