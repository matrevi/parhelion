"""Physical plausibility of local timings (4.2 R1 item 3).

A warm minimum is ``implausible`` when

- it is below the case's analytic floor: the bytes the case moves (inputs plus outputs, measured
  by the runner) over the device's peak bandwidth (``peak_bandwidth_gbps`` in the ``device``
  section of ``config.json``; without it only the ratio checks apply); or
- it is more than ``FACTOR`` (3x) faster than the best earlier reading of the same input on this
  problem, or more than ``HISTORY_FACTOR`` (2x) the largest earlier jump on that input.

The flag stays in the immutable report. Event readings and bandwidth violations need an
agreeing run of the same SHA, with at least one cold session. Ratio-only hardware profiler
readings can be confirmed by independent profiler runs. The scheduler requests one automatic
cold run per SHA when a flagged reading needs cold confirmation.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

from . import timing

FACTOR = 3.0
HISTORY_FACTOR = 2.0
AGREE = 0.10
PROFILER_CONSENSUS = 0.25


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def peak_bandwidth() -> float | None:
    """Configured device peak bandwidth in bytes per second, or None."""
    try:
        from cli.opsb_core.device_env import device
        value = float(device("peak_bandwidth_gbps"))
    except Exception:  # noqa: BLE001 - unconfigured, unparsable or CLI package absent
        return None
    return value * 1e9 if math.isfinite(value) and value > 0 else None


def _readings(doc: dict[str, Any]):
    for row in doc.get("cases") or []:
        if row.get("status") == "PASS" and _positive(row.get("min_us")) and isinstance(row.get("key"), str):
            yield row


def _cold(doc: dict[str, Any]) -> bool:
    return (doc.get("settings") or {}).get("reuse_session") is False


def _source(row: dict[str, Any]) -> str:
    return "profiler" if row.get("timing_source") == "profiler" else "event"


def _is_bandwidth_flag(row: dict[str, Any]) -> bool:
    return any("bandwidth floor" in reason for reason in (row.get("implausible") or {}).get("reasons") or [])


def _needs_cold(row: dict[str, Any]) -> bool:
    return _source(row) != "profiler" or _is_bandwidth_flag(row)


def _value(doc: dict[str, Any], row: dict[str, Any], source: str) -> float | None:
    value = timing.doc_value(doc, row, source)
    if value is None and _source(row) == source and _positive(row.get("min_us")):
        return float(row["min_us"])
    return value


def _agree(doc_a: dict[str, Any], row_a: dict[str, Any], doc_b: dict[str, Any], row_b: dict[str, Any]) -> bool:
    """Compare two readings of the same input on a shared timing source (profiler if both have it, else event)."""
    sources = (_source(row_a), "event") if _source(row_a) != "event" else ("event",)
    for src in sources:
        va, vb = _value(doc_a, row_a, src), _value(doc_b, row_b, src)
        if va is not None and vb is not None:
            return abs(va - vb) <= AGREE * min(va, vb)
    return False


def _agree_source(doc_a: dict[str, Any], row_a: dict[str, Any], doc_b: dict[str, Any],
                  row_b: dict[str, Any], source: str, tolerance: float = AGREE) -> bool:
    if source == "profiler" and not (timing.profiler_trusted(doc_a) and timing.profiler_trusted(doc_b)):
        return False
    va, vb = _value(doc_a, row_a, source), _value(doc_b, row_b, source)
    return va is not None and vb is not None and abs(va - vb) <= tolerance * min(va, vb)


def _profiler_consensus(doc: dict[str, Any], row: dict[str, Any],
                        readings: Iterable[tuple[dict[str, Any], dict[str, Any]]]) -> bool:
    shas, runs = set(), set()
    for other_doc, other_row in readings:
        run = other_doc["run_id"]
        if run in runs:
            continue
        if _agree_source(doc, row, other_doc, other_row, "profiler", PROFILER_CONSENSUS):
            shas.add(other_doc["sha"])
            runs.add(run)
            if len(shas) >= 2 or len(runs) >= 3:
                return True
    return False


def unconfirmed(docs: list[dict[str, Any]]) -> dict[str, set[str]]:
    """``{run_id: case IDs}`` of flagged readings that still need corroboration."""
    by_input: dict[tuple[str, str], list[tuple[str, bool, dict[str, Any], dict[str, Any]]]] = {}
    profiler_by_input: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for doc in docs:
        for row in _readings(doc):
            by_input.setdefault((str(doc.get("sha")), row["key"]), []).append(
                (str(doc.get("run_id")), _cold(doc), doc, row))
            if (doc.get("timing_score_eligible") is True and doc.get("sha") and doc.get("run_id")
                    and not _needs_cold(row)):
                profiler_by_input.setdefault(row["key"], []).append((doc, row))
    out: dict[str, set[str]] = {}
    for doc in docs:
        run, cold = str(doc.get("run_id")), _cold(doc)
        for row in _readings(doc):
            if not row.get("implausible"):
                continue
            peers = by_input[(str(doc.get("sha")), row["key"])]
            if _needs_cold(row):
                confirmed = any(other != run and (cold or other_cold) and _agree(doc, row, other_doc, other_row)
                                for other, other_cold, other_doc, other_row in peers)
            else:
                confirmed = any(other != run and _source(other_row) == "profiler"
                                and _agree_source(doc, row, other_doc, other_row, "profiler")
                                for other, _, other_doc, other_row in peers)
                confirmed = confirmed or _profiler_consensus(doc, row, profiler_by_input.get(row["key"], ()))
            if not confirmed:
                out.setdefault(run, set()).add(row["id"])
    return out


def gate_minimum(doc: dict[str, Any], row: dict[str, Any], blocked: dict[str, set[str]]) -> bool:
    """Whether a reading may serve as gate evidence."""
    return row.get("id") not in blocked.get(str(doc.get("run_id")), set())


def _history_by_source(reports: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, float]]:
    """Per ``(input key, timing source)``: the best usable earlier reading and largest earlier jump."""
    blocked = unconfirmed(reports)
    out: dict[tuple[str, str], dict[str, float]] = {}
    for doc in sorted(reports, key=lambda d: d.get("finished_at") or ""):
        if doc.get("timing_score_eligible") is not True:
            continue
        for row in _readings(doc):
            if not gate_minimum(doc, row, blocked):
                continue
            for src in timing.SOURCES:
                value = _value(doc, row, src)
                if value is None:
                    continue
                seen = out.setdefault((row["key"], src), {"best": value, "max_jump": 1.0})
                if value < seen["best"]:
                    seen["max_jump"] = max(seen["max_jump"], seen["best"] / value)
                    seen["best"] = value
    return out


def history(reports: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Per input key: the best usable earlier reading and the largest earlier improvement ratio."""
    blocked = unconfirmed(reports)
    out: dict[str, dict[str, float]] = {}
    for doc in sorted(reports, key=lambda d: d.get("finished_at") or ""):
        if doc.get("timing_score_eligible") is not True:
            continue
        for row in _readings(doc):
            if not gate_minimum(doc, row, blocked):
                continue
            value = float(row["min_us"])
            seen = out.setdefault(row["key"], {"best": value, "max_jump": 1.0})
            if value < seen["best"]:
                seen["max_jump"] = max(seen["max_jump"], seen["best"] / value)
                seen["best"] = value
    return out


def check(report: dict[str, Any], rows: dict[str, dict[str, Any]], reports: list[dict[str, Any]],
          bandwidth: float | None = None, factor: float = FACTOR,
          history_factor: float = HISTORY_FACTOR) -> list[str]:
    """Flag this run's implausible readings in place (``row["implausible"]``); return their IDs."""
    earlier = _history_by_source([d for d in reports if d.get("run_id") != report.get("run_id")])
    flagged = []
    for key in report.get("selected") or []:
        row = rows.get(key) or {}
        value = row.get("min_us")
        if row.get("status") != "PASS" or not _positive(value):
            continue
        reasons, detail = [], {}
        if bandwidth and type(row.get("bytes")) is int and row["bytes"] > 0:
            floor = row["bytes"] / bandwidth * 1e6
            detail["floor_us"] = round(floor, 3)
            if value < floor:
                reasons.append(f"below the bandwidth floor of {floor:.3g} us")
        seen = earlier.get((row.get("key"), _source(row)))
        if seen:
            jump = seen["best"] / value
            detail.update(previous_best_us=round(seen["best"], 3), jump=round(jump, 3))
            if jump > factor:
                reasons.append(f"{jump:.2f}x faster than the best earlier reading (limit {factor:g}x)")
            elif seen["max_jump"] > 1.0 and jump > history_factor * seen["max_jump"]:
                reasons.append(f"{jump:.2f}x jump, over {history_factor:g}x the largest earlier "
                               f"jump ({seen['max_jump']:.2f}x)")
        if reasons:
            row["implausible"] = {"reasons": reasons, **detail}
            flagged.append(key)
    return flagged


def pending(docs: list[dict[str, Any]]) -> bool:
    """Whether this SHA needs its first cold run to confirm a flagged reading."""
    if any(_cold(doc) for doc in docs):
        return False
    blocked = unconfirmed(docs)
    return any(_needs_cold(row) and not gate_minimum(doc, row, blocked)
               for doc in docs for row in _readings(doc))
