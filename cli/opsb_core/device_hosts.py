"""Which device host runs a problem's tests (4.3.2).

One host was the whole device pool until the 4.3 sprint showed its single die 100% occupied with
14 workers. ``npu_ssh_hosts`` in ``~/.parhelion/config.json`` lists every device host (ssh aliases);
empty or absent means ``npu_ssh_host`` alone, the earlier behaviour.

A problem is pinned to one host instead of being spread run by run: the gate compares a candidate
with the board SHA case by case, and two devices are two measurement instruments. Pinning keeps a
problem's runs on one device; ``scheduler.estimator`` additionally pairs runs only within a host.
The pin is the problem's position in the workspace roster modulo the number of hosts, so it is
stable across processes and restarts; ``npu_host_by_problem`` overrides it per problem.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

DEFAULT_HOST = "npu"


def _primary(cfg: dict[str, Any]) -> str:
    return str(cfg.get("npu_ssh_host") or DEFAULT_HOST).strip() or DEFAULT_HOST


def _unique(hosts: list[str]) -> list[str]:
    return list(dict.fromkeys(alias for host in hosts if (alias := str(host or "").strip())))


def cpu_hosts(cfg: dict[str, Any]) -> list[str]:
    return [h for h in _unique(cfg.get("cpu_ssh_hosts") or []) if h != _primary(cfg)]


def device_hosts(cfg: dict[str, Any]) -> list[str]:
    """NPU execution hosts in stable pin order; the primary takes precedence over the CPU pool."""
    primary = _primary(cfg)
    cpu = set(cpu_hosts(cfg))
    hosts = [h for h in _unique(cfg.get("npu_ssh_hosts") or []) if h not in cpu]
    return hosts if primary in hosts else [primary, *hosts]


def all_hosts(cfg: dict[str, Any]) -> list[dict[str, str]]:
    return [{"host": h, "role": "npu"} for h in device_hosts(cfg)] + [
        {"host": h, "role": "cpu"} for h in cpu_hosts(cfg)
    ]


def host_role(cfg: dict[str, Any], alias: str) -> str:
    return "cpu" if alias in cpu_hosts(cfg) else "npu"


def set_pool(cfg: dict[str, Any], hosts: list[str]) -> list[str]:
    """Write the NPU pool, retaining the primary and moving explicitly selected CPU hosts."""
    primary = _primary(cfg)
    pool = _unique(hosts)
    if primary not in pool:
        pool.insert(0, primary)
    cfg["cpu_ssh_hosts"] = [h for h in cpu_hosts(cfg) if h not in pool]
    cfg["npu_ssh_hosts"] = pool if len(pool) > 1 else []
    return pool


def set_cpu_pool(cfg: dict[str, Any], hosts: list[str]) -> list[str]:
    primary = _primary(cfg)
    pool = [h for h in _unique(hosts) if h != primary]
    npu = [h for h in device_hosts(cfg) if h not in pool]
    cfg["npu_ssh_hosts"] = npu if len(npu) > 1 else []
    cfg["cpu_ssh_hosts"] = pool
    return pool


def cpu_host_for(cfg: dict[str, Any], *, active_counts: dict[str, int] | None = None,
                 problem: str = "") -> str | None:
    hosts = cpu_hosts(cfg)
    if not hosts:
        return None
    # Spread ties across the roster without sacrificing deterministic placement.
    offset = sum(problem.encode()) % len(hosts)
    counts = active_counts or {}
    return min(hosts[offset:] + hosts[:offset], key=lambda host: counts.get(host, 0))


def _roster(workspace: Path) -> list[str]:
    try:
        from .services.contest_service import resolve_workspace_meta

        return [str(p.get("title") or "") for p in resolve_workspace_meta(workspace).get("problems") or []]
    except Exception:  # an unreadable roster falls back to the problem name's own order
        return []


def host_for(cfg: dict[str, Any], workspace: Path | str, problem: str) -> str:
    """The device host that runs ``problem``'s tests."""
    hosts = device_hosts(cfg)
    if len(hosts) == 1:
        return hosts[0]
    pinned = (cfg.get("npu_host_by_problem") or {}).get(problem)
    if pinned in hosts:
        return str(pinned)
    roster = [t.lower() for t in _roster(Path(workspace))]
    name = str(problem or "").lower()
    if name in roster:
        return hosts[roster.index(name) % len(hosts)]
    return hosts[sum(name.encode()) % len(hosts)]


def assignment(cfg: dict[str, Any], workspace: Path | str) -> dict[str, str]:
    """``{problem: host}`` for the whole roster (status and logging)."""
    return {title: host_for(cfg, workspace, title) for title in _roster(Path(workspace)) if title}
