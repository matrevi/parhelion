"""Read-only recovery of an ambiguous restore submission against isolated Judge data."""
from __future__ import annotations

import fcntl
import json
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import pytest

from opsb_core.config import read_jsonl
from opsb_core.services import restore_receipts as recovery
from runtime.judge.project_files import submission_file_hashes


def test_recovery_independent_of_sync_and_submission_entrypoints():
    from scripts.architecture_audit import import_edges, reachable

    imports = reachable(import_edges(), "opsb_core.services.restore_receipts")
    assert "opsb_core.services.sync_reconciler" not in imports
    assert "opsb_core.services.submit_runner" not in imports


TITLE = "Demo"
SHA = "a" * 39 + "1"
NEIGHBOR = "a" * 39 + "2"
QUEUED_AT = "2026-12-01T09:00:00+08:00"
SAME_INSTANT = "2026-12-01T01:00:00Z"
PAST = "2026-12-01T00:59:59Z"
SID = "new-sid"
BASE = "https://isolated.invalid"
FILES = [{"path": "kernel.asc", "content": "main\n"}, {"path": "kernel.h", "content": "header\n"}]
HISTORY = "/api/submissions/user/uid-a/problem/p"


def _json(path: Path, value) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


@dataclass
class Attempt:
    workspace: Path
    path: Path
    marker: dict

    @property
    def receipt(self):
        return self.path.with_name("submission-receipt.json")

    @property
    def journal(self):
        return self.workspace / "results/submit-queue-outcome.jsonl"

    def recover(self, fetch) -> bool:
        return recovery.recover_receipt(self.workspace, self.path, self.marker, fetch, 0.1)


@pytest.fixture
def attempt(tmp_path, monkeypatch) -> Attempt:
    workspace = tmp_path / "contest"
    path = workspace / "results" / TITLE / SHA / "restore-attempt.json"
    path.parent.mkdir(parents=True)
    _json(workspace / "opsb.workspace.json", {"problems": [{"title": TITLE, "problem_id": "p"}]})
    claim = {"title": TITLE, "sha": SHA, "queued_at": QUEUED_AT, "intent": "restore",
             "agent_id": "exact-seat", "note": "restore prior winner", "expected_gain": 4}
    neighbour = {**claim, "sha": NEIGHBOR, "agent_id": "different-seat"}
    newer = {**claim, "queued_at": "2026-12-01T01:01:00Z", "agent_id": "later-seat"}
    (workspace / "results/submit-queue.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in (claim, neighbour, newer)), encoding="utf-8",
    )
    marker = {"account_id": "team", "queued_at": QUEUED_AT, "user_id": "uid-a", "base_url": BASE,
              "problem_id": "p", "file_hashes": submission_file_hashes(FILES)}
    _json(path, marker)
    session_path = tmp_path / "session.json"
    _json(session_path, {"base_url": BASE, "user_id": "uid-a", "cookies": [{"name": "fake", "value": "cookie"}]})
    accounts = [{"id": "primary", "session_file": str(tmp_path / "other.json")},
                {"id": "team", "enabled": False, "logged_in": False, "quota_exhausted": True,
                 "session_file": str(session_path)}]
    monkeypatch.setattr(recovery, "list_judge_accounts", lambda: accounts)
    return Attempt(workspace, path, marker)


def _fetch(*, history=None, files=None, detail_fields=None):
    if history is None:
        history = [{"_id": "old-sid", "create_time": PAST}, {"_id": SID, "create_time": SAME_INSTANT}]
    if files is None:
        files = [{**row, "content": row["content"].replace("\n", "\r\n")} for row in FILES]

    def fake(base, cookie, route, *, timeout):
        assert base == BASE and cookie == "fake=cookie" and timeout == 0.1
        if route == HISTORY:
            return {"data": history}
        sid = route.removeprefix("/api/submissions/")
        assert sid != "old-sid"
        return {"data": {"_id": sid, "user_id": "uid-a", "problem_id": "p",
                         "status": "Judging", "files": files, **(detail_fields or {})}}

    return Mock(side_effect=fake)


@pytest.mark.parametrize("legacy", [False, True])
def test_recovers_exact_claim_from_original_session_even_when_slot_cannot_submit(attempt, legacy):
    if legacy:
        attempt.marker = {key: attempt.marker[key] for key in ("queued_at", "account_id")}
        _json(attempt.path, attempt.marker)
        _json(attempt.path.with_name("submission-manifest.json"), [
            {"path": key, "sha256": value} for key, value in submission_file_hashes(FILES).items()
        ])
    assert recovery.pending_attempts(attempt.workspace) == [(attempt.path, attempt.marker)]
    from opsb_core.services.orphan_receipts import find_orphan_receipts
    fetch = _fetch()

    assert attempt.recover(fetch)

    receipt = json.loads(attempt.receipt.read_text())
    assert recovery.parse_iso(receipt.pop("recovered_at")).tzinfo is not None
    assert receipt == {"existing": True, "submission_id": SID, "validated_commit": SHA, "intent": "restore",
                       "queued_at": QUEUED_AT, "account_id": "team", "user_id": "uid-a",
                       "status": "Judging", "submitted_at": SAME_INSTANT}
    assert not attempt.path.exists() and not attempt.journal.exists()
    # The receipt is handed off to the existing settle-by-SID path with the exact seat metadata.
    queue_rows = read_jsonl(attempt.workspace / "results/submit-queue.jsonl")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("opsb_core.services.orphan_receipts._account_labels_map", lambda: {"team": "Team"})
        rows = find_orphan_receipts(attempt.workspace, [], set(), max_age_hours=0, queue_rows=queue_rows)
    assert len(rows) == 1 and rows[0]["agent_id"] == "exact-seat" and rows[0]["queued_at"] == QUEUED_AT
    fetch.reset_mock()
    assert not attempt.recover(fetch)
    fetch.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("account_id", "unknown"), ("user_id", "reassigned"), ("base_url", "https://different.invalid"),
    ("problem_id", "other"), ("file_hashes", {}),
])
def test_no_read_without_matching_account_and_payload_proof(attempt, field, value):
    attempt.marker[field] = value
    _json(attempt.path, attempt.marker)
    fetch = _fetch()
    assert not attempt.recover(fetch)
    fetch.assert_not_called()
    assert attempt.path.exists() and not attempt.receipt.exists()


@pytest.mark.parametrize("case", ["wrong source", "extra source", "old", "zero", "multiple", "wrong detail owner"])
def test_nonunique_or_mismatching_judge_evidence_does_not_promote(attempt, case):
    options = {}
    if case == "wrong source":
        options["files"] = [{**row, "content": "other"} for row in FILES]
    elif case == "extra source":
        options["files"] = [*FILES, {"path": "other.cpp", "content": "extra"}]
    elif case == "old":
        options["history"] = [{"_id": "old-sid", "create_time": PAST}]
    elif case == "zero":
        options["history"] = []
    elif case == "multiple":
        options["history"] = [{"_id": sid, "create_time": SAME_INSTANT} for sid in (SID, "another-sid")]
    else:
        options["detail_fields"] = {"user_id": "uid-b"}
    fetch = _fetch(**options)
    assert not attempt.recover(fetch)
    assert attempt.path.exists() and not attempt.receipt.exists()
    if case in ("old", "zero"):
        assert fetch.call_count == 1


def test_publishing_never_clobbers_replaced_marker_or_active_uploader(attempt):
    def replacing_fetch(*args, **kwargs):
        if args[2] != HISTORY:
            _json(attempt.path, {**attempt.marker, "queued_at": "2026-12-01T10:00:00+08:00"})
        return fake(*args, **kwargs)

    fake = _fetch()
    assert not attempt.recover(replacing_fetch)
    assert not attempt.receipt.exists()
    assert json.loads(attempt.path.read_text())["queued_at"] != QUEUED_AT

    _json(attempt.path, attempt.marker)
    dispatch_path = attempt.workspace / "results/.submit-dispatch.lock"
    with dispatch_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert not attempt.recover(fake)
    assert attempt.path.exists() and not attempt.receipt.exists()
    assert attempt.recover(fake)


def test_locally_saved_receipt_binds_unbound_judge_history_without_credentials(attempt):
    _json(attempt.receipt, {
        "submission_id": SID, "validated_commit": SHA, "intent": "restore", "submitted_at": SAME_INSTANT,
        "queued_at": QUEUED_AT, "account_id": "team", "user_id": "uid-a",
    })
    old = {"title": TITLE, "sha": SHA, "source": "judge-history", "status": "Pass", "score": 83.75,
           "submission_id": SID, "submitted_at": SAME_INSTANT, "account_id": "primary"}
    attempt.journal.write_text(json.dumps(old) + "\n")
    fetch = _fetch()

    assert attempt.recover(fetch)
    assert not attempt.path.exists()
    previous, correction = read_jsonl(attempt.journal)
    assert previous == old
    assert correction["score"] == 83.75
    assert correction["submission_id"] == SID
    assert correction["queued_at"] == QUEUED_AT
    assert correction["agent_id"] == "exact-seat"
    assert correction["account_id"] == "team"

    # A crash after publishing the row and before removing the marker is harmless.
    _json(attempt.path, attempt.marker)
    assert not attempt.recover(fetch)
    assert not attempt.path.exists() and len(read_jsonl(attempt.journal)) == 2
    fetch.assert_not_called()


@pytest.mark.parametrize("collision", ["same sid other claim", "same claim other sid", "same sid other SHA", "other receipt"])
def test_conflicting_sid_attribution_stays_unresolved(attempt, collision):
    row = {"title": TITLE, "sha": SHA, "status": "Pass", "submission_id": SID, "queued_at": QUEUED_AT,
           "account_id": "team", "intent": "restore", "score": 80}
    if collision == "same sid other claim":
        row["queued_at"] = PAST
    elif collision == "same claim other sid":
        row["submission_id"] = "another-sid"
    elif collision == "same sid other SHA":
        row["sha"] = NEIGHBOR
    if collision == "other receipt":
        other_receipt = attempt.path.parent.parent / NEIGHBOR / attempt.receipt.name
        other_receipt.parent.mkdir()
        _json(other_receipt, {"submission_id": SID, "validated_commit": NEIGHBOR})
    else:
        attempt.journal.write_text(json.dumps(row) + "\n")

    assert not attempt.recover(_fetch())
    assert attempt.path.exists() and not attempt.receipt.exists()


def test_enqueued_timestamp_and_full_sha_are_both_required_before_history_read(attempt):
    path = attempt.workspace / "results/submit-queue.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in read_jsonl(path)
                            if row["sha"] != SHA or row["queued_at"] != QUEUED_AT))
    fetch = _fetch()

    assert not attempt.recover(fetch)
    fetch.assert_not_called()
    assert attempt.path.exists() and not attempt.receipt.exists()


def test_an_unsettled_older_receipt_is_preserved_until_its_sid_is_durable(attempt):
    old = {"validated_commit": SHA, "submission_id": "old-accepted", "submitted_at": PAST}
    _json(attempt.receipt, old)
    row = {"title": TITLE, "sha": SHA, "submission_id": old["submission_id"], "status": "Running"}
    attempt.journal.write_text(json.dumps(row) + "\n")

    assert not attempt.recover(_fetch())
    assert json.loads(attempt.receipt.read_text()) == old

    with attempt.journal.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({**row, "status": "Pass"}) + "\n")
    assert attempt.recover(_fetch())
    assert json.loads(attempt.receipt.read_text())["submission_id"] == SID
    assert len(read_jsonl(attempt.journal)) == 2


@pytest.mark.parametrize("competing_cutoff,competing_account,ambiguous", [
    (QUEUED_AT, "team", True),
    (QUEUED_AT, "same-user-other-slot", True),
    ("2026-12-01T01:00:01Z", "team", False),
])
def test_same_payload_on_another_sha_needs_an_unambiguous_acceptance(
    attempt, competing_cutoff, competing_account, ambiguous,
):
    competing = attempt.path.parent.parent / NEIGHBOR / attempt.path.name
    competing.parent.mkdir()
    marker = {**attempt.marker, "queued_at": competing_cutoff, "account_id": competing_account}
    _json(competing, marker)
    fetch = _fetch()

    assert attempt.recover(fetch) is not ambiguous
    if ambiguous:
        assert not recovery.recover_receipt(attempt.workspace, competing, marker, fetch, 0.1)
    assert competing.exists()
    assert attempt.path.exists() is ambiguous
    assert attempt.receipt.exists() is not ambiguous


def test_exact_local_receipt_can_be_recovered_for_age_limited_orphan_discovery(attempt):
    saved = {
        "submission_id": SID, "validated_commit": SHA, "intent": "restore", "submitted_at": SAME_INSTANT,
        "queued_at": QUEUED_AT, "account_id": "team", "user_id": "uid-a",
    }
    _json(attempt.receipt, saved)
    fetch = _fetch()

    assert attempt.recover(fetch)
    result = json.loads(attempt.receipt.read_text())
    assert recovery.parse_iso(result.pop("recovered_at")).tzinfo is not None
    assert result == saved
    assert not attempt.path.exists()
    fetch.assert_not_called()
