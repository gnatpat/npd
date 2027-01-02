import subprocess
import time
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Protocol, Sequence


class Runner(Protocol):
    """Every subprocess the tool makes goes through this, so tests can record
    commands instead of running them."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
        input: str | None = None,
    ) -> subprocess.CompletedProcess: ...

    def watch(self, argv: Sequence[str]) -> AbstractContextManager[None]:
        """Show what this command prints while the block runs."""
        ...


class RealRunner:
    def run(self, argv, *, cwd=None, env=None, check=True, input=None):
        return subprocess.run(
            list(argv),
            cwd=cwd,
            env=env,
            check=check,
            capture_output=True,
            text=True,
            input=input,
        )

    @contextmanager
    def watch(self, argv):
        process = subprocess.Popen(list(argv))
        try:
            yield
            time.sleep(0.5)  # for its last lines
        finally:
            process.terminate()
            process.wait()


class RecordingRunner:
    """Test double. `results` maps a substring of the joined command to the exit
    code it should return; `stdout` maps a substring to the output it should
    produce. Anything unmatched succeeds with empty output."""

    def __init__(
        self,
        results: dict[str, int] | None = None,
        stdout: dict[str, str] | None = None,
    ):
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []  # one per call
        self.results = results or {}
        self.stdout = stdout or {}

    def run(self, argv, *, cwd=None, env=None, check=True, input=None):
        argv = list(argv)
        self.calls.append(argv)
        self.inputs.append(input)
        joined = " ".join(argv)
        code = next(
            (c for frag, c in self.results.items() if frag in joined), 0
        )
        out = next((o for frag, o in self.stdout.items() if frag in joined), "")
        result = subprocess.CompletedProcess(argv, code, stdout=out, stderr="")
        if check and code != 0:
            raise subprocess.CalledProcessError(code, argv, output="", stderr="")
        return result

    def ran(self, fragment: str) -> bool:
        return any(fragment in " ".join(c) for c in self.calls)
