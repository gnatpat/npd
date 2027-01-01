import re
from pathlib import Path

import npd
from npd import systemd
from npd.runner import RecordingRunner


def test_only_one_module_runs_systemctl_or_journalctl():
    """What npd asks of systemd can then be read, or changed, in one place."""
    command = re.compile(r"""\[\s*(?:["']sudo["'],\s*)?(?:settings\.)?(?:SYSTEMCTL\b|["'](?:systemctl|journalctl)["'])""")
    modules = {
        path.name
        for path in Path(npd.__file__).parent.glob("*.py")
        if command.search(path.read_text())
    }
    assert modules == {"systemd.py"}


def test_an_app_systemd_says_nothing_about_has_an_unknown_state():
    assert systemd.state("pokemon", runner=RecordingRunner()) == "unknown"


def test_the_state_of_a_stopped_app_is_reported_although_systemctl_fails():
    runner = RecordingRunner(results={"is-active": 3}, stdout={"is-active": "inactive\n"})
    assert systemd.state("pokemon", runner=runner) == "inactive"
