"""Checks the token a server will read private repositories with, before it goes there."""

import base64
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from typing import Callable

# GitHub's form with everything filled in but the repositories and the expiry date.
# Only its website can make a token.
NEW_TOKEN_URL = (
    "https://github.com/settings/personal-access-tokens/new?name=npd-server"
    "&description=Lets+the+server+download+private+apps&contents=read"
)


class TokenRefused(ValueError):
    """Never quotes the token."""


@dataclass(frozen=True)
class Answer:
    status: int
    headers: dict[str, str]  # with names in lowercase
    body: str


@dataclass(frozen=True)
class Checked:
    private: int  # how many private repositories it can read
    expires: str  # a date, or "never"


def fetch(url: str, authorization: str) -> Answer:
    request = urllib.request.Request(
        url, headers={"Authorization": authorization, "User-Agent": "npd"}
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return Answer(response.status, _lower(response.headers), response.read().decode(errors="replace"))
    except urllib.error.HTTPError as error:
        return Answer(error.code, _lower(error.headers), "")


def _lower(headers) -> dict[str, str]:
    return {name.lower(): value for name, value in headers.items()}


def check(token: str, owner: str, *, fetch: Callable[[str, str], Answer] = fetch) -> Checked:
    """What the token can read, or TokenRefused. Changes nothing on GitHub: it asks
    what a fetch and a push would ask first, and stops there."""
    if not token.startswith("github_pat_"):
        raise TokenRefused(
            "that is not a fine-grained token, which starts with github_pat_; GitHub's older "
            "kind can't be limited to reading"
        )
    private: list[str] = []
    expires = "never"
    for page in range(1, 100):
        answer = fetch(
            f"https://api.github.com/user/repos?visibility=private&per_page=100&page={page}",
            f"Bearer {token}",
        )
        if answer.status == 401:
            raise TokenRefused("GitHub doesn't know that token; copy it again, or make a new one")
        if answer.status != 200:
            raise TokenRefused(f"GitHub answered {answer.status} when asked about the token; try again")
        # Like "2028-01-02 03:30:00 UTC".
        found = answer.headers.get("github-authentication-token-expiration", "")[:10]
        try:
            expires = date.fromisoformat(found).isoformat()
        except ValueError:
            pass
        repositories = json.loads(answer.body)
        private += [
            r["full_name"] for r in repositories if r["owner"]["login"].lower() == owner.lower()
        ]
        if len(repositories) < 100:
            break
    if not private:
        raise TokenRefused(
            f"the token can't see any private repository of {owner}; on GitHub, choose "
            '"All repositories" for it, or the ones you deploy'
        )

    basic = "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
    service = f"https://github.com/{private[0]}.git/info/refs?service="
    if fetch(service + "git-upload-pack", basic).status != 200:
        raise TokenRefused(
            f"the token can see {private[0]} but not download it; on GitHub, give it "
            'the "Contents" permission, as read-only'
        )
    status = fetch(service + "git-receive-pack", basic).status
    if status == 200:
        raise TokenRefused(
            f'the token can push to {private[0]}; on GitHub, change "Contents" to read-only, so '
            "that someone who breaks into the server can't change your code"
        )
    if status not in (401, 403, 404):
        raise TokenRefused(f"GitHub answered {status} when asked if the token can push; try again")
    return Checked(len(private), expires)
