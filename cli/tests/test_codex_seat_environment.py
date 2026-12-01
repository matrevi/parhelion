import io
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

_CLI_DIR = str(Path(__file__).resolve().parents[1])
if _CLI_DIR not in sys.path:
    sys.path.insert(0, _CLI_DIR)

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


def test_integrator_syncs_published_refs_and_can_merge_offline(tmp_path, monkeypatch):
    from opsb_core.agents.adapters import CodexWorkerAdapter
    from opsb_core.agents import seat_checkout
    from opsb_core.agents.candidate_publish import publish_candidate

    repo = tmp_path / "Op"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@localhost")
    (repo / "kernel.asc").write_text("base\n")
    hidden_oids = set()
    for name in ("judge/private.json", ".secret", "tests/hidden.py", "src/.secret.cpp"):
        path = repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"private data for {name}")
        hidden_oids.add(git(repo, "hash-object", name))
    (repo / "link.h").symlink_to(".secret")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    hidden_oids.add(git(repo, "rev-parse", "HEAD:link.h"))
    wt = repo / ".worktrees" / "sprint-integrator"
    git(repo, "worktree", "add", "-b", wt.name, str(wt))
    heads = []
    for name in ("impl-1", "impl-2"):
        git(repo, "checkout", "-b", f"sprint-{name}", "main")
        (repo / f"{name}.h").write_text(f"// {name}\n")
        git(repo, "add", f"{name}.h")
        git(repo, "commit", "-m", name)
        heads.append(git(repo, "rev-parse", "HEAD").decode())
    git(repo, "branch", "sprint-recon")
    results = tmp_path / "results"
    results.mkdir()
    receipts = [{"title": "Op", "status": "Pass", "sha": sha, "score": 10 - i,
                 "submitted_at": f"2026-12-0{i+1}"} for i, sha in enumerate(heads)]
    (results / "submit-queue-outcome.jsonl").write_text("\n".join(map(json.dumps, receipts)))
    dest = tmp_path / "isolated"
    dest.mkdir()
    seat = SeatEnvironment(tmp_path, wt, "test")
    adapter = CodexWorkerAdapter(tmp_path, wt, "codex", "test", tmp_path / "log", role_label="integrator")
    adapter._seat = seat

    def local_exec(*args, data=None):
        return subprocess.run(args, cwd=dest, input=data, capture_output=True, check=True).stdout

    monkeypatch.setattr(seat, "_exec", local_exec)
    assert seat.sync_refs(repo, {"unstarted": "HEAD"}) == []
    seat._seed(snapshot(wt))
    seat._opened = True
    refs = adapter._collect_squad_refs()
    assert refs == {"board-champion": heads[0], "latest-pass": heads[1],
                    "sprint-impl-1": heads[0], "sprint-impl-2": heads[1]}
    assert set(seat.sync_refs(repo, refs)) == {"squad/" + name for name in refs}
    for name, sha in refs.items():
        assert git(dest, "rev-parse", f"refs/remotes/squad/{name}").decode() == sha
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    base = git(wt, "rev-parse", "HEAD").decode()
    for name in ("sprint-impl-1", "sprint-impl-2"):
        git(dest, "merge", "--squash", "squad/" + name)
        git(dest, "commit", "-m", "integrate " + name)
    assert (dest / "impl-2.h").read_text() == "// impl-2\n"

    def publish(guest, branch):
        bundle = tmp_path / f"{branch}.bundle"
        git(guest, "bundle", "create", str(bundle), "refs/heads/" + branch, "^" + base)
        sha = git(guest, "rev-parse", "HEAD").decode()
        return publish_candidate(repo, bundle, branch=branch, base_sha=base, candidate_sha=sha,
                                 editable=lambda name: name in ("impl-1.h", "impl-2.h"))

    assert publish(dest, "sprint-integrator")["paths"] == ["impl-1.h", "impl-2.h"]

    # Publish another implementation commit after the first turn.
    impl = tmp_path / "implementation"
    git(tmp_path, "clone", "--branch", "sprint-impl-2", str(repo), str(impl))
    (impl / "impl-2.h").write_text("// changed\n")
    git(impl, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-am", "updated")
    published = publish(impl, "sprint-impl-2")["sha"]
    assert git(repo, "rev-parse", "sprint-impl-2").decode() == heads[1] != published
    adapter._client = Mock()
    adapter.proc = Mock()
    adapter.proc.poll.return_value = None
    adapter.send_turn("integrate the update")
    assert git(dest, "rev-parse", "squad/sprint-impl-2").decode() == published
    assert all(pack.with_suffix(".promisor").is_file() for pack in (dest / ".git/objects/pack").glob("*.pack"))
    objects = git(dest, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
    assert hidden_oids.isdisjoint(objects)
    monkeypatch.setattr(seat, "sync_refs", Mock(side_effect=ValueError("pack size exceeded")))
    adapter.send_turn("continue with the last synced refs")
    assert adapter._client.start_turn.call_count == 2

    # Object limit applies across both refs even when each tip fits by itself.
    one_tip = seat_checkout.snapshot_refs(repo, {"one": heads[0]}, history_depth=1)
    count = int.from_bytes(one_tip.pack[8:12], "big")
    monkeypatch.setattr(seat_checkout, "MAX_OBJECTS", count)
    assert seat_checkout.snapshot_refs(repo, {"one": heads[0]}).shallow_boundaries == [heads[0]]
    with pytest.raises(ValueError):
        seat_checkout.snapshot_refs(repo, refs)


def test_ref_sync_appends_each_nonroot_shallow_boundary_once(tmp_path, monkeypatch):
    repo, dest = tmp_path / "repo", tmp_path / "dest"
    repo.mkdir()
    dest.mkdir()
    git(repo, "init", "-b", "main")
    for i in range(10):
        (repo / "kernel.asc").write_text(str(i))
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", str(i))
    seat = SeatEnvironment(tmp_path, repo, "fixture")
    monkeypatch.setattr(seat, "_exec", lambda *a, data=None: subprocess.run(
        a, input=data, cwd=dest, check=True, capture_output=True).stdout)
    seat._seed(snapshot(repo, history_depth=1))
    seat._opened = True
    for _ in range(2):
        seat.sync_refs(repo, {"root": "HEAD~9", "older": "HEAD^"})
    expected = [git(repo, "rev-parse", ref).decode() for ref in ("HEAD", "HEAD~8")]
    assert (dest / ".git/shallow").read_text().splitlines() == expected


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


def test_multicommit_snapshot_packs_public_history_only_and_seeds_git_log(tmp_path):
    repo = tmp_path / "Op"
    repo.mkdir()
    git(repo, "init", "-b", "sprint-v5")
    commit_shas = []
    hidden_oids = []
    for idx in range(5):
        (repo / "kernel.asc").write_text(f"// version {idx}\n")
        sec = repo / "internal" / "secret.h"
        sec.parent.mkdir(exist_ok=True)
        sec.write_text(f"top-secret-{idx}\n")
        git(repo, "add", ".")
        git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", f"step {idx}")
        commit_shas.append(git(repo, "rev-parse", "HEAD").decode())
        hidden_oids.append(git(repo, "rev-parse", "HEAD:internal/secret.h"))

    # Request depth=3 out of 5 commits -> shallow boundary is commit index 2 (which has a parent)
    snap = snapshot(repo, history_depth=3)
    assert snap.base == commit_shas[-1]
    assert snap.shallow_boundary == commit_shas[2]
    assert set(snap.files) == {"kernel.asc"}

    # Depth=1 preserves legacy behavior with shallow_boundary == base
    snap1 = snapshot(repo, history_depth=1)
    assert snap1.shallow_boundary == snap1.base

    dest = tmp_path / "isolated"
    dest.mkdir()
    seat = SeatEnvironment(tmp_path, repo, "fixture-v5")

    def run(*args, data=None):
        return subprocess.run(args, cwd=dest, input=data, capture_output=True, check=True).stdout

    with patch.object(seat, "_exec", side_effect=run):
        seat._seed(snap)

    # Shallow file is written to oldest included commit so git log stops cleanly at depth=3
    assert (dest / ".git" / "shallow").read_text().strip() == commit_shas[2]
    log_subjects = git(dest, "log", "--format=%s").decode().splitlines()
    assert log_subjects == ["step 4", "step 3", "step 2"]
    diff_out = git(dest, "diff", f"{commit_shas[2]}..HEAD", "--", "kernel.asc").decode()
    assert "// version 2" in diff_out and "// version 4" in diff_out

    # None of the historical hidden blobs entered the pack
    assert not (dest / "internal" / "secret.h").exists()
    for hidden_oid in hidden_oids:
        assert subprocess.run(["git", "-C", dest, "cat-file", "-e", hidden_oid], capture_output=True).returncode != 0


def test_multicommit_snapshot_falls_back_to_depth_one_on_budget_exceeded(tmp_path, monkeypatch):
    from opsb_core.agents import seat_checkout

    repo = tmp_path / "OpBudget"
    repo.mkdir()
    git(repo, "init", "-b", "sprint-budget")
    (repo / "kernel.asc").write_text("A" * 600 + "\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "c0")
    (repo / "kernel.asc").write_text("B" * 600 + "\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "c1")

    # Budget fits 1 blob (~601 B) + small pack, but NOT 2 blobs (~1202 B)
    monkeypatch.setattr(seat_checkout, "MAX_PACK_BYTES", 900)
    snap = snapshot(repo, history_depth=10)
    assert snap.shallow_boundary == snap.base


def test_resolve_sdk_mirror_dir_rules_and_readonly_mount_check(tmp_path, monkeypatch):
    ph = tmp_path / "ph"
    ph.mkdir()
    monkeypatch.setenv("PARHELION_HOME", str(ph))
    monkeypatch.delenv("PARHELION_SDK_MIRROR", raising=False)
    monkeypatch.setattr(seat_environment.ConfigRepository, "load", staticmethod(lambda: {}))

    # Empty / absent fallback -> None (no mount added)
    assert seat_environment._resolve_sdk_mirror_dir() is None
    docs = ph / "docs-mirror"
    docs.mkdir()
    assert seat_environment._resolve_sdk_mirror_dir() is None
    (docs / "guide.md").write_text("# SDK\n")
    assert seat_environment._resolve_sdk_mirror_dir() == docs.resolve()

    # Env override with real dir containing a file
    env_sdk = tmp_path / "custom-sdk"
    env_sdk.mkdir()
    (env_sdk / "api.h").write_text("// api\n")
    monkeypatch.setenv("PARHELION_SDK_MIRROR", str(env_sdk))
    assert seat_environment._resolve_sdk_mirror_dir() == env_sdk.resolve()

    # Symlink to sensitive directory is rejected
    sessions = ph / "sessions"
    sessions.mkdir()
    (sessions / "tok.json").write_text("{}")
    link = tmp_path / "sdk-link"
    link.symlink_to(sessions)
    monkeypatch.setenv("PARHELION_SDK_MIRROR", str(link))
    assert seat_environment._resolve_sdk_mirror_dir() is None

    # Direct sensitive directory is rejected
    monkeypatch.setenv("PARHELION_SDK_MIRROR", str(sessions))
    assert seat_environment._resolve_sdk_mirror_dir() is None

    # Config seat.sdk_mirror_dir takes precedence over env
    cfg_sdk = tmp_path / "cfg-sdk"
    cfg_sdk.mkdir()
    (cfg_sdk / "ref.md").write_text("ok\n")
    monkeypatch.setattr(
        seat_environment.ConfigRepository,
        "load",
        staticmethod(lambda: {"seat": {"sdk_mirror_dir": str(cfg_sdk)}}),
    )
    assert seat_environment._resolve_sdk_mirror_dir() == cfg_sdk.resolve()

    # ReadOnly check helper enforces readonly bind mounts
    assert seat_environment._bind_mount_is_readonly({"Type": "bind", "ReadOnly": True}) is True
    assert seat_environment._bind_mount_is_readonly({"Type": "bind", "RW": False}) is True
    assert seat_environment._bind_mount_is_readonly({"Type": "bind", "ReadOnly": False}) is False
    assert seat_environment._bind_mount_is_readonly({"Type": "bind", "RW": True}) is False
    assert seat_environment._bind_mount_is_readonly({"Type": "bind"}) is False


@pytest.mark.parametrize("with_sdk, bind_ro, should_pass", [
    (False, True, True),
    (True, True, True),
    (True, False, False),
])
def test_start_sdk_mount_and_readonly_boundary_check(tmp_path, monkeypatch, with_sdk, bind_ro, should_pass):
    repo = tmp_path / "OpStart"
    repo.mkdir()
    git(repo, "init", "-b", "sprint-mount")
    (repo / "kernel.asc").write_text("int k = 1;\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "base")

    sdk_dir = None
    if with_sdk:
        sdk_dir = (tmp_path / "sdk-ro").resolve()
        sdk_dir.mkdir()
        (sdk_dir / "doc.md").write_text("# SDK\n")
    monkeypatch.setattr(seat_environment, "_resolve_sdk_mirror_dir", lambda: sdk_dir)
    monkeypatch.setattr(seat_environment, "resolve_workspace_state_dir", lambda _: tmp_path / "state")

    seat = SeatEnvironment(tmp_path, repo, "mount-agent")
    docker_calls: list[tuple[str, ...]] = []
    volume_created = {"ok": False}

    def fake_docker(*args, data=None, check=True):
        docker_calls.append(args)
        if args[:3] == ("context", "inspect", "colima"):
            return subprocess.CompletedProcess(args, 0, stdout=b"unix:///tmp/colima.sock\n", stderr=b"")
        if args[:2] == ("volume", "create"):
            volume_created["ok"] = True
            return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")
        if args[:2] == ("port", seat.ingress):
            return subprocess.CompletedProcess(args, 0, stdout=b"127.0.0.1:41234\n", stderr=b"")
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    def fake_inspect(kind, name):
        if kind == "image":
            return {"Id": "sha256:img"}
        if kind == "volume" and name == seat.volume:
            if not volume_created["ok"]:
                return None
            return {
                "Driver": "local",
                "Options": None,
                "Labels": {
                    seat_environment.OWNER: seat.owner,
                    "io.parhelion.branch": "sprint-mount",
                    "io.parhelion.base": git(repo, "rev-parse", "HEAD").decode(),
                },
            }
        if kind == "network" and name == seat.front:
            return {
                "Driver": "bridge",
                "Labels": {"io.parhelion.management": seat.front_owner},
                "Internal": False,
                "EnableIPv6": False,
            }
        if kind == "network" and name == seat.private:
            return {
                "Labels": {seat_environment.OWNER: seat.owner},
                "Internal": True,
                "EnableIPv6": False,
                "Options": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
            }
        if kind == "container" and name == seat.name:
            if not any(c[0] == "run" for c in docker_calls):
                return None
            mounts = [{"Type": "volume", "Name": seat.volume, "Destination": seat_environment.CHECKOUT}]
            if sdk_dir is not None:
                mounts.append({
                    "Type": "bind",
                    "Source": str(sdk_dir),
                    "Destination": seat_environment.SDK_MOUNT,
                    "ReadOnly": bind_ro,
                    "RW": not bind_ro,
                })
            return {
                "Config": {"Labels": {seat_environment.OWNER: seat.owner}, "User": "10001:10001"},
                "State": {"Running": True},
                "HostConfig": {
                    "ReadonlyRootfs": True,
                    "Privileged": False,
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges"],
                },
                "NetworkSettings": {"Networks": {seat.private: {"IPAddress": "172.20.0.2"}}},
                "Mounts": mounts,
            }
        return None

    def fake_exec(*args, data=None):
        if args[:1] == ("sha256sum",):
            return b"0936cecfd672fba979fa045d4b1b96a2fa21f45fe87eb2821e99493a08998c7d  /usr/local/bin/codex-exec-server\n"
        if args[:2] == ("cat", "/proc/net/route"):
            return b"Iface\tDestination\n"
        if args[:3] == ("git", "symbolic-ref", "--short"):
            return b"sprint-mount\n"
        return b""

    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if cmd and cmd[0] == "/usr/local/bin/codex":
            return subprocess.CompletedProcess(cmd, 0, stdout=f"codex {seat_environment.VERSION}\n", stderr="")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(seat_environment, "docker", fake_docker)
    monkeypatch.setattr(seat_environment, "inspect", fake_inspect)
    monkeypatch.setattr(seat, "_exec", fake_exec)
    monkeypatch.setattr(seat, "_seed", lambda snap: None)
    monkeypatch.setattr(seat_environment.subprocess, "run", fake_run)

    if should_pass:
        seat.start("/usr/local/bin/codex")
        run_call = next(c for c in docker_calls if c[0] == "run")
        expected_sdk_flag = f"type=bind,src={sdk_dir},dst={seat_environment.SDK_MOUNT},readonly"
        assert (expected_sdk_flag in run_call) is with_sdk
    else:
        with pytest.raises(RuntimeError, match="boundary"):
            seat.start("/usr/local/bin/codex")
