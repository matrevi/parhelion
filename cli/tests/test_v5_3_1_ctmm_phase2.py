"""CTMM Phase 2 contracts, using isolated state and a local HTTP handler."""
from __future__ import annotations

import datetime as dt
import http.client
import json
import math
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

CLI = Path(__file__).resolve().parents[1]
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from opsb_core import __version__, config
from opsb_core.agents.bus_store import AgentBusStore
from opsb_core.cli_app import main
from opsb_core.daemon import hot_reload, server
from opsb_core.guidance import cards, monitor, settings as guide_settings
from opsb_core.ledger import auto, gitref, handoff, store
from opsb_core.memory import api, async_distiller as distill, bandit, crystals, graph_store, stigmergy, whisper
from opsb_core.memory.schema import (
    BottleneckSignature, CrystalEvidence, CrystalOrigin, CrystalTemporal, ThoughtCrystal, estimate_tokens,
)
from opsb_core.memory.signature import score_crystal_for_worker
from opsb_core.services import queue_service

NOW = dt.datetime(2026, 12, 1, 8, tzinfo=dt.timezone.utc)
SHA = "a" * 40
SIG = BottleneckSignature(bottlenecks=("mte2",), exec_unit_shift="vector_to_cube", dtypes=("fp16",))


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(config, "utc_now", lambda: NOW)
    ws = tmp_path / "contest"
    ws.mkdir()
    return ws


def crystal(cid, *, kind="analog_template", model="codex", sig=SIG, text="Pipeline fp16 input staging"):
    return ThoughtCrystal(
        cid, kind, text, origin=CrystalOrigin(problem=cid, model_family=model),
        signature=sig, evidence=CrystalEvidence(tier="online_receipt"),
        temporal=CrystalTemporal(created_at=NOW.isoformat(), updated_at=NOW.isoformat()),
    )


def stored(ws, cid, **kwargs):
    return crystals.save_crystal(ws, crystal(cid, **kwargs), verify_evidence=False, now=NOW)


def note(text):
    return {"type": "insight", "problem": "Op", "claim": text}


def test_persistent_queue_deduplicates_concurrent_writers_and_replays(ws):
    event = note("Move staging to MTE2 and reuse one UB page.")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _: distill.enqueue_distill_job(ws, event, event_type="note", event_key="event-1"), range(8),
        ))
    assert sum(r["enqueued"] for r in results) == 1
    assert distill.enqueue_distill_job(ws, note("Try a separate cube transfer."), event_type="note")["enqueued"]
    first = distill.drain_distill_queue(ws, max_jobs=1, now=NOW)
    assert first["processed"] == 1 and first["results"][0]["event_key"] == "event-1"
    assert first["results"][0]["mode"] == "deterministic"
    assert distill.enqueue_distill_job(ws, event, event_type="note", event_key="event-1")["duplicate"]
    assert distill.drain_distill_queue(ws, now=NOW)["processed"] == 1
    assert distill.drain_distill_queue(ws)["processed"] == 0
    assert len(crystals.load_crystals(ws)) == 2


def test_queue_retries_failed_storage_and_recovers_unacknowledged_crystal(ws, monkeypatch):
    distill.enqueue_distill_job(ws, note("Use scalar prefix scan."), event_type="note", event_key="retry")
    real_distill = distill.distill_event

    def fail_after_write(*args, **kwargs):
        assert real_distill(*args, **kwargs)["action"] == "ADD"
        raise OSError("lost acknowledgement")

    monkeypatch.setattr(distill, "distill_event", fail_after_write)
    assert distill.drain_distill_queue(ws)["failed"] == 1
    retry = distill.drain_distill_queue(ws)
    assert retry["processed"] == 1
    assert retry["results"][0]["reason"] == "crystal already persisted"
    assert len(crystals.load_crystals(ws)) == 1


def test_queue_prunes_old_completions_and_keeps_pending_jobs(ws):
    event = note("Keep the input tile resident.")
    distill.enqueue_distill_job(ws, event, event_type="note", event_key="ready")
    path = crystals.memory_root(ws) / "distill_queue.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO distill_jobs(event_key, completed_at) VALUES (?, ?)",
                       ((f"old-{i}", "2026-01-01") for i in range(2001)))
    distill.enqueue_distill_job(ws, event, event_type="note", event_key="pending")
    assert distill.drain_distill_queue(ws, max_jobs=1, now=NOW)["processed"] == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM distill_jobs WHERE completed_at IS NOT NULL").fetchone() == (2000,)
        assert db.execute("SELECT event_key FROM distill_jobs WHERE completed_at IS NULL").fetchall() == [("pending",)]
        assert db.execute("SELECT event_key FROM distill_jobs WHERE event_key IN ('old-0', 'old-1')").fetchall() == []
    assert distill.enqueue_distill_job(ws, event, event_type="note", event_key="ready")["duplicate"]


def test_queue_tail_and_total_prompt_caps_and_llm_error_fallback(ws, tmp_path, monkeypatch):
    log = tmp_path / "session.log"
    log.write_text("\n".join(f"[row {i}] " + ("移" * 30) for i in range(80)), encoding="utf-8")
    original_slice = distill.slice_context_window

    def bounded(lines, **kwargs):
        assert len(lines) == 25
        assert lines[0].startswith("[row 55]") and lines[-1].startswith("[row 79]")
        assert kwargs["max_input_tokens"] == 3000
        return original_slice(lines, **kwargs)

    monkeypatch.setattr(distill, "slice_context_window", bounded)

    def model(prompt, target):
        assert estimate_tokens(prompt) <= 3000
        assert "[row 54]" not in prompt and target["model"]
        raise ConnectionError("offline")

    # Test model assertions outside the fallback by capturing the input.
    inputs = []

    def capture(prompt, target):
        inputs.append((prompt, target))
        return model(prompt, target)

    distill.enqueue_distill_job(ws, note("Reorder tiles. " * 1000), event_type="note", log_path=log)
    result = distill.drain_distill_queue(ws, llm_fn=capture)
    assert result["results"][0]["mode"] == "deterministic"
    assert len(inputs) == 1 and estimate_tokens(inputs[0][0]) <= 3000
    assert "[row 54]" not in inputs[0][0] and inputs[0][1]["model"]


def test_model_timeout_does_not_consume_other_drain_or_hold_queue_writer(ws, monkeypatch):
    config.ConfigRepository.save({"collective_memory": {"llm_distill_timeout_sec": 0.12}})
    distill.enqueue_distill_job(ws, note("Overlap gather and transpose."), event_type="note")
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()

    def slow_model(*_):
        entered.set()
        release.wait(3)
        stopped.set()
        return ""

    with ThreadPoolExecutor(max_workers=1) as pool:
        finished = pool.submit(distill.drain_distill_queue, ws, llm_fn=slow_model)
        try:
            assert entered.wait(2)
            assert distill.drain_distill_queue(ws).get("busy")
            assert distill.enqueue_distill_job(ws, note("Reduce DMA address arithmetic."), event_type="note")["enqueued"]
            assert finished.result(timeout=2)["results"][0]["mode"] == "deterministic"
            assert not stopped.is_set()
        finally:
            release.set()
    assert stopped.wait(1)


def test_default_model_is_opt_in_and_uses_knowledge_target(monkeypatch):
    assert distill.build_default_llm_adapter({}) is None
    assert distill.build_default_llm_adapter({"collective_memory": {"llm_distill_enabled": True}}) is None
    cfg = {
        "collective_memory": {"llm_distill_enabled": True, "llm_distill_endpoint": "https://test.invalid/chat",
                              "llm_distill_api_key_env": "TEST_CTMM_API_KEY"},
        "agents": {"role_models": {"knowledge": {"driver": "antigravity", "model": "known-target"}}},
    }
    monkeypatch.setenv("TEST_CTMM_API_KEY", "stub")
    import io

    def urlopen(request, *, timeout):
        assert request.full_url == cfg["collective_memory"]["llm_distill_endpoint"]
        assert request.get_header("Authorization") == "Bearer stub"
        data = json.loads(request.data)
        assert data == {
            "model": "known-target", "messages": [{"role": "user", "content": "prompt"}], "max_tokens": 300,
        }
        assert timeout > 0
        return io.BytesIO(b'{"choices":[{"message":{"content":"output"}}]}')

    monkeypatch.setattr(distill.urllib.request, "urlopen", urlopen)
    assert distill.build_default_llm_adapter(cfg)("prompt", {}) == "output"


@pytest.mark.parametrize("endpoint", ["file:///etc/passwd", "http:///chat", "https://["])
def test_model_adapter_rejects_invalid_endpoint(endpoint):
    cfg = {"collective_memory": {"llm_distill_enabled": True, "llm_distill_endpoint": endpoint}}
    assert distill.build_default_llm_adapter(cfg) is None


@pytest.mark.parametrize(("status", "score", "gain", "local_pass", "trigger", "kind"), [
    ("Pass", 55.0, 1.5, False, "speedup_jump", "analog_template"),
    ("Pass", 55.0, 1.49, False, None, None),
    ("Pass", None, 4.0, False, None, None),
    ("Runtime Error", 0, -5.0, True, "near_miss_crash", "near_miss"),
    ("Wrong Answer", 0, -5.0, True, "micro_cliff", "micro_cliff"),
    ("Time Limit Exceeded", 0, -5.0, True, "dead_end_boundary", "dead_end_boundary"),
    ("Wrong Answer", 0, -5.0, False, None, None),
])
def test_receipt_hook_uses_board_gain_and_local_escape(ws, monkeypatch, status, score, gain, local_pass, trigger, kind):
    row = {"submission_id": "s1", "title": "Op", "sha": SHA, "status": status, "score": score}
    mechanism = {
        "Pass": "Reuse one input tile across vector iterations.",
        "Runtime Error": "Align the final tile before the DMA transfer.",
        "Wrong Answer": "The fp16 accumulator overflowed at case 19.",
        "Time Limit Exceeded": "The tail group stalled at the cross-core barrier.",
    }[status]
    if status == "Pass":
        store.Ledger(ws, "Op", "seat").append("insight", {"sha": SHA[:7], "claim": mechanism}, source="worker")
    elif status == "Runtime Error":
        monkeypatch.setattr(gitref, "problem_repo", lambda w, p: ws / p)
        monkeypatch.setattr(gitref, "subject", lambda repo, sha: mechanism if (repo, sha) == (ws / "Op", SHA) else "")
    else:
        row["judge_message" if status == "Wrong Answer" else "error_summary"] = mechanism
    if score is None:
        row["timing_score"] = {"score": 54.5}
    out = ws / "results" / "submit-queue-outcome.jsonl"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(row) + "\n")
    monkeypatch.setattr(auto, "on_judge_noise", lambda *args: [])
    monkeypatch.setattr(queue_service, "check_commit_safety_gate", lambda *args: local_pass)
    monkeypatch.setattr(distill, "submit_hook", lambda fn, *a, **kw: fn(*a, **kw))
    auto.on_receipt(ws, "Op", row, gain=gain)
    auto.on_receipt(ws, "Op", row, gain=gain)
    results = distill.drain_distill_queue(ws, now=NOW)["results"]
    if not trigger:
        assert results == []
    else:
        assert len(results) == 1 and results[0]["trigger"] == trigger
        assert results[0]["crystal"]["kind"] == kind
        assert results[0]["crystal"]["evidence"]["tier"] == "online_receipt"
        assert results[0]["crystal"]["thought_template"] == mechanism
        assert f"{status} score=" in results[0]["crystal"]["evidence"]["metric"]


def test_bare_receipts_are_noops_without_a_mechanism(ws, monkeypatch):
    ledger = store.Ledger(ws, "Op", "seat")
    ledger.append("insight", {"sha": SHA, "claim": "receipt Pass score=50 gain=2"}, source="worker")
    ledger.append("insight", {"sha": "f" * 40, "claim": "Pad the tail DMA."}, source="worker")
    monkeypatch.setattr(gitref, "problem_repo", lambda *_: ws)
    monkeypatch.setattr(gitref, "subject", lambda *_: "Merge branch 'worker'")
    event = {"status": "Pass", "beat_board": True, "official_score": 50, "sha": SHA, "submission_id": "s1"}
    distill.enqueue_receipt(ws, "Op", event, "", 2)
    with closing(sqlite3.connect(crystals.memory_root(ws) / "distill_queue.db")) as db:
        saved = json.loads(db.execute("SELECT payload FROM distill_jobs").fetchone()[0])["event"]
        assert saved["claim"] == "" and saved["mechanism_enriched"] is False
        assert saved["metric"] == "Pass score=50 gain=2"
    # A queued event from the previous release still carries its metric in the claim.
    distill.enqueue_distill_job(ws, {**saved, "claim": "Op receipt Pass score=50 gain=2"}, event_type="receipt")
    result = distill.drain_distill_queue(ws, now=NOW)
    assert result["processed"] == 2
    assert all(r["action"] == "NOOP" and r["reason"] == "no mechanism context for receipt" for r in result["results"])
    assert crystals.load_crystals(ws) == []


def test_handoff_persists_then_queues_and_hooks_do_not_wait(ws, monkeypatch):
    entered, release, persisted = threading.Event(), threading.Event(), threading.Event()
    enqueue = distill.enqueue_distill_job

    def blocked(*args, **kwargs):
        assert threading.current_thread() != threading.main_thread()
        entered.set()
        if release.wait(3):
            enqueue(*args, **kwargs)
            persisted.set()

    monkeypatch.setattr(distill, "enqueue_distill_job", blocked)
    session = handoff.HandoffSession(ws, "Op", "cod-seat", ws, "codex")
    try:
        session.record("codex", "draft", "Keep one input tile resident.", handoff.Result("seed", "ok"))
        assert entered.wait(1)
        assert not persisted.is_set()
        assert json.loads(session.log_path.read_text())["narrative_final"].startswith("Keep one")
    finally:
        release.set()
    assert persisted.wait(2)
    result = distill.drain_distill_queue(ws)
    assert result["results"][0]["trigger"] == "handoff_compaction"


@pytest.mark.parametrize("batch_config, max_jobs", [({}, 6), ({"distill_batch_size": 9}, 9),
                                                   ({"distill_batch_size": -2}, 1)])
def test_housekeeping_tick_dispatches_off_thread_and_throttles_independently(ws, monkeypatch, batch_config, max_jobs):
    config.ConfigRepository.save({"collective_memory": {"decay_interval_sec": 20, "distill_poll_sec": 10, **batch_config}})
    calls, stamp = [], [100]
    monkeypatch.setattr(monitor, "time", SimpleNamespace(monotonic=lambda: stamp[0]))
    monkeypatch.setattr(graph_store, "migrate", lambda *a: None)
    monkeypatch.setattr(stigmergy, "apply_time_decay", lambda *a, **kw: calls.append(("decay", kw)))
    monkeypatch.setattr(distill, "drain_distill_queue", lambda *a, **kw: calls.append(("distill", kw)))
    ctx = monitor.Context(ws, {}, NOW)
    monitor.memory_housekeeping(ctx)
    stamp[0] += 11
    monitor.memory_housekeeping(ctx)
    stamp[0] += 10
    monitor.memory_housekeeping(ctx)
    assert [kind for kind, _ in calls] == ["decay", "distill", "distill", "decay", "distill"]
    assert all(kw == {"max_jobs": max_jobs, "now": NOW} for kind, kw in calls if kind == "distill")

    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    def slow(ctx):
        assert ctx.ws == ws and threading.current_thread() != threading.main_thread()
        entered.set()
        release.wait(2)
        exited.set()

    monkeypatch.setattr(monitor, "memory_housekeeping", slow)
    manager = SimpleNamespace(_store=lambda ws: SimpleNamespace(list_agents=lambda **kw: []))
    try:
        assert monitor.tick(manager, ws, force=True, now=NOW) == {"seats": []}
        assert entered.wait(1) and not exited.is_set()
    finally:
        release.set()
    assert exited.wait(1)


def seed_legacy_delivery(db):
    legacy_row = ("W-42", "legacy-seat", "Op", "codex", "plateau", '["old"]', '["claude"]',
                  '["vector_to_cube"]', 91, NOW.isoformat(), "next_best", 1.25, NOW.isoformat())
    with db:
        db.execute("""CREATE TABLE whisper_deliveries (
            whisper_id TEXT PRIMARY KEY, agent_id TEXT, problem TEXT, worker_model TEXT, stuck_class TEXT,
            crystal_ids_json TEXT, source_models_json TEXT, exec_shifts_json TEXT, tokens_est INTEGER,
            delivered_at TEXT, outcome TEXT, speedup REAL, attributed_at TEXT
        )""")
        db.execute("INSERT INTO whisper_deliveries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", legacy_row)
    return legacy_row


def test_graph_migrates_jsonl_into_existing_wal_bus_and_preserves_history(ws):
    bus = AgentBusStore(ws)
    bus.create_agent({"agent_id": "legacy-seat", "driver": "codex"})
    agents = bus.list_agents()
    with closing(sqlite3.connect(bus.db_path)) as db:
        legacy_row = seed_legacy_delivery(db)
    legacy_before = {p: p.stat().st_mtime_ns for p in bus.db_path.parent.glob("agent_bus.db*")}
    old, other = crystal("old"), crystal("other")
    old.links = ["other"]
    path = crystals.crystals_path(ws)
    path.parent.mkdir()
    path.write_text("\n".join(json.dumps(c.to_dict()) for c in (old, other)) + "\n")
    assert api.build_memory_overview(ws)["summary"]["total_edges"] == 1
    assert api.build_memory_overview(ws)["recent_whispers"][0]["whisper_id"] == "W-42"
    assert not graph_store.graph_db_path(ws).exists()
    with graph_store.reader(ws) as db:
        assert not graph_store.table_exists(db, "thought_crystals")

    graph_store.migrate(ws)
    graph_store.migrate(ws)
    assert {p: p.stat().st_mtime_ns for p in bus.db_path.parent.glob("agent_bus.db*")} == legacy_before
    assert graph_store.graph_db_path(ws) == path.parent / "graph.db"
    with closing(sqlite3.connect(bus.db_path)) as db:
        assert not graph_store.table_exists(db, "thought_crystals")
        assert db.execute("SELECT * FROM whisper_deliveries").fetchall() == [legacy_row]
    with graph_store.reader(ws) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT count(*) FROM thought_crystals").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM crystal_edges").fetchone()[0] == 1
        assert [tuple(r) for r in db.execute("SELECT * FROM whisper_deliveries")] == [legacy_row]
        assert not graph_store.table_exists(db, "messages")
    now = NOW + dt.timedelta(hours=1)
    refuted, derived = crystals.refute_crystal(ws, "old", refuted_by="receipt:r", reason="Wrong result", now=now)
    assert refuted.temporal.status == "refuted"
    with graph_store.reader(ws) as db:
        edges = [tuple(row) for row in db.execute(
            "SELECT src_id, dst_id, edge_type, valid_at, invalid_at FROM crystal_edges ORDER BY edge_id"
        )]
    assert ("old", "other", "analog_of", NOW.isoformat(), now.isoformat()) in edges
    assert (derived.crystal_id, "old", "refutes", now.isoformat(), None) in edges
    assert graph_store.safety_neighbors(ws, "old") == {derived.crystal_id}
    repeated, prior = crystals.refute_crystal(ws, "old", refuted_by="receipt:r", reason="Wrong result")
    assert repeated.utility_stats.refutations == 1 and prior.crystal_id == derived.crystal_id
    assert bus.list_agents() == agents


def test_graph_imports_uncheckpointed_deliveries_without_jsonl(ws):
    bus = AgentBusStore(ws)
    with closing(sqlite3.connect(bus.db_path)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        delivery = seed_legacy_delivery(writer)
        assert not crystals.crystals_path(ws).exists()
        assert Path(f"{bus.db_path}-wal").stat().st_size > 0
        graph_store.migrate(ws)
        with graph_store.reader(ws) as db:
            assert [tuple(r) for r in db.execute("SELECT * FROM whisper_deliveries")] == [delivery]


def test_graph_mirror_is_best_effort_and_reconciles_on_next_write(ws, monkeypatch):
    real_mirror = graph_store.mirror_crystals

    def break_mirror(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(graph_store, "mirror_crystals", break_mirror)
    stored(ws, "one")
    assert crystals.get_crystal(ws, "one") is not None
    monkeypatch.setattr(graph_store, "mirror_crystals", real_mirror)
    crystals.update_crystal(ws, "one", lambda c: setattr(c, "pheromone_weight", 0.71))
    with graph_store.reader(ws) as db:
        assert db.execute("SELECT pheromone_weight FROM thought_crystals").fetchone()[0] == 0.71


def test_reverse_evolution_limits_caveats_to_top_three_and_pairs_known_cliff(ws):
    for cid in ("A", "B", "C", "D"):
        c = crystal(cid, text="高速 " * 150)
        c.boundary_and_pitfall = "原先的限制 " * 100
        crystals.save_crystal(ws, c, verify_evidence=False, now=NOW)
    stored(ws, "unrelated", sig=BottleneckSignature(bottlenecks=("scalar",), dtypes=("i32",)))
    cliff = crystal("cliff", kind="micro_cliff", text="DMA alignment fails at tile crossover.")
    cliff.boundary_and_pitfall = "padding超过缓存容量 " * 16
    action, cliff = crystals.consolidate_crystal(ws, cliff, verify_evidence=False, now=NOW)
    assert action == "ADD"
    assert cliff.relations["specializes"] == ["A", "B", "C"]
    for cid in ("A", "B", "C"):
        revised = crystals.get_crystal(ws, cid)
        assert "[Caveat via cliff]:" in revised.boundary_and_pitfall
        assert revised.est_tokens() <= 180
    assert "Caveat" not in crystals.get_crystal(ws, "D").boundary_and_pitfall
    assert graph_store.safety_neighbors(ws, "A") == {"cliff"}

    a = crystals.get_crystal(ws, "A")
    cliff.signature = BottleneckSignature(bottlenecks=("scalar",), dtypes=("i32",))
    cliff.pheromone_weight = 0.05
    cliff.utility_stats.cold_pool = True
    competing = crystal("alternative", kind="dead_end_boundary")
    triad = whisper.select_contrastive_triad([a, cliff, competing], SIG, ws=ws, now=NOW)
    assert triad["dead_end_boundary"][1].crystal_id == "cliff"
    unseen = whisper.select_contrastive_triad([a, cliff, competing], SIG, ws=ws, now=NOW, seen_ids={"cliff"})
    assert unseen["dead_end_boundary"][1].crystal_id == "alternative"


def test_periodic_decay_is_incremental_and_mirrored(ws):
    c = stored(ws, "decay-me")
    for hours in (1, 2, 2):
        stigmergy.apply_time_decay(ws, now=NOW + dt.timedelta(hours=hours), decay_lambda=0.1)
    expected = c.pheromone_weight * math.exp(-0.2)
    assert crystals.get_crystal(ws, c.crystal_id).pheromone_weight == pytest.approx(expected, abs=0.0001)
    with graph_store.reader(ws) as db:
        assert db.execute("SELECT pheromone_weight FROM thought_crystals").fetchone()[0] == pytest.approx(
            expected, abs=0.0001,
        )


def deliver(ws, ident, source, outcome=None):
    assert graph_store.record_delivery(
        ws, whisper_id=ident, agent_id="seat", problem="Target", worker_model="codex",
        stuck_class="plateau", crystal_ids=[source.crystal_id], tokens_est=100,
        delivered_at=NOW.isoformat(), crystals=[source],
    )
    if outcome:
        assert graph_store.attribute_delivery(ws, "seat", ident, outcome=outcome)
    return ident


def test_bandit_scores_resolved_pairs_and_exec_shift_and_keeps_phase1_default(ws):
    source = crystal("A", model="claude")
    shifted = BottleneckSignature(bottlenecks=("mte2",), exec_unit_shift="cube_to_vector", dtypes=("fp16",))
    rejected = crystal("B", model="gemini", sig=shifted)
    for n in range(6):
        deliver(ws, f"good-{n}", source, "next_best")
        deliver(ws, f"bad-{n}", rejected, "not_adopted")
    deliver(ws, "pending", source)
    good = bandit.bandit_bonus(ws, source, worker_model="codex", stuck_class="plateau")
    bad = bandit.bandit_bonus(ws, rejected, worker_model="codex", stuck_class="plateau")
    assert 0 <= bad < good <= 0.20
    arms = bandit.summarize_bandit_arms(ws)
    assert len(arms) == 4 and all(a["trials"] == 6 for a in arms)
    plain = score_crystal_for_worker(source, SIG, now=NOW)
    assert plain == score_crystal_for_worker(source, SIG, now=NOW, bandit_bonus=None)
    assert score_crystal_for_worker(source, SIG, now=NOW, bandit_bonus=good)["score"] > plain["score"]
    roi = api.build_memory_overview(ws)["roi"]
    assert roi["total_whisper_tokens"] == 1300 and roi["objective_win_rate"] == round(6 / 13, 4)
    assert roi["tokens_per_objective_win"] == round(1300 / 6, 2)


@pytest.mark.parametrize("stuck_class", ["plateau", "scale_mismatch"])
def test_stuck_routing_prefers_worker_orthogonality(ws, stuck_class):
    working = crystal("a", model="claude")
    familiar = crystal("b", model="gemini")
    unfamiliar = crystal("c", model="claude", sig=BottleneckSignature(
        bottlenecks=SIG.bottlenecks, dtypes=SIG.dtypes, exec_unit_shift="cube_to_vector",
    ))
    working.pheromone_weight = 1.0
    pool = [working, familiar, unfamiliar]
    common = {"worker_model": "codex", "worker_problem": "Target", "now": NOW, "ws": ws}
    assert whisper.select_contrastive_triad(pool, SIG, **common)["orthogonal_seed"][1] == familiar
    triad = whisper.select_contrastive_triad(pool, SIG, stuck_class=stuck_class, **common)
    assert triad["working_analog"][1] == working and triad["orthogonal_seed"][1] == unfamiliar


def test_whisper_cap_survives_multibyte_fields_and_concurrent_id_growth(ws, monkeypatch):
    for cid, kind in (("template", "analog_template"), ("cliff", "micro_cliff"), ("seed", "pivot")):
        stored(ws, cid, kind=kind, text="输入 双缓冲 " * 50, model="claude")
    original = whisper.format_whisper_card
    fired = False

    def long_sequence(*args, **kwargs):
        nonlocal fired
        if not fired:
            fired = True
            with crystals.locked(ws) as base:
                whisper._write_whisper_state(base, {"_seq": 9_999_999_999})
        return original(*args, **kwargs)

    monkeypatch.setattr(whisper, "format_whisper_card", long_sequence)
    card = whisper.build_whisper_for_worker(
        ws, "竞赛" * 300, agent_id="seat", worker_model="codex", worker_sig=SIG, rows=[],
        record_delivery=True, now=NOW,
    )
    assert card["whisper_id"] == "W-10000000000"
    assert len(card["text"].encode("utf-8")) == card["bytes"] <= 1620
    assert card["est_tokens"] <= 450
    whisper.mark_whisper_attributed(ws, "seat", card["whisper_id"], outcome="next_best", speedup=1.2, now=NOW)
    whisper.mark_whisper_attributed(ws, "seat", card["whisper_id"], outcome="not_adopted", now=NOW)
    [delivery] = api.build_memory_overview(ws)["recent_whispers"]
    assert delivery["outcome"] == "next_best"
    assert delivery["speedup"] == 1.2
    assert delivery["tokens_est"] == card["est_tokens"]


def test_stuck_guide_delivers_seed_within_budget_and_attributes_an_objective_win(ws, monkeypatch):
    stored(ws, "working", model="codex")
    seed = stored(ws, "orthogonal", kind="pivot", model="claude",
                  text="mte2 fp16 separate pipeline " * 20)
    ctx = monitor.Context(ws, guide_settings({"guidance": {"card_max_bytes": 360}}), NOW)
    cls = {"class": "plateau", "signal": "mte2 fp16", "evidence": {"runs": 5}}
    monkeypatch.setattr(ctx, "rows", lambda *a: [])
    monkeypatch.setattr(ctx, "gap", lambda *a: ({}, {}))
    monkeypatch.setattr(ctx, "errors", lambda *a: {})
    monkeypatch.setattr(monitor.stuck, "classify", lambda *a, **kw: cls)
    monkeypatch.setattr(monitor, "kb_refs", lambda *a: [])
    monkeypatch.setattr(monitor, "scouting", lambda *a: None)
    rec = {"agent_id": "cod-seat", "problem": "Op", "driver": "codex", "status": "working"}
    assert monitor.seat(None, ctx, rec)["class"] == "plateau"
    guide = cards.take_for_reply(ws, rec["agent_id"])
    assert "Orthogonal seed" in guide["text"] and guide["crystal_ids"] == [seed.crystal_id]
    assert len(guide["text"].encode("utf-8")) <= 360
    [delivered] = api.build_memory_overview(ws)["recent_whispers"]
    assert delivered["outcome"] is None and delivered["stuck_class"] == "plateau"
    after = NOW + dt.timedelta(minutes=1)
    ctx.now = after
    monkeypatch.setattr(monitor.stuck, "progress", lambda *a: {
        "events": [{"ts": after.isoformat(), "speedup": 1.25, "id": "E-1"}],
    })
    for _ in range(2):
        card = cards.read_seats(ws)[rec["agent_id"]]["card"]
        monitor.follow(ctx, rec["agent_id"], card, [], [])
    assert crystals.get_crystal(ws, seed.crystal_id).utility_stats.objective_wins == 1
    assert api.build_memory_overview(ws)["recent_whispers"][0]["outcome"] == "next_best"


def test_memory_cli_read_only_legacy_and_explicit_maintenance(ws, capsys):
    state = graph_store.resolve_workspace_state_dir(ws)
    for action in ("status", "list", "graph", "roi"):
        assert main(["memory", "--json", action, "-w", str(ws)]) == 0
        json.loads(capsys.readouterr().out)
    assert not crystals.memory_root(ws).exists()
    assert not state.exists()
    distill.enqueue_distill_job(ws, note("Schedule tiling outside the vector loop."), event_type="note")
    assert main(["memory", "-w", str(ws), "distill", "--max-jobs", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["processed"] == 1
    assert main(["memory", "decay", "-w", str(ws), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    before = {p: p.stat().st_mtime_ns for p in state.rglob("*") if p.is_file()}
    assert main(["memory", "roi", "-w", str(ws), "--json"]) == 0
    assert {p: p.stat().st_mtime_ns for p in state.rglob("*") if p.is_file()} == before


def test_read_only_cli_reads_abandoned_wal_without_rewriting_sidecars(ws, capsys):
    deliver(ws, "W-1", crystal("old"))
    path = graph_store.graph_db_path(ws)
    # Simulate a process loss after a commit, before SQLite can checkpoint on close.
    subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("UPDATE whisper_deliveries SET tokens_est = 117")
db.commit()
os._exit(0)
""", path], check=True)
    before = {p: p.stat().st_mtime_ns for p in path.parent.iterdir()}
    assert Path(f"{path}-wal") in before and Path(f"{path}-shm") in before
    assert main(["memory", "roi", "-w", str(ws), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total_whisper_tokens"] == 117
    assert {p: p.stat().st_mtime_ns for p in path.parent.iterdir()} == before


def test_http_routes_are_admin_authenticated_and_use_runtime_workspace(ws):
    runtime = SimpleNamespace(token="admin", resolve_ws=lambda supplied: Path(supplied) if supplied else ws)
    http_server = server._ThreadingHTTPServer(("127.0.0.1", 0), server._make_handler(runtime, threading.Event()))
    thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, payload=None, token="admin"):
        conn = http.client.HTTPConnection("127.0.0.1", http_server.server_address[1], timeout=3)
        try:
            conn.request(method, path, json.dumps(payload) if payload is not None else None, {"X-Opsb-Token": token})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        assert request("GET", "/v1/memory/overview", token="worker")[0] == 401
        assert request("POST", "/v1/memory/crystals", {}, token="worker")[0] == 401
        assert request("GET", "/v1/memory/overview?limit=bad")[0] == 400
        assert request("POST", "/v1/memory/crystals", {})[0] == 400
        status, added = request("POST", "/v1/memory/crystals", {"crystal": {"thought_template": "Fold DMA setup"}})
        assert status == 200 and added["action"] == "ADD"
        cid = added["crystal"]["crystal_id"]
        assert request("GET", "/v1/memory/overview?limit=1")[1]["crystals"][0]["crystal_id"] == cid
        assert request("POST", "/v1/memory/crystals/missing/refute", {"refuted_by": "run-1"})[0] == 404
        status, refuted = request("POST", f"/v1/memory/crystals/{cid}/refute", {"refuted_by": "run-1"})
        assert status == 200 and refuted["derived"]["kind"] == "dead_end_boundary"
        assert request("POST", "/v1/memory/decay")[1]["total"] == 2
    finally:
        http_server.shutdown()
        http_server.server_close()
        thread.join(timeout=2)


def test_phase2_hot_reload_preserves_hook_queue():
    assert __version__ == "5.6.10"
    reloader = hot_reload.daemon_reloader()
    name = distill.__name__
    prior = distill._HOOKS
    refused = reloader.reload([name])
    assert refused["ok"] is False and name not in reloader.names
    [rejection] = refused["modules"]
    assert rejection["module"] == name and rejection["skipped"] and "stateful" in rejection["error"]
    names = [f"{hot_reload._PACKAGE}.memory.{mod}" for mod in ("graph_store", "bandit", "api")]
    result = reloader.reload(names)
    assert result["ok"] and [row["module"] for row in result["modules"]] == names
    assert distill._HOOKS is prior


def test_graph_store_handles_concurrent_wal_writer_without_lock_error(ws: Path):
    """Regression: graph_store reader/writer must use busy_timeout instead of failing instantly on busy WAL."""
    import time

    c = crystal("TC-LOCK-1", kind="analog_template", text="Use single-launch FP32 Cube Mmad")
    crystals.consolidate_crystal(ws, c, verify_evidence=False)
    db_path = graph_store.graph_db_path(ws)

    # Hold a brief exclusive WAL write transaction in another thread (180ms > old 50ms/0ms timeout)
    locked_ev = threading.Event()
    err_box: list[BaseException] = []

    def _holder():
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE thought_crystals SET cold_pool = cold_pool")
            locked_ev.set()
            time.sleep(0.18)
            conn.commit()
        except BaseException as exc:
            err_box.append(exc)
            locked_ev.set()
        finally:
            conn.close()

    t = threading.Thread(target=_holder)
    t.start()
    assert locked_ev.wait(timeout=3.0)
    try:
        ov = api.build_memory_overview(ws)
        assert ov["summary"]["total_crystals"] == 1
        c2 = crystal("TC-LOCK-2", kind="micro_cliff", text="Cap mix blocks <= 8 on 910B3")
        action, saved = crystals.consolidate_crystal(ws, c2, verify_evidence=False)
        assert action == "ADD" and saved.crystal_id
    finally:
        t.join(timeout=5.0)
    assert not err_box, err_box
