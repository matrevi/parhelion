"""Compile-only check with the judge's toolchain and flags before a candidate is uploaded (4.1 #20).

Local suites build with the device host's own toolchain. The judge may compile with another
version and its own options, so a SHA can pass every local case and still fail online. This
module compiles the candidate on the device host with the toolchain configured as the judge's:
the `npu-test.py --build-only` template path, CPU lane only (`lanes.compile_lane` budget), no
device lock and no timing. The outcome is recorded next to the SHA's results, where gate
Stage 1 reads it: a compile failure rejects with the compiler's error lines.

Deployment facts stay out of the repository; `~/.parhelion/config.json` → `"device"` holds them:
  judge_toolchain_root   toolchain install on the device host matching the judge's version
  judge_toolchain_env    environment script to source (default `<root>/set_env.sh`)
  judge_compile_flags    extra CMake configure arguments (list, or one shell-quoted string)
  judge_cpu_auto_check   use the CPU login toolchain by default when no script is configured

CLI (`python -m scheduler.judge_compile`):
  check      compile now and write the record (blocking; minutes at most)
  preflight  for the uploader: upload / wait (a check was started or is running) / hold (failed)
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .parhelion_paths import atomic_write_json, problem_path, read_json_safe

RECORD = "judge-compile.json"
LABEL = "judge"
ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "runtime" / "npu-test.py"
CHECK_TIMEOUT_SEC = 900
HINT = "judge toolchain not configured (device.judge_toolchain_root); compile check skipped"
_FAILED_CMD = re.compile(r"\[TEMPLATE\] command failed \((\d+)\): (.*)")
_ERROR_LINE = re.compile(r"(?:^|\s)(?:fatal )?error[:\s]", re.IGNORECASE)


def _device(key: str) -> Any:
    """Read a typed deployment setting when the CLI package is available."""
    try:
        from opsb_core.device_env import device
        return device(key)
    except (ImportError, KeyError):
        return None


def settings() -> dict[str, Any]:
    root = str(_device("judge_toolchain_root") or "").strip()
    env_script = str(_device("judge_toolchain_env") or "").strip() or (root.rstrip("/") + "/set_env.sh" if root else "")
    raw = _device("judge_compile_flags")
    flags = shlex.split(raw) if isinstance(raw, str) else [str(f) for f in raw or []]
    identity = hashlib.sha256(json.dumps([env_script, flags]).encode()).hexdigest()[:16]
    return {"configured": bool(env_script), "toolchain_env": env_script, "flags": flags, "identity": identity}


def _cpu_host() -> str | None:
    from opsb_core.config import ConfigRepository
    from opsb_core.device_hosts import cpu_host_for

    return cpu_host_for(ConfigRepository.load())


def _compile_host(ws: Path) -> str:
    return _cpu_host() or _host()


def _effective_settings(host: str | None = None) -> dict[str, Any]:
    cfg = settings()
    if cfg["configured"] or _device("judge_cpu_auto_check") is False:
        return cfg
    cpu = _cpu_host()
    if cpu and host in (None, cpu):
        identity = hashlib.sha256(json.dumps([cpu, cfg["flags"]]).encode()).hexdigest()[:16]
        return {**cfg, "configured": True, "identity": identity}
    return cfg


def preflight_configured() -> bool:
    """Whether the deployed toolchain or CPU login toolchain can preflight an upload."""
    return bool(_effective_settings()["configured"])


def record_path(ws: Path, title: str, sha: str) -> Path:
    return Path(ws) / "results" / title / sha / RECORD


@contextmanager
def _check_lock(path: Path, inherited_fd: int | None = None, *, wait: bool = False):
    """Reserve the same candidate for preflight children and direct checks."""
    lock_path = path.with_name(f".{RECORD}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("ab") if inherited_fd is None else os.fdopen(inherited_fd, "ab")
    with handle:
        fd = handle.fileno()
        if inherited_fd is not None and not os.path.samestat(os.fstat(fd), lock_path.stat()):
            raise ValueError("compile lock descriptor does not match the candidate")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if wait:
                raise
            yield None
        else:
            # Closing releases the parent's copy; a spawned check still owns its inherited copy.
            yield fd


def read_record(ws: Path, title: str, sha: str, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The record for this SHA made with the currently configured toolchain and flags, else None."""
    cfg = cfg or _effective_settings()
    try:
        doc = json.loads(record_path(ws, title, sha).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("sha") != sha or doc.get("identity") != cfg["identity"]:
        return None
    return doc


def error_summary(log: str, limit: int = 6) -> str:
    """Compiler error lines (file name and position kept, directories dropped), else the tail."""
    lines: list[str] = []
    for raw in log.splitlines():
        line = raw.strip()
        if not line or not _ERROR_LINE.search(line) or line.startswith("[TEMPLATE]"):
            continue
        line = re.sub(r"(?:/[^\s:/]+)+/([^\s:/]+:\d+)", r"\1", line)[:240]
        if line not in lines:
            lines.append(line)
        if len(lines) >= limit:
            break
    if not lines:
        lines = [ln.strip()[:240] for ln in log.splitlines() if ln.strip()][-3:]
    return " | ".join(lines)


def classify(returncode: int, log: str) -> str:
    """pass; fail (the build step failed: the candidate's fault); error (transport, fetch, configure)."""
    if returncode == 0:
        return "pass"
    failed = _FAILED_CMD.findall(log)
    return "fail" if failed and "cmake --build" in failed[-1][1] else "error"


def run_check(ws: Path, title: str, sha: str, *, host: str | None = None,
              timeout: float = CHECK_TIMEOUT_SEC, python: str = sys.executable,
              _claim_fd: int | None = None) -> dict[str, Any]:
    """Compile `sha` with the judge toolchain on the device host and record the outcome."""
    ws = Path(ws).expanduser().resolve()
    cfg = _effective_settings(host)
    base = {"version": 1, "title": title, "sha": sha, "identity": cfg["identity"],
            "toolchain_env": cfg["toolchain_env"], "flags": cfg["flags"]}
    if not cfg["configured"]:
        return {**base, "status": "skipped", "ok": True, "reason": HINT}
    path = record_path(ws, title, sha)
    marker = path.with_name(f".{RECORD}.running")
    with _check_lock(path, _claim_fd, wait=True) as lock:
        assert lock is not None
        atomic_write_json(marker, {"pid": os.getpid(), "identity": cfg["identity"], "started": time.time()})
        try:
            record = _compile(ws, title, sha, host, timeout, python, base, lock)
            atomic_write_json(path, record)
            return record
        finally:
            marker.unlink(missing_ok=True)


def _compile(ws: Path, title: str, sha: str, host: str | None, timeout: float,
             python: str, base: dict[str, Any], lock: int) -> dict[str, Any]:
    repo = problem_path(ws, title)
    if repo is None or not all((repo / name).is_file() for name in ("CMakeLists.txt", "run.sh", "kernel.asc")):
        return {**base, "status": "skipped", "ok": True,
                "reason": "only template problems (CMakeLists.txt, run.sh, kernel.asc) are checked"}
    host = host or _compile_host(ws)
    env = dict(os.environ, OPSB_TOOLCHAIN_ENV=base["toolchain_env"], OPSB_COMPILE_CHECK=LABEL,
               OPSB_CMAKE_ARGS=json.dumps(base["flags"]))
    cmd = [python, str(RUNNER), title, "--sha", sha, "--build-only", "--npu-host", host, "--workspace", str(ws)]
    started = time.monotonic()
    try:
        # If the check controller dies, keep the claim until the local build helper exits.
        proc = subprocess.run(cmd, cwd=str(ws), env=env, capture_output=True, text=True,
                              timeout=timeout, pass_fds=(lock,))
        code, output = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        code, output = -1, f"compile check did not finish: {exc}"
    log_file = Path(ws) / "results" / title / sha / f"{LABEL}-build.log"
    try:
        log = log_file.read_text(encoding="utf-8", errors="replace") or output
    except OSError:
        log = output
    status = classify(code, log)
    return {**base, "status": status, "ok": status != "fail", "exit_code": code,
            "seconds": round(time.monotonic() - started, 2), "host": host,
            "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "log": str(log_file) if log_file.is_file() else None,
            "summary": "" if status == "pass" else error_summary(log)}


def _host() -> str:
    try:
        from opsb_core.config import ConfigRepository  # type: ignore
        return str(ConfigRepository.load().get("npu_ssh_host") or "npu")
    except Exception:
        return "npu"


def stage1(ws: Path, title: str, sha: str) -> tuple[dict[str, Any] | None, str]:
    """Gate Stage 1 hook: (rejection fields or None, note appended to the passing reason)."""
    try:
        cfg = _effective_settings()
    except (TypeError, ValueError) as exc:
        return None, f"; judge compile check error: {str(exc)[:120]}"
    if not cfg["configured"]:
        return None, "; judge compile check: not configured"
    doc = read_record(ws, title, sha, cfg)
    status = (doc or {}).get("status")
    if status == "fail":
        return {"code": "JUDGE_COMPILE_FAILED",
                "reason": "Does not compile with the judge toolchain: " + str(doc.get("summary") or "see log"),
                "metrics": {"log": doc.get("log"), "exit_code": doc.get("exit_code")}}, ""
    if status == "pass":
        return None, "; compiles with the judge toolchain"
    if status in ("error", "skipped"):
        return None, f"; judge compile check {status}: {str(doc.get('summary') or doc.get('reason') or '')[:120]}"
    return None, "; judge compile check pending (runs before upload)"


def preflight(ws: Path, title: str, sha: str, *, python: str = sys.executable) -> dict[str, Any]:
    """Decide for the uploader without blocking; start the check in the background when missing."""
    ws = Path(ws).expanduser().resolve()
    cfg = _effective_settings()
    if not cfg["configured"]:
        return {"action": "upload", "status": "unconfigured", "reason": HINT}
    path = record_path(ws, title, sha)
    marker = path.with_name(f".{RECORD}.running")
    with _check_lock(path) as lock:
        if lock is None:
            running, _ = read_json_safe(marker, retries=0)
            pid = running.get("pid") if isinstance(running, dict) else None
            return {"action": "wait", "status": "running", **({"pid": pid} if pid else {})}
        doc = read_record(ws, title, sha, cfg)
        if doc and doc.get("status") in ("pass", "error", "skipped", "fail"):
            return {"action": "hold" if doc["status"] == "fail" else "upload",
                    "status": doc["status"], "reason": doc.get("summary") or doc.get("reason") or ""}
        marker.unlink(missing_ok=True)
        with (path.parent / f"{LABEL}-compile-check.out").open("ab") as out:
            child = subprocess.Popen([python, "-m", "scheduler.judge_compile", "check", "--workspace", str(ws),
                                      "--title", title, "--sha", sha, "--claim-fd", str(lock)],
                                     cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                     start_new_session=True, pass_fds=(lock,))
    return {"action": "wait", "status": "started", "pid": child.pid}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scheduler.judge_compile", description=__doc__.split("\n")[0])
    parser.add_argument("action", choices=("check", "preflight", "show"))
    parser.add_argument("--workspace", "-w", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--host")
    parser.add_argument("--claim-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    ws = Path(args.workspace).expanduser().resolve()
    if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        parser.error("--sha must be a full 40-character commit")
    if args.action == "check":
        doc = run_check(ws, args.title, args.sha, host=args.host, _claim_fd=args.claim_fd)
    elif args.action == "preflight":
        doc = preflight(ws, args.title, args.sha)
    else:
        doc = read_record(ws, args.title, args.sha) or {"status": "none", **_effective_settings()}
    print(json.dumps(doc, ensure_ascii=False))
    return 1 if doc.get("status") == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
