import subprocess

import pytest

from npd import systemd


class Answers:
    """Each is-active call gets the next of these; the last one is repeated."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def run(self, argv, **kwargs):
        text = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return subprocess.CompletedProcess(argv, 0 if text == "active\n" else 1, stdout=text, stderr="")


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(systemd.time, "sleep", lambda seconds: None)


def test_systemd_is_asked_again_if_it_does_not_answer():
    """It is away for a moment when Ubuntu updates it, and prints nothing. That
    once had npd go back from a good release."""
    assert systemd.state("npd-app@garden.service", runner=Answers("", "", "active\n")) == "active"


def test_an_app_that_is_not_running_is_an_answer():
    assert systemd.state("npd-app@garden.service", runner=Answers("failed\n", "active\n")) == "failed"


def test_it_gives_up_on_a_systemd_that_never_answers():
    assert systemd.state("npd-app@garden.service", runner=Answers("")) == "unknown"
