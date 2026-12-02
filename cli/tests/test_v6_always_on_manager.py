"""Exercise the always-on manager with the real inbox, pool, Outbox and memory runtime."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opsb_core.agents import blackboard, inbox_runtime, outbox
from opsb_core.agents.adapters import BaseWorkerAdapter
from opsb_core.agents.concurrency_pool import LLMConcurrencyPool
from opsb_core.agents.event_hub import EventHub, normalize_sources
from opsb_core.agents.manager import AgentMeshManager
from opsb_core.agents.seat_plan import expand_seats
from opsb_core.agents.sprint import start_sprint
from opsb_core.drivers import availability
from opsb_core.memory_v6 import dreamer, notes, redlines, war_room

TITLE = "Op"
DRIVER = "deepseek"
MODEL = "test-model"


class Adapter(BaseWorkerAdapter):
    def __init__(self, *args, hook, **kwargs):
        super().__init__(*args, **kwargs)
        self.hook = hook
        self.prompts = []
        self.stops = 0

    def send_turn(self, prompt, on_event=None):
        if self.pid is None:
            self.pid = self.pgid = 12345
            self.native_session_id = f"session-{self.agent_id}"
            self.on_spawn(self.pid, self.pgid)
        self.prompts.append(prompt)
        return self.hook(self, prompt)

    def stop(self):
        self.stops += 1
        self.pid = self.pgid = None


@pytest.fixture
def contest(tmp_path, monkeypatch):
    ws = tmp_path.resolve()
    repo = ws / TITLE
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com",
                    "commit", "-q", "--allow-empty", "-m", "baseline"], check=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (ws / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": TITLE, "path": TITLE}]}))
    monkeypatch.setattr(availability, "available", lambda *a, **kw: [DRIVER])
    monkeypatch.setattr(availability, "refusal", lambda *a, **kw: "")
    adapters = {}
    managers = []

    def make_manager(pool=None, hook=lambda adapter, prompt: ""):
        def factory(*args, **kwargs):
            adapter = Adapter(*args, hook=hook, **kwargs)
            adapters.setdefault(adapter.agent_id, []).append(adapter)
            return adapter

        manager = AgentMeshManager(adapter_factory=factory, concurrency_pool=pool)
        monkeypatch.setattr(manager, "_cached_doctor", lambda: {"active_driver": "codex", "diagnostics": [
            {"kind": DRIVER, "installed": True, "auth_ok": True, "binary_path": "fake"}]})
        managers.append(manager)
        return manager

    yield ws, sha, adapters, make_manager
    for manager in managers:
        manager.stop_all()


def eventually(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    pytest.fail("Timed out waiting for the manager state")


def spawn(manager, ws, role="architect", task="Run the requested turn"):
    return manager.spawn_agent(ws, driver=DRIVER, model=MODEL, role_label=role, task=task,
                               problem=TITLE, worktree_mode="readonly", _sprint=True)["agent"]


def card(manager, ws, body, tag="SUBMIT_REQ", **kwargs):
    return manager.board_post(ws, scope=TITLE, author_id="platform", author_role="platform",
                              tag=tag, body=body, **kwargs)


def inbox_rows(store, key):
    with closing(store._connect()) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM event_inbox WHERE inbox_key = ? ORDER BY id", (key,))]


def test_reviewer_sleeps_coalesces_and_releases_after_one_turn(contest):
    ws, _, adapters, make_manager = contest
    manager = make_manager()
    sprint = start_sprint(manager, ws, driver=DRIVER, role="bench_reviewer")
    seat, = sprint["assignments"]
    aid = seat["agent_id"]
    store = manager._store(ws)
    key = inbox_runtime.reviewer_inbox_key(TITLE)
    assert seat["lifecycle_mode"] == "sleep_wake"
    assert store.get_agent(aid)["status"] == "sleeping" and store.get_agent(aid)["pid"] is None
    assert not adapters and manager.concurrency_pool.snapshot()["total_active"] == 0
    repeated, = start_sprint(manager, ws, driver=DRIVER, role="bench_reviewer")["assignments"]
    assert repeated["state"] == "existing" and repeated["agent_id"] == aid

    card(manager, ws, "first candidate", event_key="candidate:1")
    card(manager, ws, "second candidate", event_key="candidate:2")
    card(manager, ws, "duplicate candidate", event_key="candidate:2")
    eventually(lambda: [row["status"] for row in inbox_rows(store, key)] == ["done", "done"])
    adapter, = adapters[aid]
    prompt, = adapter.prompts
    assert prompt.startswith(redlines.read_redlines(ws) + "\n\n" + war_room.read_war_room(ws, TITLE))
    assert prompt.index("first candidate") < prompt.index("second candidate")
    assert "duplicate candidate" not in prompt and adapter.stops == 1
    row = store.get_agent(aid)
    assert (row["status"], row["pid"], row["pgid"], row["native_session_id"], row["turn_count"]) == (
        "sleeping", None, None, "", 1,
    )
    assert manager.concurrency_pool.snapshot()["total_active"] == 0


def test_pooled_turns_reuse_session_and_reviewer_goes_first(contest):
    ws, _, adapters, make_manager = contest
    started, release = threading.Event(), threading.Event()
    order = []

    def hook(adapter, prompt):
        order.append(adapter.agent_id)
        if "first architect" in prompt:
            started.set()
            assert release.wait(5)
        return ""

    pool = LLMConcurrencyPool(default_limit=1)
    manager = make_manager(pool, hook)
    store = manager._store(ws)
    first = spawn(manager, ws, task="first architect")["agent_id"]
    try:
        assert started.wait(5)
        second = spawn(manager, ws, task="second architect")["agent_id"]
        reviewer = spawn(manager, ws, role="bench_reviewer", task="")["agent_id"]
        eventually(lambda: pool.snapshot()["total_queued"] == 1)
        card(manager, ws, "review this SHA")
        eventually(lambda: pool.snapshot()["total_queued"] == 2)
        assert store.get_agent(first)["status"] == "working"
        assert store.get_agent(second)["status"] == store.get_agent(reviewer)["status"] == "queued"
        assert reviewer not in adapters
    finally:
        release.set()
    eventually(lambda: store.get_agent(second)["status"] == "idle")
    assert order == [first, reviewer, second]
    session = store.get_agent(first)["native_session_id"]
    manager.send_message(ws, first, "Use the completed test's report.")
    eventually(lambda: store.get_agent(first)["turn_count"] == 2 and store.get_agent(first)["status"] == "idle")
    assert store.get_agent(first)["native_session_id"] == session
    assert len(adapters[first]) == 1 and adapters[first][0].stops == 0
    assert all(seat["lifecycle_mode"] == "pooled_session" for seat in expand_seats("dual"))


def test_reviewer_events_arriving_during_a_wake_get_the_next_lease(contest):
    ws, _, adapters, make_manager = contest
    started, release = threading.Event(), threading.Event()

    def hook(adapter, prompt):
        if "first batch" in prompt:
            started.set()
            assert release.wait(5)
            raise RuntimeError("tool unavailable")
        return ""

    manager = make_manager(hook=hook)
    aid = spawn(manager, ws, role="bench_reviewer", task="")["agent_id"]
    store = manager._store(ws)
    key = inbox_runtime.reviewer_inbox_key(TITLE)
    try:
        card(manager, ws, "first batch")
        assert started.wait(5)
        assert store.get_agent(aid)["pid"] == 12345
        card(manager, ws, "second batch")
        assert [row["status"] for row in inbox_rows(store, key)] == ["leased", "pending"]
        assert manager.process_pending_inboxes(ws) == 0
    finally:
        release.set()

    eventually(lambda: [row["status"] for row in inbox_rows(store, key)] == ["failed", "done"])
    first, second = adapters[aid]
    assert len(first.prompts) == len(second.prompts) == first.stops == second.stops == 1
    assert "second batch" in second.prompts[0]
    assert store.get_agent(aid)["status"] == "sleeping" and store.get_agent(aid)["pid"] is None


def test_429_retries_same_prompt_with_suffix_without_suspension(contest):
    ws, _, adapters, make_manager = contest
    pool = LLMConcurrencyPool(default_limit=4, base_backoff_sec=0.04)

    def hook(adapter, prompt):
        if prompt.startswith("Fixed prefix") and adapter.prompts.count(prompt) == 1:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return ""

    manager = make_manager(pool, hook)
    store = manager._store(ws)
    aid = spawn(manager, ws)["agent_id"]
    eventually(lambda: store.get_agent(aid)["status"] == "idle")
    blackboard.post_board_message(store, scope=TITLE, author_id="platform", author_role="platform", tag="INSIGHT",
                                  body="Fresh timing evidence", mentions=[f"@{aid}"])
    manager.send_message(ws, aid, "Fixed prefix")
    eventually(lambda: store.get_agent(aid)["turn_count"] == 2 and store.get_agent(aid)["status"] == "idle")
    adapter, = adapters[aid]
    retry_prompts = [prompt for prompt in adapter.prompts if prompt.startswith("Fixed prefix")]
    assert len(retry_prompts) == 2 and retry_prompts[0] == retry_prompts[1]
    assert retry_prompts[0].startswith("Fixed prefix\n\n[BLACKBOARD UPDATES")
    bucket, = pool.snapshot()["buckets"]
    assert (bucket["limit"], bucket["rate_limit_hits"]) == (2, 1)
    assert adapter.stops == 0 and not manager.suspended_keys(ws) and not outbox.list_outbox(store)

    card(manager, ws, "Review the paired result", "BENCH_UPDATE")
    eventually(lambda: any(p.startswith(blackboard.BOARD_SYNC_PROMPT) for p in adapter.prompts))
    sync = adapter.prompts[-1]
    assert sync.startswith(f"{blackboard.BOARD_SYNC_PROMPT}\n\n[BLACKBOARD UPDATES")


def test_directed_followup_wakes_the_named_calibration_seat(contest):
    ws, _, adapters, make_manager = contest
    manager = make_manager()
    reviewer = spawn(manager, ws, role="bench_reviewer")["agent_id"]
    calibrator = spawn(manager, ws, role="reviewer")["agent_id"]
    assert manager.send_message(ws, calibrator, "Check the published suite.")["woken"]
    store = manager._store(ws)
    key = f"reviewer-seat:{calibrator}"
    eventually(lambda: [row["status"] for row in inbox_rows(store, key)] == ["done"])
    assert reviewer not in adapters
    assert "Check the published suite." in adapters[calibrator][0].prompts[0]


@pytest.mark.parametrize(("error", "attempts", "key"), [
    ("HTTP 401 Unauthorized", 1, DRIVER),
    ("HTTP 429 insufficient_quota", 1, f"{DRIVER}:{MODEL}"),
    ("HTTP 429 Too Many Requests", 2, f"{DRIVER}:{MODEL}"),
])
def test_only_hard_faults_suspend_and_emit_once(contest, error, attempts, key):
    ws, _, adapters, make_manager = contest

    def failed(adapter, prompt):
        raise RuntimeError(error)

    manager = make_manager(LLMConcurrencyPool(default_limit=1, base_backoff_sec=0.01, hard_fault_threshold=2), failed)
    aid = spawn(manager, ws)["agent_id"]
    store = manager._store(ws)
    eventually(lambda: len(outbox.list_outbox(store)) == 1 and adapters[aid][0].stops == 1)
    assert manager.suspended_keys(ws) == {key}
    assert len(adapters[aid][0].prompts) == attempts
    manager.suspend_driver(ws, DRIVER, error, model=MODEL)
    event, = outbox.list_outbox(store)
    assert event["category"] == "PROVIDER_DEGRADED"
    assert store.get_agent(aid)["status"] == "error"


def test_exhausted_soft_retries_keep_session_open(contest):
    ws, _, adapters, make_manager = contest

    def hook(adapter, prompt):
        if "temporarily throttled" in prompt:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return ""

    pool = LLMConcurrencyPool(default_limit=1, base_backoff_sec=0, hard_fault_threshold=20)
    manager = make_manager(pool, hook)
    store = manager._store(ws)
    aid = spawn(manager, ws, task="temporarily throttled")["agent_id"]
    eventually(lambda: store.get_agent(aid)["status"] == "idle")
    adapter, = adapters[aid]
    assert len(adapter.prompts) == 4
    manager.send_message(ws, aid, "Try a new turn")
    eventually(lambda: store.get_agent(aid)["turn_count"] == 2 and store.get_agent(aid)["status"] == "idle")
    assert len(adapter.prompts) == 5 and adapter.stops == 0 and not manager.suspended_keys(ws)


def test_receipts_drive_quiet_outbox_and_real_dreamer(contest):
    ws, sha, _, make_manager = contest
    manager = make_manager()
    store = manager._store(ws)
    journal = ws / "results" / "submit-queue-outcome.jsonl"
    local = journal.parent / TITLE / sha
    local.mkdir(parents=True)
    (local / "result.json").write_text('{"exit_code": 0}')
    (local / "validation.log").write_text("VERIFY OK\n")
    notes.append_note(ws, TITLE, "algorithm", f"The local run suggests that {sha} is a valid candidate.")
    rows = [{"title": TITLE, "sha": f"{i:040x}" if i != 1 else sha, "submission_id": f"s{i}",
             "submitted_at": f"2026-12-01T00:00:{i:02}Z", "status": "Pass" if i == 0 else "Wrong Answer",
             "score": 10 if i == 0 else None, "drift_alerts": ["case-1"] if i == 0 else []} for i in range(7)]
    journal.write_text("".join(json.dumps(row) + "\n" for row in rows))
    manager.deliver_judgements(ws, 5)

    review_key = inbox_runtime.reviewer_inbox_key(TITLE)
    dream_key = inbox_runtime.dreamer_inbox_key(TITLE)
    expected = ["DRIFT_ALERT", "ESCAPE", "NO_GAIN", "STAGNATION"]
    assert [row["event_type"] for row in inbox_rows(store, dream_key)] == expected
    eventually(lambda: all(row["status"] == "done" for row in inbox_rows(store, dream_key)))
    assert [row["event_type"] for row in inbox_rows(store, review_key)].count("JUDGE_RECEIPT") == 7
    assert [row["event_type"] for row in inbox_rows(store, review_key)].count("ESCAPE") == 1
    assert dreamer.last_dream_meta(ws, TITLE)["refuted_count"] == 1
    assert f"[REFUTED @ s1]" in war_room.read_war_room(ws, TITLE)
    assert sha[:7] in war_room.read_war_room(ws, TITLE)
    insight, = manager.board_read(ws, scope=TITLE, tags=["INSIGHT"])["messages"]
    assert "1 refuted SHA(s)" in insight["body"]
    events = outbox.list_outbox(store)
    assert [event["category"] for event in events].count("OFFICIAL_RECEIPT") == 7
    assert [event["category"] for event in events].count("ESCAPE_DETECTED") == 1
    assert [event["category"] for event in events].count("STAGNATION_HANDOFF") == 1

    with journal.open("a") as handle:
        handle.write(json.dumps(rows[-1]) + "\n")
    manager.deliver_judgements(ws, 5)
    assert outbox.list_outbox(store) == events
    assert [row["event_type"] for row in inbox_rows(store, dream_key)] == expected


def test_daemon_tick_fires_timer_and_empty_dream_stays_quiet(contest):
    ws, _, _, make_manager = contest
    manager = make_manager()
    store = manager._store(ws)
    dreamer.run_dream(ws, TITLE, reason="seed")
    key = inbox_runtime.dreamer_inbox_key(TITLE)
    inbox_runtime.schedule_timer(store, key, "TIMER", delay_sec=0)
    manager.deliver_judgements(ws, 5)
    eventually(lambda: [row["status"] for row in inbox_rows(store, key)] == ["done"])
    assert dreamer.last_dream_meta(ws, TITLE)["changed"] is False
    assert not store.list_board_messages(tags=["INSIGHT"]) and not outbox.list_outbox(store)


def test_replacement_refreshes_memory_before_opening_the_seat(contest):
    ws, _, _, make_manager = contest
    manager = make_manager()
    start_sprint(manager, ws, driver=DRIVER, replace=[TITLE], preview=True)
    assert dreamer.last_dream_meta(ws, TITLE) is None
    seat, = start_sprint(manager, ws, driver=DRIVER, replace=[TITLE])["replaced"]
    assert seat["state"] == "started"
    meta = dreamer.last_dream_meta(ws, TITLE)
    assert meta["reason"] == "seat_replacement"
    row = manager._store(ws).get_agent(seat["agent_id"])
    assert meta["ts"] <= row["created_at"]
    assert war_room.war_room_path(ws, TITLE).is_file()


def test_quiet_wait_sources_and_hot_mesh_counts(contest):
    ws, sha, _, make_manager = contest
    manager = make_manager()
    seat = spawn(manager, ws, role="bench_reviewer", task="")
    store = manager._store(ws)
    hub = EventHub(ws, store, background=False, coalesce_sec=0)
    assert {"outbox", "approvals"}.issubset(normalize_sources(None))
    rev = hub.rev
    store.append_message(seat["agent_id"], "worker_to_orch", "progress", "ordinary progress")
    event = outbox.emit_outbox(store, "GO_SUBMITTED", "Submitted", "Formal evidence", problem=TITLE,
                               meta={"agent_id": seat["agent_id"]})
    ticket = outbox.create_approval(store, problem=TITLE, sha=sha, action="submit", risk_code="test",
                                    summary="Approve?", requested_by=seat["agent_id"])
    result = hub.wait(since=rev, sources=["outbox", "approvals"], timeout=0)
    assert len(result["events"]) == 3
    assert any("GO_SUBMITTED" in line for line in result["events"])
    assert any("DEFERRED_APPROVAL" in line for line in result["events"])
    assert any(ticket["approval_id"] in line and "pending" in line for line in result["events"])
    assert not hub.wait(role="worker", agent_id=seat["agent_id"], since=rev,
                        sources=["outbox", "approvals"], timeout=0)["changed"]
    mesh = manager.build_hot_mesh(ws)
    assert mesh["concurrency_pool"] == manager.concurrency_pool.snapshot()
    worker, = mesh["external_workers"]
    assert worker["lifecycle_mode"] == "sleep_wake"
    assert (mesh["outbox_unacked_count"], mesh["pending_approvals_count"]) == (2, 1)
    outbox.ack_outbox(store, [event["seq"]])
    outbox.resolve_approval(store, ticket["approval_id"], "REJECT")
    decision = hub.wait(since=result["rev"], until=["approvals"], timeout=0)
    line, = decision["events"]
    assert "rejected" in line
    mesh = manager.build_hot_mesh(ws)
    assert (mesh["outbox_unacked_count"], mesh["pending_approvals_count"]) == (0, 0)
