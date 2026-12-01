"""Atomic locked JSONL store for ThoughtCrystals with Mem0 consolidation & Graphiti bi-temporal refutation."""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from .. import config as _cfg
from ..drivers.base import resolve_workspace_state_dir
from ..ledger.auto import guard
from .schema import (
    BYTES_PER_TOKEN,
    CRYSTAL_MAX_TOKENS,
    EVIDENCE_RANK,
    BottleneckSignature,
    CrystalEvidence,
    CrystalOrigin,
    CrystalTemporal,
    ThoughtCrystal,
    clip_utf8,
)
from .signature import signature_similarity

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", re.I)


def memory_root(ws: Path | str) -> Path:
    return resolve_workspace_state_dir(ws) / "memory"


def crystals_path(ws: Path | str) -> Path:
    return memory_root(ws) / "crystals.jsonl"


@contextlib.contextmanager
def locked(ws: Path | str) -> Iterator[Path]:
    base = memory_root(ws)
    base.mkdir(parents=True, exist_ok=True)
    with (base / ".lock").open("a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield base
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read_all_unlocked(path: Path) -> list[ThoughtCrystal]:
    if not path.is_file():
        return []
    by_id: dict[str, ThoughtCrystal] = {}
    order: list[str] = []
    for row in _cfg.read_jsonl(path):
        if not isinstance(row, dict) or not row.get("crystal_id"):
            continue
        try:
            crystal = ThoughtCrystal.from_dict(row)
        except Exception:
            continue
        cid = crystal.crystal_id
        if cid not in by_id:
            order.append(cid)
        by_id[cid] = crystal
    return [by_id[cid] for cid in order]


def _write_all_unlocked(path: Path, crystals: list[ThoughtCrystal]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    lines = [json.dumps(c.to_dict(), ensure_ascii=False, separators=(",", ":")) for c in crystals]
    tmp.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
    os.replace(tmp, path)


def _persist(ws: Path | str, path: Path, items: list[ThoughtCrystal]) -> None:
    _write_all_unlocked(path, items)
    from . import graph_store
    guard(graph_store.mirror_crystals, ws, items)


def _shingles(text: str, k: int = 3) -> set[str]:
    toks = [t.lower() for t in _TOKEN_RE.findall(str(text or "")) if len(t) >= 2]
    if len(toks) < k:
        return set(toks)
    return {" ".join(toks[i : i + k]) for i in range(len(toks) - k + 1)}


def text_similarity(a: str, b: str) -> float:
    sa, sb = _shingles(a, k=2), _shingles(b, k=2)
    if not sa or not sb:
        return 0.0
    union = sa | sb
    return len(sa & sb) / len(union) if union else 0.0


def next_crystal_id(existing: list[ThoughtCrystal], *, now: datetime.datetime | None = None) -> str:
    cur = now or _cfg.utc_now()
    day = cur.strftime("%Y%m%d")
    prefix = f"TC-{day}-"
    used = {c.crystal_id for c in existing}
    seq = 1
    for c in existing:
        if c.crystal_id.startswith(prefix):
            tail = c.crystal_id[len(prefix) :]
            if tail.isdigit():
                seq = max(seq, int(tail) + 1)
    cid = f"{prefix}{seq:03d}"
    while cid in used:
        seq += 1
        cid = f"{prefix}{seq:03d}"
    return cid


def _verify_crystal_evidence(ws: Path | str, crystal: ThoughtCrystal) -> ThoughtCrystal:
    """Guard against hallucinated SHAs or unbacked online_receipt claims (reuses Triad KB gate)."""
    sha = crystal.origin.sha.strip()
    problem = crystal.origin.problem.strip()
    if not sha or not problem:
        if crystal.evidence.tier == "online_receipt":
            crystal.evidence.tier = "hypothesis"
            crystal.evidence.verified = False
            crystal.evidence.verify_note = "downgraded: missing problem or sha for online_receipt"
        return crystal
    try:
        from ..knowledge.evolution import verify_workspace_evidence
        ev_cls = "online_receipt" if crystal.evidence.tier == "online_receipt" else ""
        ok, note = verify_workspace_evidence(ws, problem, sha, evidence_class=ev_cls)
    except Exception as exc:
        ok, note = False, f"verify error: {exc}"
    crystal.evidence.verified = bool(ok)
    crystal.evidence.verify_note = note
    if not ok and crystal.evidence.tier in ("online_receipt", "final_msprof"):
        crystal.evidence.tier = "hypothesis"
        crystal.evidence.verify_note = f"downgraded: {note}"
    return crystal


def load_crystals(
    ws: Path | str,
    *,
    status: str | None = None,
    kind: str | None = None,
    problem: str | None = None,
    include_cold: bool = True,
) -> list[ThoughtCrystal]:
    items = _read_all_unlocked(crystals_path(ws))
    out: list[ThoughtCrystal] = []
    for c in items:
        if status and c.temporal.status != status:
            continue
        if kind and c.kind != kind:
            continue
        if problem and c.origin.problem.lower() != problem.strip().lower():
            continue
        if not include_cold and c.utility_stats.cold_pool:
            continue
        out.append(c)
    return out


def get_crystal(ws: Path | str, crystal_id: str) -> ThoughtCrystal | None:
    target = str(crystal_id or "").strip().lower()
    if not target:
        return None
    for c in _read_all_unlocked(crystals_path(ws)):
        if c.crystal_id.lower() == target:
            return c
    return None


def save_crystal(
    ws: Path | str,
    crystal: ThoughtCrystal,
    *,
    verify_evidence: bool = True,
    max_tokens: int = CRYSTAL_MAX_TOKENS,
    now: datetime.datetime | None = None,
) -> ThoughtCrystal:
    """Save or overwrite a single ThoughtCrystal atomically under lock."""
    with locked(ws) as base:
        path = base / "crystals.jsonl"
        items = _read_all_unlocked(path)
        if not crystal.crystal_id:
            crystal.crystal_id = next_crystal_id(items, now=now)
        crystal.enforce_token_cap(max_tokens=max_tokens)
        if verify_evidence:
            _verify_crystal_evidence(ws, crystal)
        ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
        crystal.temporal.updated_at = ts
        replaced = False
        for i, cur in enumerate(items):
            if cur.crystal_id == crystal.crystal_id:
                items[i] = crystal
                replaced = True
                break
        if not replaced:
            items.append(crystal)
        _persist(ws, path, items)
        return crystal


def _auto_link(new_crystal: ThoughtCrystal, existing: list[ThoughtCrystal], max_links: int = 3) -> None:
    """Zettelkasten A-MEM dynamic linking: link structurally similar active crystals."""
    scored: list[tuple[float, ThoughtCrystal]] = []
    for other in existing:
        if other.crystal_id == new_crystal.crystal_id or not other.is_active:
            continue
        sim = signature_similarity(new_crystal.signature, other.signature)
        if sim >= 0.35:
            scored.append((sim, other))
    scored.sort(key=lambda pair: (-pair[0], pair[1].crystal_id))
    for _sim, other in scored[:max_links]:
        if other.crystal_id not in new_crystal.links:
            new_crystal.links.append(other.crystal_id)
        if new_crystal.crystal_id not in other.links:
            other.links.append(new_crystal.crystal_id)


def _specialize(candidate: ThoughtCrystal, existing: list[ThoughtCrystal], max_tokens: int) -> None:
    if candidate.kind not in ("micro_cliff", "dead_end_boundary"):
        return
    scored = [(signature_similarity(candidate.signature, c.signature), c) for c in existing
              if c.is_active and c.kind == "analog_template"]
    scored.sort(key=lambda item: (-item[0], item[1].crystal_id))
    for similarity, analog in scored[:3]:
        if similarity < 0.45:
            break
        candidate.relations.setdefault("specializes", []).append(analog.crystal_id)
        caveat = f"[Caveat via {candidate.crystal_id}]: " + clip_utf8(
            candidate.boundary_and_pitfall or candidate.thought_template, 85,
        )
        budget = min(max_tokens, CRYSTAL_MAX_TOKENS)
        previous = analog.boundary_and_pitfall
        analog.boundary_and_pitfall = caveat
        analog.enforce_token_cap(budget)
        caveat = analog.boundary_and_pitfall
        analog.boundary_and_pitfall = ""
        remaining = int(budget * BYTES_PER_TOKEN) - len(analog.narrative_text().encode("utf-8")) - 3
        prefix = clip_utf8(previous, remaining - len(caveat.encode("utf-8")) - 1)
        analog.boundary_and_pitfall = " ".join(filter(None, (prefix, caveat)))
        analog.temporal.updated_at = candidate.temporal.updated_at
        analog.content_hash = analog.compute_content_hash()


def _derive_dead_end_crystal(
    refuted: ThoughtCrystal,
    *,
    existing: list[ThoughtCrystal],
    refuted_by: str,
    reason: str,
    origin: CrystalOrigin | None = None,
    now: datetime.datetime | None = None,
) -> ThoughtCrystal:
    ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
    cid = next_crystal_id(existing, now=now)
    src_origin = origin or CrystalOrigin(
        problem=refuted.origin.problem,
        agent_id=refuted.origin.agent_id,
        model_family=refuted.origin.model_family,
        sha=refuted.origin.sha,
        source_refs=[refuted_by] if refuted_by else list(refuted.origin.source_refs),
    )
    if refuted_by and refuted_by not in src_origin.source_refs:
        src_origin.source_refs.append(refuted_by)
    boundary_msg = reason or refuted.boundary_and_pitfall or f"Empirically refuted by {refuted_by}."
    derived = ThoughtCrystal(
        crystal_id=cid,
        kind="dead_end_boundary",
        title=f"Avoid: {refuted.title[:68]}",
        origin=src_origin,
        signature=refuted.signature,
        thought_template=f"Refuted lead ({refuted.crystal_id}): {refuted.thought_template}",
        trigger_condition=refuted.trigger_condition or f"When considering pattern from {refuted.origin.problem}",
        boundary_and_pitfall=f"Empirically refuted ({refuted_by}): {boundary_msg}",
        evidence=CrystalEvidence(
            tier="final_msprof" if "msprof" in reason.lower() or "paired" in reason.lower() else "probe",
            metric=f"refutes {refuted.crystal_id}",
            verified=True,
            verify_note=f"derived from refutation {refuted_by}",
        ),
        temporal=CrystalTemporal(status="active", created_at=ts, updated_at=ts),
        links=[refuted.crystal_id],
        relations={"refutes": [refuted.crystal_id]},
        pheromone_weight=0.78,
        tags=list(dict.fromkeys([*refuted.tags, "refuted-derived", "dead-end"])),
    )
    return derived.enforce_token_cap()


def consolidate_crystal(
    ws: Path | str,
    candidate: ThoughtCrystal,
    *,
    refutes_id: str = "",
    refutation_reason: str = "",
    similarity_threshold: float = 0.72,
    verify_evidence: bool = True,
    max_tokens: int = CRYSTAL_MAX_TOKENS,
    now: datetime.datetime | None = None,
) -> tuple[str, ThoughtCrystal]:
    """Mem0 + Graphiti consolidation: returns ``(action, crystal)`` where action is ADD|UPDATE|REFUTE|NOOP."""
    ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
    candidate.enforce_token_cap(max_tokens=max_tokens)
    if verify_evidence:
        _verify_crystal_evidence(ws, candidate)

    with locked(ws) as base:
        path = base / "crystals.jsonl"
        items = _read_all_unlocked(path)

        # 1. Explicit REFUTE path (bi-temporal invalidation + dead_end_boundary preservation)
        if refutes_id:
            target = next((c for c in items if c.crystal_id.lower() == refutes_id.strip().lower()), None)
            if target is not None:
                target.temporal.status = "refuted"
                target.temporal.valid_until = ts
                target.temporal.updated_at = ts
                target.temporal.refuted_by = candidate.origin.sha or candidate.origin.agent_id or "empirical_refutation"
                target.temporal.refutation_reason = refutation_reason or candidate.boundary_and_pitfall
                target.utility_stats.refutations += 1
                target.pheromone_weight = round(max(0.05, target.pheromone_weight * 0.35), 4)
                if not candidate.crystal_id:
                    candidate.crystal_id = next_crystal_id(items, now=now)
                candidate.kind = "dead_end_boundary"
                if target.crystal_id not in candidate.links:
                    candidate.links.append(target.crystal_id)
                candidate.relations["refutes"] = [target.crystal_id]
                candidate.temporal.created_at = candidate.temporal.created_at or ts
                candidate.temporal.updated_at = ts
                _auto_link(candidate, items)
                _specialize(candidate, items, max_tokens)
                items.append(candidate)
                _persist(ws, path, items)
                return "REFUTE", candidate

        # 2. Check existing active crystals for dedup / update
        best_match: ThoughtCrystal | None = None
        best_sim = 0.0
        for cur in items:
            if not cur.is_active:
                continue
            if cur.content_hash == candidate.content_hash:
                best_match, best_sim = cur, 1.0
                break
            if cur.kind != candidate.kind:
                continue
            t_sim = text_similarity(cur.narrative_text(), candidate.narrative_text())
            s_sim = signature_similarity(cur.signature, candidate.signature)
            combined = 0.70 * t_sim + 0.30 * s_sim
            if combined > best_sim:
                best_match, best_sim = cur, combined

        if best_match is not None and best_sim >= similarity_threshold:
            cand_rank = EVIDENCE_RANK.get(candidate.evidence.tier, 0)
            cur_rank = EVIDENCE_RANK.get(best_match.evidence.tier, 0)
            new_refs = [r for r in candidate.origin.source_refs if r not in best_match.origin.source_refs]
            has_better_boundary = (
                len(candidate.boundary_and_pitfall) > len(best_match.boundary_and_pitfall) + 12
            )
            if best_sim >= 0.88 and cand_rank <= cur_rank and not new_refs and not has_better_boundary:
                return "NOOP", best_match
            # UPDATE in place with richer evidence / boundary / merged refs
            if cand_rank > cur_rank:
                best_match.evidence = candidate.evidence
            elif candidate.evidence.metric and not best_match.evidence.metric:
                best_match.evidence.metric = candidate.evidence.metric
            if has_better_boundary:
                best_match.boundary_and_pitfall = candidate.boundary_and_pitfall
            if len(candidate.trigger_condition) > len(best_match.trigger_condition) + 12:
                best_match.trigger_condition = candidate.trigger_condition
            for ref in new_refs:
                best_match.origin.source_refs.append(ref)
            for tag in candidate.tags:
                if tag not in best_match.tags:
                    best_match.tags.append(tag)
            best_match.temporal.updated_at = ts
            best_match.pheromone_weight = round(min(1.0, max(best_match.pheromone_weight, candidate.pheromone_weight) + 0.03), 4)
            best_match.enforce_token_cap(max_tokens=max_tokens)
            _persist(ws, path, items)
            return "UPDATE", best_match

        # 3. ADD new crystal + dynamic Zettelkasten links
        if not candidate.crystal_id:
            candidate.crystal_id = next_crystal_id(items, now=now)
        candidate.temporal.created_at = candidate.temporal.created_at or ts
        candidate.temporal.updated_at = ts
        _auto_link(candidate, items)
        _specialize(candidate, items, max_tokens)
        items.append(candidate)
        _persist(ws, path, items)
        return "ADD", candidate


def refute_crystal(
    ws: Path | str,
    crystal_id: str,
    *,
    refuted_by: str,
    reason: str = "",
    origin: CrystalOrigin | None = None,
    auto_derive_dead_end: bool = True,
    now: datetime.datetime | None = None,
) -> tuple[ThoughtCrystal | None, ThoughtCrystal | None]:
    """Bi-temporally refute a crystal (never physical delete) and optionally derive a dead_end_boundary."""
    ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
    with locked(ws) as base:
        path = base / "crystals.jsonl"
        items = _read_all_unlocked(path)
        target = next((c for c in items if c.crystal_id.lower() == str(crystal_id).strip().lower()), None)
        if target is None:
            return None, None
        refuted_by = str(refuted_by or "empirical_refutation")
        reason = str(reason or "").strip()
        if (target.temporal.status == "refuted" and target.temporal.refuted_by == refuted_by
                and target.temporal.refutation_reason == reason):
            previous = next((c for c in reversed(items)
                             if target.crystal_id in c.relations.get("refutes", [])
                             and c.temporal.created_at == target.temporal.valid_until), None)
            return target, previous if auto_derive_dead_end else None
        target.temporal.status = "refuted"
        target.temporal.valid_until = ts
        target.temporal.updated_at = ts
        target.temporal.refuted_by = refuted_by
        target.temporal.refutation_reason = reason
        target.utility_stats.refutations += 1
        target.pheromone_weight = round(max(0.05, target.pheromone_weight * 0.35), 4)
        derived: ThoughtCrystal | None = None
        if auto_derive_dead_end and target.kind != "dead_end_boundary":
            derived = _derive_dead_end_crystal(
                target, existing=items, refuted_by=target.temporal.refuted_by, reason=reason, origin=origin, now=now
            )
            _auto_link(derived, items)
            items.append(derived)
        _persist(ws, path, items)
        return target, derived


def update_crystal(
    ws: Path | str,
    crystal_id: str,
    mutator: Callable[[ThoughtCrystal], None],
    *,
    now: datetime.datetime | None = None,
) -> ThoughtCrystal | None:
    """Apply an atomic locked mutation to a single crystal."""
    ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
    with locked(ws) as base:
        path = base / "crystals.jsonl"
        items = _read_all_unlocked(path)
        target = next((c for c in items if c.crystal_id.lower() == str(crystal_id).strip().lower()), None)
        if target is None:
            return None
        mutator(target)
        target.temporal.updated_at = ts
        _persist(ws, path, items)
        return target


__all__ = [
    "consolidate_crystal",
    "crystals_path",
    "get_crystal",
    "load_crystals",
    "locked",
    "memory_root",
    "next_crystal_id",
    "refute_crystal",
    "save_crystal",
    "text_similarity",
    "update_crystal",
]
