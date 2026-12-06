"""Polling-start engine for CANNLab servers when NPU/CPU capacity is temporarily unavailable."""
from __future__ import annotations

import datetime
import inspect
import os
import re
import signal
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import discover_default_workspace, read_json, resolve_python_exe
from .cannlab_core import atomic_write_json, file_lock, get_account, now_iso, polls_dir, run_cannlab, status_name
from .cannlab_service import connect_environment, recover_environment, start_environment
from .cannlab_tunnels import sync_account_authorized_keys

BOOT_ROLLBACK_STATES = frozenset({"STOPPED", "CREATE_FAILED", "EXCEPTION"})


def _job_path(job_id: str) -> Path:
    if not re.fullmatch(r"poll-[0-9a-f]{10}", job_id):
        raise ValueError("Invalid CANNLab poll job ID")
    return polls_dir() / f"{job_id}.json"


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _save_job(job: dict[str, Any]) -> bool:
    p = _job_path(str(job["id"]))
    with file_lock(p.with_suffix(".lock")):
        current = read_json(p, {})
        if isinstance(current, dict) and current.get("id") == job["id"]:
            if current.get("state") != "polling" or current.get("cancel_requested"):
                return False
            if "interval_sec" in current:
                job["interval_sec"] = current["interval_sec"]
        atomic_write_json(p, job)
    return True


def _load_job(job_id: str) -> dict[str, Any] | None:
    p = _job_path(job_id)
    if not p.is_file():
        return None
    raw = read_json(p, {})
    return raw if isinstance(raw, dict) and raw.get("id") else None


def list_polls(*, limit: int = 20) -> list[dict[str, Any]]:
    d = polls_dir()
    if not d.is_dir():
        return []
    active: list[dict[str, Any]] = []
    recent: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        job = read_json(p, {})
        if not isinstance(job, dict) or not job.get("id"):
            continue
        if job.get("state") == "polling" and job.get("background"):
            pid = job.get("pid")
            if pid and pid != os.getpid() and not _pid_alive(pid):
                # The worker may have saved its terminal state between our read and the PID check.
                job = read_json(p, job)
                if job.get("state") == "polling":
                    message = "后台轮询进程意外退出"
                    finished = datetime.datetime.fromtimestamp(p.stat().st_mtime, datetime.timezone.utc)
                    job.update(state="failed", phase="failed", phase_message=message, last_error=message,
                               last_error_kind="worker_error", next_attempt_at=None, finished_at=finished.isoformat())
        if job.get("state") == "polling":
            active.append(job)
        elif len(recent) < limit:
            recent.append(job)
    return active + recent[:max(0, limit - len(active))]


def stop_poll(job_id: str) -> dict[str, Any]:
    p = _job_path(job_id)
    if not p.is_file():
        return {"ok": False, "error": f"未找到轮询任务: {job_id}"}
    with file_lock(p.with_suffix(".lock")):
        job = read_json(p, {})
        if not isinstance(job, dict) or not job.get("id"):
            return {"ok": False, "error": f"无效的轮询任务: {job_id}"}
        if job.get("state") != "polling":
            return {"ok": True, "job": job}
        job.update(cancel_requested=True, state="cancelled", phase="cancelled",
                   phase_message="已停止抢卡", next_attempt_at=None, finished_at=now_iso())
        atomic_write_json(p, job)
    pid = job.get("pid")
    if isinstance(pid, int) and pid > 0 and pid != os.getpid() and _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    return {"ok": True, "job": job}


def start_poll(
    account_id: str,
    env_id: str,
    *,
    env_name: str = "",
    interval_sec: int = 1,
    max_attempts: int = 0,
    timeout_sec: int = 3600,
    auto_connect: bool = True,
    alias: str = "",
    local_port: int = 0,
    activate: bool = False,
    pool: bool = False,
    cpu_pool: bool = False,
    force_npu_bind: bool = False,
    recover_on_exception: bool = False,
    background: bool = True,
) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"未找到账号: {account_id}"}

    interval_sec = max(1, int(interval_sec))
    job_id = f"poll-{uuid.uuid4().hex[:10]}"
    job: dict[str, Any] = {
        "id": job_id,
        "account_id": account_id,
        "env_id": env_id,
        "env_name": env_name or env_id[:12],
        "state": "polling",
        "phase": "polling",
        "phase_message": f"等待抢卡 · {interval_sec}s/次",
        "env_status": None,
        "boot_rollbacks": 0,
        "attempt": 0,
        "interval_sec": interval_sec,
        "max_attempts": max(0, int(max_attempts)),
        "timeout_sec": max(0, int(timeout_sec)),
        "auto_connect": bool(auto_connect),
        "alias": alias,
        "local_port": int(local_port),
        "activate": bool(activate),
        "pool": bool(pool),
        "cpu_pool": bool(cpu_pool),
        "force_npu_bind": force_npu_bind,
        "recover_on_exception": bool(recover_on_exception),
        "background": bool(background),
        "pid": None if background else os.getpid(),
        "cancel_requested": False,
        "started_at": now_iso(),
        "last_attempt_at": None,
        "next_attempt_at": now_iso(),
        "finished_at": None,
        "last_error": None,
        "last_error_kind": None,
        "last_hint": None,
        "connect_result": None,
    }
    with file_lock(polls_dir() / ".start.lock"):
        for existing in list_polls(limit=0):
            if existing.get("account_id") == account_id and existing.get("env_id") == env_id:
                return {"ok": True, "already_running": True, "job": existing}
        _save_job(job)

    if not background:
        rc = run_poll_loop(job_id)
        final = _load_job(job_id) or job
        return {"ok": rc == 0 and final.get("state") == "succeeded", "job": final}

    py = resolve_python_exe(discover_default_workspace())
    cli_bin = Path(__file__).resolve().parents[2] / "opsb"
    try:
        proc = subprocess.Popen(
            [py, str(cli_bin), "cannlab", "_poll-worker", job_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        message = f"无法启动后台轮询进程: {exc}"
        _finish_job(job, "failed", message, error_kind="worker_error")
        return {"ok": False, "error": message, "job": _load_job(job_id) or job}
    # The child may already have connected. Never replace its progress with the launch snapshot.
    path = _job_path(job_id)
    with file_lock(path.with_suffix(".lock")):
        job = read_json(path, job)
        if job["pid"] is None:
            job["pid"] = proc.pid
            atomic_write_json(path, job)
    return {"ok": True, "job": job}


def _active_job(job_id: str) -> dict[str, Any] | None:
    job = _load_job(job_id)
    if job and job.get("state") == "polling" and not job.get("cancel_requested"):
        return job
    return None


def _set_phase(job: dict[str, Any], phase: str, message: str, **fields: Any) -> bool:
    job.update(phase=phase, phase_message=message, **fields)
    return _save_job(job)


def _finish_job(job: dict[str, Any], state: str, message: str, *, error_kind: str | None = None) -> int:
    saved = _set_phase(
        job, state, message, state=state, finished_at=now_iso(), next_attempt_at=None,
        last_error=message if state == "failed" else None,
        last_error_kind=error_kind, last_hint=job.get("last_hint") if state == "failed" else None,
    )
    return 0 if saved and state == "succeeded" else 1


def _error_message(result: dict[str, Any], fallback: str) -> str:
    error = result.get("error")
    if isinstance(error, dict):
        error = error.get("message")
    return str(error or fallback)


def _wait_until(job_id: str, deadline: float) -> bool:
    while _active_job(job_id):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(0.25, remaining))
    return False


def _watch_boot(
    job: dict[str, Any], account: dict[str, Any], status: str, deadline: float
) -> dict[str, Any] | None:
    job_id = str(job["id"])
    env_id = str(job["env_id"])
    if not _set_phase(job, "booting", f"启动已受理 ({status})，监控开机...", env_status=status):
        return None
    boot_deadline = min(deadline, time.monotonic() + 240)
    while _active_job(job_id):
        t0 = time.monotonic()
        if t0 >= boot_deadline:
            return {"ok": False, "error": "等待容器开机超时", "error_kind": "timeout"}
        result = run_cannlab(account, ["env", "show", env_id], timeout=min(10.0, boot_deadline - t0))
        if not _active_job(job_id):
            return None
        if not result.get("ok") and not result.get("retryable"):
            return result
        data = result.get("data")
        env = data.get("environment", data) if isinstance(data, dict) else None
        if result.get("ok") and isinstance(env, dict):
            # Preserve an explicit rollback status even if the provider also gives an error code.
            observed = status_name(env.get("status"))
            if observed not in BOOT_ROLLBACK_STATES:
                observed = status_name(env.get("status"), env.get("error_code"))
            if observed == "RUNNING":
                return {"ok": True, "status": observed}
            if observed in BOOT_ROLLBACK_STATES:
                return {"ok": False, "status": observed, "boot_rollback": True}
            if observed != "UNKNOWN" and observed != status:
                status = observed
                if not _set_phase(job, "booting", f"等待容器开机 ({status})...", env_status=status):
                    return None
        if not _wait_until(job_id, min(boot_deadline, t0 + 2)):
            return None
    return None


def _pace_retry(job: dict[str, Any], attempt_t0: float, deadline: float, *, min_delay: float = 0.0) -> None:
    delay = None
    wall_start = datetime.datetime.fromisoformat(job["last_attempt_at"])
    while (current := _active_job(str(job["id"]))) is not None:
        updated_interval = max(1, int(current.get("interval_sec") or 1))
        effective_delay = max(float(updated_interval), float(min_delay))
        next_attempt = min(deadline, attempt_t0 + effective_delay)
        remaining = next_attempt - time.monotonic()
        if remaining <= 0:
            return
        if effective_delay != delay:
            delay = effective_delay
            if next_attempt < deadline:
                job["next_attempt_at"] = (wall_start + datetime.timedelta(seconds=delay)).isoformat()
            else:
                job["next_attempt_at"] = None
            if not _save_job(job):
                return
        time.sleep(min(0.2, remaining))


def _probe_ssh(alias: str) -> bool:
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", alias, "true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=7.0,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _verify_and_lock_card(acct: dict[str, Any], env_id: str, alias: str) -> bool:
    if _probe_ssh(alias):
        return True
    sync_account_authorized_keys(acct, env_id)
    for retry in range(3):
        if retry:
            time.sleep(1.5)
        if _probe_ssh(alias):
            return True
    return False


def _connect_and_lock(job: dict[str, Any], account: dict[str, Any]) -> int:
    job_id = str(job["id"])
    env_id = str(job["env_id"])
    if not _set_phase(job, "connecting", "开机成功，正在建隧道并绑定设备池...", env_status="RUNNING"):
        return 1
    for retries in range(4):
        result = connect_environment(
            str(job["account_id"]), env_id,
            alias=str(job.get("alias") or ""),
            local_port=int(job.get("local_port") or 0),
            activate=bool(job.get("activate")),
            pool=bool(job.get("pool")),
            cpu_pool=bool(job.get("cpu_pool")),
            force_npu_bind=job.get("force_npu_bind") is True,
            start_if_stopped=False,
        )
        job["connect_result"] = result
        if result.get("ok"):
            break
        detail = result.get("detail")
        error_kind = result.get("error_kind") or (detail.get("error_kind") if isinstance(detail, dict) else None)
        message = _error_message(result, "建立隧道失败")
        if retries == 3 or error_kind not in {"tunnel_error", "transient_api", "timeout"}:
            return _finish_job(job, "failed", message, error_kind=error_kind or "tunnel_error")
        if not _set_phase(job, "connecting", f"隧道建立失败，准备重试 ({retries + 1}/3)：{message}"):
            return 1
        if not _wait_until(job_id, time.monotonic() + 2):
            return 1

    alias = str(result.get("alias") or "")
    if alias:
        if not _set_phase(job, "locking", f"隧道已通 ({alias})，校验 SSH 并快速占卡..."):
            return 1
        if not _verify_and_lock_card(account, env_id, alias):
            return _finish_job(job, "failed", f"免密 SSH 校验失败 ({alias})", error_kind="ssh_unavailable")
    if result.get("npu_bound") or result.get("cpu_bound"):
        message = f"已占卡并入池 ({alias})"
    else:
        message = f"已占卡，SSH 已就绪 ({alias})" if alias else "容器已开机，隧道已连接"
    return _finish_job(job, "succeeded", message)


def run_poll_loop(job_id: str) -> int:
    job = _active_job(job_id)
    if job is None:
        return 1
    job["pid"] = os.getpid()
    if not _save_job(job):
        return 1

    account_id, env_id = str(job["account_id"]), str(job["env_id"])
    account = get_account(account_id)
    if account is None:
        return _finish_job(job, "failed", f"未找到账号: {account_id}")
    timeout = int(job.get("timeout_sec") or 0)
    deadline = time.monotonic() + timeout if timeout else float("inf")
    max_attempts = int(job.get("max_attempts") or 0)
    start_options = {"wait": False}
    params = inspect.signature(start_environment).parameters
    if "inspect_on_error" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        start_options["inspect_on_error"] = False
    lock_streak = 0

    while (cur := _active_job(job_id)) is not None:
        attempt_t0 = time.monotonic()
        attempt = int(cur.get("attempt") or 0) + 1
        if max_attempts and attempt > max_attempts:
            message = f"已达到最大轮询次数 ({max_attempts})"
            if cur.get("last_error"):
                message += f"：{cur['last_error']}"
            return _finish_job(cur, "failed", message,
                               error_kind=cur.get("last_error_kind"))
        if attempt_t0 >= deadline:
            return _finish_job(cur, "failed", f"轮询启动超时 ({timeout}s)", error_kind="timeout")
        if not _set_phase(cur, "polling", f"第 {attempt} 次尝试启动...", attempt=attempt,
                          last_attempt_at=now_iso(), next_attempt_at=None):
            return 1

        result = start_environment(account_id, env_id, **start_options)
        if not _active_job(job_id):
            return 1
        if not result.get("ok") and result.get("error_kind") == "runtime_exception" and cur.get("recover_on_exception"):
            result = recover_environment(account_id, env_id)

        if result.get("ok"):
            status = str(result.get("status") or "").strip().upper()
            if status and status != "RUNNING":
                result = _watch_boot(cur, account, status, deadline)
                if result is None:
                    return 1
            if result.get("ok"):
                cur["env_status"] = "RUNNING"
                if cur.get("auto_connect"):
                    return _connect_and_lock(cur, account)
                return _finish_job(cur, "succeeded", "容器已开机 (RUNNING)")

        if result.get("boot_rollback"):
            status = result["status"]
            message = f"开机回滚 ({status})，立即继续抢卡"
            if not _set_phase(cur, "polling", message, env_status=status,
                              boot_rollbacks=int(cur.get("boot_rollbacks") or 0) + 1,
                              last_error=message, last_error_kind="boot_rollback", last_hint=None):
                return 1
            if status == "EXCEPTION" and cur.get("recover_on_exception") and _active_job(job_id):
                recover_environment(account_id, env_id)
            continue

        message = _error_message(result, "启动失败")
        cur["last_hint"] = result.get("hint")
        cur["env_status"] = result.get("status") or cur.get("env_status")
        error_kind = result.get("error_kind") or "unknown"
        if not result.get("retryable"):
            return _finish_job(cur, "failed", message, error_kind=error_kind)
        if "423" in message.lower():
            lock_streak += 1
            cooldown = max(int(cur.get("interval_sec") or 1), min(30, 10 * lock_streak))
            phase_msg = f"第 {attempt} 次触发限流锁 (HTTP 423)，冷却 {cooldown}s 后继续抢卡"
        else:
            lock_streak = 0
            cooldown = 0
            phase_msg = f"第 {attempt} 次未抢到：{message[:60]}"
        if not _set_phase(cur, "polling", phase_msg,
                          last_error=message, last_error_kind=error_kind):
            return 1
        if not max_attempts or attempt < max_attempts:
            _pace_retry(cur, attempt_t0, deadline, min_delay=float(cooldown))
    return 1
