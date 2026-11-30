import subprocess
import sys
import json
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opsb_core.agents.candidate_publish import publish_candidate


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Test Seat", "-c", "user.email=seat@example.invalid",
         "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args], text=True,
    ).strip()


@pytest.fixture
def seat(tmp_path):
    source, contest, guest = (tmp_path / name for name in ("origin.git", "contest", "guest"))
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(source))
    git(tmp_path, "init", "-q", "-b", "main", str(contest))
    (contest / "kernel.asc").write_text("baseline\n")
    (contest / "reference.py").write_text("trusted reference\n")
    (contest / "CMakeLists.txt").write_text("project(fixture)\n")
    (contest / "run.sh").write_text("exit 0\n")
    git(contest, "add", "kernel.asc", "reference.py", "CMakeLists.txt", "run.sh")
    git(contest, "commit", "-qm", "Base")
    git(contest, "remote", "add", "origin", str(source))
    git(contest, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", "--no-local", str(contest), str(guest))
    git(guest, "switch", "-qc", "sprint-solo")
    (contest / "kernel.asc").write_text("controller's existing working edit\n")
    return source, contest, guest, git(contest, "rev-parse", "HEAD")


def deliver(seat, *, sha=None):
    source, contest, guest, base = seat
    bundle = guest.parent / "seat.bundle"
    ref = "refs/heads/sprint-solo"
    git(guest, "bundle", "create", str(bundle), ref, "^" + base)
    current = git(guest, "rev-parse", "HEAD")
    result = publish_candidate(contest, bundle, branch="sprint-solo", base_sha=base,
                               candidate_sha=sha or current, editable=lambda p: p in {"kernel.asc", "tile.h"})
    assert git(source, "rev-parse", ref) == current == result["sha"]
    assert git(contest, "rev-parse", "HEAD") == base
    assert (contest / "kernel.asc").read_text() == "controller's existing working edit\n"
    return result


def test_exact_sha_retry_and_private_branch_advance(seat):
    source, contest, guest, base = seat
    (guest / "tile.h").write_text("int n;\n")
    git(guest, "add", "tile.h")
    git(guest, "commit", "-qm", "Tile")
    (guest / "kernel.asc").write_text("new kernel\n")
    git(guest, "commit", "-qam", "Use tile")
    assert deliver(seat)["paths"] == ["kernel.asc", "tile.h"]
    assert deliver(seat)["base_sha"] == base
    (guest / "kernel.asc").write_text("next iteration\n")
    git(guest, "commit", "-qam", "Refine")
    published = deliver(seat)["sha"]
    concurrent = git(contest, "commit-tree", "HEAD^{tree}", "-p", published, "-m", "Concurrent writer")
    git(contest, "push", "-q", "origin", concurrent + ":refs/heads/sprint-solo")
    (guest / "kernel.asc").write_text("concurrent iteration\n")
    git(guest, "commit", "-qam", "Race with other writer")
    with pytest.raises(ValueError, match="push failed"):
        deliver(seat)
    assert git(source, "rev-parse", "refs/heads/sprint-solo") == concurrent


@pytest.mark.parametrize("kind", ["frozen_then_restored", "symlink", "wrong_sha"])
def test_rejected_delivery_keeps_remote_unpublished(seat, kind):
    source, _, guest, _ = seat
    if kind == "frozen_then_restored":
        (guest / "reference.py").write_text("changed\n")
        git(guest, "commit", "-qam", "Change frozen reference")
        git(guest, "revert", "--no-edit", "HEAD")
    elif kind == "symlink":
        (guest / "tile.h").symlink_to("reference.py")
        git(guest, "add", "tile.h")
        git(guest, "commit", "-qm", "Link")
    else:
        (guest / "kernel.asc").write_text("candidate\n")
        git(guest, "commit", "-qam", "Candidate")
    with pytest.raises(ValueError):
        deliver(seat, sha="f" * 40 if kind == "wrong_sha" else None)
    assert git(source, "for-each-ref", "--format=%(refname)", "refs/heads/sprint-solo") == ""


def test_worker_test_publishes_then_resolves_the_same_sha(seat, monkeypatch):
    from opsb_core.agents import seat_environment
    from opsb_core.mcp import handlers_bench, peek

    source, repo, guest, base = seat
    ws = repo.parent
    (ws / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": "Op", "path": repo.name}]}))
    tree = repo / ".worktrees" / "sprint-solo"
    tree.mkdir(parents=True)
    record = dict(worktree=str(tree), branch="sprint-solo", workspace=str(ws), status="working",
                  worktree_mode="isolated", driver="codex", problem="Op")
    monkeypatch.setattr(peek, "agent_row", lambda *args, **kwargs: record)
    (guest / "kernel.asc").write_text("candidate\n")
    git(guest, "commit", "-qam", "Submit to test")
    candidate = git(guest, "rev-parse", "HEAD")
    bundle = ws / "test-delivery.bundle"
    git(guest, "bundle", "create", str(bundle), "refs/heads/sprint-solo", "^" + base)
    exports = []

    def export(workspace, worktree, agent_id, sha):
        exports.append((workspace, worktree, agent_id, sha))
        return "sprint-solo", base, bundle.read_bytes()

    monkeypatch.setattr(seat_environment, "export_candidate", export)
    monkeypatch.setattr(handlers_bench, "_retest_reply", lambda *args: None)
    monkeypatch.setattr(handlers_bench, "_ledger_warnings", lambda *args: [])
    monkeypatch.setattr(handlers_bench.test_runs, "submit", lambda workspace, **kwargs: kwargs)
    request = dict(problem="Op", sha=candidate, level="smoke", _worker_request=True, _caller_agent_id="cod-test")
    with pytest.raises(ValueError):
        handlers_bench.tool_parhelion_test_plan({**request, "execute": False}, ws)
    record["problem"] = "different problem"
    with pytest.raises(PermissionError):
        handlers_bench.tool_parhelion_test(request, ws)
    assert not exports
    record["problem"] = "Op"
    assert handlers_bench.tool_parhelion_test(request, ws)["sha"] == candidate
    assert git(source, "rev-parse", "sprint-solo") == candidate
    assert handlers_bench.tool_parhelion_test(request, ws)["sha"] == candidate
    assert exports == [(ws, tree, "cod-test", candidate)]
