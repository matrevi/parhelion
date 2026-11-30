"""Regression tests for Parhelion v5.0.5 efficiency & reliability fixes.

Covers:
1. P0: Seated worker ``parhelion_squad(recipient="all")`` scopes to same-problem mates only,
   preserving workspace-wide fan-out for the orchestrator and unseated workspace-level roles.
2. P0: Gemini 4 Neon ``Individual quota reached`` / ``model capacity`` detection in
   ``PROVIDER_FAULT`` and ``AcpSessionClient.send_prompt()`` without false-triggering on normal turns.
3. P1: Skipping boundary compaction on ``squad_turn`` and lightweight ``build`` / ``probe`` test
   completions, plus verifying ``agents.compact_tokens`` and ``agents.compact_floor_percent``.
4. ``parhelion_test`` with ``force_rerun=True`` + ``reason`` propagating ``remeasure=True``.
"""
from __future__ import annotations

import io
import json
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.agents import compact_window, peer
from opsb_core.agents.adapters import BaseWorkerAdapter, emit_context
from opsb_core.agents.bus_store import AgentBusStore
from opsb_core.agents.manager import (
    PROVIDER_FAULT,
    AgentMeshManager,
    _WorkerRunner,
    compact_threshold,
)
from opsb_core.drivers.antigravity_acp import AcpSessionClient, detect_acp_text_provider_fault
from opsb_core.mcp import handlers_bench
from opsb_core.mcp.tools import call_tool


class _StubAdapter(BaseWorkerAdapter):
    def __init__(self, workspace: Path, worktree: Path, driver_kind: str, agent_id: str, log_path: Path) -> None:
        super().__init__(workspace, worktree, driver_kind, agent_id, log_path)
        self.turns: list[str] = []
        self.compactions: list[str] = []

    def send_turn(self, prompt: str, on_event=None) -> str:
        self.turns.append(prompt)
        return f"ack:{self.agent_id}"

    def compact(self, checkpoint: str) -> str:
        self.compactions.append(checkpoint)
        return "compacted"


def _wait(cond, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def mesh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "phome"))
    monkeypatch.setenv("PARHELION_ALLOW_CLAUDE_WORKERS", "1")
    monkeypatch.setattr("opsb_core.drivers.availability.refusal", lambda drv: "")
    ws = tmp_path / "contest"
    ws.mkdir()
    mgr = AgentMeshManager(adapter_factory=lambda w, wt, drv, aid, lp: _StubAdapter(w, wt, drv, aid, lp))
    yield ws, mgr
    mgr.stop_all()


def _spawn(mgr: AgentMeshManager, ws: Path, *, problem: str = "OpA", axis: str = "", role: str = "worker",
           driver: str = "deepseek") -> str:
    res = mgr.spawn_agent(ws, driver=driver, task="work", problem=problem, axis=axis, role_label=role,
                          worktree_mode="readonly", _sprint=True)
    aid = res["agent"]["agent_id"]
    assert _wait(lambda: (mgr._store(ws).get_agent(aid) or {}).get("status") == "idle")
    return aid


# ---------------------------------------------------------------- 1. Seated squad(all) scoping

def test_seated_worker_all_scopes_to_same_problem_mates_only(mesh):
    ws, mgr = mesh
    a1 = _spawn(mgr, ws, problem="OpA", axis="algorithm")
    a2 = _spawn(mgr, ws, problem="OpA", axis="dataflow")
    b1 = _spawn(mgr, ws, problem="OpB", axis="algorithm")

    out = mgr.squad(ws, a1, recipient="all", claim="tiled ub layout works",
                    evidence={"class": "local", "ref": "run-1"})
    assert out["ok"] is True and out["broadcast"] is True
    assert out["recipients"] == [a2]
    assert not peer.pending_path(ws, b1).is_file()

    # Solo worker on OpB gets a clean non-delivery rather than waking OpA seats.
    solo = mgr.squad(ws, b1, recipient="all", claim="nobody else on OpB",
                     evidence={"class": "local", "ref": "run-2"})
    assert solo["ok"] is False and solo["delivered"] is False and solo["recipients"] == []
    assert "OpB" in solo["reason"]


def test_unseated_roles_and_orchestrator_retain_workspace_all(mesh):
    ws, mgr = mesh
    a1 = _spawn(mgr, ws, problem="OpA", axis="algorithm")
    b1 = _spawn(mgr, ws, problem="OpB", axis="algorithm")
    kb = _spawn(mgr, ws, problem="", axis="knowledge", role="knowledge")

    # Unbound knowledge seat (stored with problem == ws.name) fans out workspace-wide.
    kb_out = mgr.squad(ws, kb, to="all", claim="hardware iron law",
                       evidence={"class": "paired", "ref": "pair-1"})
    assert kb_out["ok"] is True and set(kb_out["recipients"]) == {a1, b1}

    # Explicit empty-problem bus seat also fans out workspace-wide.
    store = mgr._store(ws)
    store.create_agent({
        "agent_id": "ant-global", "driver": "antigravity", "role_label": "scout",
        "problem": "", "status": "idle", "worktree": str(ws), "worktree_mode": "readonly",
    })
    g_out = mgr.squad(ws, "ant-global", to="all", claim="global doc finding",
                      evidence={"class": "local", "ref": "doc-1"})
    assert g_out["ok"] is True and set(g_out["recipients"]) == {a1, b1, kb}

    # Orchestrator remains workspace-wide and unlimited.
    orch_out = mgr.squad(ws, "orchestrator", to="all", claim="global sync",
                         evidence={"class": "online_receipt", "ref": "sub-1"})
    assert orch_out["ok"] is True and set(orch_out["recipients"]) == {a1, b1, kb, "ant-global"}


# ---------------------------------------------------------------- 2. ACP quota / capacity fault detection

def test_provider_fault_matches_neon_quota_and_model_capacity():
    for text in (
        "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h19m54s.",
        "individual quota reached",
        "⚠ Model capacity reached. Please try again later.",
        "MODEL CAPACITY exhausted for gemini-4-neon-high",
    ):
        assert PROVIDER_FAULT.search(text), text
    for text in ("case 4290 passed in 12us", "UB capacity is 256KB", "compile error at line 4010"):
        assert not PROVIDER_FAULT.search(text), text


def _acp_client_with_chunks(chunks: list[str], result_obj: dict | None = None) -> AcpSessionClient:
    lines = []
    for chunk in chunks:
        lines.append(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}},
        }))
    lines.append(json.dumps({"jsonrpc": "2.0", "id": 1, "result": result_obj or {"stopReason": "end_turn"}}))
    return AcpSessionClient(io.StringIO(), io.StringIO("\n".join(lines) + "\n"), quiet_window_sec=0.0)


@pytest.mark.parametrize("chunks", [
    ["\n⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h19m54s.\n"],
    ["Starting step...\n" + ("x" * 500), "\n⚠ Individual quota reached. Resets in 45m.\n"],
    ["Individual quota reached. Resets in 20m."],
    ["\n⚠ Model capacity reached. Please retry later.\n"],
    ["Model capacity exhausted for this tier."],
])
def test_acp_send_prompt_raises_provider_fault_on_quota_end_turn(chunks):
    client = _acp_client_with_chunks(chunks)
    with pytest.raises(RuntimeError) as exc_info:
        client.send_prompt("sid-1", "continue")
    assert PROVIDER_FAULT.search(str(exc_info.value)), str(exc_info.value)


def test_acp_send_prompt_allows_ordinary_turns_without_false_positive():
    # Numbers like 429 µs or long prose mentioning model capacity must NOT trigger a provider fault.
    normal_short = _acp_client_with_chunks(["Reduced latency from 429 us to 120 us on case 04."])
    res = normal_short.send_prompt("sid-1", "report")
    assert "429 us" in res["text"]

    long_prose = ("Engineering summary: " + "detail " * 80
                  + "We compared model capacity assumptions against UB memory bandwidth.")
    assert detect_acp_text_provider_fault(long_prose) == ""
    normal_long = _acp_client_with_chunks([long_prose])
    assert "model capacity" in normal_long.send_prompt("sid-1", "report")["text"]


def test_acp_quota_end_turn_suspends_driver_without_compaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "phome"))
    monkeypatch.setattr("opsb_core.drivers.availability.refusal", lambda drv: "")
    ws = tmp_path / "ws"
    ws.mkdir()

    adapters: dict[str, _StubAdapter] = {}

    class _QuotaAdapter(_StubAdapter):
        def send_turn(self, prompt: str, on_event=None) -> str:
            self.turns.append(prompt)
            emit_context(195_000, 200_000, on_event)
            client = _acp_client_with_chunks(
                ["\n⚠ Individual quota reached. Resets in 1h19m.\n"]
            )
            client.send_prompt("sid-q", prompt)
            return "unreachable"

    def factory(w, wt, drv, aid, lp):
        ad = _QuotaAdapter(w, wt, drv, aid, lp)
        adapters[aid] = ad
        return ad

    mgr = AgentMeshManager(adapter_factory=factory)
    try:
        res = mgr.spawn_agent(ws, driver="antigravity", task="optimize", problem="OpA",
                              worktree_mode="readonly", _sprint=True)
        aid = res["agent"]["agent_id"]
        store = mgr._store(ws)
        assert _wait(lambda: (store.get_agent(aid) or {}).get("status") == "error")
        assert mgr.driver_suspended(ws, "antigravity")
        assert "Individual quota reached" in (store.get_agent(aid) or {}).get("error", "")
        assert adapters[aid].compactions == []
        assert len(adapters[aid].turns) == 1
    finally:
        mgr.stop_all()


# ---------------------------------------------------------------- 3. Compaction skipping & config keys

def test_compact_window_skips_squad_turn_unless_hard_cap():
    cfg = {"agents": {"compact_tokens": 200_000, "compact_floor_percent": 75}}
    assert compact_threshold(258_000, cfg) == 200_000
    assert compact_window.floor_percent(cfg) == 75
    # Floor is 200_000 * 75% = 150_000.
    assert compact_window.should_compact(149_999, 258_000, boundary="test_terminal", cfg=cfg) == (False, "below_floor")
    assert compact_window.should_compact(160_000, 258_000, boundary="test_terminal", cfg=cfg) == (True, "test_terminal")
    # Peer reply (squad_turn=True) skips boundary compaction even above floor.
    assert compact_window.should_compact(
        160_000, 258_000, boundary="test_terminal", cfg=cfg, squad_turn=True
    ) == (False, "squad_turn")
    assert compact_window.should_compact(
        160_000, 258_000, boundary="judged", cfg=cfg, squad_turn=True
    ) == (False, "squad_turn")
    # Hard ceiling (tokens >= compact_tokens) STILL compacts even on squad_turn.
    assert compact_window.should_compact(
        200_000, 258_000, boundary="test_terminal", cfg=cfg, squad_turn=True
    ) == (True, "hard_cap")


def test_is_test_boundary_allows_only_standard_and_final():
    assert compact_window.is_test_boundary({"level": "standard", "build_only": False}) is True
    assert compact_window.is_test_boundary({"level": "final", "build_only": False}) is True
    assert compact_window.is_test_boundary({"level": "probe", "build_only": False}) is False
    assert compact_window.is_test_boundary({"level": "build", "build_only": True}) is False
    assert compact_window.is_test_boundary({"level": "standard", "build_only": True}) is False
    assert compact_window.is_test_boundary({"level": "smoke", "build_only": False}) is False
    assert compact_window.is_test_boundary({}) is False


def test_deliver_test_results_notes_boundary_only_for_standard_and_final(mesh, monkeypatch: pytest.MonkeyPatch):
    ws, mgr = mesh
    aid = _spawn(mgr, ws, problem="OpA", axis="algorithm")
    runner = mgr._runners[aid]
    runner._context_tokens, runner._context_window = 160_000, 258_000

    records = [
        {"request_id": "1" * 32, "agent_id": aid, "problem": "OpA", "level": "build", "build_only": True, "observed": True},
        {"request_id": "2" * 32, "agent_id": aid, "problem": "OpA", "level": "probe", "build_only": False, "observed": True},
    ]

    class _FakeTestRuns:
        @staticmethod
        def list_undelivered(_ws):
            return list(records)

        @staticmethod
        def result_message(rec, _ws):
            return f"OpA {rec['level']} finished"

        @staticmethod
        def mark_delivered(_ws, rid):
            records[:] = [r for r in records if r["request_id"] != rid]

    import importlib as _importlib
    real_import = _importlib.import_module

    def _selective_import(name: str, package=None):
        if name.endswith(".services.test_runs"):
            return _FakeTestRuns
        return real_import(name, package)

    monkeypatch.setattr("opsb_core.agents.manager.importlib.import_module", _selective_import)
    cfg = {"agents": {"compact_tokens": 200_000, "compact_floor_percent": 75}}
    with mock.patch("opsb_core.config.ConfigRepository.load", return_value=cfg):
        assert mgr.deliver_test_results(ws) == 2
        assert runner._should_compact() is False and runner.compact_reason == "no_boundary"

        # Now deliver a formal standard run -> notes test_terminal.
        records.append({
            "request_id": "3" * 32, "agent_id": aid, "problem": "OpA",
            "level": "standard", "build_only": False, "observed": True,
        })
        assert mgr.deliver_test_results(ws) == 1
        # During a squad_turn, boundary compaction is skipped AND boundary is preserved for the next normal turn.
        runner.squad_turn = True
        assert runner._should_compact() is False and runner.compact_reason == "squad_turn"
        runner.squad_turn = False
        assert runner._should_compact() is True and runner.compact_reason == "test_terminal"


# ---------------------------------------------------------------- 4. parhelion_test force_rerun propagation

def test_parhelion_test_force_rerun_with_reason_sets_remeasure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "phome"))
    ws = tmp_path / "ws"
    ws.mkdir()
    captured: dict[str, object] = {}

    def _fake_submit(workspace, **kwargs):
        captured.update(kwargs)
        return {"request_id": "a" * 32, "status": "queued"}

    monkeypatch.setattr(handlers_bench, "_test_commit", lambda w, p, s, a: ("OpA", "b" * 40))
    monkeypatch.setattr(handlers_bench, "_retest_reply", lambda *a, **k: None)
    monkeypatch.setattr(handlers_bench, "_near_duplicate_advisory", lambda *a, **k: None)
    monkeypatch.setattr(handlers_bench, "_ledger_warnings", lambda *a, **k: [])
    monkeypatch.setattr(handlers_bench.test_runs, "submit", _fake_submit)

    out = call_tool("parhelion_test", {
        "problem": "OpA", "sha": "b" * 40, "level": "final",
        "force_rerun": True, "reason": "confirm clean NPU die after thermal spike",
    }, ws, role="orchestrator")
    assert out["request_id"] == "a" * 32
    assert captured["remeasure"] is True
