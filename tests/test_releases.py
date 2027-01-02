import os

import pytest

from tests.fake import FakeServer, Killed
from npd import releases, render
from npd.config import parse_config
from npd.releases import DeployFailed

TOML = """
[app]
name = "garden"
[build]
steps = ["cp message built"]
[service]
start = "run"
[nginx]
path = "/garden/"
"""
STATIC = '[app]\nname = "garden"\ntype = "static"\n[build]\noutput = "out"\n[nginx]\npath = "/garden/"\n'


@pytest.fixture
def fake(tmp_path, monkeypatch):
    fake = FakeServer(tmp_path, monkeypatch)
    fake.run(["sudo", "-n", "/usr/local/sbin/npd-root", "start", "npd-user@garden.service"])
    return fake


def make(fake, files=None, toml=TOML, generate=()):
    """Build a release of a new commit, ready to switch to."""
    commit = fake.commit("garden", {"npd.toml": toml, "message": "hello", **(files or {})})

    def archive(to):
        fake.run(["git", "-C", str(fake.origins / "garden"), "archive", "-o", str(to), commit])

    release, secrets = releases.build("garden", commit, toml, archive, list(generate), fake.server)
    config = parse_config(toml, repo_name="garden")
    values = render.settings_values(
        config, port=None if config.is_static else 8200, commit=commit,
        data_dir=fake.paths.data_dir("garden"), site="https://example.com",
    )  # fmt: skip
    return releases.finish(release, values), secrets


def live(fake):
    return releases.live("garden", fake.server)


def folders(fake):
    return sorted(p.name for p in fake.paths.releases("garden").iterdir())


def test_a_build_runs_in_its_own_folder_and_leaves_only_the_release(fake):
    release, _ = make(fake)
    assert sorted(p.name for p in release.folder.iterdir()) == ["code", "npd.toml", "settings", "start"]
    assert (release.code / "built").read_text() == "hello"
    assert not fake.paths.building("garden").exists()
    assert live(fake) is None


def test_a_switch_makes_a_release_live_and_serves_it(fake):
    release, _ = make(fake)
    assert releases.switch(release, fake.server)
    assert live(fake) == release
    assert fake.running == {"garden": release.id}
    assert "proxy_pass http://127.0.0.1:8200/;" in fake.served["garden"]
    assert "npd-app@garden.service" in fake.enabled
    assert not fake.paths.unfinished("garden").exists()


def test_a_failed_build_leaves_the_live_version_and_no_folder(fake):
    first, _ = make(fake)
    releases.switch(first, fake.server)
    before = len(fake.requests)
    with pytest.raises(DeployFailed, match="build failed"):
        make(fake, toml=TOML.replace("cp message built", "cp nothing built"))
    assert "build step failed: cp nothing built" in fake.build.stdout
    assert live(fake) == first
    assert folders(fake) == [first.id]
    assert [r for r in fake.requests[before:] if "app@" in r] == []


def test_a_release_that_does_not_answer_is_replaced_by_the_previous_one(fake):
    first, _ = make(fake)
    releases.switch(first, fake.server)
    second, _ = make(fake, {"broken": "yes"}, TOML.replace("/garden/", "/other/"))
    assert not releases.switch(second, fake.server)
    assert live(fake) == first
    assert fake.running == {"garden": first.id}
    assert "location /garden/" in fake.served["garden"]
    assert folders(fake) == [first.id]
    assert not fake.paths.unfinished("garden").exists()


def test_a_first_release_that_does_not_answer_is_left_running(fake):
    release, _ = make(fake, {"broken": "yes"})
    assert not releases.switch(release, fake.server)
    assert live(fake) == release
    assert fake.running == {"garden": release.id}


def test_config_that_nginx_refuses_is_put_back_and_nothing_restarts(fake):
    first, _ = make(fake)
    releases.switch(first, fake.server)
    served = dict(fake.served)
    fake.nginx_problem = lambda files: "bad" if "/other/" in files["garden"] else None
    second, _ = make(fake, toml=TOML.replace("/garden/", "/other/"))
    before = len(fake.requests)
    with pytest.raises(DeployFailed, match="nginx refused.*\nbad"):
        releases.switch(second, fake.server)
    assert fake.requests[before:] == ["nginx-test"]
    assert fake._nginx_files() == served
    assert live(fake) == first
    assert not fake.paths.unfinished("garden").exists()


def test_an_nginx_file_someone_else_wrote_is_left_alone(fake):
    fake.paths.nginx_file("garden").write_text("# mine\n")
    release, _ = make(fake)
    with pytest.raises(DeployFailed, match="not made by npd"):
        releases.switch(release, fake.server)
    assert fake.paths.nginx_file("garden").read_text() == "# mine\n"


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("again", [0, 1, 2, 3])
@pytest.mark.parametrize("step", range(1, 8))
def test_npd_can_stop_at_any_step_of_a_switch_and_of_settling_it(fake, step, again, broken):
    """Ends with one healthy release live, running and served, and no marker."""
    first, _ = make(fake)
    releases.switch(first, fake.server)
    second, _ = make(
        fake, {"broken": "yes" if broken else None}, TOML.replace("/garden/", "/other/")
    )
    for at, action in ((step, lambda: releases.switch(second, fake.server)),
                       (again, lambda: releases.settle("garden", fake.server))):  # fmt: skip
        fake.kill_at = len(fake.requests) + at if at else None
        try:
            action()
        except Killed:
            pass
    fake.kill_at = None
    releases.settle("garden", fake.server)

    now = live(fake)
    assert now.complete
    assert not (now.code / "broken").exists()
    assert fake.running == {"garden": now.id}
    path = "/other/" if now.id == second.id else "/garden/"
    assert f"location {path}" in fake.served["garden"]
    assert fake._nginx_files() == fake.served
    assert not fake.paths.unfinished("garden").exists()


def test_an_old_process_that_still_answers_does_not_pass_for_the_new_release(fake):
    first, _ = make(fake)
    releases.switch(first, fake.server)
    second, _ = make(fake, {"broken": "yes"})
    # Stopped after `current` moved and before the restart: the first still answers.
    fake.paths.unfinished("garden").write_text(first.id)
    releases._point(fake.paths.current("garden"), f"releases/{second.id}")
    releases.settle("garden", fake.server)
    assert live(fake) == first
    assert fake.running == {"garden": first.id}


def test_a_first_deploy_stopped_before_it_was_live_leaves_nothing_served(fake):
    release, _ = make(fake)
    fake.kill_at = len(fake.requests) + 1
    with pytest.raises(Killed):
        releases.switch(release, fake.server)
    fake.kill_at = None
    releases.settle("garden", fake.server)
    assert live(fake) is None
    assert fake.served == {}
    assert not fake.paths.unfinished("garden").exists()


def test_what_a_stopped_build_left_is_built_again(fake):
    release, _ = make(fake)
    (release.folder / "settings").unlink()
    (release.code / "half").write_text("x")
    commit = release.config and fake.git("garden", "rev-parse", "HEAD")
    again, _ = releases.build(
        "garden", commit, TOML,
        lambda to: fake.run(["git", "-C", str(fake.origins / "garden"), "archive", "-o", str(to), commit]),
        [], fake.server,
    )  # fmt: skip
    assert not (again.code / "half").exists()
    assert (again.code / "built").exists()


def test_a_release_that_is_already_built_is_not_built_again(fake):
    release, _ = make(fake)
    builds = fake.requests.count("start npd-build@garden.service")
    releases.build("garden", release.commit, TOML, None, [], fake.server)
    assert fake.requests.count("start npd-build@garden.service") == builds


@pytest.mark.parametrize("target", ["/etc", "../../..", ".."])
def test_a_folder_that_is_a_link_out_of_the_code_is_refused(fake, target):
    with pytest.raises(DeployFailed, match="build.output .*outside"):
        make(fake, {"out": f"-> {target}"}, STATIC)
    toml = TOML.replace('start = "run"', 'start = "run"\nworkdir = "out"')
    with pytest.raises(DeployFailed, match="service.workdir .*outside"):
        make(fake, {"out": f"-> {target}"}, toml)
    assert folders(fake) == []


def test_a_link_to_another_folder_of_the_code_is_fine(fake):
    release, _ = make(fake, {"out": "-> real", "real/index.html": "hi"}, STATIC)
    assert releases.switch(release, fake.server)
    assert "alias" in fake.served["garden"]


def test_a_static_output_that_the_build_did_not_make_is_refused(fake):
    with pytest.raises(DeployFailed, match="not a folder after the build"):
        make(fake, toml=STATIC)


def test_a_service_that_becomes_static_is_stopped(fake):
    first, _ = make(fake)
    releases.switch(first, fake.server)
    second, _ = make(fake, {"out/index.html": "hi"}, STATIC)
    assert releases.switch(second, fake.server)
    assert fake.running == {}
    assert "npd-app@garden.service" not in fake.enabled


def test_deleting_a_release_does_not_follow_its_links(fake, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    (tmp_path / "file").write_text("kept")
    release, _ = make(fake, {"a": f"-> {outside}", "b": f"-> {tmp_path / 'file'}"})
    (release.code / "locked").mkdir()
    (release.code / "locked/x").write_text("x")
    (release.code / "locked").chmod(0o500)
    releases.delete(release, fake.server)
    assert folders(fake) == []
    assert (tmp_path / "file").read_text() == "kept"
    assert outside.stat().st_mode & 0o777 == 0o500


SECRET = TOML + '[secrets]\nTOKEN = { description = "t", command = "%s" }\n'


def test_a_build_makes_secrets_and_leaves_no_copy(fake):
    release, secrets = make(fake, toml=SECRET % "echo s3cret", generate=["TOKEN"])
    assert secrets == {"TOKEN": "s3cret"}
    assert "s3cret" not in fake.build.stdout
    for folder, _, names in os.walk(release.folder):
        assert ".npd-generated" not in folder
        for name in names:
            assert "s3cret" not in (release.folder / folder / name).read_text() or name == "npd.toml"


@pytest.mark.parametrize(
    "command, why",
    [("true", "printed nothing"), ("printf 'top\\\\nsecret'", "more than one line"), ("false", "build failed")],
)
def test_a_secret_command_that_goes_wrong_never_shows_what_it_printed(fake, command, why):
    with pytest.raises(DeployFailed, match=why) as error:
        make(fake, toml=SECRET % command, generate=["TOKEN"])
    assert "secret\n" not in str(error.value) and "top\n" not in str(error.value)
    assert folders(fake) == []


def test_only_the_releases_asked_for_are_kept(fake):
    made = [make(fake, {"message": str(n)})[0] for n in range(3)]
    releases.keep_only("garden", [made[2], made[0], None], fake.server)
    assert folders(fake) == sorted([made[0].id, made[2].id])


def test_everything_from_the_build_is_touched_only_as_the_build_user(fake):
    release, _ = make(fake)
    fake.calls.clear()
    releases.delete(release, fake.server)
    assert fake.calls and all(c[:4] == ["sudo", "-n", "-u", "npdb-garden"] for c in fake.calls)


def test_a_build_that_is_still_running_is_stopped_before_its_folder_is_deleted(fake):
    make(fake)
    stop = fake.requests.index("stop npd-build@garden.service")
    assert stop < fake.requests.index("start npd-build@garden.service")


def test_ctrl_c_stops_the_build_and_leaves_no_folder(fake, monkeypatch):
    real = fake._unit

    def unit(verb, name):
        if (verb, name) == ("start", "npd-build@garden.service"):
            raise KeyboardInterrupt
        return real(verb, name)

    monkeypatch.setattr(fake, "_unit", unit)
    with pytest.raises(KeyboardInterrupt):
        make(fake)
    started = fake.requests.index("start npd-build@garden.service")
    assert "stop npd-build@garden.service" in fake.requests[started:]
    assert folders(fake) == []
