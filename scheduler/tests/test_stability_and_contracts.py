"""Regression tests for scheduler state stability, QUOTA_EXHAUSTED, atomic I/O,
deterministic ordering, and Swift Codable contract alignment.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from scheduler import cli_bridge  # noqa: E402
from opsb_core.device_env import device_text  # noqa: E402
from scheduler.backfill import BackfillScheduler  # noqa: E402
from scheduler.calibration import BenchmarkCalibrator  # noqa: E402
from scheduler.cli_bridge import SchedulerEngine  # noqa: E402
from scheduler.estimator import ProblemLedger, ScoreEstimate  # noqa: E402
from scheduler.gate import GateConfig, QuotaStatus, STATUS_TAGS, SubmissionGate  # noqa: E402
from scheduler.npu_scheduler import NpuTaskScheduler  # noqa: E402
from scheduler.parhelion_paths import (  # noqa: E402
    atomic_write_json,
    read_json_safe,
    sanitize_json_value,
)

#: Bench worktree prefix of the live workspace: configured, with the neutral default
#: `bench` when nothing is configured.
WORK_PREFIX = device_text("work_prefix")


def _make_multi_problem_ws(
    tmp: pathlib.Path,
    titles: tuple[str, ...] = ("ConcatD", "LayerNormV3"),
) -> tuple[pathlib.Path, dict[str, list[str]]]:
    ws = tmp / "ws"
    (ws / "results" / "scoring-evidence").mkdir(parents=True)
    problems_meta = []
    shas_by_title: dict[str, list[str]] = {}
    for title in titles:
        op_dir = ws / WORK_PREFIX / title
        (op_dir / "op_host").mkdir(parents=True)
        (op_dir / "op_kernel").mkdir(parents=True)
        (ws / "results" / title).mkdir(parents=True)
        problems_meta.append(
            {"title": title, "slug": title.lower(), "path": f"{WORK_PREFIX}/{title}", "difficulty": 2}
        )
        subprocess.run(["git", "-C", str(op_dir), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(op_dir), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(op_dir), "config", "user.name", "Test"], check=True)
        shas: list[str] = []
        for idx in range(2):
            (op_dir / "op_host" / "h.cpp").write_text(f"// {title} host {idx}\n", encoding="utf-8")
            (op_dir / "op_kernel" / "k.cpp").write_text(f"// {title} kernel {idx}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(op_dir), "add", "."], check=True)
            subprocess.run(["git", "-C", str(op_dir), "commit", "-q", "-m", f"v{idx}"], check=True)
            sha = subprocess.check_output(["git", "-C", str(op_dir), "rev-parse", "HEAD"], text=True).strip()
            shas.append(sha)
            vdir = ws / "results" / title / sha
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / "result.json").write_text(
                json.dumps({"exit_code": 0, "sha": sha, "finished_at": f"2026-11-23T0{idx}:00:00Z"}),
                encoding="utf-8",
            )
            (vdir / "validation.log").write_text("EXTENDED_PASSED 40 cases\nEXTENDED_RC=0\n", encoding="utf-8")
        shas_by_title[title] = shas

    (ws / WORK_PREFIX / "problems.json").write_text(json.dumps(problems_meta), encoding="utf-8")
    (ws / "results" / "submit-queue.jsonl").write_text("", encoding="utf-8")
    (ws / "results" / "submit-queue-outcome.jsonl").write_text("", encoding="utf-8")
    (ws / "results" / "score-snapshot.json").write_text(
        json.dumps({t: {"score": 60.0, "status": "Pass"} for t in titles}),
        encoding="utf-8",
    )
    return ws, shas_by_title


def _stub_estimate(title: str, sha: str, *, current: float = 60.0, est: float = 70.0) -> ScoreEstimate:
    delta = round(est - current, 2)
    return ScoreEstimate(
        title=title,
        sha=sha,
        short_sha=sha[:7],
        difficulty=2,
        board_status="Pass" if current > 0 else "no-submission",
        current_score=current,
        estimated_score=est,
        delta_expected=delta,
        weighted_delta=round(2 * delta, 2),
        confidence_sigma=2.0,
        prob_positive=0.85,
        recoverable_headroom=20.0,
        effective_speedup=1.1,
        estimation_method="pairwise_simplex_v2",
        baseline_sha=None,
        decay_factor_gamma=1.0,
        raw_historical_best_score=current,
        contemporary_best_score=current,
        true_restore_gain=0.0,
        matched_cases=16,
        improved_cases=8,
        regressed_cases=[],
        detail="stub",
        ucb_delta=delta + 2.0,
        calibration_trust=0.7,
        explore_eligible=False,
        explore_reason="",
        explore_evidence={},
    )


def _stub_ledger(title: str, *, current: float = 60.0, best_sha: str | None = None) -> ProblemLedger:
    return ProblemLedger(
        title=title,
        difficulty=2,
        board_status="Pass" if current > 0 else "no-submission",
        current_score=current,
        weighted_current_score=round(2 * current, 2),
        public_score=7.0,
        hidden_score=max(0.0, current - 7.0),
        implied_hidden_r=0.7,
        public_r_list=[0.7] * 5,
        frontier_top1=90.0,
        frontier_top5=80.0,
        target_score=90.0,
        recoverable_headroom=20.0,
        theoretical_headroom=30.0,
        active_board_sha="0" * 40,
        active_judged_score=current,
        active_judged_at="2026-11-23T00:00:00Z",
        decay_factor_gamma=1.0,
        raw_historical_best_score=current,
        contemporary_best_score=current,
        historical_best_score=current,
        historical_best_mean=current,
        historical_best_sha=best_sha,
        true_restore_gain=0.0,
        restore_gap=0.0,
    )


def _quota_stub(
    *,
    daily_limit: int = 50,
    used_today: int = 50,
    remaining_today: int = 0,
    reserved: int = 2,
    discretionary: int = 0,
    rate_wait_sec: int = 0,
) -> QuotaStatus:
    return QuotaStatus(
        daily_limit=daily_limit,
        used_today=used_today,
        remaining_today=remaining_today,
        needed_closing_restores=0,
        reserved_for_closing=reserved,
        discretionary_remaining=discretionary,
        closing_restore_targets=[],
        rate_limit_gap_sec=190,
        seconds_since_last_submit=10 if rate_wait_sec > 0 else 500,
        rate_wait_sec=rate_wait_sec,
        beijing_date="2026-11-23",
        next_reset_utc="2026-11-23T16:00:00+00:00",
    )


class QuotaExhaustedTagTest(unittest.TestCase):
    def test_quota_exhausted_in_status_tags_whitelist(self) -> None:
        self.assertIn("QUOTA_EXHAUSTED", STATUS_TAGS)
        self.assertIn("RATE_WAIT", STATUS_TAGS)

    def test_daily_limit_reached_emits_quota_exhausted_never_rate_wait(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, shas = _make_multi_problem_ws(pathlib.Path(td), ("ConcatD",))
            cand_sha = shas["ConcatD"][1]
            gate = SubmissionGate(ws, config=GateConfig(noise_floor_pts=2.5, probe_submissions_per_problem=0))

            est = _stub_estimate("ConcatD", cand_sha, current=60.0, est=70.0)
            ledger = _stub_ledger("ConcatD", current=60.0, best_sha=shas["ConcatD"][0])

            # 1. No slot free until the reset (even with rate_wait_sec=0) -> QUOTA_EXHAUSTED, never
            #    RATE_WAIT. The slot only delays dispatch: the candidate stays approved and waits.
            with (
                mock.patch.object(gate.estimator, "estimate", return_value=est),
                mock.patch.object(gate.estimator, "get_problem_ledger", return_value=ledger),
                mock.patch.object(gate, "get_quota_status", return_value=_quota_stub(used_today=50, remaining_today=0, rate_wait_sec=0)),
            ):
                v = gate.evaluate("ConcatD", sha=cand_sha)
            self.assertTrue(v.approved)
            self.assertEqual(v.status_tag, "QUOTA_EXHAUSTED")
            s4 = next(s for s in v.stages if s.stage == "QUOTA_RESERVE")
            self.assertFalse(s4.passed)
            self.assertEqual(s4.code, "DAILY_LIMIT_REACHED")
            self.assertIn("waiting for a free submission slot", v.gate_reason)
            self.assertNotIn("reserve", v.gate_reason.lower())

            # 2. force=True with no slot free -> the same wait, still QUOTA_EXHAUSTED
            with (
                mock.patch.object(gate.estimator, "estimate", return_value=est),
                mock.patch.object(gate.estimator, "get_problem_ledger", return_value=ledger),
                mock.patch.object(gate, "get_quota_status", return_value=_quota_stub(used_today=50, remaining_today=0, rate_wait_sec=0)),
            ):
                v_force = gate.evaluate("ConcatD", sha=cand_sha, force=True)
            self.assertTrue(v_force.approved)
            self.assertEqual(v_force.status_tag, "QUOTA_EXHAUSTED")

            # 3. Quota available + cooldown active -> approved=True, status_tag=RATE_WAIT
            with (
                mock.patch.object(gate.estimator, "estimate", return_value=est),
                mock.patch.object(gate.estimator, "get_problem_ledger", return_value=ledger),
                mock.patch.object(
                    gate,
                    "get_quota_status",
                    return_value=_quota_stub(used_today=10, remaining_today=40, discretionary=38, rate_wait_sec=120),
                ),
            ):
                v_rate = gate.evaluate("ConcatD", sha=cand_sha)
            self.assertTrue(v_rate.approved)
            self.assertEqual(v_rate.status_tag, "RATE_WAIT")

    def test_discretionary_candidate_approved_when_closing_reserve_exhausted(self) -> None:
        """Daily allowance is never a hold reason: slots the old closing reserve kept stay usable."""
        with tempfile.TemporaryDirectory() as td:
            ws, shas = _make_multi_problem_ws(pathlib.Path(td), ("ConcatD",))
            cand_sha = shas["ConcatD"][1]
            gate = SubmissionGate(ws, config=GateConfig(noise_floor_pts=2.5, min_closing_reserve=10,
                                                        probe_submissions_per_problem=0))

            est = _stub_estimate("ConcatD", cand_sha, current=60.0, est=70.0)
            ledger = _stub_ledger("ConcatD", current=60.0, best_sha=shas["ConcatD"][0])
            # Two slots left, ten "reserved" for closing restores: zero discretionary slots.
            with (
                mock.patch.object(gate.estimator, "estimate", return_value=est),
                mock.patch.object(gate.estimator, "get_problem_ledger", return_value=ledger),
                mock.patch.object(
                    gate,
                    "get_quota_status",
                    return_value=_quota_stub(used_today=48, remaining_today=2, reserved=10, discretionary=0, rate_wait_sec=0),
                ),
            ):
                v = gate.evaluate("ConcatD", sha=cand_sha)
            self.assertFalse(v.is_critical_restore)
            self.assertTrue(v.approved, v.gate_reason)
            self.assertEqual(v.status_tag, "READY")
            s4 = next(s for s in v.stages if s.stage == "QUOTA_RESERVE")
            self.assertTrue(s4.passed)
            self.assertNotIn("reserved", s4.metrics)
            text = " ".join([v.gate_reason, *(s.reason for s in v.stages)]).lower()
            self.assertNotIn("reserve", text)
            self.assertNotIn("closing", text)


class AtomicIOAndCorruptGuardTest(unittest.TestCase):
    def test_atomic_write_json_uses_pid_tmp_and_sanitizes_nan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = pathlib.Path(td) / "state.json"
            seen_tmps: list[str] = []
            orig_replace = os.replace

            def _spy_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
                seen_tmps.append(str(src))
                orig_replace(src, dst)

            with mock.patch("os.replace", side_effect=_spy_replace):
                atomic_write_json(target, {"a": 1, "bad_nan": float("nan"), "bad_inf": float("inf")})

            self.assertEqual(len(seen_tmps), 1)
            self.assertIn(f".{os.getpid()}.", pathlib.Path(seen_tmps[0]).name)
            parsed = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(parsed, {"a": 1, "bad_nan": None, "bad_inf": None})
            # No leftover tmp files
            self.assertEqual([p.name for p in pathlib.Path(td).iterdir()], ["state.json"])

    def test_read_json_safe_distinguishes_missing_from_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "x.json"
            self.assertEqual(read_json_safe(p, retries=0), (None, True))

            p.write_text("", encoding="utf-8")
            self.assertEqual(read_json_safe(p, retries=0), (None, False))

            p.write_text("{truncated", encoding="utf-8")
            self.assertEqual(read_json_safe(p, retries=0), (None, False))

            p.write_text('{"ok": true}', encoding="utf-8")
            self.assertEqual(read_json_safe(p, retries=0), ({"ok": True}, True))

    def test_scheduler_engine_refuses_to_overwrite_corrupt_state_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ws, _ = _make_multi_problem_ws(td_p, ("ConcatD",))
            st_dir = td_p / "state"
            st_dir.mkdir(parents=True)
            corrupt_bytes = "{half-written"
            state_file = st_dir / "scheduler_state.json"
            state_file.write_text(corrupt_bytes, encoding="utf-8")

            with mock.patch.dict("os.environ", {"PARHELION_HOME": str(td_p / "ph")}, clear=False):
                eng = SchedulerEngine(workspace=ws, state_dir=st_dir)
                # Read-only status still succeeds and preserves the file intact
                st = eng.status(offline=True)
                self.assertIn("contest_totals", st)
                self.assertEqual(state_file.read_text(encoding="utf-8"), corrupt_bytes)
                # Mutating save MUST refuse to clobber the corrupt file
                with self.assertRaises(RuntimeError):
                    eng.update_config(noise_floor=3.0)
                self.assertEqual(state_file.read_text(encoding="utf-8"), corrupt_bytes)

    def test_backfill_refuses_to_overwrite_corrupt_timings_or_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ws, shas = _make_multi_problem_ws(td_p, ("ConcatD",))
            st_dir = td_p / "bf_state"
            st_dir.mkdir(parents=True)
            sched = BackfillScheduler(ws, state_dir=st_dir)

            sched.timings_path.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                sched.store_timings("ConcatD", shas["ConcatD"][0], {"b1": 12.3})
            self.assertEqual(sched.timings_path.read_text(encoding="utf-8"), "{corrupt")

            sched.config_path.write_text("", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                sched.save_config(min_interval_sec=600.0)
            self.assertEqual(sched.config_path.read_text(encoding="utf-8"), "")


class StateMachineAndOrderingTest(unittest.TestCase):
    def test_bridge_options_work_on_either_side_of_the_subcommand(self) -> None:
        options = ["--workspace", "/contest", "--state-dir", "/state", "--npu-host", "other-npu"]
        command = ["status", "--offline"]
        for argv in (options + command, command + options, options + command + ["--state-dir", "/second"]):
            with self.subTest(argv=argv), mock.patch.object(cli_bridge, "SchedulerEngine") as engine:
                engine.return_value.status.return_value = {}
                with mock.patch("builtins.print"):
                    self.assertEqual(cli_bridge.main(argv), 0)
                directory = "/second" if argv[-1] == "/second" else "/state"
                engine.assert_called_once_with(
                    workspace=pathlib.Path("/contest"), state_dir=pathlib.Path(directory), npu_host="other-npu",
                )

    def test_pending_queue_view_skips_non_object_journal_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            results = ws / "results"
            results.mkdir()
            sha = "a" * 40
            settled = {"title": "Op", "sha": sha, "queued_at": "first"}
            pending = {**settled, "queued_at": "second", "intent": "restore", "note": "retry"}
            (results / "submit-queue-outcome.jsonl").write_text("null\n[]\n" + json.dumps(settled) + "\n")
            (results / "submit-queue.jsonl").write_text("broken\n42\n" + json.dumps(settled) + "\n"
                                                      + json.dumps(pending) + "\n")
            self.assertEqual(cli_bridge._pending_queue_row(ws, "Op", sha), {
                "queued_at": "second", "forced": False, "note": "retry", "status": "waiting in the submit queue",
            })

    def test_submit_queue_reuses_disk_caches_and_refreshes_on_evidence_or_config_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ws, shas = _make_multi_problem_ws(root, ("ConcatD",))
            history_sha, held_sha = shas["ConcatD"]
            results = ws / "results"
            state_dir = root / "state"
            state_dir.mkdir()
            state = {
                "held_items": {"held": {"title": "ConcatD", "sha": held_sha, "agent_id": "worker",
                                        "held_at": "2026-11-23T02:00:00Z", "note": "held note"}},
            }
            state_path = state_dir / "scheduler_state.json"
            state_path.write_text(json.dumps(state))
            outcomes_path = results / "submit-queue-outcome.jsonl"
            outcomes_path.write_text(json.dumps({
                "title": "ConcatD", "sha": history_sha, "status": "Pass", "score": 65.0,
                "submitted_at": "2026-11-20T02:00:00Z", "note": "completed note",
            }) + "\n")

            def build_view(held_calls: int, history_calls: int, writes: int) -> list:
                engine = SchedulerEngine(ws, state_dir)

                def estimate(title, sha, **kw):
                    result = _stub_estimate(title, sha)
                    if kw.get("as_of"):
                        result.detail = "no perf telemetry"
                    return result

                with (
                    mock.patch.object(engine.gate, "evaluate", wraps=engine.gate.evaluate) as evaluate,
                    mock.patch.object(engine.estimator, "estimate", side_effect=estimate) as predict,
                    mock.patch.object(cli_bridge, "atomic_write_json", wraps=atomic_write_json) as write,
                ):
                    view = engine.build_submit_queue_view()
                self.assertEqual(evaluate.call_count, held_calls)
                self.assertEqual(sum(call.kwargs.get("as_of") is not None for call in predict.call_args_list),
                                 history_calls)
                self.assertEqual(write.call_count, writes)
                return view

            with mock.patch.dict(os.environ, {"PARHELION_HOME": str(root / "home")}):
                first = build_view(1, 1, 2)
                self.assertEqual([row["queue_state"] for row in first], ["HELD", "COMPLETED"])
                self.assertEqual(first[1]["status_tag"], "PASS_UP")
                self.assertIsNone(first[1]["estimated_score"])
                self.assertEqual(build_view(0, 0, 0), first)

                report = results / "ConcatD" / history_sha / "bench-runs" / "backfilled" / "report.json"
                board = results / "scoring-evidence" / "live-board-tbest.json"
                for changed in (report, board, outcomes_path):
                    with self.subTest(changed=changed.name):
                        changed.parent.mkdir(parents=True, exist_ok=True)
                        with changed.open("a") as fh:
                            fh.write("\n")
                        refreshed = build_view(1, 1, 2)
                        self.assertEqual(build_view(0, 0, 0), refreshed)

                state["config"] = {"ranking_v2": True}
                state_path.write_text(json.dumps(state))
                updated = build_view(1, 1, 2)
                self.assertEqual(build_view(0, 0, 0), updated)

                state["overrides"] = {f"ConcatD:{held_sha[:7]}": {"action": "approve"}}
                state_path.write_text(json.dumps(state))
                self.assertEqual(build_view(1, 0, 1)[1], updated[1])

                (state_dir / "history_est_cache.json").write_text("{bad")
                (state_dir / "held_verdict_cache.json").write_text("[]")
                with mock.patch.object(cli_bridge, "atomic_write_json", side_effect=PermissionError("read-only")):
                    self.assertEqual(len(build_view(1, 1, 2)), 2)

    def test_submit_queue_caches_only_relevant_sha_reports_and_queue_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            title = "ConcatD"
            ws, shas = _make_multi_problem_ws(root, (title,))
            board_sha, held_sha = shas[title]
            history_sha, pending_sha, other_sha = "a" * 40, "b" * 40, "c" * 40
            results = ws / "results"
            state_dir = root / "state"
            state_dir.mkdir()
            (state_dir / "scheduler_state.json").write_text(json.dumps({"held_items": {
                "held": {"title": title, "sha": held_sha, "held_at": "2026-11-23T02:00:00Z"},
            }}))
            (results / "submit-queue-outcome.jsonl").write_text(
                json.dumps({"title": title, "sha": history_sha, "status": "Pass", "score": 55.0,
                            "submitted_at": "2026-11-20T02:00:00Z"}) + "\n" +
                json.dumps({"title": title, "sha": board_sha, "status": "Pass", "score": 60.0,
                            "submitted_at": "2026-11-20T03:00:00Z"}) + "\n"
            )
            queue_path = results / "submit-queue.jsonl"
            pending = {"title": title, "sha": pending_sha, "queued_at": "2026-11-23T01:00:00Z"}
            queue_path.write_text(json.dumps(pending) + "\n")

            def build_view(gate_shas: set[str], history_shas: set[str]) -> list:
                engine = SchedulerEngine(ws, state_dir)
                ledger = engine.estimator.get_problem_ledger(title)
                self.assertEqual(ledger.active_board_sha, board_sha)
                self.assertEqual(ledger.historical_best_sha, board_sha)
                with (
                    mock.patch.object(engine.gate, "evaluate", wraps=engine.gate.evaluate) as evaluate,
                    mock.patch.object(engine.estimator, "estimate",
                                      side_effect=lambda title, sha, **kw: _stub_estimate(title, sha)) as predict,
                ):
                    view = engine.build_submit_queue_view()
                self.assertCountEqual([call.kwargs["sha"] for call in evaluate.call_args_list], gate_shas)
                self.assertCountEqual([call.kwargs["sha"] for call in predict.call_args_list
                                       if call.kwargs.get("as_of") is not None], history_shas)
                return view

            def add_report(sha: str) -> None:
                report = results / title / sha / "bench-runs" / "new-run" / "report.json"
                report.parent.mkdir(parents=True)
                report.write_text(json.dumps({"formal": True, "sha": sha}))

            with mock.patch.dict(os.environ, {"PARHELION_HOME": str(root / "home")}):
                first = build_view({held_sha, pending_sha}, {history_sha, board_sha})
                self.assertEqual([row["queue_state"] for row in first],
                                 ["PENDING", "HELD", "COMPLETED", "COMPLETED"])
                cached = json.loads((state_dir / "pending_verdict_cache.json").read_text())
                self.assertEqual(cached[json.dumps((title, pending_sha))]["value"], first[0])
                self.assertEqual(build_view(set(), set()), first)

                add_report(other_sha)
                self.assertEqual(build_view(set(), set()), first)
                for sha, gate_shas, history_shas in (
                    (held_sha, {held_sha}, set()),
                    (pending_sha, {pending_sha}, set()),
                    (history_sha, set(), {history_sha}),
                    (board_sha, {held_sha, pending_sha}, {history_sha, board_sha}),
                ):
                    with self.subTest(sha=sha):
                        add_report(sha)
                        self.assertEqual(build_view(gate_shas, history_shas), first)

                unrelated = {**pending, "sha": other_sha}
                queue_path.write_text(json.dumps(pending) + "\n" + json.dumps(unrelated) + "\n")
                self.assertEqual(len(build_view({other_sha}, set())), len(first) + 1)
                queue_path.write_text(json.dumps(pending) + "\n")
                self.assertEqual(build_view(set(), set()), first)

                pending["intent"] = "restore"
                queue_path.write_text(json.dumps(pending) + "\n")
                changed = build_view({pending_sha}, set())
                self.assertEqual(build_view(set(), set()), changed)

                (results / title / ".case-map.json").write_text("{}")
                self.assertEqual(build_view({held_sha, pending_sha}, {history_sha, board_sha}), changed)

    def test_submit_queue_overlap_dedupes_and_sorts_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ws, shas = _make_multi_problem_ws(td_p, ("LayerNormV3", "ConcatD"))
            st_dir = td_p / "state"
            st_dir.mkdir(parents=True)

            # Put both items in held_items with identical held_at, and put ConcatD also in submit-queue.jsonl
            # (simulating the brief overlap window during HELD -> PENDING write-before-remove transition)
            c_sha = shas["ConcatD"][1]
            l_sha = shas["LayerNormV3"][1]
            (st_dir / "scheduler_state.json").write_text(
                json.dumps({
                    "held_items": {
                        f"LayerNormV3:{l_sha}": {"title": "LayerNormV3", "sha": l_sha, "held_at": "2026-11-23T01:00:00Z"},
                        f"ConcatD:{c_sha}": {"title": "ConcatD", "sha": c_sha, "held_at": "2026-11-23T01:00:00Z"},
                    }
                }),
                encoding="utf-8",
            )
            # The status view prefers the forced claim, while drain counts all pending claims.
            forced_at = "2026-11-23T01:55:00Z"
            (ws / "results" / "submit-queue.jsonl").write_text(
                "\n".join([
                    json.dumps({"title": "ConcatD", "sha": c_sha, "queued_at": "2026-11-23T02:00:00Z"}),
                    json.dumps({"title": "ConcatD", "sha": c_sha, "queued_at": "2026-11-23T02:05:00Z"}),
                    json.dumps({"title": "ConcatD", "sha": c_sha[:7], "queued_at": forced_at, "force": True}),
                ]) + "\n",
                encoding="utf-8",
            )

            with mock.patch.dict("os.environ", {"PARHELION_HOME": str(td_p / "ph")}, clear=False):
                eng = SchedulerEngine(workspace=ws, state_dir=st_dir)
                with (
                    mock.patch.object(
                        eng.estimator,
                        "estimate",
                        side_effect=lambda title, sha, **kw: _stub_estimate(title, sha, current=60.0, est=70.0),
                    ),
                    mock.patch.object(
                        eng.estimator,
                        "get_problem_ledger",
                        side_effect=lambda title, **kw: _stub_ledger(title, current=60.0),
                    ),
                    mock.patch.object(eng, "refresh_models"),
                ):
                    q = eng.build_submit_queue_view()
                    plan = eng.drain(dry_run=True)

            # ConcatD must appear ONLY ONCE (as PENDING, never duplicated as HELD)
            concat_rows = [x for x in q if x["title"] == "ConcatD" and x["sha"] == c_sha]
            self.assertEqual(len(concat_rows), 1)
            self.assertEqual(concat_rows[0]["queue_state"], "PENDING")
            self.assertEqual(concat_rows[0]["queued_at"], forced_at)
            self.assertEqual(plan["pending_count"], 3)
            self.assertEqual([row["sha"] for row in plan["approved_order"]], [c_sha])
            # LayerNormV3 remains HELD
            ln_rows = [x for x in q if x["title"] == "LayerNormV3" and x["sha"] == l_sha]
            self.assertEqual(len(ln_rows), 1)
            self.assertEqual(ln_rows[0]["queue_state"], "HELD")

    def test_drain_tie_breaker_is_true_fifo_not_wall_clock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ws, shas = _make_multi_problem_ws(td_p, ("LayerNormV3", "ConcatD"))
            c_sha = shas["ConcatD"][1]
            l_sha = shas["LayerNormV3"][1]
            # LayerNormV3 was queued EARLIER than ConcatD; both have identical priority_score
            (ws / "results" / "submit-queue.jsonl").write_text(
                "\n".join([
                    json.dumps({"title": "ConcatD", "sha": c_sha, "queued_at": "2026-11-23T02:10:00Z"}),
                    json.dumps({"title": "LayerNormV3", "sha": l_sha, "queued_at": "2026-11-23T02:00:00Z"}),
                ]) + "\n",
                encoding="utf-8",
            )
            with mock.patch.dict("os.environ", {"PARHELION_HOME": str(td_p / "ph")}, clear=False):
                eng = SchedulerEngine(workspace=ws, state_dir=td_p / "st")
                with (
                    mock.patch.object(eng, "refresh_models"),
                    mock.patch.object(
                        eng.estimator,
                        "estimate",
                        side_effect=lambda title, sha, **kw: _stub_estimate(title, sha, current=60.0, est=70.0),
                    ),
                    mock.patch.object(
                        eng.estimator,
                        "get_problem_ledger",
                        side_effect=lambda title, **kw: _stub_ledger(title, current=60.0),
                    ),
                    mock.patch.object(
                        eng.gate,
                        "get_quota_status",
                        return_value=_quota_stub(used_today=0, remaining_today=50, discretionary=48, rate_wait_sec=0),
                    ),
                ):
                    plan = eng.drain(once=True, dry_run=True)

            titles = [row["title"] for row in plan["approved_order"]]
            self.assertEqual(titles, ["LayerNormV3", "ConcatD"])

    def test_drain_watch_reloads_policy_after_state_file_recovers(self) -> None:
        class WatchFinished(Exception):
            pass

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ws = root / "ws"
            (ws / "results").mkdir(parents=True)
            sha = "a" * 40
            (ws / "results" / "submit-queue.jsonl").write_text(
                json.dumps({"title": "ConcatD", "sha": sha, "queued_at": "2026-11-23T02:00:00Z"}) + "\n",
                encoding="utf-8",
            )
            state_dir = root / "watch-state"
            state_dir.mkdir()
            state_file = state_dir / "scheduler_state.json"
            atomic_write_json(state_file, {"config": {"low_gain_min_prob": 0.55}})
            seen = []
            delays = []

            def observe_policy(gate, title, sha, **_):
                seen.append((gate.config.low_gain_min_prob, gate.overrides.get(f"{title}:{sha}")))
                return mock.Mock(approved=False, title=title, sha=sha, status_tag="HOLD_LOW_GAIN", gate_reason="fixture")

            override = {"action": "approve", "reason": "outside watch", "at": "2026-11-23T02:02:00Z"}

            def advance(seconds):
                if seconds < 30:
                    return  # read_json_safe retries an unreadable file before failing the tick
                delays.append(seconds)
                if len(delays) == 1:
                    state_file.write_text('{"config":', encoding="utf-8")
                elif len(delays) == 2:
                    self.assertEqual(state_file.read_text(encoding="utf-8"), '{"config":')
                    atomic_write_json(state_file, {"config": {"low_gain_min_prob": 0.75},
                                                   "overrides": {f"ConcatD:{sha}": override}})
                else:
                    raise WatchFinished

            with (
                mock.patch.dict("os.environ", {"PARHELION_HOME": str(root / "ph")}),
                mock.patch.object(SubmissionGate, "evaluate", autospec=True, side_effect=observe_policy),
                mock.patch.object(cli_bridge.time, "sleep", side_effect=advance),
            ):
                with self.assertRaises(WatchFinished):
                    SchedulerEngine(ws, state_dir=state_dir).drain(once=False, interval_sec=1)

            self.assertEqual(seen, [(0.55, None), (0.75, override)])
            self.assertEqual(delays, [30, 30, 30])

    def test_backfill_retry_after_failure_is_detected_as_inflight_running(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ws, shas = _make_multi_problem_ws(td_p, ("ConcatD",))
            sched = BackfillScheduler(ws, state_dir=td_p / "bf")
            sk = "deadbeef12345678"
            # Attempt 1 started and finished with die_busy
            sched.ledger.append({"event": "started", "session_key": sk, "title": "ConcatD", "pid": 999999, "started_epoch": 100.0})
            sched.ledger.append({"event": "finished", "session_key": sk, "title": "ConcatD", "result": "die_busy", "ended_epoch": 105.0})
            self.assertIsNone(sched.inflight_running())

            # Attempt 2 retries the EXACT same session_key with current alive pid
            sched.ledger.append({"event": "started", "session_key": sk, "title": "ConcatD", "pid": os.getpid(), "started_epoch": 200.0})
            running = sched.inflight_running()
            self.assertIsNotNone(running)
            assert running is not None
            self.assertEqual(running["session_key"], sk)
            self.assertEqual(running["pid"], os.getpid())
            self.assertTrue(sched.summary({})["running"])

            # Attempt 2 completes -> no longer running
            sched.ledger.append({"event": "finished", "session_key": sk, "title": "ConcatD", "result": "ok", "ended_epoch": 220.0, "measured_count": 3})
            self.assertIsNone(sched.inflight_running())
            self.assertFalse(sched.summary({})["running"])

    def test_npu_queue_state_tag_invariants_and_deterministic_tie_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, shas = _make_multi_problem_ws(pathlib.Path(td), ("LayerNormV3", "ConcatD"))
            npu = NpuTaskScheduler(ws)
            fake_remote = {
                "sampled_at": "2026-11-23T03:00:00+00:00",
                "probe_latency_ms": 12.5,
                "cpu_cores": 32,
                "load_1m": 1.0,
                "load_5m": 1.0,
                "devices": [],
                "die_locks": [],
                "npu_tickets": [],
                "raw_tasks": [
                    # Two tied CPU_BUILD tasks in reverse alphabetical order -> must sort ConcatD before LayerNormV3
                    {"pid": 202, "die": None, "state": "CPU_BUILD", "tag": "PRECISION", "problem": "LayerNormV3", "sha": shas["LayerNormV3"][0], "elapsed_sec": 10, "detail": "build"},
                    {"pid": 201, "die": None, "state": "CPU_BUILD", "tag": "BUILD", "problem": "ConcatD", "sha": shas["ConcatD"][0], "elapsed_sec": 10, "detail": "build"},
                    # Active backfill task -> must keep tag=BACKFILL and mlfq_level=B0
                    {"pid": 101, "die": 0, "state": "ACTIVE", "tag": "BACKFILL", "problem": "ConcatD", "sha": shas["ConcatD"][1], "elapsed_sec": 30, "detail": "bf"},
                    # Active task with bogus WAITING-DIE tag -> normalized to PRECISION
                    {"pid": 102, "die": 1, "state": "ACTIVE", "tag": "WAITING-DIE", "problem": "LayerNormV3", "sha": shas["LayerNormV3"][1], "elapsed_sec": 30, "detail": "run"},
                ],
            }
            fake_proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=json.dumps(fake_remote) + "\n", stderr="")
            with (
                mock.patch("subprocess.run", return_value=fake_proc),
                mock.patch.object(npu, "_scan_local_inflight", return_value=([], {})),
            ):
                res = npu.inspect_live_queue(offline=False)

            tasks = res["tasks"]
            active = [t for t in tasks if t["state"] == "ACTIVE"]
            builds = [t for t in tasks if t["state"] == "CPU_BUILD"]
            bf_task = next(t for t in active if t["pid"] == 101)
            self.assertEqual(bf_task["tag"], "BACKFILL")
            self.assertEqual(bf_task["mlfq_level"], "B0")

            norm_active = next(t for t in active if t["pid"] == 102)
            self.assertEqual(norm_active["tag"], "PRECISION")

            self.assertEqual([b["title"] for b in builds], ["ConcatD", "LayerNormV3"])
            self.assertTrue(all(b["tag"] == "BUILD" for b in builds))


class CliBridgeOfflineContractTest(unittest.TestCase):
    def test_status_offline_types_match_swift_codable_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ws, _ = _make_multi_problem_ws(td_p, ("ConcatD", "LayerNormV3"))
            with mock.patch.dict("os.environ", {"PARHELION_HOME": str(td_p / "ph")}, clear=False):
                eng = SchedulerEngine(workspace=ws, state_dir=td_p / "st")
                # Simulate a cached calibration doc with empty coverage_grid={} and NaN mae_pts
                orig_load = BenchmarkCalibrator.load_or_calibrate

                def _wrapped_load(cal_self: BenchmarkCalibrator, title: str, *args, **kwargs):
                    doc = dict(orig_load(cal_self, title, *args, **kwargs))
                    if title == "ConcatD":
                        doc["coverage_grid"] = {}
                        doc["mae_pts"] = float("nan")
                    return doc

                with mock.patch.object(BenchmarkCalibrator, "load_or_calibrate", autospec=True, side_effect=_wrapped_load):
                    payload = eng.status(offline=True)

            # Must serialize with allow_nan=False (RFC-8259 strict JSON for Swift JSONDecoder)
            encoded = json.dumps(payload, allow_nan=False)
            decoded = json.loads(encoded)

            hw = decoded["npu_hardware"]
            self.assertIsInstance(hw["offline"], bool)
            self.assertTrue(hw["offline"])
            self.assertIsInstance(hw["cpu_cores"], int)
            self.assertIsInstance(hw["probe_latency_ms"], (int, float))
            self.assertIsNone(hw["load_1m"])
            self.assertIsNone(hw["load_5m"])

            # Empty coverage_grid={} must be emitted as null (None), never {} (which crashes Swift BenchCoverageGrid)
            cal_c = decoded["calibrations"]["ConcatD"]
            self.assertIsNone(cal_c["coverage_grid"])
            self.assertIsNone(cal_c["mae_pts"])
            self.assertIsInstance(cal_c["escape_lock"], bool)
            self.assertIsInstance(cal_c["unpaired_bucket_count"], int)

            # Valid coverage_grid keeps rows/cols/cells
            cal_l = decoded["calibrations"]["LayerNormV3"]
            self.assertIsInstance(cal_l["coverage_grid"], dict)
            self.assertIsInstance(cal_l["coverage_grid"]["rows"], list)
            self.assertIsInstance(cal_l["coverage_grid"]["cols"], list)
            self.assertIsInstance(cal_l["coverage_grid"]["cells"], list)

            # BackfillPassthrough contract
            bf = decoded["backfill"]
            self.assertEqual(bf["lane"], "B0")
            self.assertIsInstance(bf["tier"], int)
            self.assertIsInstance(bf["auto_enabled"], bool)
            self.assertIsInstance(bf["unpaired_total"], int)
            self.assertIsInstance(bf["unpaired_by_operator"], dict)
            self.assertIsInstance(bf["running"], bool)
            self.assertIsInstance(bf["est_session_sec"], (int, float))

    def test_override_approve_and_skip_write_jsonl_before_mutating_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ws, shas = _make_multi_problem_ws(td_p, ("ConcatD",))
            sha_approve = shas["ConcatD"][0]
            sha_skip = shas["ConcatD"][1]
            st_dir = td_p / "st"
            st_dir.mkdir(parents=True)
            (st_dir / "scheduler_state.json").write_text(
                json.dumps({
                    "held_items": {
                        f"ConcatD:{sha_approve}": {"title": "ConcatD", "sha": sha_approve, "held_at": "2026-11-23T01:00:00Z"},
                        f"ConcatD:{sha_skip}": {"title": "ConcatD", "sha": sha_skip, "held_at": "2026-11-23T01:01:00Z"},
                    }
                }),
                encoding="utf-8",
            )
            with mock.patch.dict("os.environ", {"PARHELION_HOME": str(td_p / "ph")}, clear=False):
                eng = SchedulerEngine(workspace=ws, state_dir=st_dir)
                events: list[str] = []
                orig_save = eng._save_state
                from scheduler import cli_bridge as cb_mod
                orig_append = cb_mod._append_jsonl

                def _spy_append(p: pathlib.Path, rec: dict) -> None:
                    events.append(f"append:{p.name}")
                    orig_append(p, rec)

                def _spy_save() -> None:
                    events.append("save_state")
                    orig_save()

                with (
                    mock.patch.object(cb_mod, "_append_jsonl", side_effect=_spy_append),
                    mock.patch.object(eng, "_save_state", side_effect=_spy_save),
                ):
                    eng.override("ConcatD", action="approve", sha=sha_approve, reason="go")
                    eng.override("ConcatD", action="skip", sha=sha_skip, reason="no")

            self.assertEqual(
                events,
                [
                    "append:submit-queue.jsonl",
                    "save_state",
                    "append:submit-queue-outcome.jsonl",
                    "save_state",
                ],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
