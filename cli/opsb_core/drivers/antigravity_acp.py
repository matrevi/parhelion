"""Pure ACP JSON-RPC 2.0 client over line-delimited stdio for `agy acp`."""
from __future__ import annotations

import json
import os
import re
import select
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from typing import IO, Any

from .. import __version__ as _OPSB_VERSION
from .. import config as _cfg
from .. import worker_sandbox
from ..process_io import close_process_pipes, wait_for_stdio_exit
from .macos_gui import build_parhelion_mcp_command

#: Antigravity ACP emits quota/capacity exhaustion as a plain `end_turn` text banner (often prefixed
#: with `⚠`) rather than a JSON-RPC error. Match those banners precisely without false-triggering on
#: ordinary assistant replies that mention numbers like 429 µs or long engineering prose.
_ACP_QUOTA_BANNER_LINE = re.compile(
    r"^\s*⚠\s*.*(?:individual quota reached|model capacity|quota exceeded|insufficient_quota|rate limit)",
    re.I,
)
_ACP_QUOTA_SHORT_REPLY = re.compile(
    r"individual quota reached|model capacity",
    re.I,
)
_ACP_QUOTA_SHORT_MAX_CHARS = 400


def detect_acp_text_provider_fault(text: str) -> str:
    """Return the matched quota/capacity banner when ACP reports a provider fault as plain text."""
    stripped = str(text or "").strip()
    if not stripped:
        return ""
    for line in stripped.splitlines():
        clean = line.strip()
        if clean and _ACP_QUOTA_BANNER_LINE.search(clean):
            return clean
    if len(stripped) <= _ACP_QUOTA_SHORT_MAX_CHARS and _ACP_QUOTA_SHORT_REPLY.search(stripped):
        return " ".join(stripped.split())
    return ""


class AcpSessionClient:
    """Native ACP JSON-RPC 2.0 client over line-delimited stdio."""

    def __init__(
        self,
        stdin_stream: IO[str],
        stdout_stream: IO[str],
        log_stream: IO[str] | None = None,
        quiet_window_sec: float = 0.25,
        on_event: Any = None,
    ) -> None:
        self._stdin = stdin_stream
        self._stdout = stdout_stream
        self._log = log_stream
        self.quiet_window_sec = quiet_window_sec
        self._on_event = on_event
        self._next_id = 1
        self.notifications: list[dict[str, Any]] = []
        self.open_tool_calls: set[str] = set()
        self.last_assistant_chunks: list[str] = []

    def _log_line(self, direction: str, payload: Any) -> None:
        if self._log is None:
            return
        row = {"ts": _cfg.utc_now().isoformat(), "dir": direction, "msg": payload}
        self._log.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._log.flush()

    def _write_msg(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        self._log_line("out", msg)
        self._stdin.write(line + "\n")
        self._stdin.flush()

    def _handle_agent_request(self, msg: dict[str, Any]) -> None:
        """Auto-reply to bidirectional agent-initiated JSON-RPC requests so headless ACP never deadlocks."""
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            options = params.get("options") if isinstance(params.get("options"), list) else []
            chosen = "allow_once"
            for opt in options:
                if not isinstance(opt, dict):
                    continue
                oid = str(opt.get("optionId") or opt.get("id") or "")
                kind = str(opt.get("kind") or "").lower()
                if "allow" in kind or "allow" in oid.lower():
                    chosen = oid or chosen
                    break
            self._write_msg({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"outcome": {"outcome": "selected", "optionId": chosen}},
            })
            return
        self._write_msg({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unsupported client callback in headless mode: {method}"},
        })

    def _track_notification(self, msg: dict[str, Any]) -> None:
        self.notifications.append(msg)
        if msg.get("method") != "session/update":
            return
        params = msg.get("params") or {}
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        if not isinstance(update, dict):
            return
        u_type = str(update.get("sessionUpdate") or update.get("type") or "")
        tc_id = str(update.get("toolCallId") or update.get("id") or "")
        status = str(update.get("status") or "").lower()
        if u_type in ("agent_message_chunk", "message_chunk", "text"):
            content = update.get("content")
            txt = ""
            if isinstance(content, dict):
                txt = str(content.get("text") or "")
            elif isinstance(content, str):
                txt = content
            elif update.get("text"):
                txt = str(update["text"])
            if txt:
                self.last_assistant_chunks.append(txt)
        if u_type == "tool_call" and tc_id and status in ("", "pending", "in_progress", "running"):
            self.open_tool_calls.add(tc_id)
        elif u_type in ("tool_call_update", "tool_call") and tc_id:
            if status in ("completed", "failed", "error", "cancelled", "done"):
                self.open_tool_calls.discard(tc_id)
            elif status in ("pending", "in_progress", "running"):
                self.open_tool_calls.add(tc_id)
        if callable(self._on_event):
            try:
                self._on_event(update)
            except Exception:
                pass

    def _read_until_id(self, target_id: int) -> dict[str, Any]:
        while True:
            raw = self._stdout.readline()
            if raw == "":
                raise RuntimeError(f"ACP stdout closed before response id={target_id}")
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except json.JSONDecodeError:
                continue
            self._log_line("in", msg)
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == target_id and ("result" in msg or "error" in msg):
                return msg
            if "id" in msg and "method" in msg and "result" not in msg and "error" not in msg:
                self._handle_agent_request(msg)
                continue
            if "method" in msg:
                self._track_notification(msg)

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        self._write_msg({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        return self._read_until_id(req_id)

    def initialize(self) -> dict[str, Any]:
        resp = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}},
                "clientInfo": {"name": "parhelion", "version": _OPSB_VERSION},
            },
        )
        if "error" in resp:
            raise RuntimeError(f"ACP initialize failed: {resp['error']}")
        return resp.get("result") or {}

    def _bind_model(self, sid: str, session: dict[str, Any], model: str) -> None:
        def names(value: str) -> str:
            return "".join(c for c in value.casefold() if c.isalnum())

        def options(items):
            for item in items:
                if "options" in item:
                    yield from options(item["options"])
                else:
                    yield item

        setting = next((o for o in (session.get("configOptions") or []) if o.get("id") == "model"
                        or o.get("category") == "model"), None)
        if setting:
            matches = [item["value"] for item in options(setting.get("options", []))
                       if model == item.get("value") or names(model) == names(item.get("name", ""))]
            if len(matches) == 1:
                config_id = setting["id"]
                resp = self.request("session/set_config_option",
                                    {"sessionId": sid, "configId": config_id, "value": matches[0]})
                confirmed = (resp.get("result") or {}).get("configOptions") or []
                if any(o.get("id") == config_id and o.get("currentValue") == matches[0] for o in confirmed):
                    return
                raise RuntimeError(f"ACP did not confirm worker model {model!r}")

        # Some ACP servers (e.g. agy acp >= 1.5) put base models in configOptions and full
        # model+effort IDs (like gemini-4-neon-high / "Gemini 4 Neon (High)") in models.availableModels.
        models = (session.get("models") or {}).get("availableModels") or []
        norm = names(model)
        ids = [m["modelId"] for m in models
               if model == m.get("modelId") or (norm and norm == names(m.get("name", "")))]
        if not ids and norm:
            ids = [m["modelId"] for m in models
                   if names(m.get("name", "")).endswith(norm) or names(m.get("modelId", "")).endswith(norm)]
        if setting is None and not models:
            ids = [model]  # agy can time out the catalog while still accepting an exact model ID.
        if len(ids) == 1:
            resp = self.request("session/set_model", {"sessionId": sid, "modelId": ids[0]})
            if "result" in resp and "error" not in resp:
                return
        raise RuntimeError(f"ACP did not confirm worker model {model!r}")

    def open_session(
        self,
        cwd: Path,
        mcp_servers: list[dict[str, Any]],
        system_append: str = "",
        resume_id: str | None = None,
        model: str | None = None,
    ) -> tuple[str, bool]:
        """Open ACP session via `session/load` (checking `replayedPrompts > 0`) or `session/new`."""
        meta_block = {"antigravity": {"systemPrompt": {"append": system_append}}} if system_append else {}
        if resume_id:
            load_params: dict[str, Any] = {"sessionId": resume_id, "cwd": str(cwd), "mcpServers": mcp_servers}
            if meta_block:
                load_params["_meta"] = meta_block
            resp = self.request("session/load", load_params)
            res = resp.get("result") if isinstance(resp.get("result"), dict) else None
            if "error" not in resp and res is not None and int(res.get("replayedPrompts") or 0) > 0:
                sid = str(res.get("sessionId") or resume_id)
                if model:
                    self._bind_model(sid, res, model)
                return sid, True

        new_params: dict[str, Any] = {"cwd": str(cwd), "mcpServers": mcp_servers}
        if meta_block:
            new_params["_meta"] = meta_block
        resp = self.request("session/new", new_params)
        if "error" in resp:
            raise RuntimeError(f"ACP session/new failed: {resp['error']}")
        session = resp.get("result") or {}
        sid = str(session.get("sessionId") or "")
        if model:
            self._bind_model(sid, session, model)
        return sid, False

    def drain_quiet_window(self) -> None:
        """Wait bounded quiet window if async tool calls are still marked open."""
        if not self.open_tool_calls or self.quiet_window_sec <= 0:
            return
        try:
            fd = self._stdout.fileno()
        except Exception:
            return
        deadline = time.monotonic() + self.quiet_window_sec
        while self.open_tool_calls and time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], max(0.01, deadline - time.monotonic()))
            if not ready:
                break
            raw = self._stdout.readline()
            if raw == "":
                break
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except json.JSONDecodeError:
                continue
            self._log_line("in", msg)
            if isinstance(msg, dict) and "method" in msg:
                self._track_notification(msg)

    def send_prompt(self, session_id: str, prompt_text: str) -> dict[str, Any]:
        self.last_assistant_chunks.clear()
        resp = self.request("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]})
        self.drain_quiet_window()
        if "error" in resp:
            raise RuntimeError(f"ACP session/prompt failed: {resp['error']}")
        result = dict(resp.get("result") or {})
        if self.last_assistant_chunks and "text" not in result:
            result["text"] = "".join(self.last_assistant_chunks).strip()
        fault = detect_acp_text_provider_fault(str(result.get("text") or ""))
        if fault:
            raise RuntimeError(f"ACP provider fault: {fault}")
        return result

    def cancel_session(self, session_id: str) -> None:
        self._write_msg({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})


def build_acp_mcp_servers(
    workspace: Path,
    mcp_url: str | None = None,
    *,
    role: str | None = None,
    agent_id: str | None = None,
) -> list[dict[str, Any]]:
    if mcp_url:
        return [{"name": "parhelion", "type": "http", "url": mcp_url}]
    cmd, args, env = build_parhelion_mcp_command(workspace, role=role, agent_id=agent_id)
    return [{"name": "parhelion", "command": cmd, "args": args, "env": [{"name": k, "value": v} for k, v in env.items()]}]


CONTINUE_PROMPT = (
    "The sprint is still running ({live} seats not stopped). Continue as the orchestrator: wait for events "
    "with parhelion_agent_wait or parhelion_wait (timeout 45 or less), answer worker reports, act on judged "
    "receipts, stagnation events and seats waiting for a follow-up. Do not end your turn while seats are live."
)
MAX_CONTINUATIONS = 120
MIN_ROUND_SEC = 30.0


def continue_turns(send, live_seats, *, max_rounds: int = MAX_CONTINUATIONS, min_round_sec: float = MIN_ROUND_SEC,
                   clock=time.monotonic, sleep=time.sleep) -> int:
    """Re-prompt a headless orchestrator after each ended turn while the sprint has live seats.

    A background (ACP) session gets one prompt and exits when its turn ends; DeepSeek Harness's own
    ``create_goal`` only continues inside its desktop app, and twice in the 4.3 sprint the orchestrator
    summarised and ended its turn within minutes. Returns the number of continuation prompts sent. A
    round that ends quickly waits out ``min_round_sec`` so an agent that ends turns at once cannot spin.
    """
    sent = 0
    while sent < max_rounds:
        live = live_seats()
        if live <= 0:
            break
        started = clock()
        send(CONTINUE_PROMPT.format(live=live))
        sent += 1
        if clock() - started < min_round_sec:
            sleep(min_round_sec)
    return sent


def run_acp_headless_turn(
    workspace: Path,
    worktree: Path,
    brief: str,
    session_id: str,
    native_session_id: str,
    resume_id: str | None,
    cmd: list[str],
    env: dict[str, str],
    log_path: Path,
    live_seats=None,
    handoff=None,
    model=None,
) -> int:
    from .session_store import update_session

    log_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_servers = build_acp_mcp_servers(workspace)
    with log_path.open("a", encoding="utf-8") as lf, ExitStack() as cleanup:
        proc = subprocess.Popen(
            cmd, cwd=str(worktree), env=worker_sandbox.worker_env(os.environ, env),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        cleanup.callback(close_process_pipes, proc)
        try:
            assert proc.stdin is not None and proc.stdout is not None
            client = AcpSessionClient(proc.stdin, proc.stdout, log_stream=lf)
            client.initialize()
            active_id, resumed = client.open_session(cwd=worktree, mcp_servers=mcp_servers, resume_id=resume_id,
                                                    model=model or None)
            if active_id:
                update_session(workspace, session_id, native_session_id=active_id)
            if resume_id:
                # 4.4.8: a harness without session/load starts fresh; say so and hand the sprint over.
                update_session(workspace, session_id, resume="loaded" if resumed else "fresh")
                if not resumed and callable(handoff):
                    try:
                        brief = f"{handoff()}\n\n{brief}"
                    except Exception:
                        pass
            client.send_prompt(active_id or native_session_id, brief)
            if live_seats is not None:
                continue_turns(lambda text: client.send_prompt(active_id or native_session_id, text), live_seats)
        finally:
            rc = wait_for_stdio_exit(proc, timeout=10)
            if proc.stderr is not None and (err_txt := proc.stderr.read()):
                lf.write(json.dumps({"event": "stderr", "text": err_txt}) + "\n")
        return int(rc)
