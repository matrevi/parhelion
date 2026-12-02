"""Unified Task Sequence Scheduler & 4-Stage Submission Gate for OpsSupervisor.

Pure Python 3 standard-library package embedded by both `OpsSupervisor.app`
and the `opsb` CLI to manage:
  1. Expected Score Estimation & Empirical Frontier Headroom (`estimator.py`)
  2. 4-Stage Statistical & Safety Submission Gate + Token Bucket (`gate.py`)
  3. Split-Phase + MLFQ (Q0/Q1) + WSPT Value-Density NPU Scheduler (`npu_scheduler.py`)
  4. B0 Baseline Bucket Backfill Lane (`backfill.py`, `backfill_status.py`)
  5. Active CLI & JSON IPC Bridge (`cli_bridge.py`)
"""

import sys
from importlib import import_module
from pathlib import Path

# Direct scheduler commands start with the checkout or Resources on sys.path.
# Share the sibling CLI package under the same name as the opsb entrypoint.
_cli_dir = Path(__file__).resolve().parents[1] / "cli"
if (_cli_dir / "opsb_core" / "__init__.py").is_file() and str(_cli_dir) not in sys.path:
    sys.path.insert(0, str(_cli_dir))

# Keep package-level imports available without loading the estimator and device
# scheduler when a caller only needs the filesystem paths.
_EXPORTS = {
    "BackfillConfig": "backfill",
    "BackfillLedger": "backfill",
    "BackfillScheduler": "backfill",
    "BenchmarkCalibrator": "calibration",
    "LANE_BACKFILL": "backfill",
    "TICKET_TIER": "backfill",
    "bucket_key": "backfill",
    "build_perf_plan": "backfill",
    "coalesce_sessions": "backfill",
    "session_key_for": "backfill",
    "ticket_rank": "backfill",
    "CROSS_CORE_OPS": "estimator",
    "NPU_TASK_TAGS": "npu_scheduler",
    "PROBLEM_DIFFICULTY": "score_state",
    "STATUS_TAGS": "gate",
    "CircuitBreakerStatus": "gate",
    "GateConfig": "gate_config",
    "GateVerdict": "gate",
    "NpuTask": "npu_scheduler",
    "NpuTaskScheduler": "npu_scheduler",
    "ProblemLedger": "score_state",
    "ProblemPriority": "npu_scheduler",
    "QuotaStatus": "gate",
    "SchedulerEngine": "cli_bridge",
    "ScoreEstimate": "estimator",
    "ScoreEstimator": "estimator",
    "StageResult": "gate",
    "SubmissionGate": "gate",
    "parse_validation_perf": "timing",
    "project_capped_simplex": "calibration",
    "resolve_sha": "candidate_revision",
}
_MODULES = frozenset(_EXPORTS.values())
__all__ = list(_EXPORTS)


def __getattr__(name: str):
    if module := _EXPORTS.get(name):
        value = getattr(import_module(f".{module}", __name__), name)
        globals()[name] = value
        return value
    if name in _MODULES:
        return import_module(f".{name}", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, *_MODULES})
