"""Parhelion tool name wrappers emitted by session logs and harnesses."""
from __future__ import annotations


def unwrap_parhelion_tool(name: str) -> str:
    """Strip a Parhelion server wrapper while preserving the original tool name."""
    label = name.removeprefix("Run ")
    for prefix in ("mcp__parhelion__", "mcp_parhelion_", "parhelion__"):
        if label.startswith(prefix):
            return label.removeprefix(prefix)
    return name
