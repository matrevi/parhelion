"""WP4 tests: first-principles architect seat, mode=explore, anti-premature-kill & high-bandwidth peer."""
from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.agents import peer, seat_plan, sprint  # noqa: E402
from opsb_core.agents.adapters import BaseWorkerAdapter  # noqa: E402
from opsb_core.agents.manager import AgentMeshManager  # noqa: E402
from opsb_core.services import test_runs  # noqa: E402


class FakeAdapter(BaseWorkerAdapter):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.turns: list[str] = []

    def send_turn(self, prompt, on_event=None):
        self.turns.append(prompt)
        return f"turn {len(self.turns)} done"

    def compact(self, checkpoint):
        return "compacted"

    def stop(self):
        pass


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "phome"))
    monkeypatch.setenv("PARHELION_DISABLE_DAEMON_PROXY", "1")
    monkeypatch.delenv("OPSB_DEVICE_ISOLATED", raising=False)
    ws = (tmp_path / "contest").resolve()
    ws.mkdir()
    mgr = AgentMeshManager(adapter_factory=FakeAdapter)
    monkeypatch.setattr(mgr, "_cached_doctor", lambda: {"diagnostics": [
        dict(kind="deepseek", auth_ok=True, binary_path="dsh", installed=True)]})
    yield ws, mgr
    mgr.stop_all()


def _git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "kernel.asc").write_text("// kernel\n", encoding="utf-8")
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"],
                 ["add", "."], ["commit", "-q", "-m", "baseline"]):
        subprocess.run(["git", "-C", str(path), *args], check=True)


def _make_contest(ws: Path, count: int = 2) -> list[str]:
    titles = [f"Op{i:02d}" for i in range(count)]
    for title in titles:
        _git_repo(ws / title)
    (ws / "opsb.workspace.json").write_text(json.dumps({
        "layout": "clean-agents-first",
        "problems": [{"title": t, "path": t, "difficulty": 2} for t in titles],
    }), encoding="utf-8")
    return titles


def _wait(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _write_test_record(ws: Path, *, agent_id: str, status: str, problem: str = "Op00") -> str:
    req_id = uuid.uuid4().hex
    rec = {
        "request_id": req_id,
        "problem": problem,
        "sha": "a" * 40,
        "level": "standard",
        "cases": [],
        "build_only": False,
        "compare": None,
        "agent_id": agent_id,
        "status": status,
        "created_at": "2026-11-30T10:00:00+00:00",
    }
    path = test_runs.registry_dir(ws) / f"{req_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")
    return req_id


# 1. seat_plan: architect role & explore mode ------------------------------------------------

def test_architect_constants_and_role_mapping():
    assert "explore" in seat_plan.MODES
    assert "architect" in seat_plan.CONTRACT_ROLES
    assert "architect" not in seat_plan.NON_TEST_ROLES
    assert seat_plan.seat_role("architect") == "architect"
    assert seat_plan.seat_role("architect-1") == "architect"
    assert seat_plan.seat_role("architect-3") == "architect"
    assert "architect" in seat_plan.TASKS
    task = seat_plan.TASKS["architect"]
    assert "parhelion_inspect" in task
    assert "probe" in task
    assert "parhelion_squad" in task


def test_explore_mode_expansion_and_normalize_specs():
    one = seat_plan.expand_seats("explore")
    assert [(s["seat"], s["role"], s["track"], s["collab"], s["testable"]) for s in one] == [
        ("solo", "worker", "sprint-solo", "orthogonal", True),
        ("architect", "architect", "sprint-architect", "orthogonal", True),
    ]
    assert seat_plan.DEVICE_HINT in one[1]["task"]

    explicit_one = seat_plan.expand_seats("explore", 1)
    assert [s["seat"] for s in explicit_one] == ["solo", "architect"]

    multi = seat_plan.expand_seats("explore", 3)
    assert [(s["seat"], s["role"], s["collab"], s["testable"]) for s in multi] == [
        ("solo", "worker", "orthogonal", True),
        ("architect-1", "architect", "orthogonal", True),
        ("architect-2", "architect", "orthogonal", True),
        ("architect-3", "architect", "orthogonal", True),
    ]

    specs = seat_plan.normalize_specs([{"title": "Op00", "role": "architect"}], mode="solo", tracks=None)
    assert specs == [{"title": "Op00", "mode": "solo", "seats": None, "role": "architect"}]
    with pytest.raises(ValueError, match="each problem object needs a title"):
        seat_plan.normalize_specs([{"role": "architect"}], mode="solo", tracks=None)
    with pytest.raises(ValueError, match="problem role must be"):
        seat_plan.normalize_specs([{"title": "Op00", "role": "wizard"}], mode="solo", tracks=None)


# 2. sprint: mode=explore & single-seat role=architect ---------------------------------------

def test_sprint_explore_and_single_architect_seat(env):
    ws, mgr = env
    titles = _make_contest(ws, 2)

    preview = sprint.start_sprint(mgr, ws, driver="deepseek", mode="explore", preview=True)
    assert [(s["problem"], s["seat"], s["role"]) for s in preview["assignments"]] == [
        (titles[0], "solo", "worker"),
        (titles[0], "architect", "architect"),
        (titles[1], "solo", "worker"),
        (titles[1], "architect", "architect"),
    ]

    started = sprint.start_sprint(mgr, ws, driver="deepseek", role="architect", problems=[titles[0]])
    assert started["ok"]
    slot, = started["assignments"]
    assert slot["seat"] == "architect" and slot["role"] == "architect"
    assert slot["branch"] == "sprint-architect" and slot["state"] == "started"
    agent = mgr._store(ws).get_agent(slot["agent_id"])
    assert agent["role_label"] == "architect"
    assert Path(agent["worktree"]).name == "sprint-architect"

    # Re-requesting reuses the live architect seat.
    reused = sprint.start_sprint(mgr, ws, driver="deepseek", role="architect", problems=[titles[0]])
    assert reused["assignments"][0]["state"] == "existing"
    assert reused["assignments"][0]["agent_id"] == slot["agent_id"]

    # After stopping the first architect seat, a new request opens architect-2 cleanly.
    mgr.stop_agent(ws, slot["agent_id"])
    second = sprint.start_sprint(mgr, ws, driver="deepseek", role="architect", problems=[titles[0]])
    assert second["assignments"][0]["seat"] == "architect-2"
    assert second["assignments"][0]["branch"] == "sprint-architect-2"
    assert second["assignments"][0]["state"] == "started"


def test_adjust_adds_architect_alongside_running_solo(env):
    ws, mgr = env
    title, = _make_contest(ws, 1)

    solo = sprint.start_sprint(mgr, ws, driver="deepseek", problems=[title])
    assert solo["assignments"][0]["seat"] == "solo"

    added = sprint.start_sprint(mgr, ws, driver="deepseek", adjust=True,
                                problems=[{"title": title, "role": "architect"}])
    assert added["ok"]
    assert [(s["seat"], s["role"], s["state"]) for s in added["assignments"]] == [
        ("architect", "architect", "started"),
    ]
    live = {(a["problem"], a["seat"], a["role_label"])
            for a in mgr._store(ws).list_agents(limit=-1) if a["status"] != "stopped"}
    assert live == {(title, "solo", "worker"), (title, "architect", "architect")}


# 3. sprint: anti-premature-kill protection --------------------------------------------------

def test_stop_protects_compacting_seat_until_forced(env):
    ws, mgr = env
    title, = _make_contest(ws, 1)
    aid = sprint.start_sprint(mgr, ws, driver="deepseek")["assignments"][0]["agent_id"]
    store = mgr._store(ws)
    assert _wait(lambda: store.get_agent(aid)["status"] == "idle")
    store.update_agent(aid, status="compacting")

    # Preview remains planned without mutating status.
    preview = sprint.start_sprint(mgr, ws, driver="deepseek", preview=True, stop=[f"{title}/solo"])
    assert preview["stopped"][0]["state"] == "planned"
    assert store.get_agent(aid)["status"] == "compacting"

    # Normal stop refuses to kill a compacting seat.
    refused = sprint.start_sprint(mgr, ws, driver="deepseek", stop=[f"{title}/solo"])
    slot = refused["stopped"][0]
    assert slot["state"] == "protected"
    assert slot["reason"] == "seat is compacting; wait for compaction to finish or pass force_stop=true with stop_reason"
    assert store.get_agent(aid)["status"] == "compacting"

    # Force stop overrides and records stop_reason in a system lifecycle message.
    forced = sprint.start_sprint(mgr, ws, driver="deepseek", stop=[f"{title}/solo"],
                                 force_stop=True, stop_reason="compaction stuck for 20m")
    fslot = forced["stopped"][0]
    assert fslot["state"] == "stopped" and fslot["forced"] is True
    assert fslot["stop_reason"] == "compaction stuck for 20m"
    assert store.get_agent(aid)["status"] == "stopped"
    lifecycle = [m["body"] for m in store.list_messages(agent_id=aid, direction="system")
                 if m["kind"] == "lifecycle"]
    assert any("compaction stuck for 20m" in body for body in lifecycle)


@pytest.mark.parametrize("run_status", ["queued", "running"])
def test_stop_protects_seat_with_inflight_test_run_until_forced_or_finished(env, run_status):
    ws, mgr = env
    titles = _make_contest(ws, 2)
    started = sprint.start_sprint(mgr, ws, driver="deepseek")
    aid_0 = started["assignments"][0]["agent_id"]
    aid_1 = started["assignments"][1]["agent_id"]
    store = mgr._store(ws)
    assert _wait(lambda: store.get_agent(aid_0)["status"] == "idle" and store.get_agent(aid_1)["status"] == "idle")

    req_id = _write_test_record(ws, agent_id=aid_0, status=run_status, problem=titles[0])

    # Seat with active test is protected even if stop_reason is given without force_stop=True.
    refused = sprint.start_sprint(mgr, ws, driver="deepseek", stop=[f"{titles[0]}/solo"],
                                  stop_reason="trying without force")
    slot = refused["stopped"][0]
    assert slot["state"] == "protected"
    assert slot["reason"] == "seat has an in-flight test run; pass force_stop=true with stop_reason to override"
    assert store.get_agent(aid_0)["status"] != "stopped"

    # Other seat (no in-flight test of its own) can still be stopped normally.
    other = sprint.start_sprint(mgr, ws, driver="deepseek", stop=[f"{titles[1]}/solo"])
    assert other["stopped"][0]["state"] == "stopped"
    assert store.get_agent(aid_1)["status"] == "stopped"

    # Force stop overrides and writes lifecycle message.
    forced = sprint.start_sprint(mgr, ws, driver="deepseek", stop=[f"{titles[0]}/solo"],
                                 force_stop=True, stop_reason="cancelling stale experiment")
    assert forced["stopped"][0]["state"] == "stopped"
    assert store.get_agent(aid_0)["status"] == "stopped"
    lifecycle = [m["body"] for m in store.list_messages(agent_id=aid_0, direction="system")
                 if m["kind"] == "lifecycle"]
    assert any("cancelling stale experiment" in body for body in lifecycle)

    # Sanity: finished test records do not protect a live seat.
    aid_new = sprint.start_sprint(mgr, ws, driver="deepseek", role="architect",
                                  problems=[titles[0]])["assignments"][0]["agent_id"]
    _write_test_record(ws, agent_id=aid_new, status="finished", problem=titles[0])
    # Mark old record finished too so only finished records exist.
    old_path = test_runs.registry_dir(ws) / f"{req_id}.json"
    old_doc = json.loads(old_path.read_text(encoding="utf-8"))
    old_doc["status"] = "finished"
    old_path.write_text(json.dumps(old_doc), encoding="utf-8")
    clean = sprint.start_sprint(mgr, ws, driver="deepseek", stop=[f"{titles[0]}/architect"])
    assert clean["stopped"][0]["state"] == "stopped"


# 4. peer: high bandwidth, zero-friction evidence & verified broadcast cooldown --------------

def test_peer_high_bandwidth_limits_and_claim_hint(tmp_path):
    assert peer.CLAIM_MAX == 600
    assert peer.ATTACH_MAX == 2400
    assert peer.BROADCAST_MIN_SEC == 600
    assert peer.BROADCAST_VERIFIED_MIN_SEC == 180
    assert "600" in peer.CLAIM_HINT

    # 500-char claim is accepted; 601-char claim is rejected.
    ok_item = peer.envelope(tmp_path, sender="a1", recipient="a2", claim="c" * 500)
    assert len(ok_item["claim"]) == 500
    with pytest.raises(ValueError, match="600"):
        peer.envelope(tmp_path, sender="a1", recipient="a2", claim="c" * 601)

    # 2000-char body stays inline; 2500-char body spills to attachment.
    inline = peer.envelope(tmp_path, sender="a1", recipient="a2", claim="inline design", message="m" * 2000)
    assert inline["detail"] == "m" * 2000 and inline["full"] == ""

    spilled = peer.envelope(tmp_path, sender="a1", recipient="a2", claim="long blueprint", message="m" * 2500)
    assert spilled["detail"] == "" and Path(spilled["full"]).is_file()
    assert "m" * 2500 in Path(spilled["full"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("omitted", [None, "", "   ", {}, {"class": "", "ref": ""}])
def test_peer_envelope_backfills_missing_evidence_and_marks_unverified(tmp_path, omitted):
    item = peer.envelope(tmp_path, sender="arch-1", recipient="solo-1",
                         claim="raw UB avoids TPipe overhead", evidence=omitted)
    assert item["evidence"] == {"class": "local", "ref": "worker-analysis"}
    rendered = peer.block(item)
    assert rendered.startswith("待验证 (local)")
    assert "evidence=local:worker-analysis" in rendered


def test_peer_envelope_still_validates_explicit_invalid_evidence(tmp_path):
    with pytest.raises(ValueError, match="evidence class must be one of"):
        peer.envelope(tmp_path, sender="a1", recipient="a2", claim="bad class",
                      evidence={"class": "magic", "ref": "r1"})
    with pytest.raises(ValueError, match="evidence class must be one of"):
        peer.envelope(tmp_path, sender="a1", recipient="a2", claim="bad class only",
                      evidence={"class": "magic"})
    with pytest.raises(ValueError, match="evidence.ref is required"):
        peer.envelope(tmp_path, sender="a1", recipient="a2", claim="empty ref",
                      evidence={"class": "local", "ref": ""})


def test_peer_broadcast_gate_verified_cooldown(tmp_path):
    peer.note_broadcast(tmp_path, "worker-1", now=1000.0)

    # At +100s: even verified breakthroughs wait the remaining 80s of the 180s window.
    early_paired = peer.broadcast_gate(tmp_path, "worker-1", role="worker", now=1100.0,
                                       evidence={"class": "paired", "ref": "run-1"})
    assert early_paired["allowed"] is False
    assert early_paired["window_sec"] == 180
    assert early_paired["retry_after_sec"] == 80.0

    # At +200s: paired & online_receipt are allowed, while local/omitted remain throttled (600s).
    for ev in ({"class": "paired", "ref": "pair-1"}, {"class": "online_receipt", "ref": "sub-1"}):
        ok = peer.broadcast_gate(tmp_path, "worker-1", role="worker", now=1200.0, evidence=ev)
        assert ok["allowed"] is True and ok["window_sec"] == 180 and ok["retry_after_sec"] == 0.0

    for ev in (None, {"class": "local", "ref": "run-2"}):
        blocked = peer.broadcast_gate(tmp_path, "worker-1", role="worker", now=1200.0, evidence=ev)
        assert blocked["allowed"] is False and blocked["window_sec"] == 600
        assert blocked["retry_after_sec"] == 400.0

    # Orchestrator is never throttled.
    orch = peer.broadcast_gate(tmp_path, "orchestrator", role="orchestrator", now=1001.0,
                               evidence={"class": "local", "ref": "note"})
    assert orch["allowed"] is True and orch["limited"] is False
