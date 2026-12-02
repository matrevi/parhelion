"""Parse validation logs and choose comparable timing sources for case reports.

Since report schema 2 every timed case says which timer its ``min_us`` / ``median_us`` come
from: ``profiler`` (device kernel task time) or ``event`` (ACL events around the launch). The
event samples are recorded in every run, the profiler samples when the profiler attributed a
task to every timed execution. Older reports are event-only.

A comparison never mixes sources: both sides read the same timer, the profiler when it covers
every case the comparison would otherwise use, else the event timer.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from typing import Any, Callable, Iterable

SOURCES = ("profiler", "event")
#: Prefer hardware profiler over event timing whenever profiler covers at least this fraction
#: of the shared event cases (prevents a single missing/implausible profiler case from discarding
#: 14/15 clean msprof readings and falling back to noisy aclrtEvent timings).
PROFILER_MIN_COVERAGE_NUM = 2
PROFILER_MIN_COVERAGE_DEN = 3

BIMODAL_MIN_SAMPLES = 4
BIMODAL_MIN_RATIO = 1.15
BIMODAL_MIN_GAP_US = 0.25


_MS_PROF_RE = re.compile(
    r"^MS_PROF\s+case=(?P<case>\S+).*?\bmedian=(?P<med>[\d.]+).*?\bmin=(?P<min>[\d.]+)"
)
_SPECTRUM_RE = re.compile(
    r"^SPECTRUM_SUMMARY\s+cases=(?P<n>\d+)\s+sum_med=(?P<smed>[\d.]+).*?\bvs_torch_med=(?P<vmed>[\d.]+)"
)
_KPERF_TXT_RE = re.compile(
    r"^KPERF\s+(?P<case>\S+).*?\bmedian=\s*(?P<med>[\d.]+)us\s+min=\s*(?P<min>[\d.]+)us"
)
_EXEC_ROW_RE = re.compile(
    r"^(?P<case>[A-Za-z0-9_./-]+)\s+ws=\d+\s+call=\s*[\d.]+/\s*[\d.]+/\s*[\d.]+\s+exec=\s*(?P<exec>[\d.]+)"
)
_RUNTIME_SOC_RE = re.compile(r"^RUNTIME_SOC=(\S+)")


def parse_validation_perf(log_text: str) -> dict[str, Any]:
    """Extract normalized device-side kernel timings (us) and `RUNTIME_SOC` across all 10 repos.

    Hierarchy of timing fidelity:
      1. `profiler_cases`: hardware `profiler` Task Duration (`MS_PROF`, `KPERF_JSON`, `KPERF`,
         `KERNEL_JSON`, `KERNEL_PERF`, `PERF`).  **Only real case names enter this pool.**  The
         aggregate `PROF_SUMMARY` rows (`kernels.<name>.median_us/min_us`, `custom_median_us`)
         describe a *kernel*, not a case, so they are parked in `prof_kernel_stats` instead: a
         `<kernel>:median` key used to collide with a literal `bench-specs` bucket id and turn a
         parser artifact into a fake "paired" bucket (see `SCHEDULER_DESIGN.md` §6.5.1).
         Hardware always wins over `aclrtRecordEvent` (`dev_us`), which hits a ~12.5 us
         host-enqueue floor on the local SoC.
      2. `same_soc_exec_cases`: `exec=` timings (`> 0 us`) safe ONLY when paired against a
         same-`RUNTIME_SOC` baseline above the `11.5 us` SoC enqueue floor.
      3. `exec_cases`: compute-bound `exec >= 150.0 us` fallback when comparing across SoC epochs.
      4. `dev_event_cases`: `dev_us` (`aclrtRecordEvent`), used only when `profiler_cases` is empty
         AND `runtime_soc` matches between candidate and baseline.
    """
    profiler_cases: dict[str, float] = {}
    profiler_min_cases: dict[str, float] = {}
    profiler_max_cases: dict[str, float] = {}
    profiler_first_iter_cases: dict[str, float] = {}
    profiler_block_dims: dict[str, int] = {}
    kernel_binary_stats: dict[str, Any] = {}
    cold_start_stats: dict[str, Any] = {}
    torch_cases: dict[str, float] = {}
    same_soc_exec_cases: dict[str, float] = {}
    exec_cases: dict[str, float] = {}
    dev_event_cases: dict[str, float] = {}
    prof_kernel_stats: dict[str, dict[str, float]] = {}
    prof_summary: dict[str, float] = {}
    #: Hardware `profiler` ran at all — set even when only kernel-level aggregates came back, so a
    #: caller can tell "profiling happened, nothing maps to a case" from "no hardware evidence".
    hw_evidence = False
    vs_torch_pct: float | None = None
    runtime_soc: str | None = None
    source_kind: str = "none"

    def _is_valid_case_id(name: str) -> bool:
        return bool(name) and ":" not in name and not name.startswith("__")

    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m_soc = _RUNTIME_SOC_RE.match(line)
        if m_soc:
            runtime_soc = m_soc.group(1).strip().lower()
            continue

        m_ms = _MS_PROF_RE.match(line)
        if m_ms:
            cname = m_ms.group("case")
            if _is_valid_case_id(cname):
                profiler_cases[cname] = float(m_ms.group("med"))
                profiler_min_cases[cname] = float(m_ms.group("min"))
                m_mx = re.search(r"\bmax=([\d.]+)", line)
                if m_mx:
                    profiler_max_cases[cname] = float(m_mx.group(1))
                source_kind = "profiler_spectrum"
            continue

        m_sp = _SPECTRUM_RE.match(line)
        if m_sp:
            vs_torch_pct = float(m_sp.group("vmed"))
            continue

        m_kp = _KPERF_TXT_RE.match(line)
        if m_kp:
            cname = m_kp.group("case")
            if _is_valid_case_id(cname):
                profiler_cases[cname] = float(m_kp.group("med"))
                profiler_min_cases[cname] = float(m_kp.group("min"))
                m_mx = re.search(r"\bmax=\s*([\d.]+)us", line)
                if m_mx:
                    profiler_max_cases[cname] = float(m_mx.group(1))
                if source_kind == "none":
                    source_kind = "kperf_table"
            continue

        for prefix, tag in (
            ("KPERF_JSON ", "kperf_json"),
            ("KERNEL_JSON ", "kernel_json"),
            ("KERNEL_PERF ", "kernel_perf"),
            ("PERF ", "perf_ops"),
            ("PROF_SUMMARY ", "prof_summary"),
            ("PERF_JSON ", "perf_json"),
            ("KERNEL_BINARY_STATS ", "kernel_binary_stats"),
            ("COLD_START_STATS ", "cold_start_stats"),
        ):
            if line.startswith(prefix):
                payload_str = line[len(prefix):].strip()
                try:
                    payload = json.loads(payload_str)
                except ValueError:
                    break

                if tag == "kernel_binary_stats" and isinstance(payload, dict):
                    kernel_binary_stats = dict(payload)
                elif tag == "cold_start_stats" and isinstance(payload, dict):
                    cold_start_stats = dict(payload)
                elif tag == "kperf_json" and isinstance(payload, list):
                    for item in payload:
                        if not isinstance(item, dict):
                            continue
                        cname = str(item.get("case") or item.get("label") or "")
                        med = item.get("median_us")
                        if _is_valid_case_id(cname) and isinstance(med, (int, float)) and med > 0:
                            if item.get("mode") == "torch":
                                torch_cases[cname] = float(med)
                            else:
                                profiler_cases[cname] = float(med)
                                if isinstance(item.get("min_us"), (int, float)) and item["min_us"] > 0:
                                    profiler_min_cases[cname] = float(item["min_us"])
                                if isinstance(item.get("max_us"), (int, float)) and item["max_us"] > 0:
                                    profiler_max_cases[cname] = float(item["max_us"])
                                fi = item.get("first_iter_us") or item.get("cold_us")
                                if isinstance(fi, (int, float)) and fi > 0:
                                    profiler_first_iter_cases[cname] = float(fi)
                                if isinstance(item.get("block_dim"), int) and item["block_dim"] > 0:
                                    profiler_block_dims[cname] = int(item["block_dim"])
                                source_kind = tag
                elif tag == "kernel_json" and isinstance(payload, dict):
                    cname = str(payload.get("case") or payload.get("label") or "")
                    med = payload.get("median_us")
                    if _is_valid_case_id(cname) and isinstance(med, (int, float)) and med > 0:
                        if payload.get("mode") == "torch":
                            torch_cases[cname] = float(med)
                        else:
                            profiler_cases[cname] = float(med)
                            if isinstance(payload.get("min_us"), (int, float)) and payload["min_us"] > 0:
                                profiler_min_cases[cname] = float(payload["min_us"])
                            if isinstance(payload.get("max_us"), (int, float)) and payload["max_us"] > 0:
                                profiler_max_cases[cname] = float(payload["max_us"])
                            fi = payload.get("first_iter_us") or payload.get("cold_us")
                            if isinstance(fi, (int, float)) and fi > 0:
                                profiler_first_iter_cases[cname] = float(fi)
                            if isinstance(payload.get("block_dim"), int) and payload["block_dim"] > 0:
                                profiler_block_dims[cname] = int(payload["block_dim"])
                            source_kind = tag
                elif tag == "kernel_perf" and isinstance(payload, dict):
                    cname = str(payload.get("case") or "")
                    med = payload.get("kernel_median_us")
                    if _is_valid_case_id(cname) and isinstance(med, (int, float)) and med > 0:
                        if payload.get("source") == "torch":
                            torch_cases[cname] = float(med)
                        else:
                            profiler_cases[cname] = float(med)
                            for mk in ("kernel_min_us", "min_us"):
                                if isinstance(payload.get(mk), (int, float)) and payload[mk] > 0:
                                    profiler_min_cases[cname] = float(payload[mk])
                                    break
                            for xk in ("kernel_max_us", "max_us"):
                                if isinstance(payload.get(xk), (int, float)) and payload[xk] > 0:
                                    profiler_max_cases[cname] = float(payload[xk])
                                    break
                            fi = payload.get("first_iter_us") or payload.get("cold_us")
                            if isinstance(fi, (int, float)) and fi > 0:
                                profiler_first_iter_cases[cname] = float(fi)
                            if isinstance(payload.get("block_dim"), int) and payload["block_dim"] > 0:
                                profiler_block_dims[cname] = int(payload["block_dim"])
                            source_kind = tag
                elif tag == "perf_ops" and isinstance(payload, dict):
                    cname = str(payload.get("case") or "")
                    ops = payload.get("ops") or {}
                    if _is_valid_case_id(cname) and isinstance(ops, dict) and ops:
                        first_op = next(iter(ops.values()))
                        med = first_op.get("median_us") if isinstance(first_op, dict) else None
                        if isinstance(med, (int, float)) and med > 0:
                            if payload.get("mode") == "torch":
                                torch_cases[cname] = float(med)
                            else:
                                profiler_cases[cname] = float(med)
                                if isinstance(first_op.get("min_us"), (int, float)) and first_op["min_us"] > 0:
                                    profiler_min_cases[cname] = float(first_op["min_us"])
                                if isinstance(first_op.get("max_us"), (int, float)) and first_op["max_us"] > 0:
                                    profiler_max_cases[cname] = float(first_op["max_us"])
                                fi = first_op.get("first_iter_us") or first_op.get("cold_us")
                                if isinstance(fi, (int, float)) and fi > 0:
                                    profiler_first_iter_cases[cname] = float(fi)
                                source_kind = tag
                elif tag == "prof_summary" and isinstance(payload, dict):
                    # Hardware profiler Task Duration, but *aggregated over kernels*: these are not
                    # case ids.  Park them in `prof_kernel_stats` (additive) instead of
                    # `profiler_cases`, otherwise `f"{kernel}:median"` matches a spec bucket id
                    # literally and manufactures a paired bucket out of a parser key.
                    kernels = payload.get("kernels") or {}
                    if isinstance(kernels, dict) and kernels:
                        for kname, kstat in kernels.items():
                            if not isinstance(kstat, dict):
                                continue
                            stat: dict[str, float] = {}
                            if isinstance(kstat.get("median_us"), (int, float)) and kstat["median_us"] > 0:
                                stat["median_us"] = float(kstat["median_us"])
                            if isinstance(kstat.get("min_us"), (int, float)) and kstat["min_us"] > 0:
                                stat["min_us"] = float(kstat["min_us"])
                            if isinstance(kstat.get("n"), (int, float)):
                                stat["n"] = float(kstat["n"])
                            if stat:
                                prof_kernel_stats[str(kname)] = stat
                        source_kind = "prof_summary"
                        hw_evidence = True
                    if isinstance(payload.get("custom_median_us"), (int, float)) and payload["custom_median_us"] > 0:
                        prof_summary["custom_median_us"] = float(payload["custom_median_us"])
                        source_kind = "prof_summary"
                        hw_evidence = True
                    if isinstance(payload.get("torchref_median_us"), (int, float)) and payload["torchref_median_us"] > 0:
                        prof_summary["torchref_median_us"] = float(payload["torchref_median_us"])
                elif tag == "perf_json" and isinstance(payload, list):
                    for item in payload:
                        if not isinstance(item, dict):
                            continue
                        cname = str(item.get("case") or item.get("label") or "")
                        dev_us = item.get("dev_us")
                        ex_us = item.get("exec_us")
                        if _is_valid_case_id(cname) and isinstance(dev_us, (int, float)) and dev_us > 0:
                            dev_event_cases[cname] = float(dev_us)
                        elif _is_valid_case_id(cname) and isinstance(ex_us, (int, float)) and ex_us > 0:
                            same_soc_exec_cases[cname] = float(ex_us)
                            if ex_us >= 150.0:
                                exec_cases[cname] = float(ex_us)
                break
        else:
            if line.startswith("{") and line.endswith("}") and ("median_us" in line or "dev_us" in line):
                try:
                    item = json.loads(line)
                    cname = str(item.get("case") or item.get("label") or "")
                    if _is_valid_case_id(cname):
                        if isinstance(item.get("median_us"), (int, float)) and item["median_us"] > 0:
                            if item.get("mode") == "torch":
                                torch_cases[cname] = float(item["median_us"])
                            else:
                                profiler_cases.setdefault(cname, float(item["median_us"]))
                                if isinstance(item.get("min_us"), (int, float)) and item["min_us"] > 0:
                                    profiler_min_cases.setdefault(cname, float(item["min_us"]))
                                if isinstance(item.get("max_us"), (int, float)) and item["max_us"] > 0:
                                    profiler_max_cases.setdefault(cname, float(item["max_us"]))
                                if source_kind == "none":
                                    source_kind = "inline_json"
                        elif isinstance(item.get("dev_us"), (int, float)) and item["dev_us"] > 0:
                            dev_event_cases.setdefault(cname, float(item["dev_us"]))
                except ValueError:
                    pass
                continue

            m_ex = _EXEC_ROW_RE.match(line)
            if m_ex:
                val = float(m_ex.group("exec"))
                if val > 0.0:
                    same_soc_exec_cases[m_ex.group("case")] = val
                if val >= 150.0:
                    exec_cases[m_ex.group("case")] = val

    chosen = profiler_cases if profiler_cases else exec_cases
    if not profiler_cases and exec_cases:
        source_kind = "exec_above_floor"

    return {
        "cases": chosen,
        "profiler_cases": profiler_cases,
        "profiler_min_cases": profiler_min_cases,
        "profiler_max_cases": profiler_max_cases,
        "profiler_first_iter_cases": profiler_first_iter_cases,
        "profiler_block_dims": profiler_block_dims,
        "kernel_binary_stats": kernel_binary_stats,
        "cold_start_stats": cold_start_stats,
        "same_soc_exec_cases": same_soc_exec_cases,
        # Legacy reference runs exported process-scoped timings under a pair of
        # SHA-256 digests (protocol and input). Retain other event producers.
        "dev_event_cases": {k: v for k, v in dev_event_cases.items()
                            if not re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{64}", k)},
        "torch_cases": torch_cases,
        # additive: `PROF_SUMMARY` aggregates are kernel-level evidence, never case ids
        "prof_kernel_stats": prof_kernel_stats,
        "prof_summary": prof_summary,
        "has_hw_evidence": hw_evidence or bool(profiler_cases),
        "vs_torch_pct": vs_torch_pct,
        "runtime_soc": runtime_soc,
        "source": source_kind,
        "is_profiler": bool(profiler_cases),
    }


def normalize_validation_cases(
    perf: dict[str, Any], measured_soc: str | None, configured_soc: Callable[[], str],
) -> tuple[dict[str, float], str]:
    """Choose a validation-log timer and remove the SoC floor from fallback timings."""
    profiler = perf.get("profiler_cases")
    if profiler or perf.get("has_hw_evidence"):
        # Kernel-level aggregates still identify the profiler as the timer.
        return dict(profiler or {}), "profiler"
    if exec_cases := perf.get("same_soc_exec_cases"):
        overhead = 7.2 if measured_soc == configured_soc() else 3.2
        return {case: max(3.6, us - overhead) for case, us in exec_cases.items()}, "exec"
    if events := perf.get("dev_event_cases"):
        overhead = 5.2 if measured_soc == configured_soc() else 1.8
        return {case: max(3.6, us - overhead) for case, us in events.items()}, "dev_us"
    return {}, "none"


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def lower_mode_samples(samples: Any) -> tuple[list[float], bool]:
    """Extract the lower-mode cluster from bimodal timing samples (e.g. Ascend 910B3 period-2
    AIV-pair cold-core wakeup oscillation where odd/even repeats alternate between ``L`` and ``L+2us``).

    Returns ``(mode_samples, is_bimodal)``. Both lower and upper clusters must have at least 2
    samples, be cleanly separated (``>= 1.15x`` and ``>= 0.25 us``), and be tighter than the gap
    between them. To avoid masking monotone thermal throttling (``L, L, H, H``), bimodal extraction
    requires either interleaving across the gap (``>= 2`` transitions) or settling into the lower
    mode (last sample in the lower cluster). Unimodal arrays are returned unchanged.
    """
    vals = [float(v) for v in (samples or []) if _positive(v)]
    n = len(vals)
    if n < BIMODAL_MIN_SAMPLES:
        return vals, False
    ordered = sorted(vals)
    best: tuple[float, list[float], float] | None = None
    for k in range(2, n - 1):
        lo, hi = ordered[:k], ordered[k:]
        gap = hi[0] - lo[-1]
        if gap < BIMODAL_MIN_GAP_US:
            continue
        ratio = hi[0] / lo[-1]
        if ratio < BIMODAL_MIN_RATIO:
            continue
        if (lo[-1] - lo[0]) >= gap or (hi[-1] - hi[0]) >= 1.5 * gap:
            continue
        if best is None or ratio > best[0]:
            best = (ratio, lo, 0.5 * (lo[-1] + hi[0]))
    if best is None:
        return vals, False
    _, lo, thresh = best
    labels = [0 if v < thresh else 1 for v in vals]
    transitions = sum(1 for a, b in zip(labels, labels[1:]) if a != b)
    if transitions >= 2 or labels[-1] == 0:
        return lo, True
    return vals, False


def robust_median(samples: Any) -> float | None:
    """Phase-invariant median: lower-mode median on bimodal oscillation, else standard median."""
    lo, _ = lower_mode_samples(samples)
    return float(statistics.median(lo)) if lo else None


def source_minima(row: dict[str, Any]) -> None:
    """Add ``<source>_min_us`` / ``<source>_median_us`` for every source with samples."""
    active = row.get("timing_source") or "event"
    for source in SOURCES:
        values = [v for v in row.get(f"{source}_us") or [] if _positive(v)]
        if source == "event" and not values and active == "event":
            values = [v for v in row.get("device_us") or [] if _positive(v)]
        if values:
            lo, is_bimodal = lower_mode_samples(values)
            row[f"{source}_min_us"] = min(values)
            row[f"{source}_median_us"] = float(statistics.median(lo))
            if is_bimodal:
                row[f"{source}_raw_median_us"] = float(statistics.median(values))
                if source == active:
                    row["bimodal"] = True


def is_profiled_run(doc: dict[str, Any]) -> bool:
    """True when ``doc`` executed under the hardware profiler (``msprof``).

    Profiler instrumentation inflates ``aclrtEvent`` (``event_us``) by ~10-25 us on small kernels,
    so ``event_us`` from a profiled run must never be compared against ``event_us`` from an
    unprofiled ``event_warm`` run.
    """
    if not isinstance(doc, dict):
        return False
    if doc.get("timing_source") == "profiler":
        return True
    return any(
        c.get("timing_source") == "profiler" or bool(c.get("profiler_us")) or _positive(c.get("profiler_min_us"))
        for c in (doc.get("cases") or [])
        if isinstance(c, dict)
    )


def sources_compatible(before_source: str | None, after_source: str | None) -> bool:
    """False when one run used the hardware profiler and the other used only event timing."""
    if not before_source or not after_source:
        return True
    b_prof = "profiler" in str(before_source)
    a_prof = "profiler" in str(after_source)
    return b_prof == a_prof


def run_source(rows: dict[str, dict[str, Any]], report: dict[str, Any]) -> str:
    """Report-level label: ``profiler``, ``event_warm`` (event only, the 4.0 label) or ``mixed``."""
    used = {rows[k].get("timing_source") or "event" for k in report.get("timed", [])
            if k in rows and rows[k].get("min_us")}
    if used == {"profiler"}:
        return "profiler"
    return "mixed" if len(used) > 1 else "event_warm"


def case_value(case: dict[str, Any], source: str, stat: str = "min") -> float | None:
    """A case's warm minimum (or median) in one timing source; None when that source has none."""
    if stat == "median":
        raw_samples = case.get(f"{source}_us")
        if not raw_samples and source == "event" and (case.get("timing_source") or "event") == "event":
            raw_samples = case.get("device_us")  # warm event samples in older reports
        if raw_samples:
            val = robust_median(raw_samples)
            if val is not None:
                return val
    value = case.get(f"{source}_{stat}_us")
    if value is None and source == "event" and (case.get("timing_source") or "event") == "event":
        value = case.get(f"{stat}_us")  # schema 1 reports: the event timer only
    return float(value) if _positive(value) else None


def profiler_trusted(doc: dict[str, Any]) -> bool:
    """False for runs whose profiler tasks were assigned by order rather than by time window.

    The first P10 build fell back to splitting tasks evenly across executions when one window
    held no task; with a kernel-less case that shifted every later case's reading (P10-timing.md).
    Those runs say ``(order)`` in their profiler notes; their event timings stay valid.
    """
    for entry in (doc.get("device_batch") or {}).get("profiler") or []:
        if any("(order)" in str(note) for note in (entry or {}).get("notes") or []):
            return False
    return True


def doc_value(doc: dict[str, Any], case: dict[str, Any], source: str) -> float | None:
    """``case_value`` for a case of ``doc``, ignoring profiler readings of untrusted runs."""
    if source == "profiler" and not profiler_trusted(doc):
        return None
    return case_value(case, source)


def best_minima(docs: Iterable[dict[str, Any]], source: str, *, official_only: bool = True,
                passed_only: bool = False, stat: str = "min", across_runs: str = "min") -> dict[str, float]:
    """Aggregate one warm reading per run and case, using a single timer."""
    if stat not in ("min", "median") or across_runs not in ("min", "median"):
        raise ValueError("stat and across_runs must be min or median")
    minima: dict[str, float] = {}
    readings: dict[str, list[float]] = {}
    for doc in docs:
        if source == "profiler" and not profiler_trusted(doc):
            continue
        for case in doc.get("cases") or []:
            if official_only and case.get("source") != "official":
                continue
            if passed_only and case.get("status") not in ("PASS", None):
                continue
            value = case_value(case, source, stat)
            if value is None and stat == "median":
                value = case_value(case, source)  # minimum-only historical reports
            key = case.get("id")
            if value is None or not key:
                continue
            if across_runs == "median":
                readings.setdefault(key, []).append(value)
            else:
                minima[key] = min(minima.get(key, value), value)
    if across_runs == "median":
        return {key: float(statistics.median(values)) for key, values in readings.items()}
    return minima


def minima_by_regime(docs: Iterable[dict[str, Any]], *, official_only: bool = True,
                     passed_only: bool = False, event_robust: bool = False) -> dict[str, dict[str, float]]:
    """Warm readings separated by regime, optionally taking event medians within and across runs.

    Separates ``event_clean`` (unprofiled ``event_warm`` runs) from ``event_profiled`` (``event_us``
    recorded under ``msprof``) so a comparison never divides unprofiled ~4 us events by
    profiler-inflated ~20 us events.
    """
    docs_list = list(docs)
    clean_docs = [d for d in docs_list if not is_profiled_run(d)]
    prof_docs = [d for d in docs_list if is_profiled_run(d)]
    event_stat = "median" if event_robust else "min"
    return {
        "profiler": best_minima(prof_docs, "profiler", official_only=official_only, passed_only=passed_only),
        "event_clean": best_minima(clean_docs, "event", official_only=official_only, passed_only=passed_only,
                                   stat=event_stat, across_runs=event_stat),
        "event_profiled": best_minima(prof_docs, "event", official_only=official_only, passed_only=passed_only,
                                      stat=event_stat, across_runs=event_stat),
    }


def common_source(cand: dict[str, dict[str, float]], base: dict[str, dict[str, float]],
                  keys: Iterable[str] | None = None) -> tuple[str, dict[str, float], dict[str, float]] | None:
    """The highest-fidelity compatible timing source shared by both sides.

    Accepts either regime-separated maps (``profiler``, ``event_clean``, ``event_profiled`` from
    ``minima_by_regime``) or legacy ``{"profiler": ..., "event": ...}`` maps.

    Hardware ``profiler`` wins whenever it covers at least ``2/3`` of the cases covered by the
    best same-regime event timer (e.g. 14/15 profiler beats 15/15 event). Within event timing,
    ``event_clean`` and ``event_profiled`` are never crossed against each other.
    """
    wanted = set(keys) if keys is not None else None

    def _match(src: str) -> tuple[int, dict[str, float], dict[str, float]]:
        a, b = cand.get(src) or {}, base.get(src) or {}
        common = set(a) & set(b) if wanted is None else set(a) & set(b) & wanted
        return len(common), a, b

    prof_n, prof_a, prof_b = _match("profiler")
    best_ev: tuple[int, dict[str, float], dict[str, float]] | None = None
    for ev_src in ("event_clean", "event_profiled", "event"):
        ev_n, ev_a, ev_b = _match(ev_src)
        if ev_n and (best_ev is None or ev_n > best_ev[0]):
            best_ev = (ev_n, ev_a, ev_b)
    ev_n = best_ev[0] if best_ev is not None else 0
    if prof_n and (ev_n == 0 or prof_n * PROFILER_MIN_COVERAGE_DEN >= ev_n * PROFILER_MIN_COVERAGE_NUM):
        return ("profiler", prof_a, prof_b)
    if best_ev is not None:
        return ("event", best_ev[1], best_ev[2])
    return None
