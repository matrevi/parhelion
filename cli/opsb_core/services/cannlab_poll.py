"""Polling-start engine for CANNLab servers when NPU/CPU capacity is temporarily unavailable."""
from __future__ import annotations

import datetime
import os
import re
import signal
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import discover_default_workspace, read_json, resolve_python_exe
from .cannlab_core import atomic_write_json, file_lock, get_account, now_iso, polls_dir
from .cannlab_service import connect_environment, recover_environment, start_environment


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


def _save_job(job: dict[str, Any]) -> None:
    p = _job_path(str(job["id"]))
    with file_lock(p.with_suffix(".lock")):
        atomic_write_json(p, job)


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
    jobs: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        job = read_json(p, {})
        if not isinstance(job, dict) or not job.get("id"):
            continue
        if job.get("state") == "polling" and job.get("background"):
            pid = job.get("pid")
            if pid and pid != os.getpid() and not _pid_alive(pid):
                job["state"] = "failed"
                job["last_error"] = job.get("last_error") or "后台轮询进程意外退出"
                job["finished_at"] = now_iso()
                _save_job(job)
        jobs.append(job)
        if len(jobs) >= limit:
            break
    return jobs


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
        job["cancel_requested"] = True
        job["state"] = "cancelled"
        job["finished_at"] = now_iso()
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
    interval_sec: int = 15,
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

    for existing in list_polls(limit=50):
        if existing.get("account_id") == account_id and existing.get("env_id") == env_id and existing.get("state") == "polling":
            return {"ok": True, "already_running": True, "job": existing}

    job_id = f"poll-{uuid.uuid4().hex[:10]}"
    job: dict[str, Any] = {
        "id": job_id,
        "account_id": account_id,
        "env_id": env_id,
        "env_name": env_name or env_id[:12],
        "state": "polling",
        "attempt": 0,
        "interval_sec": max(5, int(interval_sec)),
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
    _save_job(job)

    if not background:
        rc = run_poll_loop(job_id)
        final = _load_job(job_id) or job
        return {"ok": rc == 0 and final.get("state") == "succeeded", "job": final}

    py = resolve_python_exe(discover_default_workspace())
    cli_bin = Path(__file__).resolve().parents[2] / "opsb"
    proc = subprocess.Popen(
        [py, str(cli_bin), "cannlab", "_poll-worker", job_id],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    # The child may already have connected. Never replace its progress with the launch snapshot.
    path = _job_path(job_id)
    with file_lock(path.with_suffix(".lock")):
        job = read_json(path, job)
        if job["pid"] is None:
            job["pid"] = proc.pid
            atomic_write_json(path, job)
    return {"ok": True, "job": job}


def run_poll_loop(job_id: str) -> int:
    job = _load_job(job_id)
    if job is None:
        return 1
    job["pid"] = os.getpid()
    _save_job(job)
    t_start = time.monotonic()

    while True:
        cur = _load_job(job_id) or job
        if cur.get("cancel_requested") or cur.get("state") == "cancelled":
            cur["state"] = "cancelled"
            cur["finished_at"] = cur.get("finished_at") or now_iso()
            _save_job(cur)
            return 1

        max_att = int(cur.get("max_attempts") or 0)
        if max_att > 0 and int(cur.get("attempt") or 0) >= max_att:
            cur["state"] = "failed"
            cur["last_error"] = cur.get("last_error") or f"已达到最大轮询次数 ({max_att})"
            cur["finished_at"] = now_iso()
            _save_job(cur)
            return 1

        timeout_sec = int(cur.get("timeout_sec") or 0)
        if timeout_sec > 0 and (time.monotonic() - t_start) >= timeout_sec:
            cur["state"] = "failed"
            cur["last_error"] = cur.get("last_error") or f"轮询启动超时 ({timeout_sec}s)"
            cur["finished_at"] = now_iso()
            _save_job(cur)
            return 1

        cur["attempt"] = int(cur.get("attempt") or 0) + 1
        cur["last_attempt_at"] = now_iso()
        cur["next_attempt_at"] = None
        _save_job(cur)

        res = start_environment(str(cur["account_id"]), str(cur["env_id"]), wait=True)
        if not res.get("ok") and res.get("error_kind") == "runtime_exception" and cur.get("recover_on_exception"):
            res = recover_environment(str(cur["account_id"]), str(cur["env_id"]))

        if res.get("ok"):
            if cur.get("auto_connect"):
                cres = connect_environment(
                    str(cur["account_id"]),
                    str(cur["env_id"]),
                    alias=str(cur.get("alias") or ""),
                    local_port=int(cur.get("local_port") or 0),
                    activate=bool(cur.get("activate")),
                    pool=bool(cur.get("pool")),
                    cpu_pool=bool(cur.get("cpu_pool")),
                    force_npu_bind=cur.get("force_npu_bind") is True,
                    start_if_stopped=False,
                )
                cur["connect_result"] = cres
                if not cres.get("ok"):
                    cur["state"] = "failed"
                    cur["last_error"] = cres.get("error")
                    cur["last_error_kind"] = "tunnel_error"
                    cur["finished_at"] = now_iso()
                    _save_job(cur)
                    return 1
            cur["state"] = "succeeded"
            cur["last_error"] = None
            cur["last_error_kind"] = None
            cur["finished_at"] = now_iso()
            _save_job(cur)
            return 0

        err = res.get("error") or {}
        err_msg = err.get("message") if isinstance(err, dict) else str(err)
        cur["last_error"] = err_msg or "启动失败"
        cur["last_error_kind"] = res.get("error_kind") or "unknown"
        cur["last_hint"] = res.get("hint") or ""

        if not res.get("retryable"):
            cur["state"] = "failed"
            cur["finished_at"] = now_iso()
            _save_job(cur)
            return 1

        interval = max(5, int(cur.get("interval_sec") or 15))
        nxt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=interval)
        cur["next_attempt_at"] = nxt.isoformat()
        _save_job(cur)

        slept = 0.0
        while slept < interval:
            chk = _load_job(job_id)
            if chk and (chk.get("cancel_requested") or chk.get("state") == "cancelled"):
                chk["state"] = "cancelled"
                chk["finished_at"] = chk.get("finished_at") or now_iso()
                _save_job(chk)
                return 1
            time.sleep(0.5)
            slept += 0.5
