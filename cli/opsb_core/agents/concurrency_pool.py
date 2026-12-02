"""Priority-queued LLM turn leases with per-provider AIMD backpressure."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from heapq import heapify, heappop, heappush
from itertools import count
import threading
import time
from typing import Any

P0_CRITICAL = 0
P1_REVIEWER = 1
P2_ARCHITECT = 2
P3_DREAMER = 3

_CANCEL_POLL_SEC = 0.05


@dataclass
class _Bucket:
    limit: int
    max_limit: int
    active: int = 0
    waiters: list[tuple[int, int]] = field(default_factory=list)
    cooldown_until: float = float("-inf")
    last_rate_limit_at: float = float("-inf")
    rate_limit_hits: int = 0
    consecutive_hits: int = 0
    consecutive_at_min: int = 0


class PoolLease:
    """A slot held until explicitly released or its context exits."""

    def __init__(self, pool: LLMConcurrencyPool, bucket: _Bucket, key: str, agent_id: str) -> None:
        self._pool = pool
        self._bucket = bucket
        self._released = False
        self.key = key
        self.agent_id = agent_id

    def __enter__(self) -> PoolLease:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()

    def release(self) -> None:
        with self._pool._condition:
            if not self._released:
                self._released = True
                self._bucket.active -= 1
                self._pool._condition.notify_all()


def _bucket_key(driver: str, model: str) -> str:
    return f"{driver}:{model}" if model else driver


class LLMConcurrencyPool:
    """Share turn slots by driver and model, in priority order and FIFO within priority."""

    def __init__(
        self, default_limit: int = 50, min_limit: int = 1, recovery_window_sec: float = 300.0,
        base_backoff_sec: float = 15.0, max_backoff_sec: float = 180.0, hard_fault_threshold: int = 3,
        *, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if min_limit < 1:
            raise ValueError("min_limit must be positive")
        self._min_limit = min_limit
        self._default_limit = max(min_limit, default_limit)
        self._recovery_window_sec = recovery_window_sec
        self._base_backoff_sec = base_backoff_sec
        self._max_backoff_sec = max_backoff_sec
        self._hard_fault_threshold = hard_fault_threshold
        self._clock = clock
        self._condition = threading.Condition()
        self._sequence = count()
        self._buckets: dict[tuple[str, str], _Bucket] = {}

    def _bucket(self, driver: str, model: str) -> _Bucket:
        key = (driver, model)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Bucket(self._default_limit, self._default_limit)
        return bucket

    def acquire(
        self, driver: str, model: str = "", *, priority: int = P2_ARCHITECT, agent_id: str = "",
        cancel_event: threading.Event | None = None, timeout: float | None = None,
    ) -> PoolLease:
        with self._condition:
            bucket = self._bucket(driver, model)
            waiter = (priority, next(self._sequence))
            heappush(bucket.waiters, waiter)
            # The caller's timeout remains real elapsed time when AIMD uses a test clock.
            deadline = None if timeout is None else time.monotonic() + timeout
            acquired = False
            first_check = True
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("LLM slot acquisition cancelled")
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if not first_check and remaining is not None and remaining <= 0:
                        raise TimeoutError("Timed out waiting for an LLM slot")
                    cooldown = bucket.cooldown_until - self._clock()
                    if cooldown <= 0 and bucket.active < bucket.limit and bucket.waiters[0] == waiter:
                        lease = PoolLease(self, bucket, _bucket_key(driver, model), agent_id)
                        heappop(bucket.waiters)
                        bucket.active += 1
                        acquired = True
                        self._condition.notify_all()
                        return lease
                    if remaining is not None and remaining <= 0:
                        raise TimeoutError("Timed out waiting for an LLM slot")
                    wait_times = [remaining, cooldown if cooldown > 0 else None,
                                  _CANCEL_POLL_SEC if cancel_event is not None else None]
                    wait_for = min((delay for delay in wait_times if delay is not None), default=None)
                    self._condition.wait(None if wait_for is None else min(wait_for, threading.TIMEOUT_MAX))
                    first_check = False
            finally:
                if not acquired:
                    bucket.waiters.remove(waiter)
                    heapify(bucket.waiters)
                    self._condition.notify_all()

    def on_rate_limit(self, driver: str, model: str = "", *, reason: str = "") -> dict[str, Any]:
        with self._condition:
            bucket = self._bucket(driver, model)
            if bucket.limit == self._min_limit:
                bucket.consecutive_at_min += 1
            bucket.limit = max(self._min_limit, bucket.limit // 2)
            bucket.rate_limit_hits += 1
            bucket.consecutive_hits += 1
            cooldown = min(self._max_backoff_sec, self._base_backoff_sec * 2 ** min(bucket.consecutive_hits - 1, 4))
            bucket.last_rate_limit_at = self._clock()
            bucket.cooldown_until = bucket.last_rate_limit_at + cooldown
            self._condition.notify_all()
            return {
                "key": _bucket_key(driver, model),
                "new_limit": bucket.limit,
                "cooldown_sec": cooldown,
                "consecutive_at_min": bucket.consecutive_at_min,
                "hard_fault": bucket.consecutive_at_min >= self._hard_fault_threshold,
            }

    def on_success(self, driver: str, model: str = "") -> None:
        with self._condition:
            bucket = self._bucket(driver, model)
            bucket.consecutive_hits = 0
            bucket.consecutive_at_min = 0
            if bucket.limit < bucket.max_limit and self._clock() - bucket.last_rate_limit_at >= self._recovery_window_sec:
                bucket.limit += 1
                self._condition.notify_all()

    def set_limit(self, driver: str, model: str, limit: int) -> None:
        with self._condition:
            bucket = self._bucket(driver, model)
            bucket.limit = bucket.max_limit = max(self._min_limit, limit)
            if bucket.limit > self._min_limit:
                bucket.consecutive_at_min = 0
            self._condition.notify_all()

    def set_default_limit(self, limit: int) -> None:
        """Dynamically adjust the default bucket ceiling without restarting the daemon."""
        target = max(self._min_limit, int(limit))
        with self._condition:
            if target == self._default_limit:
                return
            old_default = self._default_limit
            self._default_limit = target
            for bucket in self._buckets.values():
                was_unthrottled = bucket.limit >= bucket.max_limit
                bucket.max_limit = target
                if was_unthrottled or bucket.limit > target or old_default < target and bucket.rate_limit_hits == 0:
                    bucket.limit = target
                    if bucket.limit > self._min_limit:
                        bucket.consecutive_at_min = 0
            self._condition.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            now = self._clock()
            buckets = [
                {
                    "key": _bucket_key(driver, model),
                    "driver": driver,
                    "model": model,
                    "active": bucket.active,
                    "queued": len(bucket.waiters),
                    "limit": bucket.limit,
                    "max_limit": bucket.max_limit,
                    "cooldown_remaining_sec": max(0.0, bucket.cooldown_until - now),
                    "rate_limit_hits": bucket.rate_limit_hits,
                }
                for (driver, model), bucket in sorted(self._buckets.items())
            ]
            return {
                "total_active": sum(bucket["active"] for bucket in buckets),
                "total_queued": sum(bucket["queued"] for bucket in buckets),
                "total_limit": sum(bucket["limit"] for bucket in buckets),
                "buckets": buckets,
            }
