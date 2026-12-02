"""Parhelion Local MCP Server (`stdio` + `/v1/mcp` loopback HTTP handler)."""
from __future__ import annotations

from importlib import import_module

from .roles import list_tool_schemas

__all__ = [
    "MCP_PROTOCOL_VERSION",
    "SERVER_INFO",
    "TOOL_DEFINITIONS",
    "TOOL_HANDLERS",
    "call_tool",
    "handle_jsonrpc_message",
    "handle_mcp_http_request",
    "handle_mcp_payload",
    "list_tool_schemas",
    "serve_stdio",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = "tools" if name in ("TOOL_DEFINITIONS", "TOOL_HANDLERS", "call_tool") else "server"
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
