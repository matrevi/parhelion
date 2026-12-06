"""Pure Python 3 stdlib MCP JSON-RPC 2.0 server (`stdio` + in-process HTTP handler)."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, Any

from .. import __version__ as OPSB_VERSION
from .. import config as _cfg
from ..drivers.base import load_parhelion_config
from ..metrics import mcp_meter
from ..worker_access import forward_worker_request
from .bound import bound_output
from .tools import (TOOL_HANDLERS, WORKER_ROLES, call_tool, canonical_tool_name, is_tool_allowed_for_role,
                    list_tool_schemas, normalize_role, worker_subrole)

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "parhelion-mcp", "version": OPSB_VERSION}
STDIO_MAX_WORKERS = 8
MCP_RELOAD_CHECK_INTERVAL_SEC = 2.0


def _scoped_role(role: str, workspace: Path, agent_id: str | None) -> str:
    """Narrow a worker call to its seat subrole (recon/knowledge) from the bus record, else keep it."""
    norm = normalize_role(role)
    if norm != "worker":
        return norm
    return worker_subrole(workspace, agent_id) or "worker"


def _resolve_workspace(workspace: Path | str | None) -> Path:
    if isinstance(workspace, Path):
        return workspace.expanduser().resolve()
    cfg = load_parhelion_config()
    return _cfg.ConfigRepository.resolve_workspace(workspace, cfg)


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def handle_jsonrpc_message(
    msg: Any,
    workspace: Path | str | None = None,
    *,
    role: str = "orchestrator",
    agent_id: str | None = None,
) -> dict[str, Any] | None:
    """Dispatch a single decoded JSON-RPC 2.0 request/notification dict with role-scoped visibility."""
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

    req_id = msg.get("id")
    if "jsonrpc" in msg and msg.get("jsonrpc") != "2.0":
        return _jsonrpc_error(req_id, -32600, "Invalid Request: jsonrpc must be '2.0'")

    method = msg.get("method")
    if not isinstance(method, str) or not method.strip():
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

    # Notifications carry no id (or notifications/*) and must not emit a response
    if req_id is None and method.startswith("notifications/"):
        return None
    if method == "notifications/initialized":
        return None if req_id is None else _jsonrpc_result(req_id, {})

    if method == "ping":
        return _jsonrpc_result(req_id, {}) if req_id is not None else None

    norm_role = normalize_role(role)

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": dict(SERVER_INFO),
            },
        )

    if method == "tools/list":
        ws_ctx: Path | None = None
        if workspace is not None:
            try:
                ws_ctx = _resolve_workspace(workspace)
            except Exception:
                ws_ctx = None
        elif norm_role in WORKER_ROLES and agent_id:
            try:
                ws_ctx = _resolve_workspace(None)
            except Exception:
                ws_ctx = None
        return _jsonrpc_result(req_id, {"tools": list_tool_schemas(role=norm_role, workspace=ws_ctx, agent_id=agent_id)})

    if method == "tools/call":
        params = msg.get("params")
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name")
        tool_name = canonical_tool_name(tool_name)
        if tool_name not in TOOL_HANDLERS:
            return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")
        ws = _resolve_workspace(workspace)
        if not is_tool_allowed_for_role(tool_name, norm_role, workspace=ws, agent_id=agent_id):
            return _jsonrpc_error(req_id, -32601, f"Tool '{tool_name}' is disabled for role '{norm_role}'")

        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: arguments must be an object")
        started = time.monotonic()
        try:
            payload = call_tool(tool_name, raw_args or {}, ws, role=norm_role, agent_id=agent_id)
            is_error = False
        except Exception as exc:
            payload = {"ok": False, "tool": tool_name, "error": str(exc)}
            is_error = True
        # 4.2 E: every reply leaves through one bound (page first, then a spill file). The meter keeps
        # the pre-bound size, so result_bytes vs bound_bytes shows what the cap removed.
        try:
            text, bound = bound_output(tool_name, payload, ws, agent_id=agent_id)
        except Exception:  # the bound must never turn a finished tool call into a protocol failure
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
            bound = {"spilled": False, "bound_bytes": len(text.encode("utf-8"))}
        mcp_meter.record_call(ws, agent_id=agent_id, role=norm_role, tool=tool_name, args=raw_args,
                              result_text=text, ms=(time.monotonic() - started) * 1000.0, is_error=is_error,
                              spilled=bound["spilled"], bound_bytes=bound["bound_bytes"])
        return _jsonrpc_result(req_id, {"content": [{"type": "text", "text": text}], "isError": is_error})

    if req_id is None:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def handle_mcp_payload(
    payload: Any,
    workspace: Path | str | None = None,
    *,
    role: str = "orchestrator",
    agent_id: str | None = None,
) -> Any:
    """Handle single JSON-RPC object or batch array."""
    if isinstance(payload, list):
        if not payload:
            return _jsonrpc_error(None, -32600, "Invalid Request: empty batch")
        responses = []
        for item in payload:
            resp = handle_jsonrpc_message(item, workspace=workspace, role=role, agent_id=agent_id)
            if resp is not None:
                responses.append(resp)
        return responses if responses else None
    return handle_jsonrpc_message(payload, workspace=workspace, role=role, agent_id=agent_id)


def serve_stdio(
    workspace: Path | str | None = None,
    *,
    role: str = "orchestrator",
    agent_id: str | None = None,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    """Run line-delimited JSON-RPC 2.0 MCP server over stdio.

    Each decoded request is handled on a worker thread so a long tool call never blocks later
    requests; replies are written whole under a lock and may arrive out of order (matched by id).
    """
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    err_stream = stderr or sys.stderr
    ws = _resolve_workspace(workspace)
    norm_role = _scoped_role(role, ws, agent_id)
    write_lock = threading.Lock()
    flight_lock = threading.Lock()
    in_flight = 0
    last_reload_check = float("-inf")
    reloader = None
    if os.environ.get("OPSB_MCP_HOT_RELOAD", "1") != "0":
        from ..daemon.hot_reload import mcp_reloader

        reloader = mcp_reloader()

    def write_reply(resp: Any) -> None:
        line = json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n"
        with write_lock:
            out_stream.write(line)
            out_stream.flush()

    def log_error(text: str) -> None:
        with write_lock:
            err_stream.write(text)
            err_stream.flush()

    def process(decoded: Any) -> None:
        nonlocal in_flight
        try:
            try:
                if norm_role in WORKER_ROLES and agent_id:
                    resp = forward_worker_request(ws, agent_id, decoded)
                else:
                    resp = handle_mcp_payload(decoded, workspace=ws, role=norm_role, agent_id=agent_id)
            except Exception as exc:
                log_error(f"[parhelion-mcp] internal error: {exc}\n")
                req_id = decoded.get("id") if isinstance(decoded, dict) else None
                resp = _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")
            if resp is not None:
                write_reply(resp)
        finally:
            with flight_lock:
                in_flight -= 1

    executor = ThreadPoolExecutor(max_workers=STDIO_MAX_WORKERS, thread_name_prefix="parhelion-mcp")
    try:
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                decoded = json.loads(line)
            except json.JSONDecodeError as exc:
                log_error(f"[parhelion-mcp] parse error: {exc}\n")
                write_reply(_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
                continue
            with flight_lock:
                if reloader is not None and in_flight == 0:
                    now = time.monotonic()
                    if now - last_reload_check >= MCP_RELOAD_CHECK_INTERVAL_SEC:
                        last_reload_check = now
                        try:
                            result = reloader.poll()
                        except Exception as exc:
                            log_error(f"[parhelion-mcp] hot reload error: {exc}\n")
                        else:
                            if result is not None:
                                log_error(f"[parhelion-mcp] hot reload: {json.dumps(result, ensure_ascii=False)}\n")
                in_flight += 1
            executor.submit(process, decoded)
    finally:
        executor.shutdown(wait=True)
    return 0


def handle_mcp_http_request(
    body_bytes: bytes,
    workspace: Path | str | None = None,
    *,
    role: str = "orchestrator",
    agent_id: str | None = None,
) -> tuple[int, Any]:
    """In-process HTTP JSON-RPC 2.0 handler ready to mount at `POST /v1/mcp` in `opsb daemon`."""
    if not body_bytes or not body_bytes.strip():
        return 400, _jsonrpc_error(None, -32700, "Parse error: empty request body")
    try:
        decoded = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return 400, _jsonrpc_error(None, -32700, f"Parse error: {exc}")

    ws = _resolve_workspace(workspace)
    resp = handle_mcp_payload(decoded, workspace=ws, role=_scoped_role(role, ws, agent_id), agent_id=agent_id)
    if resp is None:
        return 202, None
    return 200, resp
