"""Parhelion Unified Single-Driver Runtime (`antigravity`, `codex`, `claude`, `pi`, `deepseek`)."""
from __future__ import annotations

from .antigravity_acp import AcpSessionClient, build_acp_mcp_servers
from .antigravity_driver import AntigravityDriver
from .base import BaseDriver, DriverDiagnostic
from .brief import compose_session_brief, prepare_session_worktree
from .catalog import DRIVER_CLASSES, VALID_DRIVERS
from .claude_driver import ClaudeDriver, ClaudeStreamJsonClient, coerce_claude_uuid
from .codex_appserver import CodexAppServerClient
from .codex_driver import CodexDriver, render_codex_config_toml
from .dsh_driver import DeepSeekDriver
from .macos_gui import (
    compact_prompt_for_url,
    inspect_macos_app_bundle,
    is_flock_held,
    open_sqlite_readonly_wal,
    stage_brief_and_clipboard,
)
from .pi_driver import PiDriver, PiRpcClient
from .session_store import (
    SessionRecord, get_session, list_sessions, load_sessions, save_session, sessions_file_path, update_session,
)

_REGISTRY_EXPORTS = (
    "DEFAULT_ACTIVE_DRIVER",
    "doctor_drivers",
    "get_active_driver_kind",
    "get_driver",
    "launch_driver_session",
    "launch_problem_session",
    "list_all_sessions",
    "list_drivers",
    "select_active_driver",
    "sync_driver_workspace",
)

__all__ = [
    "AcpSessionClient",
    "AntigravityDriver",
    "BaseDriver",
    "ClaudeDriver",
    "ClaudeStreamJsonClient",
    "CodexAppServerClient",
    "CodexDriver",
    "DRIVER_CLASSES",
    "DeepSeekDriver",
    "DriverDiagnostic",
    "PiDriver",
    "PiRpcClient",
    "SessionRecord",
    "VALID_DRIVERS",
    "build_acp_mcp_servers",
    "coerce_claude_uuid",
    "compact_prompt_for_url",
    "compose_session_brief",
    "get_session",
    "inspect_macos_app_bundle",
    "is_flock_held",
    "list_sessions",
    "load_sessions",
    "open_sqlite_readonly_wal",
    "prepare_session_worktree",
    "render_codex_config_toml",
    "save_session",
    "sessions_file_path",
    "stage_brief_and_clipboard",
    "update_session",
    *_REGISTRY_EXPORTS,
]


def __getattr__(name: str):
    if name not in _REGISTRY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import registry

    value = getattr(registry, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
