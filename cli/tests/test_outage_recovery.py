"""4.4.8: a provider outage recovers once its suspension is lifted; a failed resume hands the sprint over.

In the 2026-11-27 run the DeepSeek balance ran out at 03:49: the background orchestrator died on
Insufficient Balance without suspending the driver, lifting the suspension woke nothing, and the
relaunch with --resume fell back to a fresh session that knew nothing of the sprint.
"""
from __future__ import annotations

import fcntl
import io
import json
import os
import select
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

from opsb_core.agents.bus_store import AgentBusStore  # noqa: E402
from opsb_core.agents import outbox, provider_health  # noqa: E402
from opsb_core.agents.manager import SUSPENDED_ERROR, AgentMeshManager  # noqa: E402
from opsb_core.drivers import antigravity_acp, registry, session_store  # noqa: E402
from opsb_core.drivers.base import ORCHESTRATOR_PROBLEM, SessionRecord  # noqa: E402
from opsb_core.drivers.brief import orchestrator_handoff  # noqa: E402


def _ws(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "ph"))
    ws = tmp_path / "contest"
    ws.mkdir()
    return ws


def _orchestrator(ws: Path, sid: str, status: str, fault: str = "", updated: str = "2026-11-27T03:49:22") -> None:
    session_store.save_session(ws, SessionRecord(
        session_id=sid, driver="deepseek", workspace=str(ws), problem=ORCHESTRATOR_PROBLEM, worktree=str(ws),
        native_session_id=f"native-{sid}", status=status, pid=None, created_at=updated, updated_at=updated,
        brief_preview="", launch_mode="background", fault=fault))


def test_lifting_a_suspension_wakes_the_seats_the_outage_stopped(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    store = AgentBusStore(ws)
    for aid, status, error in (("dee-susp01", "error", SUSPENDED_ERROR),
                               ("dee-fault1", "error", "ACP session/prompt failed: Insufficient Balance"),
                               ("dee-admin1", "stopped", SUSPENDED_ERROR),
                               ("dee-crash1", "error", "Traceback: KeyError"),
                               ("cod-susp01", "error", SUSPENDED_ERROR)):
        store.create_agent({"agent_id": aid, "driver": "codex" if aid.startswith("cod") else "deepseek",
                            "problem": "Op", "worktree": str(ws)})
        store.update_agent(aid, status=status, error=error)
    mgr = AgentMeshManager()
    mgr.suspend_driver(ws, "deepseek", "Insufficient Balance")
    sent: list[str] = []
    monkeypatch.setattr(mgr, "send_message", lambda _ws, aid, _msg, **_kw: sent.append(aid))
    monkeypatch.setattr(registry, "launch_problem_session", lambda *a, **k: {"session": {}})
    assert mgr.clear_driver_suspension(ws, "deepseek") is True
    assert sorted(sent) == ["dee-fault1", "dee-susp01"]  # never a stopped seat, a crash or another driver
    assert sorted(mgr.last_outage_resume["resumed_seats"]) == sorted(sent)


def test_a_failed_orchestrator_is_relaunched_once_with_resume(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    _orchestrator(ws, "deepseek-old", "failed", fault="provider")
    launches: list[dict] = []
    monkeypatch.setattr(registry, "launch_problem_session",
                        lambda w, p, **k: launches.append({"problem": p, **k}) or {"session": {"session_id": "deepseek-new"}})
    mgr = AgentMeshManager()
    for _ in range(2):
        mgr.suspend_driver(ws, "deepseek", "Insufficient Balance")
        mgr.clear_driver_suspension(ws, "deepseek")
    assert len(launches) == 1
    assert launches[0]["resume_id"] == "native-deepseek-old" and launches[0]["mode"] == "background"
    assert launches[0]["driver_kind"] == "deepseek" and "only the administrator ends it" in launches[0]["goal"]
    assert session_store.get_session(ws, "deepseek-old").fault == "provider-resumed"


def test_no_relaunch_while_an_orchestrator_runs_or_after_a_plain_failure(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    _orchestrator(ws, "deepseek-crash", "failed", fault="")
    launches: list = []
    monkeypatch.setattr(registry, "launch_problem_session", lambda *a, **k: launches.append(k) or {"session": {}})
    mgr = AgentMeshManager()
    assert mgr.clear_driver_suspension(ws, "deepseek") is False
    assert not (session_store.resolve_workspace_state_dir(ws) / "driver_suspensions.lock").exists()
    mgr.suspend_driver(ws, "deepseek", "x")
    mgr.clear_driver_suspension(ws, "deepseek")
    _orchestrator(ws, "deepseek-old", "failed", fault="provider", updated="2026-11-27T03:50:00")
    _orchestrator(ws, "deepseek-live", "running", updated="2026-11-27T03:40:00")
    mgr.suspend_driver(ws, "deepseek", "x")
    mgr.clear_driver_suspension(ws, "deepseek")
    assert launches == []


def test_a_provider_fault_of_the_background_orchestrator_suspends_its_driver(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    _orchestrator(ws, "deepseek-old", "running")
    session_store.update_session(ws, "deepseek-old", pid=4242)
    job = tmp_path / "job.json"
    job.write_text(json.dumps({
        "driver": "deepseek", "workspace": str(ws), "worktree": str(ws), "problem": ORCHESTRATOR_PROBLEM,
        "session_id": "deepseek-old", "native_session_id": "native-deepseek-old", "cmd": [], "env": {},
        "brief": "Test", "log_path": str(tmp_path / "worker.jsonl"),
    }), encoding="utf-8")
    program = """
import sys
from pathlib import Path
from opsb_core.drivers import registry

class FailedDriver:
    def _execute_headless_turn(self, **_kwargs):
        raise RuntimeError('ACP session/prompt failed: Insufficient Balance (request_id: 1)')

registry.get_driver = lambda _: FailedDriver()
assert registry._run_worker_job(Path(sys.argv[1])) == 1
assert 'opsb_core.agents.manager' not in sys.modules
"""
    subprocess.run([sys.executable, "-c", program, str(job)], cwd=ws, check=True, capture_output=True,
                   env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}, timeout=15)
    rec = session_store.get_session(ws, "deepseek-old")
    assert rec.status == "failed" and rec.pid is None and rec.fault == "provider"
    assert "Insufficient Balance" in rec.error
    mgr = AgentMeshManager()
    assert mgr.driver_suspended(ws, "deepseek")
    assert not mgr.suspend_driver(ws, "deepseek", "Insufficient Balance")["new"]
    store = AgentBusStore(ws)
    events = outbox.list_outbox(store)
    assert len(events) == 1 and events[0]["category"] == "PROVIDER_DEGRADED"
    assert len(store.list_messages(agent_id="platform", strategic_only=True)) == 1


def test_provider_add_and_clear_share_the_workspace_lock_between_processes(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    provider_health.suspend(ws, "claude", reason="billing")
    provider_health.suspend(ws, "codex", reason="billing")
    lock_path = session_store.resolve_workspace_state_dir(ws) / "driver_suspensions.lock"
    program = """
import sys
from pathlib import Path
from opsb_core.agents import provider_health

flock = provider_health.fcntl.flock
def report_contention(fd, op):
    try:
        flock(fd, op | provider_health.fcntl.LOCK_NB)
    except BlockingIOError:
        print('blocked', flush=True)
        flock(fd, op)
    else:
        print('unlocked', flush=True)

provider_health.fcntl.flock = report_contention
workspace = Path.cwd()
if sys.argv[1] == 'suspend':
    provider_health.suspend(workspace, 'deepseek', model='Flash', reason='429 quota exceeded')
else:
    assert provider_health.clear(workspace, 'claude') == ('claude', '')
"""
    with ExitStack() as stack:
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            processes = [stack.enter_context(subprocess.Popen(
                [sys.executable, "-c", program, operation], cwd=ws, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            )) for operation in ("suspend", "clear")]
            for proc in processes:
                assert select.select([proc.stdout], [], [], 10)[0]
                assert proc.stdout.readline() == b"blocked\n"
            assert set(provider_health.read(ws)) == {"claude", "codex"}
        for proc in processes:
            _, stderr = proc.communicate(timeout=10)
            assert proc.returncode == 0, stderr.decode(errors="replace")
    rows = provider_health.read(ws)
    assert set(rows) == {"codex", "deepseek:Flash"}
    assert rows["deepseek:Flash"]["model"] == "Flash"


class _FakeClient:
    prompts: list[str] = []

    def __init__(self, *_a, **_k):
        pass

    def initialize(self):
        pass

    def open_session(self, **_k):
        return "new-sid", False

    def send_prompt(self, _sid, text):
        _FakeClient.prompts.append(text)


class _FakeProc:
    def __init__(self, *_a, **_k):
        self.stdin, self.stdout, self.stderr = io.StringIO(), io.StringIO(), io.StringIO()

    def wait(self, timeout=None):
        return 0


def test_a_fresh_session_after_a_failed_load_gets_the_handoff(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    _orchestrator(ws, "deepseek-new", "running")
    monkeypatch.setattr(antigravity_acp, "AcpSessionClient", _FakeClient)
    monkeypatch.setattr(antigravity_acp.subprocess, "Popen", _FakeProc)
    monkeypatch.setattr(antigravity_acp, "build_acp_mcp_servers", lambda _ws: [])
    _FakeClient.prompts = []
    antigravity_acp.run_acp_headless_turn(ws, ws, "BRIEF", "deepseek-new", "native", "old-native", ["dsh"], {},
                                          tmp_path / "log.jsonl", handoff=lambda: "HANDOFF")
    assert _FakeClient.prompts == ["HANDOFF\n\nBRIEF"]
    assert session_store.get_session(ws, "deepseek-new").resume == "fresh"


def test_the_handoff_counts_seats_and_open_questions_without_bodies(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    store = AgentBusStore(ws)
    for aid, status in (("dee-a00001", "working"), ("dee-a00002", "idle"), ("dee-a00003", "stopped")):
        store.create_agent({"agent_id": aid, "driver": "deepseek", "problem": "OpA", "worktree": str(ws)})
        store.update_agent(aid, status=status)
    store.append_message("dee-a00001", "worker_to_orch", "question", "SECRET LEDGER TEXT", priority="strategic")
    text = orchestrator_handoff(ws)
    assert "could not be reloaded" in text and "OpA: 2 seats" in text
    assert "Unacknowledged worker questions: 1 (dee-a00001)" in text and "SECRET" not in text
    assert len(text.encode("utf-8")) <= 1200


def test_the_orchestrator_session_binds_the_configured_model(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    _orchestrator(ws, "deepseek-new", "running")
    seen: dict = {}

    class _Client(_FakeClient):
        def open_session(self, **kw):
            seen.update(kw)
            return "sid", False

    monkeypatch.setattr(antigravity_acp, "AcpSessionClient", _Client)
    monkeypatch.setattr(antigravity_acp.subprocess, "Popen", _FakeProc)
    monkeypatch.setattr(antigravity_acp, "build_acp_mcp_servers", lambda _ws: [])
    antigravity_acp.run_acp_headless_turn(ws, ws, "BRIEF", "deepseek-new", "native", None, ["dsh"], {},
                                          tmp_path / "log.jsonl", model="glm-5.4")
    assert seen["model"] == "glm-5.4"
