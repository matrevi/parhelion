"""Cleanup for subprocesses that expose their standard streams as pipes."""
from __future__ import annotations

import subprocess
from typing import IO, Any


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
