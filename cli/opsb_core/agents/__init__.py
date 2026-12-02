"""Multi-Harness Agent Bus, persistent worker runtime adapters, and mesh orchestrator."""
from __future__ import annotations

from .bus_store import AgentBusStore

__all__ = ["AgentBusStore", "AgentMeshManager"]


def __getattr__(name: str):
    if name != "AgentMeshManager":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from .manager import AgentMeshManager

    globals()[name] = AgentMeshManager
    return AgentMeshManager


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
