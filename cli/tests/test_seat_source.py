import hashlib
import json
import os
import subprocess

import pytest

from opsb_core.agents.bus_store import AgentBusStore
from opsb_core.mcp.server import handle_jsonrpc_message
from opsb_core.mcp.tools import call_tool


@pytest.fixture
def seats(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "platform"))
    ws = (tmp_path / "contest").resolve()
    tree = ws / "Op" / ".worktrees" / "solo"
    tree.mkdir(parents=True)
    (ws / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": "Op", "path": "Op"}]}))
    (tree / "kernel.asc").write_text("line one\nline two")
    (tree / "main.asc").write_text("read-only template\n")
    store = AgentBusStore(ws)
    store.create_agent({"agent_id": "cod-a", "driver": "codex", "problem": "Op", "worktree": str(tree),
                        "status": "working"})
    return ws, tree


def request(ws, args, agent="cod-a", role="worker"):
    return call_tool("parhelion_seat_source", args, ws, role=role, agent_id=agent)


def test_read_and_propose_unapplied_versioned_diff(seats, tmp_path):
    ws, tree = seats
    source = request(ws, {})
    assert source["text"] == "line one\nline two"
    result = request(ws, {"sha256": source["sha256"],
                          "edits": [{"before": "line two", "after": "replacement"}]})
    assert result["applied"] is False
    assert (tree / "kernel.asc").read_text() == source["text"]
    # Apply only to an unrelated synthetic copy to check the artifact, including missing final LF.
    checkout = tmp_path / "review"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", "--template="], cwd=checkout, check=True)
    target = checkout / "kernel.asc"
    target.write_text(source["text"])
    subprocess.run(["git", "apply", "-"], input=result["diff"], text=True, cwd=checkout, check=True)
    assert target.read_text() == "line one\nreplacement"
    assert hashlib.sha256(target.read_bytes()).hexdigest() == result["proposed_sha256"]
    with pytest.raises(ValueError):
        request(ws, {"sha256": "0" * 64, "edits": [{"before": "line two", "after": "replaced"}]})
    with pytest.raises(ValueError):
        request(ws, {"file": "main.asc", "sha256": request(ws, {"file": "main.asc"})["sha256"],
                     "edits": [{"before": "template", "after": "modified"}]})


def test_identity_path_and_subrole_bounds(seats):
    ws, _ = seats
    for args in [{"file": "../another/kernel.asc"}, {"file": ".git/config"}, {"file": "/tmp/private"},
                 {"file": "relay.json"}, {"agent_id": "cod-b"}, {"workspace": "/tmp"}]:
        with pytest.raises((ValueError, PermissionError)):
            request(ws, args)
    for role in ("recon", "knowledge", "scout"):
        with pytest.raises(PermissionError):
            request(ws, {}, role=role)
    assert request(ws, {"agent_id": "cod-a"}, role="orchestrator")["text"] == "line one\nline two"
    with pytest.raises(PermissionError):
        request(ws, {"agent_id": "cod-a", "edits": []}, role="orchestrator")
    for agent in ("cod-b", None):
        with pytest.raises(PermissionError):
            request(ws, {"_caller_agent_id": "cod-a"}, agent=agent)


def test_unicode_pages_and_stale_read(seats):
    ws, tree = seats
    source = "测量" * 1000 + "\n"
    (tree / "kernel.asc").write_text(source)
    output = ""
    receipt = request(ws, {})
    digest = receipt["sha256"]
    while True:
        output += receipt["text"]
        if receipt["next_offset"] is None:
            break
        receipt = request(ws, {"sha256": digest, "offset": receipt["next_offset"]})
    assert output == source
    (tree / "kernel.asc").write_text("new source")
    with pytest.raises(ValueError, match="source changed"):
        request(ws, {"sha256": digest, "offset": 5})


def test_no_read_from_revoked_seat(seats):
    ws, _ = seats
    AgentBusStore(ws).update_agent("cod-a", status="stopped")
    with pytest.raises(PermissionError):
        request(ws, {})


@pytest.mark.parametrize("link", ["symlink", "hardlink", "directory"])
def test_links_cannot_expose_private_fixture(seats, tmp_path, link):
    ws, tree = seats
    private = tmp_path / "private"
    private.mkdir()
    secret = private / "kernel.asc"
    secret.write_text("synthetic-secret")
    if link == "directory":
        tree.rename(tree.with_name("saved"))
        tree.symlink_to(private, target_is_directory=True)
    else:
        (tree / "kernel.asc").unlink()
        if link == "symlink":
            (tree / "kernel.asc").symlink_to(secret)
        else:
            os.link(secret, tree / "kernel.asc")
    payload = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "parhelion_seat_source", "arguments": {}}},
                                     ws, role="worker", agent_id="cod-a")
    assert payload["result"]["isError"]
    assert "synthetic-secret" not in str(payload)
