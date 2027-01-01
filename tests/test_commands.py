import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from npd.backup import read_status, write_status
from npd.commands import SYSTEMCTL as SYSTEMCTL_BIN
from npd.commands import install, remove, set_secret, show_secrets, status_of, update
from npd.paths import MANAGED_HEADER, Paths
from npd.runner import RecordingRunner
from npd.secrets import read_env_file, write_env_file
from npd.static import published_commit

POKEMON_TOML = """
[app]
name = "pokemon"
[service]
workdir = "server"
start = "uv run uvicorn main:app --host 127.0.0.1 --port $PORT"
port = 8151
[nginx]
path = "/pokemon/"
strip_prefix = false
[secrets]
COLLECTION_PASSWORD = "the password"
"""

STATIC_TOML = """
[app]
name = "boggle"
type = "static"
[build]
steps = []
output = "static"
[nginx]
path = "/boggle/"
"""


def make_repo(paths: Paths, name: str, toml: str, *, static: bool = False):
    """A pre-existing clone, which is what migration produces."""
    repo = paths.clone_dir(name)
    (repo / "server").mkdir(parents=True, exist_ok=True)
    (repo / "npd.toml").write_text(toml)
    if static:
        out = repo / "static"
        out.mkdir(exist_ok=True)
        (out / "index.html").write_text("hello")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"],
        cwd=repo,
        check=True,
    )
    return repo


def answer(value="hunter2"):
    return lambda name, description: value


@pytest.fixture(autouse=True)
def _fake_health_check(monkeypatch):
    """These tests exercise orchestration (config -> render -> reconcile ->
    systemctl/secrets flow), not real service liveness — that is
    test_health.py's job. RecordingRunner never actually starts a listening
    process, so without this, wait_healthy's real TCP connect would fail
    every time and either burn its full timeout (real wall-clock seconds,
    times every install/update call in this file) or make an `install(...)
    == 0` assertion fail outright once the timeout elapses. Patch it to
    succeed immediately so these tests verify orchestration, not networking."""
    monkeypatch.setattr("npd.commands.wait_healthy", lambda *a, **k: True)


def test_install_writes_unit_and_nginx(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    assert install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer()) == 0
    assert paths.systemd_unit_file("pokemon").exists()
    assert paths.nginx_snippet_file("pokemon").exists()


def test_install_honours_the_pinned_port(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    assert (
        'Environment="PORT=8151"'
        in paths.systemd_unit_file("pokemon").read_text()
    )


def test_install_writes_prompted_secrets_at_0600(tmp_path):
    import stat

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer("s3cret"))
    env_file = paths.env_file("pokemon")
    assert "COLLECTION_PASSWORD=s3cret" in env_file.read_text()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_install_links_enables_and_starts_the_unit(tmp_path):
    """A single `restart` replaces the old start/restart split: it starts a
    never-started unit exactly as well as it restarts a running one (see
    CRITICAL 1 in the final review — the old start/restart split, gated on
    first_install, is what let a retry after a partial failure register
    nothing with systemd while still reporting success)."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    runner = RecordingRunner()
    install("pokemon", paths=paths, runner=runner, prompt=answer())
    assert runner.ran("systemctl link")
    assert runner.ran("systemctl enable")
    assert runner.ran("systemctl restart")


def test_install_is_idempotent(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    before = paths.systemd_unit_file("pokemon").read_text()
    runner = RecordingRunner()
    install("pokemon", paths=paths, runner=runner, prompt=answer())
    assert paths.systemd_unit_file("pokemon").read_text() == before
    assert not runner.ran("reload nginx")


def test_a_retry_after_a_partial_failure_still_registers_and_restarts(tmp_path):
    """CRITICAL 1's regression test. apply_changes writes the unit file
    before link/enable/restart run, so a failure at any of those points
    (here, `systemctl enable` failing -- e.g. systemd refusing to enable
    over a stale unmanaged file from a missed migration step) leaves the
    unit file already in place on disk by the time the operator retries.
    Under the old code, first_install was computed from that file's
    existence, so the retry saw first_install=False, plan_app_changes found
    no diff, and link/enable/start were skipped entirely -- registering
    nothing with systemd while still printing success. Both attempts must
    actually run link/enable/restart."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)

    failing = RecordingRunner(results={"systemctl enable": 1})
    with pytest.raises(subprocess.CalledProcessError):
        install("pokemon", paths=paths, runner=failing, prompt=answer())
    assert failing.ran("systemctl link")
    assert failing.ran("systemctl enable")
    assert paths.systemd_unit_file("pokemon").exists()

    retry = RecordingRunner()
    assert install("pokemon", paths=paths, runner=retry, prompt=answer()) == 0
    assert retry.ran("systemctl link")
    assert retry.ran("systemctl enable")
    assert retry.ran("systemctl restart")


def test_install_of_a_static_app_publishes_and_writes_no_unit(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "boggle", STATIC_TOML, static=True)
    runner = RecordingRunner(stdout={"rev-parse": "abc123def4567890\n"})
    assert install("boggle", paths=paths, runner=runner, prompt=answer()) == 0
    assert (paths.static / "boggle-abc123def456").is_dir()
    assert not paths.systemd_unit_file("boggle").exists()
    assert (paths.static / "boggle" / "index.html").read_text() == "hello"


def test_status_of_a_static_app_reports_published_and_the_live_commit(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "boggle", STATIC_TOML, static=True)
    runner = RecordingRunner(stdout={"rev-parse": "abc123def4567890\n"})
    install("boggle", paths=paths, runner=runner, prompt=answer())
    # The clone has since moved on without a successful publish: the status
    # must describe what is being served, not what is checked out.
    later = RecordingRunner(stdout={"rev-parse": "fff0000000000000\n"})
    status = status_of("boggle", paths=paths, runner=later)
    assert (status.active, status.commit) == ("published", "abc123de")


def test_status_of_a_static_app_with_no_live_build_says_so(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "boggle", STATIC_TOML, static=True)
    runner = RecordingRunner(stdout={"rev-parse": "abc123def4567890\n"})
    install("boggle", paths=paths, runner=runner, prompt=answer())
    (paths.static / "boggle").unlink()
    assert status_of("boggle", paths=paths, runner=runner).active == "not published"


def test_update_republishes_a_static_app_whose_last_build_never_went_live(
    tmp_path, capsys
):
    # A previous update pulled bbbb... but its build failed, so the clone is
    # at bbbb... while aaaa... is still live. Nothing new to pull and an
    # unchanged nginx snippet must not read as "already up to date".
    paths = Paths.under(tmp_path)
    make_repo(paths, "boggle", STATIC_TOML, static=True)
    first = RecordingRunner(stdout={"rev-parse": "aaaaaaaaaaaaaaaa\n"})
    install("boggle", paths=paths, runner=first, prompt=answer())
    capsys.readouterr()
    retry = RecordingRunner(stdout={"rev-parse": "bbbbbbbbbbbbbbbb\n"})
    assert update("boggle", paths=paths, runner=retry, prompt=answer()) == 0
    assert "already up to date" not in capsys.readouterr().out
    assert published_commit("boggle", paths) == "bbbbbbbbbbbb"


def test_a_failed_build_aborts_before_writing_anything(tmp_path):
    paths = Paths.under(tmp_path)
    toml = POKEMON_TOML + '\n[build]\nsteps = ["false"]\n'
    make_repo(paths, "pokemon", toml)
    runner = RecordingRunner(results={"false": 1})
    with pytest.raises(subprocess.CalledProcessError):
        install("pokemon", paths=paths, runner=runner, prompt=answer())
    assert not paths.systemd_unit_file("pokemon").exists()


def test_build_steps_stream_to_the_terminal_instead_of_going_through_runner(
    tmp_path, monkeypatch
):
    """IMPORTANT 3: a build step (npm install, a compiler...) can run for
    minutes, and its output is for the operator to watch live, not for this
    tool to consume. Going through Runner (RealRunner sets
    capture_output=True) would swallow it, leaving silence followed by a
    bare failure message with no diagnosis. _run_build must use
    subprocess.call directly, like logs() and the journal tail, and must
    not touch Runner for the build steps themselves."""
    paths = Paths.under(tmp_path)
    toml = POKEMON_TOML + '\n[build]\nsteps = ["echo hi"]\n'
    make_repo(paths, "pokemon", toml)

    calls = []
    monkeypatch.setattr(
        "npd.commands.run_step",
        lambda argv, **kw: calls.append(argv) or 0,
    )
    runner = RecordingRunner()
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert calls == [["echo", "hi"]]
    assert not runner.ran("echo hi")


def test_a_build_step_that_times_out_fails_the_deploy_and_writes_nothing(
    tmp_path, monkeypatch, capsys
):
    """A build that never finishes (a small box thrashing out of memory)
    must end as an ordinary failed deploy: the running service untouched,
    and a message that says it was the time limit, not the step's own exit."""
    paths = Paths.under(tmp_path)
    toml = POKEMON_TOML + '\n[build]\nsteps = ["npm install"]\n'
    make_repo(paths, "pokemon", toml)

    def times_out(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr("npd.commands.run_step", times_out)
    with pytest.raises(subprocess.CalledProcessError):
        install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    assert not paths.systemd_unit_file("pokemon").exists()
    err = capsys.readouterr().err
    assert "npm install" in err
    assert "did not finish within" in err
    assert "NPD_BUILD_TIMEOUT" in err


def test_a_failing_build_step_raises_a_called_process_error(tmp_path):
    """The build no longer goes through Runner (which used to raise
    CalledProcessError itself via check=True), so _run_build must raise it
    manually on a non-zero exit for the existing failure handling to fire."""
    paths = Paths.under(tmp_path)
    toml = POKEMON_TOML + '\n[build]\nsteps = ["false"]\n'
    make_repo(paths, "pokemon", toml)
    with pytest.raises(subprocess.CalledProcessError):
        install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())


def test_a_failed_build_keeps_the_secret_so_it_need_not_be_retyped(tmp_path):
    """Secrets are collected before the build runs (so a fatal
    EnvironmentFile= is never handed to a unit that hasn't got one yet), and
    that ordering is deliberate even though it means a failed build has
    already written the env file: retyping a password after a broken build
    step is exactly the annoyance missing_secrets exists to avoid on the
    next run."""
    paths = Paths.under(tmp_path)
    toml = POKEMON_TOML + '\n[build]\nsteps = ["false"]\n'
    make_repo(paths, "pokemon", toml)
    runner = RecordingRunner(results={"false": 1})
    with pytest.raises(subprocess.CalledProcessError):
        install("pokemon", paths=paths, runner=runner, prompt=answer("s3cret"))
    assert not paths.systemd_unit_file("pokemon").exists()
    assert not paths.nginx_snippet_file("pokemon").exists()
    assert "COLLECTION_PASSWORD=s3cret" in paths.env_file("pokemon").read_text()


def test_a_route_collision_is_refused(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    other = POKEMON_TOML.replace('name = "pokemon"', 'name = "clash"').replace(
        "port = 8151", "port = 8199"
    )
    make_repo(paths, "clash", other)
    with pytest.raises(ValueError, match="/pokemon/"):
        install("clash", paths=paths, runner=RecordingRunner(), prompt=answer())


def test_update_with_no_changes_reports_up_to_date_and_does_not_restart(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    runner = RecordingRunner()
    assert update("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert not runner.ran("systemctl restart")


def test_update_with_the_same_commit_still_reports_up_to_date(tmp_path):
    """Pins CRITICAL 2's idempotence requirement: stamping NPD_COMMIT
    into the unit must not turn every update into "something changed" —
    only a genuine commit change should. Uses a real-looking, non-empty sha
    (RecordingRunner's unconfigured default is "", which is falsy and would
    trivially pass this) held fixed across both calls."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    sha = "abc123def4567890abc123def4567890abc123d"
    install(
        "pokemon",
        paths=paths,
        runner=RecordingRunner(stdout={"rev-parse": f"{sha}\n"}),
        prompt=answer(),
    )
    before = paths.systemd_unit_file("pokemon").read_text()
    assert f"NPD_COMMIT={sha}" in before

    runner = RecordingRunner(stdout={"rev-parse": f"{sha}\n"})
    assert update("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert paths.systemd_unit_file("pokemon").read_text() == before
    assert not runner.ran("systemctl restart")


class OneTimeMoveRunner(RecordingRunner):
    """Simulates a real repo more faithfully than MovingRunner (used
    elsewhere in this file): `rev-parse HEAD` returns `before` exactly once,
    then `after` forever afterwards — as a single real `git pull` would
    move HEAD from `before` to `after` and leave it there, rather than
    advancing on every single call."""

    def __init__(self, before: str, after: str):
        super().__init__()
        self._shas = [before] + [after] * 20

    def run(self, argv, *, cwd=None, env=None, check=True):
        argv = list(argv)
        if "rev-parse" in " ".join(argv):
            self.calls.append(argv)
            sha = self._shas.pop(0) if len(self._shas) > 1 else self._shas[0]
            return subprocess.CompletedProcess(argv, 0, stdout=f"{sha}\n", stderr="")
        return super().run(argv, cwd=cwd, env=env, check=check)


def test_a_failed_build_followed_by_a_clean_update_redeploys(tmp_path):
    """CRITICAL 2's regression test. A build failing after a successful
    pull must not be indistinguishable from "nothing to do": the unit on
    disk still carries the OLD commit, so a later update -- even one that
    finds nothing new to pull, because the earlier pull already happened --
    must see the stamped commit disagree with HEAD and redeploy, not print
    "already up to date" while the process keeps running the old code."""
    paths = Paths.under(tmp_path)
    repo = make_repo(paths, "pokemon", POKEMON_TOML)
    install(
        "pokemon",
        paths=paths,
        runner=RecordingRunner(stdout={"rev-parse": "sha1\n"}),
        prompt=answer(),
    )
    assert "NPD_COMMIT=sha1" in paths.systemd_unit_file("pokemon").read_text()

    # Simulate: new commits land (HEAD moves from sha1 to sha2) and the
    # build then fails.
    (repo / "npd.toml").write_text(POKEMON_TOML + '\n[build]\nsteps = ["false"]\n')
    with pytest.raises(subprocess.CalledProcessError):
        update(
            "pokemon",
            paths=paths,
            runner=OneTimeMoveRunner("sha1", "sha2"),
            prompt=answer(),
        )
    # Nothing was deployed: the unit on disk still says sha1.
    assert "NPD_COMMIT=sha1" in paths.systemd_unit_file("pokemon").read_text()

    # Fix the build and retry. pull_ff_only now finds nothing new (HEAD is
    # already sha2 and stays there) -- but the commit stamped on disk (sha1)
    # still disagrees with HEAD (sha2), so this must redeploy.
    (repo / "npd.toml").write_text(POKEMON_TOML)
    runner = RecordingRunner(stdout={"rev-parse": "sha2\n"})
    assert update("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert "NPD_COMMIT=sha2" in paths.systemd_unit_file("pokemon").read_text()
    assert runner.ran("systemctl restart")


def test_update_prompts_only_for_newly_declared_secrets(tmp_path):
    paths = Paths.under(tmp_path)
    repo = make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer("first"))

    asked = []

    def record(name, description):
        asked.append(name)
        return "second"

    (repo / "npd.toml").write_text(POKEMON_TOML + '\nNEW_SECRET = "another"\n')
    update("pokemon", paths=paths, runner=RecordingRunner(), prompt=record)
    assert asked == ["NEW_SECRET"]
    assert "COLLECTION_PASSWORD=first" in paths.env_file("pokemon").read_text()


class MovingRunner(RecordingRunner):
    """rev-parse returns a different sha each call, so pull_ff_only reports
    that new commits arrived without needing a real remote."""

    def __init__(self):
        super().__init__()
        self._n = 0

    def run(self, argv, *, cwd=None, env=None, check=True):
        argv = list(argv)
        if "rev-parse" in " ".join(argv):
            self._n += 1
            self.calls.append(argv)
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"sha{self._n}\n", stderr=""
            )
        return super().run(argv, cwd=cwd, env=env, check=check)


_COMMIT_LINE = re.compile(r'Environment="NPD_COMMIT=[^"]+"\n')


def test_new_commits_restart_and_update_the_stamped_commit(tmp_path):
    """New commits must still force a restart even when nothing in
    npd.toml changed -- the running process is executing the old code
    until it is restarted. Under the CRITICAL 2 fix the unit is no longer
    byte-identical in this case (its NPD_COMMIT stamp moves forward,
    which is exactly the mechanism that fix relies on to detect a stale
    deploy later), so this pins "unchanged except for the commit stamp"
    rather than "byte-identical", which is what this test used to assert
    before that fix existed."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    before = paths.systemd_unit_file("pokemon").read_text()

    runner = MovingRunner()
    update("pokemon", paths=paths, runner=runner, prompt=answer())
    after = paths.systemd_unit_file("pokemon").read_text()

    assert after != before
    assert _COMMIT_LINE.search(after)
    assert _COMMIT_LINE.sub("", after) == _COMMIT_LINE.sub("", before)
    assert runner.ran("systemctl restart")


def test_a_foreign_unit_is_never_clobbered(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    paths.units.mkdir(parents=True, exist_ok=True)
    paths.systemd_unit_file("pokemon").write_text("[Service]\nExecStart=/hand/written\n")
    from npd.reconcile import ForeignFile

    with pytest.raises(ForeignFile):
        install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    assert "hand/written" in paths.systemd_unit_file("pokemon").read_text()


def test_a_failed_health_check_returns_1_and_leaves_the_service_running(
    tmp_path, monkeypatch
):
    """This is the branch an operator actually hits on a bad deploy: the
    unit was linked/enabled/started but the app never came up healthy. It
    must be reported (exit 1, journal tailed) without stopping the service —
    Restart=always means systemd will keep retrying, and npd must not
    make a bad deploy worse by tearing down what's there."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    # Overrides the autouse _fake_health_check stub for this test only.
    monkeypatch.setattr("npd.commands.wait_healthy", lambda *a, **k: False)

    # The journal tail is for the operator to read right now, so it goes
    # through subprocess.call directly rather than Runner (RealRunner would
    # capture and discard it). Record its argv instead of running it for
    # real.
    calls = []
    monkeypatch.setattr(
        "npd.commands.subprocess.call", lambda argv: calls.append(argv) or 0
    )

    runner = RecordingRunner()
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 1
    assert not runner.ran("systemctl stop")
    assert len(calls) == 1
    assert "journalctl" in calls[0]
    assert "-u" in calls[0] and "pokemon" in calls[0]


def test_a_second_install_reuses_a_clone_already_renamed_to_the_app_name(tmp_path):
    """boggle's repo is boggle-solver but its [app] name is boggle: the
    first install clones into ~/apps/boggle-solver then renames it to
    ~/apps/boggle. A second install must find that clone by its remote
    instead of cloning a fresh, orphaned ~/apps/boggle-solver — npd never
    deletes a clone, so a duplicate would sit there forever."""
    from npd.gitrepo import repo_url as compute_repo_url

    paths = Paths.under(tmp_path)
    make_repo(paths, "boggle-solver", STATIC_TOML, static=True)
    url = compute_repo_url("boggle-solver")
    runner = RecordingRunner(
        stdout={"remote get-url origin": url, "rev-parse": "abc123def4567890\n"}
    )

    assert install("boggle-solver", paths=paths, runner=runner, prompt=answer()) == 0
    assert paths.clone_dir("boggle").is_dir()
    assert not paths.clone_dir("boggle-solver").exists()

    assert install("boggle-solver", paths=paths, runner=runner, prompt=answer()) == 0
    assert not runner.ran("git clone")
    assert [p.name for p in paths.apps.iterdir()] == ["boggle"]


def test_existing_clone_matches_an_https_origin_against_an_ssh_url(tmp_path):
    """IMPORTANT 6. A clone whose origin is https (e.g. left over from a
    manual migration) must still be recognised as the same repo as the ssh
    URL this tool generates -- otherwise install clones a duplicate that
    the rename guard then refuses, leaving an orphan."""
    from npd.commands import _existing_clone

    paths = Paths.under(tmp_path)
    repo = paths.clone_dir("boggle-solver")
    repo.mkdir(parents=True)
    (repo / ".git").mkdir()
    runner = RecordingRunner(
        stdout={"remote get-url origin": "https://github.com/gnatpat/boggle-solver.git\n"}
    )

    found = _existing_clone(
        "git@github.com:gnatpat/boggle-solver.git", paths=paths, runner=runner
    )
    assert found == repo


def test_existing_clone_skips_a_directory_with_no_origin_remote(tmp_path):
    """IMPORTANT 6. A git repo under ~/apps with no `origin` configured must
    not abort install for an unrelated reason -- it is simply not a match."""
    from npd.commands import _existing_clone

    paths = Paths.under(tmp_path)
    repo = paths.clone_dir("no-origin")
    repo.mkdir(parents=True)
    (repo / ".git").mkdir()
    runner = RecordingRunner(results={"no-origin remote get-url": 1})

    found = _existing_clone(
        "git@github.com:gnatpat/whatever.git", paths=paths, runner=runner
    )
    assert found is None


def test_remove_of_a_never_installed_app_reports_nothing_and_exits_nonzero(
    tmp_path, capsys
):
    """MINOR 7. A typo'd app name must be visible, not silently reported as
    "removed" with exit 0."""
    from npd.commands import remove

    paths = Paths.under(tmp_path)
    assert remove(
        "nope", paths=paths, runner=RecordingRunner(), purge=False, confirm=lambda m: True
    ) == 1
    assert "nothing to remove" in capsys.readouterr().err


def test_purge_of_a_static_app_deletes_the_published_build_output(tmp_path):
    """MINOR 7. --purge of a static app must also clean up
    /var/www/npd/<name> (the live symlink) and its versioned build
    directories -- otherwise they are left behind forever, since nothing
    else garbage-collects them."""
    from npd.commands import remove

    paths = Paths.under(tmp_path)
    make_repo(paths, "boggle", STATIC_TOML, static=True)
    runner = RecordingRunner(stdout={"rev-parse": "abc123def4567890\n"})
    install("boggle", paths=paths, runner=runner, prompt=answer())
    assert (paths.static / "boggle").is_symlink()
    assert (paths.static / "boggle-abc123def456").is_dir()

    remove("boggle", paths=paths, runner=RecordingRunner(), purge=True, confirm=lambda m: True)

    assert not (paths.static / "boggle").exists()
    assert not (paths.static / "boggle").is_symlink()
    assert not (paths.static / "boggle-abc123def456").exists()
    assert not paths.clone_dir("boggle").exists()


# --- terminal narration (previously-silent steps must be reported) --------


def test_install_narrates_writes_reloads_link_and_health_in_order(tmp_path, capsys):
    """The gap this whole change closes: on a real install, everything
    between the build finishing and the health check result used to be
    silent. Pin the exact lines and their order."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    capsys.readouterr()

    assert install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer()) == 0
    out = capsys.readouterr().out.splitlines()

    unit = str(paths.systemd_unit_file("pokemon"))
    nginx = str(paths.nginx_snippet_file("pokemon"))
    assert out == [
        "pokemon: writing config",
        f"  + {unit}",
        f"  + {nginx}",
        "pokemon: nginx -t passed, reloaded nginx",
        "pokemon: reloaded systemd",
        "pokemon: linked, enabled and restarted pokemon.service",
        "pokemon: waiting for port 8151 to accept connections …",
        "pokemon: healthy on port 8151",
    ]


def test_install_waits_by_url_when_a_health_path_is_configured(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    toml = POKEMON_TOML.replace(
        'port = 8151\n', 'port = 8151\nhealth_path = "/pokemon/"\n'
    )
    make_repo(paths, "pokemon", toml)
    capsys.readouterr()

    assert install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer()) == 0
    out = capsys.readouterr().out.splitlines()
    assert "pokemon: waiting for 127.0.0.1:8151/pokemon/ …" in out


def test_update_that_only_changes_the_unit_does_not_report_an_nginx_reload(
    tmp_path, capsys
):
    """A new commit stamps NPD_COMMIT into the unit but never touches the
    rendered nginx snippet, so nginx must never be reloaded for it -- and
    the operator must be able to see, not just infer, that it wasn't."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    capsys.readouterr()

    runner = MovingRunner()
    assert update("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    out = capsys.readouterr().out.splitlines()

    unit = str(paths.systemd_unit_file("pokemon"))
    assert out[0] == "pokemon: writing config"
    assert out[1] == f"  ~ {unit}"
    assert not any("nginx" in line for line in out)
    assert "pokemon: reloaded systemd" in out


def test_update_with_no_config_change_reports_config_unchanged(tmp_path, capsys):
    """A static app's nginx snippet carries no commit stamp, so pulling new
    code that doesn't touch [nginx] leaves nothing to write. The reader
    must be told config was left alone on purpose, not left to wonder
    whether the step silently ran or was skipped."""
    paths = Paths.under(tmp_path)
    make_repo(paths, "boggle", STATIC_TOML, static=True)
    sha1 = "abc123def4567890abc123def4567890abc123d"
    sha2 = "def4567890abc123def4567890abc123def4567"
    install(
        "boggle",
        paths=paths,
        runner=RecordingRunner(stdout={"rev-parse": f"{sha1}\n"}),
        prompt=answer(),
    )
    capsys.readouterr()

    runner = OneTimeMoveRunner(sha1, sha2)
    assert update("boggle", paths=paths, runner=runner, prompt=answer()) == 0
    out = capsys.readouterr().out.splitlines()

    assert "boggle: config unchanged" in out
    assert not any("reloaded" in line for line in out)
    assert out[-1] == "boggle: published"


def test_restart_prints_restarted_and_healthy(tmp_path, capsys, monkeypatch):
    """restart() used to print nothing at all on success."""
    from npd.commands import restart

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    capsys.readouterr()

    monkeypatch.setattr("npd.commands.wait_healthy", lambda *a, **k: True)
    assert restart("pokemon", paths=paths, runner=RecordingRunner()) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "pokemon: restarted pokemon.service",
        "pokemon: waiting for port 8151 to accept connections …",
        "pokemon: healthy on port 8151",
    ]


def test_remove_prints_the_files_it_deletes(tmp_path, capsys):
    from npd.commands import remove

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    capsys.readouterr()

    unit = str(paths.systemd_unit_file("pokemon"))
    nginx = str(paths.nginx_snippet_file("pokemon"))
    assert remove(
        "pokemon", paths=paths, runner=RecordingRunner(), purge=False, confirm=lambda m: True
    ) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "pokemon: removing config"
    assert f"  - {unit}" in out
    assert f"  - {nginx}" in out
    assert out[-1] == "pokemon: removed"
    assert out.index(f"  - {unit}") < out.index("pokemon: removed")


def test_report_changes_picks_the_heading_verb_from_the_change_set(capsys):
    """The heading must describe what the changes actually are: all
    removals (remove()'s case) is not "writing", and a mix is neither
    "writing" nor "removing" outright."""
    from npd.commands import _report_changes
    from npd.paths import NGINX_SNIPPET, SYSTEMD_UNIT
    from npd.reconcile import Change

    unit_path = Path("/etc/npd/systemd/pokemon.service")
    nginx_path = Path("/etc/nginx/npd.d/pokemon.conf")

    _report_changes("pokemon", [Change(unit_path, "before", None, SYSTEMD_UNIT)])
    assert capsys.readouterr().out.splitlines()[0] == "pokemon: removing config"

    _report_changes("pokemon", [Change(unit_path, None, "after", SYSTEMD_UNIT)])
    assert capsys.readouterr().out.splitlines()[0] == "pokemon: writing config"

    _report_changes("pokemon", [Change(unit_path, "before", "after", SYSTEMD_UNIT)])
    assert capsys.readouterr().out.splitlines()[0] == "pokemon: writing config"

    _report_changes(
        "pokemon",
        [
            Change(unit_path, "before", "after", SYSTEMD_UNIT),
            Change(nginx_path, "before", None, NGINX_SNIPPET),
        ],
    )
    assert capsys.readouterr().out.splitlines()[0] == "pokemon: updating config"


def test_a_second_non_purge_remove_reports_leftovers_and_exits_nonzero(
    tmp_path, capsys
):
    """A second `remove` after the generated config is already gone (clone
    and env file still present) must not claim success: nothing was
    removed this time, and "config unchanged" is install/update's phrase,
    not remove's."""
    from npd.commands import remove

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    assert remove(
        "pokemon", paths=paths, runner=RecordingRunner(), purge=False, confirm=lambda m: True
    ) == 0
    assert paths.clone_dir("pokemon").exists()
    capsys.readouterr()

    assert remove(
        "pokemon", paths=paths, runner=RecordingRunner(), purge=False, confirm=lambda m: True
    ) == 1
    out, err = capsys.readouterr()
    assert (
        "pokemon: nothing to remove — generated config is already gone "
        "(use --purge to also delete the clone and secrets)" in err
    )
    assert "config unchanged" not in out
    assert "removed" not in out


def test_a_second_purge_remove_still_cleans_up_the_clone_and_secrets(tmp_path):
    """--purge must still work once the generated config is already gone --
    that leftover clone/env file is exactly what --purge is for."""
    from npd.commands import remove

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    remove(
        "pokemon", paths=paths, runner=RecordingRunner(), purge=False, confirm=lambda m: True
    )
    assert paths.clone_dir("pokemon").exists()

    assert remove(
        "pokemon", paths=paths, runner=RecordingRunner(), purge=True, confirm=lambda m: True
    ) == 0
    assert not paths.clone_dir("pokemon").exists()
    assert not paths.env_file("pokemon").exists()


def test_tail_journal_passes_quiet_flag(monkeypatch):
    """journalctl's own "Hint: You are currently not seeing messages from
    other users..." preamble is noise right after a FAILED health check;
    -q suppresses it."""
    from npd.commands import _tail_journal

    calls = []
    monkeypatch.setattr(
        "npd.commands.subprocess.call", lambda argv: calls.append(argv) or 0
    )
    _tail_journal("pokemon")
    assert len(calls) == 1
    assert "-q" in calls[0]


def test_secret_set_writes_the_value_before_the_app_exists(tmp_path, capsys):
    # The point of the command: get a value onto the box BEFORE the commit
    # that declares it, so the deploy that introduces it does not fail.
    paths = Paths.under(tmp_path)
    runner = RecordingRunner()
    assert (
        set_secret(
            "crochet", "API_TOKEN", paths=paths, runner=runner, prompt=answer("t0ken")
        )
        == 0
    )
    assert read_env_file(paths.env_file("crochet")) == {"API_TOKEN": "t0ken"}
    assert paths.env_file("crochet").stat().st_mode & 0o777 == 0o600
    assert not runner.ran("systemctl restart")
    assert "next deploy" in capsys.readouterr().out


def test_secret_set_keeps_the_other_secrets(tmp_path):
    paths = Paths.under(tmp_path)
    runner = RecordingRunner()
    set_secret("crochet", "ONE", paths=paths, runner=runner, prompt=answer("1"))
    set_secret("crochet", "TWO", paths=paths, runner=runner, prompt=answer("2"))
    assert read_env_file(paths.env_file("crochet")) == {"ONE": "1", "TWO": "2"}


def test_secret_set_restarts_an_app_whose_unit_already_loads_secrets(tmp_path):
    # Rotation: pokemon declares a secret, so its unit has EnvironmentFile= and
    # a restart is what makes the new value take effect.
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    runner = RecordingRunner()
    set_secret(
        "pokemon",
        "COLLECTION_PASSWORD",
        paths=paths,
        runner=runner,
        prompt=answer("rotated"),
    )
    assert read_env_file(paths.env_file("pokemon"))["COLLECTION_PASSWORD"] == "rotated"
    assert runner.ran("systemctl restart")


def test_secret_set_rejects_a_name_the_generated_unit_controls(tmp_path):
    paths = Paths.under(tmp_path)
    for reserved in ("PORT", "PATH"):
        with pytest.raises(ValueError, match=reserved):
            set_secret(
                "crochet",
                reserved,
                paths=paths,
                runner=RecordingRunner(),
                prompt=answer(),
            )


def test_secret_set_rejects_a_name_that_is_not_an_environment_variable(tmp_path):
    paths = Paths.under(tmp_path)
    for bad in ("api-token", "1TOKEN", "API TOKEN", "API=TOKEN", ""):
        with pytest.raises(ValueError, match="environment variable"):
            set_secret(
                "crochet", bad, paths=paths, runner=RecordingRunner(), prompt=answer()
            )


def test_deploy_creates_the_data_dir_owner_only(tmp_path):
    import stat

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    data = paths.data_dir("pokemon")
    assert data.is_dir()
    assert stat.S_IMODE(data.stat().st_mode) == 0o700

    (data / "keep.db").write_text("precious")
    update("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    assert (data / "keep.db").read_text() == "precious"


def test_purge_lists_and_deletes_the_data_dir(tmp_path):
    from npd.commands import remove

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    data = paths.data_dir("pokemon")
    (data / "keep.db").write_text("precious")

    asked = []

    def decline(message):
        asked.append(message)
        return False

    remove("pokemon", paths=paths, runner=RecordingRunner(), purge=True, confirm=decline)
    assert str(data) in asked[0]
    assert data.exists()

    remove("pokemon", paths=paths, runner=RecordingRunner(), purge=True, confirm=lambda m: True)
    assert not data.exists()


BACKUP_TOML = POKEMON_TOML + """
[backup]
paths = ["$NPD_DATA_DIR"]
"""


def test_a_deploy_with_unhealthy_backups_warns_and_still_succeeds(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("NPD_ANNOTATE", raising=False)
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    assert install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer()) == 0
    out = capsys.readouterr().out
    assert "warning: pokemon: has never been backed up" in out
    assert "npd backup pokemon" in out


def test_a_deploy_without_backup_prints_no_warning(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    assert "warning" not in capsys.readouterr().out


def test_under_the_deploy_hook_the_warning_is_a_github_annotation(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("NPD_ANNOTATE", "github")
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("::warning title=npd backup::") for line in lines)


def test_list_shows_backup_age_or_dash(tmp_path):
    paths = Paths.under(tmp_path)
    now = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
    make_repo(paths, "pokemon", POKEMON_TOML)
    assert status_of("pokemon", paths=paths, runner=RecordingRunner(), now=lambda: now).backup == "-"

    (paths.clone_dir("pokemon") / "npd.toml").write_text(BACKUP_TOML)
    status = lambda: status_of("pokemon", paths=paths, runner=RecordingRunner(), now=lambda: now)  # noqa: E731
    assert status().backup == "never"
    write_status("pokemon", paths, ok=True, when=now - timedelta(hours=9), error=None)
    assert status().backup == "9h ago"

    (paths.clone_dir("pokemon") / "npd.toml").write_text('[app]\nname = "pokemon"\n')  # broken
    assert status().backup == "-"


def _backup_files(paths: Paths, name: str = "pokemon"):
    from npd.paths import BACKUP_SERVICE, BACKUP_TIMER

    return BACKUP_SERVICE.file(paths, name), BACKUP_TIMER.file(paths, name)


def test_deploy_links_and_enables_the_backup_timer(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    runner = RecordingRunner()
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    service, timer = _backup_files(paths)
    assert service.exists() and timer.exists()
    cmds = [" ".join(c) for c in runner.calls]
    assert f"sudo {SYSTEMCTL_BIN} link {service}" in cmds
    assert f"sudo {SYSTEMCTL_BIN} link {timer}" in cmds
    assert f"sudo {SYSTEMCTL_BIN} enable --now npd-backup-pokemon.timer" in cmds
    assert cmds.index(f"sudo {SYSTEMCTL_BIN} daemon-reload") < cmds.index(
        f"sudo {SYSTEMCTL_BIN} enable --now npd-backup-pokemon.timer"
    )


def test_an_app_without_backup_never_touches_a_backup_timer(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML)
    runner = RecordingRunner()
    install("pokemon", paths=paths, runner=runner, prompt=answer())
    assert not runner.ran("npd-backup")


def test_dropping_backup_disables_the_timer_and_removes_its_files(tmp_path):
    paths = Paths.under(tmp_path)
    repo = make_repo(paths, "pokemon", BACKUP_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    service, timer = _backup_files(paths)
    assert timer.exists()

    (repo / "npd.toml").write_text(POKEMON_TOML)
    seen = []

    class Watching(RecordingRunner):
        def run(self, argv, **kw):
            if "disable" in argv and "npd-backup-pokemon.timer" in argv:
                seen.append((service.exists(), timer.exists()))
            return super().run(argv, **kw)

    runner = Watching()
    assert update("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert seen == [(True, True)]
    assert runner.ran(
        f"sudo {SYSTEMCTL_BIN} disable npd-backup-pokemon.timer npd-backup-pokemon.service"
    )
    assert not service.exists() and not timer.exists()
    assert paths.systemd_unit_file("pokemon").exists()


def test_remove_disables_the_backup_timer(tmp_path):
    from npd.commands import remove

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    service, timer = _backup_files(paths)
    seen = []

    class Watching(RecordingRunner):
        def run(self, argv, **kw):
            if "disable" in argv and "npd-backup-pokemon.timer" in argv:
                seen.append(timer.exists())
            return super().run(argv, **kw)

    runner = Watching()
    assert remove("pokemon", paths=paths, runner=runner, purge=False, confirm=lambda m: True) == 0
    assert seen == [True]
    assert runner.ran(
        f"sudo {SYSTEMCTL_BIN} disable npd-backup-pokemon.timer npd-backup-pokemon.service"
    )
    assert not service.exists() and not timer.exists()


ENABLE_TIMER = f"sudo {SYSTEMCTL_BIN} enable --now npd-backup-pokemon.timer"


def test_the_backup_timer_is_enabled_after_the_app_is_restarted_and_healthy(
    tmp_path, monkeypatch
):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    runner = RecordingRunner()
    checked_at = []
    monkeypatch.setattr(
        "npd.commands.wait_healthy", lambda *a, **k: checked_at.append(len(runner.calls)) or True
    )
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    cmds = [" ".join(c) for c in runner.calls]
    assert cmds.index(f"sudo {SYSTEMCTL_BIN} restart pokemon") < cmds.index(ENABLE_TIMER)
    (calls_before_health_check,) = checked_at
    assert cmds.index(ENABLE_TIMER) >= calls_before_health_check


def test_a_backup_timer_that_cannot_be_enabled_is_a_warning_not_a_failed_deploy(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.delenv("NPD_ANNOTATE", raising=False)
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    runner = RecordingRunner(results={"enable --now npd-backup-pokemon.timer": 1})
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert runner.ran(f"sudo {SYSTEMCTL_BIN} restart pokemon")
    out = capsys.readouterr().out
    assert "pokemon: healthy on port 8151" in out
    assert "warning: pokemon: the nightly backup timer could not be enabled" in out


def test_under_the_deploy_hook_a_timer_that_cannot_be_enabled_is_an_annotation(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("NPD_ANNOTATE", "github")
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    runner = RecordingRunner(results={"enable --now npd-backup-pokemon.timer": 1})
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any(
        line.startswith("::warning title=npd backup::pokemon: the nightly backup timer")
        for line in lines
    )


def test_the_backup_timer_is_enabled_even_when_the_app_fails_its_health_check(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("npd.commands.wait_healthy", lambda *a, **k: False)
    monkeypatch.setattr("npd.commands._tail_journal", lambda name: None)
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    runner = RecordingRunner()
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 1
    assert runner.ran(ENABLE_TIMER)  # the data still needs backing up


def test_a_static_app_with_backup_enables_its_timer(tmp_path):
    paths = Paths.under(tmp_path)
    toml = STATIC_TOML + '[backup]\npaths = ["$NPD_DATA_DIR"]\n'
    make_repo(paths, "boggle", toml, static=True)
    runner = RecordingRunner(stdout={"rev-parse": "abc123def4567890\n"})
    assert install("boggle", paths=paths, runner=runner, prompt=answer()) == 0
    service, timer = _backup_files(paths, "boggle")
    assert service.exists() and timer.exists()
    cmds = [" ".join(c) for c in runner.calls]
    assert f"sudo {SYSTEMCTL_BIN} link {timer}" in cmds
    assert f"sudo {SYSTEMCTL_BIN} enable --now npd-backup-boggle.timer" in cmds


def _with_backup_env(paths: Paths) -> None:
    from npd.secrets import write_env_file

    write_env_file(
        paths.backup_env,
        {"NPD_BACKUP_REPOSITORY": "s3:https://r2.example/backups", "RESTIC_PASSWORD": "pw"},
    )


SNAPSHOTS_JSON = '[{"time": "2026-11-07T03:15:00Z", "short_id": "cccc3333", "tags": ["npd"]}]'


def test_install_hints_at_restore_when_backups_exist_and_data_is_missing(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    _with_backup_env(paths)
    runner = RecordingRunner(stdout={"snapshots --json": SNAPSHOTS_JSON})
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    out = capsys.readouterr().out
    assert "npd restore pokemon" in out
    # Only a hint: nothing was restored.
    assert not runner.ran("restic restore")


def test_install_gives_no_hint_when_the_data_is_already_there(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    _with_backup_env(paths)
    paths.data_dir("pokemon").mkdir(parents=True)
    runner = RecordingRunner(stdout={"snapshots --json": SNAPSHOTS_JSON})
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert "npd restore" not in capsys.readouterr().out
    assert not runner.ran("restic")


def test_install_gives_no_hint_when_there_are_no_backups(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    _with_backup_env(paths)
    runner = RecordingRunner(stdout={"snapshots --json": "[]"})
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert "npd restore" not in capsys.readouterr().out


def test_install_still_succeeds_when_the_backup_repository_cannot_be_read(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    _with_backup_env(paths)
    runner = RecordingRunner(results={"restic snapshots": 1})
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert "npd restore" not in capsys.readouterr().out


def test_install_gives_no_hint_and_makes_no_restic_call_without_backup_env(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", BACKUP_TOML)
    runner = RecordingRunner()
    assert install("pokemon", paths=paths, runner=runner, prompt=answer()) == 0
    assert "npd restore" not in capsys.readouterr().out
    assert not runner.ran("restic")


# --- secrets npd makes itself

LINK = "https://natpat.net/pokemon/mcp/"
GENERATED_TOML = (
    POKEMON_TOML
    + 'MCP_TOKEN = { description = "connector token", command = "openssl rand -hex 32", '
    + f'show = "{LINK}$MCP_TOKEN" }}\n'
)


class OpensslRunner(RecordingRunner):
    """Records where the secret's command ran, and what it answers."""

    def __init__(self, out="3f9a\n", *, code=0):
        super().__init__(results={"openssl": code}, stdout={"openssl": out})
        self.cwd = None

    def run(self, argv, *, cwd=None, env=None, check=True):
        if argv[0] == "openssl":
            self.cwd = cwd
        return super().run(argv, cwd=cwd, env=env, check=check)


def on_a_terminal(monkeypatch, yes=True):
    import sys

    monkeypatch.setattr(sys.stdout, "isatty", lambda: yes)


def test_install_generates_a_secret_without_prompting(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    repo = make_repo(paths, "pokemon", GENERATED_TOML)
    asked = []
    runner = OpensslRunner()
    install(
        "pokemon", paths=paths, runner=runner,
        prompt=lambda name, description: asked.append((name, description)) or "pw",
    )
    assert asked == [("COLLECTION_PASSWORD", "the password")]
    assert read_env_file(paths.env_file("pokemon"))["MCP_TOKEN"] == "3f9a"
    assert ["openssl", "rand", "-hex", "32"] in runner.calls
    assert runner.cwd == repo
    assert (
        "pokemon: generated MCP_TOKEN (npd secret show pokemon prints it)"
        in capsys.readouterr().out
    )


def test_a_generated_secret_is_shown_at_the_end_on_a_terminal(tmp_path, capsys, monkeypatch):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)
    on_a_terminal(monkeypatch)
    install("pokemon", paths=paths, runner=OpensslRunner(), prompt=answer("hunter2"))
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == f"pokemon: MCP_TOKEN: {LINK}3f9a"
    assert "hunter2" not in out


def test_a_generated_secret_is_never_printed_without_a_terminal(tmp_path, capsys, monkeypatch):
    # A deploy on push writes its output to the GitHub Actions log.
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)
    on_a_terminal(monkeypatch, False)
    install("pokemon", paths=paths, runner=OpensslRunner(), prompt=answer())
    captured = capsys.readouterr()
    assert "generated MCP_TOKEN" in captured.out
    assert "3f9a" not in captured.out + captured.err


def test_the_link_is_still_shown_after_a_failed_health_check(tmp_path, capsys, monkeypatch):
    # The value is set by then, so the next deploy would not show it.
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)
    on_a_terminal(monkeypatch)
    monkeypatch.setattr("npd.commands.wait_healthy", lambda *a, **k: False)
    monkeypatch.setattr("npd.commands._tail_journal", lambda name: None)
    assert install("pokemon", paths=paths, runner=OpensslRunner(), prompt=answer()) == 1
    assert f"{LINK}3f9a" in capsys.readouterr().out


def test_a_later_deploy_neither_regenerates_nor_shows_a_secret(tmp_path, capsys, monkeypatch):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)
    install("pokemon", paths=paths, runner=OpensslRunner(), prompt=answer())
    capsys.readouterr()
    on_a_terminal(monkeypatch)
    again = OpensslRunner("different\n")
    install("pokemon", paths=paths, runner=again, prompt=answer())
    assert not again.ran("openssl")
    assert read_env_file(paths.env_file("pokemon"))["MCP_TOKEN"] == "3f9a"
    assert LINK not in capsys.readouterr().out


def test_an_update_generates_a_newly_declared_secret_with_nobody_to_ask(tmp_path):
    paths = Paths.under(tmp_path)
    repo = make_repo(paths, "pokemon", POKEMON_TOML)
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer("first"))
    (repo / "npd.toml").write_text(GENERATED_TOML)

    def nobody(name, description):
        raise AssertionError("prompted")

    assert update("pokemon", paths=paths, runner=OpensslRunner(), prompt=nobody) == 0
    assert read_env_file(paths.env_file("pokemon")) == {
        "COLLECTION_PASSWORD": "first",
        "MCP_TOKEN": "3f9a",
    }


@pytest.mark.parametrize(
    ("out", "code", "why"),
    [
        ("leaked\n", 1, "exit 1"),
        ("\n", 0, "printed nothing"),
        ("leaked\nleaked\n", 0, "more than one line"),
    ],
)
def test_a_command_that_makes_no_usable_value_stores_and_builds_nothing(
    tmp_path, monkeypatch, out, code, why
):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML + '[build]\nsteps = ["true"]\n')
    built = []
    monkeypatch.setattr("npd.commands.run_step", lambda *a, **k: built.append(a) or 0)
    with pytest.raises(ValueError, match=f"MCP_TOKEN.*{why}") as exc:
        install(
            "pokemon", paths=paths, runner=OpensslRunner(out, code=code), prompt=answer()
        )
    # The output may be the value itself, and errors reach the CI log too.
    assert "leaked" not in str(exc.value)
    assert not paths.env_file("pokemon").exists()
    assert built == []


def test_a_command_that_is_not_installed_names_the_secret(tmp_path):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)

    class Missing(RecordingRunner):
        def run(self, argv, **kwargs):
            if argv[0] == "openssl":
                raise FileNotFoundError(2, "No such file or directory", "openssl")
            return super().run(argv, **kwargs)

    with pytest.raises(ValueError, match="MCP_TOKEN.*openssl rand -hex 32"):
        install("pokemon", paths=paths, runner=Missing(), prompt=answer())
    assert not paths.env_file("pokemon").exists()


def test_a_command_that_prints_bytes_is_refused(tmp_path):
    from npd.commands import _generate_secret
    from npd.runner import RealRunner

    with pytest.raises(ValueError, match="KEY.*not text"):
        _generate_secret("KEY", r"printf '\377\376'", tmp_path, runner=RealRunner())


def test_secret_show_prints_showable_secrets_and_hides_the_rest(tmp_path, capsys, monkeypatch):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)
    install("pokemon", paths=paths, runner=OpensslRunner(), prompt=answer("hunter2"))
    capsys.readouterr()
    # `ssh server npd secret show pokemon` has no terminal, and was asked to.
    on_a_terminal(monkeypatch, False)
    assert show_secrets("pokemon", paths=paths, runner=RecordingRunner()) == 0
    out = capsys.readouterr().out
    assert f"pokemon: MCP_TOKEN: {LINK}3f9a\n" in out
    assert "COLLECTION_PASSWORD is hidden" in out
    assert "hunter2" not in out


def test_secret_show_says_when_a_secret_has_no_value_or_an_empty_one(tmp_path, capsys):
    from npd.secrets import write_env_file

    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)
    write_env_file(paths.env_file("pokemon"), {"MCP_TOKEN": ""})
    assert show_secrets("pokemon", paths=paths, runner=RecordingRunner()) == 0
    out = capsys.readouterr().out
    assert "MCP_TOKEN is empty" in out
    assert "COLLECTION_PASSWORD has no value yet" in out
    assert LINK not in out


def test_secret_show_with_no_declared_secrets_says_so(tmp_path, capsys):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", POKEMON_TOML.partition("[secrets]")[0])
    assert show_secrets("pokemon", paths=paths, runner=RecordingRunner()) == 0
    assert "pokemon: declares no secrets" in capsys.readouterr().out


@pytest.mark.parametrize("terminal", [True, False])
def test_secret_set_shows_the_link_only_on_a_terminal(tmp_path, capsys, monkeypatch, terminal):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML)
    install("pokemon", paths=paths, runner=OpensslRunner(), prompt=answer())
    capsys.readouterr()
    on_a_terminal(monkeypatch, terminal)
    set_secret(
        "pokemon", "MCP_TOKEN", paths=paths, runner=RecordingRunner(), prompt=answer("new")
    )
    assert (f"{LINK}new" in capsys.readouterr().out) is terminal


def test_secret_set_still_works_when_the_npd_toml_is_unreadable(tmp_path, monkeypatch, capsys):
    # Setting a value must not depend on the clone: it can come before it.
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", "not toml [")
    on_a_terminal(monkeypatch)
    assert set_secret(
        "pokemon", "MCP_TOKEN", paths=paths, runner=RecordingRunner(), prompt=answer("new")
    ) == 0
    assert read_env_file(paths.env_file("pokemon")) == {"MCP_TOKEN": "new"}
    assert "new" not in capsys.readouterr().out


def test_secret_show_says_which_secret_each_link_is_for(tmp_path, capsys):
    # coach has a token per athlete: unlabelled, the two links look the same.
    from npd.secrets import write_env_file

    paths = Paths.under(tmp_path)
    second = f'MCP_TOKEN_2 = {{ description = "d", show = "{LINK}$MCP_TOKEN_2" }}\n'
    make_repo(paths, "pokemon", GENERATED_TOML + second)
    write_env_file(paths.env_file("pokemon"), {"MCP_TOKEN": "aaa", "MCP_TOKEN_2": "bbb"})
    show_secrets("pokemon", paths=paths, runner=RecordingRunner())
    out = capsys.readouterr().out
    assert f"pokemon: MCP_TOKEN: {LINK}aaa\n" in out
    assert f"pokemon: MCP_TOKEN_2: {LINK}bbb\n" in out


def test_a_shown_link_can_be_built_from_the_public_url(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("npd.settings.SITE_URL", "https://example.test")
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", GENERATED_TOML.replace(LINK, "$NPD_PUBLIC_URL/mcp/"))
    on_a_terminal(monkeypatch)
    install("pokemon", paths=paths, runner=OpensslRunner(), prompt=answer())
    link = "pokemon: MCP_TOKEN: https://example.test/pokemon/mcp/3f9a"
    assert capsys.readouterr().out.splitlines()[-1] == link
    show_secrets("pokemon", paths=paths, runner=RecordingRunner())
    assert link in capsys.readouterr().out


# --- what `npd remove` does about an app's data ---


def with_data(tmp_path, toml=BACKUP_TOML, *, backups=True, data=True):
    paths = Paths.under(tmp_path)
    make_repo(paths, "pokemon", toml)
    if backups:
        write_env_file(paths.backup_env, {
            "NPD_BACKUP_REPOSITORY": "s3:https://r2.example/backups", "RESTIC_PASSWORD": "pw"})
    install("pokemon", paths=paths, runner=RecordingRunner(), prompt=answer())
    if data:
        (paths.data_dir("pokemon") / "keep.txt").write_text("precious")
    return paths


def take_out(paths, runner=None, *, purge=False, yes=True):
    """Remove it, and return the exit code, the questions asked and the commands run."""
    runner, asked = runner or RecordingRunner(), []

    def confirm(message):
        asked.append(message)
        return yes
    code = remove("pokemon", paths=paths, runner=runner, purge=purge, confirm=confirm)
    return code, asked, [" ".join(c) for c in runner.calls]


def position(commands, fragment):
    return next(i for i, c in enumerate(commands) if fragment in c)


@pytest.mark.parametrize("purge", [False, True])
def test_remove_takes_a_last_backup_once_the_app_has_stopped(tmp_path, purge):
    paths = with_data(tmp_path)
    code, _, commands = take_out(paths, purge=purge)
    assert code == 0
    assert position(commands, "stop pokemon") < position(commands, "restic backup")


def test_remove_says_where_the_data_is_and_that_backups_have_ended(tmp_path, capsys):
    paths = with_data(tmp_path)
    capsys.readouterr()
    take_out(paths)
    out = capsys.readouterr().out
    assert "pokemon backed up" in out
    assert str(paths.data_dir("pokemon")) in out and "not backed up from now on" in out


def test_a_failed_last_backup_only_warns_when_nothing_is_deleted(tmp_path, capsys):
    paths = with_data(tmp_path)
    code, _, _ = take_out(paths, RecordingRunner(results={"restic backup": 1}))
    assert code == 0 and "last backup" in capsys.readouterr().out
    assert not paths.systemd_unit_file("pokemon").exists()


def test_purge_deletes_nothing_when_the_last_backup_fails_and_can_be_run_again(tmp_path, capsys):
    paths = with_data(tmp_path)
    code, asked, _ = take_out(paths, RecordingRunner(results={"restic backup": 1}), purge=True)
    assert code == 1 and asked == []
    assert "npd remove --purge pokemon" in capsys.readouterr().err
    assert (paths.data_dir("pokemon") / "keep.txt").exists()
    assert paths.clone_dir("pokemon").exists() and paths.env_file("pokemon").exists()

    code, asked, commands = take_out(paths, purge=True)
    assert code == 0 and len(asked) == 1 and position(commands, "restic backup")
    assert not paths.data_dir("pokemon").exists()


def test_purge_deletes_nothing_when_npd_toml_cannot_be_read(tmp_path):
    paths = with_data(tmp_path)
    (paths.clone_dir("pokemon") / "npd.toml").write_text("not toml [")
    code, asked, _ = take_out(paths, purge=True)
    assert code == 1 and asked == [] and paths.data_dir("pokemon").exists()


def test_the_question_says_what_was_backed_up_and_that_secrets_were_not(tmp_path):
    _, asked, _ = take_out(with_data(tmp_path), purge=True, yes=False)
    assert "backed up just now" in asked[0] and "secrets" in asked[0]


def test_the_question_says_when_the_data_is_not_backed_up_anywhere(tmp_path):
    for name, toml, backups in (("a", POKEMON_TOML, True), ("b", BACKUP_TOML, False)):
        paths = with_data(tmp_path / name, toml, backups=backups)
        code, asked, commands = take_out(paths, purge=True)
        assert code == 0 and "not backed up anywhere" in asked[0]
        assert not any("restic" in c for c in commands)


def test_the_question_gives_the_last_backup_when_the_clone_is_gone(tmp_path):
    paths = with_data(tmp_path)
    write_status("pokemon", paths, ok=True, when=datetime(2026, 11, 8, tzinfo=timezone.utc), error=None)
    shutil.rmtree(paths.clone_dir("pokemon"))
    code, asked, _ = take_out(paths, purge=True)
    assert code == 0 and "2026-11-08" in asked[0]


def test_an_app_that_never_made_any_data_can_be_purged(tmp_path):
    """Such as one whose first install failed: its database was never created."""
    toml = BACKUP_TOML + 'sqlite = ["$NPD_DATA_DIR/app.db"]\n'
    paths = with_data(tmp_path, toml, data=False)
    code, asked, commands = take_out(paths, purge=True)
    assert code == 0 and len(asked) == 1 and not any("restic" in c for c in commands)


def test_purge_deletes_the_backup_status_but_not_the_backups(tmp_path):
    paths = with_data(tmp_path)
    write_status("other", paths, ok=True, when=datetime.now(timezone.utc), error=None)
    _, _, commands = take_out(paths, purge=True)
    assert read_status("pokemon", paths) is None and read_status("other", paths)
    assert [f.name for f in paths.backup_state.iterdir()] == ["other.json"]
    # `forget` here is the usual thinning out that ends every backup.
    ran = [c.split()[1:3] for c in commands if c.startswith("restic")]
    assert {c[0] for c in ran} <= {"cat", "init", "snapshots", "backup", "forget"}, ran


def test_systemd_forgets_the_app_and_its_timer(tmp_path):
    """Stopped while systemd still knows them, and then any failure is cleared:
    otherwise it goes on listing units that are gone as failed."""
    _, _, commands = take_out(with_data(tmp_path))
    timer, service = "npd-backup-pokemon.timer", "npd-backup-pokemon.service"
    assert (commands.index(f"sudo {SYSTEMCTL_BIN} stop {timer} {service}")
            < commands.index(f"sudo {SYSTEMCTL_BIN} disable {timer} {service}")
            < commands.index(f"sudo {SYSTEMCTL_BIN} daemon-reload")
            < commands.index(f"sudo {SYSTEMCTL_BIN} reset-failed {timer} {service}"))
    assert commands.index(f"sudo {SYSTEMCTL_BIN} daemon-reload") < commands.index(
        f"sudo {SYSTEMCTL_BIN} reset-failed pokemon")


def test_systemd_forgets_the_timer_when_an_app_stops_declaring_backups(tmp_path):
    paths = with_data(tmp_path)
    (paths.clone_dir("pokemon") / "npd.toml").write_text(POKEMON_TOML)
    runner = RecordingRunner(stdout={"rev-parse": "abc123\n"})
    update("pokemon", paths=paths, runner=runner, prompt=answer())
    assert runner.ran("reset-failed npd-backup-pokemon.timer npd-backup-pokemon.service")


@pytest.mark.parametrize("toml, name, static", [(POKEMON_TOML, "pokemon", False), (STATIC_TOML, "boggle", True)])
def test_a_push_does_not_bring_back_a_removed_app_but_install_does(tmp_path, toml, name, static):
    """A push to GitHub runs `npd update`, and remove keeps the clone."""
    paths = Paths.under(tmp_path)
    make_repo(paths, name, toml, static=static)
    runner = RecordingRunner(stdout={"rev-parse": "abc123def4567890\n"})
    install(name, paths=paths, runner=runner, prompt=answer())
    assert update(name, paths=paths, runner=runner, prompt=answer()) == 0

    remove(name, paths=paths, runner=runner, purge=False, confirm=lambda m: True)
    after = RecordingRunner(stdout={"rev-parse": "fff123def4567890\n"})
    with pytest.raises(ValueError, match=f"npd install {name}"):
        update(name, paths=paths, runner=after, prompt=answer())
    assert after.calls == []                # not even a pull
    assert not paths.nginx_snippet_file(name).exists()

    assert install(name, paths=paths, runner=runner, prompt=answer()) == 0
    assert update(name, paths=paths, runner=runner, prompt=answer()) == 0


def test_a_push_to_a_purged_app_says_the_same(tmp_path):
    with pytest.raises(ValueError, match="npd install pokemon"):
        update("pokemon", paths=Paths.under(tmp_path), runner=RecordingRunner(), prompt=answer())
