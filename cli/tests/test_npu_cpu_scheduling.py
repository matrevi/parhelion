"""Role separation, lock-free CPU validation and paired Phase A offload."""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import tarfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.opsb_core import device_hosts as hosts
from cli.opsb_core.cli_app import build_parser
from cli.opsb_core.commands import queue_cmd
from cli.opsb_core.config import ConfigRepository
from cli.opsb_core.daemon.server import NpuStreamManager, OpsbDaemonRuntime
from cli.opsb_core.ledger import retest
from cli.opsb_core.mcp import call_tool
from cli.opsb_core.probe.npu_stream_probe import active_sim_slots
from cli.opsb_core.services import cannlab_service, cannlab_tunnels, test_runs
from scheduler import case_bench, case_map, case_transport, compile_offload, cpu_build, cpu_sim, judge_compile, offload_plan
from scheduler.estimator import ScoreEstimator
from scheduler.gate import SubmissionGate
from scheduler.npu_scheduler import _run_test_with_compile_fallback

NPU = "device-one"
CPU = "compute-one"
TITLE = "Demo"


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "parhelion"))
    monkeypatch.delenv("OPSB_DEVICE_ISOLATED", raising=False)
    ConfigRepository.save({"npu_ssh_host": NPU})


@pytest.fixture
def committed_tree(tmp_path):
    ws = tmp_path / "contest"
    repo = ws / TITLE
    repo.mkdir(parents=True)
    (ws / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": TITLE, "path": TITLE}]}))
    for name, content in {"run.sh": "echo passed\n", "main.asc": "committed", "sample.py": "sample",
                          "CMakeLists.txt": "project(Test)", "kernel.asc": "kernel"}.items():
        (repo / name).write_text(content)
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=Unit", "-c", "user.email=unit@example.invalid", "commit", "-qm", "fixture"]):
        subprocess.run(["git", "-C", repo, *args], check=True)
    return ws, repo, case_bench.committed(repo, "HEAD")


def invoke(*args):
    ns = build_parser().parse_args(args)
    return ns.func(ns)


def test_pool_precedence_and_load_selection(tmp_path, monkeypatch):
    cfg = {"npu_ssh_host": NPU, "npu_ssh_hosts": ["device-two", NPU, CPU, "device-two"],
           "cpu_ssh_hosts": [NPU, CPU, CPU, " compute-two "], "npu_host_by_problem": {TITLE: CPU}}
    monkeypatch.setattr(hosts, "_roster", lambda _: [TITLE, "Second"])
    assert hosts.device_hosts(cfg) == ["device-two", NPU]
    assert hosts.cpu_hosts(cfg) == [CPU, "compute-two"]
    assert hosts.all_hosts(cfg) == [{"host": h, "role": role} for h, role in
                                    [("device-two", "npu"), (NPU, "npu"), (CPU, "cpu"), ("compute-two", "cpu")]]
    assert hosts.host_role(cfg, NPU) == "npu" and hosts.host_role(cfg, CPU) == "cpu"
    assert hosts.host_for(cfg, tmp_path, TITLE) == "device-two"
    assert set(hosts.assignment(cfg, tmp_path).values()).isdisjoint(hosts.cpu_hosts(cfg))
    assert hosts.cpu_host_for(cfg, active_counts={CPU: 2, "compute-two": 1}) == "compute-two"
    assert hosts.cpu_host_for({}, problem=TITLE) is None
    assert hosts.set_pool(cfg, [CPU, CPU]) == [NPU, CPU]
    assert hosts.cpu_hosts(cfg) == ["compute-two"]
    assert hosts.set_cpu_pool(cfg, [CPU, NPU, CPU]) == [CPU]
    assert cfg["npu_ssh_hosts"] == []


def test_cli_cpu_pool_management(capsys):
    ssh = Path.home() / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_text(f"Host {CPU}\n  HostName compute.example.invalid\n")
    assert invoke("ssh", "pool", "--cpu", "--add", CPU) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "active_host": NPU, "pool": [NPU], "cpu_pool": [CPU]}
    assert invoke("ssh", "list") == 0
    out = json.loads(capsys.readouterr().out)
    entry = next(h for h in out["hosts"] if h["alias"] == CPU)
    assert out["cpu_pool"] == [CPU] and entry["in_cpu_pool"] and entry["host_role"] == "cpu" and not entry["in_pool"]
    assert invoke("ssh", "pool", "--cpu", "--set", f"{NPU},{CPU},{CPU}") == 0
    assert json.loads(capsys.readouterr().out)["cpu_pool"] == [CPU]
    assert invoke("ssh", "pool", "--cpu", "--remove", CPU) == 0
    assert json.loads(capsys.readouterr().out)["cpu_pool"] == []


@pytest.mark.parametrize("flag", ["--cpu-pool", "--pool"])
def test_cannlab_cpu_connect_and_status(flag, monkeypatch, capsys):
    monkeypatch.setattr(cannlab_tunnels, "get_account", lambda _: {"id": "account"})
    monkeypatch.setattr(cannlab_tunnels, "list_port_forwards", lambda *a, **k: [])
    monkeypatch.setattr(cannlab_tunnels, "pick_local_port", lambda *a, **k: 22000)
    monkeypatch.setattr(cannlab_tunnels, "ensure_account_key_symlink", lambda _: "key")
    monkeypatch.setattr(cannlab_tunnels, "_write_tunnel_host", lambda *a: None)
    monkeypatch.setattr(cannlab_tunnels.time, "sleep", lambda _: None)

    def runner(account, args, **kwargs):
        if args[:2] == ["env", "show"]:
            return {"ok": True, "data": {"status": 2, "compute_type": "CPU"}}
        assert args[0] == "port-forward"
        return {"ok": True, "data": {"operation": {"id": "fixture"}}}

    monkeypatch.setattr(cannlab_service, "run_cannlab", runner)
    assert invoke("cannlab", "connect", "env", "--account", "account", "--alias", CPU, flag, "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cpu_bound"] and not out["npu_bound"] and out["pool"] == [NPU] and out["cpu_pool"] == [CPU]
    monkeypatch.setattr(cannlab_service, "load_accounts", lambda: [])
    assert cannlab_service.get_status()["cpu_pool"] == [CPU]


@pytest.mark.parametrize("cpu_pool", [[], [CPU]])
def test_build_only_routes_to_compile_host(tmp_path, monkeypatch, cpu_pool):
    ConfigRepository.save({"npu_ssh_host": NPU, "cpu_ssh_hosts": cpu_pool})
    commands = []
    monkeypatch.setattr(queue_cmd, "resolve_python_exe", lambda _: "python")
    monkeypatch.setattr(queue_cmd.subprocess, "run", lambda *a, **k:
                        SimpleNamespace(stdout="--build-only --compile-fallback-host"))
    monkeypatch.setattr(queue_cmd.subprocess, "call", lambda cmd, **kw: commands.append(cmd) or 0)
    assert invoke("test", TITLE, "-w", str(tmp_path), "--build-only") == 0
    cmd, = commands
    assert cmd[cmd.index("--npu-host") + 1] == (CPU if cpu_pool else NPU)
    if cpu_pool:
        assert cmd[cmd.index("--compile-fallback-host") + 1] == NPU
    else:
        assert "--compile-fallback-host" not in cmd


@pytest.mark.parametrize(("cpu_exit", "expected"), [(255, [CPU, NPU]), (2, [CPU]), (0, [CPU])])
def test_build_only_retries_ssh_failure_only(cpu_exit, expected):
    called = []

    def run(**args):
        called.append(args["npu_host"])
        return {"exit_code": cpu_exit if args["npu_host"] == CPU else 0}

    result = _run_test_with_compile_fallback(run, NPU, build_only=True, npu_host=CPU, stream_stdout=False)
    assert called == expected
    assert result["exit_code"] == (0 if cpu_exit == 255 else cpu_exit)


@pytest.mark.parametrize("env_override", [None, "", "/opt/override.sh"])
def test_build_only_fallback_archives_unpushed_sha(committed_tree, monkeypatch, env_override):
    ws, repo, sha = committed_tree
    ConfigRepository.save({"npu_ssh_host": NPU, "cpu_ssh_hosts": [CPU]})
    script = Path(__file__).resolve().parents[2] / "runtime" / "npu-test.py"
    spec = importlib.util.spec_from_file_location("opsb_npu_test_compile_fallback", script)
    assert spec and spec.loader
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)

    origin = "https://git.invalid/test.git"
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", origin], check=True)
    monkeypatch.setattr(runtime, "expected_origin_url", lambda *_: origin)
    monkeypatch.setitem(runtime.DEVICE, "toolchain_env", "/opt/device.sh")
    if env_override is None:
        monkeypatch.delenv("OPSB_TOOLCHAIN_ENV", raising=False)
        expected_envs = ["", "/opt/device.sh"]
    else:
        monkeypatch.setenv("OPSB_TOOLCHAIN_ENV", env_override)
        expected_envs = [env_override, env_override]
    (repo / "main.asc").write_text("working tree")
    calls = []

    def build(host, sources, *, env_script, **kwargs):
        assert kwargs["sha"] == sha and sources["main.asc"] == b"committed"
        calls.append((host, env_script))
        return {"infra_error": True, "log": "connection timed out"} if host == CPU else {"build_sec": 1.0}

    monkeypatch.setattr(cpu_build, "build_sample_on_cpu", build)
    original_check_output = subprocess.check_output

    def check_output(cmd, **kwargs):
        assert cmd[:2] != ["git", "credential"], "archive builds never check out from origin"
        return original_check_output(cmd, **kwargs)

    monkeypatch.setattr(runtime.subprocess, "check_output", check_output)
    with pytest.raises(ValueError, match="NPU timing requires an NPU execution host"):
        runtime.run_3phase_validation(TITLE, sha_override=sha, npu_host=CPU, workspace=ws)

    result = _run_test_with_compile_fallback(
        runtime.run_3phase_validation, NPU, title=TITLE, sha_override=sha, build_only=True,
        npu_host=CPU, workspace=ws, stream_stdout=False,
    )
    assert result["exit_code"] == 0 and result["compile_host"] == NPU
    assert calls == list(zip([CPU, NPU], expected_envs))


def test_judge_uses_cpu_login_toolchain(committed_tree, monkeypatch):
    ws, _, sha = committed_tree
    ConfigRepository.save({"npu_ssh_host": NPU, "cpu_ssh_hosts": [CPU]})
    calls = []

    def runner(cmd, **kwargs):
        calls.append((cmd, kwargs["env"]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(judge_compile.subprocess, "run", runner)
    assert not judge_compile.settings()["configured"]
    assert judge_compile.run_check(ws, TITLE, sha)["host"] == CPU
    cmd, env = calls[0]
    assert cmd[cmd.index("--npu-host") + 1] == CPU and env["OPSB_TOOLCHAIN_ENV"] == ""
    assert judge_compile.stage1(ws, TITLE, sha)[0] is None


@pytest.mark.parametrize(("output", "status"), [(b"0 mismatches\n", "PASS"), (b"mismatches: 7\n", "FAIL")])
def test_sim_cli_report_registry_and_evidence(committed_tree, monkeypatch, capsys, output, status):
    ws, repo, sha = committed_tree
    ConfigRepository.save({"npu_ssh_host": NPU, "cpu_ssh_hosts": [CPU]})
    (repo / "run.sh").write_text("dirty change")
    original = subprocess.run

    def fake_ssh(cmd, **kw):
        if cmd[0] != "ssh":
            return original(cmd, **kw)
        assert cmd[-2] == CPU and "run.sh cpu" in cmd[-1] and "sim_slots" in cmd[-1] and kw["timeout"] == 120
        with tarfile.open(fileobj=io.BytesIO(kw["input"])) as archived:
            assert archived.extractfile("run.sh").read() == b"echo passed\n"
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(cpu_sim.subprocess, "run", fake_ssh)
    code = invoke("test", TITLE, "-w", str(ws), "--level", "sim", "--sha", sha)
    stdout = capsys.readouterr().out
    started, final = stdout.splitlines()
    report = json.loads(final)
    assert report["exit_code"] == code == (0 if status == "PASS" else 2)
    assert report["passed"] is (status == "PASS") and report["timing_source"] == "cpu_sim"
    assert report["host"] == report["compile_host"] == CPU and report["cases"] == [] and not report["formal"]
    assert f"/sim-runs/{report['run_id']}/report.json" in report["report"]
    assert json.loads(started.removeprefix("OPSB_RUN_STARTED "))["run_id"] == report["run_id"]
    log = ws / "run.out"
    log.write_text(stdout)
    record = {"request_id": "a" * 32, "problem": TITLE, "sha": sha, "level": "sim",
              "status": "running", "log": str(log), "formal": False}
    finalized = test_runs._finalize(ws, record, returncode=code)
    assert finalized["status"] == "finished" and f"sim {status}" in test_runs.compact_line(finalized)
    assert CPU in test_runs.compact_line(finalized)
    assert retest.intercept(ws, TITLE, sha, "sim") is None
    assert not list(case_map._reports(ws, TITLE, sha))
    assert ScoreEstimator(ws)._case_bench_minima(TITLE, sha) is None
    assert SubmissionGate(ws).evaluate_safety(TITLE, sha).code == "NO_VALIDATION_RECORD"


def test_sim_requires_cpu_pool_and_architect_can_submit(committed_tree, monkeypatch):
    ws, repo, sha = committed_tree
    with pytest.raises(RuntimeError, match="No CPU host configured"):
        cpu_sim.run(ws, TITLE, repo, sha, cfg={})
    with pytest.raises(SystemExit, match="opsb ssh pool --cpu --add"):
        invoke("test", TITLE, "-w", str(ws), "--level", "sim")
    monkeypatch.setattr(test_runs, "submit", lambda *a, **kw: {"status": "finished", "level": kw["level"]})
    assert call_tool("parhelion_test", {"problem": TITLE, "level": "sim"}, ws, role="architect")["level"] == "sim"


@pytest.mark.parametrize(("output", "expect_incompat"), [
    (b"kernel.asc:10:5: error: a type specifier is required\n__global__ __mix__(0, 1) __schedmode__(1) void k()\n", True),
    (b"[ERROR][CORE_0] error happened!\nSIGSEGV Signal catched\n[#3] AscendC::LocalTensor<float>::CreateTensor\nWrong Answer: idx.bin, mismatched=160/160\n", True),
    (b"Wrong Answer: out.bin, mismatched=4/16\nFAILED\n", False),
])
def test_sim_incompatibility_hint_and_error_extraction(committed_tree, monkeypatch, output, expect_incompat):
    ws, repo, sha = committed_tree
    ConfigRepository.save({"npu_ssh_host": NPU, "cpu_ssh_hosts": [CPU]})
    original = subprocess.run
    monkeypatch.setattr(cpu_sim.subprocess, "run",
                        lambda cmd, **k: SimpleNamespace(returncode=1, stdout=output) if cmd[0] == "ssh" else original(cmd, **k))
    report = cpu_sim.run(ws, TITLE, repo, sha, cfg={"cpu_ssh_hosts": [CPU]})
    assert not report["passed"]
    assert bool(report["digest"].get("hint")) is expect_incompat
    assert bool(report["summary"].get("incompat")) is expect_incompat
    if expect_incompat:
        assert "__CCE_KT_TEST__" in report["digest"]["hint"]
        line = test_runs.compact_line({"problem": TITLE, "sha": sha, "level": "sim",
                                       "digest": report["digest"], "error": report["error"]})
        assert "CPU TmSim does not support" in line
    else:
        assert "Wrong Answer" in report["error"]


def test_abi_cache_keeps_runtime_failure_and_isolates_toolchains(tmp_path, monkeypatch):
    abi = {CPU: ("aarch64", "2.31", "/toolkit/v1"), NPU: ("aarch64", "2.35", "/toolkit/v2")}
    monkeypatch.setattr(compile_offload, "probe_host_abi", abi.__getitem__)
    check = lambda **kw: compile_offload.check_offload_compatible(CPU, NPU, cache_dir=tmp_path, **kw)
    assert check(mode="off") == (False, "disabled")
    assert check(mode="on")[0]
    assert check()[0]
    compile_offload.mark_incompatible(CPU, NPU, "loader rejected build", cache_dir=tmp_path)
    assert check() == (False, "loader rejected build")
    abi[CPU] = ("aarch64", "2.31", "/toolkit/v3")
    assert check()[0]
    abi[CPU] = ("aarch64", "2.38", "/toolkit/v4")
    assert check() == (False, "CPU GLIBC is newer than NPU GLIBC")
    abi[CPU] = ("x86_64", "2.31", "/toolkit/v5")
    assert check() == (False, "architecture mismatch")


@pytest.mark.parametrize("outcome", ["success", "compile", "transport", "loader"])
def test_paired_offload_is_atomic(tmp_path, monkeypatch, outcome):
    ConfigRepository.save({"npu_ssh_host": NPU, "cpu_ssh_hosts": [CPU]})
    cfg = {"title": TITLE, "run_id": "run", "sha": "candidate", "compare": "base", "arch": "arch-v1"}
    report = {**cfg, "host": NPU, "formal": False, "experiment": "paired",
              "catalog": [{"id": "01", "source": "official"}], "selected": ["01"]}
    dest = tmp_path / "results" / TITLE / "candidate" / "bench-runs" / "run"
    dest.mkdir(parents=True)
    builds, remote, rejected = [], [], []
    monkeypatch.setattr(offload_plan, "committed_sources", lambda repo, sha: ({"main.asc": sha.encode(), "sample.py": b""}, {}))
    monkeypatch.setattr(offload_plan, "generate", lambda source, sample: ("generated-" + source, [], []))
    monkeypatch.setattr(compile_offload, "check_offload_compatible", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(compile_offload, "mark_incompatible", lambda *a: rejected.append(a))

    def build(host, sources, **kwargs):
        builds.append((host, kwargs["sha"], sources["main.asc"]))
        if outcome == "compile":
            return {"compile_failed": True, "error_summary": "kernel.asc: error: bad kernel"}
        if outcome == "transport" and kwargs["sha"] == "base":
            return {"infra_error": True, "error_summary": "connection failed"}
        return {"sample": b"ELF fixture", "build_sec": 5.7, "compiler_toolchain": "mock-sdk"}

    @contextmanager
    def connect(repo, sha, host, payload, env):
        assert host == NPU
        remote.append(payload)
        if outcome == "loader" and len(remote) == 1:
            events = [dict(event="prebuilt_load_error", detail="error while loading shared libraries")]
            rc = 127
        else:
            events = [dict(event="built"), dict(event="case", id="01", status="PASS")]
            rc = 0
        yield SimpleNamespace(stdout=["OPSB_CASE " + json.dumps(e) + "\n" for e in events], wait=lambda: rc)

    monkeypatch.setattr(compile_offload, "build_sample_on_cpu", build)
    monkeypatch.setattr(case_transport, "remote_case_process", connect)
    monkeypatch.setattr(case_bench, "warm_timing", lambda *a: ["fixture"])
    monkeypatch.setattr(case_bench, "pair_statistics", lambda *a: None)
    monkeypatch.setattr(case_bench, "build_digest", lambda *a: {})
    result = case_bench._execute_run(tmp_path, cfg, report, "", {}, None, dest, False)
    assert builds[0] == (CPU, "candidate", b"generated-candidate")
    if outcome == "compile":
        assert not remote and len(builds) == 1 and not result["built"] and "bad kernel" in result["error"]
        return
    assert builds[1] == (CPU, "base", b"generated-base")
    assert result["exit_code"] == 0
    present = lambda payload: ("prebuilt_sample" in payload, "prebuilt_base_sample" in payload)
    assert [present(p) for p in remote] == {
        "success": [(True, True)], "transport": [(False, False)],
        "loader": [(True, True), (False, False)],
    }[outcome]
    assert bool(rejected) is (outcome == "loader")
    assert result["compile_host"] == (CPU if outcome == "success" else NPU)


def test_daemon_frames_and_cpu_sim_slot_telemetry(tmp_path, monkeypatch):
    started, stopped = [], []
    monkeypatch.setattr(NpuStreamManager, "start", lambda self: started.append(self.host))
    monkeypatch.setattr(NpuStreamManager, "stop", lambda self: stopped.append(self.host))
    monkeypatch.setattr(NpuStreamManager, "snapshot", lambda self, **kw: {"ssh_host": self.host})
    runtime = OpsbDaemonRuntime(workspace=tmp_path, ssh_host=NPU, port=0, token="fixture")
    cfg = {"npu_ssh_host": NPU, "npu_ssh_hosts": ["device-two"], "cpu_ssh_hosts": [CPU]}
    runtime.sync_device_streams(cfg)
    runtime.sync_device_streams(cfg)
    assert started == ["device-two", CPU]
    first, extra, cpu = runtime.device_host_frames(full_history=False)
    assert first["host_role"] == extra["host_role"] == "npu" and "npu" not in first
    assert cpu["host_role"] == "cpu" and cpu["npu"]["ssh_host"] == CPU
    runtime.sync_device_streams({**cfg, "cpu_ssh_hosts": []})
    assert stopped == [CPU]
    slots = tmp_path / "sim_slots"
    locks = [{"path": str(slots / "slot-0.lock"), "waiting": False, "mode": "WRITE"},
             {"path": str(slots / "slot-1.lock"), "waiting": True, "mode": "WRITE"},
             {"path": str(tmp_path / "device0.lock"), "waiting": False, "mode": "WRITE"}]
    assert active_sim_slots(tmp_path, locks) == 1


@pytest.mark.parametrize(("code", "stdout", "stderr", "expected"), [
    (0, b'OPSB_BUILD_ARTIFACT {"kernel_o_sum_bytes":10,"build_sec":5}\n\x7fELFsample', b"", "sample"),
    (42, b"", b"kernel.asc:1:2: error: bad kernel\nOPSB_BUILD_COMPILER_FAILED\n", "compile_failed"),
    (255, b"", b"connection closed", "infra_error"),
])
def test_cpu_build_artifact_and_exit_protocol(monkeypatch, code, stdout, stderr, expected):
    def ssh(cmd, *, input, **kwargs):
        assert cmd[-2] == CPU
        assert "cmake" in cmd[-1] and "trap" in cmd[-1]
        with tarfile.open(fileobj=io.BytesIO(input)) as archive:
            assert archive.extractfile("src/main.asc").read() == b"generated"
            assert "lanes.py" in archive.getnames()
        return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(compile_offload.subprocess, "run", ssh)
    result = compile_offload.build_sample_on_cpu(CPU, {"main.asc": b"generated"}, arch="arch-v1")
    assert expected in result
    if expected == "sample":
        assert result["sample"] == b"\x7fELFsample" and result["kernel_o_bytes"] == 10
