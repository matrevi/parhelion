"""Status code mapping and structured error classification for CANNLab environments & CLI."""
from __future__ import annotations

import json
import re
from typing import Any

STATUS_MAP: dict[int, str] = {
    -1: "CREATE_FAILED",
    1: "CREATING",
    2: "RUNNING",
    3: "BOOTING",
    4: "STOPPED",
    5: "STOPPING",
    6: "DELETING",
    7: "ARCHIVING",
    8: "RESTARTING",
    9: "EXCEPTION",
}

DEVENV_ERROR_DETAILS: dict[str, str] = {
    "devenv.0001": "容器启动或运行时发生故障 (hasFailure)",
    "devenv.0002": "拉取容器镜像失败 (pullImageFailed)",
    "devenv.0003": "当前规格资源不足，无法调度 (unschedulable)",
    "devenv.0004": "未知后端错误 (unknownError)",
}

NO_RESOURCE_PATTERNS = (
    "http 400",
    "devenv.0003",
    "unschedulable",
    "资源不足",
    "暂无可用资源",
    "库存不足",
    "没有可用资源",
    "调度失败",
    "insufficient resource",
    "no available resource",
    "resource shortage",
    "out of capacity",
    "capacity exceeded",
    "sold out",
    "no free npu",
    "allocate resource failed",
)

TRANSIENT_API_PATTERNS = (
    "http 423",
    "http 429",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "too many requests",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)

QUOTA_EXHAUSTED_PATTERNS = (
    "卡时不足",
    "卡时已用完",
    "核时不足",
    "额度不足",
    "额度已用完",
    "余额不足",
    "usedup",
    "quota exhausted",
    "insufficient quota",
    "insufficient balance",
)

AUTH_ERROR_PATTERNS = (
    "authentication_required",
    "authentication_failed",
    "token_invalid",
    "token无效",
    "尚未登录",
    "未登录",
    "unauthorized",
    "http 401",
    "http 403",
    "拒绝当前身份",
)

RUNTIME_ERROR_PATTERNS = (
    "devenv.0001",
    "devenv.0002",
    "devenv.0004",
    "exception",
    "environment_recovery_failed",
    "pullimagefailed",
    "hasfailure",
    "启动失败",
    "运行异常",
)

TUNNEL_ERROR_PATTERNS = (
    "websocket_error",
    "ssh_unavailable",
    "ssh_state_error",
    "ssh_handshake_transport_failed",
    "connection_host_error",
    "connection refused",
    "port-forward",
    "address already in use",
    "port in use",
)


def status_name(raw_status: Any, error_code: Any = None) -> str:
    if isinstance(raw_status, int):
        if raw_status == 9 or (error_code and raw_status not in (2,)):
            return "EXCEPTION"
        return STATUS_MAP.get(raw_status, f"UNKNOWN({raw_status})")
    s = str(raw_status or "").strip().upper()
    if s.lstrip("-").isdigit():
        return status_name(int(s), error_code)
    return s or "UNKNOWN"


def parse_npu_spec(desc: str, content_json: str = "") -> tuple[int, str]:
    """Return `(npu_count, npu_model)` from environment description or content JSON."""
    if content_json:
        try:
            doc = json.loads(content_json)
            cond = (doc.get("content") or doc).get("conditions") or {}
            npu = cond.get("npu") or {}
            if isinstance(npu, dict) and npu.get("size"):
                return int(npu.get("size") or 0), str(npu.get("type") or "NPU")
        except Exception:
            pass
    m = re.search(r"(\d+)\s*\*\s*NPU\s*([A-Za-z0-9_-]+)?", desc or "", re.I)
    if m:
        return int(m.group(1)), (m.group(2) or "NPU").upper()
    if "NPU" in (desc or "").upper():
        return 1, "NPU"
    return 0, "CPU"


def classify_cannlab_error(
    error_code: str = "",
    message: str = "",
    detail: str = "",
    env_error_code: str = "",
) -> tuple[str, bool, str]:
    """Classify a CANNLab CLI / backend failure into `(error_kind, retryable, hint)`."""
    combined = " ".join([error_code, env_error_code, message, detail]).lower()
    if any(p in combined for p in AUTH_ERROR_PATTERNS):
        return "auth_error", False, "请重新登录该 CANNLab 账号 (cannlab login)"
    if any(p in combined for p in QUOTA_EXHAUSTED_PATTERNS):
        return "quota_exhausted", False, "该账号卡时/额度不足，请切换账号或补充卡时"
    if any(p in combined for p in NO_RESOURCE_PATTERNS):
        return "no_resources", True, "当前规格资源不足，可开启轮询启动等待抢卡"
    if any(p in combined for p in TRANSIENT_API_PATTERNS):
        return "transient_api", True, "云端接口短暂繁忙，自动重试中"
    if any(p in combined for p in TUNNEL_ERROR_PATTERNS):
        return "tunnel_error", True, "WSS/SSH 隧道异常，可尝试重建连接或刷新 SSH 凭据"
    if any(p in combined for p in RUNTIME_ERROR_PATTERNS):
        hint = DEVENV_ERROR_DETAILS.get(env_error_code.lower(), "实例运行异常，可尝试 env recover 关机重启恢复")
        return "runtime_exception", False, hint
    if "timeout" in combined or "timed out" in combined or "deadline exceeded" in combined:
        return "timeout", True, "操作超时，可重试或使用轮询启动"
    return "unknown", False, message or detail or "未知错误"
