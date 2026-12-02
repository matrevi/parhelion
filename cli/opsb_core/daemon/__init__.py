"""Parhelion local persistent HTTP/SSE daemon (`opsb daemon`)."""
from __future__ import annotations

from importlib import import_module

from ..config import DAEMON_STATE_PATH, PARHELION_HOME as DAEMON_CONFIG_DIR

__all__ = [
    "DAEMON_CONFIG_DIR",
    "DAEMON_STATE_PATH",
    "get_daemon_status",
    "run_daemon_server",
    "start_daemon",
    "stop_daemon",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(".server", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
