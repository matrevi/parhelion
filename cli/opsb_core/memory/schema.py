"""Schema, dataclasses, validation, and strict token/byte budgeting for CTMM ThoughtCrystals."""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Any

from .. import config as _cfg

BYTES_PER_TOKEN = 3.6
CRYSTAL_MAX_TOKENS = 180
CRYSTAL_MAX_BYTES = int(CRYSTAL_MAX_TOKENS * BYTES_PER_TOKEN)  # 648 bytes for narrative body
WHISPER_MAX_TOKENS = 450
WHISPER_MAX_BYTES = 1620

CRYSTAL_KINDS: tuple[str, ...] = (
    "pivot",
    "analog_template",
    "near_miss",
    "micro_cliff",
    "dead_end_boundary",
)

TEMPORAL_STATUSES: tuple[str, ...] = ("active", "refuted", "superseded")

EVIDENCE_TIERS: tuple[str, ...] = (
    "online_receipt",
    "final_msprof",
    "probe",
    "hypothesis",
)

EVIDENCE_TIER_ALIASES: dict[str, str] = {
    "online_receipt": "online_receipt",
    "online": "online_receipt",
    "receipt": "online_receipt",
    "final_msprof": "final_msprof",
    "paired": "final_msprof",
    "final": "final_msprof",
    "msprof": "final_msprof",
    "probe": "probe",
    "local_probe": "probe",
    "local": "probe",
    "standard": "probe",
    "hypothesis": "hypothesis",
    "inferred": "hypothesis",
    "unverified": "hypothesis",
}

EVIDENCE_WEIGHTS: dict[str, float] = {
    "online_receipt": 1.00,
    "final_msprof": 0.85,
    "probe": 0.55,
    "hypothesis": 0.30,
}

EVIDENCE_RANK: dict[str, int] = {
    "hypothesis": 0,
    "probe": 1,
    "final_msprof": 2,
    "online_receipt": 3,
}


def utc_iso() -> str:
    return _cfg.utc_now().isoformat(timespec="seconds")


def estimate_tokens(text: str) -> int:
    raw = str(text or "")
    if not raw:
        return 0
    return int(math.ceil(len(raw.encode("utf-8")) / BYTES_PER_TOKEN))


def clip_utf8(text: str, max_bytes: int) -> str:
    """Clip text to at most ``max_bytes`` UTF-8 bytes without splitting multi-byte characters."""
    clean = " ".join(str(text or "").split())
    if max_bytes <= 0:
        return ""
    encoded = clean.encode("utf-8")
    if len(encoded) <= max_bytes:
        return clean
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", "ignore")
    suffix = "…"
    suffix_bytes = len(suffix.encode("utf-8"))
    cut = encoded[: max(0, max_bytes - suffix_bytes)].decode("utf-8", "ignore").rstrip()
    return f"{cut}{suffix}" if cut else encoded[:max_bytes].decode("utf-8", "ignore")


def normalize_kind(kind: Any) -> str:
    val = str(kind or "").strip().lower().replace("-", "_")
    if val in CRYSTAL_KINDS:
        return val
    aliases = {
        "dead_end": "dead_end_boundary",
        "deadend": "dead_end_boundary",
        "anti_pattern": "dead_end_boundary",
        "template": "analog_template",
        "analog": "analog_template",
        "cliff": "micro_cliff",
        "hardware_law": "micro_cliff",
        "nearmiss": "near_miss",
    }
    return aliases.get(val, "pivot")


def normalize_evidence_tier(tier: Any) -> str:
    val = str(tier or "").strip().lower().replace("-", "_")
    return EVIDENCE_TIER_ALIASES.get(val, "hypothesis")


def normalize_status(status: Any) -> str:
    val = str(status or "").strip().lower()
    return val if val in TEMPORAL_STATUSES else "active"


def _dedup_strs(values: Any, *, lower: bool = False, upper: bool = False) -> tuple[str, ...]:
    if not values:
        return ()
    items = [values] if isinstance(values, str) else list(values)
    out: list[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if lower:
            s = s.lower()
        elif upper:
            s = s.upper()
        if s and s not in out:
            out.append(s)
    return tuple(out)


@dataclass(frozen=True)
class BottleneckSignature:
    """7-dimensional hardware bottleneck fingerprint for cross-problem structural routing."""

    bottlenecks: tuple[str, ...] = ()
    exec_unit_shift: str = ""
    regimes: tuple[str, ...] = ()
    dtypes: tuple[str, ...] = ()
    tbest_tier: str = ""
    error_class: str = ""
    memory_pattern: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "bottlenecks": list(self.bottlenecks),
            "exec_unit_shift": self.exec_unit_shift,
            "regimes": list(self.regimes),
            "dtypes": list(self.dtypes),
            "tbest_tier": self.tbest_tier,
            "error_class": self.error_class,
            "memory_pattern": self.memory_pattern,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "BottleneckSignature":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            bottlenecks=_dedup_strs(data.get("bottlenecks"), lower=True),
            exec_unit_shift=str(data.get("exec_unit_shift") or "").strip().lower(),
            regimes=_dedup_strs(data.get("regimes"), upper=True),
            dtypes=_dedup_strs(data.get("dtypes"), lower=True),
            tbest_tier=str(data.get("tbest_tier") or "").strip().lower(),
            error_class=str(data.get("error_class") or "").strip().lower(),
            memory_pattern=str(data.get("memory_pattern") or "").strip().lower(),
        )

    def compact_label(self) -> str:
        bits: list[str] = []
        if self.bottlenecks:
            bits.append(self.bottlenecks[0])
        if self.tbest_tier:
            bits.append(self.tbest_tier)
        if self.exec_unit_shift:
            bits.append(self.exec_unit_shift)
        elif self.dtypes:
            bits.append(self.dtypes[0])
        if self.error_class and len(bits) < 3:
            bits.append(self.error_class)
        return "/".join(bits[:3]) or "general"


@dataclass
class CrystalOrigin:
    problem: str = ""
    agent_id: str = ""
    model_family: str = ""
    sha: str = ""
    source_refs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "problem": self.problem,
            "agent_id": self.agent_id,
            "model_family": self.model_family,
            "sha": self.sha,
            "source_refs": list(self.source_refs),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "CrystalOrigin":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            problem=str(data.get("problem") or "").strip(),
            agent_id=str(data.get("agent_id") or "").strip(),
            model_family=str(data.get("model_family") or "").strip().lower(),
            sha=str(data.get("sha") or "").strip(),
            source_refs=list(_dedup_strs(data.get("source_refs"))),
        )


@dataclass
class CrystalEvidence:
    tier: str = "hypothesis"
    metric: str = ""
    verified: bool = False
    verify_note: str = ""

    def __post_init__(self) -> None:
        self.tier = normalize_evidence_tier(self.tier)
        self.metric = str(self.metric or "").strip()
        self.verified = bool(self.verified)
        self.verify_note = str(self.verify_note or "").strip()

    @property
    def weight(self) -> float:
        return EVIDENCE_WEIGHTS.get(self.tier, 0.30)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "metric": self.metric,
            "verified": self.verified,
            "verify_note": self.verify_note,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "CrystalEvidence":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        raw_tier = data.get("tier") or data.get("class") or "hypothesis"
        return cls(
            tier=normalize_evidence_tier(raw_tier),
            metric=str(data.get("metric") or "").strip(),
            verified=bool(data.get("verified", False)),
            verify_note=str(data.get("verify_note") or "").strip(),
        )


@dataclass
class CrystalTemporal:
    status: str = "active"
    created_at: str = field(default_factory=utc_iso)
    updated_at: str = field(default_factory=utc_iso)
    valid_until: str | None = None
    superseded_by: str | None = None
    refuted_by: str | None = None
    refutation_reason: str = ""

    def __post_init__(self) -> None:
        self.status = normalize_status(self.status)
        if not self.created_at:
            self.created_at = utc_iso()
        if not self.updated_at:
            self.updated_at = self.created_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "valid_until": self.valid_until,
            "superseded_by": self.superseded_by,
            "refuted_by": self.refuted_by,
            "refutation_reason": self.refutation_reason,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "CrystalTemporal":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        now = utc_iso()
        created = str(data.get("created_at") or now)
        return cls(
            status=normalize_status(data.get("status")),
            created_at=created,
            updated_at=str(data.get("updated_at") or created),
            valid_until=str(data["valid_until"]) if data.get("valid_until") else None,
            superseded_by=str(data["superseded_by"]) if data.get("superseded_by") else None,
            refuted_by=str(data["refuted_by"]) if data.get("refuted_by") else None,
            refutation_reason=str(data.get("refutation_reason") or "").strip(),
        )


@dataclass
class UtilityStats:
    deliveries: int = 0
    adoptions: int = 0
    objective_wins: int = 0
    refutations: int = 0
    win_problems: list[str] = field(default_factory=list)
    last_reinforced_at: str = ""
    cold_pool: bool = False
    promoted_kb_id: str = ""
    last_decayed_at: str = ""
    win_records: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "deliveries": int(self.deliveries),
            "adoptions": int(self.adoptions),
            "objective_wins": int(self.objective_wins),
            "refutations": int(self.refutations),
            "win_problems": list(self.win_problems),
            "win_records": [dict(record) for record in self.win_records],
            "last_reinforced_at": self.last_reinforced_at,
            "cold_pool": bool(self.cold_pool),
            "promoted_kb_id": self.promoted_kb_id,
            **({"last_decayed_at": self.last_decayed_at} if self.last_decayed_at else {}),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "UtilityStats":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            deliveries=max(0, int(data.get("deliveries") or 0)),
            adoptions=max(0, int(data.get("adoptions") or 0)),
            objective_wins=max(0, int(data.get("objective_wins") or 0)),
            refutations=max(0, int(data.get("refutations") or 0)),
            win_problems=list(_dedup_strs(data.get("win_problems"))),
            win_records=[dict(r) for r in data.get("win_records") or [] if isinstance(r, dict)],
            last_reinforced_at=str(data.get("last_reinforced_at") or "").strip(),
            cold_pool=bool(data.get("cold_pool", False)),
            promoted_kb_id=str(data.get("promoted_kb_id") or "").strip(),
            last_decayed_at=str(data.get("last_decayed_at") or ""),
        )


@dataclass
class ThoughtCrystal:
    """Atomic, bi-temporal, cross-problem cognitive crystal (<= 180 tokens narrative cap)."""

    crystal_id: str
    kind: str
    thought_template: str
    title: str = ""
    origin: CrystalOrigin = field(default_factory=CrystalOrigin)
    signature: BottleneckSignature = field(default_factory=BottleneckSignature)
    trigger_condition: str = ""
    boundary_and_pitfall: str = ""
    evidence: CrystalEvidence = field(default_factory=CrystalEvidence)
    temporal: CrystalTemporal = field(default_factory=CrystalTemporal)
    links: list[str] = field(default_factory=list)
    pheromone_weight: float = 0.60
    utility_stats: UtilityStats = field(default_factory=UtilityStats)
    tags: list[str] = field(default_factory=list)
    content_hash: str = ""
    relations: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.kind = normalize_kind(self.kind)
        self.origin = CrystalOrigin.from_dict(self.origin)
        self.signature = BottleneckSignature.from_dict(self.signature)
        self.evidence = CrystalEvidence.from_dict(self.evidence)
        self.temporal = CrystalTemporal.from_dict(self.temporal)
        self.utility_stats = UtilityStats.from_dict(self.utility_stats)
        self.links = list(_dedup_strs(self.links))
        self.relations = {
            kind: list(_dedup_strs(ids)) for kind, ids in self.relations.items()
            if kind in ("specializes", "refutes", "derived_from", "co_adopted")
            and isinstance(ids, (str, list, tuple))
        }
        self.tags = list(_dedup_strs(self.tags, lower=True))
        self.title = " ".join(str(self.title or "").split())
        self.thought_template = " ".join(str(self.thought_template or "").split())
        self.trigger_condition = " ".join(str(self.trigger_condition or "").split())
        self.boundary_and_pitfall = " ".join(str(self.boundary_and_pitfall or "").split())
        if not self.title:
            self.title = clip_utf8(self.thought_template, 96)
        self.pheromone_weight = round(max(0.05, min(1.0, float(self.pheromone_weight))), 4)
        if not self.content_hash:
            self.content_hash = self.compute_content_hash()

    def narrative_text(self) -> str:
        return " | ".join(
            part for part in (self.title, self.thought_template, self.trigger_condition, self.boundary_and_pitfall)
            if part
        )

    def est_tokens(self) -> int:
        return estimate_tokens(self.narrative_text())

    def compute_content_hash(self) -> str:
        raw = "|".join([
            self.kind,
            self.origin.problem.lower(),
            self.thought_template.lower(),
            self.boundary_and_pitfall.lower(),
        ])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def enforce_token_cap(self, max_tokens: int = CRYSTAL_MAX_TOKENS) -> "ThoughtCrystal":
        """Enforce the strict <= 180-token narrative cap while preserving all three semantic slots."""
        max_bytes = max(144, int(max_tokens * BYTES_PER_TOKEN))
        if len(self.narrative_text().encode("utf-8")) <= max_bytes:
            return self
        # Allocate proportional budgets: title 14%, template 44%, trigger 20%, boundary 22% (minus separators)
        sep_overhead = 12
        avail = max(120, max_bytes - sep_overhead)
        budgets = {
            "title": max(48, int(avail * 0.14)),
            "thought_template": max(120, int(avail * 0.44)),
            "trigger_condition": max(64, int(avail * 0.20)),
            "boundary_and_pitfall": max(64, int(avail * 0.22)),
        }
        self.title = clip_utf8(self.title, budgets["title"])
        self.thought_template = clip_utf8(self.thought_template, budgets["thought_template"])
        self.trigger_condition = clip_utf8(self.trigger_condition, budgets["trigger_condition"])
        self.boundary_and_pitfall = clip_utf8(self.boundary_and_pitfall, budgets["boundary_and_pitfall"])
        # Final pass if rounding pushed slightly over max_bytes
        while len(self.narrative_text().encode("utf-8")) > max_bytes:
            excess = len(self.narrative_text().encode("utf-8")) - max_bytes
            fields = ["thought_template", "boundary_and_pitfall", "trigger_condition", "title"]
            longest = max(fields, key=lambda name: len(getattr(self, name).encode("utf-8")))
            cur_val = getattr(self, longest)
            cur_len = len(cur_val.encode("utf-8"))
            if cur_len <= 24:
                break
            setattr(self, longest, clip_utf8(cur_val, max(24, cur_len - excess - 4)))
        self.content_hash = self.compute_content_hash()
        return self

    @property
    def is_active(self) -> bool:
        return self.temporal.status == "active"

    def to_dict(self) -> dict[str, Any]:
        return {
            "crystal_id": self.crystal_id,
            "kind": self.kind,
            "title": self.title,
            "origin": self.origin.to_dict(),
            "signature": self.signature.to_dict(),
            "thought_template": self.thought_template,
            "trigger_condition": self.trigger_condition,
            "boundary_and_pitfall": self.boundary_and_pitfall,
            "evidence": self.evidence.to_dict(),
            "temporal": self.temporal.to_dict(),
            "links": list(self.links),
            "pheromone_weight": round(float(self.pheromone_weight), 4),
            "utility_stats": self.utility_stats.to_dict(),
            "tags": list(self.tags),
            "content_hash": self.content_hash,
            **({"relations": self.relations} if self.relations else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ThoughtCrystal":
        pheromone_raw = data.get("pheromone_weight")
        if pheromone_raw is None and isinstance(data.get("pheromone"), dict):
            pheromone_raw = data["pheromone"].get("score", 0.60)
        util_raw = data.get("utility_stats")
        if util_raw is None and isinstance(data.get("pheromone"), dict):
            util_raw = data["pheromone"]
        return cls(
            crystal_id=str(data.get("crystal_id") or "").strip(),
            kind=str(data.get("kind") or "pivot"),
            title=str(data.get("title") or "").strip(),
            origin=CrystalOrigin.from_dict(data.get("origin")),
            signature=BottleneckSignature.from_dict(data.get("signature")),
            thought_template=str(data.get("thought_template") or "").strip(),
            trigger_condition=str(data.get("trigger_condition") or "").strip(),
            boundary_and_pitfall=str(data.get("boundary_and_pitfall") or "").strip(),
            evidence=CrystalEvidence.from_dict(data.get("evidence")),
            temporal=CrystalTemporal.from_dict(data.get("temporal")),
            links=list(_dedup_strs(data.get("links"))),
            pheromone_weight=float(pheromone_raw if pheromone_raw is not None else 0.60),
            utility_stats=UtilityStats.from_dict(util_raw),
            tags=list(_dedup_strs(data.get("tags"), lower=True)),
            content_hash=str(data.get("content_hash") or "").strip(),
            relations=data["relations"] if isinstance(data.get("relations"), dict) else {},
        )
