"""Estimate candidate scores from benchmark evidence, official receipts and calibration."""
from __future__ import annotations

import dataclasses
import datetime
import json
import math
import pathlib
import re
import statistics
from typing import Any

from . import judge_noise, paired_timing, pairing, plausibility, predict_interval, ranking, receipt_predict
from . import receipts, submit_intent, timing
from .candidate_revision import _code_fingerprint, resolve_sha as resolve_sha
from .judge_noise import DEFAULT_JITTER_SIGMA as SIGMA_HIDDEN_JITTER
from .parhelion_paths import atomic_write_json, device_setting, read_json_safe
from .receipts import RESIDUAL_PRE_ACTIVE_DRIFT_HR as RESIDUAL_PRE_ACTIVE_DRIFT_HR
from .receipts import parse_timestamp as _parse_iso
from .score_state import FRONTIER_FALLBACK as FRONTIER_FALLBACK
from .score_state import PROBLEM_DIFFICULTY as PROBLEM_DIFFICULTY
from .score_state import PUBLIC_TBEST_FALLBACK as PUBLIC_TBEST_FALLBACK
from .score_state import ProblemLedger as ProblemLedger
from .score_state import ScoreState, VERIFIED_BEST_FALLBACK
from .timing import parse_validation_perf as parse_validation_perf


# Operators with cross-core reductions, GM flag handshakes, or sequential barrier chains
CROSS_CORE_OPS: frozenset[str] = frozenset({
    "CTCLossV2",
    "LayerNormV3",
    "MultilabelMarginLoss",
    "SyncBatchNormGatherStats",
})

@dataclasses.dataclass
class ScoreEstimate:
    title: str
    sha: str
    short_sha: str
    difficulty: int
    board_status: str
    current_score: float
    estimated_score: float
    delta_expected: float
    weighted_delta: float
    confidence_sigma: float
    prob_positive: float
    recoverable_headroom: float
    effective_speedup: float
    estimation_method: str
    baseline_sha: str | None
    decay_factor_gamma: float
    raw_historical_best_score: float
    contemporary_best_score: float
    true_restore_gain: float
    matched_cases: int
    improved_cases: int
    regressed_cases: list[str]
    detail: str
    ucb_delta: float = 0.0
    calibration_trust: float = 0.5
    explore_eligible: bool = False
    explore_reason: str = ""
    explore_evidence: dict[str, Any] = dataclasses.field(default_factory=dict)
    thermal_drift_us: float = 0.0
    binary_delta_pct: float | None = None
    # E[max(0, X)] for X ~ N(delta_expected, sigma): the value of one shot when the board
    # keeps the best score, so a lower result costs only the attempt.
    expected_improvement: float = 0.0
    calibration_samples: float = 0.0
    calibration_bias: float = 0.0
    # Score interval with divergent cases treated as unknown (scheduler.predict_interval).
    prediction_interval: dict[str, Any] = dataclasses.field(default_factory=dict)
    # 4.3 P29: the prediction tier (`same_gen`/`cross_gen`), the measured jitter and, for a
    # cross-generation change, the saturated and shrunk gain. Empty when `ranking_v2` is off.
    ranking: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def expected_improvement(mu: float, sigma: float) -> float:
    if sigma <= 0:
        return max(0.0, mu)
    z = mu / sigma
    return mu * _normal_cdf(z) + sigma * math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)


# Case-bench predictions are calibrated against official receipts: the prior counts as this
# many receipts, and receipts of other problems count half.
CASE_BENCH_METHOD = "case_bench_paired"
CONFIDENCE_PRIOR_WEIGHT = 3.0
OTHER_PROBLEM_WEIGHT = 0.5


def _normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _extract_note_speedup(note: str) -> tuple[float | None, int, str]:
    """Conservative parser for commit/queue notes when logs use incompatible schemas."""
    if not note:
        return None, 0, ""

    ratios: list[float] = []
    for m in re.finditer(r"(?<![A-Za-z0-9])(\d+(?:\.\d+)?)\s*->\s*(\d+(?:\.\d+)?)\s*(?:us)?", note):
        tail = note[m.end(): m.end() + 14].lower()
        if re.match(r"^\s*(?:blocks?|cores?|runs?|tiles?|lanes?|elems?|b|kb)\b", tail):
            continue
        before, after = float(m.group(1)), float(m.group(2))
        if before >= 200 and after >= 200 and "us" not in m.group(0).lower() and before < after:
            continue
        if before > 0 and after > 0:
            ratios.append(max(0.25, min(3.5, before / after)))

    has_vs_prev = "vs prev" in note.lower()
    for m in re.finditer(r"(?<![A-Za-z0-9~])(\d+\.\d+)x\b", note):
        after_ctx = note[m.end(): m.end() + 18].lower()
        if has_vs_prev and "vs scalar" in after_ctx:
            continue
        if "faster than" in after_ctx and ratios:
            continue
        val = float(m.group(1))
        if 0.1 <= val <= 50.0:
            ratios.append(max(0.25, min(3.5, val)))

    for m in re.finditer(r"([+-])\s*(\d+(?:\.\d+)?)\s*(?:~\s*(\d+(?:\.\d+)?))?\s*%", note):
        sign = m.group(1)
        v1 = float(m.group(2))
        v2 = float(m.group(3)) if m.group(3) else v1
        pct = 0.5 * (v1 + v2)
        if 0.0 < pct < 95.0:
            if sign == "-":
                ratios.append(max(0.25, min(3.5, 1.0 / (1.0 - pct / 100.0))))
            else:
                ratios.append(max(0.25, min(3.5, 1.0 / (1.0 + pct / 100.0))))

    low = note.lower()
    if "flat" in low or "anchors 1.0x" in low:
        ratios.extend([1.0, 1.0, 1.0])

    if "0 gain" in low or "<=3%" in low:
        return 1.01, 1, "note reports negligible (<=3% / ~0) spectrum gain"

    if not ratios:
        return None, 0, ""

    geo = math.exp(sum(math.log(r) for r in ratios) / len(ratios))
    # Commit/queue notes report cherry-picked microbenchmarks, not 50-case harmonic means:
    # shrink conservatively to avoid +20..+31 pt over-prediction hallucinations.
    coverage = min(0.26, 0.10 + 0.03 * len(ratios))
    k_eff = max(0.80, min(1.16, 1.0 + coverage * (geo - 1.0)))
    return round(k_eff, 4), len(ratios), f"note_parsed({len(ratios)} signals, raw_geo={geo:.2f}x, damped={k_eff:.3f}x)"


def _project_score_from_speedup(
    current_score: float,
    public_score: float,
    hidden_score: float,
    k_eff: float,
    frontier_top1: float,
) -> float:
    """Map effective whole-spectrum speedup k_eff to expected 50-case score."""
    if current_score <= 0.0:
        return 0.0
    if abs(k_eff - 1.0) < 1e-6:
        return current_score

    r_vis = max(0.05, min(0.98, public_score / 10.0)) if public_score > 0 else max(0.05, current_score / 100.0)
    r_hid = max(0.05, min(0.98, hidden_score / 90.0)) if hidden_score > 0 else max(0.05, current_score / 100.0)

    def _sat(r: float, k: float) -> float:
        if k >= 1.0:
            val = (r * k) / (1.0 + 0.35 * r * (k - 1.0))
        else:
            val = r * k
        return max(0.0, min(0.98, val))

    k_vis = 1.0 + 0.40 * (k_eff - 1.0)
    new_vis = 10.0 * _sat(r_vis, k_vis)
    new_hid = 90.0 * _sat(r_hid, k_eff)
    projected = new_vis + new_hid

    hard_cap = min(98.0, max(frontier_top1 + 3.0, current_score + 35.0))
    return round(max(0.0, min(hard_cap, projected)), 2)


class ScoreEstimator(ScoreState):
    """Estimate and calibrate new candidates against the shared scoring state."""

    def __init__(
        self,
        workspace: pathlib.Path,
        verified_escapes: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.verified_escapes = verified_escapes if verified_escapes is not None else {}
        self._calibrator: Any = None
        self._residuals_by_policy: dict[tuple[str, bool], list[dict[str, Any]]] = {}
        super().__init__(workspace)

    def get_calibrator(self) -> Any:
        if self._calibrator is None:
            from .calibration import BenchmarkCalibrator

            self._calibrator = BenchmarkCalibrator(
                self.workspace,
                estimator=self,
                verified_escapes=self.verified_escapes,
            )
        return self._calibrator

    def _case_bench_groups(self, title: str, sha: str | None,
                           as_of: datetime.datetime | None = None) -> dict[str, list[dict[str, Any]]]:
        """This SHA's formal, timing-eligible runs grouped by official-input identity (scheduler.pairing)
        and device host.

        Suite edits that leave the official cases alone (final-only variants) keep one group. Two
        device hosts are two instruments (4.3.2), so a group is ``<pairing key>@<host>`` for
        same-host comparisons. A report that predates the host field keeps the bare key.
        """
        if not sha:
            return {}
        by_version: dict[str, list[dict[str, Any]]] = {}
        for path in (self.workspace / "results" / title / sha / "bench-runs").glob("*/report.json"):
            doc, _ = read_json_safe(path)
            if not (isinstance(doc, dict) and doc.get("formal") is True and doc.get("verified") is True
                    and doc.get("exit_code") == 0 and doc.get("sha") == sha
                    and doc.get("timing_score_eligible") is True):
                continue
            if as_of is not None:
                done = _parse_iso(doc.get("finished_at"))
                if done is None or done >= as_of:
                    continue
            host = str(doc.get("host") or "")
            key = pairing.pairing_key(doc)
            by_version.setdefault(f"{key}@{host}" if host else key, []).append(doc)
        return by_version

    @staticmethod
    def _group_minima(docs: list[dict[str, Any]], source: str = "event") -> dict[str, float]:
        """Best warm minimum per official case in one timing source; unconfirmed implausible readings
        (scheduler.plausibility) wait for a cold confirmation before they count."""
        blocked = plausibility.unconfirmed(docs)
        kept = [{**doc, "cases": [c for c in doc.get("cases") or [] if plausibility.gate_minimum(doc, c, blocked)]}
                for doc in docs]
        return timing.best_minima(kept, source)

    @staticmethod
    def _group_regime_minima(docs: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
        """Best warm minima per official case split by instrumentation regime
        (``profiler``, ``event_clean``, ``event_profiled``), excluding unconfirmed implausible readings."""
        blocked = plausibility.unconfirmed(docs)
        kept = [{**doc, "cases": [c for c in doc.get("cases") or [] if plausibility.gate_minimum(doc, c, blocked)]}
                for doc in docs]
        return timing.minima_by_regime(kept)

    @staticmethod
    def _host_profiler_groups(groups: dict[str, list[dict[str, Any]]]):
        """Profiler runs with a known SoC, grouped by inputs, SoC, and host, newest first."""
        profiler_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for docs in groups.values():
            for doc in docs:
                soc = str((doc.get("environment") or {}).get("soc") or "").strip().lower()
                host = str(doc.get("host") or "")
                if host and soc and timing.is_profiled_run(doc):
                    profiler_groups.setdefault((pairing.pairing_key(doc), soc, host), []).append(doc)
        return sorted(profiler_groups.items(), reverse=True,
                      key=lambda group: max(d.get("finished_at") or "" for d in group[1]))

    def _case_bench_minima(self, title: str, sha: str | None, as_of: datetime.datetime | None = None,
                           key: str | None = None, source: str = "event"):
        """Best warm minimum per official case in one timing source over this SHA's formal,
        timing-eligible runs.

        Returns ``(pairing_key, {case_id: min_us}, runs)`` for ``key`` or, without one, for the
        official inputs of the newest run; None when there is no such run.
        """
        groups = self._case_bench_groups(title, sha, as_of)
        if key is None and groups:
            key = max(groups, key=lambda k: max(d.get("finished_at") or "" for d in groups[k]))
        if key not in groups:
            return None
        minima = self._group_minima(groups[key], source)
        return (key, minima, len(groups[key])) if minima else None

    def _case_bench_pair(self, title: str, cand_sha: str | None, base_sha: str | None,
                         as_of: datetime.datetime | None = None) -> dict[str, Any] | None:
        """Pair the candidate with the board SHA case by case on platform-run official cases.

        Evidence order: profiler minima of separate runs when the profiler covers at least 2/3 of
        shared event cases (run-to-run CV about 1%); else an A/B paired run of exactly these two
        SHAs (paired_timing; its arms alternate in one job, so drift between runs cancels); else
        same-regime event minima of separate runs (``event_clean`` vs ``event_clean``, or
        ``event_profiled`` vs ``event_profiled`` — never msprof-inflated ``event_us`` vs unprofiled
        ``event_warm`` ``event_us``). Cross-host evidence is a fallback for hardware profiler runs
        with identical official inputs and SoC.
        """
        if not cand_sha or not base_sha or cand_sha == base_sha:
            return None
        cand_groups = self._case_bench_groups(title, cand_sha, as_of)
        base_groups = self._case_bench_groups(title, base_sha, as_of)
        shared = set(cand_groups) & set(base_groups)
        key = max(shared, key=lambda k: max(d.get("finished_at") or "" for d in cand_groups[k])) if shared else None
        cand_by: dict[str, dict[str, float]] = {}
        base_by: dict[str, dict[str, float]] = {}
        cand_docs: list[dict[str, Any]] = []
        base_docs: list[dict[str, Any]] = []
        if key is not None:
            cand_docs = cand_groups[key]
            base_docs = base_groups[key]
            cand_by = self._group_regime_minima(cand_docs)
            base_by = self._group_regime_minima(base_docs)
        chosen = timing.common_source(cand_by, base_by)
        paired = paired_timing.load(self.workspace, title, cand_sha, base_sha, as_of=as_of)
        paired_ratios = paired_timing.ratios(paired) if paired is not None else {}
        if paired_ratios and (chosen is None or chosen[0] != "profiler"):
            ratios = {cid: max(0.25, min(4.0, ci["ratio"])) for cid, ci in paired_ratios.items()}
            official = {c["id"] for c in paired.get("cases") or [] if c.get("source") == "official"}
            rounds = min((ci.get("n") or 1) for ci in paired_ratios.values())
            return self._pair_summary(ratios, len(official) or len(ratios), rounds, rounds,
                                      paired=paired.get("run_id"), base_sha=base_sha,
                                      source=(paired.get("compare") or {}).get("source") or "event")
        if not chosen:
            base_profiler = self._host_profiler_groups(base_groups)
            for (inputs, soc, host), cand_docs in self._host_profiler_groups(cand_groups):
                cand_min = self._group_minima(cand_docs, "profiler")
                for (base_inputs, base_soc, base_host), base_docs in base_profiler:
                    if inputs != base_inputs or soc != base_soc or host == base_host:
                        continue
                    base_min = self._group_minima(base_docs, "profiler")
                    if cand_min.keys() & base_min.keys():
                        chosen = ("profiler", cand_min, base_min)
                        break
                if chosen:
                    break
        if chosen is None:
            return None
        source, cand_min, base_min = chosen
        common = sorted(set(cand_min).intersection(base_min))
        ratios = {cid: max(0.25, min(4.0, base_min[cid] / cand_min[cid])) for cid in common}
        if source == "profiler":
            runs_cand = sum(1 for d in cand_docs if timing.is_profiled_run(d))
            runs_base = sum(1 for d in base_docs if timing.is_profiled_run(d))
        elif cand_min is cand_by.get("event_clean"):
            runs_cand = sum(1 for d in cand_docs if not timing.is_profiled_run(d))
            runs_base = sum(1 for d in base_docs if not timing.is_profiled_run(d))
        else:
            runs_cand = sum(1 for d in cand_docs if timing.is_profiled_run(d))
            runs_base = sum(1 for d in base_docs if timing.is_profiled_run(d))
        return self._pair_summary(ratios, len(set(cand_min) | set(base_min)),
                                  max(1, runs_cand), max(1, runs_base), source=source,
                                  base_sha=base_sha)

    @staticmethod
    def _pair_summary(ratios: dict[str, float], official: int, runs_cand: int, runs_base: int,
                      **extra: Any) -> dict[str, Any]:
        geo = math.exp(sum(math.log(r) for r in ratios.values()) / len(ratios))
        return {
            "geo": geo,
            "matched": len(ratios),
            "official": official,
            "runs_cand": runs_cand,
            "runs_base": runs_base,
            # Per-case speedup so the extended state card reads the gate's own numbers (P06, 4.1 #14).
            "cases": {cid: round(r, 4) for cid, r in ratios.items()},
            "improved": sum(1 for r in ratios.values() if r > 1.03),
            "regressed": [f"{cid}({r:.2f}x)" for cid, r in sorted(ratios.items()) if r < 0.95],
            **extra,
        }

    def _case_bench_projection(self, title, sha, ledger, anchor_score, anchor_pub, anchor_hid, as_of=None):
        """Uncalibrated score projection of ``sha`` from case-bench pairing with the board SHA."""
        base_sha = ledger.active_board_sha or ledger.historical_best_sha
        pair = self._case_bench_pair(title, sha, base_sha, as_of)
        if pair is None or anchor_score <= 0:
            return None
        coverage = pair["matched"] / max(1, pair["official"])
        effective_speedup = max(0.35, min(2.5, 1.0 + coverage * (pair["geo"] - 1.0)))
        # Local evidence quality: enough paired cases, and a best-of-runs minimum on both sides.
        local_quality = min(1.0, pair["matched"] / 10.0) * (
            1.0 if pair.get("paired") or min(pair["runs_cand"], pair["runs_base"]) >= 2 else 0.75)
        projected = _project_score_from_speedup(anchor_score, anchor_pub, anchor_hid, effective_speedup,
                                                ledger.frontier_top1)
        return {"projected": projected, "pair": pair, "base_sha": base_sha,
                "effective_speedup": round(effective_speedup, 4), "local_quality": local_quality}

    def _receipt_projection(self, title: str, sha: str | None, ledger: ProblemLedger,
                            as_of: datetime.datetime | None = None) -> dict[str, Any] | None:
        """Per-case receipt prediction (scheduler.receipt_predict) against the board SHA.

        A replay (``as_of``) takes the board from the receipts that refreshed it: the replayed
        ledger's active SHA is the last judged row, which can be a Pass below the board or a WA.
        """
        if not sha:
            return None
        board = receipt_predict.board_sha(self.workspace, title, as_of) if as_of else ledger.active_board_sha
        try:
            return receipt_predict.predict(self.workspace, title, sha, [board, ledger.historical_best_sha], as_of,
                                           allow_other=False, write_map=as_of is None)
        except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError):
            return None

    def _replay_projection(self, method: str, title: str, sha: str, submitted: datetime.datetime):
        ledger = self.get_problem_ledger(title, as_of=submitted)
        if method == receipt_predict.METHOD:
            rp = self._receipt_projection(title, sha, ledger, submitted)
            return None if rp is None else {"projected": rp["estimated_score"], "local_quality": rp["coverage"]}
        cb = self._case_bench_projection(title, sha, ledger, ledger.current_score,
                                         ledger.public_score, ledger.hidden_score, submitted)
        return None if cb is None else {"projected": cb["projected"], "local_quality": cb["local_quality"]}

    def _receipt_residuals(self, method: str = CASE_BENCH_METHOD, *,
                           exclude_forced: bool = submit_intent.DEFAULT_EXCLUDE_FORCED) -> list[dict[str, Any]]:
        """(official score - projection) for every Pass receipt that had local evidence.

        The projection of ``method`` is replayed as of the submission time, so only runs finished
        before it count. Results never change once computed and are cached per receipt; keys of
        methods other than the original case-bench projection carry the method name.
        """
        sample_key = (method, exclude_forced)
        if sample_key in self._residuals_by_policy:
            return self._residuals_by_policy[sample_key]
        cache_path = self.workspace / "results" / ".case-bench-residuals.json"
        cache, _ = read_json_safe(cache_path)
        cache = cache if isinstance(cache, dict) else {}
        changed, out = False, []
        for row in self.outcomes:
            title = row.get("title")
            score = receipts.official_score(row)  # includes receipts that did not beat the board
            sha = str(row.get("canonical_sha") or row.get("sha") or "")
            submitted = _parse_iso(row.get("submitted_at"))
            if (row.get("status") != "Pass" or not isinstance(score, (int, float)) or score <= 0
                    or submitted is None or not re.fullmatch(r"[0-9a-f]{40}", sha)):
                continue
            marks = submit_intent.calibration_marks(self.workspace, row, exclude_forced=exclude_forced)
            if marks["excluded"]:
                # 4.3 P23 (R5 §7): a forced or overridden shot says nothing about the estimator's
                # own accuracy; its receipt never enters the residual sample.
                continue
            key = f"{title}:{sha}:{row.get('submitted_at')}"
            if method != CASE_BENCH_METHOD:
                key = f"{method}:{key}"
            if key not in cache:
                cache[key], changed = None, True
                if (self.workspace / "results" / title / sha / "bench-runs").is_dir():
                    try:
                        cache[key] = self._replay_projection(method, title, sha, submitted)
                    except Exception:  # noqa: BLE001 - a replay failure only drops this sample
                        cache[key] = None
            if cache[key] is not None:
                out.append({"title": title, "at": submitted, "intent": marks["intent"],
                            "residual": float(score) - cache[key]["projected"]})
        if changed:
            try:
                atomic_write_json(cache_path, cache)
            except OSError:
                pass
        self._residuals_by_policy[sample_key] = out
        return out

    def prediction_confidence(self, title: str, as_of: datetime.datetime | None = None,
                              method: str = CASE_BENCH_METHOD, *,
                              exclude_forced: bool = submit_intent.DEFAULT_EXCLUDE_FORCED) -> dict[str, Any]:
        """Effective receipt count, mean residual and residual variance (None below two samples).

        Receipts of this problem count once, other problems' receipts half.
        """
        samples = self._receipt_residuals(method, exclude_forced=exclude_forced)
        weights = [(1.0 if r["title"] == title else OTHER_PROBLEM_WEIGHT, r["residual"])
                   for r in samples if as_of is None or r["at"] < as_of]
        n_eff = sum(w for w, _ in weights)
        if n_eff <= 0:
            return {"n_eff": 0.0, "mean": 0.0, "var": None}
        mean = sum(w * r for w, r in weights) / n_eff
        var = (sum(w * (r - mean) ** 2 for w, r in weights) / (n_eff - 1.0)) if n_eff >= 2.0 else None
        return {"n_eff": round(n_eff, 2), "mean": mean, "var": var}

    def _load_perf_for_sha(self, title: str, sha: str | None) -> dict[str, Any]:
        if sha:
            vlog = self.workspace / "results" / title / sha / "validation.log"
            if vlog.is_file():
                return parse_validation_perf(vlog.read_text(errors="replace"))
        return parse_validation_perf("")

    def _select_same_soc_baseline(
        self,
        title: str,
        cand_sha: str,
        cand_perf: dict[str, Any],
        default_base_sha: str | None,
        as_of: datetime.datetime | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Prefer a baseline validation on the same `RUNTIME_SOC` as `cand_sha`.

        Avoids cross-SoC (legacy vs current SoC) host-enqueue floor mismatches
        (~7.0 us vs ~11.1-12.5 us) by matching:
          1. `default_base_sha` itself if validated on `cand_soc`
          2. Any passing `cand_soc` validation whose comment-stripped `op_host`/`op_kernel`
             fingerprint matches `default_base_sha` (e.g. `7926c36`, `b08510f`, `9c743dc`)
          3. Earliest passing `cand_soc` baseline validation finished prior to `cand_sha`
             (e.g. `af5b55a` for `PReluGradUpdate`, `cca8ba3` for `Multilabel`, `4eee530` for `ConcatD`)
        """
        base_perf = (
            self._load_perf_for_sha(title, default_base_sha)
            if default_base_sha and default_base_sha != cand_sha
            else self._load_perf_for_sha(title, None)
        )
        cand_soc = cand_perf.get("runtime_soc")
        if not cand_soc or not default_base_sha or default_base_sha == cand_sha:
            return default_base_sha, base_perf

        if base_perf.get("runtime_soc") == cand_soc:
            return default_base_sha, base_perf

        res_dir = self.workspace / "results" / title
        if not res_dir.is_dir():
            return default_base_sha, base_perf

        # Find cand finished_at timestamp if available so we only pick prior baselines
        cand_rj = res_dir / cand_sha / "result.json"
        cand_ts = None
        if cand_rj.is_file():
            try:
                cand_ts = _parse_iso(json.loads(cand_rj.read_text()).get("finished_at"))
            except Exception:
                pass
        cutoff_ts = as_of or cand_ts

        same_soc_runs: list[tuple[datetime.datetime, str, dict[str, Any]]] = []
        for rj in res_dir.glob("*/result.json"):
            sha_d = rj.parent.name.lower()
            if sha_d == cand_sha or not re.fullmatch(r"[0-9a-f]{40}", sha_d):
                continue
            try:
                rdata = json.loads(rj.read_text())
            except Exception:
                continue
            if rdata.get("exit_code") != 0:
                continue
            fts = _parse_iso(rdata.get("finished_at"))
            if cutoff_ts is not None and fts is not None and fts > cutoff_ts:
                continue
            vlog = rj.parent / "validation.log"
            if not vlog.is_file():
                continue
            txt = vlog.read_text(errors="replace")
            if "EXTENDED_PASSED" not in txt or "FAST_LANE=1" in txt:
                continue
            p_info = parse_validation_perf(txt)
            if p_info.get("runtime_soc") != cand_soc:
                continue
            if not (p_info["profiler_cases"] or p_info["same_soc_exec_cases"] or p_info["dev_event_cases"]):
                continue
            same_soc_runs.append((fts or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), sha_d, p_info))

        if not same_soc_runs:
            return default_base_sha, base_perf

        same_soc_runs.sort(key=lambda x: (x[0], str(x[1])))
        repo = self.workspace / device_setting("work_prefix") / title
        target_fp = _code_fingerprint(repo, default_base_sha)
        if target_fp:
            for _fts, sha_d, p_info in reversed(same_soc_runs):
                if _code_fingerprint(repo, sha_d) == target_fp:
                    return sha_d, p_info

        # If default_base_sha already shares hardware profiler_cases with cand_perf, keep
        # default_base_sha rather than substituting a different C++ implementation!
        if cand_perf.get("profiler_cases") and base_perf.get("profiler_cases"):
            if set(cand_perf["profiler_cases"]).intersection(base_perf["profiler_cases"]):
                return default_base_sha, base_perf

        # Fallback (when default_base_sha lacks profiler or uses cross-SoC dev_us/exec=):
        # pick earliest passing baseline run on cand_soc (e.g. af5b55a for PReluGradUpdate)
        return same_soc_runs[0][1], same_soc_runs[0][2]

    def estimate(
        self,
        title: str,
        sha: str | None = None,
        speedup: float | None = None,
        note: str = "",
        as_of: datetime.datetime | None = None,
        override_board_score: float | None = None,
        override_board_status: str | None = None,
        fast_cached_cal: bool = False,
        ranking_v2: bool = False,
        jitter_from_noise: bool = True,
        *,
        exclude_forced: bool = submit_intent.DEFAULT_EXCLUDE_FORCED,
    ) -> ScoreEstimate:
        """Estimate contemporary online score, expected delta, and uncertainty sigma.

        ``jitter_from_noise`` (4.3 P29, on by default) replaces the constant same-source jitter with
        the problem's measured judge noise; ``ranking_v2`` (off by default) additionally puts a
        cross-generation change through the saturation transform and the fitted shrink.
        """
        canonical_sha = resolve_sha(self.workspace, title, sha)
        short_sha = canonical_sha[:7] if canonical_sha else "unknown"
        ledger = self.get_problem_ledger(
            title,
            as_of=as_of,
            override_board_score=override_board_score,
            override_board_status=override_board_status,
        )
        ref_now = as_of or datetime.datetime.now(datetime.timezone.utc)
        anchor_ts = _parse_iso(ledger.active_judged_at) if ledger.current_score > 0 else ref_now
        if anchor_ts is None:
            anchor_ts = ref_now
        # 4.3 P29: the same-source jitter is measured per problem (contest-pooled when a problem has
        # too few repeated judgments, the 4.2.1 constant when nothing is measured).
        jitter_info = judge_noise.jitter_sigma(self.workspace, title) if jitter_from_noise else {
            "sigma": judge_noise.DEFAULT_JITTER_SIGMA, "df": 0, "source": "constant"}
        jitter = float(jitter_info["sigma"])

        rows = self._filtered_outcomes(title, as_of=as_of)
        prior_same_sha_scores: list[tuple[datetime.datetime | None, float]] = []
        for r in rows:
            judged = receipts.official_score(r)  # judged below the board: still a draw
            if r.get("status") == "Pass" and isinstance(judged, (int, float)) and judged > 0:
                if (r.get("canonical_sha") or r.get("sha")) == canonical_sha:
                    ts = _parse_iso(r.get("submitted_at") or r.get("finished_at"))
                    prior_same_sha_scores.append((ts, float(judged)))

        cand_perf = self._load_perf_for_sha(title, canonical_sha)
        raw_base_sha = ledger.active_board_sha or ledger.historical_best_sha
        base_sha, base_perf = self._select_same_soc_baseline(
            title, canonical_sha, cand_perf, raw_base_sha, as_of=as_of
        )
        same_soc = bool(
            cand_perf.get("runtime_soc")
            and cand_perf.get("runtime_soc") == base_perf.get("runtime_soc")
        )

        # Select highest-fidelity compatible case dictionary between cand_perf and base_perf
        pair_cand_cases: dict[str, float] = {}
        pair_base_cases: dict[str, float] = {}
        pair_kind = cand_perf.get("source", "none")
        exec_floor_us = 0.0

        if cand_perf.get("profiler_cases") and base_perf.get("profiler_cases"):
            pair_cand_cases = cand_perf["profiler_cases"]
            pair_base_cases = base_perf["profiler_cases"]
            pair_kind = cand_perf["source"]
        elif ((cand_perf.get("has_hw_evidence") and not cand_perf.get("profiler_cases"))
              or (base_perf.get("has_hw_evidence") and not base_perf.get("profiler_cases"))):
            # Hardware `profiler` ran but only kernel-level aggregates came back (`PROF_SUMMARY`):
            # they name no case, so there is no A/B pairing.  Do not silently substitute the
            # host-enqueue (`exec=`) or `aclrtRecordEvent` (`dev_us`) floors for them.
            pair_kind = "prof_summary_aggregate"
        elif same_soc and cand_perf.get("runtime_soc") == device_setting("soc") and cand_perf.get("same_soc_exec_cases") and base_perf.get("same_soc_exec_cases"):
            # Same-SoC exec= pairing on the configured SoC (> 11.5 us above 11.1 us enqueue floor)
            floor_thresh = 11.5
            exec_floor_us = 11.1
            for k_c in set(cand_perf["same_soc_exec_cases"]).intersection(base_perf["same_soc_exec_cases"]):
                tb = base_perf["same_soc_exec_cases"][k_c]
                tc = cand_perf["same_soc_exec_cases"][k_c]
                if max(tb, tc) > floor_thresh:
                    pair_base_cases[k_c] = max(exec_floor_us, tb)
                    pair_cand_cases[k_c] = max(exec_floor_us, tc)
            pair_kind = f"same_soc_exec({cand_perf['runtime_soc']})"
        elif same_soc and cand_perf.get("dev_event_cases") and base_perf.get("dev_event_cases"):
            floor_thresh = 13.0 if cand_perf.get("runtime_soc") == device_setting("soc") else 7.8
            for k_c in set(cand_perf["dev_event_cases"]).intersection(base_perf["dev_event_cases"]):
                tb = base_perf["dev_event_cases"][k_c]
                tc = cand_perf["dev_event_cases"][k_c]
                if max(tb, tc) > floor_thresh:
                    pair_base_cases[k_c] = tb
                    pair_cand_cases[k_c] = tc
            pair_kind = f"same_soc_dev_us({cand_perf['runtime_soc']})"
        elif same_soc and cand_perf.get("cases") and base_perf.get("cases"):
            pair_cand_cases = cand_perf["cases"]
            pair_base_cases = base_perf["cases"]

        matched_cases = 0
        improved_cases = 0
        regressed_cases: list[str] = []
        effective_speedup = 1.0
        method = "baseline_prior"
        detail = ""
        cal_trust = 0.5
        explore_eligible = False
        explore_reason = ""
        explore_evidence: dict[str, Any] = {}
        thermal_drift_us = 0.0
        binary_delta_pct: float | None = None
        ucb_delta_override: float | None = None
        calibration_samples = 0.0
        calibration_bias = 0.0
        receipt_rp = None

        # Reference anchor when current board is 0 / no-submission
        anchor_score = ledger.current_score
        anchor_pub = ledger.public_score
        anchor_hid = ledger.hidden_score
        if anchor_score <= 0.0:
            if ledger.contemporary_best_score > 0:
                anchor_score = ledger.contemporary_best_score
            elif title in VERIFIED_BEST_FALLBACK and as_of is None:
                anchor_score = round(VERIFIED_BEST_FALLBACK[title][1] * ledger.decay_factor_gamma, 2)
            else:
                anchor_score = round(0.55 * ledger.frontier_top5, 2)
            anchor_pub = round(min(9.0, anchor_score * 0.13), 2)
            anchor_hid = round(max(0.0, anchor_score - anchor_pub), 2)

        # 1. Explicit caller speedup override (--speedup k)
        if speedup is not None and speedup > 0:
            effective_speedup = float(speedup)
            estimated_score = _project_score_from_speedup(
                anchor_score, anchor_pub, anchor_hid, effective_speedup, ledger.frontier_top1
            )
            sigma = math.sqrt(jitter ** 2 + 2.0 ** 2)
            method = "explicit_speedup"
            detail = f"explicit speedup={effective_speedup:.3f}x over anchor={anchor_score:.2f}"

        # 2a. Active-Board Identity Invariant (live mode: candidate_sha == active_board_sha
        #     OR comment-stripped op_host/op_kernel C++ code is identical to active_board_sha!)
        elif (
            as_of is None
            and override_board_score is None
            and canonical_sha
            and ledger.active_board_sha
            and ledger.current_score > 0.0
            and (
                canonical_sha == ledger.active_board_sha
                or (
                    _code_fingerprint(self.workspace / device_setting("work_prefix") / title, canonical_sha) is not None
                    and _code_fingerprint(self.workspace / device_setting("work_prefix") / title, canonical_sha)
                    == _code_fingerprint(self.workspace / device_setting("work_prefix") / title, ledger.active_board_sha)
                )
            )
        ):
            estimated_score = ledger.current_score
            effective_speedup = 1.0
            m = max(1, len(prior_same_sha_scores))
            sigma = round(jitter * math.sqrt(1.0 + 1.0 / m), 2)
            method = "active_board_identity"
            same_lbl = (
                f"SHA {short_sha} is already active on board"
                if canonical_sha == ledger.active_board_sha
                else f"SHA {short_sha} is C++-source-identical to active {ledger.active_board_sha[:7]}"
            )
            detail = (
                f"{same_lbl} (S_live={ledger.current_score:.2f}, "
                f"S_judged={ledger.active_judged_score}, gamma={ledger.decay_factor_gamma:.4f}); restore_gain=0.00"
            )

        # 2b. Historical same-SHA restore (Decay-discounted contemporary equivalent)
        elif prior_same_sha_scores:
            m = len(prior_same_sha_scores)
            contemp_draws = [
                self.discount_draw_to_contemporary(s, t_k, ledger.decay_factor_gamma, anchor_ts)
                for t_k, s in prior_same_sha_scores
            ]
            # In live mode use median (robust to single -2sigma outlier); in 2-draw replay median == mean
            estimated_score = round(float(statistics.median(contemp_draws)), 2)
            effective_speedup = round(estimated_score / anchor_score, 4) if anchor_score > 0 else 1.0
            sigma = round(jitter * math.sqrt(1.0 + 1.0 / m), 2)
            method = "historical_sha_decay_adjusted"
            raw_str = "/".join(f"{s:.2f}" for _, s in prior_same_sha_scores)
            cnt_str = "/".join(f"{c:.2f}" for c in contemp_draws)
            detail = (
                f"same-SHA {m} draw(s) raw=[{raw_str}] -> contemp=[{cnt_str}] "
                f"(gamma={ledger.decay_factor_gamma:.4f}) => est={estimated_score:.2f}"
            )

        # 2c. Per-case receipt prediction: the board SHA's official per-case times scaled by the
        #     local paired ratio on mapped cases, scored with the judge's formula (4.1 #7).
        elif (rp := (None if pair_cand_cases else self._receipt_projection(
                title, canonical_sha, ledger, as_of))) is not None:
            matched_cases = rp["matched"]
            improved_cases = len(rp["improved"])
            regressed_cases = list(rp["regressed"])
            effective_speedup = rp["geo"]
            local_quality = rp["coverage"] * (1.0 if min(rp["runs"]) >= 2 else 0.75)
            prior_var = jitter ** 2 + (1.0 + 3.0 * (1.0 - local_quality)) ** 2
            conf = self.prediction_confidence(title, as_of, receipt_predict.METHOD, exclude_forced=exclude_forced)
            n_eff, k0 = conf["n_eff"], CONFIDENCE_PRIOR_WEIGHT
            calibration_samples = n_eff
            calibration_bias = round(n_eff / (n_eff + k0) * conf["mean"], 2)
            var = prior_var if conf["var"] is None else (k0 * prior_var + n_eff * conf["var"]) / (k0 + n_eff)
            sigma = round(math.sqrt(var), 2)
            estimated_score = round(max(0.0, rp["estimated_score"] + calibration_bias), 2)
            cal_trust = local_quality * (0.3 + 0.7 * n_eff / (n_eff + k0))
            base_sha = rp["base_sha"]
            method = receipt_predict.METHOD
            receipt_rp = rp
            refresh = f", refreshes tbest on {len(rp['refresh_tbest'])}" if rp["refresh_tbest"] else ""
            detail = (
                f"{rp['matched']}/{rp['timed']} judge cases via {rp['map_method']} map vs "
                f"{base_sha[:7]} ({rp['base_source']}): base {rp['base_score']:.2f} -> {rp['estimated_score']:.2f} "
                f"at tbest {str(rp['tbest_observed_at'] or '')[:16]}{refresh}; {n_eff:g} receipt(s) "
                f"calibrate bias {calibration_bias:+.2f}"
            )

        # 2d. Case-bench pairing: platform-run formal suites of the candidate and the board SHA,
        #     official cases only, calibrated against earlier official receipts.
        elif (cb := (None if pair_cand_cases else self._case_bench_projection(
                title, canonical_sha, ledger, anchor_score, anchor_pub, anchor_hid, as_of))) is not None:
            cb_pair = cb["pair"]
            matched_cases = cb_pair["matched"]
            improved_cases = cb_pair["improved"]
            regressed_cases = cb_pair["regressed"]
            effective_speedup = cb["effective_speedup"]
            local_quality = cb["local_quality"]
            prior_var = jitter ** 2 + (1.8 + 2.2 * (1.0 - local_quality)) ** 2
            conf = self.prediction_confidence(title, as_of, exclude_forced=exclude_forced)
            n_eff, k0 = conf["n_eff"], CONFIDENCE_PRIOR_WEIGHT
            calibration_samples = n_eff
            calibration_bias = round(n_eff / (n_eff + k0) * conf["mean"], 2)
            var = prior_var if conf["var"] is None else (k0 * prior_var + n_eff * conf["var"]) / (k0 + n_eff)
            sigma = round(math.sqrt(var), 2)
            estimated_score = round(max(0.0, cb["projected"] + calibration_bias), 2)
            cal_trust = local_quality * (0.3 + 0.7 * n_eff / (n_eff + k0))
            base_sha = cb["base_sha"]
            method = CASE_BENCH_METHOD
            detail = (
                f"{matched_cases}/{cb_pair['official']} official cases vs {(base_sha or '')[:7]} "
                f"({cb_pair['runs_cand']}+{cb_pair['runs_base']} runs): geo={cb_pair['geo']:.3f}x, "
                f"improved={improved_cases}, regressed={len(regressed_cases)}; projected "
                f"{cb['projected']:.2f}, {n_eff:g} receipt(s) calibrate bias {calibration_bias:+.2f}"
            )

        # 3. Calibrated Pairwise Simplex-MAP Bucket Model -> Paired A/B Fallback
        elif (pair_cand_cases and pair_base_cases) or (cand_perf.get("profiler_cases") and base_sha):
            cal_pred = self.get_calibrator().predict_candidate(
                title=title,
                cand_sha=canonical_sha,
                base_sha=base_sha,
                ledger=ledger,
                as_of=as_of,
                fast_cached_cal=fast_cached_cal,
                jitter_sigma=jitter,  # 4.3 P29: the measured noise inside the calibrator's sigma
            )
            common = sorted(set(pair_cand_cases).intersection(pair_base_cases))
            if cal_pred is not None:
                estimated_score = cal_pred["estimated_score"]
                sigma = cal_pred["sigma"]
                effective_speedup = cal_pred["effective_speedup"]
                matched_cases = cal_pred["matched_cases"]
                improved_cases = cal_pred["improved_cases"]
                regressed_cases = cal_pred["regressed_cases"]
                method = cal_pred["method"]
                detail = cal_pred["detail"]
                cal_trust = float(cal_pred.get("calibration_trust", 0.5))
                explore_eligible = bool(cal_pred.get("explore_eligible", False))
                explore_reason = str(cal_pred.get("explore_reason", ""))
                explore_evidence = dict(cal_pred.get("explore_evidence") or {})
                thermal_drift_us = float(cal_pred.get("thermal_drift_us", 0.0))
                binary_delta_pct = cal_pred.get("binary_delta_pct")
                if cal_pred.get("ucb_delta") is not None:
                    ucb_delta_override = float(cal_pred["ucb_delta"])
            elif common:
                matched_cases = len(common)
                log_ratios: list[float] = []
                for cname in common:
                    t_b = pair_base_cases[cname]
                    t_c = pair_cand_cases[cname]
                    if t_b <= 0 or t_c <= 0:
                        continue
                    ratio = t_b / t_c
                    if ratio > 1.03:
                        improved_cases += 1
                    elif ratio < 0.95:
                        regressed_cases.append(f"{cname}({ratio:.2f}x)")
                    log_ratios.append(math.log(max(0.25, min(3.5, ratio))))

                raw_geo = math.exp(sum(log_ratios) / len(log_ratios)) if log_ratios else 1.0
                # PROF_SUMMARY aggregates multi-iteration hardware profiler Task Duration directly
                coverage = 0.72 if pair_kind == "prof_summary" else min(0.85, matched_cases / 10.0)
                reg_penalty = 0.03 * len(regressed_cases)
                effective_speedup = max(0.35, min(1.80, 1.0 + coverage * (raw_geo - 1.0) - reg_penalty))
                estimated_score = _project_score_from_speedup(
                    anchor_score, anchor_pub, anchor_hid, effective_speedup, ledger.frontier_top1
                )
                model_err = 1.8 if (cand_perf["is_profiler"] and (matched_cases >= 10 or pair_kind == "prof_summary")) else 2.8
                sigma = round(math.sqrt(jitter ** 2 + model_err ** 2), 2)
                method = f"paired_{pair_kind}"
                soc_tag = f" [{cand_perf.get('runtime_soc')}]" if cand_perf.get("runtime_soc") else ""
                detail = (
                    f"{matched_cases} paired cases vs {(base_sha or '')[:7]}{soc_tag}: raw_geo={raw_geo:.3f}x, "
                    f"eff={effective_speedup:.3f}x, improved={improved_cases}, regressed={len(regressed_cases)}"
                )
            else:
                effective_speedup, matched_cases, detail = _extract_note_speedup(note)
                if effective_speedup is None:
                    effective_speedup = 1.0
                    detail = f"unmatched perf schema ({cand_perf['source']} vs {base_perf['source']}); neutral 1.00x"
                estimated_score = _project_score_from_speedup(
                    anchor_score, anchor_pub, anchor_hid, effective_speedup, ledger.frontier_top1
                )
                if matched_cases:
                    # Clamp unverified note-heuristic delta conservatively
                    estimated_score = round(max(anchor_score - 5.0, min(anchor_score + 6.0, estimated_score)), 2)
                sigma = round(math.sqrt(jitter ** 2 + 5.0 ** 2), 2)
                cal_trust = 0.25
                method = "note_heuristic" if matched_cases else "unmatched_neutral"

        # 4. Torch reference spectrum ratio or commit/queue note heuristic
        else:
            note_k, n_sig, note_det = _extract_note_speedup(note)
            if note_k is not None:
                effective_speedup = note_k
                matched_cases = n_sig
                estimated_score = _project_score_from_speedup(
                    anchor_score, anchor_pub, anchor_hid, effective_speedup, ledger.frontier_top1
                )
                estimated_score = round(max(anchor_score - 5.0, min(anchor_score + 6.0, estimated_score)), 2)
                sigma = round(math.sqrt(jitter ** 2 + 5.0 ** 2), 2)
                cal_trust = 0.25
                method = "note_heuristic"
                detail = note_det
            elif cand_perf["torch_cases"] and cand_perf["cases"]:
                common_t = set(cand_perf["cases"]).intersection(cand_perf["torch_cases"])
                if common_t:
                    ratios_t = [
                        max(0.15, min(2.0, cand_perf["torch_cases"][c] / cand_perf["cases"][c]))
                        for c in common_t
                        if cand_perf["cases"][c] > 0
                    ]
                    geo_t = math.exp(sum(math.log(r) for r in ratios_t) / len(ratios_t))
                    implied_sc = min(ledger.frontier_top1, 58.0 * geo_t)
                    if ledger.current_score <= 0:
                        estimated_score = round(implied_sc, 2)
                    else:
                        estimated_score = round(0.65 * anchor_score + 0.35 * implied_sc, 2)
                    effective_speedup = round(estimated_score / anchor_score, 4) if anchor_score > 0 else 1.0
                    matched_cases = len(common_t)
                    sigma = round(math.sqrt(jitter ** 2 + 3.8 ** 2), 2)
                    method = "torch_ref_ratio"
                    detail = f"{len(common_t)} cases vs torch built-in (geo={geo_t:.2f}x)"
                else:
                    estimated_score = round(anchor_score, 2)
                    sigma = round(math.sqrt(jitter ** 2 + 4.0 ** 2), 2)
                    method = "anchor_fallback"
                    detail = f"no paired baseline perf; anchored at {anchor_score:.2f}"
            else:
                estimated_score = round(anchor_score, 2)
                sigma = round(math.sqrt(jitter ** 2 + 4.0 ** 2), 2)
                method = "anchor_fallback"
                detail = f"no perf telemetry found; anchored at {anchor_score:.2f}"

        # 4.3 P29: a cross-generation change is re-scored with the judge's own formula and shrunk by
        # the coefficient fitted on this problem's earlier receipts (`scheduler.ranking`).
        ranking_info: dict[str, Any] = {"jitter": jitter_info}
        if ranking_v2 and canonical_sha:
            repo = self.workspace / str(self.problems_meta.get(title, {}).get("path")
                                        or f"{device_setting('work_prefix')}/{title}")
            tiered = ranking.adjust(
                self.workspace, title, repo, canonical_sha, base_sha or raw_base_sha, anchor_score,
                effective_speedup, estimated_score - anchor_score, as_of=as_of)
            ranking_info.update(tiered)
            if tiered.get("applied") and tiered.get("tier") == ranking.CROSS_GEN:
                estimated_score = float(tiered["estimated_score"])

        delta_expected = round(estimated_score - ledger.current_score, 2)
        weighted_delta = round(ledger.difficulty * delta_expected, 2)
        prob_pos = round(_normal_cdf(delta_expected / sigma), 4) if sigma > 0 else (1.0 if delta_expected > 0 else 0.0)
        ucb_val = (
            round(ucb_delta_override, 2)
            if ucb_delta_override is not None
            else round(delta_expected + (0.85 + 0.55 * (1.0 - cal_trust)) * sigma, 2)
        )

        interval = predict_interval.build(self.workspace, title, receipt_rp, estimated_score, sigma,
                                          shift=calibration_bias if receipt_rp else 0.0, as_of=as_of,
                                          exclude_forced=exclude_forced)
        return ScoreEstimate(
            title=title,
            sha=canonical_sha,
            short_sha=short_sha,
            difficulty=ledger.difficulty,
            board_status=ledger.board_status,
            current_score=ledger.current_score,
            estimated_score=round(estimated_score, 2),
            delta_expected=delta_expected,
            weighted_delta=weighted_delta,
            confidence_sigma=round(sigma, 2),
            prob_positive=prob_pos,
            recoverable_headroom=ledger.recoverable_headroom,
            effective_speedup=round(effective_speedup, 4),
            estimation_method=method,
            baseline_sha=base_sha,
            decay_factor_gamma=ledger.decay_factor_gamma,
            raw_historical_best_score=ledger.raw_historical_best_score,
            contemporary_best_score=ledger.contemporary_best_score,
            true_restore_gain=ledger.true_restore_gain,
            matched_cases=matched_cases,
            improved_cases=improved_cases,
            regressed_cases=regressed_cases,
            detail=detail,
            ucb_delta=ucb_val,
            calibration_trust=round(cal_trust, 3),
            explore_eligible=explore_eligible,
            explore_reason=explore_reason,
            explore_evidence=explore_evidence,
            thermal_drift_us=round(thermal_drift_us, 3),
            binary_delta_pct=round(binary_delta_pct, 2) if binary_delta_pct is not None else None,
            expected_improvement=round(expected_improvement(delta_expected, sigma), 2),
            calibration_samples=round(calibration_samples, 2),
            calibration_bias=calibration_bias,
            prediction_interval=interval,
            ranking=ranking_info,
        )
