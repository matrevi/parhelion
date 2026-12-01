"""Shared memory views and mutations for the CLI and daemon HTTP API."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from . import crystals, graph_store, stigmergy
from .bandit import summarize_bandit_arms
from .schema import CrystalTemporal, ThoughtCrystal, UtilityStats


def build_memory_overview(ws: Path | str, *, limit: int = 30) -> dict:
    """Read SQLite and the JSONL mirror without initializing or migrating a workspace."""
    limit = min(500, max(0, int(limit)))
    items = crystals.load_crystals(ws)
    edges = []
    recent = []
    total = tokens = adoptions = wins = 0
    with graph_store.reader(ws) as db:
        if graph_store.table_exists(db, "thought_crystals") and db.execute(
            "SELECT 1 FROM thought_crystals LIMIT 1"
        ).fetchone() is not None:
            edges = [dict(row) for row in db.execute(
                "SELECT * FROM crystal_edges ORDER BY valid_at DESC, edge_id DESC LIMIT ?", (limit,)
            )]
            active_edges, edge_count = db.execute(
                "SELECT count(*) - count(invalid_at), count(*) FROM crystal_edges"
            ).fetchone()
        else:
            fields = ("src_id", "dst_id", "edge_type", "weight", "valid_at", "invalid_at", "evidence_ref", "note")
            legacy = sorted(graph_store.crystal_edges(items), key=lambda edge: edge[4], reverse=True)
            edge_count = len(legacy)
            active_edges = sum(edge[5] is None for edge in legacy)
            edges = [dict(zip(fields, edge)) for edge in legacy[:limit]]
        if graph_store.table_exists(db, "whisper_deliveries"):
            total, tokens, adoptions, wins = db.execute("""
                SELECT count(*), coalesce(sum(tokens_est), 0),
                count(CASE WHEN outcome IN ('adopted', 'next_best', 'win') THEN 1 END),
                count(CASE WHEN outcome IN ('next_best', 'win') THEN 1 END)
                FROM whisper_deliveries
            """).fetchone()
            for row in db.execute(
                """SELECT * FROM whisper_deliveries
                ORDER BY delivered_at DESC, rowid DESC LIMIT ?""", (limit,)
            ):
                delivery = dict(row)
                for key in ("crystal_ids", "source_models", "exec_shifts"):
                    delivery[key] = json.loads(delivery.pop(f"{key}_json"))
                recent.append(delivery)

    statuses = dict(Counter(c.temporal.status for c in items))
    return {
        "summary": {
            "total_crystals": len(items), "active_crystals": statuses.get("active", 0),
            "cold_crystals": sum(c.utility_stats.cold_pool for c in items),
            "by_status": statuses, "by_kind": dict(Counter(c.kind for c in items)),
            "total_edges": edge_count, "active_edges": active_edges, "total_whispers": total,
        },
        "roi": {
            "avg_whisper_tokens": round(tokens / total, 2) if total else 0,
            "total_whisper_tokens": tokens,
            "adoption_rate": round(adoptions / total, 4) if total else 0,
            "objective_win_rate": round(wins / total, 4) if total else 0,
            "tokens_per_objective_win": round(tokens / wins, 2) if wins else None,
            "top_bandit_arms": summarize_bandit_arms(ws)[:limit],
        },
        "crystals": [c.to_dict() for c in sorted(
            items, key=lambda c: (c.temporal.updated_at, c.crystal_id), reverse=True,
        )[:limit]],
        "edges": edges,
        "recent_whispers": recent,
    }


def add_crystal(ws: Path | str, body: dict) -> dict:
    data = body.get("crystal", body)
    template = data.get("thought_template") if isinstance(data, dict) else None
    if not isinstance(template, str) or not template.strip():
        raise ValueError("thought_template is required")
    crystal = ThoughtCrystal.from_dict(data)
    # Identifiers, lifecycles and routing statistics are owned by the store.
    crystal.crystal_id = ""
    crystal.temporal = CrystalTemporal()
    crystal.utility_stats = UtilityStats()
    crystal.links.clear()
    crystal.relations.clear()
    crystal.content_hash = crystal.compute_content_hash()
    action, stored = crystals.consolidate_crystal(ws, crystal)
    return {"ok": True, "action": action, "crystal": stored.to_dict()}


def refute(ws: Path | str, crystal_id: str, body: dict) -> dict | None:
    evidence = str(body.get("refuted_by") or "").strip()
    if not evidence:
        raise ValueError("refuted_by is required")
    target, derived = crystals.refute_crystal(
        ws, crystal_id, refuted_by=evidence, reason=str(body.get("reason") or ""),
    )
    if target is None:
        return None
    return {"ok": True, "crystal": target.to_dict(), "derived": derived.to_dict() if derived else None}


def decay(ws: Path | str) -> dict:
    return stigmergy.apply_time_decay(ws)
