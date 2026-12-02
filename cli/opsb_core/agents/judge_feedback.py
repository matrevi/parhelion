"""Compute strategic events from paid judge receipts at a common score epoch."""
from __future__ import annotations

import json
import math
import re

from .. import config as _cfg


def _presubmission_reports(ws, row):
    title, sha = row["title"], row.get("sha") or ""
    reports = {}
    cutoff = _cfg.parse_iso(row.get("submitted_at"))
    if cutoff and re.fullmatch(r"[0-9a-f]{40}", sha) and title not in (".", "..") and "/" not in title:
        folder = ws / "results" / title / sha
        for path in sorted(folder.glob("bench-runs/*/report.json")):
            run = _cfg.read_json(path, {})
            if not isinstance(run, dict):
                continue
            stamp = _cfg.parse_iso(run.get("finished_at"))
            if (not stamp or not stamp.tzinfo or not cutoff.tzinfo or stamp > cutoff or run.get("title") != title or run.get("sha") != sha
                    or run.get("run_id") != path.parent.name):
                continue
            group = "formal" if run.get("formal") else "experiment"
            if group not in reports or stamp > reports[group][0]:
                reports[group] = stamp, run, path
    return reports


def calibration_evidence(ws, row):
    """Pair a receipt with immutable reports that existed when that SHA was submitted."""
    reports = _presubmission_reports(ws, row)
    data = {k: row[k] for k in ("submission_id", "title", "sha", "submitted_at", "status", "score",
            "cases_passed", "cases_total", "estimated_score", "predicted_score",
            "public_times_us", "public_tbest_us") if k in row}
    data["local"] = {}
    artifacts = []
    for group, (_, run, path) in reports.items():
        ref = str(path.relative_to(ws))
        artifacts.append(ref)
        data["local"][group] = {"report": ref, "run_id": run["run_id"], "finished_at": run["finished_at"], "summary": run.get("summary"),
            "timing_source": run.get("timing_source"), "timing_score_eligible": run.get("timing_score_eligible"),
            "failed_cases": [c.get("id") for c in run.get("cases", []) if c.get("status") not in ("PASS", "NOT_RUN")]}
    if not reports:
        data["local_evidence_status"] = "No matching pre-submission case report"
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")), artifacts


def _positive_time(value):
    return float(value) if type(value) in (int, float) and value > 0 and math.isfinite(value) else None


def build_receipt_board_payload(ws, row):
    """Compare official timings to the matching pre-submission report and published board."""
    from scheduler import case_map, judge_cases, receipts

    title, sid = row["title"], row["submission_id"]
    sha, status = row.get("sha") or "", row["status"]
    rows = receipts.load(ws, title)
    order = judge_cases.roster(ws, title, [*rows, row])
    online = receipts.case_times(row)
    explicit = row.get("case_times_us")
    if isinstance(explicit, dict):
        online = {**online, **{str(key): _positive_time(value) for key, value in explicit.items()}}
    for case in row.get("case_results") or []:
        if isinstance(case, dict) and (key := case.get("testcase_id") or case.get("case_id") or case.get("id")):
            online.setdefault(str(key), _positive_time(case.get("time_us", case.get("online_us"))))
    public = row.get("public_times_us") or (explicit if isinstance(explicit, list) else [])
    timed = [key for key in order["keys"] if key not in order["untimed"]]
    if not online and isinstance(public, list):
        keys = timed if receipts.is_pass(row) and timed else [judge_cases.position_key(i) for i in range(len(public))]
        online = dict(zip(keys, public))
    tbest = receipts.case_tbest(row)
    if timed and (public_best := row.get("public_tbest_us")):
        tbest = {**dict(zip(timed, public_best)), **tbest}
    board, observed_at = judge_cases.live_board(ws, title)
    board_times = board.get("our_public_times_us") or []
    board_best = dict(zip(timed, board_times)) if len(board_times) == len(timed) else {}
    if len(board.get("tbest") or []) == len(timed):
        tbest = {**dict(zip(timed, board.get("tbest") or [])), **tbest}

    _, report, report_path = _presubmission_reports(ws, row).get("formal", (None, {}, None))
    mapping = case_map.mapped_pairs(_cfg.read_json(case_map.map_path(ws, title), {}))
    local = {}
    for case in report.get("cases", []):
        if not isinstance(case, dict):
            continue
        key = str(case.get("id") or "")
        official = str(case.get("judge_testcase_id") or mapping.get(key) or key)
        for field in ("profiler_min_us", "event_min_us", "device_us"):
            if official and (value := _positive_time(case.get(field))) is not None:
                local[official] = value
                break

    per_case, alerts = [], []
    for key in dict.fromkeys([*online, *tbest, *board_best]):
        measured, same_sha = _positive_time(online.get(key)), local.get(key)
        ratio = measured / same_sha if measured is not None and same_sha is not None else None
        drift = ratio is not None and (ratio > 2.5 or ratio < 0.4)
        per_case.append({"case_id": key, "online_us": measured, "same_sha_local_us": same_sha,
                         "drift_ratio": ratio, "board_best_us": _positive_time(board_best.get(key)),
                         "tbest_us": _positive_time(tbest.get(key)), "drift_alert": drift})
        if drift:
            alerts.append(key)
    score = receipts.official_score(row)
    comparisons = sum(case["drift_ratio"] is not None for case in per_case)
    body = f"{title} {sha[:7]} · {status} · score {score} · submission {sid}"
    if comparisons:
        body += f" · {comparisons} same-SHA timing pairs"
    if alerts:
        examples = [f"{case['case_id']} {case['drift_ratio']:.2f}×"
                    for case in per_case if case["drift_alert"]][:5]
        body += " · DRIFT_ALERT: " + ", ".join(examples) + " online/local"
    return body, {"submission_id": sid, "sha": sha, "status": status, "score": score,
                  "local_report": str(report_path.relative_to(ws)) if report_path else None,
                  "board_observed_at": observed_at, "drift_alerts": alerts, "per_case": per_case}


def receipt_stamp(row):
    return _cfg.parse_iso(row.get("submitted_at") or row.get("finished_at"))


def _ordered_receipts(rows):
    """Terminal receipts (one per submission) oldest first, as ``(stamp, row)``."""
    import sys
    if str(_cfg.SUPERVISOR_ROOT) not in sys.path:
        sys.path.insert(0, str(_cfg.SUPERVISOR_ROOT))
    from scheduler import receipts as _receipts

    ordered = []
    for row in _receipts.canonical(list(rows)):
        stamp = receipt_stamp(row)
        if stamp and _receipts.judged(row):
            ordered.append((stamp, row))
    return sorted(ordered, key=lambda item: (item[0], str(item[1]["submission_id"])))


def epoch_gains(rows, gamma):
    """``{submission_id: (gain, prior)}``: each scored receipt against the best earlier score at its epoch.

    Same arithmetic as the breakthrough test of ``judge_feedback`` (``score * gamma - prior``), so the
    ledger's verdicts on hypotheses and the platform's breakthrough events use one gain.
    """
    from scheduler import receipts as _receipts
    from scheduler.estimator import ScoreEstimator

    previous, out = [], {}
    for stamp, row in _ordered_receipts(rows):
        score = _receipts.official_score(row)
        if score is None:
            continue
        prior = max((ScoreEstimator.discount_draw_to_contemporary(s, ts, gamma, stamp) for ts, s in previous),
                    default=0.0)
        previous.append((stamp, score))
        out[row["submission_id"]] = (round(score * gamma - prior, 2), round(prior, 2))
    return out


def judge_feedback(rows, threshold, gamma):
    import sys
    if str(_cfg.SUPERVISOR_ROOT) not in sys.path:
        sys.path.insert(0, str(_cfg.SUPERVISOR_ROOT))
    from scheduler import receipts as _receipts
    from scheduler.estimator import ScoreEstimator

    ordered = _ordered_receipts(rows)
    previous = []
    last_rotation = 0
    for stamp, row in ordered:
        score = _receipts.official_score(row)

        def peak(history):
            return max((ScoreEstimator.discount_draw_to_contemporary(s, ts, gamma, stamp) for ts, s in history),
                       default=0.0)
        prior = peak(previous)
        paid_val = score if score is not None else 0.0
        previous.append((stamp, paid_val))
        events = []
        if score is not None and row["status"] == "Pass" and score * gamma - prior > threshold:
            events.append(("breakthrough", "Review the measured gain and delegate a reusable KB entry with evidence."))
        if len(previous) - last_rotation >= 6 and peak(previous[-6:]) - peak(previous[:-6]) <= threshold:
            # 4.3 P26 item 6: the strategic message carries the call the orchestrator would otherwise have
            # to assemble by hand. Auto-replacement (off by default, 00-PLAN D4) uses the same event.
            title = str(row.get("title") or "").strip().replace('"', "")
            call = f' Executable: parhelion_sprint_start(replace=["{title}"]).' if title else ""
            events.append(("stagnation", "Summarize the last six paid attempts and assign a new worker an "
                                         f"orthogonal direction.{call}"))
            last_rotation = len(previous)
        yield row, events
