import json

import pytest

from npd.github_token import Answer, Checked, TokenRefused, check

TOKEN = "github_pat_verysecret"
DATE = {"github-authentication-token-expiration": "2028-01-02 03:30:00 UTC"}


def repos(*names):
    return json.dumps([{"full_name": n, "owner": {"login": n.split("/")[0]}} for n in names])


def github(*, listing=None, fetch=200, push=403):
    """GitHub's answers, by what is asked."""

    def answer(url, authorization):
        assert TOKEN not in url
        if "api.github.com" in url:
            return listing or Answer(200, DATE, repos("Me/garden", "me/weeds", "other/x"))
        assert url.startswith("https://github.com/Me/garden.git/info/refs?service=")
        return Answer(push if "receive-pack" in url else fetch, {}, "")

    return answer


def test_a_read_only_token_is_good_and_says_when_it_expires():
    assert check(TOKEN, "me", fetch=github()) == Checked(private=2, expires="2028-01-02")


def test_a_token_without_an_expiry_never_expires():
    listing = Answer(200, {}, repos("Me/garden"))
    assert check(TOKEN, "me", fetch=github(listing=listing)).expires == "never"


@pytest.mark.parametrize(
    "answers, says",
    [
        ({"listing": Answer(401, {}, "")}, "doesn't know"),
        ({"listing": Answer(500, {}, "")}, "answered 500"),
        ({"listing": Answer(200, DATE, repos("other/x"))}, "can't see any private"),
        ({"fetch": 403}, '"Contents" permission'),
        ({"push": 200}, "can push to Me/garden"),
        ({"push": 502}, "answered 502"),  # so it isn't known to be refused
    ],
)
def test_a_token_that_will_not_do_is_refused_with_the_reason(answers, says):
    with pytest.raises(TokenRefused, match=says) as refused:
        check(TOKEN, "me", fetch=github(**answers))
    assert TOKEN not in str(refused.value)


def test_githubs_older_kind_is_refused_without_asking_github():
    with pytest.raises(TokenRefused, match="fine-grained"):
        check("ghp_verysecret", "me", fetch=None)


def test_every_page_of_repositories_is_counted():
    pages = [repos(*[f"me/r{n}" for n in range(100)]), repos("me/last")]

    def answer(url, authorization):
        if "api.github.com" in url:
            return Answer(200, {}, pages[int(url.rpartition("=")[2]) - 1])
        return Answer(403 if "receive" in url else 200, {}, "")

    assert check(TOKEN, "me", fetch=answer).private == 101
