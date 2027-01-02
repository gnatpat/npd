"""A server in a temporary folder. It carries out what npd asks of other users and
of systemd as far as one user can: builds really run, and files really move. An app
"runs" if its service was last started with a release that has no file `broken`."""

import json
import os
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path

from npd import releases, systemd
from npd.paths import Paths
from npd.repos import Address
from npd.runner import RealRunner
from npd.server import Server
from npd.server_settings import ServerSettings

SETTINGS = ServerSettings(allowed_repos=("github.com/me",), site_url="https://example.com")


class Killed(BaseException):
    """npd was stopped here, as by a power cut."""


class FakeServer(RealRunner):
    def __init__(self, tmp_path: Path, monkeypatch):
        self.paths = Paths.under(tmp_path / "server")
        for folder in ("apps", "data", "cache", "work", "state", "repos"):
            (self.paths.root / folder).mkdir(parents=True)
        self.paths.nginx.mkdir(parents=True)
        self.server = Server(self.paths, SETTINGS, self)
        self.origins = tmp_path / "origins"
        self.calls: list[list[str]] = []
        self.requests: list[str] = []  # what npd-root was asked
        self.running: dict[str, str] = {}  # app -> the release its process started with
        self.enabled: set[str] = set()
        self.served: dict[str, str] = {}  # nginx's files as last loaded
        self.nginx_problem = None  # a function from the files' text to an error
        self.restic = None  # a function from the arguments to an answer, or the real one
        self.kill_at: int | None = None  # which npd-root request stops npd
        monkeypatch.setattr(Address, "url", property(lambda a: str(self.origins / a.name)))
        monkeypatch.setattr(releases, "wait_healthy", self._answers)
        monkeypatch.setattr(os, "sync", lambda: None)  # slow, and of the whole computer
        monkeypatch.setattr(os, "fsync", lambda fd: None)
        monkeypatch.setattr(systemd, "show_logs", lambda *a, **k: 0)

    # --- the repositories apps come from

    def git(self, name: str, *args: str) -> str:
        identity = ["-c", "user.name=a", "-c", "user.email=a@b"]
        return subprocess.run(
            ["git", "-C", str(self.origins / name), *identity, *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip

    def commit(self, name: str, files: dict[str, str | None], message: str = "change") -> str:
        """Commit files, where None deletes one and "-> x" makes a link to x."""
        work = self.origins / name
        if not work.exists():
            work.mkdir(parents=True)
            self.git(name, "init", "-q", "-b", "main")
        for path, text in files.items():
            file = work / path
            file.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(file):
                file.unlink()
            if text is not None and text.startswith("-> "):
                file.symlink_to(text[3:])
            elif text is not None:
                file.write_text(text)
        self.git(name, "add", "-A")
        self.git(name, "commit", "-q", "--allow-empty", "-m", message)
        return self.git(name, "rev-parse", "HEAD")

    # --- what npd runs

    def watch(self, argv):
        return nullcontext()

    def run(self, argv, *, cwd=None, env=None, check=True, input=None):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:3] == ["sudo", "-n", systemd.NPD_ROOT]:
            return self._root(argv[3:], check)
        if argv[:2] == ["systemctl", "is-active"]:
            app = argv[2].split("@")[1].removesuffix(".service")
            state = "active" if app in self.running else "inactive"
            return subprocess.CompletedProcess(argv, 0, stdout=f"{state}\n", stderr="")
        if argv[:3] == ["sudo", "-n", "-u"]:
            assert argv[3].startswith(("npd-", "npdb-"))
            argv = argv[argv.index("--") + 1 :]
        if argv[0] == "restic" and self.restic:
            return self.restic(argv[1:], env)
        assert argv[0] not in ("sudo", "systemctl", "journalctl")
        return super().run(argv, cwd=cwd, env=env, check=check, input=input)

    def _root(self, request, check):
        self.requests.append(" ".join(request))
        if self.kill_at is not None and len(self.requests) == self.kill_at:
            raise Killed
        code, error = 0, ""
        if request == ["nginx-test"]:
            error = (self.nginx_problem and self.nginx_problem(self._nginx_files())) or ""
            code = 1 if error else 0
        elif request == ["nginx-reload"]:
            self.served = self._nginx_files()
        else:
            code = self._unit(*request)
        if check and code:
            raise subprocess.CalledProcessError(code, request, stderr=error)
        return subprocess.CompletedProcess(request, code, stdout="", stderr=error)

    def _nginx_files(self):
        return {p.stem: p.read_text() for p in self.paths.nginx.glob("*.conf")}

    def _unit(self, verb, unit):
        kind, app = unit.rsplit(".", 1)[0].split("@")
        if verb == "enable":
            self.enabled.add(unit)
        elif verb == "disable":
            self.enabled.discard(unit)
        elif (kind, verb) == ("npd-user", "start"):
            for folder in (
                self.paths.releases(app), self.paths.data_dir(app),
                self.paths.build_cache(app), self.paths.work_dir(app),
            ):  # fmt: skip
                folder.mkdir(parents=True, exist_ok=True)
        elif (kind, verb) == ("npd-build", "start"):
            env = {"PATH": os.environ["PATH"], "HOME": str(self.paths.build_cache(app))}
            self.build = subprocess.run(
                ["bash", str(self.paths.building(app) / "build")], env=env, capture_output=True, text=True
            )
            return self.build.returncode
        elif (kind, verb) in (("npd-app", "start"), ("npd-app", "restart")):
            self.running[app] = os.readlink(self.paths.current(app)).split("/")[-1]
        elif (kind, verb) == ("npd-app", "stop"):
            self.running.pop(app, None)
        return 0

    def _answers(self, port, path, **_):
        """Whichever process has the port: one from before a switch answers too."""
        for app, id in self.running.items():
            release = releases.Release(app, self.paths.releases(app) / id)
            if release.port == port:
                return not (release.code / "broken").exists()
        return False


class FakeRestic:
    """Keeps each snapshot as a copy of its files. `fail` names the command that fails."""

    def __init__(self, folder: Path):
        self.folder, self.calls, self.envs, self.fail = folder, [], [], None
        self.repositories: dict[str, list[Path]] = {}

    def __call__(self, argv, env):
        self.calls.append(argv)
        self.envs.append(env)
        code, out, where = 0, "", env["RESTIC_REPOSITORY"]
        if argv[0] == self.fail or (where not in self.repositories and argv[0] != "init"):
            code = 1
        elif argv[0] == "init":
            self.repositories[where] = []
        elif argv[0] == "backup":
            snapshot = self.folder / str(len(self.calls))
            source = Path(argv[-1])
            shutil.copytree(source, snapshot / source.relative_to("/"), symlinks=True)
            self.repositories[where].append(snapshot)
        elif argv[0] == "restore":
            snapshot = self.repositories[where][-1]
            shutil.copytree(snapshot, argv[argv.index("--target") + 1], symlinks=True, dirs_exist_ok=True)
        elif argv[0] == "snapshots":
            times = [f"2027-01-0{i}T03:15:00.123456789Z" for i in range(1, 9)]
            found = zip(self.repositories[where], times)
            out = json.dumps([{"short_id": f"abc{p.name}", "time": t} for p, t in found])
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="no network" if code else "")
