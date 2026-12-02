"""WP5 tests: unified v5.0 MCP surface, architect subrole bounds, forgiving ledger notes & schema budgets."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.agents.adapters import BaseWorkerAdapter  # noqa: E402
from opsb_core.agents.bus_store import AgentBusStore  # noqa: E402
from opsb_core.agents.manager import AgentMeshManager  # noqa: E402
from opsb_core.ledger import note, store  # noqa: E402
from opsb_core.mcp import handlers_agents, handlers_bench, tools  # noqa: E402
from opsb_core.mcp.server import handle_mcp_http_request  # noqa: E402
from opsb_core.mcp.tools import (  # noqa: E402
    SUBROLE_DENIED,
    SUBROLE_PREVIEW_ONLY,
    TOOL_HANDLERS,
    WORKER_SUBROLES,
    call_tool,
    list_tool_schemas,
    tool_allowed,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _make_contest(tmp_path: Path) -> tuple[Path, Path, str]:
    ws = (tmp_path / "contest").resolve()
    repo = ws / "Op00"
    repo.mkdir(parents=True)
    (repo / "kernel.asc").write_text("// baseline\n", encoding="utf-8")
    for cmd in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"],
                ["add", "."], ["commit", "-q", "-m", "baseline"]):
        _git(repo, *cmd)
    sha = _git(repo, "rev-parse", "HEAD")
    (ws / "opsb.workspace.json").write_text(
        json.dumps({"layout": "clean-agents-first", "problems": [{"title": "Op00", "path": "Op00", "difficulty": 2}]}),
        encoding="utf-8",
    )
    return ws, repo, sha


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "phome"))
    monkeypatch.setenv("PARHELION_DISABLE_DAEMON_PROXY", "1")
    monkeypatch.setattr(tools, "_SUBROLE_CACHE", {})
    return fake_home


# 1. parhelion_inspect registration & role scoping --------------------------------------------

def test_parhelion_inspect_registered_for_all_roles_and_subroles() -> None:
    assert "parhelion_inspect" in TOOL_HANDLERS
    for role in ("orchestrator", "worker", "recon", "scout", "knowledge", "architect", "bench_reviewer"):
        names = {t["name"] for t in list_tool_schemas(role)}
        assert "parhelion_inspect" in names, role
        assert tool_allowed("parhelion_inspect", role), role
    spec = {t["name"]: t for t in list_tool_schemas("worker")}["parhelion_inspect"]
    assert spec["annotations"]["readOnlyHint"] is True
    assert spec["inputSchema"]["required"] == ["kind"]
    assert spec["inputSchema"]["properties"]["kind"]["enum"] == [
        "elf", "sdk", "history_diff", "stage_breakdown", "worktree_diff", "suite",
    ]
    assert {"kind", "problem", "sha", "base_sha", "query", "path", "limit", "offset"} <= set(
        spec["inputSchema"]["properties"]
    )


def test_parhelion_inspect_sdk_and_problem_boundary(isolated_env: Path, tmp_path: Path) -> None:
    ws, repo, base_sha = _make_contest(tmp_path)
    (repo / "kernel.asc").write_text("// optimized\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "opt")
    head_sha = _git(repo, "rev-parse", "HEAD")

    bus = AgentBusStore(ws)
    bus.create_agent({"agent_id": "arch-1", "driver": "deepseek", "problem": "Op00",
                      "role_label": "architect", "worktree_mode": "isolated"})

    # All subroles can inspect SDK without specifying a problem.
    for role in ("orchestrator", "worker", "recon", "scout", "knowledge", "architect"):
        out = call_tool("parhelion_inspect", {"kind": "sdk", "query": "DataCopy"}, ws,
                        role=role, agent_id="arch-1" if role != "orchestrator" else None)
        assert out["kind"] == "sdk"

    # Architect can inspect history_diff on its own problem.
    diff = call_tool("parhelion_inspect", {"kind": "history_diff", "base_sha": base_sha, "sha": head_sha}, ws,
                     role="architect", agent_id="arch-1")
    assert diff["available"] is True and diff["kind"] == "history_diff" and diff["problem"] == "Op00"

    # Cross-problem inspect is blocked for worker/subrole callers.
    with pytest.raises(PermissionError, match="own problem"):
        call_tool("parhelion_inspect", {"kind": "history_diff", "problem": "OtherOp"}, ws,
                  role="architect", agent_id="arch-1")


# 2. Hidden deprecated parhelion_test_plan ----------------------------------------------------

def test_parhelion_test_plan_hidden_from_worker_schema_but_still_callable(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, _ = _make_contest(tmp_path)
    assert "parhelion_test_plan" not in {t["name"] for t in list_tool_schemas("worker")}
    for subrole in WORKER_SUBROLES:
        assert "parhelion_test_plan" not in {t["name"] for t in list_tool_schemas(subrole)}
    assert "parhelion_test_plan" in {t["name"] for t in list_tool_schemas("orchestrator")}
    assert tool_allowed("parhelion_test_plan", "worker") is True

    # Direct legacy call by worker still succeeds.
    plan = call_tool("parhelion_test_plan", {"problem": "Op00", "level": "probe", "cases": ["01"]}, ws, role="worker")
    assert plan["ok"] is True and plan["executed"] is False and plan["level"] == "probe"


# 3. Architect subrole boundaries -------------------------------------------------------------

def test_architect_subrole_permissions_and_test_level_guard(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, sha = _make_contest(tmp_path)
    assert "architect" in WORKER_SUBROLES
    assert SUBROLE_PREVIEW_ONLY["architect"] == ("parhelion_submit_gate",)
    assert {"parhelion_escape_rebind", "parhelion_escape_reproducer", "parhelion_test_plan"} <= SUBROLE_DENIED["architect"]

    for denied in ("parhelion_escape_rebind", "parhelion_escape_reproducer", "parhelion_test_plan"):
        with pytest.raises(PermissionError, match="architect"):
            call_tool(denied, {"problem": "Op00", "receipt": "r1", "sha": sha}, ws, role="architect")

    # Submit gate: preview allowed, enqueue/force denied.
    with pytest.raises(PermissionError, match="preview"):
        call_tool("parhelion_submit_gate", {"problem": "Op00", "sha": sha, "enqueue": True}, ws, role="architect")
    with pytest.raises(PermissionError):
        call_tool("parhelion_submit_gate", {"problem": "Op00", "sha": sha, "force": True}, ws, role="architect")
    with mock.patch.object(handlers_bench, "invoke_bridge", return_value={}):
        preview = call_tool("parhelion_submit_gate", {"problem": "Op00", "sha": sha}, ws, role="architect")
        assert preview["enqueued"] is False

    # parhelion_test: probe, smoke, and build_only allowed; standard/final/default denied.
    fake_submit = mock.MagicMock(return_value={"request_id": "a" * 32, "status": "queued"})
    with mock.patch.object(handlers_bench.test_runs, "submit", fake_submit):
        for ok_args in (
            {"problem": "Op00", "sha": sha, "level": "probe", "cases": ["01"]},
            {"problem": "Op00", "sha": sha, "level": "smoke"},
            {"problem": "Op00", "sha": sha, "level": "standard", "build_only": True},
        ):
            res = call_tool("parhelion_test", ok_args, ws, role="architect", agent_id="arch-1")
            assert res["request_id"] == "a" * 32
        assert fake_submit.call_count == 3

        for bad_args in (
            {"problem": "Op00", "sha": sha},
            {"problem": "Op00", "sha": sha, "level": "standard"},
            {"problem": "Op00", "sha": sha, "level": "final"},
        ):
            with pytest.raises(PermissionError, match="architect"):
                call_tool("parhelion_test", bad_args, ws, role="architect", agent_id="arch-1")
        assert fake_submit.call_count == 3

    # HTTP tools/list resolves architect subrole from bus record.
    AgentBusStore(ws).create_agent({"agent_id": "arch-http", "driver": "deepseek", "problem": "Op00",
                                    "role_label": "architect", "worktree_mode": "isolated"})
    code, resp = handle_mcp_http_request(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
        ws, role="worker", agent_id="arch-http",
    )
    assert code == 200
    listed = {t["name"] for t in resp["result"]["tools"]}
    assert "parhelion_inspect" in listed and "parhelion_test" in listed
    assert "parhelion_escape_rebind" not in listed and "parhelion_test_plan" not in listed


# 4. Schema updates & handlers_agents forwarding ----------------------------------------------

def test_v5_schemas_and_byte_budget() -> None:
    orch = {t["name"]: t for t in list_tool_schemas("orchestrator")}
    worker = {t["name"]: t for t in list_tool_schemas("worker")}

    test_props = worker["parhelion_test"]["inputSchema"]["properties"]
    assert test_props["level"]["enum"] == ["sim", "probe", "smoke", "standard", "final"]
    assert test_props["wait_sec"]["type"] == "number"
    assert test_props["wait_sec"]["maximum"] == 45

    sprint_props = orch["parhelion_sprint_start"]["inputSchema"]["properties"]
    assert "explore" in sprint_props["mode"]["enum"]
    assert "architect" in sprint_props["role"]["enum"]
    assert sprint_props["force_stop"]["type"] == "boolean"
    assert sprint_props["stop_reason"]["type"] == "string"

    squad = worker["parhelion_squad"]
    assert "required" not in squad["inputSchema"]
    assert "600" in squad["description"] and "2400" in squad["description"]

    orch_bytes = len(json.dumps(list_tool_schemas("orchestrator"), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    worker_bytes = len(json.dumps(list_tool_schemas("worker"), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert orch_bytes <= 17_500  # v5.7.0: five new tool schemas
    assert worker_bytes <= 13_500


def test_sprint_start_forwards_force_stop_and_stop_reason(isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, _, _ = _make_contest(tmp_path)

    class FakeAdapter(BaseWorkerAdapter):
        def send_turn(self, prompt, on_event=None):
            return "done"

    mgr = AgentMeshManager(adapter_factory=FakeAdapter)
    monkeypatch.setattr(mgr, "_cached_doctor", lambda: {"diagnostics": [
        {"kind": "deepseek", "auth_ok": True, "binary_path": "dsh", "installed": True},
    ]})
    handlers_agents.bind_daemon_agent_manager(mgr)
    try:
        started = call_tool("parhelion_sprint_start", {"driver": "deepseek", "mode": "explore"}, ws)
        assert started["ok"] is True
        seats = {(s["seat"], s["role"]) for s in started["assignments"]}
        assert seats == {("solo", "worker"), ("architect", "architect")}

        aid = next(s["agent_id"] for s in started["assignments"] if s["seat"] == "solo")
        bus = mgr._store(ws)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and bus.get_agent(aid)["status"] != "idle":
            time.sleep(0.01)
        bus.update_agent(aid, status="compacting")

        protected = call_tool("parhelion_sprint_start", {"driver": "deepseek", "stop": ["Op00/solo"]}, ws)
        assert protected["stopped"][0]["state"] == "protected"

        forced = call_tool("parhelion_sprint_start", {
            "driver": "deepseek", "stop": ["Op00/solo"],
            "force_stop": True, "stop_reason": "stalled compaction",
        }, ws)
        assert forced["stopped"][0]["state"] == "stopped"
        assert forced["stopped"][0]["forced"] is True
        assert forced["stopped"][0]["stop_reason"] == "stalled compaction"
    finally:
        mgr.stop_all()
        handlers_agents.bind_daemon_agent_manager(None)

    # Also verify daemon-proxy payload carries force_stop & stop_reason when unbound.
    captured: dict = {}

    def fake_proxy(method, path, workspace, payload=None, **kwargs):
        captured["path"] = path
        captured["payload"] = payload
        return {"ok": True}

    monkeypatch.setattr(handlers_agents, "_proxy_daemon", fake_proxy)
    call_tool("parhelion_sprint_start", {
        "mode": "explore", "role": "architect",
        "stop": ["Op00/solo"], "force_stop": True, "stop_reason": "manual override",
    }, ws)
    assert captured["path"] == "/v1/agents/sprint"
    assert captured["payload"]["mode"] == "explore"
    assert captured["payload"]["role"] == "architect"
    assert captured["payload"]["force_stop"] is True
    assert captured["payload"]["stop_reason"] == "manual override"


def test_squad_call_without_evidence_defaults_to_local_unverified(isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, _, _ = _make_contest(tmp_path)

    class FakeAdapter(BaseWorkerAdapter):
        def send_turn(self, prompt, on_event=None):
            return "done"

    mgr = AgentMeshManager(adapter_factory=FakeAdapter)
    monkeypatch.setattr(mgr, "_cached_doctor", lambda: {"diagnostics": [
        {"kind": "deepseek", "auth_ok": True, "binary_path": "dsh", "installed": True},
    ]})
    handlers_agents.bind_daemon_agent_manager(mgr)
    try:
        started = call_tool("parhelion_sprint_start", {"driver": "deepseek", "mode": "explore"}, ws)
        solo_id = next(s["agent_id"] for s in started["assignments"] if s["seat"] == "solo")
        arch_id = next(s["agent_id"] for s in started["assignments"] if s["seat"] == "architect")
        res = call_tool("parhelion_squad", {
            "to": solo_id,
            "claim": "Zero-TPipe raw UB cuts 1.2us launch overhead on small shapes",
        }, ws, role="architect", agent_id=arch_id)
        assert res["ok"] is True
        assert res["evidence"] == "local:worker-analysis"
    finally:
        mgr.stop_all()
        handlers_agents.bind_daemon_agent_manager(None)


# 5. Forgiving ledger note writes -------------------------------------------------------------

def test_note_strips_cross_type_fields_while_preserving_platform_guards(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, _ = _make_contest(tmp_path)
    worker_id = "dee-v5note"

    # Real-world failure mode: insight with hypothesis fields (priority/status/predicted_effect) now succeeds.
    out = call_tool("parhelion_note", {
        "problem": "Op00",
        "type": "insight",
        "claim": "Small cases are launch-bound",
        "priority": 1,
        "status": "open",
        "predicted_effect": {"delta_mu": 2.5},
        "actionable_next": "Inline small-shape fast path",
    }, ws, role="worker", agent_id=worker_id)
    assert out["ok"] is True and out["written"] is True and out["type"] == "insight"
    stored = store.Ledger(ws, "Op00", worker_id).rows()[-1]
    assert stored["actionable_next"] == "Inline small-shape fast path"
    assert not ({"priority", "status", "predicted_effect"} & set(stored))

    # Superseding an insight with cross-type fields also succeeds cleanly.
    upd = call_tool("parhelion_note", {
        "problem": "Op00",
        "type": "insight",
        "id": out["id"],
        "claim": "Small cases are launch-bound (confirmed)",
        "priority": 2,
        "status": "confirmed",
    }, ws, role="worker", agent_id=worker_id)
    assert upd["ok"] is True and upd["id"] != out["id"]

    # Hypothesis with insight/decision fields succeeds while still validating hypothesis fields.
    hyp = call_tool("parhelion_note", {
        "problem": "Op00",
        "type": "hypothesis",
        "claim": "Tile K=64 reduces MTE2 stalls",
        "priority": 1,
        "cases": ["01", "02"],
        "reason": "memory bound",
    }, ws, role="worker", agent_id=worker_id)
    assert hyp["ok"] is True and hyp["type"] == "hypothesis"
    bad_prio = call_tool("parhelion_note", {
        "problem": "Op00", "type": "hypothesis", "claim": "bad", "priority": 9,
    }, ws, role="worker", agent_id=worker_id)
    assert bad_prio["ok"] is False and "priority" in bad_prio["error"]

    # Tolerant API strips arbitrary stray non-platform keys while still rejecting platform fields.
    led = store.Ledger(ws, "Op00", worker_id)
    row = note.write(led, {
        "type": "failure", "claim": "unaligned copy broke", "approach": "raw copy",
        "why_failed": "32B alignment", "stray_extra": "ignored", "priority": 3,
    }, source="worker", tolerant=True)
    assert row["type"] == "failure" and set(row["ignored_fields"]) == {"priority", "stray_extra"}

    # Platform-owned fields remain strictly rejected (both default and tolerant=True).
    for field, value in (("outcome", "better"), ("source", "platform"), ("actual_outcome", {"score": 90})):
        with pytest.raises(note.NoteError, match=field):
            note.write(led, {"type": "experiment", "claim": "x", field: value}, source="worker", tolerant=True)
        resp = call_tool("parhelion_note", {"problem": "Op00", "type": "experiment", "claim": "x", field: value},
                         ws, role="worker", agent_id=worker_id)
        assert resp["ok"] is False and field in resp["error"]
