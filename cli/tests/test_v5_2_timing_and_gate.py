"""Regression tests for Parhelion v5.2.0 timing & submit-gate fixes.

Covers:
1. Bug #1: Period-2 bimodal msprof oscillation (Ascend 910B3 AIV-pair wakeup) — phase-invariant
   lower-mode robust median, de-noised lower-mode CV in verdicts, thermal-throttle guard, and
   even-parity adaptive fast-case repeats (FAST_CASE_REPEATS == 8).
2. Bug #2: `case_bench_paired` 4x fake regression — `timing.common_source` prefers hardware
   `profiler` at >=2/3 coverage over noisy `event`, `minima_by_regime` never crosses msprof-inflated
   `event_us` against unprofiled `event_warm` `event_us`, `receipt_predict.despike` skips profiler
   and scale-matched workloads, and `profiler_capture` flags Rule-12 multi-kernel launches.
3. Bug #3: `probe` (`aclrtEvent`) vs `final` (`msprof`) clarity guard across `compare_runs`,
   `baseline_comparison`, `parhelion_report(view='diff'|'per_case')`, and `test_runs._finalize`.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = REPO_ROOT / "cli"
RUNTIME_DIR = REPO_ROOT / "runtime" / "npu_runtime"
for _p in (str(REPO_ROOT), str(CLI_DIR), str(RUNTIME_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import profiler_capture  # noqa: E402
from opsb_core.mcp.tools import call_tool  # noqa: E402
from opsb_core.services import test_runs  # noqa: E402
from scheduler import case_bench, receipt_predict, receipts, suite as suites, timing, verdicts  # noqa: E402
from scheduler.estimator import ScoreEstimator  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_report(ws: Path, title: str, sha: str, run_id: str, *, cases: list[dict],
                  finished_at: str, timing_source: str, formal: bool = True,
                  level: str = "final", host: str = "npu", **extra) -> Path:
    path = ws / "results" / title / sha / "bench-runs" / run_id / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": 2,
        "title": title,
        "sha": sha,
        "run_id": run_id,
        "level": level,
        "formal": formal,
        "verified": formal,
        "exit_code": 0,
        "timing_source": timing_source,
        "timing_score_eligible": True,
        "suite_version": 0,
        "host": host,
        "engine": "eng-1",
        "environment": {"soc": "ascend910b3", "arch": "dav-2201"},
        "settings": {"arch": "dav-2201", "device": "0", "warmup": 1, "repeats": 3, "reuse_session": True},
        "finished_at": finished_at,
        "selected": [c["id"] for c in cases],
        "timed": [c["id"] for c in cases],
        "cases": cases,
        **extra,
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _prof_case(cid: str, prof_us: list[float], ev_us: list[float], **extra) -> dict:
    lo, is_bi = timing.lower_mode_samples(prof_us)
    row = {
        "id": cid,
        "key": f"k-{cid}",
        "source": "official",
        "buckets": ["official"],
        "status": "PASS",
        "timed": True,
        "timing_source": "profiler",
        "profiler_us": prof_us,
        "event_us": ev_us,
        "device_us": prof_us,
        "profiler_min_us": min(prof_us),
        "profiler_median_us": float(timing.robust_median(prof_us)),
        "event_min_us": min(ev_us),
        "event_median_us": float(timing.robust_median(ev_us)),
        "min_us": min(prof_us),
        "median_us": float(timing.robust_median(prof_us)),
        **extra,
    }
    if is_bi:
        row["bimodal"] = True
    return row


def _event_case(cid: str, ev_us: list[float], **extra) -> dict:
    return {
        "id": cid,
        "key": f"k-{cid}",
        "source": "official",
        "buckets": ["official"],
        "status": "PASS",
        "timed": True,
        "timing_source": "event",
        "event_us": ev_us,
        "device_us": ev_us,
        "event_min_us": min(ev_us),
        "event_median_us": float(timing.robust_median(ev_us)),
        "min_us": min(ev_us),
        "median_us": float(timing.robust_median(ev_us)),
        **extra,
    }


def _git_repo(ws: Path, title: str) -> tuple[Path, str, str]:
    repo = ws / title
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@test.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "kernel.asc").write_text("// base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "kernel.asc").write_text("// cand\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "cand"], check=True)
    cand = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (ws / "opsb.workspace.json").write_text(json.dumps({
        "contest_id": "test",
        "problems": [{"title": title, "slug": title.lower(), "path": title}],
    }), encoding="utf-8")
    return repo, base, cand


# ---------------------------------------------------------------------------
# Bug #1: Period-2 bimodal oscillation & even-parity repeats
# ---------------------------------------------------------------------------

def test_bug1_period2_bimodal_robust_median_and_phase_invariance():
    # Real BucketPackMask e3c78ef case 01: 4 odd high, 3 even low -> naive median snapped to 4.18!
    e3c = [4.22, 2.04, 4.40, 1.90, 4.18, 1.90, 4.34]
    lo, is_bi = timing.lower_mode_samples(e3c)
    assert is_bi is True
    assert lo == [1.90, 1.90, 2.04]
    assert timing.robust_median(e3c) == pytest.approx(1.90)

    # Opposite phase (5018c5c case 01: 4 low, 3 high) extracts the same lower mode cleanly.
    base = [2.38, 4.28, 2.22, 4.76, 2.32, 4.52, 2.58]
    lo_b, is_bi_b = timing.lower_mode_samples(base)
    assert is_bi_b is True
    assert lo_b == [2.22, 2.32, 2.38, 2.58]
    assert timing.robust_median(base) == pytest.approx(2.35)
    assert timing.robust_median(e3c) < timing.robust_median(base)

    # warm_timing writes phase-invariant median_us and records bimodal + raw_median_us.
    rows = {"01": {"id": "01", "status": "PASS", "timing_source": "profiler",
                   "device_us": e3c, "profiler_us": e3c, "event_us": [25.0] * 7, "cold_samples_us": [4.96]}}
    report = {"selected": ["01"], "timed": ["01"]}
    reasons = case_bench.warm_timing(rows, report, {"warmup": 1, "repeats": 3})
    assert reasons == []
    assert rows["01"]["min_us"] == pytest.approx(1.90)
    assert rows["01"]["median_us"] == pytest.approx(1.90)
    assert rows["01"]["raw_median_us"] == pytest.approx(4.18)
    assert rows["01"]["bimodal"] is True
    assert rows["01"]["profiler_median_us"] == pytest.approx(1.90)


def test_bug1_thermal_throttle_step_up_not_masked_as_bimodal():
    # Monotone step-up (thermal throttle) MUST NOT collapse to the early lower readings.
    throttled = [2.00, 2.02, 2.01, 4.50, 4.52, 4.51, 4.55]
    lo, is_bi = timing.lower_mode_samples(throttled)
    assert is_bi is False
    assert lo == throttled
    assert timing.robust_median(throttled) == pytest.approx(4.50)

    # Unimodal normal samples stay exact.
    unimodal = [606.86, 604.26, 604.32]
    assert timing.lower_mode_samples(unimodal) == (unimodal, False)
    assert timing.robust_median(unimodal) == pytest.approx(604.32)


def test_bug1_verdicts_cv_denoises_period2_oscillation_and_even_repeats():
    # Real BucketPackMask case 03: strict period-2 oscillation with tight lower mode [1.64, 1.64, 1.70].
    before_s = [2.20, 4.40, 2.22, 4.50, 2.24, 4.45, 2.21]
    after_s = [3.86, 1.64, 3.70, 1.64, 3.78, 1.70, 3.64]
    assert verdicts.cv(before_s) < verdicts.NOISY_CV
    assert verdicts.cv(after_s) < verdicts.NOISY_CV
    call = verdicts.paired(
        {"min_us": min(before_s), "device_us": before_s},
        {"min_us": min(after_s), "device_us": after_s},
        before_source="profiler",
        after_source="profiler",
    )
    assert call is not None
    assert call["verdict"] == "improved"
    assert call["noisy"] is False
    # Harness adaptive fast repeats uses even parity (8 = 4 low + 4 high).
    assert suites.FAST_CASE_REPEATS == 8
    assert suites.FAST_CASE_REPEATS % 2 == 0


# ---------------------------------------------------------------------------
# Bug #2: case_bench_paired 4x fake regression, event regime separation, despike & multi-kernel
# ---------------------------------------------------------------------------

def test_bug2_quantscalecalib_14_of_15_profiler_beats_event_and_avoids_4x_fake_regression(tmp_path):
    """Exact reproduction of QuantScaleCalib 2fd410f vs 6f7b76f:
    - cand has 15/15 profiler cases (with msprof-inflated event_us ~20-32us).
    - base has 14/15 profiler cases (case 10 unconfirmed implausible) PLUS 2 unprofiled
      event_warm runs (~4us event_us).
    v5.1.0 threw away all 14 profiler cases for 15 event cases and reported 0.366x (-24 pts)!
    v5.2.0 keeps the 14/15 profiler comparison (geo > 1.04x).
    """
    ws = tmp_path / "ws"
    base_sha, cand_sha = "6" * 40, "2" * 40

    base_prof_cases = [_prof_case(f"{i:02d}", [5.0] * 7, [22.0] * 7) for i in range(1, 16)]
    # Case 10 in base profiler run is flagged unconfirmed implausible.
    base_prof_cases[9]["implausible"] = {"reasons": ["4.22x faster than best earlier reading"]}
    _write_report(ws, "QuantScaleCalib", base_sha, "b-prof-1", cases=base_prof_cases,
                  finished_at="2026-12-01T03:00:00+00:00", timing_source="profiler")
    # Base also has two unprofiled event_warm runs with ~4us event_us (no msprof overhead).
    base_ev_cases = [_event_case(f"{i:02d}", [4.0, 4.2, 4.1]) for i in range(1, 16)]
    _write_report(ws, "QuantScaleCalib", base_sha, "b-ev-1", cases=base_ev_cases,
                  finished_at="2026-12-01T03:10:00+00:00", timing_source="event_warm", level="standard")
    _write_report(ws, "QuantScaleCalib", base_sha, "b-ev-2", cases=base_ev_cases,
                  finished_at="2026-12-01T03:20:00+00:00", timing_source="event_warm", level="standard")

    # Candidate improved to 4.5us in profiler, but its msprof-instrumented event_us is 25us!
    cand_prof_cases = [_prof_case(f"{i:02d}", [4.5] * 7, [25.0] * 7) for i in range(1, 16)]
    _write_report(ws, "QuantScaleCalib", cand_sha, "c-prof-1", cases=cand_prof_cases,
                  finished_at="2026-12-01T04:50:00+00:00", timing_source="profiler")

    est = ScoreEstimator.__new__(ScoreEstimator)
    est.workspace = ws
    est.outcomes = []

    pair = est._case_bench_pair("QuantScaleCalib", cand_sha, base_sha)
    assert pair is not None
    assert pair["source"] == "profiler"
    assert pair["matched"] == 14
    assert pair["geo"] == pytest.approx(5.0 / 4.5, rel=1e-3)
    assert pair["improved"] == 14
    assert pair["regressed"] == []


def test_bug2_never_mixes_msprof_event_us_with_unprofiled_event_warm(tmp_path):
    """Mirror of CGTensorProduct 88ef695 (+11.8pt false positive) and QuantScaleCalib 2fd410f:
    When one side ONLY has profiler-instrumented runs (event_us=25us) and the other side ONLY
    has unprofiled event_warm runs (event_us=4us), never cross-pair their event_us!
    """
    ws = tmp_path / "ws"
    base_sha, cand_sha = "b" * 40, "c" * 40

    # Base only ran under msprof (event_us=25us, profiler_us=2us).
    _write_report(ws, "Op", base_sha, "b1",
                  cases=[_prof_case("01", [2.0] * 7, [25.0] * 7), _prof_case("02", [3.0] * 7, [28.0] * 7)],
                  finished_at="2026-12-01T01:00:00+00:00", timing_source="profiler")
    # Cand only ran unprofiled event_warm (event_us=4us, no profiler_us).
    _write_report(ws, "Op", cand_sha, "c1",
                  cases=[_event_case("01", [4.0, 4.1, 4.2]), _event_case("02", [5.0, 5.1, 5.2])],
                  finished_at="2026-12-01T02:00:00+00:00", timing_source="event_warm", level="standard")

    est = ScoreEstimator.__new__(ScoreEstimator)
    est.workspace = ws
    est.outcomes = []
    assert est._case_bench_pair("Op", cand_sha, base_sha) is None


def test_bug2_receipt_predict_does_not_despike_profiler_or_scale_matched_workload(tmp_path):
    """Exact reproduction of BucketPackMask e3c78ef case 14:
    Local case 14 runs in ~1518us (both base & cand) while judge case 14 runs in 29us.
    v5.1.0 despiked ONLY base['14'] down to 29us, creating a 0.18x fake regression (-2 pts)!
    """
    ws = tmp_path / "ws"
    base_sha, cand_sha = "5" * 40, "e" * 40
    # 5 cases; case 05 is a 1518us local workload mapped to a 29us judge case.
    base_cases = [
        _prof_case("01", [2.2] * 7, [6.0] * 7),
        _prof_case("02", [2.5] * 7, [6.0] * 7),
        _prof_case("03", [1.6] * 7, [5.0] * 7),
        _prof_case("04", [1.4] * 7, [5.0] * 7),
        _prof_case("05", [1518.4] * 3, [1521.0] * 3),
    ]
    cand_cases = [
        _prof_case("01", [1.9] * 7, [6.0] * 7),
        _prof_case("02", [1.8] * 7, [6.0] * 7),
        _prof_case("03", [1.5] * 7, [5.0] * 7),
        _prof_case("04", [1.1] * 7, [5.0] * 7),
        _prof_case("05", [1517.2] * 3, [1520.0] * 3),
    ]
    _write_report(ws, "BucketPackMask", base_sha, "b1", cases=base_cases,
                  finished_at="2026-12-01T01:00:00+00:00", timing_source="profiler")
    _write_report(ws, "BucketPackMask", cand_sha, "c1", cases=cand_cases,
                  finished_at="2026-12-01T02:00:00+00:00", timing_source="profiler")

    tbest = {"j1": 1.0, "j2": 1.0, "j3": 1.0, "j4": 0.7, "j5": 17.5}
    judged = {"j1": 2.0, "j2": 2.0, "j3": 1.4, "j4": 1.1, "j5": 29.2}
    (ws / "results" / "submit-queue-outcome.jsonl").write_text(json.dumps({
        "title": "BucketPackMask", "sha": base_sha, "status": "Pass", "submission_id": "s1",
        "score": receipts.judge_score(judged, tbest),
        "submitted_at": "2026-12-01T01:30:00+00:00", "finished_at": "2026-12-01T01:30:00+00:00",
        "timing_score": {"score": receipts.judge_score(judged, tbest), "time_by_case": judged, "tbest_by_case": tbest},
    }) + "\n", encoding="utf-8")

    rp = receipt_predict.predict(ws, "BucketPackMask", cand_sha, [base_sha])
    assert rp is not None
    assert rp["timing_source"] == "profiler"
    assert rp["cases"]["j5"]["ratio"] == pytest.approx(1.0, abs=0.01)
    assert rp["gain"] > 0.0
    assert rp["regressed"] == []

    # Even on event source, despike(..., cand=cand) leaves scale-matched workloads intact
    # while still catching genuine one-sided base slow-mode spikes.
    pairs = [{"local": f"0{i}", "judge": f"j{i}"} for i in range(1, 6)]
    base_ev = {"01": 3.0, "02": 3.0, "03": 25.0, "04": 2.0, "05": 1500.0}
    cand_ev = {"01": 3.0, "02": 3.0, "03": 3.0, "04": 2.0, "05": 1490.0}
    fixed = receipt_predict.despike(pairs, base_ev, judged, cand=cand_ev)
    assert fixed["05"] == 1500.0  # scale-matched workload preserved
    assert fixed["03"] < 5.0      # genuine one-sided spike replaced


def test_bug2_profiler_capture_flags_multi_kernel_launch_rule12():
    # Two kernel tasks inside a single execution window -> sums duration AND reports tasks_per_exec=2.
    tasks = [(100.0, 1.5), (103.0, 2.5), (200.0, 1.6), (203.0, 2.4)]
    windows = [("run-0", 90.0, 120.0), ("run-1", 190.0, 220.0)]
    found, counts = profiler_capture.assign_with_counts(tasks, windows)
    assert found == {"run-0": 4.0, "run-1": 4.0}
    assert counts == {"run-0": 2, "run-1": 2}
    assert profiler_capture.assign(tasks, windows) == found

    fields = profiler_capture.timing_fields({
        "timed": True,
        "samples": [[12.0, 12.5]],
        "cold": [[20.0]],
        "profile": {"samples": [4.0, 4.0], "cold": [6.0], "tasks_per_exec": 2},
    })
    assert fields["timing_source"] == "profiler"
    assert fields["profiler_tasks_per_exec"] == 2
    assert fields["profiler_multi_kernel"] is True


# ---------------------------------------------------------------------------
# Bug #3: probe (aclrtEvent) vs final (msprof) clarity guard
# ---------------------------------------------------------------------------

def test_bug3_report_diff_and_per_case_flag_probe_vs_final_mismatch(tmp_path):
    ws = tmp_path / "ws"
    _, base_sha, cand_sha = _git_repo(ws, "QuantScaleCalib")

    # Base ran final with msprof (2us).
    _write_report(ws, "QuantScaleCalib", base_sha, "b-final",
                  cases=[_prof_case("01", [2.0] * 7, [22.0] * 7)],
                  finished_at="2026-12-01T01:00:00+00:00", timing_source="profiler", formal=True, level="final")
    # Candidate only ran probe with aclrtEvent (18us floor).
    _write_report(ws, "QuantScaleCalib", cand_sha, "c-probe",
                  cases=[_event_case("01", [18.0, 18.2, 18.4])],
                  finished_at="2026-12-01T02:00:00+00:00", timing_source="event_warm", formal=False, level="probe")

    diff = call_tool("parhelion_report", {
        "view": "diff", "problem": "QuantScaleCalib", "sha": cand_sha, "base": base_sha,
    }, ws)
    assert diff["timing_source_mismatch"] is True
    assert diff["timing_source_before"] == "msprof"
    assert diff["timing_source_after"] == "aclrtEvent"
    assert diff["cases"] == []
    assert "mismatch" in diff["warning"].lower()

    # compare_runs also refuses cross-regime speedups and flags timing_source_mismatch.
    left = json.loads((ws / "results/QuantScaleCalib" / base_sha / "bench-runs/b-final/report.json").read_text())
    right = json.loads((ws / "results/QuantScaleCalib" / cand_sha / "bench-runs/c-probe/report.json").read_text())
    cmp = case_bench.compare_runs(left, right)
    assert cmp["timing_source_mismatch"] is True
    assert cmp["timing_score_eligible"] is False
    assert cmp["paired_timings"] == 0
    assert cmp["before_timing_source"] == "profiler"
    assert cmp["after_timing_source"] == "event_warm"

    # verdicts.paired refuses incompatible sources when both are provided.
    assert verdicts.paired(
        left["cases"][0], right["cases"][0],
        before_source="profiler", after_source="event_warm",
    ) is None


def test_bug3_probe_finalize_tags_aclrt_event_note(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    reg_dir = test_runs.registry_dir(ws)
    reg_dir.mkdir(parents=True, exist_ok=True)
    req_id = "f" * 32
    log_path = reg_dir / f"{req_id}.log"
    log_path.write_text(json.dumps({
        "run_id": "e" * 32,
        "exit_code": 0,
        "level": "smoke",
        "formal": False,
        "digest": {"level": "smoke", "formal": False, "timing": {"source": "event_warm", "cases": {"01": {"min_us": 18.0}}}},
    }) + "\n", encoding="utf-8")
    rec = {
        "request_id": req_id, "problem": "Op", "sha": "a" * 40, "level": "probe",
        "cases": ["01"], "build_only": False, "status": "running", "log": str(log_path),
    }
    test_runs._write(ws, rec)
    settled = test_runs._finalize(ws, rec, returncode=0)
    assert settled["formal"] is False
    assert settled["digest"]["timing"]["timing_source"] == "aclrtEvent"
    assert "msprof" in settled["digest"]["timing"]["timer_note"]
