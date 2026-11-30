import io
import json
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from opsb_core.agents import seat_environment
from opsb_core.agents.seat_checkout import public_file, snapshot
from opsb_core.agents.seat_environment import SeatEnvironment, mapped_worktree
from opsb_core.drivers.codex_appserver import CodexAppServerClient, render_codex_config_toml


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, check=True).stdout.strip()


def test_sparse_offline_snapshot_commits_against_real_parent(tmp_path):
    repo = tmp_path / "Op"
    repo.mkdir()
    git(repo, "init", "-b", "sprint-qa")
    for name, text in {"kernel.asc": "41\n", "include/helper.h": "// header\n",
                       "bench/cases_perf.json": "[]", "internal/secret.h": "synthetic secret"}.items():
        file = repo / name
        file.parent.mkdir(exist_ok=True)
        file.write_text(text)
    git(repo, "add", ".")
    git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "base")
    snap = snapshot(repo)
    assert set(snap.files) == {"kernel.asc", "include/helper.h", "bench/cases_perf.json"}
    dest = tmp_path / "isolated"
    dest.mkdir()
    seat = SeatEnvironment(tmp_path, repo, "fixture")

    def run(*args, data=None):
        return subprocess.run(args, cwd=dest, input=data, capture_output=True, check=True).stdout

    with patch.object(seat, "_exec", side_effect=run):
        seat._seed(snap)
    assert git(dest, "rev-parse", "HEAD").decode() == snap.base
    assert not (dest / "internal/secret.h").exists()
    hidden = git(repo, "rev-parse", "HEAD:internal/secret.h")
    assert subprocess.run(["git", "-C", dest, "cat-file", "-e", hidden], capture_output=True).returncode != 0
    assert not git(dest, "remote", "get-url", "--all", "offline").startswith(b"http")
    (dest / "kernel.asc").write_text("42\n")
    (dest / "new.h").write_text("// local\n")
    git(dest, "add", "kernel.asc", "new.h")
    git(dest, "commit", "-m", "candidate")
    assert git(dest, "rev-parse", "HEAD^").decode() == snap.base
    assert git(dest, "diff", "--name-only", "HEAD^", "HEAD") == b"kernel.asc\nnew.h"
    bundle = tmp_path / "candidate.bundle"
    git(dest, "bundle", "create", str(bundle), "refs/heads/sprint-qa", "^" + snap.base)
    git(repo, "fetch", str(bundle), "refs/heads/sprint-qa:refs/heads/review")
    assert git(repo, "rev-parse", "review") == git(dest, "rev-parse", "HEAD")


def test_template_paths():
    assert all(public_file(x) for x in ["src/op.asc", "op_kernel/a.hpp", "CMakeLists.txt", "bench/cases_correctness.json"])
    assert not any(public_file(x) for x in [".git/config", "../out.h", "hidden/judge.h", "src/.private/key.h",
                                            "judge/private.json", "other/seat.cpp", "/home/other.h"])


def test_seat_rpc_blocks_disconnected_turn_and_redacts_token():
    def result(n, obj):
        return json.dumps({"id": n, "result": obj}) + "\n"
    responses = (result(1, {}) + result(2, {"cwd": "file:///workspace"}) + result(3, {"status": "ready"})
                 + result(4, {"thread": {"id": "t"}}) + result(5, {"status": "disconnected"}))
    stream, log = io.StringIO(), io.StringIO()
    client = CodexAppServerClient(stream, io.StringIO(responses), log)
    client.attach_seat("seat-1", "ws://127.0.0.1:1002", "synthetic-marker")
    assert client.open_thread(Path("/host/tree"), sandbox="workspace-write") == "t"
    with pytest.raises(RuntimeError, match="unavailable"):
        client.start_turn("t", "hello", sandbox="workspace-write")
    assert "synthetic-marker" not in log.getvalue()
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert all(e["method"] != "turn/start" for e in events)
    start = next(e["params"] for e in events if e["method"] == "thread/start")
    assert start["cwd"] == "/workspace" and start["environments"][0]["environmentId"] == "seat-1"
    assert start["sandbox"] == "workspace-write"


def test_foreign_resources_are_never_removed(tmp_path, monkeypatch):
    seat = SeatEnvironment(tmp_path, tmp_path / "repo", "fixture")
    monkeypatch.setattr(seat_environment, "inspect", lambda *_: {"Config": {"Labels": {"owner": "elsewhere"}}})
    with pytest.raises(RuntimeError, match="foreign"):
        seat._remove_runtime()


def test_unregistered_isolated_path_fails_closed(tmp_path):
    tree = tmp_path / "unregistered" / ".worktrees" / "x"
    with pytest.raises(ValueError, match="registered"):
        mapped_worktree(tmp_path, tree)

def test_worker_stdio_has_host_cwd_and_excludes_account_apps(tmp_path):
    config = tomllib.loads(render_codex_config_toml(tmp_path, role="worker", agent_id="fixture", worktree=tmp_path))
    server = config["mcp_servers"]["parhelion"]
    assert server["cwd"] == "/" and Path(server["command"]).is_absolute()
    assert "--workspace" in server["args"] and str(tmp_path) in server["args"]
    assert config["features"]["apps"] is False


@pytest.mark.parametrize("status, tools, passes", [
    ("connected", ["parhelion_report", "parhelion_test"], True),
    ("failed", [], False),
    ("connected", ["parhelion_report"], False),
    ("connected", ["parhelion_report", "parhelion_test", "parhelion_sprint_start"], False),
])
def test_worker_mcp_inventory_fails_closed(status, tools, passes):
    row = {"name": "parhelion", "runtimeStatus": status, "tools": dict.fromkeys(tools, {})}
    client = CodexAppServerClient(io.StringIO(), io.StringIO(json.dumps({"id": 1, "result": {"data": [row]}}) + "\n"))
    expected = {"parhelion_report", "parhelion_test"}
    if passes:
        client.require_worker_tools("thread", expected)
    else:
        with pytest.raises(RuntimeError, match="Parhelion"):
            client.require_worker_tools("thread", expected)
