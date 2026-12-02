"""4.4 P34: user-ticked Harnesses and the doc-scout seat (request, question, answer card, findings).

Temporary PARHELION_HOME and workspaces only; no daemon, device, model or network.
"""
from __future__ import annotations

import datetime
import json

import pytest

from opsb_core.drivers import availability  # noqa: E402
from opsb_core.guidance import cards, gap, monitor, scout, settings  # noqa: E402
from opsb_core.ledger import store as lstore  # noqa: E402

S = settings({})
NOW = datetime.datetime(2026, 11, 26, 22, 0, tzinfo=datetime.timezone.utc)
AGENT = "dee-aaaaaa"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "ph"))
    monkeypatch.delenv("PARHELION_ALLOW_CLAUDE_WORKERS", raising=False)
    return tmp_path


@pytest.fixture()
def ws(home):
    root = (home / "contest").resolve()
    root.mkdir()
    (root / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": "Op", "path": "Op"}]}))
    return root


def test_available_harnesses_default_set_and_claude_opt_in(home):
    assert availability.available({}) == ["antigravity", "codex", "pi", "deepseek"]  # 4.3 behaviour
    assert availability.available({"agents": {"available_drivers": ["deepseek", "bogus"]}}) == ["deepseek"]
    assert availability.available({"agents": {"available_drivers": ["deepseek"]}, "allow_claude_workers": True}) \
        == ["deepseek", "claude"]
    cfg = {"agents": {"available_drivers": ["deepseek"]}}
    assert availability.refusal("codex", cfg).startswith("Harness 'codex' is not available")
    assert availability.choose("codex", cfg) == "deepseek" and availability.choose("deepseek", cfg) == "deepseek"
    assert availability.set_available(["deepseek"])["available_drivers"] == ["deepseek"]
    assert availability.available() == ["deepseek"]
    with pytest.raises(ValueError):
        availability.set_available(["nope"])


def test_cli_driver_available_sets_the_list(home, capsys):
    import argparse
    from opsb_core.commands import driver_mcp_cmd
    assert driver_mcp_cmd.run_driver(argparse.Namespace(driver_cmd="available", set="deepseek", json=True)) == 0
    assert json.loads(capsys.readouterr().out)["available_drivers"] == ["deepseek"]
    from opsb_core.drivers.registry import doctor_drivers
    doc = doctor_drivers()
    assert doc["available_drivers"] == ["deepseek"]
    assert {d["kind"]: d["available"] for d in doc["diagnostics"]}["codex"] is False


def test_spawn_pool_and_hot_state_respect_the_ticked_list(ws):
    from opsb_core.agents.manager import AgentMeshManager
    availability.set_available(["deepseek"])
    mgr = AgentMeshManager()
    diags = [{"kind": k, "installed": True, "binary_path": f"/bin/{k}", "auth_ok": True} for k in ("codex", "deepseek")]
    mgr._cached_doctor = lambda: {"active_driver": "antigravity", "diagnostics": diags}
    mgr._observed_driver_sessions = lambda w, d: ({}, [])
    with pytest.raises(ValueError, match="not available"):
        mgr.spawn_agent(ws, driver="codex", task="x", problem="")
    pool = mgr.get_harness_pool(ws)
    assert [d["kind"] for d in pool["eligible_external_drivers"]] == ["deepseek"]
    assert pool["dispatch_policy"]["available_drivers"] == ["deepseek"]
    assert [d["kind"] for d in mgr.build_hot_mesh(ws)["ready_drivers"]] == ["deepseek"]


def test_sprint_driver_choice_and_scout_role(ws):
    from opsb_core.agents import seat_plan, sprint
    availability.set_available(["deepseek"])

    class Mgr:
        def _cached_doctor(self):
            return {"diagnostics": []}
    with pytest.raises(ValueError, match="not available"):
        sprint.start_sprint(Mgr(), ws, driver="codex", preview=True)
    with pytest.raises(ValueError, match="needs the problems"):
        sprint.start_sprint(Mgr(), ws, role="scout", preview=True)
    assert seat_plan.seat_role("scout-2") == "scout" and "scout" in seat_plan.NON_TEST_ROLES
    occupied = {("Op", "scout"): {"status": "stopped"}}
    scout._log_path(ws).parent.mkdir(parents=True, exist_ok=True)
    scout._log_path(ws).write_text(json.dumps({"event": "requested", "problem": "Op", "question": "Q-TEXT"}) + "\n")
    seat = sprint.scout_seat(ws, "Op", occupied)
    assert seat["seat"] == "scout-2" and seat["role"] == "scout" and seat["task"].endswith("Q-TEXT")


def _triage():
    rows = [{"case": f"#{i:02d}", "ours_us": 10.0 * r, "tbest_us": 10.0} for i, r in enumerate([400, 300, 2], 1)]
    return gap.triage(rows, 5, S)


STUCK = {"class": "scale_mismatch", "signal": "2 of the top 3 gap cases are >= 50x tbest"}


class _Mgr:
    def __init__(self, ws):
        from opsb_core.agents.bus_store import AgentBusStore
        self.store = AgentBusStore(ws)

    def _store(self, ws):
        return self.store


def test_request_once_per_question_and_interval_with_the_exact_call(ws):
    availability.set_available(["deepseek"])
    mgr = _Mgr(ws)
    key = scout.key_of("Op", "scale_mismatch", _triage(), "abc1234")
    assert scout.due(ws, "Op", STUCK, None, key, NOW, S) == "scale_mismatch"
    text = scout.question("Op", STUCK, _triage(), reason="scale_mismatch", lead_ref="w/L-0003")
    assert "algorithm tier" in text and "execution unit" in text and "w/L-0003" in text
    scout.request(mgr, ws, "Op", AGENT, "scale_mismatch", text, key, S, now=NOW)
    msg = next(m for m in mgr.store.list_messages(limit=10) if m["kind"] == "scout_request")
    assert msg["priority"] == "strategic" and 'role="scout"' in msg["body"] and "deepseek" in msg["body"]
    assert scout.pending_question(ws, "Op") == text
    assert scout.due(ws, "Op", STUCK, None, key, NOW, S) == ""  # same question
    other = scout.key_of("Op", "scale_mismatch", _triage(), "def5678")
    assert scout.due(ws, "Op", STUCK, None, other, NOW, S) == ""  # inside the hourly interval
    plateau = {"class": "plateau", "signal": "flat"}
    card = {"card_id": "G-1", "class": "plateau", "status": "delivered",
            "delivered_at": (NOW - datetime.timedelta(minutes=40)).isoformat()}
    later = NOW + datetime.timedelta(minutes=61)
    assert scout.due(ws, "Op", plateau, card, other, later, S).startswith("still plateau after G-1")
    assert scout.due(ws, "Op", plateau, {**card, "status": "adopted"}, other, later, S) == ""


@pytest.mark.parametrize("outcome", ["started", "held", "error"])
def test_optional_scout_autospawn_uses_the_sprint_dispatcher(ws, monkeypatch, outcome):
    from opsb_core.agents.manager import AgentMeshManager

    availability.set_available(["deepseek"])
    (ws / "Op" / ".git").mkdir(parents=True)
    manager = AgentMeshManager()
    calls = []
    error = "dispatcher unavailable: " + "x" * 220

    def doctor():
        if outcome == "error":
            raise RuntimeError(error)
        return {"diagnostics": [{"kind": "deepseek", "installed": True,
                                 "binary_path": "/fake/deepseek", "auth_ok": True}]}

    def spawn(workspace, **kwargs):
        assert workspace == ws
        assert scout.pending_question(ws, "Op") == "Check the documented matrix-unit limit"
        assert any(row["kind"] == "scout_request" for row in manager._store(ws).list_messages(limit=10))
        calls.append(kwargs)
        if outcome == "held":
            return {"blocked": True, "reason": "provider hold"}
        return {"agent": {"agent_id": "dee-scout1", "status": "working"}}

    monkeypatch.setattr(manager, "_cached_doctor", doctor)
    monkeypatch.setattr(manager, "spawn_agent", spawn)
    result = scout.request(
        manager, ws, "Op", AGENT, "scale_mismatch", "Check the documented matrix-unit limit",
        "auto-scout", {"scout": {"auto_spawn": True, "driver": "deepseek"}}, now=NOW,
    )
    assert result["requested"] == "auto-scout" and result["driver"] == "deepseek"
    assert scout.pending_question(ws, "Op") == "Check the documented matrix-unit limit"
    messages = [row for row in manager._store(ws).list_messages(limit=10) if row["kind"] == "scout_request"]
    assert len(messages) == 1 and 'role="scout"' in messages[0]["body"]
    if outcome == "error":
        assert result["spawn_error"] == error[:200] and "spawned" not in result
        assert not calls
    else:
        assert result["spawned"] == ([] if outcome == "held" else ["dee-scout1"])
        (call,) = calls
        assert call["driver"] == "deepseek" and call["problem"] == "Op"
        assert call["role_label"] == "scout" and call["worktree_mode"] == "readonly"
        assert call["task"].endswith("Check the documented matrix-unit limit")


def test_scout_answer_becomes_a_card_with_ledger_reference(ws):
    availability.set_available(["deepseek"])
    mgr = _Mgr(ws)
    mgr.store.create_agent({"agent_id": AGENT, "driver": "deepseek", "problem": "Op", "worktree": str(ws)})
    rec = mgr.store.get_agent(AGENT)
    ctx = monitor.Context(ws, S, NOW)
    ctx.live = {AGENT}
    exps = [{"type": "experiment", "sha": "abc1234", "ts": NOW.isoformat()}]
    triage = _triage()
    own = lstore.Ledger(ws, "Op", AGENT, clock=NOW.isoformat)
    own.append("insight", {"claim": "unpublished implementation detail"}, source="worker")
    rows = lstore.read_problem(ws, "Op")
    assert monitor.scouting(mgr, ctx, rec, STUCK, triage, exps, rows, None) is None
    question = scout.pending_question(ws, "Op")
    assert f"{AGENT}/L-0001" in question and "unpublished implementation detail" not in question

    led = lstore.Ledger(ws, "Op", "dee-scout1", clock=NOW.isoformat)
    claim = ("docs: use the matrix unit above 256 for tall rows with irregular groups instead of scalar "
             "staging. Keep the longer notes in the ledger.")
    led.append("insight", {"claim": claim, "why": "guide 4.2",
                           "actionable_next": "move the N>=256 path"}, source="worker")
    rows = lstore.read_problem(ws, "Op")
    ctx.scouts = {"dee-scout1"}
    made = monitor.scouting(mgr, ctx, rec, STUCK, triage, exps, rows, None)
    assert made and made["class"] == "scout" and "dee-scout1/L-0001" in made["text"]
    highlight = next(line for line in made["text"].splitlines() if line.startswith("Highlights: "))
    assert highlight == f"Highlights: {claim[:90].rstrip()}"
    assert len(made["text"].encode("utf-8")) <= 800
    assert monitor.scouting(mgr, ctx, rec, STUCK, triage, exps, rows, None) is None  # answered once
    assert made["sources"] == [".parhelion/WAR_ROOM.md", "dee-scout1/L-0001"]


def test_scout_subrole_and_contract(ws, monkeypatch):
    from opsb_core.drivers import brief
    from opsb_core.mcp import tools
    assert "test" in tools.SUBROLE_DENIED["scout"] and "submit_gate" in tools.SUBROLE_DENIED["scout"]
    assert "scout" in tools.WORKER_SUBROLES
    repo = ws / "Op"
    repo.mkdir()
    text = brief.compose_seat_contract(ws, "scout", problem="Op", worktree=repo, goal="answer")
    assert "mirror is still empty" in text and "note type=insight" in text
    from opsb_core.commands import docs_cmd
    page = ws / "guide.md"
    page.write_text("# guide\n")
    assert docs_cmd.add([str(page)])["files"] == 1
    text = brief.compose_seat_contract(ws, "scout", problem="Op", worktree=repo, goal="answer")
    assert f"`{docs_cmd.mirror_dir()}` first" in text and "note type=insight" in text
    assert len(text[text.index("# Op · scout"):].encode("utf-8")) <= brief.MAX_BRIEF_BYTES


def test_a_live_scout_card_is_not_superseded_by_the_stuck_class(ws, monkeypatch):
    mgr = _Mgr(ws)
    mgr.store.create_agent({"agent_id": AGENT, "driver": "deepseek", "problem": "Op", "worktree": str(ws)})
    mgr.store.update_agent(AGENT, status="working")
    led = lstore.Ledger(ws, "Op", AGENT)
    for i in range(3):
        led.append("experiment", {"claim": f"r{i}", "outcome": "WA", "scope": {"cases": ["05"]},
                                  "actual_outcome": {"level": "standard"}, "test_run_id": f"r{i}"})
    cards.issue(ws, AGENT, "Op", "scout", "[guide G-? · scout · Op] read findings", {}, repeat_sec=0)
    monkeypatch.setattr(monitor, "settings", lambda: dict(S))
    monitor.tick(mgr, ws, force=True)
    seat = cards.read_seats(ws)[AGENT]
    assert seat["class"] == "wa_loop" and seat["card"]["class"] == "scout"


def test_scout_is_told_to_grow_the_docs_mirror(ws):
    from opsb_core.commands import docs_cmd
    from opsb_core.drivers import brief
    from opsb_core import worker_boundary
    (ws / "Op").mkdir()
    mirror = docs_cmd.status()
    contract = brief.compose_seat_contract(ws, "scout", problem="Op", worktree=ws / "Op", goal="answer")
    assert f"{mirror['docs_dir']}/web/<short-name>.md" in contract
    assert len(contract[contract.index("# Op · scout"):].encode("utf-8")) <= brief.MAX_BRIEF_BYTES
    # a worker writing a fetched page into the mirror is not a boundary hit
    assert worker_boundary.classify_text(f"cat > {mirror['docs_dir']}/web/a.md") == []


def test_a_long_orchestrator_goal_survives_the_brief_cap(ws):
    """4.4.3: the 4.4.2 run's goal was cut after 'QuantScaleCali' because it came last in a full brief."""
    from opsb_core.drivers import brief
    goal = ("Work only on four problems: FFT3DBatchComplex, QuantScaleCalib, NeighborListPbcFixedK, "
            "EdgeIndexCoalesce. Start with sprint_start(mode=\"race\", seats=3). " * 4)
    text = brief._clean_sprint_brief(ws, [], goal)
    assert len(text.encode("utf-8")) <= brief.MAX_ORCHESTRATOR_BRIEF_BYTES
    assert text.startswith("# Parhelion Contest Orchestrator\nUser goal: Work only on four problems")
    assert 'NeighborListPbcFixedK, EdgeIndexCoalesce. Start with sprint_start(mode="race", seats=3)' in text
    short = brief._clean_sprint_brief(ws, [], "Raise QuantScaleCalib")
    assert short.endswith("\n\nUser goal: Raise QuantScaleCalib")  # a short goal keeps its old place


def test_platform_rows_are_not_an_answer_and_a_replaced_seat_gets_its_answer(ws):
    """4.4.5: in the 4.4.4 run the scout's platform boundary row closed the request before its findings
    came, and the requesting seat was replaced before any answer could reach it."""
    availability.set_available(["deepseek"])
    mgr = _Mgr(ws)
    mgr.store.create_agent({"agent_id": "dee-new000", "driver": "deepseek", "problem": "Op", "worktree": str(ws)})
    rec = mgr.store.get_agent("dee-new000")
    key = scout.key_of("Op", "scale_mismatch", _triage(), "abc1234")
    scout.request(mgr, ws, "Op", "dee-old000", "scale_mismatch", "Q", key, S, now=NOW)  # asked by a gone seat
    ctx = monitor.Context(ws, S, NOW)
    ctx.live = {"dee-new000"}
    ctx.scouts = {"dee-scout1"}
    led = lstore.Ledger(ws, "Op", "dee-scout1", clock=NOW.isoformat)
    led.append("constraint", {"claim": "worker boundary: platform_state"})  # platform-written
    led.append("insight", {"claim": "Use MCP report views only", "why": "peer message from orchestrator"},
               source="peer")  # a squad broadcast recorded in the scout's ledger
    rows = lstore.read_problem(ws, "Op")
    exps = [{"type": "experiment", "sha": "abc1234", "ts": NOW.isoformat()}]
    triage = _triage()
    assert monitor.scouting(mgr, ctx, rec, None, triage, exps, rows, None) is None
    assert scout.answers(rows, ctx.scouts, NOW.isoformat()) == []
    # Without the live set, a request of another seat stays with that seat.
    assert scout.open_request(ws, "Op", "dee-zzz999") is None

    led.append("insight", {"claim": "docs: sort path for tall-skinny rows", "why": "guide 5.7.1"}, source="worker")
    rows = lstore.read_problem(ws, "Op")
    made = monitor.scouting(mgr, ctx, rec, None, triage, exps, rows, None)
    assert made and "dee-scout1/L-0003" in made["text"] and "L-0001" not in made["text"]
    assert "L-0002" not in made["text"]  # the peer broadcast is not the scout's answer
    assert "Highlights: docs: sort path for tall-skinny rows" in made["text"]
    assert "worker boundary" not in made["text"] and "Use MCP report views only" not in made["text"]
    assert cards.read_seats(ws)["dee-new000"]["card"]["card_id"] == made["card_id"]
