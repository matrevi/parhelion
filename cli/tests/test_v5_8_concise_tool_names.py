"""The v5.8 naming contract through discovery, dispatch, output bounds and replay."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core import worker_boundary
from opsb_core.agents.bus_store import AgentBusStore
from opsb_core.mcp import bound, paging, server, tools
from opsb_core.metrics import mcp_meter
from opsb_core.replay import actions, cost, loader, probes, seeds, sources, sprint_metrics, stuck_replay
from opsb_core.replay import ledger_seed

NAMES = frozenset("""
    board_post board_read board_wait reviewer_gate outbox approval war_room timer
    suite_update seat_source inspect status report spill_read
    bench_diagnose pmu_card elf_cold3_check kb_query kb_record kb_feedback test test_wait test_cancel test_plan
    suite_propose submit_gate escape_status escape_rebind escape_reproducer note ledger recall harness_pool
    sprint_start agent_spawn agent_send agent_wait wait agent_peek agent_messages agent_stop agent_report squad
    agent_inbox
""".split())
ROLES = (*tools.VALID_ROLES, *tools.WORKER_SUBROLES, *tools.SUBROLE_ALIASES)
SHA = "abcdef0" + "1" * 33


def _request(name: str, args: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}


def test_catalog_and_handlers_use_concise_names() -> None:
    assert len(NAMES) == len(tools.TOOL_HANDLERS) == 44
    assert set(tools.TOOL_HANDLERS) == NAMES
    assert loader.PLATFORM_TOOLS == NAMES
    published = set()
    for role in ROLES:
        schemas = tools.list_tool_schemas(role)
        assert all(not schema["name"].startswith("parhelion_") for schema in schemas)
        published.update(schema["name"] for schema in schemas)
    assert published == NAMES

    for path in (CLI_DIR / "opsb_core" / "mcp").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert not node.name.startswith("tool_parhelion_"), path
    for name, handler in tools.TOOL_HANDLERS.items():
        if name == "seat_source":
            assert handler.__name__ == "read_seat_source"
        else:
            assert handler.__name__ == f"tool_{name}"
            assert handler.__name__ in tools.__all__


def test_catalog_and_seat_metadata_do_not_load_mcp_handlers(tmp_path) -> None:
    script = """
import contextlib
import io
import json
from pathlib import Path
import sys
import tomllib

sys.path.insert(0, sys.argv[1])
from opsb_core.mcp import list_tool_schemas
from opsb_core.mcp.roles import worker_subrole
from opsb_core.agents.bus_store import AgentBusStore
from opsb_core.cli_app import main
from opsb_core.drivers.codex_appserver import render_codex_config_toml
from opsb_core.metrics import mcp_meter

workspace = Path(sys.argv[2])
AgentBusStore(workspace).create_agent({
    "agent_id": "reviewer", "driver": "codex", "role_label": "bench-reviewer", "problem": "Owned",
})
role = worker_subrole(workspace, "reviewer")
assert role == "bench_reviewer"
schemas = list_tool_schemas(role)
names = [schema["name"] for schema in schemas]
assert {"reviewer_gate", "war_room", "timer"}.issubset(names)
assert {"outbox", "approval", "submit_gate"}.isdisjoint(names)
config = render_codex_config_toml(workspace, role="worker", agent_id="reviewer", worktree=workspace)
approved = tomllib.loads(config)["mcp_servers"]["parhelion"]["tools"]
assert list(approved) == names

with contextlib.redirect_stdout(io.StringIO()) as output:
    assert main(["mcp", "list-tools", "--json"]) == 0
assert json.loads(output.getvalue()) == {"role": "all", "tools": list_tool_schemas(all_roles=True)}

summary = mcp_meter.summarize([{"tool": name} for name in ("report", "parhelion_report", "parhelion_unknown")])
assert {name: row["calls"] for name, row in summary["per_tool"].items()} == {"report": 2, "parhelion_unknown": 1}
handlers = [name for name in sys.modules if name.startswith("opsb_core.mcp.handlers_")
            or name in {"opsb_core.mcp.tools", "opsb_core.mcp.server", "opsb_core.daemon.server"}]
assert not handlers, handlers
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(CLI_DIR), str(tmp_path)],
        cwd=CLI_DIR.parent, env={**os.environ, "PARHELION_HOME": str(tmp_path / "home")},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_all_legacy_aliases_resolve_and_share_role_checks(tmp_path, monkeypatch) -> None:
    assert tools.TOOL_ALIASES == {f"parhelion_{name}": name for name in NAMES}
    for legacy, name in tools.TOOL_ALIASES.items():
        assert tools.canonical_tool_name(legacy) == tools.canonical_tool_name(name) == name
        for role in ROLES:
            assert tools.tool_allowed(legacy, role) == tools.tool_allowed(name, role)
        role = next(role for role in ROLES if tools.tool_allowed(name, role))
        monkeypatch.setitem(tools.TOOL_HANDLERS, name, lambda args, ws: {"args": args, "workspace": ws})
        expected = tools.call_tool(name, {"example": name}, tmp_path, role=role)
        assert tools.call_tool(legacy, {"example": name}, tmp_path, role=role) == expected

    assert tools.canonical_tool_name("parhelion_unknown") == "parhelion_unknown"
    with pytest.raises(KeyError, match="Unknown tool"):
        tools.call_tool("parhelion_unknown", {}, tmp_path)


def test_mcp_imports_preserve_discovery_and_proxy_boundaries() -> None:
    from scripts.architecture_audit import import_edges, reachable

    graph = import_edges()
    for metadata_consumer in ("opsb_core.mcp.roles", "opsb_core.agents.adapters"):
        imports = reachable(graph, metadata_consumer)
        assert "opsb_core.mcp.tools" not in imports
        assert "opsb_core.mcp.server" not in imports
    assert "opsb_core.daemon.server" not in reachable(graph, "opsb_core.mcp.handlers_agents")


@pytest.mark.parametrize(("name", "role", "args", "message"), [
    ("sprint_start", "worker", {}, "disabled"),
    ("test", "recon", {}, "disabled"),
    ("test", "architect", {"level": "final"}, "architect seat"),
    ("submit_gate", "recon", {"enqueue": True}, "may preview"),
    ("submit_gate", "worker", {"force": True}, "must pass the platform gate"),
])
def test_aliases_enforce_role_and_subrole_permissions(tmp_path, name, role, args, message) -> None:
    for tool in (name, f"parhelion_{name}"):
        with pytest.raises(PermissionError, match=message):
            tools.call_tool(tool, args, tmp_path, role=role)


def test_jsonrpc_aliases_respect_worker_problem_and_bus_subrole(tmp_path) -> None:
    AgentBusStore(tmp_path).create_agent(
        {"agent_id": "recon-1", "driver": "codex", "role_label": "recon", "problem": "Owned"},
    )
    args = {"view": "history", "problem": "Other", "_worker_request": False, "_caller_role": "orchestrator"}
    calls = []
    for name in ("report", "parhelion_report"):
        with pytest.raises(PermissionError, match="staffed on Owned"):
            tools.call_tool(name, args, tmp_path, role="worker", agent_id="recon-1")
        calls.append(server.handle_jsonrpc_message(
            _request(name, args), tmp_path, role="worker", agent_id="recon-1",
        ))
    assert calls[0] == calls[1]
    assert calls[1]["result"]["isError"]
    assert "staffed on Owned" in json.loads(calls[1]["result"]["content"][0]["text"])["error"]

    for name in ("test", "parhelion_test"):
        status, response = server.handle_mcp_http_request(
            json.dumps(_request(name, {})).encode(), tmp_path, role="worker", agent_id="recon-1",
        )
        assert status == 200
        assert response["error"]["code"] == -32601
        assert "disabled for role 'recon'" in response["error"]["message"]


def test_jsonrpc_spill_read_alias_never_spills_again_and_meters_canonical_name(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(bound, "output_cap", lambda: 256)
    path = bound.write_spill(tmp_path, "report", "x" * 1200, agent_id="worker-1")
    args = {"path": str(path), "limit": 256}
    responses = [
        server.handle_jsonrpc_message(_request(name, args), tmp_path, role="worker", agent_id="worker-1")
        for name in ("spill_read", "parhelion_spill_read")
    ]
    assert responses[0] == responses[1]
    result = responses[1]["result"]
    assert not result["isError"]
    text = result["content"][0]["text"]
    assert len(text) > 256
    window = json.loads(text)
    assert window["next_offset"] == len(window["text"])
    assert bound.NO_SECOND_SPILL == ("spill_read",)
    assert bound.bound_output("parhelion_spill_read", window, tmp_path, cap=256)[0] == text
    assert list(bound.spill_root(tmp_path).rglob("*.json")) == [path]

    rows = mcp_meter.read_rows(tmp_path)
    assert [row["tool"] for row in rows] == ["spill_read", "spill_read"]
    assert not any(row["spilled"] for row in rows)
    rows.append({**rows[-1], "tool": "parhelion_spill_read"})
    assert mcp_meter.summarize(rows)["per_tool"]["spill_read"]["calls"] == 3


@pytest.mark.parametrize("name", ["agent_messages", "kb_query", "ledger", "report"])
def test_legacy_names_repage_identically(tmp_path, name) -> None:
    keys = paging.PAGE_KEYS[name]
    payload = {key: ["x" * 60] * 10 for key in keys}
    payload["page"] = {"offset": 3, "limit": 10, "total": 30}
    page = paging.repage(name, payload, 300)
    assert page is not None
    assert paging.repage(f"parhelion_{name}", payload, 300) == page
    assert page["next_cursor"] == paging.encode_cursor(3 + len(page[keys[0]]))
    text, meta = bound.bound_output(f"parhelion_{name}", payload, tmp_path, cap=300)
    assert json.loads(text) == page
    assert not meta["spilled"]


@pytest.mark.parametrize("prefix", [
    "", "parhelion_", "mcp__parhelion__", "mcp__parhelion__parhelion_",
    "Run mcp_parhelion_parhelion_", "parhelion__parhelion_",
])
def test_replay_recognizes_both_tool_spellings(tmp_path, prefix) -> None:
    path = tmp_path / "mesh-worker-1.jsonl"
    stamp = "2026-01-02T03:04:00+00:00"
    rows = [{"ts": stamp, "msg": {"method": "session/prompt", "params": {"sessionId": "s1"}}}]
    digest = {"summary": {"total": 1, "passed": 1, "counts": {"PASS": 1}},
              "timing": {"cases": {"01": {"min_us": 9.2}}},
              "baseline": {"geomean_speedup": 0.9}}
    settled = {"status": "finished", "request_id": "r1", "problem": "Op", "sha7": SHA[:7],
               "level": "standard", "digest": digest}
    calls = [
        ("test", {"problem": "Op", "sha": SHA}, {}),
        ("test_wait", {"request_id": "r1"}, settled),
        ("submit_gate", {"problem": "Op", "sha": SHA, "enqueue": True, "note": "Tile the inner loop"},
         {"sha": SHA, "short_sha": SHA[:7], "status_tag": "HOLD_LOW_GAIN", "enqueued": False}),
        ("agent_report", {"kind": "result", "summary": "Tiling was slower"}, {}),
        ("kb_query", {"query": "tiling"}, {}),
        ("wait", {}, {}),
        ("squad", {"to": "all", "evidence": {"class": "local"}}, {}),
    ]
    for index, (name, args, result) in enumerate(calls):
        for update in (
            {"sessionUpdate": "tool_call", "title": prefix + name, "rawInput": args},
            {"sessionUpdate": "tool_call_update", "content": {"text": json.dumps(result)}},
        ):
            rows.append({"ts": stamp, "msg": {"method": "session/update",
                         "params": {"update": {"toolCallId": str(index), **update}}}})
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    log = loader.load_agent(path)
    test, wait, *_ = log.tool_calls()
    assert [call.short_name for call in log.tool_calls()] == [name for name, _, _ in calls]
    assert all(call.is_platform for call in log.tool_calls())
    assert worker_boundary.short_tool(prefix + "test") == "test"
    assert actions.test_key(test) == (SHA[:7], "standard")
    assert probes.refuted(log.turns)[SHA[:7]]["why"] == "slower"
    assert [idea.source for idea in probes.extract_ideas(log.turns)] == ["gate_note", "report"]
    assert ledger_seed._test_record(wait)["sha"] == SHA[:7]
    assert {"experiment", "measurement", "hypothesis"} <= {
        row["type"] for row in ledger_seed.reconstruct(log.turns).rows()
    }
    assert ledger_seed._stage(log.turns) == "Tiling was slower"
    assert cost._owner_map([], [log]) == {("Op", SHA[:7]): "worker-1"}
    assert sprint_metrics.worker_poll_metrics([log], 1)["poll_total"] == 2
    assert set(sprint_metrics.tool_metrics([log], 1)) == {name for name, _, _ in calls}
    assert sprint_metrics.comms_metrics([log], 1)["broadcasts"] == 1
    assert any(line.startswith(f"gate {SHA[:7]}: HOLD_LOW_GAIN") for line in seeds.ledger_lines(log.turns))
    episode = {"episodes": [{"from": stamp, "until": stamp}]}
    stuck_replay.session_counts(episode, path, 5)
    assert episode["episodes"][0]["calls"] == {
        "total": len(calls), "kb_query": 1, "test_wait": 1, "first_test_wait_min": 0,
    }


def test_dsh_orchestrator_metrics_group_legacy_and_concise_names(tmp_path, monkeypatch) -> None:
    path = tmp_path / "session.v4.jsonl.zstd"
    events = [{"type": "tool/call", "data": {"name": name}}
              for name in ("wait", "parhelion_wait", "mcp__parhelion__wait", "mcp_parhelion_parhelion_status")]
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    monkeypatch.setattr(sources.usage, "decompress_zstd", lambda raw: raw)
    sessions = sources.orchestrator_sessions(tmp_path, None, None, paths=[path])
    assert sessions[0]["tool_counts"] == {"wait": 3, "status": 1}
