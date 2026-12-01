"""Stigmergic pheromone updates, exponential time decay, refutation->dead-end derivation, and 5-Pillar KB promotion."""
from __future__ import annotations

import datetime
import math
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..ledger.gitref import valid_sha
from .crystals import get_crystal, load_crystals, locked, refute_crystal, update_crystal, _persist, _read_all_unlocked
from .schema import CrystalOrigin, ThoughtCrystal
from .signature import decayed_pheromone_value


def _memory_settings(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(_cfg.DEFAULT_CONFIG.get("collective_memory") or {})
    try:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
    except Exception:
        doc = {}
    sec = doc.get("collective_memory") if isinstance(doc, dict) else None
    if isinstance(sec, dict):
        base.update(sec)
    return base


def recompute_pheromone(crystal: ThoughtCrystal) -> float:
    """Bayesian-smoothed stigmergic utility score in [0.05, 1.0]."""
    stats = crystal.utility_stats
    # Prior anchored by evidence tier weight
    prior_alpha = 1.5 + 2.0 * crystal.evidence.weight
    prior_beta = 1.5 + 1.0 * (1.0 - crystal.evidence.weight)
    pos = stats.objective_wins * 2.5 + max(0, stats.adoptions - stats.objective_wins) * 0.8
    unadopted = max(0, stats.deliveries - stats.adoptions)
    neg = unadopted * 0.45 + stats.refutations * 3.0
    score = (prior_alpha + pos) / (prior_alpha + prior_beta + pos + neg)
    if crystal.temporal.status == "refuted":
        score = min(score, 0.15)
    return round(max(0.05, min(1.0, score)), 4)


def on_delivery(
    ws: Path | str,
    crystal_ids: list[str],
    *,
    agent_id: str = "",
    problem: str = "",
    now: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    """Record delivery of crystals to a worker and demote ignored crystals to cold_pool."""
    s = _memory_settings()
    cold_limit = int(s.get("cold_delivery_limit") or 3)
    updated: list[dict[str, Any]] = []
    for cid in dict.fromkeys(str(x).strip() for x in (crystal_ids or []) if str(x).strip()):
        def _mut(c: ThoughtCrystal) -> None:
            c.utility_stats.deliveries += 1
            if (
                c.utility_stats.deliveries >= cold_limit
                and c.utility_stats.adoptions == 0
                and c.utility_stats.objective_wins == 0
                and c.kind != "dead_end_boundary"
            ):
                c.utility_stats.cold_pool = True
            c.pheromone_weight = recompute_pheromone(c)

        res = update_crystal(ws, cid, _mut, now=now)
        if res is not None:
            updated.append({
                "crystal_id": res.crystal_id,
                "deliveries": res.utility_stats.deliveries,
                "cold_pool": res.utility_stats.cold_pool,
                "pheromone_weight": res.pheromone_weight,
            })
    return updated


def _observed_speedup(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return round(float(value), 4)
    return None


def promote_to_kb(
    ws: Path | str,
    crystal: ThoughtCrystal,
    *,
    parhelion_home: Path | None = None,
    problem: str = "",
    sha: str = "",
    speedup: float | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Submit a quarantined KB draft backed by observations for individual problem/commit pairs."""
    from ..knowledge.evolution import record_kb_entry, validate_evidence

    pillar = "hardware" if crystal.kind in ("micro_cliff", "dead_end_boundary") else "community"
    origin = crystal.origin
    source = crystal.evidence
    origin_key = (origin.problem.strip(), origin.sha.strip().lower())
    records = {(str(r.get("problem") or "").strip(), str(r.get("sha") or "").strip().lower()): r
               for r in crystal.utility_stats.win_records}
    if sha:
        explicit_sha = sha.strip().lower()
        explicit_problem = problem.strip()
        if not explicit_problem:
            # Older callers only supplied a SHA. Its problem must be unambiguous.
            known = {p for p, commit in records if commit == explicit_sha}
            if explicit_sha == origin_key[1]:
                known.add(origin_key[0])
            if not known:
                known = {p for p in [origin.problem, *crystal.utility_stats.win_problems] if p}
                known.update(p for p, _ in records if p)
            if len(known) == 1:
                explicit_problem = known.pop()
        if explicit_problem:
            records.setdefault((explicit_problem, explicit_sha), {"speedup": speedup})

    ev_rows: list[dict[str, Any]] = []
    has_sha = False
    for prob, commit in dict.fromkeys([origin_key, *records]):
        if not prob or not valid_sha(commit):
            continue
        has_sha = True
        record = records.get((prob, commit), {})
        is_origin = (prob, commit) == origin_key
        online = is_origin and source.tier == "online_receipt" and source.verified is True
        note = str(record.get("exp_ref") or "")
        if is_origin:
            source_name = {"online_receipt": "reported online receipt", "final_msprof": "profiler"}.get(source.tier, "")
            note = " ".join(filter(None, (source_name, source.metric, note)))
        row = {
            "workspace": str(Path(ws).expanduser().resolve()), "problem": prob, "sha": commit,
            "verdict": "anti-pattern" if crystal.kind == "dead_end_boundary" else "win",
            "evidence_class": "online_receipt" if online else "local", "note": note,
        }
        observed = _observed_speedup(record.get("speedup"))
        if observed is not None:
            row["speedup"] = observed
        if record.get("ts"):
            row["recorded_at"] = record["ts"]
        try:
            ev_rows.append(validate_evidence(row))
        except ValueError:
            # A SHA alone cannot satisfy the KB's measurement/source gate.
            continue
    if not ev_rows:
        reason = "no measured evidence for KB promotion" if has_sha else "no real SHA evidence for KB promotion"
        return {"ok": False, "skipped": True, "reason": reason}

    problems = list(dict.fromkeys(r["problem"] for r in ev_rows))
    payload: dict[str, Any] = {
        "title": crystal.title or f"CTMM {crystal.crystal_id}",
        "summary": crystal.thought_template,
        "bottlenecks": list(crystal.signature.bottlenecks) or ["general-perf"],
        "regimes": list(crystal.signature.regimes) or ["M_MID_UB"],
        "dtypes": list(crystal.signature.dtypes) or ["float32"],
        "tags": list(dict.fromkeys([*crystal.tags, "ctmm-promoted", crystal.crystal_id.lower()])),
        "trigger": crystal.trigger_condition,
        "failure_domain": crystal.boundary_and_pitfall,
        "applicable_problems": problems,
        "evidence": ev_rows,
        "author_role": "ctmm_auto",
        "force_unverified": True,
        "body": (
            f"## Thought Template\n{crystal.thought_template}\n\n"
            f"## Trigger Condition\n{crystal.trigger_condition}\n\n"
            f"## Boundary & Pitfall\n{crystal.boundary_and_pitfall}\n\n"
            f"Promoted automatically from CTMM crystal `{crystal.crystal_id}` with recorded evidence "
            f"across {len(problems)} problem(s): {', '.join(problems)}."
        ),
    }
    res = record_kb_entry(pillar, payload, parhelion_home=parhelion_home)
    kb_id = str((res.get("entry") or {}).get("id") or "")
    if kb_id:
        update_crystal(
            ws,
            crystal.crystal_id,
            lambda c: setattr(c.utility_stats, "promoted_kb_id", kb_id),
            now=now,
        )
    return {"ok": True, "kb_id": kb_id, "pillar": pillar, "problems": problems}


def on_outcome(
    ws: Path | str,
    *,
    agent_id: str,
    problem: str,
    crystal_ids: list[str],
    outcome: str,
    speedup: float | None = None,
    sha: str = "",
    exp_ref: str = "",
    reason: str = "",
    auto_promote: bool = True,
    parhelion_home: Path | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Update pheromone weights from objective ``monitor.follow()`` outcomes, refutations, or adoptions.

    Outcomes: ``win`` | ``next_best`` | ``adopted`` | ``not_adopted`` | ``expired`` | ``refuted``.
    """
    s = _memory_settings()
    promote_min = int(s.get("promote_min_problems") or 2)
    cold_limit = int(s.get("cold_delivery_limit") or 3)
    ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
    out_norm = str(outcome or "").strip().lower()

    results: list[dict[str, Any]] = []
    promoted: list[dict[str, Any]] = []
    derived_dead_ends: list[dict[str, Any]] = []

    for cid in dict.fromkeys(str(x).strip() for x in (crystal_ids or []) if str(x).strip()):
        if out_norm == "refuted":
            refuted_by = exp_ref or sha or agent_id or "empirical_refutation"
            target, derived = refute_crystal(
                ws,
                cid,
                refuted_by=refuted_by,
                reason=reason or f"Refuted on {problem} by {refuted_by}",
                origin=CrystalOrigin(
                    problem=problem,
                    agent_id=agent_id,
                    sha=sha,
                    source_refs=[refuted_by] if refuted_by else [],
                ),
                auto_derive_dead_end=True,
                now=now,
            )
            if target is not None:
                results.append({
                    "crystal_id": target.crystal_id,
                    "status": target.temporal.status,
                    "pheromone_weight": target.pheromone_weight,
                })
            if derived is not None:
                derived_dead_ends.append(derived.to_dict())
            continue

        def _mut(c: ThoughtCrystal) -> None:
            if out_norm in ("win", "next_best"):
                c.utility_stats.objective_wins += 1
                c.utility_stats.adoptions += 1
                c.utility_stats.cold_pool = False
                c.utility_stats.last_reinforced_at = ts
                if problem and problem not in c.utility_stats.win_problems:
                    c.utility_stats.win_problems.append(problem)
                commit = sha.strip()
                records = c.utility_stats.win_records
                record = next((r for r in records if r.get("problem") == problem
                               and str(r.get("sha") or "").lower() == commit.lower()), None)
                if record is None:
                    record = {"problem": problem, "sha": commit}
                    records.append(record)
                observed = _observed_speedup(speedup)
                record.update(speedup=observed if observed is not None else record.get("speedup"),
                              exp_ref=exp_ref or record.get("exp_ref", ""), ts=ts)
                c.pheromone_weight = recompute_pheromone(c)
            elif out_norm == "adopted":
                c.utility_stats.adoptions += 1
                c.utility_stats.cold_pool = False
                c.utility_stats.last_reinforced_at = ts
                c.pheromone_weight = recompute_pheromone(c)
            elif out_norm in ("not_adopted", "expired", "declined"):
                if (
                    c.utility_stats.deliveries >= cold_limit
                    and c.utility_stats.adoptions == 0
                    and c.utility_stats.objective_wins == 0
                    and c.kind != "dead_end_boundary"
                ):
                    c.utility_stats.cold_pool = True
                c.pheromone_weight = round(max(0.05, recompute_pheromone(c) * 0.92), 4)

        updated = update_crystal(ws, cid, _mut, now=now)
        if updated is None:
            continue
        results.append({
            "crystal_id": updated.crystal_id,
            "pheromone_weight": updated.pheromone_weight,
            "objective_wins": updated.utility_stats.objective_wins,
            "win_problems": list(updated.utility_stats.win_problems),
            "cold_pool": updated.utility_stats.cold_pool,
        })

        # Auto-promote to 5-Pillar KB when objective speedup is proven across >= promote_min_problems
        distinct_problems = {
            p.strip().lower() for p in updated.utility_stats.win_problems if str(p).strip()
        }
        if (
            auto_promote
            and out_norm in ("win", "next_best")
            and not updated.utility_stats.promoted_kb_id
            and len(distinct_problems) >= promote_min
        ):
            try:
                promo = promote_to_kb(
                    ws,
                    updated,
                    parhelion_home=parhelion_home,
                    now=now,
                )
                promoted.append({"crystal_id": updated.crystal_id, **promo})
            except Exception as exc:
                promoted.append({"crystal_id": updated.crystal_id, "ok": False, "error": str(exc)})

    return {
        "ok": True,
        "outcome": out_norm,
        "updated": results,
        "promoted": promoted,
        "derived_dead_ends": derived_dead_ends,
    }


def apply_time_decay(
    ws: Path | str,
    *,
    now: datetime.datetime | None = None,
    decay_lambda: float | None = None,
) -> dict[str, Any]:
    """Apply exponential half-life decay e^(-lambda * delta_hr) across active crystals."""
    s = _memory_settings()
    lam = float(decay_lambda if decay_lambda is not None else s.get("pheromone_decay_lambda") or 0.03)
    decayed_count = 0
    ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
    with locked(ws) as base:
        path = base / "crystals.jsonl"
        items = _read_all_unlocked(path)
        for c in items:
            if not c.is_active:
                continue
            new_val = decayed_pheromone_value(c, now=now, decay_lambda=lam)
            if abs(new_val - c.pheromone_weight) >= 1e-4:
                c.pheromone_weight = new_val
                c.utility_stats.last_decayed_at = ts
                decayed_count += 1
        if decayed_count:
            _persist(ws, path, items)
    return {"ok": True, "decayed": decayed_count, "total": len(items), "decay_lambda": lam}


__all__ = [
    "apply_time_decay",
    "decayed_pheromone_value",
    "on_delivery",
    "on_outcome",
    "promote_to_kb",
    "recompute_pheromone",
]
