"""Process liveness and cleanup for subprocesses with piped streams."""
from __future__ import annotations

import os
import subprocess
from typing import IO, Any


def pid_alive(pid: int) -> bool:
    """Return whether this process can probe a positive PID."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def close_stream(stream: IO[Any] | None) -> None:
    if stream is not None:
        try:
            stream.close()
        except Exception:
            pass


def close_process_pipes(proc: subprocess.Popen[Any]) -> None:
    for name in ("stdin", "stdout", "stderr"):
        close_stream(getattr(proc, name, None))


def wait_for_stdio_exit(proc: subprocess.Popen[Any], timeout: float) -> int:
    """Signal EOF to a stdio server and reap it even when it misses the shutdown deadline."""
    close_stream(proc.stdin)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=1.0)
        raise
