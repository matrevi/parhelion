"""Pure `codex app-server --listen stdio://` JSON-RPC 2.0 client & headless turn runner."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import tomllib
from contextlib import ExitStack
from pathlib import Path
from typing import IO, Any

from .. import __version__ as _OPSB_VERSION
from .. import config as _cfg
from .. import worker_sandbox
from ..process_io import close_process_pipes, wait_for_stdio_exit
from .macos_gui import build_parhelion_mcp_command


def _toml_quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_quote(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, (str, bool, int, float)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    raise ValueError("Unsupported value in Codex model provider configuration")


def _provider_settings(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        config = tomllib.load(handle)
    profile = config.get("profiles", {}).get(config.get("profile"), {})
    provider = profile.get("model_provider", config.get("model_provider"))
    settings = {k: config[k] for k in ("openai_base_url",) if k in config}
    if provider:
        settings["model_provider"] = provider
        providers = config.get("model_providers", {})
        if provider in providers:
            settings["model_providers"] = {provider: providers[provider]}
    return settings


def _strip_toml_sections(text: str, section_headers: set[str]) -> str:
    """Remove exact `[header]` sections (preserving all other TOML lines & comments)."""
    out: list[str] = []
    skipping = False
    for ln in text.splitlines(keepends=True):
        stripped = ln.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if stripped in section_headers:
                skipping = True
                continue
            skipping = False
        if not skipping:
            out.append(ln)
    return "".join(out)


def render_worker_permissions(worktree: Path | None = None, *, readonly: bool = False,
                              readable_dirs: list[Path] | None = None,
                              parhelion: Path | None = None, home: Path | None = None) -> tuple[list[str], list[str]]:
    """``(top-level keys, tables)`` of the Codex profile denying the credential stores.

    Codex profiles cannot express "no network" without the proxy, and older builds ignore this
    block, so the platform's sandbox wrapper (``worker_sandbox.seatbelt_profile``) remains the
    layer that always applies; this block is defence in depth when the build honours profiles.
    TOML puts every key after a table header inside that table, so the caller splices the
    top-level name in before any table and the profile tables after the provider scalars.
    """
    deny = worker_sandbox.read_deny_paths(parhelion=parhelion, home=home)
    top = ['default_permissions = "parhelion_worker"']
    base = ":read-only" if readonly else ":workspace"
    tables = ["[permissions.parhelion_worker]",
              'description = "Parhelion worker: platform credential stores are denied"',
              f"extends = {_toml_quote(base)}",
              "[permissions.parhelion_worker.filesystem]"]
    for path in [*deny["dirs"], *deny["files"]]:
        tables.append(f"{_toml_quote(path)} = \"deny\"")
    access = {str(path): "read" for path in readable_dirs or []}
    if worktree is not None:
        access[str(worktree)] = "read" if readonly else "write"
    for path, permission in access.items():
        if path not in deny["dirs"] and path not in deny["files"]:
            tables.append(f"{_toml_quote(path)} = {_toml_quote(permission)}")
    return top, tables


def render_codex_config_toml(
    workspace: Path,
    mcp_url: str | None = None,
    *,
    role: str | None = None,
    agent_id: str | None = None,
    tool_timeout_sec: int = 120,
    host_config: Path | None = None,
    worktree: Path | None = None,
    readonly: bool = False,
    readable_dirs: list[Path] | None = None,
) -> str:
    if mcp_url:
        lines = [
            "# Managed by Parhelion",
            "[mcp_servers.parhelion]",
            f"url = {_toml_quote(mcp_url)}",
            f"tool_timeout_sec = {int(tool_timeout_sec)}",
        ]
    else:
        cmd, args, env = build_parhelion_mcp_command(workspace, role=role, agent_id=agent_id)
        args_toml = ", ".join(_toml_quote(a) for a in args)
        lines = [
            "# Managed by Parhelion",
            "[mcp_servers.parhelion]",
            f"command = {_toml_quote(cmd)}",
            f"args = [{args_toml}]",
            f"tool_timeout_sec = {int(tool_timeout_sec)}",
            "[mcp_servers.parhelion.env]",
            *(f"{k} = {_toml_quote(v)}" for k, v in env.items()),
        ]
    head: list[str] = []
    if host_config is not None:
        head = [f"{k} = {_toml_value(v)}" for k, v in _provider_settings(host_config).items()]
    tables: list[str] = []
    if role == "worker":
        if not mcp_url:
            # The stdio adapter runs on the host. A remote thread's /workspace
            # is not a valid host spawn cwd. The CLI receives an absolute workspace.
            lines.insert(2, 'cwd = "/"')
        head.append("features.apps = false")
        perm_top, perm_tables = render_worker_permissions(worktree, readonly=readonly, readable_dirs=readable_dirs)
        head += perm_top
        tables += perm_tables
        from ..mcp.tools import list_tool_schemas, worker_problem, worker_subrole
        subrole = worker_subrole(workspace, agent_id) or "worker"
        prob_hint = worker_problem(workspace, agent_id)
        if not prob_hint and worktree is not None:
            try:
                rel_parts = Path(worktree).expanduser().resolve().relative_to(workspace.expanduser().resolve()).parts
                if rel_parts:
                    prob_hint = rel_parts[0]
            except ValueError:
                prob_hint = ""
        for schema in list_tool_schemas(role=subrole, workspace=workspace, agent_id=agent_id, problem=prob_hint or None):
            lines += [f"[mcp_servers.parhelion.tools.{schema['name']}]", 'approval_mode = "approve"']
    return "\n".join([*head, *tables, *lines]) + "\n"


def upsert_workspace_codex_toml(ws_toml_path: Path, workspace: Path, mcp_url: str | None = None) -> None:
    ws_toml_path.parent.mkdir(parents=True, exist_ok=True)
    existing = ws_toml_path.read_text(encoding="utf-8") if ws_toml_path.is_file() else ""
    base = _strip_toml_sections(existing, {"[mcp_servers.parhelion]", "[mcp_servers.parhelion.env]"})
    block = render_codex_config_toml(workspace, mcp_url=mcp_url)
    merged = (base.rstrip() + "\n\n" + block) if base.strip() else block
    tomllib.loads(merged)
    tmp = ws_toml_path.with_suffix(".tmp")
    tmp.write_text(merged, encoding="utf-8")
    os.replace(tmp, ws_toml_path)


def ensure_codex_project_trusted(config_toml_path: Path, real_ws: str) -> bool:
    """Idempotently add `[projects."<real_ws>"] trust_level = "trusted"` without clobbering existing TOML."""
    config_toml_path.parent.mkdir(parents=True, exist_ok=True)
    existing = config_toml_path.read_text(encoding="utf-8") if config_toml_path.is_file() else ""
    if existing.strip():
        try:
            projects = tomllib.loads(existing).get("projects")
            if isinstance(projects, dict) and isinstance(projects.get(real_ws), dict) and projects[real_ws].get("trust_level") == "trusted":
                return False
        except tomllib.TOMLDecodeError:
            pass
    header = f"[projects.{_toml_quote(real_ws)}]"
    cleaned = _strip_toml_sections(existing, {header})
    snippet = f'{header}\ntrust_level = "trusted"\n'
    new_text = (cleaned.rstrip() + "\n\n" + snippet) if cleaned.strip() else snippet
    tomllib.loads(new_text)
    mode = config_toml_path.stat().st_mode & 0o777 if config_toml_path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=config_toml_path.parent, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
            os.fchmod(handle.fileno(), mode)
        os.replace(tmp, config_toml_path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return True


class _TurnFailed(RuntimeError):
    """A definitive RPC rejection or terminal failure, safe to inspect for retry."""


class CodexAppServerClient:
    """Native `codex app-server --listen stdio://` JSON-RPC 2.0 client."""

    def __init__(
        self,
        stdin_stream: IO[str],
        stdout_stream: IO[str],
        log_stream: IO[str] | None = None,
        on_event: Any = None,
    ) -> None:
        self._stdin = stdin_stream
        self._stdout = stdout_stream
        self._log = log_stream
        self._on_event = on_event
        self._seat_id: str | None = None
        self._next_id = 1
        self.events: list[dict[str, Any]] = []
        self.last_turn_id: str = ""
        self._turn_thread_id: str = ""
        self.last_assistant_text: str = ""
        self.last_error_message = ""
        self.last_error_info: Any = None
        self._item_progress = False
        self._turn_errors: list[str] = []

    def _log_msg(self, direction: str, msg: Any) -> None:
        if self._log is None:
            return
        if isinstance(msg, dict) and msg.get("method") == "environment/add":
            msg = {**msg, "params": {**msg["params"], "authBearerToken": "[redacted]"}}
        self._log.write(json.dumps({"ts": _cfg.utc_now().isoformat(), "dir": direction, "msg": msg}, ensure_ascii=False) + "\n")
        self._log.flush()

    def _write_msg(self, msg: dict[str, Any]) -> None:
        self._log_msg("out", msg)
        self._stdin.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n")
        self._stdin.flush()

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        """Auto-answer server-initiated approval requests so headless turns never deadlock."""
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        if self._current_turn_event(msg.get("params") or {}):
            self._item_progress = True
        if "approval" in method.lower() or "requestapproval" in method.lower():
            self._write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"decision": "decline" if self._seat_id else "accept"}})
            return
        self._write_msg({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unsupported server callback in headless mode: {method}"},
        })

    def _note_turn_error(self, error: Any) -> None:
        if not error:
            return
        self._turn_errors.append(str(error).casefold())
        if isinstance(error, dict):
            if error.get("message"):
                self.last_error_message = str(error["message"])
            if error.get("codexErrorInfo") is not None:
                self.last_error_info = error["codexErrorInfo"]
        else:
            self.last_error_message = str(error)

    def _retryable_disconnect(self) -> bool:
        if self._item_progress or self.last_assistant_text or not self._turn_errors:
            return False
        errors = "\n".join(self._turn_errors)
        if any(s in errors for s in (
            "401", "402", "403", "429", "quota", "billing", "insufficient", "unauthorized", "authentication",
            "invalid api key", "invalid_api_key", "unauthenticated", "payment required", "rate limit", "usagelimit",
        )):
            return False
        terminal = f"{self.last_error_message} {self.last_error_info} {self._turn_errors[-1]}".casefold()
        if "workspace routing discovery failed" in terminal or "responsestreamdisconnected" in terminal:
            return True
        return self.last_error_info == "other" and ("reconnect" in errors or "responsestreamdisconnected" in errors)

    def _record_item(self, item: dict[str, Any]) -> None:
        kind = item.get("type")
        if kind in ("agentMessage", "message"):
            if item.get("text"):
                self.last_assistant_text = str(item["text"])
        elif kind != "userMessage":
            self._item_progress = True

    def _current_turn_event(self, params: dict[str, Any]) -> bool:
        return ((not self._turn_thread_id or not params.get("threadId") or params["threadId"] == self._turn_thread_id)
                and (not self.last_turn_id or not params.get("turnId") or params["turnId"] == self.last_turn_id))

    def _record_event(self, msg: dict[str, Any]) -> None:
        self.events.append(msg)
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if self._current_turn_event(params):
            self._record_turn_event(method, params)
        if callable(self._on_event):
            try:
                self._on_event(msg)
            except Exception:
                pass

    def _record_turn_event(self, method: str, params: dict[str, Any]) -> None:
        if method in ("item/agentMessage/delta", "agentMessage/delta"):
            delta = str(params.get("delta") or params.get("text") or "")
            if delta:
                self.last_assistant_text += delta
        elif method in ("item/started", "item/completed"):
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            self._record_item(item)
        elif method == "error":
            self._note_turn_error(params.get("error") or params)
        elif method.startswith("item/"):
            self._item_progress = True

    def _read_until_id(self, req_id: int) -> dict[str, Any]:
        while True:
            raw = self._stdout.readline()
            if raw == "":
                raise RuntimeError(f"Codex app-server stdout closed before id={req_id}")
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except json.JSONDecodeError:
                continue
            self._log_msg("in", msg)
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                return msg
            if "id" in msg and "method" in msg and "result" not in msg and "error" not in msg:
                self._handle_server_request(msg)
                continue
            self._record_event(msg)

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        self._write_msg({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        return self._read_until_id(req_id)

    def initialize(self, *, remote_environment: bool = False) -> dict[str, Any]:
        params = {"clientInfo": {"name": "parhelion", "title": "Parhelion", "version": _OPSB_VERSION}}
        if remote_environment:
            params["capabilities"] = {"experimentalApi": True}
        resp = self.request("initialize", params)
        if "error" in resp:
            raise RuntimeError(f"Codex initialize failed: {resp['error']}")
        self._write_msg({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        return resp.get("result") or {}

    def attach_seat(self, seat_id: str, url: str, token: str) -> None:
        registered = self.request("environment/add", {"environmentId": seat_id, "execServerUrl": url,
                                  "authBearerToken": token, "connectTimeoutMs": 5000})
        info = self.request("environment/info", {"environmentId": seat_id})
        if "error" in registered or (info.get("result") or {}).get("cwd") != "file:///workspace":
            raise RuntimeError("Codex could not initialize the isolated seat workspace")
        self._require_ready(seat_id)
        self._seat_id = seat_id

    def require_worker_tools(self, thread_id: str, expected: set[str]) -> None:
        response = self.request("mcpServerStatus/list", {"threadId": thread_id, "serverName": "parhelion",
                                                        "detail": "toolsAndAuthOnly"})
        rows = (response.get("result") or {}).get("data") or []
        if len(rows) != 1 or rows[0].get("name") != "parhelion" or rows[0].get("runtimeStatus") != "connected":
            raise RuntimeError("The authenticated Parhelion worker MCP did not connect")
        if rows[0].get("toolsError") or set(rows[0].get("tools") or {}) != expected:
            raise RuntimeError("The Parhelion MCP tools do not match the assigned worker role")

    def _require_ready(self, seat_id: str) -> None:
        status = self.request("environment/status", {"environmentId": seat_id})
        if (status.get("result") or {}).get("status") != "ready":
            raise RuntimeError("Codex isolated seat is unavailable")

    def _seat_params(self) -> dict[str, Any]:
        if not self._seat_id:
            return {}
        return {"cwd": "/workspace", "environments": [{"environmentId": self._seat_id,
                "cwd": "/workspace", "runtimeWorkspaceRoots": ["/workspace"]}]}

    def open_thread(
        self,
        cwd: Path,
        resume_id: str | None = None,
        *,
        persist_extended_history: bool = False,
        model: str | None = None,
        approval_policy: str | None = None,
        sandbox: str | None = None,
    ) -> str:
        if resume_id:
            r_params: dict[str, Any] = {"threadId": resume_id, "cwd": str(cwd), **self._seat_params()}
            if model:
                r_params["model"] = model
            if approval_policy:
                r_params["approvalPolicy"] = approval_policy
            if sandbox:
                r_params["sandbox"] = sandbox
            resp = self.request("thread/resume", r_params)
            res = resp.get("result") if isinstance(resp.get("result"), dict) else None
            if "error" not in resp and res is not None:
                if model and res.get("model") != model:
                    raise RuntimeError(f"Codex did not confirm worker model {model!r}")
                thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
                return str(thread.get("id") or res.get("threadId") or resume_id)
        params: dict[str, Any] = {"cwd": str(cwd), **self._seat_params()}
        if model:
            params["model"] = model
        if persist_extended_history:
            params["persistExtendedHistory"] = True
        if approval_policy:
            params["approvalPolicy"] = approval_policy
        if sandbox:
            params["sandbox"] = sandbox
        resp = self.request("thread/start", params)
        if "error" in resp:
            raise RuntimeError(f"Codex thread/start failed: {resp['error']}")
        res = resp.get("result") or {}
        if model and res.get("model") != model:
            raise RuntimeError(f"Codex did not confirm worker model {model!r}")
        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
        return str(thread.get("id") or res.get("threadId") or "")

    def set_thread_name(self, thread_id: str, name: str) -> dict[str, Any]:
        resp = self.request("thread/name/set", {"threadId": thread_id, "name": name})
        if "error" in resp:
            raise RuntimeError(f"Codex thread/name/set failed: {resp['error']}")
        return resp.get("result") or {}

    def interrupt_turn(self, thread_id: str, turn_id: str | None = None) -> None:
        params: dict[str, Any] = {"threadId": thread_id}
        if turn_id or self.last_turn_id:
            params["turnId"] = turn_id or self.last_turn_id
        self._write_msg({"jsonrpc": "2.0", "id": self._next_id, "method": "turn/interrupt", "params": params})
        self._next_id += 1

    def start_turn(
        self,
        thread_id: str,
        prompt_text: str,
        *,
        approval_policy: str | None = None,
        sandbox: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id, "input": [{"type": "text", "text": prompt_text}]}
        if approval_policy:
            params["approvalPolicy"] = approval_policy
        if sandbox:
            # Thread requests take a SandboxMode; turn overrides take a tagged SandboxPolicy.
            policy_types = {
                "workspace-write": "workspaceWrite",
                "read-only": "readOnly",
                "danger-full-access": "dangerFullAccess",
            }
            if sandbox not in policy_types:
                raise ValueError(f"Unsupported Codex sandbox mode: {sandbox!r}")
            params["sandboxPolicy"] = {"type": policy_types[sandbox]}
        if self._seat_id:
            params.update(self._seat_params())
            params["sandboxPolicy"] = {"type": "externalSandbox", "networkAccess": "restricted"}
        for attempt in range(2):
            if self._seat_id:
                self._require_ready(self._seat_id)
            self.last_assistant_text = self.last_error_message = self.last_turn_id = ""
            self._turn_thread_id = thread_id
            self.last_error_info = None
            self._item_progress = False
            self._turn_errors.clear()
            try:
                return self._run_turn(thread_id, params)
            except _TurnFailed:
                if attempt or not self._retryable_disconnect():
                    raise
                time.sleep(2.0)

    def _run_turn(self, thread_id: str, params: dict[str, Any]) -> dict[str, Any]:
        event_start = len(self.events)
        resp = self.request("turn/start", params)
        if "error" in resp:
            self._note_turn_error(resp["error"])
            raise _TurnFailed(f"Codex turn/start failed: {resp['error']}")
        res = dict(resp.get("result") or {})
        turn_obj = res.get("turn") if isinstance(res.get("turn"), dict) else {}
        self.last_turn_id = str(turn_obj.get("id") or res.get("turnId") or "")
        self._wait_turn(thread_id, self.last_turn_id, event_start)
        if self.last_assistant_text and "text" not in res:
            res["text"] = self.last_assistant_text.strip()
        return res

    def compact(self, thread_id: str) -> None:
        event_start = len(self.events)
        resp = self.request("thread/compact/start", {"threadId": thread_id})
        if "error" in resp:
            raise RuntimeError(f"Codex compaction request failed: {resp['error']}")
        self._wait_turn(thread_id, "", event_start)

    def _turn_events(self, event_start: int):
        yield from self.events[event_start:]
        while True:
            raw = self._stdout.readline()
            if raw == "":
                raise RuntimeError("Codex app-server closed before turn completion")
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except json.JSONDecodeError:
                continue
            self._log_msg("in", msg)
            if not isinstance(msg, dict):
                continue
            if "id" in msg and "method" in msg and "result" not in msg and "error" not in msg:
                self._handle_server_request(msg)
                continue
            self._record_event(msg)
            yield msg

    def _wait_turn(self, thread_id: str, turn_id: str, event_start: int) -> None:
        for msg in self._turn_events(event_start):
            if msg.get("method") in ("turn/completed", "turn/failed", "turn/cancelled"):
                event = msg.get("params") or {}
                if event.get("threadId") and event["threadId"] != thread_id:
                    continue
                completed = event.get("turn") or {}
                if completed.get("id") and turn_id and completed["id"] != turn_id:
                    continue
                status = completed.get("status") or msg["method"].split("/")[-1]
                if status != "completed":
                    if status != "failed":
                        raise RuntimeError(f"Codex turn {status}")
                    for item in completed.get("items") or []:
                        self._record_item(item)
                    error = completed.get("error") or event.get("error") or {}
                    self._note_turn_error(error)
                    detail = self.last_error_info
                    if isinstance(detail, dict):
                        reason, data = next(iter(detail.items()), ("", {}))
                        code = data.get("httpStatusCode") if isinstance(data, dict) else None
                        if code == 401:
                            raise RuntimeError("Codex API HTTP 401 Unauthorized: model provider rejected the credentials")
                        detail = f"{reason} (HTTP {code})" if code else reason
                    reason = ": ".join(filter(None, (detail, self.last_error_message)))
                    raise _TurnFailed(f"Codex turn {status}" + (f": {reason}" if reason else ""))
                return


def preseed_codex_thread(bin_path: str, real_wt: Path, name: str, c_home: Path) -> str:
    """Pre-create a persisted Codex thread via `codex app-server` before opening the GUI deep link."""
    proc = subprocess.Popen(
        [bin_path, "app-server", "--listen", "stdio://"],
        cwd=str(real_wt), env=worker_sandbox.worker_env(os.environ, {"CODEX_HOME": str(c_home)}),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        client = CodexAppServerClient(proc.stdin, proc.stdout)
        client.initialize()
        tid = client.open_thread(real_wt, persist_extended_history=True)
        if tid and name:
            try:
                client.set_thread_name(tid, name)
            except Exception:
                pass
        return tid
    finally:
        try:
            wait_for_stdio_exit(proc, timeout=5)
        except subprocess.TimeoutExpired:
            pass
        finally:
            close_process_pipes(proc)


def run_codex_headless_turn(
    workspace: Path,
    worktree: Path,
    brief: str,
    session_id: str,
    native_session_id: str,
    resume_id: str | None,
    cmd: list[str],
    env: dict[str, str],
    log_path: Path,
    *,
    model: str | None = None,
) -> int:
    from .session_store import update_session

    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as lf, ExitStack() as cleanup:
        proc = subprocess.Popen(
            cmd, cwd=str(worktree), env=worker_sandbox.worker_env(os.environ, env),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        cleanup.callback(close_process_pipes, proc)
        try:
            assert proc.stdin is not None and proc.stdout is not None
            client = CodexAppServerClient(proc.stdin, proc.stdout, log_stream=lf)
            client.initialize()
            thread_id = client.open_thread(worktree, resume_id=resume_id, model=model)
            if thread_id:
                update_session(workspace, session_id, native_session_id=thread_id)
            client.start_turn(thread_id or native_session_id, brief)
        finally:
            rc = wait_for_stdio_exit(proc, timeout=10)
            if proc.stderr is not None and (err_txt := proc.stderr.read()):
                lf.write(json.dumps({"event": "stderr", "text": err_txt}) + "\n")
        return int(rc)
