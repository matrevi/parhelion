"""Discover Judge receipts for already-attempted restore claims using read-only history."""
from __future__ import annotations

import fcntl
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from ..config import ensure_scheduler_path, parse_iso, read_json, read_jsonl, utc_now
from .auth_service import list_judge_accounts, read_cookie_session

_ATTEMPT = "restore-attempt.json"
_RECEIPT = "submission-receipt.json"
_PROOF_FIELDS = {"user_id", "base_url", "problem_id", "file_hashes"}
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ACCOUNT = re.compile(r"[A-Za-z0-9_-]+")


def _timestamp(value: Any) -> datetime | None:
    stamp = parse_iso(value)
    return stamp if stamp is not None and stamp.tzinfo is not None else None


def _valid_marker(path: Path, marker: Any) -> bool:
    return bool(
        isinstance(marker, dict)
        and _SHA.fullmatch(path.parent.name)
        and _timestamp(marker.get("queued_at"))
        and isinstance(marker.get("account_id"), str) and _ACCOUNT.fullmatch(marker["account_id"])
    )


def pending_attempts(workspace: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Return readable attempt markers in oldest-claim order."""
    found = []
    for path in (workspace / "results").glob(f"*/*/{_ATTEMPT}"):
        marker = read_json(path)
        if _valid_marker(path, marker):
            found.append((path, marker))
    return sorted(found, key=lambda item: (_timestamp(item[1]["queued_at"]), str(item[0])))


def _queue_claim(results: Path, title: str, sha: str, queued_at: str) -> dict[str, Any] | None:
    return next((
        row for row in reversed(read_jsonl(results / "submit-queue.jsonl"))
        if isinstance(row, dict) and row.get("title") == title
        and str(row.get("sha") or "").lower() == sha and row.get("queued_at") == queued_at
        and str(row.get("intent") or "").strip().lower() == "restore"
    ), None)


def _payload_hashes(path: Path, marker: dict[str, Any]) -> dict[str, str] | None:
    if marker.keys() & _PROOF_FIELDS:
        hashes = marker.get("file_hashes")
    else:
        manifest = read_json(path.with_name("submission-manifest.json"))
        if not isinstance(manifest, list) or not all(
            isinstance(item, dict) and isinstance(item.get("path"), str) for item in manifest
        ):
            return None
        hashes = {item["path"]: item.get("sha256") for item in manifest}
        if len(hashes) != len(manifest):
            return None
    if not isinstance(hashes, dict) or not hashes or any(
        not isinstance(name, str) or not name or not isinstance(value, str) or not _DIGEST.fullmatch(value)
        for name, value in hashes.items()
    ):
        return None
    return hashes


def _body(payload: Any) -> Any:
    return payload.get("data", payload) if isinstance(payload, dict) else payload


def _judge_receipt(workspace: Path, path: Path, marker: dict[str, Any], hashes: dict[str, str],
                   fetch: Callable[..., Any], timeout: float) -> dict[str, Any] | None:
    from runtime.judge.project_files import submission_file_hashes
    from scheduler.parhelion_paths import judge_problem_id

    problem_id = judge_problem_id(workspace, path.parent.parent.name)
    if not problem_id:
        return None
    aid = marker["account_id"]
    account = next((item for item in list_judge_accounts() if item.get("id") == aid), {})
    session_path = str(account.get("session_file") or "")
    session = read_cookie_session(Path(session_path)) if session_path else None
    if not session:
        return None
    base_url, cookie, user_id = session
    if not user_id or not base_url.startswith("https://"):
        return None
    if marker.keys() & _PROOF_FIELDS and (user_id, base_url, problem_id) != (
        marker.get("user_id"), marker.get("base_url"), marker.get("problem_id"),
    ):
        return None

    after = _timestamp(marker["queued_at"])
    history = _body(fetch(
        base_url, cookie, f"/api/submissions/user/{quote(user_id, safe='')}/problem/{quote(problem_id, safe='')}",
        timeout=timeout,
    ))
    if not isinstance(history, list):
        return None
    matches: dict[str, dict[str, Any]] = {}
    checked: dict[str, datetime] = {}
    for item in history:
        if not isinstance(item, dict) or (submitted := _timestamp(item.get("create_time"))) is None:
            return None
        if submitted < after:
            continue
        sid = item.get("_id")
        if not isinstance(sid, str) or not sid.strip():
            return None
        if sid in checked:
            if checked[sid] != submitted:
                return None
            continue
        checked[sid] = submitted
        detail = _body(fetch(base_url, cookie, f"/api/submissions/{quote(sid, safe='')}", timeout=timeout))
        if not isinstance(detail, dict) or not isinstance(detail.get("files"), list):
            return None
        for field, expected in (("_id", sid), ("user_id", user_id), ("problem_id", problem_id)):
            identity = detail.get(field)
            if isinstance(identity, dict):
                identity = identity.get("_id")
            if identity not in (None, "", expected):
                return None
        if submission_file_hashes(detail["files"]) == hashes:
            matches[sid] = {
                "existing": True, "submission_id": sid, "status": detail.get("status"),
                "submitted_at": item["create_time"], "validated_commit": path.parent.name,
                "account_id": aid, "user_id": user_id, "queued_at": marker["queued_at"], "intent": "restore",
            }
            if len(matches) > 1:
                return None
    return next(iter(matches.values()), None)


def _matches_marker(receipt: Any, path: Path, marker: dict[str, Any]) -> bool:
    return bool(
        isinstance(receipt, dict) and isinstance(receipt.get("submission_id"), str)
        and receipt["submission_id"].strip() and receipt.get("intent") == "restore"
        and receipt.get("validated_commit") == path.parent.name
        and receipt.get("queued_at") == marker["queued_at"] and receipt.get("account_id") == marker["account_id"]
        and ("user_id" not in marker or receipt.get("user_id") == marker["user_id"])
        and (submitted := _timestamp(receipt.get("submitted_at"))) is not None
        and submitted >= _timestamp(marker["queued_at"])
    )


def _bind_history(rows: list[dict[str, Any]], claim: dict[str, Any],
                  receipt: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    """Refuse conflicting ownership; enrich an unbound manual history row without repricing it."""
    from scheduler import receipts

    title, sha, queued_at = claim["title"], receipt["validated_commit"], claim["queued_at"]
    if not rows:
        return True, None
    aid = receipt["account_id"]
    submitted_at = _timestamp(receipt["submitted_at"])
    for row in rows:
        row_sha = str(row.get("sha") or "").lower()
        if (row.get("title") != title or (row_sha and (len(row_sha) < 7 or not sha.startswith(row_sha)))
                or row.get("user_id") not in (None, "", receipt.get("user_id"))):
            return False, None
        bound = (row.get("queued_at") == queued_at and row_sha == sha and row.get("account_id") in (None, "", aid)
                 and row.get("intent") in (None, "", "restore"))
        imported = (row.get("source") == "judge-history" and not row.get("queued_at")
                    and row.get("account_id") in (None, "", aid, "primary")
                    and _timestamp(row.get("submitted_at")) == submitted_at)
        if not (bound or imported):
            return False, None
    history = dict(receipts.canonical(rows)[0])
    if history.get("queued_at"):
        return True, None
    if history.get("account_id") != aid:
        history.pop("account_label", None)
    return True, receipts.normalize({
        **history, "title": title, "sha": sha, "queued_at": queued_at,
        "account_id": aid, "intent": "restore", "submitted_at": receipt["submitted_at"],
        **{key: claim[key] for key in ("agent_id", "note", "estimated_score", "force") if key in claim},
    })


def _overlapping_attempt(path: Path, marker: dict[str, Any], receipt: dict[str, Any],
                         hashes: dict[str, str]) -> bool:
    submitted = _timestamp(receipt["submitted_at"])
    for other in path.parent.parent.glob(f"*/{_ATTEMPT}"):
        if other == path:
            continue
        competing = read_json(other)
        if not _valid_marker(other, competing) or _timestamp(competing["queued_at"]) > submitted:
            continue
        # Registry slots can point at the same actual Judge account.
        same_account = (competing["user_id"] == receipt["user_id"] if competing.get("user_id")
                        else competing["account_id"] == marker["account_id"])
        if not same_account or _payload_hashes(other, competing) != hashes:
            continue
        if any(marker.get(key) and competing.get(key) and marker[key] != competing[key]
               for key in ("base_url", "problem_id")):
            continue
        if not _matches_marker(read_json(other.with_name(_RECEIPT)), other, competing):
            return True
    return False


def _publish(results: Path, path: Path, marker: dict[str, Any], receipt: dict[str, Any],
             hashes: dict[str, str] | None) -> bool:
    from scheduler.parhelion_paths import atomic_write_json
    from scheduler.receipts import JUDGED

    durable_outcomes = JUDGED | {"sync_error", "rejected", "duplicate"}
    with (results / ".submit-dispatch.lock").open("a") as dispatch:
        try:
            fcntl.flock(dispatch, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        with (results / ".submit-queue-io.lock").open("a") as journal:
            fcntl.flock(journal, fcntl.LOCK_EX)
            if read_json(path) != marker or (hashes is not None and _payload_hashes(path, marker) != hashes):
                return False
            claim = _queue_claim(results, path.parent.parent.name, path.parent.name, marker["queued_at"])
            if claim is None:
                return False
            receipt_path = path.with_name(_RECEIPT)
            saved = read_json(receipt_path)
            saved_exact = _matches_marker(saved, path, marker)
            outcome_path = results / "submit-queue-outcome.jsonl"
            outcomes = [row for row in read_jsonl(outcome_path) if isinstance(row, dict)]
            if saved_exact:
                if saved["submission_id"] != receipt["submission_id"]:
                    return False
                receipt = saved
            elif hashes is None or _overlapping_attempt(path, marker, receipt, hashes):
                return False
            elif receipt_path.exists():
                if not isinstance(saved, dict) or saved.get("validated_commit") != path.parent.name:
                    return False
                earlier = _timestamp(saved.get("queued_at") or saved.get("submitted_at"))
                if (earlier is None or earlier >= _timestamp(marker["queued_at"])
                        or not saved.get("submission_id")
                        or not any(row.get("submission_id") == saved["submission_id"]
                                   and row.get("status") in durable_outcomes
                                   for row in outcomes)):
                    return False
            sid = receipt["submission_id"]
            for other in results.glob(f"*/*/{_RECEIPT}"):
                if other != receipt_path:
                    other_receipt = read_json(other)
                    if isinstance(other_receipt, dict) and other_receipt.get("submission_id") == sid:
                        return False
            if any(row.get("title") == claim["title"] and row.get("queued_at") == claim["queued_at"]
                   and str(row.get("sha") or "").lower() == path.parent.name
                   and row.get("submission_id") not in (None, "", sid) for row in outcomes):
                return False
            rows = [row for row in outcomes if row.get("submission_id") == sid]
            compatible, correction = _bind_history(rows, claim, receipt)
            if not compatible:
                return False
            publish = not saved_exact or (not _timestamp(receipt.get("recovered_at"))
                                           and not any(row.get("status") in durable_outcomes for row in rows))
            if publish:
                atomic_write_json(receipt_path, {**receipt, "recovered_at": utc_now().isoformat()})
            if correction is not None:
                with outcome_path.open("a", encoding="utf-8") as out:
                    out.write(json.dumps(correction, ensure_ascii=False) + "\n")
            path.unlink()
            return publish or correction is not None


def recover_receipt(workspace: Path, path: Path, marker: dict[str, Any],
                    fetch: Callable[..., Any], timeout: float) -> bool:
    """Recover one accepted restore without running an uploader. An uncertain marker stays in place."""
    results = workspace / "results"
    if (path.name != _ATTEMPT or len(path.parents) < 3 or path.parents[2] != results
            or not _valid_marker(path, marker) or read_json(path) != marker):
        return False
    if _queue_claim(results, path.parent.parent.name, path.parent.name, marker["queued_at"]) is None:
        return False

    ensure_scheduler_path()
    receipt = read_json(path.with_name(_RECEIPT))
    if _matches_marker(receipt, path, marker):
        return _publish(results, path, marker, receipt, None)
    hashes = _payload_hashes(path, marker)
    if hashes is None:
        return False
    try:
        receipt = _judge_receipt(workspace, path, marker, hashes, fetch, timeout)
    except (KeyError, OSError, TypeError, ValueError):
        return False
    return bool(receipt and _publish(results, path, marker, receipt, hashes))
