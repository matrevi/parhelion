"""Account quota, cooldown and inflight projections for status and submission dispatch."""
from __future__ import annotations

import datetime as _dt
import math
from pathlib import Path
from typing import Any

from ..config import (
    DEFAULT_CONFIG, DEFAULT_DIFFICULTIES, ConfigRepository, parse_iso, read_json, read_jsonl, utc_now,
)
from .auth_service import list_judge_accounts
from .inflight_io import inflight_file_for, inflight_pid, live_inflight
from .judge_quota import BEIJING_TZ, judge_cooldown_remaining, read_quota
from .sync_reconciler import collapse_reconciled_outcomes

MIN_RATE_GAP_SEC = DEFAULT_CONFIG["scheduler"]["rate_limit_gap_sec"]


def read_submission_receipt(path: Path) -> dict[str, Any] | None:
    data = read_json(path)
    if not isinstance(data, dict) or not data.get("submission_id"):
        return None
    submitted = parse_iso(data.get("submitted_at"))
    if submitted is None:
        return None
    return {
        "title": path.parents[1].name,
        "sha": data.get("validated_commit") or path.parent.name,
        "submission_id": str(data["submission_id"]),
        "account_id": str(data.get("account_id") or ""),
        "user_id": str(data.get("user_id") or ""),
        "submitted_epoch": submitted.timestamp(),
    }


def scan_submission_receipts(workspace: Path) -> list[dict[str, Any]]:
    return [
        receipt
        for path in (workspace / "results").glob("*/*/submission-receipt.json")
        if (receipt := read_submission_receipt(path)) is not None
    ]


def receipt_account(receipt: dict[str, Any], by_id: dict[str, dict[str, Any]],
                    by_uid: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Match a registered account, then its Judge user ID, then the primary slot."""
    return (by_id.get(receipt.get("account_id") or "") or by_uid.get(receipt.get("user_id") or "")
            or by_id.get("primary") or {})


def account_cooldown(now: float, last_submit: float, gap: int, judge_wait: int) -> tuple[float, int]:
    end = max(last_submit + gap if last_submit else 0, now + judge_wait if judge_wait else 0)
    return end, max(0, math.ceil(end - now))


def project_account_slots(
    workspace: Path,
    accounts: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
    outcomes: list[dict[str, Any]],
    *,
    now: _dt.datetime,
    gap_sec: int,
    daily_limit: int,
    detailed: bool = False,
) -> tuple[list[dict[str, Any]], float, int]:
    """Return account slots, latest upload epoch and the rolling 24h fallback count."""
    by_id = {str(a["id"]): a for a in accounts}
    by_uid = {str(a["user_id"]): a for a in accounts if a.get("user_id")}
    last_upload = dict.fromkeys(by_id, 0.0)
    today: dict[str, set[str]] = {aid: set() for aid in by_id}
    day_start = now.astimezone(BEIJING_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    now_epoch = now.timestamp()
    latest = 0.0
    receipt_ids = set()
    for receipt in receipts:
        aid = str(receipt_account(receipt, by_id, by_uid).get("id") or "primary")
        epoch = float(receipt["submitted_epoch"])
        sid = str(receipt["submission_id"])
        receipt_ids.add(sid)
        latest = max(latest, epoch)
        if aid in last_upload:
            last_upload[aid] = max(last_upload[aid], epoch)
            if epoch >= day_start:
                today[aid].add(sid)

    rolling_used = 0
    for row in outcomes:
        sid = str(row.get("submission_id") or "")
        if not sid or row.get("status") in ("rejected", "skipped", "duplicate"):
            continue
        submitted = parse_iso(row.get("submitted_at") or row.get("finished_at"))
        if submitted is None:
            continue
        epoch = submitted.timestamp()
        rolling_used += epoch >= now_epoch - 86400
        if sid in receipt_ids:
            continue
        latest = max(latest, epoch)
        aid = str(row.get("account_id") or "primary")
        if aid not in by_id:
            aid = "primary"
        if aid in last_upload:
            last_upload[aid] = max(last_upload[aid], epoch)
            if epoch >= day_start:
                today[aid].add(sid)

    observed_wait = judge_cooldown_remaining(workspace)
    observed_quota = read_quota(workspace) or {}
    slots = []
    for account in accounts:
        aid = str(account["id"])
        ends, remaining_wait = account_cooldown(now_epoch, last_upload[aid], gap_sec, observed_wait)
        inflight = live_inflight(inflight_file_for(aid))
        used = len(today[aid])
        if aid == "primary":
            used = max(used, int(observed_quota.get("used") or 0))
        remaining = max(0, daily_limit - used)
        slot = {
            "id": aid,
            "label": str(account.get("label") or aid),
            "user_id": account.get("user_id"),
            "session_file": str(account.get("session_file") or ""),
            "logged_in": bool(account.get("logged_in")),
            "enabled": bool(account.get("enabled", True)),
            "cooldown_ends_epoch": round(ends, 2),
            "cooldown_remaining_sec": remaining_wait,
            "used_today": used,
            "daily_limit": daily_limit,
            "remaining_today": remaining,
            "quota_exhausted": remaining <= 0,
            "phase": str(inflight.get("phase") or "packaging") if inflight else "idle",
            "active_title": inflight.get("title") if inflight else None,
            "active_sha": inflight.get("sha") if inflight else None,
        }
        if detailed:
            slot.update(account_hint=str(account.get("account_hint") or ""), worker_pid=inflight_pid(inflight))
        slots.append(slot)

    return slots, latest, rolling_used


def compute_account_slots(
    workspace: Path,
    outcome_rows: list[dict[str, Any]] | None = None,
    gap_sec: int | None = None,
    daily_limit: int = 50,
    *,
    receipts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Read the current account state for dispatch or a cold snapshot."""
    if gap_sec is None:
        gap_sec = int(ConfigRepository.load().get("scheduler", {}).get("rate_limit_gap_sec", MIN_RATE_GAP_SEC))
    if outcome_rows is None:
        outcome_rows = read_jsonl(workspace / "results" / "submit-queue-outcome.jsonl")
    if receipts is None:
        receipts = scan_submission_receipts(workspace)
    slots, _, _ = project_account_slots(
        workspace, list_judge_accounts(), receipts, collapse_reconciled_outcomes(outcome_rows),
        now=utc_now(), gap_sec=gap_sec, daily_limit=daily_limit, detailed=True,
    )
    return slots


def compute_effective_closing_reserve(
    problems_out: list[dict[str, Any]],
    min_reserve: int,
    noise_floor: float,
) -> int:
    """Compute dynamic closing reserve matching `scheduler/gate.py` formula."""
    targets = 0
    for p in problems_out:
        b_sha = str(p.get("best_sha") or "")
        if not b_sha:
            continue
        cur = float(p.get("current_score") or 0.0)
        best = float(p.get("best_score") or 0.0)
        act = str(p.get("active_sha") or "")
        if cur > 0.0 and act and b_sha[:7] == act[:7]:
            continue
        if cur <= 0.0 or (best - cur) >= noise_floor:
            targets += 1
    cap = max(12, int(min_reserve))
    return min(cap, max(int(min_reserve), targets + (1 if targets else 0)))


def build_inflight_queue_items(
    pipeline: dict[str, Any],
    prob_map: dict[str, dict[str, Any]],
    queue_rows: list[dict[str, Any]],
    exp_map: dict[tuple[str, str], str],
    now_iso: str,
) -> list[dict[str, Any]]:
    """Convert `pipeline.active_submissions` into `kind='inflight'` queue items for `opsb queue list`."""
    out: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    q_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    for q in queue_rows:
        qt, qs = str(q.get("title") or ""), str(q.get("sha") or "")
        if qt and qs:
            q_lookup[(qt, qs[:7])] = q

    for act in pipeline.get("active_submissions") or []:
        t = str(act.get("title") or "").strip()
        sha = str(act.get("sha") or "").strip()
        s7 = str(act.get("short_sha") or sha[:7]).strip()
        if not t:
            continue
        key = (t, s7)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)

        p_obj = prob_map.get(t, {})
        cur_sc = float(p_obj.get("current_score") or 0.0)
        diff = int(p_obj.get("difficulty") or DEFAULT_DIFFICULTIES.get(t, 2))
        q_rec = q_lookup.get(key) or {}
        est_raw = q_rec.get("estimated_score")
        est_sc = round(float(est_raw), 2) if isinstance(est_raw, (int, float)) else None
        phase = str(act.get("phase") or "judging")
        r_status = str(act.get("remote_status") or phase)
        acc_label = str(act.get("account_label") or act.get("account_id") or "主账号")
        jid = act.get("remote_judge_id")
        detail = f"{acc_label}" + (f" · #{jid}" if jid else "")
        started_ep = act.get("started_epoch")
        queued_at = (
            _dt.datetime.fromtimestamp(float(started_ep), tz=_dt.timezone.utc).isoformat()
            if isinstance(started_ep, (int, float)) and started_ep > 0
            else str(q_rec.get("queued_at") or now_iso)
        )
        out.append(
            {
                "id": f"live-{t}-{s7.lower()}" if s7 else str(act.get("id") or f"live-{t}"),
                "kind": "inflight",
                "title": t,
                "difficulty": diff,
                "sha": sha or s7,
                "short_sha": s7,
                "note": str(q_rec.get("note") or f"{acc_label} · {r_status}"),
                "detail": detail,
                "submission_id": act.get("remote_submission_id"),
                "queued_at": queued_at,
                "finished_at": None,
                "badge": "JUDGING",
                "raw_status": r_status,
                "phase": phase,
                "account_id": act.get("account_id"),
                "account_label": acc_label,
                "remote_judge_id": jid,
                "elapsed_sec": int(act.get("elapsed_sec") or 0),
                "current_score": cur_sc,
                "prior_score": cur_sc,
                "estimated_score": est_sc,
                "actual_score": None,
                "delta_score": None,
                "breakthrough_delta": None,
                "is_breakthrough": False,
                "experience_id": exp_map.get((t, s7)),
                "baseline_pass_sha": None,
                "wspt_priority": 9999.0,
                "gates": {
                    "safety_ok": True,
                    "noise_ok": True,
                    "circuit_ok": True,
                    "dispatch_ok": True,
                    "evaluated": True,
                    "all_pass": True,
                    "delta_expected": round((est_sc - cur_sc), 2) if est_sc is not None else 0.0,
                    "wspt_score": 0.0,
                },
                "can_approve": False,
                "can_skip": False,
                "can_restore": False,
            }
        )
    return out
