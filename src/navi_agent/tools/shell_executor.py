from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path
from typing import Protocol, TextIO

from navi_agent.safety import sanitized_subprocess_env


class ShellProcess(Protocol):
    @property
    def stdout(self) -> TextIO | None: ...

    @property
    def stderr(self) -> TextIO | None: ...

    @property
    def returncode(self) -> int | None: ...

    def poll(self) -> int | None: ...


class ShellExecutor(Protocol):
    def start(self, command: str, cwd: Path) -> ShellProcess: ...

    def terminate(self, process: ShellProcess) -> None: ...


class LocalShellExecutor:
    def start(self, command: str, cwd: Path) -> subprocess.Popen[str]:
        env = sanitized_subprocess_env(os.environ)
        env.pop("CDPATH", None)
        return subprocess.Popen(
            command,
            shell=True,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )

    @staticmethod
    def terminate(process: ShellProcess) -> None:
        if not isinstance(process, subprocess.Popen):
            raise TypeError("Expected a local subprocess")
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            process.terminate()
        try:
            process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                process.kill()
            process.wait()
