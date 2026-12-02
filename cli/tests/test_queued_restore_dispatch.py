"""Only an active, freshly approved restore claim may repeat an official SHA."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from opsb_core.services import submit_runner as runner


TITLE = "RestoreOp"
SHA = "a" * 39 + "1"
OTHER_SHA = "a" * 39 + "2"
PAST = "2026-01-01T00:00:00Z"
QUEUED = "2026-02-01T00:00:00Z"


@pytest.fixture
def dispatch_popen(monkeypatch):
    popen = Mock(return_value=SimpleNamespace(pid=321))
    # Scope the replacement to dispatch so ledger threads keep running real Git.
    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(
        Popen=popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT,
    ))
    return popen


@pytest.fixture
def restore_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("OPSB_DISPATCH_FD", raising=False)
    monkeypatch.delenv("OPSB_START_ACK_FD", raising=False)
    results = tmp_path / "results"
    results.mkdir()
    queued = {"title": TITLE, "sha": SHA, "queued_at": QUEUED, "intent": "restore",
              "status": "queued", "agent_id": "restore-worker", "note": "restore after a loss"}
    previous = {"title": TITLE, "sha": SHA, "queued_at": PAST, "finished_at": PAST,
                "status": "Pass", "score": 60.0, "submission_id": "old-pass"}
    (results / "submit-queue.jsonl").write_text(json.dumps(queued) + "\n")
    (results / "submit-queue-outcome.jsonl").write_text(json.dumps(previous) + "\n")
    slot = dict(id="team", label="Team", phase="idle", logged_in=True, enabled=True,
                remaining_today=49, daily_limit=50, used_today=1)
    monkeypatch.setattr(runner, "compute_account_slots", lambda *_args, **_kwargs: [slot])
    monkeypatch.setattr(runner, "list_judge_accounts", lambda: [slot])
    monkeypatch.setattr(runner, "judge_cooldown_remaining", lambda _: 0)
    monkeypatch.setattr(runner, "inflight_file_for", lambda _: tmp_path / "inflight.json")
    monkeypatch.setattr(runner, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(runner, "invalidate_ttl_cache", lambda _name: None)
    monkeypatch.setattr("opsb_core.services.ranking_service.refresh_async", lambda _ws: None)
    return tmp_path, queued


@pytest.mark.parametrize("selected", [None, QUEUED])
def test_launch_binds_a_real_queued_restore_without_force(restore_workspace, dispatch_popen, selected):
    ws, queued = restore_workspace

    result = runner.spawn_jump_submit(ws / "opsb", ws, TITLE, SHA, queued["note"],
                                      enforce_operator_mutex=True, queued_at=selected)

    assert result["ok"] and result["account_id"] == "team"
    command = dispatch_popen.call_args.args[0]
    assert command[command.index("--restore-queued-at") + 1] == QUEUED
    assert "--force" not in command


@pytest.mark.parametrize("force", [False, True])
def test_unconfirmed_restore_defers_every_same_sha_upload(restore_workspace, monkeypatch, force):
    ws, queued = restore_workspace
    marker = ws / "results" / TITLE / SHA / "restore-attempt.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"queued_at": QUEUED, "account_id": "team"}))
    slots = Mock(side_effect=AssertionError("Unconfirmed restore reached account selection"))
    upload = Mock()
    monkeypatch.setattr(runner, "compute_account_slots", slots)
    monkeypatch.setattr(runner, "_submit_via_worktree", upload)

    result = runner.spawn_jump_submit(ws / "opsb", ws, TITLE, SHA, queued["note"], force=force)
    assert result["deferred"] and result["reason"] == "restore_awaiting_receipt"
    assert runner.run_worker_submit_one(ws, TITLE, SHA, queued["note"], force=force) == 4
    slots.assert_not_called()
    upload.assert_not_called()


@pytest.mark.parametrize("condition", [
    "wrong_timestamp", "different_sha", "different_intent", "completed", "reused_sid",
    "accepted_without_outcome", "sync_error", "compliance",
])
def test_historical_pass_does_not_authorize_another_claim(restore_workspace, dispatch_popen, condition):
    ws, queued = restore_workspace
    queue = ws / "results/submit-queue.jsonl"
    journal = ws / "results/submit-queue-outcome.jsonl"
    expected = QUEUED
    if condition == "wrong_timestamp":
        expected = "2026-02-01T01:00:00Z"
    elif condition == "different_sha":
        queue.write_text(json.dumps({**queued, "sha": OTHER_SHA}) + "\n")
    elif condition == "different_intent":
        queue.write_text(json.dumps({**queued, "intent": "probe"}) + "\n")
    elif condition == "accepted_without_outcome":
        receipt = ws / "results" / TITLE / SHA / "submission-receipt.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({"submission_id": "already-accepted", "validated_commit": SHA,
                                       "queued_at": QUEUED, "submitted_at": QUEUED, "intent": "restore"}))
    else:
        status = {"completed": "Pass", "sync_error": "sync_error", "compliance": "blocked_compliance",
                  "reused_sid": "sync_error"}[condition]
        stamp = QUEUED if condition in {"completed", "reused_sid"} else PAST
        row = {"title": TITLE, "sha": SHA, "queued_at": stamp, "status": status}
        if condition != "compliance":
            row["submission_id"] = "old-pass" if condition == "reused_sid" else "another-receipt"
        with journal.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    result = runner.spawn_jump_submit(ws / "opsb", ws, TITLE, SHA, queued["note"],
                                      enforce_operator_mutex=True, queued_at=expected)

    assert not result["ok"]
    dispatch_popen.assert_not_called()


@pytest.mark.parametrize("change", ["downgraded", "held", "closed_during_gate", "skip_during_gate"])
def test_worker_rechecks_gate_and_exact_claim_before_ack(restore_workspace, monkeypatch, change):
    ws, queued = restore_workspace
    upload = Mock()
    ack = Mock()
    monkeypatch.setattr(runner, "_submit_via_worktree", upload)
    monkeypatch.setattr(runner, "_ack_start", ack)

    def gate(workspace, command, args):
        assert workspace == ws and command == "evaluate"
        assert args[args.index("--intent") + 1] == "restore" and "--force" not in args
        if change in {"closed_during_gate", "skip_during_gate"}:
            skipped = change == "skip_during_gate"
            row = {"title": TITLE, "sha": SHA, "queued_at": "2026-03-01T00:00:00Z" if skipped else QUEUED,
                   "status": "skipped" if skipped else "Pass"}
            with (ws / "results/submit-queue-outcome.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n")
        return {"approved": change != "held", "intent": "exploit" if change == "downgraded" else "restore"}

    monkeypatch.setattr("opsb_core.ipc_bridge.invoke_bridge", gate)
    code = runner.run_worker_submit_one(ws, TITLE, SHA, queued["note"], account_id="team",
                                        restore_queued_at=QUEUED)

    assert code != 0
    upload.assert_not_called()
    assert not any(call.args and call.args[0] for call in ack.call_args_list)
    assert not (ws / "inflight.json").exists()


def test_restore_sync_error_keeps_the_claim_and_stops_a_retry(restore_workspace, monkeypatch, dispatch_popen):
    ws, queued = restore_workspace
    gate = Mock(return_value={"approved": True, "intent": "restore"})
    monkeypatch.setattr("opsb_core.ipc_bridge.invoke_bridge", gate)
    upload = Mock(return_value={"submission_id": "new-restore", "submitted_at": QUEUED})
    monkeypatch.setattr(runner, "_submit_via_worktree", upload)
    monkeypatch.setattr(runner, "_wait_and_fetch_score", Mock(side_effect=RuntimeError("poll interrupted")))

    code = runner.run_worker_submit_one(ws, TITLE, SHA, queued["note"], account_id="team",
                                        restore_queued_at=QUEUED)

    assert code == 0
    assert upload.call_args.kwargs.get("restore_queued_at") == QUEUED
    assert not upload.call_args.kwargs.get("force", False)
    opts = gate.call_args.args[2]
    assert opts[opts.index("--intent") + 1] == "restore" and "--force" not in opts
    journal = (ws / "results/submit-queue-outcome.jsonl").read_text().splitlines()
    old, current = map(json.loads, journal)
    assert old["submission_id"] == "old-pass"
    assert current["submission_id"] == "new-restore" and current["status"] == "sync_error"
    assert current["queued_at"] == QUEUED and current["intent"] == "restore"
    assert current["agent_id"] == queued["agent_id"] and not current.get("force")

    retry = runner.spawn_jump_submit(ws / "opsb", ws, TITLE, SHA, queued["note"],
                                     enforce_operator_mutex=True, queued_at=QUEUED)
    assert not retry["ok"]
    dispatch_popen.assert_not_called()


def test_rate_limited_restore_keeps_the_claim_pending(restore_workspace, monkeypatch):
    ws, queued = restore_workspace
    results = ws / "results"
    queue, journal = results / "submit-queue.jsonl", results / "submit-queue-outcome.jsonl"
    original = queue.read_bytes(), journal.read_bytes()
    monkeypatch.setattr("opsb_core.ipc_bridge.invoke_bridge", Mock(return_value={"approved": True, "intent": "restore"}))
    upload = Mock(side_effect=runner.SubmitRateLimited(17))
    poll = Mock()
    monkeypatch.setattr(runner, "_submit_via_worktree", upload)
    monkeypatch.setattr(runner, "_wait_and_fetch_score", poll)

    code = runner.run_worker_submit_one(ws, TITLE, SHA, queued["note"], account_id="team",
                                        restore_queued_at=QUEUED)

    assert code == 0
    assert upload.call_args.kwargs.get("restore_queued_at") == QUEUED
    poll.assert_not_called()
    assert (queue.read_bytes(), journal.read_bytes()) == original
    cooldown = json.loads((results / ".judge-cooldown.json").read_text())
    assert cooldown["reason"] == "judge 429"
