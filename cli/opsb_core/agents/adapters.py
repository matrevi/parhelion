"""Persistent multi-turn headless worker process adapters with strict worker-role MCP isolation."""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import IO, Any, Callable

from .. import config as _cfg
from .. import worker_boundary, worker_sandbox
from ..worker_access import READONLY_ROLES, prepare_worker_command
from ..drivers.antigravity_acp import AcpSessionClient, build_acp_mcp_servers
from ..drivers.base import resolve_parhelion_home, resolve_workspace_state_dir
from ..drivers.brief import _local_commit_sha, resolve_board_champion_sha
from ..drivers.claude_driver import ClaudeStreamJsonClient, coerce_claude_uuid
from ..drivers.codex_appserver import CodexAppServerClient, render_codex_config_toml
from ..drivers.macos_gui import write_mcp_json_file
from ..drivers.registry import get_driver, worker_model
from ..ledger import checkpoint as ledger_checkpoint, seed as ledger_seed, seed_min
from ..ledger.handoff import HANDOFF_PROMPT
from ..process_io import close_process_pipes, close_stream
from ..tool_names import unwrap_parhelion_tool
from .ownership import owned_groups, reap_groups
from .seat_environment import SeatEnvironment, mapped_worktree

EventCallback = Callable[[str, str], None]

COMPACT_SEED_ACK_GUARD = (
    "\n[Compaction checkpoint only: do not call tools, edit files, or run commands in this turn. "
    "Reply 'ACK' and await the next prompt.]"
)


_MCP_DUP_PREFIX_RE = re.compile(r"^(?:Run\s+)?mcp_+(?P<srv>[A-Za-z0-9-]+)_+(?=(?P=srv)_)", re.IGNORECASE)
_ACP_SESSION_NOT_FOUND = re.compile(r"not_found \(code 404\)|requested entity was not found", re.IGNORECASE)


def _clean_tool_label(raw: Any) -> str:
    """Display concise Parhelion names and remove repeated MCP server wrappers."""
    text = str(raw or "").strip()
    label = unwrap_parhelion_tool(text)
    return _MCP_DUP_PREFIX_RE.sub("", label).removeprefix("parhelion_")


def emit_context(used: Any, size: Any, callback: EventCallback) -> None:
    """Report context usage as a percentage, then absolute tokens and the reported window size."""
    if isinstance(used, int) and used >= 0 and isinstance(size, int) and size > 0:
        callback("context", str(min(100, used * 100 // size)))
        callback("context_tokens", str(int(used)))
        callback("context_window", str(int(size)))


def terminate_process_group(proc: subprocess.Popen[Any] | None, pgid: int | None, grace_sec: float = 2.0) -> None:
    """Terminate an entire child process group (`-pgid`) to prevent orphan compiler/test processes."""
    if proc is None and not pgid:
        return
    target_pgid = pgid
    if target_pgid is None and proc is not None:
        try:
            target_pgid = os.getpgid(proc.pid)
        except OSError:
            target_pgid = None
    if target_pgid:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except OSError:
            pass
    elif proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    if proc is not None:
        deadline = time.monotonic() + grace_sec
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            if target_pgid:
                try:
                    os.killpg(target_pgid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass


def worker_runtime_dir(workspace: Path, agent_id: str) -> Path:
    d = resolve_workspace_state_dir(workspace.expanduser().resolve()).parent / "agents" / agent_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _daemon_worker_mcp_url(agent_id: str) -> str | None:
    # Prefer stdio `opsb mcp serve --role worker --agent-id <id>` (proxying to daemon) for universal compatibility
    return None


class BaseWorkerAdapter:
    """Unified persistent worker runtime interface managed by `AgentMeshManager`."""

    def __init__(
        self,
        workspace: Path,
        worktree: Path,
        driver_kind: str,
        agent_id: str,
        log_path: Path,
        *,
        model: str | None = None,
        worktree_mode: str = "isolated",
        role_label: str = "worker",
    ) -> None:
        self.workspace = workspace.expanduser().resolve()
        self.worktree = worktree.expanduser().resolve()
        self.driver_kind = driver_kind
        self.model = (str(model).strip() if model else None) or worker_model(driver_kind)
        self.worktree_mode = str(worktree_mode or "isolated").strip().lower() or "isolated"
        self.role_label = str(role_label or "worker").strip().lower() or "worker"
        self.agent_id = agent_id
        self.log_path = log_path
        self.runtime_dir = worker_runtime_dir(self.workspace, self.agent_id)
        self.proc: subprocess.Popen[str] | None = None
        self.pid: int | None = None
        self.pgid: int | None = None
        self.native_session_id: str = ""
        self._lock = threading.Lock()
        self._closed = False
        self._log_fh: IO[str] | None = None
        self.on_spawn: Callable[[int, int], None] | None = None
        #: 4.2 K: called with the boundary class when a live tool call reaches the platform.
        self.on_boundary: Callable[[str], None] | None = None
        #: Set by the runner before ``compact``: the ledger-backed handoff checks (``ledger.handoff.HandoffSession``).
        self.handoff: Any = None
        #: Set by the manager when it resumes a seat: the seat brief, rebuilt. A driver that cannot reload
        #: the old conversation sends it before the next prompt (``context_lost``).
        self.resume_brief: Callable[[], str] | None = None
        self.context_lost = False

    def _with_resume_brief(self, prompt: str) -> str:
        """Prefix ``prompt`` with the rebuilt seat brief once, after a resume that lost the conversation."""
        if not self.context_lost:
            return prompt
        self.context_lost = False
        try:
            brief = self.resume_brief() if self.resume_brief else ""
        except Exception:
            brief = ""
        return f"{brief.strip()}\n\n{prompt}" if brief.strip() else prompt

    def _spawn_proc(self, cmd: list[str], env: dict[str, str]) -> subprocess.Popen[str]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Worker has been stopped")
            if self.proc is not None and self.proc.poll() is not None:
                close_process_pipes(self.proc)
                close_stream(self._log_fh)
                self._log_fh = None
            return self._launch(cmd, env)

    def _open_rpc_log(self) -> IO[str]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Worker has been stopped")
            self._log_fh = self.log_path.open("a", encoding="utf-8")
            return self._log_fh

    @property
    def is_readonly(self) -> bool:
        return self.worktree_mode == "readonly" or self.role_label in READONLY_ROLES

    @property
    def problem_repo(self) -> Path:
        return self.worktree.parent.parent if self.worktree.parent.name == ".worktrees" else self.worktree

    def _launch(self, cmd: list[str], env: dict[str, str]) -> subprocess.Popen[str]:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        child_env = worker_sandbox.worker_env(os.environ, {**env, "PARHELION_AGENT_ID": self.agent_id})
        if self.driver_kind == "deepseek":
            # DSH filters indexed Git keys from its shell tool but retains COUNT.
            # Use the worker account's normal Git configuration and credential store.
            child_env = {k: v for k, v in child_env.items() if k != "GIT_CONFIG_COUNT"
                         and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
        wrapped_cmd = prepare_worker_command(
            cmd, child_env, self.workspace, self.agent_id,
            worktree_mode=self.worktree_mode,
            role_label=self.role_label,
            repo_dir=self.problem_repo,
            runtime_dir=self.runtime_dir,
        )
        proc = subprocess.Popen(
            wrapped_cmd,
            cwd=str(self.worktree),
            env=child_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            start_new_session=True,
        )
        self.proc = proc
        self.pid = proc.pid
        try:
            self.pgid = os.getpgid(proc.pid)
        except OSError:
            self.pgid = proc.pid
        if self.on_spawn:
            self.on_spawn(self.pid, self.pgid)
        threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True).start()
        return proc

    def _note_boundary(self, categories: list[str]) -> None:
        """Report the most severe live boundary class to the runner (4.2 K, never stops the worker)."""
        if not categories or not callable(self.on_boundary):
            return
        try:
            self.on_boundary(categories[0])
        except Exception:
            pass

    def _drain_stderr(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            with self.log_path.open("a", encoding="utf-8") as lf:
                for line in proc.stderr:
                    s = line.strip()
                    if s:
                        lf.write(json.dumps({"event": "stderr", "text": s}, ensure_ascii=False) + "\n")
                        lf.flush()
        except Exception:
            pass

    def send_turn(self, prompt: str, on_event: EventCallback | None = None) -> str:
        raise NotImplementedError

    def interrupt(self) -> None:
        pass

    def compact(self, checkpoint: str) -> str:
        return ""

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            proc, pgid, log = self.proc, self.pgid, self._log_fh
            self.proc = None
            self.pid = self.pgid = None
            self._log_fh = None
        try:
            if proc is not None and proc.poll() is None:
                terminate_process_group(proc, pgid)
            if pgid:
                reap_groups(self.agent_id, {pgid} & owned_groups({self.agent_id}).get(self.agent_id, set()))
        finally:
            if proc is not None:
                close_process_pipes(proc)
            close_stream(log)


class AcpWorkerAdapter(BaseWorkerAdapter):
    """Persistent ACP v1 stdio adapter for DeepSeek Harness (`dsh --profile acp`) & Antigravity (`agy acp`)."""

    def __init__(
        self, workspace: Path, worktree: Path, driver_kind: str, agent_id: str, log_path: Path,
        *, model: str | None = None, worktree_mode: str = "isolated", role_label: str = "worker",
    ) -> None:
        super().__init__(
            workspace, worktree, driver_kind, agent_id, log_path,
            model=model, worktree_mode=worktree_mode, role_label=role_label,
        )
        self._client: AcpSessionClient | None = None

    def _ensure_started(self, on_event: EventCallback | None) -> AcpSessionClient:
        if self._client is not None and self.proc is not None and self.proc.poll() is None:
            self._client._on_event = lambda u: self._on_update(u, on_event)
            return self._client
        drv = get_driver(self.driver_kind)
        diag = drv.discover()
        if not diag.binary_path:
            raise RuntimeError(f"Driver '{self.driver_kind}' CLI binary not available ({diag.detail})")
        cmd, env = drv.build_launch_command(self.worktree, "", self.agent_id)
        env["PARHELION_MCP_ROLE"] = "worker"
        env["PARHELION_AGENT_ID"] = self.agent_id
        if self.driver_kind == "deepseek":
            env["DSH_PERMISSION_MODE"] = "read-only" if self.is_readonly else "danger-full-access"
        elif self.driver_kind == "antigravity" and "--dangerously-skip-permissions" not in cmd:
            cmd = [*cmd, "--dangerously-skip-permissions"]
        proc = self._spawn_proc(cmd, env)
        assert proc.stdin is not None and proc.stdout is not None
        client = AcpSessionClient(
            proc.stdin, proc.stdout, log_stream=self._open_rpc_log(),
            on_event=lambda u: self._on_update(u, on_event),
        )
        client.initialize()
        mcp_servers = build_acp_mcp_servers(
            self.workspace, mcp_url=_daemon_worker_mcp_url(self.agent_id), role="worker", agent_id=self.agent_id
        )
        requested = self.native_session_id
        sid, loaded = client.open_session(cwd=self.worktree, mcp_servers=mcp_servers,
                                          resume_id=requested or None, model=self.model)
        # DeepSeek Harness has no `session/load`: a resumed seat starts a new conversation.
        self.context_lost = self.context_lost or (bool(requested) and not loaded)
        self.native_session_id = sid or self.native_session_id or self.agent_id
        if on_event and self.model:
            on_event("model", self.model)
        self._client = client
        return client

    def _on_update(self, update: dict[str, Any], on_event: EventCallback | None) -> None:
        """4.2 K boundary check on every ACP update, then the unchanged event forwarding."""
        self._note_boundary(worker_boundary.classify_acp_update(update, worktree=self.worktree,
                                                                agent_id=self.agent_id))
        self._forward_event(update, on_event)

    @staticmethod
    def _forward_event(update: dict[str, Any], on_event: EventCallback | None) -> None:
        if not callable(on_event):
            return
        u_type = str(update.get("sessionUpdate") or update.get("type") or "")
        if u_type == "usage_update":
            emit_context(update.get("used"), update.get("size"), on_event)
        if u_type in ("tool_call", "tool_call_update"):
            tool = _clean_tool_label(update.get("title") or update.get("name") or update.get("toolName") or u_type)
            on_event("tool", tool[:48])

    def send_turn(self, prompt: str, on_event: EventCallback | None = None) -> str:
        try:
            client = self._ensure_started(on_event)
        except Exception:
            self.stop()
            raise
        if not self.native_session_id:
            servers = build_acp_mcp_servers(self.workspace, mcp_url=_daemon_worker_mcp_url(self.agent_id),
                                            role="worker", agent_id=self.agent_id)
            sid, _ = client.open_session(cwd=self.worktree, mcp_servers=servers, model=self.model)
            if not sid:
                raise RuntimeError("ACP did not allocate a new context")
            self.native_session_id = sid

        try:
            res = client.send_prompt(self.native_session_id, self._with_resume_brief(prompt))
            reply = str(res.get("text") or res.get("stopReason") or "Turn completed.")
        except RuntimeError as exc:
            reply = str(exc)
            if not _ACP_SESSION_NOT_FOUND.search(reply):
                raise
        if _ACP_SESSION_NOT_FOUND.search(reply):
            self.native_session_id = ""
            self.context_lost = True
        return reply

    def compact(self, checkpoint: str) -> str:
        # ACP has no universal compact RPC. Seed a new same-model session.
        client = self._client
        if client is None or not self.native_session_id:
            return ""
        old_sid = self.native_session_id
        handoff = client.send_prompt(old_sid, HANDOFF_PROMPT)
        narrative = (handoff.get("text") or "").strip()
        if not narrative and self.handoff is None:
            raise RuntimeError("ACP returned an empty handoff")
        seed = ("Preserve this checkpoint and await the next task.\n" + narrative +
                "\nLast reported result:\n" + checkpoint)
        if self.handoff is not None:
            try:  # checks run in the old session, so a heading repair still has its context (ledger.handoff)
                seed = self.handoff.build_seed(
                    narrative, checkpoint,
                    repair=lambda prompt: str(client.send_prompt(old_sid, prompt).get("text") or "")).text
            except Exception:  # a validator fault must not cost the worker its compaction: keep the plain seed
                pass
        servers = build_acp_mcp_servers(self.workspace, mcp_url=_daemon_worker_mcp_url(self.agent_id),
                                        role="worker", agent_id=self.agent_id)
        sid, _ = client.open_session(cwd=self.worktree, mcp_servers=servers, model=self.model)
        if not sid or sid == self.native_session_id:
            raise RuntimeError("ACP did not allocate a new context")
        self.native_session_id = sid
        if seed.rstrip().endswith((ledger_checkpoint.CHECKPOINT_TAIL, seed_min.CLOSING, ledger_seed.ACTION)):
            seed += COMPACT_SEED_ACK_GUARD
        client.send_prompt(sid, seed)
        return "ACP session continued from a validated stage handoff."

    def interrupt(self) -> None:
        if self._client and self.native_session_id:
            try:
                self._client.cancel_session(self.native_session_id)
            except Exception:
                pass


class CodexWorkerAdapter(BaseWorkerAdapter):
    """Persistent `codex app-server --listen stdio://` worker with isolated per-worker `CODEX_HOME`."""

    def __init__(
        self, workspace: Path, worktree: Path, driver_kind: str, agent_id: str, log_path: Path,
        *, model: str | None = None, worktree_mode: str = "isolated", role_label: str = "worker",
    ) -> None:
        super().__init__(
            workspace, worktree, driver_kind, agent_id, log_path,
            model=model, worktree_mode=worktree_mode, role_label=role_label,
        )
        self._client: CodexAppServerClient | None = None
        self._seat: SeatEnvironment | None = None

    @property
    def _codex_sandbox(self) -> str:
        return "read-only" if self.is_readonly else "workspace-write"

    @property
    def _integrator(self) -> bool:
        return self.role_label == "integrator" or self.worktree.name == "sprint-integrator"

    def _collect_squad_refs(self) -> dict[str, str]:
        from ..services.state_card_ext import receipts_rows

        repo = self.worktree.parent.parent
        problem = repo.name

        def git(*args: str) -> str:
            return subprocess.run(["git", "--no-replace-objects", "-C", str(self.worktree), *args],
                                  capture_output=True, text=True, check=True, timeout=10).stdout.strip()

        head = self._seat.head() if self._seat else git("rev-parse", "HEAD")
        refs = {}
        champion = resolve_board_champion_sha(self.workspace, problem, repo)
        if champion and champion != head:
            refs["board-champion"] = champion
        passes = (r for r in reversed(receipts_rows(self.workspace, problem))
                  if r.get("status") in ("Pass", "Accepted"))
        latest = max(passes, key=lambda r: str(r.get("submitted_at") or r.get("finished_at") or ""), default={})
        passing = _local_commit_sha(repo, latest.get("canonical_sha") or latest.get("sha"))
        if passing and passing not in (champion, head):
            refs["latest-pass"] = passing
        if self._integrator:
            own = git("symbolic-ref", "--short", "HEAD")
            branches = git("for-each-ref", "--sort=refname", "--format=%(refname) %(objectname)",
                           "refs/heads/sprint-*", "refs/remotes/origin/sprint-*")
            for line in branches.splitlines():
                ref, sha = line.split()
                name = ref.rsplit("/", 1)[-1]
                if name == own or not re.fullmatch(r"sprint-(?:(?:impl|race)-[\w.-]+|algorithm|dataflow|solo)",
                                                   name, re.ASCII):
                    continue
                # A private push advances origin's tracking ref while the host worktree stays
                # at its base. Keep the local head unless the published tip is ahead of it.
                local = refs.get(name)
                if local and (local == sha or int(git("rev-list", "--count", f"{sha}..{local}")) > 0):
                    continue
                refs[name] = sha
        return refs

    def _sync_squad_refs(self) -> None:
        if self._seat:
            try:
                self._seat.sync_refs(self.worktree.parent.parent, self._collect_squad_refs())
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                logging.getLogger(__name__).warning("Squad ref sync for %s failed: %s", self.agent_id, exc)

    def _prepare_worker_codex_home(self) -> Path:
        c_home = self.runtime_dir / "codex_home"
        c_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        host_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
        toml_path = c_home / "config.toml"
        toml_path.touch(mode=0o600, exist_ok=True)
        toml_path.chmod(0o600)
        readable_dirs = None
        if self.is_readonly:
            readable_dirs = [self.problem_repo, self.problem_repo / ".worktrees",
                             _cfg.workspace_data_dir(self.workspace) / "bench-specs"]
        toml_path.write_text(
            render_codex_config_toml(self.workspace, role="worker", agent_id=self.agent_id,
                                     host_config=host_home / "config.toml", worktree=self.worktree,
                                     readonly=self.is_readonly, readable_dirs=readable_dirs),
            encoding="utf-8",
        )
        host_auth = host_home / "auth.json"
        worker_auth = c_home / "auth.json"
        if host_auth.is_file() and not worker_auth.exists() and not worker_auth.is_symlink():
            try:
                worker_auth.symlink_to(host_auth)
            except OSError:
                pass
        return c_home

    def _ensure_started(self, on_event: EventCallback | None) -> CodexAppServerClient:
        if self._client is not None and self.proc is not None and self.proc.poll() is None:
            if self._integrator:
                self._sync_squad_refs()
            self._client._on_event = lambda m: self._on_message(m, on_event)
            return self._client
        drv = get_driver("codex")
        diag = drv.discover()
        if not diag.binary_path:
            raise RuntimeError(f"Codex CLI binary not available ({diag.detail})")
        if mapped_worktree(self.workspace, self.worktree):
            self._seat = SeatEnvironment(self.workspace, self.worktree, self.agent_id)
            self._seat.start(diag.binary_path)
            self._sync_squad_refs()
        worker_home = self._prepare_worker_codex_home()
        cmd = [diag.binary_path, "app-server", "--listen", "stdio://"]
        env = {
            "CODEX_HOME": str(worker_home),
            "PARHELION_HOME": str(resolve_parhelion_home()),
            "PARHELION_MCP_ROLE": "worker",
            "PARHELION_AGENT_ID": self.agent_id,
        }
        proc = self._spawn_proc(cmd, env)
        assert proc.stdin is not None and proc.stdout is not None
        client = CodexAppServerClient(
            proc.stdin, proc.stdout, log_stream=self._open_rpc_log(),
            on_event=lambda m: self._on_message(m, on_event),
        )
        if self._seat:
            client.initialize(remote_environment=True)
            client.attach_seat(self._seat.name, self._seat.url, self._seat.token)
        else:
            client.initialize()
        tid = client.open_thread(
            self.worktree, resume_id=self.native_session_id or None,
            approval_policy="never", sandbox=self._codex_sandbox, model=self.model,
        )
        if self._seat:
            from ..mcp.tools import list_tool_schemas, worker_subrole
            role = worker_subrole(self.workspace, self.agent_id) or "worker"
            client.require_worker_tools(tid, {tool["name"] for tool in list_tool_schemas(role)})
        self.native_session_id = tid or self.native_session_id or self.agent_id
        if on_event and self.model:
            on_event("model", self.model)
        self._client = client
        return client

    def _on_message(self, msg: dict[str, Any], on_event: EventCallback | None) -> None:
        """4.2 K boundary check on every Codex item, then the unchanged event forwarding."""
        method = str(msg.get("method") or "")
        if method in ("item/started", "item/completed"):
            item = (msg.get("params") or {}).get("item") if isinstance(msg.get("params"), dict) else {}
            if isinstance(item, dict):
                self._note_boundary(worker_boundary.classify_tool(
                    item.get("type") or item.get("name"), item, worktree=self.worktree, agent_id=self.agent_id))
        self._forward_event(msg, on_event)

    @staticmethod
    def _forward_event(msg: dict[str, Any], on_event: EventCallback | None) -> None:
        if not callable(on_event):
            return
        method = str(msg.get("method") or "")
        if method == "thread/tokenUsage/updated":
            usage = (msg.get("params") or {}).get("tokenUsage") or {}
            emit_context((usage.get("last") or {}).get("totalTokens"), usage.get("modelContextWindow"), on_event)
        if method in ("item/started", "item/completed"):
            item = (msg.get("params") or {}).get("item") if isinstance(msg.get("params"), dict) else {}
            if isinstance(item, dict):
                t = _clean_tool_label(item.get("name") or item.get("type") or "")
                if t:
                    on_event("tool", t[:48])

    def send_turn(self, prompt: str, on_event: EventCallback | None = None) -> str:
        try:
            client = self._ensure_started(on_event)
        except Exception:
            self.stop()
            raise
        if self._seat:
            prompt = ("Your private checkout is /workspace. Commit there and call test with the full "
                      "commit SHA. The platform publishes that SHA to your seat branch before testing it. "
                      "Use worker MCP for evidence, gate previews, queueing and official receipts.\n" + prompt)
        res = client.start_turn(self.native_session_id, prompt, approval_policy="never", sandbox=self._codex_sandbox)
        return str(res.get("text") or "Codex turn completed.")

    def compact(self, checkpoint: str) -> str:
        if self._client is None:
            return ""
        self._client.compact(self.native_session_id)
        if checkpoint.strip():
            # Native compaction keeps recent user messages and drops the worker's reasoning, so the next turn
            # carries the code-built ledger summary ahead of the platform checkpoint instead of relying on it.
            seed = "Preserve this checkpoint and await the next task.\n" + checkpoint
            if self.handoff is not None:
                try:
                    seed = self.handoff.ledger_seed(checkpoint).text
                except Exception:  # keep the plain checkpoint rather than fail the compaction
                    pass
            self._client.start_turn(self.native_session_id, seed, approval_policy="never", sandbox=self._codex_sandbox)
        return "Codex compacted the thread after the stage result."

    def interrupt(self) -> None:
        if self._client and self.native_session_id:
            try:
                self._client.interrupt_turn(self.native_session_id)
            except Exception:
                pass

    def stop(self) -> None:
        super().stop()
        if self._seat is not None:
            self._seat.stop()
            self._seat = None


class ClaudeWorkerAdapter(BaseWorkerAdapter):
    """Persistent `claude -p --input-format stream-json --output-format stream-json` worker with strict worker MCP."""

    def __init__(
        self, workspace: Path, worktree: Path, driver_kind: str, agent_id: str, log_path: Path,
        *, model: str | None = None, worktree_mode: str = "isolated", role_label: str = "worker",
    ) -> None:
        super().__init__(
            workspace, worktree, driver_kind, agent_id, log_path,
            model=model, worktree_mode=worktree_mode, role_label=role_label,
        )
        self.native_session_id = coerce_claude_uuid(agent_id)
        self._has_started_once = False

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self.proc is not None and self.proc.poll() is None:
            return self.proc
        drv = get_driver("claude")
        diag = drv.discover()
        if not diag.binary_path:
            raise RuntimeError(f"Claude Code binary not available ({diag.detail})")
        mcp_cfg = write_mcp_json_file(
            self.runtime_dir / "mcp_config.json", self.workspace, role="worker", agent_id=self.agent_id
        )
        cmd, env = drv.build_launch_command(
            self.worktree, "", self.agent_id,
            resume_id=self.native_session_id if self._has_started_once else None,
            mcp_config_path=mcp_cfg,
        )
        if self.model and "--model" not in cmd:
            cmd = [*cmd, "--model", self.model]
        env["PARHELION_MCP_ROLE"] = "worker"
        env["PARHELION_AGENT_ID"] = self.agent_id
        self._has_started_once = True
        return self._spawn_proc(cmd, env)

    def send_turn(self, prompt: str, on_event: EventCallback | None = None) -> str:
        proc = self._ensure_started()
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(ClaudeStreamJsonClient.encode_user_message(prompt))
        proc.stdin.flush()
        chunks: list[str] = []
        result_text = ""
        with self.log_path.open("a", encoding="utf-8") as lf:
            while True:
                raw = proc.stdout.readline()
                if raw == "":
                    break
                s = raw.strip()
                if not s:
                    continue
                lf.write(s + "\n")
                lf.flush()
                try:
                    ev = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = str(ev.get("type") or "")
                if ev_type == "assistant":
                    msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    for blk in msg_obj.get("content") or []:
                        if not isinstance(blk, dict):
                            continue
                        if blk.get("type") == "text" and blk.get("text"):
                            chunks.append(str(blk["text"]))
                        elif blk.get("type") == "tool_use" and callable(on_event):
                            on_event("tool", str(blk.get("name") or "tool")[:48])
                elif ev_type == "result":
                    if ev.get("result"):
                        result_text = str(ev["result"])
                    if ev.get("is_error"):
                        raise RuntimeError(result_text or "Claude turn failed")
                    break
        return (result_text or "\n".join(chunks)).strip() or "Claude turn completed."

    def interrupt(self) -> None:
        if self.proc is not None and self.proc.poll() is None and self.proc.stdin is not None:
            try:
                ctrl = {"type": "control_request", "request_id": f"int-{int(time.time())}", "request": {"subtype": "interrupt"}}
                self.proc.stdin.write(json.dumps(ctrl) + "\n")
                self.proc.stdin.flush()
            except Exception:
                pass


class CliTurnWorkerAdapter(BaseWorkerAdapter):
    """Per-turn fallback adapter for `gemini` / `pi` with worker-scoped MCP config."""

    def send_turn(self, prompt: str, on_event: EventCallback | None = None) -> str:
        drv = get_driver(self.driver_kind)
        diag = drv.discover()
        if not diag.binary_path:
            raise RuntimeError(f"Driver '{self.driver_kind}' CLI not available ({diag.detail})")
        mcp_cfg = write_mcp_json_file(
            self.runtime_dir / "mcp_config.json", self.workspace, role="worker", agent_id=self.agent_id
        )
        cmd, env = drv.build_launch_command(
            self.worktree, prompt, self.agent_id,
            resume_id=self.native_session_id or None, mcp_config_path=mcp_cfg,
        )
        env["PARHELION_MCP_ROLE"] = "worker"
        env["PARHELION_AGENT_ID"] = self.agent_id
        proc = self._spawn_proc(cmd, env)
        try:
            assert proc.stdout is not None
            out = proc.stdout.read()
            rc = proc.wait()
        finally:
            if proc.poll() is not None:
                close_process_pipes(proc)
        self.native_session_id = self.native_session_id or self.agent_id
        if rc != 0:
            raise RuntimeError(f"{self.driver_kind} exited with rc={rc}: {out[-240:]}")
        return out.strip()[-2000:] or f"{self.driver_kind} turn completed."


def create_worker_adapter(
    workspace: Path,
    worktree: Path,
    driver_kind: str,
    agent_id: str,
    log_path: Path,
    *,
    model: str | None = None,
    worktree_mode: str = "isolated",
    role_label: str = "worker",
) -> BaseWorkerAdapter:
    kind = driver_kind.strip().lower()
    kw = {"model": model, "worktree_mode": worktree_mode, "role_label": role_label}
    if kind in ("deepseek", "antigravity"):
        return AcpWorkerAdapter(workspace, worktree, kind, agent_id, log_path, **kw)
    if kind == "codex":
        return CodexWorkerAdapter(workspace, worktree, kind, agent_id, log_path, **kw)
    if kind == "claude":
        return ClaudeWorkerAdapter(workspace, worktree, kind, agent_id, log_path, **kw)
    return CliTurnWorkerAdapter(workspace, worktree, kind, agent_id, log_path, **kw)
