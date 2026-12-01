"""7-dimensional BottleneckSignature extraction and cross-problem structural similarity scoring."""
from __future__ import annotations

import datetime
import math
import re
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..knowledge.store import (
    _BOTTLENECK_KEYWORDS,
    _infer_bottlenecks_from_text,
    _infer_dtypes_from_text,
    _infer_regimes_from_text,
)
from .schema import BottleneckSignature, ThoughtCrystal

# Extra 910B3 / CANN 9.0.0 micro-architectural bottleneck detectors extending _BOTTLENECK_KEYWORDS.
_EXTRA_BOTTLENECK_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("cube-underutilized", r"\b(cube|mmad|fixpipe|l0a|l0b|l0c|matmul|gemm|contraction|tensor\s*product)\b"),
    ("mix-dispatch-cliff", r"mix[-_ ]?(?:block|kernel|dispatch)|>\s*8\s*(?:mix|block)|<=\s*8\s*(?:mix|block)|__mix__"),
    ("core-count-mismatch", r"availablecorenum|getblocknum|10[- ]?core|32c|40[- ]?aiv|20[- ]?core"),
    ("ub-capacity", r"ub\s*(?:overflow|spill|limit|cap|192kb|184kb)|l1\s*spill"),
)

_EXEC_SHIFT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("pipe_v -> cube_mmad", r"(?:cube|mmad|fixpipe).*(?:pipe_v|vec|fp32|contraction|gemm|matmul)|native[- ]?fp32\s*cube|fused\s*mix\s*cube"),
    ("syncall -> zero_sync", r"zero[- ]?syncall|no\s*syncall|0\s*syncall|halo|z[- ]?slab|resident\s*tree|eliminat\w*\s*syncall"),
    ("tpipe -> zero_tpipe", r"zero[- ]?tpipe|raw\s*mix|bypass\s*tpipe|direct\s*gm"),
    ("scalar -> pipe_v", r"brcb|vgather|zero[- ]?gather|vectoriz\w*\s*scalar|remove\s*scalar|w_merged"),
    ("mte2 -> ub_resident", r"ub[- ]?resident|l1[- ]?resident|in[- ]?ub|keep.*in\s*ub|ping[- ]?pong|ring4"),
    ("mix_gt8 -> mix_le8", r"<=\s*8\s*(?:mix|block)|mix.*8\s*block|dispatch\s*cliff"),
)

_MEMORY_PATTERN_RULES: tuple[tuple[str, str], ...] = (
    ("cube_mmad_pad", r"mmad|l0a|l0b|l0c|fractal|nz|16x16|cube"),
    ("halo_slab", r"halo|z[- ]?slab|neighbor|pbc|cell[- ]?list|spatial"),
    ("gather_scatter", r"gather|scatter|edge|mesh|graph|indirect|coalesc"),
    ("ub_tiled", r"ub|tile|tiling|ping[- ]?pong|double[- ]?buffer|ring4|brcb|w_merged"),
    ("direct_gm", r"direct[- ]?gm|zero[- ]?tpipe|1kb|64b|single[- ]?launch|micro[- ]?entry"),
    ("coalesced_hbm", r"hbm|mte2|mte3|dma|swizzle|bandwidth|stream"),
)

_ERROR_CLASS_RULES: tuple[tuple[str, str], ...] = (
    ("runtime_error", r"runtime\s*error|\bRE\b|__cube__.*re|cann\s*9\.0\.0.*re|watchdog|aclrt"),
    ("ub_overflow", r"ub\s*overflow|out\s*of\s*ub|ub\s*spill|exceed.*192\s*kb"),
    ("icache_bloat", r"icache|i-cache|\.text|elf\s*bloat|cold3|instantiation"),
    ("sync_hang", r"syncall.*hang|deadlock|cross[- ]?core\s*hang|barrier\s*hang"),
    ("precision_drift", r"max_abs_err|precision|fp16\s*acc|dekker|wrong\s*answer|\bWA\b"),
    ("build_loop", r"compile_fail|build_loop|compiler\s*error|undefined\s*reference"),
)

# 7-dim similarity weights (sum = 1.0)
DIM_WEIGHTS: dict[str, float] = {
    "bottlenecks": 0.32,
    "exec_unit_shift": 0.18,
    "tbest_tier": 0.14,
    "regimes": 0.12,
    "memory_pattern": 0.10,
    "dtypes": 0.08,
    "error_class": 0.06,
}


def _jaccard(a: tuple[str, ...] | set[str], b: tuple[str, ...] | set[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 0.0
    union = sa | sb
    return len(sa & sb) / len(union) if union else 0.0


def infer_exec_unit_shift(text: str) -> str:
    low = str(text or "").lower()
    for label, pat in _EXEC_SHIFT_PATTERNS:
        if re.search(pat, low):
            return label
    return ""


def infer_memory_pattern(text: str) -> str:
    low = str(text or "").lower()
    for label, pat in _MEMORY_PATTERN_RULES:
        if re.search(pat, low):
            return label
    return ""


def infer_error_class(text: str) -> str:
    raw = str(text or "")
    for label, pat in _ERROR_CLASS_RULES:
        if re.search(pat, raw, flags=re.IGNORECASE):
            return label
    return ""


def infer_tbest_tier(text: str, explicit_tier: str = "") -> str:
    t = str(explicit_tier or "").strip().lower()
    if t in ("algorithm", "datapath", "tuning"):
        return t
    low = str(text or "").lower()
    if re.search(r"algorithm|scale_mismatch|>\s*50x|cube|mmad|redesign|radix|z[- ]?slab|zero[- ]?sync", low):
        return "algorithm"
    if re.search(r"datapath|mte2|mte3|dma|ping[- ]?pong|ring4|double[- ]?buffer|tiling|coalesc|halo", low):
        return "datapath"
    if re.search(r"tuning|cold[- ]?launch|micro[- ]?cliff|dvfs|10[- ]?core|icache|brcb|bank|dispatch|blockdim", low):
        return "tuning"
    return ""


def infer_dtypes(text: str, tags: list[str] | None = None) -> tuple[str, ...]:
    blob = f"{text} {' '.join(tags or [])}".lower()
    out = list(_infer_dtypes_from_text(text, tags))
    if re.search(r"\bcomplex64\b|\bc64\b|\bfft\b|complex", blob) and "complex64" not in out:
        out.insert(0, "complex64")
    # If text specifically named only one dtype, avoid defaulting to all 3 when explicit cues exist
    explicit: list[str] = []
    for kw, norm in (
        ("complex64", "complex64"), ("complex", "complex64"), ("fft", "complex64"),
        ("float32", "float32"), ("fp32", "float32"), ("f32", "float32"),
        ("float16", "float16"), ("fp16", "float16"), ("f16", "float16"),
        ("bfloat16", "bfloat16"), ("bf16", "bfloat16"),
        ("int8", "int8"), ("i8", "int8"), ("int32", "int32"), ("int64", "int64"),
    ):
        if re.search(rf"\b{kw}\b", blob) and norm not in explicit:
            explicit.append(norm)
    return tuple(explicit if explicit else out)


def extract_signature_from_text(
    text: str,
    *,
    tbest_tier: str = "",
    error_class: str = "",
    exec_unit_shift: str = "",
    memory_pattern: str = "",
    regimes: list[str] | tuple[str, ...] | None = None,
    dtypes: list[str] | tuple[str, ...] | None = None,
    tags: list[str] | None = None,
) -> BottleneckSignature:
    """Deterministic 7-dim BottleneckSignature extraction reusing Parhelion's _BOTTLENECK_KEYWORDS."""
    blob = f"{text} {' '.join(tags or [])}"
    low = blob.lower()
    base_bn = [b for b in _infer_bottlenecks_from_text(blob, tags=tags) if b != "general-perf"]
    for b_tag, pat in _EXTRA_BOTTLENECK_KEYWORDS:
        if re.search(pat, low) and b_tag not in base_bn:
            base_bn.append(b_tag)
    if not base_bn:
        base_bn = ["general-perf"]
    reg = tuple(str(r).upper() for r in regimes if str(r).strip()) if regimes else tuple(_infer_regimes_from_text(blob))
    dt = tuple(str(d).lower() for d in dtypes if str(d).strip()) if dtypes else infer_dtypes(blob, tags)
    return BottleneckSignature(
        bottlenecks=tuple(base_bn),
        exec_unit_shift=str(exec_unit_shift or infer_exec_unit_shift(blob)).strip().lower(),
        regimes=reg,
        dtypes=dt,
        tbest_tier=infer_tbest_tier(blob, tbest_tier),
        error_class=str(error_class or infer_error_class(blob)).strip().lower(),
        memory_pattern=str(memory_pattern or infer_memory_pattern(blob)).strip().lower(),
    )


def extract_worker_signature(
    ws: Path | str,
    problem: str,
    *,
    agent_id: str = "",
    triage: dict[str, Any] | None = None,
    rows: list[dict[str, Any]] | None = None,
    stuck_info: dict[str, Any] | None = None,
    pmu_card: dict[str, Any] | None = None,
) -> BottleneckSignature:
    """Build a live 7-dim BottleneckSignature for a worker/problem from existing telemetry."""
    ws_path = Path(ws).expanduser().resolve()
    if rows is None:
        try:
            from ..ledger import store as lstore
            rows = lstore.read_problem(ws_path, problem)
        except Exception:
            rows = []
    recent_rows = [r for r in (rows or []) if not agent_id or r.get("worker") == agent_id][-8:]
    if not recent_rows:
        recent_rows = list(rows or [])[-8:]

    chunks: list[str] = [problem]
    for r in recent_rows:
        for key in ("claim", "why", "approach", "why_failed", "actionable_next", "lesson"):
            val = str(r.get(key) or "").strip()
            if val:
                chunks.append(val)

    err_cls = ""
    if isinstance(stuck_info, dict):
        cls = str(stuck_info.get("class") or "")
        if cls in ("build_loop", "wa_loop"):
            err_cls = cls
        sig_txt = str(stuck_info.get("signal") or "")
        ev_txt = str((stuck_info.get("evidence") or {}).get("detail") or "")
        chunks.extend([sig_txt, ev_txt])
        if not err_cls:
            err_cls = infer_error_class(f"{sig_txt} {ev_txt}")

    tier = ""
    regimes: list[str] = []
    if isinstance(triage, dict):
        tier = str(triage.get("focus") or "").strip().lower()
        for case in (triage.get("cases") or [])[:5]:
            ours = case.get("ours_us")
            if isinstance(ours, (int, float)):
                if ours <= 5.0 and "S_SMALL_CORE" not in regimes:
                    regimes.append("S_SMALL_CORE")
                elif ours <= 40.0 and "M_MID_UB" not in regimes:
                    regimes.append("M_MID_UB")
                elif ours > 40.0 and "L_HBM_TILED" not in regimes:
                    regimes.append("L_HBM_TILED")

    if isinstance(pmu_card, dict):
        dom = str(pmu_card.get("dominant_pipe") or pmu_card.get("bottleneck") or "").strip()
        if dom:
            chunks.append(dom)
        for tag in pmu_card.get("tags") or []:
            chunks.append(str(tag))

    return extract_signature_from_text(
        " ".join(chunks),
        tbest_tier=tier,
        error_class=err_cls,
        regimes=regimes or None,
    )


def _exec_shift_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    parts_a = {p.strip() for p in re.split(r"->|\s+", a) if p.strip()}
    parts_b = {p.strip() for p in re.split(r"->|\s+", b) if p.strip()}
    return _jaccard(parts_a, parts_b)


def signature_similarity(sig_a: BottleneckSignature, sig_b: BottleneckSignature) -> float:
    """Weighted 7-dim structural similarity in [0.0, 1.0] (problem-name agnostic)."""
    bn_a = tuple(b for b in sig_a.bottlenecks if b != "general-perf")
    bn_b = tuple(b for b in sig_b.bottlenecks if b != "general-perf")
    bn_sim = _jaccard(bn_a, bn_b)
    exec_sim = _exec_shift_similarity(sig_a.exec_unit_shift, sig_b.exec_unit_shift)
    tier_sim = 1.0 if (sig_a.tbest_tier and sig_a.tbest_tier == sig_b.tbest_tier) else 0.0
    reg_sim = _jaccard(sig_a.regimes, sig_b.regimes)
    mem_sim = 1.0 if (sig_a.memory_pattern and sig_a.memory_pattern == sig_b.memory_pattern) else 0.0
    dt_sim = _jaccard(sig_a.dtypes, sig_b.dtypes)
    err_sim = 1.0 if (sig_a.error_class and sig_a.error_class == sig_b.error_class) else 0.0

    # Normalize across dimensions where at least one side has signal so sparse signatures still score cleanly
    active_weights = 0.0
    weighted_sum = 0.0
    dims = (
        ("bottlenecks", bn_sim, bool(bn_a or bn_b)),
        ("exec_unit_shift", exec_sim, bool(sig_a.exec_unit_shift or sig_b.exec_unit_shift)),
        ("tbest_tier", tier_sim, bool(sig_a.tbest_tier or sig_b.tbest_tier)),
        ("regimes", reg_sim, bool(sig_a.regimes or sig_b.regimes)),
        ("memory_pattern", mem_sim, bool(sig_a.memory_pattern or sig_b.memory_pattern)),
        ("dtypes", dt_sim, bool(sig_a.dtypes or sig_b.dtypes)),
        ("error_class", err_sim, bool(sig_a.error_class or sig_b.error_class)),
    )
    for name, val, present in dims:
        w = DIM_WEIGHTS[name]
        if present:
            active_weights += w
            weighted_sum += w * val
    if active_weights <= 0.0:
        return 0.0
    return round(min(1.0, weighted_sum / active_weights), 4)


def decayed_pheromone_value(
    crystal: ThoughtCrystal,
    *,
    now: datetime.datetime | None = None,
    decay_lambda: float = 0.03,
) -> float:
    ref_ts = max(crystal.utility_stats.last_reinforced_at, crystal.utility_stats.last_decayed_at)
    ref_ts = ref_ts or crystal.temporal.updated_at or crystal.temporal.created_at
    parsed = _cfg.parse_iso(ref_ts)
    if parsed is None:
        return round(float(crystal.pheromone_weight), 4)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    cur = now or _cfg.utc_now()
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=datetime.timezone.utc)
    delta_hr = max(0.0, (cur - parsed).total_seconds() / 3600.0)
    val = float(crystal.pheromone_weight) * math.exp(-float(decay_lambda) * delta_hr)
    return round(max(0.05, min(1.0, val)), 4)


def score_crystal_for_worker(
    crystal: ThoughtCrystal,
    worker_sig: BottleneckSignature,
    *,
    worker_problem: str = "",
    worker_model: str = "",
    now: datetime.datetime | None = None,
    decay_lambda: float = 0.03,
    bandit_bonus: float | None = None,
) -> dict[str, Any]:
    """Score a crystal for a worker using the RFC §3.3 Graph + Stigmergy + Evidence + Cross bonus formula."""
    sim = signature_similarity(crystal.signature, worker_sig)
    pher = decayed_pheromone_value(crystal, now=now, decay_lambda=decay_lambda)
    ev_w = crystal.evidence.weight

    origin_prob = crystal.origin.problem.strip().lower()
    target_prob = str(worker_problem or "").strip().lower()
    cross_problem = bool(origin_prob and target_prob and origin_prob != target_prob)

    origin_model = crystal.origin.model_family.strip().lower()
    target_model = str(worker_model or "").strip().lower()
    cross_model = bool(origin_model and target_model and origin_model != target_model)

    if cross_problem and cross_model:
        cross_bonus = 1.0
    elif cross_problem:
        cross_bonus = 0.75
    elif cross_model:
        cross_bonus = 0.50
    else:
        cross_bonus = 0.0

    bonus = min(0.20, max(0.0, bandit_bonus)) if bandit_bonus is not None else 0.0
    total = round(min(1.0, 0.40 * sim + 0.25 * pher + 0.20 * ev_w + 0.15 * cross_bonus + bonus), 4)
    return {
        "score": total,
        "sim": sim,
        "decayed_pheromone": pher,
        "evidence_weight": ev_w,
        "cross_bonus": cross_bonus,
        "cross_problem": cross_problem,
        "cross_model": cross_model,
    }


__all__ = [
    "DIM_WEIGHTS",
    "decayed_pheromone_value",
    "extract_signature_from_text",
    "extract_worker_signature",
    "infer_dtypes",
    "infer_error_class",
    "infer_exec_unit_shift",
    "infer_memory_pattern",
    "infer_tbest_tier",
    "score_crystal_for_worker",
    "signature_similarity",
]
