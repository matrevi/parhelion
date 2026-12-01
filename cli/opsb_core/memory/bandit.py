"""Beta-smoothed UCB routing from resolved WhisperCard and orthogonal seed deliveries."""
from __future__ import annotations

import json
import math
from pathlib import Path

from . import graph_store
from .schema import ThoughtCrystal


def _names(raw: str) -> set[str]:
    return {str(value).strip().lower() for value in json.loads(raw) if value}


def summarize_bandit_arms(ws: Path | str) -> list[dict]:
    """Count each resolved delivery once per distinct arm. Pending cards are censored."""
    counts: dict[tuple[str, str, str], list[int]] = {}
    with graph_store.reader(ws) as db:
        if not graph_store.table_exists(db, "whisper_deliveries"):
            return []
        rows = db.execute("""
            SELECT worker_model, source_models_json, exec_shifts_json, outcome FROM whisper_deliveries
            WHERE outcome IN ('next_best', 'not_adopted')
        """)
        for row in rows:
            worker = row["worker_model"].strip().lower()
            arms = [("model_pair", source, worker) for source in _names(row["source_models_json"]) if worker]
            arms += [("exec_unit_shift", shift, "") for shift in _names(row["exec_shifts_json"])]
            for key in arms:
                count = counts.setdefault(key, [0, 0])
                count[0] += 1
                count[1] += row["outcome"] == "next_best"

    totals: dict[str, int] = {}
    for (arm_type, _, _), (trials, _) in counts.items():
        totals[arm_type] = totals.get(arm_type, 0) + trials
    out = []
    for (arm_type, source, target), (trials, wins) in counts.items():
        mean = (wins + 1) / (trials + 2)
        exploration = math.sqrt(2 * math.log1p(totals[arm_type]) / trials)
        out.append({
            "arm_type": arm_type,
            **({"source_model_family": source, "target_model_family": target}
               if arm_type == "model_pair" else {"exec_unit_shift": source}),
            "trials": trials, "wins": wins, "posterior_mean": round(mean, 4),
            "ucb": round(min(1.0, mean + 0.15 * exploration), 4),
        })
    return sorted(out, key=lambda arm: (-arm["ucb"], -arm["trials"], str(arm)))


def routing_bonuses(arms: list[dict]) -> dict[tuple[str, ...], float]:
    return {
        (arm["source_model_family"], arm["target_model_family"])
        if arm["arm_type"] == "model_pair" else (arm["exec_unit_shift"],): arm["ucb"]
        for arm in arms
    }


def score_bonus(
    values: dict[tuple[str, ...], float], crystal: ThoughtCrystal, *, worker_model: str, stuck_class: str,
) -> float:
    keys = [(crystal.origin.model_family, worker_model.strip().lower()), (crystal.signature.exec_unit_shift,)]
    scores = [values[k] for k in keys if k in values]
    if not scores:
        return 0.0
    ceiling = 0.20 if stuck_class in ("plateau", "scale_mismatch") else 0.15
    return round(ceiling * sum(scores) / len(scores), 4)


def bandit_bonus(ws: Path | str, crystal: ThoughtCrystal, *, worker_model: str = "", stuck_class: str = "") -> float:
    return score_bonus(routing_bonuses(summarize_bandit_arms(ws)), crystal,
                       worker_model=worker_model, stuck_class=stuck_class)
