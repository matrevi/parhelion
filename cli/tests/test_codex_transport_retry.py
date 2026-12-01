import io
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opsb_core.drivers import codex_appserver


def attempt(turn, *, failed=False, message="", error_info="other", progress=(), retry_message=""):
    events = [{"id": turn, "result": {"turn": {"id": str(turn)}}}]
    for method, params in progress:
        events.append({"method": method, "params": params})
    if retry_message:
        events.append({"method": "error", "params": {"willRetry": True, "error": {"message": retry_message}}})
    if message:
        events.append({"method": "error", "params": {"error": {"message": message, "codexErrorInfo": error_info}}})
    events.append({"method": "turn/completed", "params": {"threadId": "t", "turn": {
        "id": str(turn), "status": "failed" if failed else "completed",
        "error": {"codexErrorInfo": error_info} if failed else None}}})
    return events


def client_for(events):
    wire = io.StringIO()
    return codex_appserver.CodexAppServerClient(wire, io.StringIO(
        "".join(json.dumps(e) + "\n" for e in events))), wire


@pytest.mark.parametrize(("message", "retry_message"), [
    ("workspace routing discovery failed", ""),
    ("stream closed", "responseStreamDisconnected"),
    ("stream closed", "Reconnecting 5/5"),
])
def test_empty_transient_turn_retries_once_with_original_params(monkeypatch, message, retry_message):
    sleep = Mock()
    monkeypatch.setattr(codex_appserver.time, "sleep", sleep)
    client, wire = client_for(attempt(1, failed=True, message=message, retry_message=retry_message,
                                      progress=[("item/completed", {"item": {"type": "userMessage"}})])
                              + attempt(2, progress=[("item/agentMessage/delta", {"delta": "done"})]))
    assert client.start_turn("t", "integrate", sandbox="workspace-write")["text"] == "done"
    first, retry = map(json.loads, wire.getvalue().splitlines())
    assert first["params"] == retry["params"]
    sleep.assert_called_once_with(2.0)


@pytest.mark.parametrize(("message", "earlier", "progress"), [
    ("workspace routing discovery failed: HTTP 429", "", []),
    ("workspace routing discovery failed", "quota insufficient", []),
    ("responseStreamDisconnected: HTTP 402 billing", "", []),
    ("workspace routing discovery failed", "", [("item/started", {"item": {"type": "mcpToolCall"}})]),
    ("workspace routing discovery failed", "", [("item/agentMessage/delta", {"delta": "partial"})]),
    ("unclassified failure", "", []),
])
def test_replay_suppressed_on_provider_rejection_progress_or_unknown_failure(monkeypatch, message, earlier, progress):
    sleep = Mock()
    monkeypatch.setattr(codex_appserver.time, "sleep", sleep)
    client, wire = client_for(attempt(1, failed=True, message=message, retry_message=earlier, progress=progress))
    with pytest.raises(RuntimeError, match="Codex turn failed"):
        client.start_turn("t", "prompt")
    assert client.last_error_message == message
    assert len(wire.getvalue().splitlines()) == 1
    sleep.assert_not_called()


def test_second_transient_failure_surfaces(monkeypatch):
    monkeypatch.setattr(codex_appserver.time, "sleep", lambda _: None)
    client, wire = client_for(attempt(1, failed=True, message="responseStreamDisconnected")
                              + attempt(2, failed=True, message="workspace routing discovery failed"))
    with pytest.raises(RuntimeError, match="workspace routing discovery failed"):
        client.start_turn("t", "prompt")
    assert len(wire.getvalue().splitlines()) == 2
