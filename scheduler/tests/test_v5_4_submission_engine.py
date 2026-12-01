"""Submission-engine regressions using an isolated receipt journal and formal run reports."""
import datetime as dt
import json
import sys
from pathlib import Path

import pytest

CLI = str(Path(__file__).resolve().parents[2] / "cli")
if CLI not in sys.path:
    sys.path.insert(0, CLI)

from opsb_core.agents.judge_feedback import epoch_gains, judge_feedback
from opsb_core.agents.manager import AgentMeshManager
from opsb_core.replay.gate_replay import GROUP_421
from opsb_core.services.gate_view import safety_badge
from scheduler import case_map, receipts, wa_repro
from scheduler.estimator import ScoreEstimator
from scheduler.gate import SubmissionGate

START = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)


def receipt(n, status="Pass", score=None, **fields):
    return {"submission_id": f"s{n}", "title": "Op", "sha": f"{n:040x}", "status": status, "score": score,
            "submitted_at": (START + dt.timedelta(minutes=n)).isoformat(), **fields}


def journal(ws, rows):
    path = receipts.ledger_path(ws)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def local_pass(ws, sha):
    folder = ws / "results" / "Op" / sha
    write_json(folder / "result.json", {"sha": sha, "exit_code": 0})
    (folder / "validation.log").write_text("EXTENDED_PASSED 15\n")


def test_compile_error_locks_and_alerts_once(tmp_path):
    row = receipt(1, "Compile Error")
    journal(tmp_path, [row, dict(row, source="judge-reconcile")])
    local_pass(tmp_path, row["sha"])
    state = ScoreEstimator(tmp_path).get_calibrator().inspect_escape_state("Op")
    assert receipts.judged(row)
    assert state["escape_lock"] and state["consecutive_escapes"] == 1
    assert (state["escape_sha"], state["escape_status"], state["escape_submission_id"]) == (
        row["sha"], "Compile Error", "s1")
    assert [(c["sha"], c["online_status"]) for c in state["escaped_commits"]] == [(row["sha"], "Compile Error")]

    for _ in range(2):  # restart the delivery consumer against the same journal and bus
        manager = AgentMeshManager()
        manager.deliver_judgements(tmp_path, 5)
    events = manager._store(tmp_path).list_messages(strategic_only=True)
    assert [(e["kind"], e["commit_sha"]) for e in events] == [("escape_zero", row["sha"])]


@pytest.mark.parametrize(("failures", "cap", "code"), [
    (1, 2, "ESCAPE_UNREPRODUCED"), (2, 2, "ESCAPE_ENV_MISMATCH"), (3, 2, "ESCAPE_ENV_MISMATCH"),
    (2, 0, "ESCAPE_UNREPRODUCED"),
])
def test_streak_gate_with_two_passing_final_runs(tmp_path, failures, cap, code):
    rows = [receipt(n, "Wrong Answer") for n in range(1, failures + 1)]
    journal(tmp_path, rows)
    bad, sid = rows[-1]["sha"], rows[-1]["submission_id"]
    candidate = "f" * 40
    for sha in (bad, candidate):
        local_pass(tmp_path, sha)
    write_json(wa_repro.manifest_path(tmp_path, "Op"), {"receipts": {sid: {"sha": bad, "variants": ["v"]}}})
    for run in ("warm", "cold"):
        write_json(tmp_path / "results" / "Op" / bad / "bench-runs" / run / "report.json",
                   {"run_id": run, "sha": bad, "formal": True, "level": "final",
                    "settings": {"reuse_session": run == "warm"}, "cases": [{"id": "v", "status": "PASS"}]})
    gate = SubmissionGate(tmp_path)
    assert gate.config.max_unrepro_streak == 2 and GROUP_421["max_unrepro_streak"] == 0
    gate.config.set_switch(f"max_unrepro_streak={cap}")
    result = gate.evaluate_safety("Op", candidate)
    assert result.code == code and result.metrics["unreproduced_runs"] == 2
    assert gate.evaluate_safety("Op", bad).code == "ESCAPE_SHA_REPEAT"
    if code == "ESCAPE_ENV_MISMATCH":
        assert not result.passed and gate._opening_hold("Op", candidate).code == code
        assert (result.metrics["consecutive_escapes"], result.metrics["max_unrepro_streak"]) == (failures, cap)
        assert sid in result.reason and "verify-escape" in result.metrics["next_step"]
        assert safety_badge(code) == "ESCAPE LOCK"
    else:
        assert result.passed


def test_streak_boundaries_and_latest_failure_identity(tmp_path):
    rows = [receipt(1, "Wrong Answer"), receipt(2, "Runtime Error"), receipt(3, "Compile Error"),
            receipt(4, intent="restore"), receipt(5, "Time Limit Exceeded"), receipt(6, "Wrong Answer"),
            receipt(7, score=80)]
    journal(tmp_path, rows)
    verified = {"Op:reviewed": {"submission_ids": ["s2"]}}
    cal = ScoreEstimator(tmp_path, verified_escapes=verified).get_calibrator()

    def before(n):
        return cal.inspect_escape_state("Op", as_of=START + dt.timedelta(minutes=n))

    assert before(3)["consecutive_escapes"] == 0  # the most recent failure was verified
    for arms, count in ((False, 2), (True, 3)):
        cal.tle_arms_escape_lock = arms
        state = before(7)
        assert state["consecutive_escapes"] == count and state["escape_submission_id"] == "s6"
    assert not cal.inspect_escape_state("Op")["escape_lock"]
    assert cal.inspect_escape_state("Op")["consecutive_escapes"] == 0


def test_backfill_preserves_paid_windows_and_scored_epoch_gains():
    rows = [receipt(n, score=40 if n != 7 else None) for n in range(1, 14)]
    rows.append(dict(rows[0], source="judge-reconcile", score=None))
    filled = rows + [dict(rows[6], source=receipts.BACKFILL_SOURCE, timing_score={"score": 40})]
    for history in (rows, filled):
        events = [(row["submission_id"], kind) for row, items in judge_feedback(history, 5, 1)
                  for kind, _ in items]
        assert events == [("s1", "breakthrough"), ("s7", "stagnation"), ("s13", "stagnation")]
    assert epoch_gains(rows, 1)["s1"] == (40.0, 0.0)
    assert "s7" not in epoch_gains(rows, 1) and "s7" in epoch_gains(filled, 1)


def test_delivery_suppresses_only_stagnation_older_than_24h(tmp_path, monkeypatch):
    rows = [receipt(n, score=1) for n in range(1, 13)]
    latest = START + dt.timedelta(minutes=12, days=1)
    rows += [receipt(13, submitted_at=None, finished_at=latest.isoformat()),
             receipt(14, "Running", submitted_at=(latest + dt.timedelta(days=5)).isoformat())]
    journal(tmp_path, rows)
    manager = AgentMeshManager()
    replaced = []
    monkeypatch.setattr(manager, "auto_replace_on_stagnation", lambda ws, title: replaced.append(title))
    manager.deliver_judgements(tmp_path, 5)
    events = manager._store(tmp_path).list_messages(strategic_only=True)
    assert [e["commit_sha"] for e in events if e["kind"] == "stagnation"] == [rows[11]["sha"]]
    assert replaced == ["Op"]


def test_reconciled_and_history_rows_keep_the_first_journal_slot():
    first, second, third = [receipt(n) for n in (1, 2, 3)]
    marker = {"status": "skipped"}
    reconciled = dict(first, source="judge-reconcile", score=40)
    history = dict(second, source="judge-history", score=41)
    rows = [dict(first, status="Pending"), marker, second, third, history, reconciled]
    assert receipts.canonical(rows) == [reconciled, marker, history, third]


@pytest.mark.parametrize("status", ["Wrong Answer", "Runtime Error", "Compile Error", "Time Limit Exceeded"])
@pytest.mark.parametrize(("mode_key", "mode"), [
    ("board_mode", "best"), ("board_mode", "latest"), ("ranking_submission_mode", "latest"),
])
def test_ledger_replays_the_board_rule_after_failure(tmp_path, status, mode_key, mode):
    write_json(tmp_path / "opsb.workspace.json", {"problems": [{"title": "Op", mode_key: mode}]})
    rows = [receipt(1, score=70), receipt(2, score=60), receipt(3, timing_score={"score": 90}), receipt(4, status)]
    journal(tmp_path, rows)
    est = ScoreEstimator(tmp_path)
    for snapshot in ({}, {"Op": {"status": status, "score": 0, "submission_id": "s4"}}):
        est.snapshot = snapshot
        for at in (None, START + dt.timedelta(days=1)):
            ledger = est.get_problem_ledger("Op", as_of=at)
            if mode == "best":
                assert (ledger.current_score, ledger.board_status, ledger.active_board_sha) == (70, "Pass", rows[0]["sha"])
            else:
                assert ledger.current_score == 0
                assert ledger.board_status == (status if snapshot or at else "board-unknown")
    est.snapshot = {"Op": {"status": "Pass", "score": 65, "submission_id": "s1"}}
    assert est.get_problem_ledger("Op").current_score == 65


def test_case_consensus_on_19_judge_vs_15_local_cases(tmp_path):
    judge = {f"j{i:02}": 100.0 + 10 * i for i in range(1, 14)}
    judge.update(zip(("j14", "j15", "j16", "j17", "j18", "j19"), (250, 250.1, 250.2, 310, 310.1, 310.2)))
    rows = []
    for n in range(3):
        row = receipt(n + 1, time_by_case=judge)
        rows.append(row)
        local = {f"{i:02}": judge[f"j{i:02}"] for i in range(1, 14)}
        local.update({"14": judge[f"j{14 + n}"], "15": judge[f"j{17 + n}"]})
        cases = [{"id": cid, "source": "official", "status": "PASS", "min_us": us} for cid, us in local.items()]
        write_json(tmp_path / "results" / "Op" / row["sha"] / "bench-runs" / "r" / "report.json",
                   {"formal": True, "sha": row["sha"], "cases": cases, "suite_version": 1})
    journal(tmp_path, rows)
    doc = case_map.build(tmp_path, "Op")
    assert all(v["submissions"] == 1 for v in doc["assignment_votes"])
    assert (doc["method"], doc["confidence"], doc["consensus_pairs"]) == ("assignment_consensus", "confident", 13)
    assert case_map.usable(doc)
    assert case_map.mapped_pairs(doc) == {f"{i:02}": f"j{i:02}" for i in range(1, 14)}
    assert doc["unmapped_local"] == ["14", "15"]


def test_consensus_ties_use_roster_order_and_require_enough_votes():
    stable = (("03", "J3"), ("04", "J4"))
    straight = (("01", "J2"), ("02", "J1"))
    swapped = (("02", "J2"), ("01", "J1"))
    assignments = [stable + pairs + (("05", f"extra{i}"),) for i, pairs in
                   enumerate((swapped, straight, straight, swapped))]
    locals_ = ["01", "02", "03", "04", "05"]
    judges = ["J2", "J1", "J3", "J4", *(f"extra{i}" for i in range(5))]
    assert case_map._consensus_pairs(assignments, locals_, judges) == [*stable, *straight]
    # A fifth distinct observation raises the vote threshold to three. Only two pairs survive.
    assert case_map._consensus_pairs(assignments + [stable], locals_, judges) == []
