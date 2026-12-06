"""Tests for the master `agents.minimal_mode` switch (unified NPU/CPU test + submit MCP only)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from opsb_core import config as _cfg
from opsb_core.agents.manager import AgentMeshManager
from opsb_core.drivers import availability
from opsb_core.drivers.brief import compose_contest_subagent_brief, compose_session_brief
from opsb_core.drivers.codex_appserver import render_codex_config_toml
from opsb_core.guidance import monitor as guidance_monitor
from opsb_core.mcp.server import handle_jsonrpc_message
from opsb_core.mcp.tools import (
    MINIMAL_ORCHESTRATOR_TOOLS,
    MINIMAL_WORKER_TOOLS,
    list_tool_schemas,
    tool_allowed,
)


def _setup_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "contest"
    prob = ws / "DemoOp"
    prob.mkdir(parents=True)
    (prob / "main.asc").write_text("// main\n", encoding="utf-8")
    (prob / "kernel.asc").write_text("// kernel\n", encoding="utf-8")
    (ws / "opsb.workspace.json").write_text(
        json.dumps({"problems": [{"title": "DemoOp", "path": "DemoOp", "difficulty": 4}]}),
        encoding="utf-8",
    )
    return ws


def test_minimal_mode_default_off_and_persists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARHELION_MINIMAL_MODE", raising=False)
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    assert availability.minimal_mode_enabled() is False

    res = availability.set_minimal_mode(True)
    assert res["ok"] is True and res["minimal_mode"] is True
    assert availability.minimal_mode_enabled() is True

    # Env override wins over persisted config
    monkeypatch.setenv("PARHELION_MINIMAL_MODE", "0")
    assert availability.minimal_mode_enabled() is False
    monkeypatch.setenv("PARHELION_MINIMAL_MODE", "1")
    assert availability.minimal_mode_enabled() is True

    res2 = availability.set_minimal_mode(False)
    assert res2["ok"] is True and res2["minimal_mode"] is False
    monkeypatch.delenv("PARHELION_MINIMAL_MODE", raising=False)
    assert availability.minimal_mode_enabled() is False


def test_minimal_mode_shrinks_mcp_tools_and_codex_approvals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _setup_workspace(tmp_path)
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PARHELION_MINIMAL_MODE", "1")

    worker_names = {t["name"] for t in list_tool_schemas(role="worker")}
    orch_names = {t["name"] for t in list_tool_schemas(role="orchestrator")}
    assert worker_names == set(MINIMAL_WORKER_TOOLS)
    assert orch_names == set(MINIMAL_ORCHESTRATOR_TOOLS)
    assert len(worker_names) == 6
    assert len(orch_names) == 12

    # Subroles collapse to the same minimal worker surface
    assert {t["name"] for t in list_tool_schemas(role="bench_reviewer")} == set(MINIMAL_WORKER_TOOLS)
    assert tool_allowed("board_post", "worker") is False
    assert tool_allowed("war_room", "worker") is False
    assert tool_allowed("note", "worker") is False
    assert tool_allowed("kb_query", "worker") is False
    assert tool_allowed("squad", "worker") is False
    assert tool_allowed("sprint_start", "orchestrator") is False
    assert tool_allowed("outbox", "orchestrator") is False

    # JSON-RPC tools/list and tools/call enforce the minimal surface
    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ws, role="worker")
    assert {t["name"] for t in listed["result"]["tools"]} == set(MINIMAL_WORKER_TOOLS)

    denied = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "board_post", "arguments": {}}},
        ws,
        role="worker",
    )
    assert denied["error"]["code"] == -32601

    # Codex worker TOML only approves the 6 minimal tools
    toml_text = render_codex_config_toml(ws, role="worker", worktree=ws / "DemoOp")
    for name in MINIMAL_WORKER_TOOLS:
        assert f"[mcp_servers.parhelion.tools.{name}]" in toml_text
    assert "[mcp_servers.parhelion.tools.board_post]" not in toml_text
    assert "[mcp_servers.parhelion.tools.note]" not in toml_text


def test_minimal_mode_uses_one_sentence_brief_without_startup_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _setup_workspace(tmp_path)
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PARHELION_MINIMAL_MODE", "1")

    brief = compose_session_brief(
        ws,
        "DemoOp",
        goal="Try vectorizing the inner loop and beat 30us on case #04.",
        worktree=ws / "DemoOp",
        branch="exp-vec",
        include_startup_pack=True,
        driver="codex",
    )
    assert "DemoOp" in brief
    assert "Try vectorizing the inner loop and beat 30us on case #04." in brief
    assert "`test`" in brief
    assert "`agent_report`" in brief
    assert "STARTUP PACK" not in brief
    assert "WAR ROOM" not in brief
    assert "REDLINES" not in brief
    assert len(brief.encode("utf-8")) < 600

    orch_brief = compose_contest_subagent_brief(ws, goal="Focus on DemoOp.")
    assert "Minimal MCP mode" in orch_brief
    assert "agent_spawn" in orch_brief
    assert "submit_gate" in orch_brief
    assert len(orch_brief.encode("utf-8")) < 800


def test_minimal_mode_suppresses_guidance_inboxes_and_board_hijack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _setup_workspace(tmp_path)
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PARHELION_MINIMAL_MODE", "1")

    mgr = AgentMeshManager()
    assert guidance_monitor.tick(mgr, ws, force=True) == {"skipped": "minimal_mode"}
    sample = {"request_id": "req-1", "status": "finished"}
    assert guidance_monitor.attach(sample, ws, "cod-123456") is sample
    assert mgr.process_pending_inboxes(ws) == 0

    # submit_gate must NOT redirect worker enqueue=True to blackboard SUBMIT_REQ even if submit_mode=reviewer_gate
    from opsb_core.mcp import handlers_bench

    with mock.patch.object(handlers_bench, "_problem_commit", return_value=("DemoOp", "a" * 40)), \
         mock.patch("scheduler.parhelion_paths.read_parhelion_scheduler_config", return_value={"submit_mode": "reviewer_gate"}), \
         mock.patch.object(handlers_bench, "invoke_bridge", return_value={"enqueued": True, "verdict": {"stages": [], "priority_score": 1.0}}) as bridge_mock:
        res = handlers_bench.tool_submit_gate(
            {"problem": "DemoOp", "sha": "a" * 40, "enqueue": True, "_worker_request": True, "_caller_agent_id": "cod-111111"},
            ws,
        )
    assert bridge_mock.call_args.args[1] == "submit"
    assert not res.get("awaiting_approval")


def test_cli_driver_minimal_mode_roundtrip(tmp_path: Path) -> None:
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "PARHELION_HOME": str(tmp_path / "parhelion_home"),
    }
    opsb = str(Path(__file__).resolve().parents[1] / "opsb")

    def run_cli(*args: str) -> dict:
        proc = subprocess.run([sys.executable, opsb, *args], capture_output=True, text=True, env=env, check=True)
        return json.loads(proc.stdout)

    assert run_cli("driver", "minimal-mode", "--json")["minimal_mode"] is False
    assert run_cli("driver", "minimal-mode", "--enable", "--json")["minimal_mode"] is True
    assert run_cli("driver", "doctor", "--json")["minimal_mode"] is True

    listed = run_cli("mcp", "list-tools", "--role", "worker", "--json")
    assert listed["minimal_mode"] is True
    assert {t["name"] for t in listed["tools"]} == set(MINIMAL_WORKER_TOOLS)

    assert run_cli("driver", "minimal-mode", "--disable", "--json")["minimal_mode"] is False


def test_per_problem_ab_split_isolates_tools_briefs_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ab_contest"
    for name in ("AlphaOp", "BetaOp"):
        prob = ws / name
        prob.mkdir(parents=True)
        (prob / "main.asc").write_text("// main\n", encoding="utf-8")
        (prob / "kernel.asc").write_text("// kernel\n", encoding="utf-8")
    (ws / "opsb.workspace.json").write_text(
        json.dumps({
            "problems": [
                {"title": "AlphaOp", "path": "AlphaOp", "difficulty": 5},
                {"title": "BetaOp", "path": "BetaOp", "difficulty": 5},
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.delenv("PARHELION_MINIMAL_MODE", raising=False)
    monkeypatch.delenv("PARHELION_MINIMAL_PROBLEMS", raising=False)
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))

    res = availability.set_minimal_problems(["AlphaOp"])
    assert res == {"ok": True, "minimal_mode": False, "minimal_problems": ["AlphaOp"]}
    assert availability.is_minimal_problem("AlphaOp") is True
    assert availability.is_minimal_problem("alphaop") is True
    assert availability.is_minimal_problem("BetaOp") is False

    # Create two workers on the bus: cod-alpha (minimal arm) and cod-beta (full arm)
    mgr = AgentMeshManager()
    store = mgr._store(ws)
    store.create_agent({"agent_id": "cod-alpha", "driver": "codex", "role_label": "worker", "problem": "AlphaOp", "status": "idle"})
    store.create_agent({"agent_id": "cod-beta", "driver": "codex", "role_label": "worker", "problem": "BetaOp", "status": "idle"})

    # Minimal-arm worker sees only 6 tools; full-arm worker sees full table; orchestrator sees full table
    alpha_list = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ws, role="worker", agent_id="cod-alpha")
    beta_list = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, ws, role="worker", agent_id="cod-beta")
    orch_list = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, ws, role="orchestrator")

    alpha_names = {t["name"] for t in alpha_list["result"]["tools"]}
    beta_names = {t["name"] for t in beta_list["result"]["tools"]}
    orch_names = {t["name"] for t in orch_list["result"]["tools"]}
    assert alpha_names == set(MINIMAL_WORKER_TOOLS)
    assert "board_post" in beta_names and "note" in beta_names and len(beta_names) > 15
    assert "sprint_start" in orch_names and "board_post" in orch_names and len(orch_names) > 25

    # Codex TOML follows the same per-problem split
    alpha_toml = render_codex_config_toml(ws, role="worker", agent_id="cod-alpha", worktree=ws / "AlphaOp")
    beta_toml = render_codex_config_toml(ws, role="worker", agent_id="cod-beta", worktree=ws / "BetaOp")
    assert "[mcp_servers.parhelion.tools.board_post]" not in alpha_toml
    assert "[mcp_servers.parhelion.tools.test]" in alpha_toml
    assert "[mcp_servers.parhelion.tools.board_post]" in beta_toml

    # Briefs split per problem; orchestrator brief notes the A/B minimal arm
    alpha_brief = compose_session_brief(ws, "AlphaOp", goal="Beat 10us.", worktree=ws / "AlphaOp", include_startup_pack=True)
    beta_brief = compose_session_brief(ws, "BetaOp", goal="Beat 10us.", worktree=ws / "BetaOp", include_startup_pack=True)
    orch_brief = compose_contest_subagent_brief(ws, goal="Run A/B experiment.")
    assert "STARTUP PACK" not in alpha_brief and len(alpha_brief.encode("utf-8")) < 600
    assert "STARTUP PACK" in beta_brief
    assert "[A/B MINIMAL ARM]" in orch_brief and "AlphaOp" in orch_brief

    # scheduler.parhelion_paths reflects the same per-problem predicate
    from scheduler.parhelion_paths import is_minimal_problem as sched_is_minimal
    assert sched_is_minimal("AlphaOp") is True
    assert sched_is_minimal("BetaOp") is False


def test_cli_per_problem_minimal_mode_roundtrip(tmp_path: Path) -> None:
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "PARHELION_HOME": str(tmp_path / "parhelion_home"),
    }
    opsb = str(Path(__file__).resolve().parents[1] / "opsb")

    def run_cli(*args: str) -> dict:
        proc = subprocess.run([sys.executable, opsb, *args], capture_output=True, text=True, env=env, check=True)
        return json.loads(proc.stdout)

    set_res = run_cli("driver", "minimal-mode", "--set-problems", "AlphaOp,GammaOp", "--json")
    assert set_res == {"ok": True, "minimal_mode": False, "minimal_problems": ["AlphaOp", "GammaOp"]}
    doc = run_cli("driver", "doctor", "--json")
    assert doc["minimal_mode"] is False
    assert doc["minimal_problems"] == ["AlphaOp", "GammaOp"]

    alpha_tools = run_cli("mcp", "list-tools", "--role", "worker", "--problem", "AlphaOp", "--json")
    beta_tools = run_cli("mcp", "list-tools", "--role", "worker", "--problem", "BetaOp", "--json")
    assert alpha_tools["minimal_mode"] is True
    assert {t["name"] for t in alpha_tools["tools"]} == set(MINIMAL_WORKER_TOOLS)
    assert beta_tools["minimal_mode"] is False
    assert len(beta_tools["tools"]) > 15

    cleared = run_cli("driver", "minimal-mode", "--clear-problems", "--json")
    assert cleared["minimal_problems"] == []
