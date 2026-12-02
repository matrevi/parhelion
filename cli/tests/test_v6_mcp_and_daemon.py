"""WP4 acceptance at the MCP and authenticated HTTP entry points."""
from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core import config
from opsb_core.agents import inbox_runtime, outbox
from opsb_core.agents.manager import AgentMeshManager
from opsb_core.daemon import server
from opsb_core.mcp import call_tool, handlers_agents, list_tool_schemas
from opsb_core.services import submit_runner
from opsb_core.worker_access import worker_token


@pytest.fixture
def contest(tmp_path, monkeypatch):
    home = tmp_path / "platform"
    monkeypatch.setenv("PARHELION_HOME", str(home))
    monkeypatch.setenv("OPSB_HOME", str(home))
    monkeypatch.setenv("PARHELION_DISABLE_DAEMON_PROXY", "1")
    ws = tmp_path / "contest"
    repo = ws / "Op"
    repo.mkdir(parents=True)
    (ws / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": "Op", "path": "Op"}]}))

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q", "--template=")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Fixture")
    (repo / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.16)\n")
    (repo / "main.asc").write_text("int main() { return 0; }\n")
    (repo / "kernel.asc").write_text("void run_kernel() { single<<<1, nullptr>>>(); }\n")
    git("add", ".")
    git("commit", "-qm", "candidate")
    sha = git("rev-parse", "HEAD")
    result = ws / "results" / "Op" / sha
    result.mkdir(parents=True)
    (result / "result.json").write_text(json.dumps({"title": "Op", "sha": sha, "exit_code": 0,
                                                   "layout": "template", "finished_at": config.utc_now().isoformat()}))
    (result / "validation.log").write_text("EXTENDED_PASSED 12 cases\nEXTENDED_RC=0\n")
    mesh = AgentMeshManager()
    monkeypatch.setattr(handlers_agents, "_LOCAL_MANAGER", mesh)
    for aid, role, problem in [("reviewer", "bench_reviewer", "Op"), ("worker", "worker", "Op"),
                               ("other", "worker", "Other")]:
        mesh._store(ws).create_agent({"agent_id": aid, "driver": "codex", "role_label": role,
                                      "problem": problem, "seat": aid, "status": "idle"})
    yield ws, sha, mesh
    mesh.stop_all()


def _review(ws, sha, **args):
    return call_tool("reviewer_gate", {"problem": "Op", "sha": sha, "decision": "APPROVE",
                                      "rationale": "Reviewed the validation report", **args},
                     ws, role="bench_reviewer", agent_id="reviewer")


@pytest.mark.parametrize("risk", ["ESCAPE_LOCK", "LAST_QUOTA_SHOT", "DRIFT_ALERT", "force_high_risk"])
def test_reviewer_gate_defers_and_approval_survives_retry(contest, monkeypatch, risk):
    from scheduler.cli_bridge import SchedulerEngine

    ws, sha, mesh = contest
    store = mesh._store(ws)
    if risk == "ESCAPE_LOCK":
        journal = ws / "results" / "submit-queue-outcome.jsonl"
        journal.write_text("".join(json.dumps({"title": "Op", "status": "Wrong Answer",
                                              "submission_id": f"escape-{i}", "sha": "deadbee",
                                              "finished_at": f"2026-01-01T00:00:0{i}Z"}) + "\n" for i in range(3)))
    if risk == "LAST_QUOTA_SHOT":
        config_doc = config.ConfigRepository.load()
        config_doc["scheduler"]["daily_quota_limit"] = 1
        config.ConfigRepository.save(config_doc)
        assert SchedulerEngine(ws).gate.get_quota_status().remaining_today == 1
    if risk == "DRIFT_ALERT":
        mesh.board_post(ws, scope="Op", author_id="platform", author_role="platform", tag="RECEIPT",
                        body="DRIFT_ALERT from official timings", meta={"sha": "e" * 40, "drift_alerts": ["01"]})
    args = {"force_high_risk": True} if risk == "force_high_risk" else {}
    launches = []

    def launch(*positional, **_):
        launches.append(positional[3])
        return {"ok": True}

    monkeypatch.setattr(submit_runner, "spawn_jump_submit", launch)
    blocked = _review(ws, sha, allow_defer=False, **args)
    expected = "DRIFT_ALERT" if risk == "force_high_risk" else risk
    assert blocked["blocked_by"] == expected
    assert not outbox.list_approvals(store)
    deferred = _review(ws, sha, **args)
    assert (deferred["status"], deferred["decision"], deferred["risk_code"]) == ("deferred", "DEFERRED", expected)
    approval_id = deferred["approval_id"]
    assert _review(ws, sha, **args)["approval_id"] == approval_id
    assert not launches
    board = store.list_board_messages(scope="Op", tags=["GATE_DECISION"])
    assert board[-1]["meta"]["decision"] == "DEFERRED" and f"DEFERRED ({approval_id})" in board[-1]["body"]
    events = call_tool("outbox", {}, ws)
    assert events["unacked_count"] == 1 and events["events"][0]["meta"]["approval_id"] == approval_id
    with pytest.raises(PermissionError, match="approved reviewer submission"):
        _review(ws, sha, approval_id=approval_id)

    def resolve(decision):
        return call_tool("approval", {"action": "resolve", "approval_id": approval_id, "decision": decision}, ws)

    assert resolve("APPROVE")["approval"]["status"] == "approved"
    assert resolve("REJECT")["approval"]["decision"] == "APPROVE"
    batch = inbox_runtime.claim_batch(store, "reviewer:Op", "test")
    decision_events = [event for event in batch if event["event_type"] == "APPROVAL_RESOLVED"]
    assert len(decision_events) == 1 and decision_events[0]["payload"]["approval_id"] == approval_id
    assert call_tool("outbox", {"unacked_only": True}, ws)["events"] == []
    resumed = _review(ws, sha, approval_id=approval_id)
    if risk == "ESCAPE_LOCK":
        assert not resumed["ok"] and resumed["blocked_by"].startswith("ESCAPE_")
        assert not launches
    else:
        assert resumed["submitted"] and launches == [sha]
        assert _review(ws, sha, approval_id=approval_id)["already_applied"]
        assert [row["category"] for row in outbox.list_outbox(store)] == ["DEFERRED_APPROVAL", "GO_SUBMITTED"]


def test_problem_budget_is_checked_before_any_defer(contest):
    ws, sha, mesh = contest
    config_doc = config.ConfigRepository.load()
    config_doc["scheduler"]["problem_budgets"] = {"Op": 0}
    config.ConfigRepository.save(config_doc)
    assert _review(ws, sha, force_high_risk=True)["blocked_by"] == "PROBLEM_BUDGET_EXCEEDED"
    assert not outbox.list_approvals(mesh._store(ws))


@pytest.fixture
def daemon(contest, monkeypatch):
    ws, _, mesh = contest
    token = "operator-token"
    runtime = server.OpsbDaemonRuntime(workspace=ws, ssh_host="npu", port=0, token=token)
    runtime.agent_mesh = mesh
    handlers_agents.bind_daemon_agent_manager(mesh)
    stop = threading.Event()
    httpd = server._ThreadingHTTPServer(("127.0.0.1", 0), server._make_handler(runtime, stop))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()

    def request(method, path, body=None, auth=token):
        headers = {"X-Opsb-Token": auth, "Content-Type": "application/json"} if auth else {}
        with_connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
        try:
            with_connection.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            response = with_connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            with_connection.close()

    yield runtime, stop, request
    stop.set()
    httpd.shutdown()
    httpd.server_close()
    thread.join(2)
    handlers_agents.bind_daemon_agent_manager(None)


def test_always_on_http_routes_and_legacy_removal(contest, daemon, monkeypatch):
    ws, sha, mesh = contest
    runtime, _, request = daemon
    store = mesh._store(ws)
    assert request("GET", "/v1/outbox", auth=None)[0] == 401
    assert request("GET", "/v1/approvals", auth=worker_token(runtime.token, ws, "worker"))[0] == 401
    for method, path in [("GET", "/v1/memory/overview"), ("GET", "/v1/memory/crystals"),
                         ("POST", "/v1/memory/crystals"), ("POST", "/v1/memory/decay"),
                         ("POST", "/v1/memory/crystals/crystal-1/refute")]:
        assert request(method, path)[0] == 404

    ticket = outbox.create_approval(store, problem="Op", sha=sha, action="reviewer_gate_submit",
                                    risk_code="LAST_QUOTA_SHOT", summary="One slot left")
    second = outbox.emit_outbox(store, "GO_SUBMITTED", "Submitted", "Candidate submitted", problem="Other")
    code, page = request("GET", "/v1/outbox?unacked_only=1&limit=1")
    assert code == 200 and page["unacked_count"] == 2 and page["latest_seq"] == second["seq"]
    assert len(page["events"]) == 1
    assert request("GET", f"/v1/outbox?since_seq={page['events'][0]['seq']}")[1]["events"] == [second]
    assert request("POST", "/v1/outbox/ack", {"seqs": [second["seq"]]}) == (200, {"ok": True, "acked": 1})
    assert request("POST", "/v1/outbox/ack", {"ack_all": True}) == (200, {"ok": True, "acked": 1})

    code, pending = request("GET", "/v1/approvals?status=pending&problem=Op")
    assert code == 200 and pending["pending_count"] == 1 and pending["approvals"] == [ticket]
    woken = []

    def process(workspace):
        woken.append(workspace)
        assert "reviewer:Op" in inbox_runtime.pending_inboxes(store)

    monkeypatch.setattr(mesh, "process_pending_inboxes", process, raising=False)
    path = f"/v1/approvals/{ticket['approval_id']}/resolve"
    code, result = request("POST", path, {"decision": "APPROVE", "decided_by": "operator", "note": "Go ahead"})
    assert code == 200 and result["approval"]["decided_by"] == "operator" and woken == [ws]
    assert request("GET", "/v1/approvals")[1] == {"ok": True, "approvals": [], "pending_count": 0}
    assert request("POST", "/v1/approvals/missing/resolve", {"decision": "REJECT"})[0] == 404

    assert request("GET", "/v1/war-room")[0] == 400
    code, room = request("GET", "/v1/war-room?problem=Op")
    assert code == 200 and room["problem"] == room["pareto"]["problem"] == "Op"
    assert 0 < room["redlines_lines"] <= 25 and room["war_room_lines"] <= 60
    code, result = request("POST", "/v1/dream", {"problem": "Op", "reason": "test review"})
    assert code == 200 and result["dream"]["reason"] == "test review"
    assert request("GET", "/v1/war-room?problem=Op")[1]["last_dream_at"]

    code, result = request("POST", "/v1/timers", {"target_inbox": "dreamer:Op", "event_type": "RECHECK", "delay_sec": 60})
    assert code == 200 and len(result["timers"]) == 1
    timer = result["timers"][0]
    assert request("GET", "/v1/timers")[1]["timers"] == [timer]
    assert request("POST", "/v1/timers", {"action": "cancel", "timer_id": timer["timer_id"]}) == (
        200, {"ok": True, "timers": []})
    assert request("GET", "/v1/timers?status=cancelled")[1]["timers"][0]["timer_id"] == timer["timer_id"]
    assert request("POST", "/v1/timers", {"target_inbox": "reviewer:Op", "delay_sec": -1})[0] == 400

    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    code, reply = request("POST", "/v1/mcp", rpc)
    assert code == 200
    names = {tool["name"] for tool in reply["result"]["tools"]}
    assert len(names) == 42 and {"outbox", "approval", "war_room", "timer"} <= names
    assert all(not name.startswith("parhelion_") for name in names)


def test_wait_delivers_outbox_and_approval_changes(contest, daemon):
    ws, sha, mesh = contest
    _, _, request = daemon
    store = mesh._store(ws)
    body = {"sources": ["outbox", "approvals"], "timeout": 0, "problem": "Op"}
    code, quiet = request("POST", "/v1/events/wait", body)
    assert code == 200 and not quiet["changed"]
    ticket = outbox.create_approval(store, problem="Op", sha=sha, action="reviewer_gate_submit",
                                    risk_code="DRIFT_ALERT", summary="Drift observed")
    changed = call_tool("wait", {**body, "since": quiet["rev"], "timeout": 1}, ws)
    assert changed["changed"] and any("Approval requested" in line for line in changed["events"])
    outbox.resolve_approval(store, ticket["approval_id"], "APPROVE")
    code, decided = request("POST", "/v1/events/wait", {**body, "since": changed["rev"], "timeout": 1})
    assert code == 200 and any("approve" in line.lower() and ticket["approval_id"] in line for line in decided["events"])


def test_daemon_tick_fires_due_timer_before_waking_inbox(contest, daemon, monkeypatch):
    ws, _, mesh = contest
    runtime, stop, _ = daemon
    store = mesh._store(ws)
    timer = inbox_runtime.schedule_timer(store, "reviewer:Op", "RECHECK", delay_sec=0, payload={"x": 1})
    observed = []

    def wake(workspace):
        assert workspace == ws
        observed.extend(inbox_runtime.claim_batch(store, "reviewer:Op", "tick-test"))
        stop.set()

    monkeypatch.setattr(mesh, "process_pending_inboxes", wake, raising=False)
    monkeypatch.setattr(server, "INBOX_TICK_SEC", 0.01)
    thread = threading.Thread(target=runtime.maintain_inboxes, args=(stop,), daemon=True)
    thread.start()
    thread.join(2)
    assert not thread.is_alive()
    assert [(event["event_type"], event["payload"]) for event in observed] == [("RECHECK", {"x": 1})]
    assert inbox_runtime.list_timers(store, status="fired")[0]["timer_id"] == timer["timer_id"]


def test_worker_roles_use_own_war_room_and_timers(contest):
    ws, _, _ = contest

    def worker(name, **args):
        return call_tool(name, args, ws, role="worker", agent_id="worker")

    assert {"outbox", "approval"}.isdisjoint({s["name"] for s in list_tool_schemas("worker")})
    for name in ("outbox", "approval", "parhelion_outbox", "parhelion_approval"):
        with pytest.raises(PermissionError):
            worker(name)
    with pytest.raises(PermissionError):
        worker("wait", sources=["outbox"])
    with pytest.raises(PermissionError):
        worker("war_room", problem="Other", action="dream")
    assert worker("parhelion_war_room", action="read")["problem"] == "Op"
    note = worker("war_room", action="append_note", seat="spoofed", body="Specialized strided stencil")
    assert Path(note["path"]).name == "worker.md"
    assert worker("recall", query="strided stencil")["results"][0]["kind"] == "note"
    with pytest.raises(PermissionError):
        worker("timer", action="schedule", target_inbox="dreamer:Other")
    with pytest.raises(PermissionError):
        worker("timer", action="schedule", event_type="APPROVAL_RESOLVED")
    own = worker("parhelion_timer", action="schedule", delay_sec=180)["timers"][0]
    other = call_tool("timer", {"action": "schedule", "target_inbox": "reviewer:Other", "delay_sec": 180}, ws)["timers"][0]
    assert worker("timer")["timers"] == [own]
    with pytest.raises(PermissionError):
        worker("timer", action="cancel", timer_id=other["timer_id"])
    assert not worker("timer", action="cancel", timer_id=own["timer_id"])["timers"]
