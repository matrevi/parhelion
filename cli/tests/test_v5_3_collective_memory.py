"""Parhelion v5.3.0 CTMM (Collective Thought & Memory Mesh) Phase-1 MVP test suite.

Covers:
1. ThoughtCrystal CRUD, <=180-token cap, anti-poisoning verification, Mem0 ADD/UPDATE/REFUTE/NOOP + linking.
2. 7-dim BottleneckSignature extraction & cross-problem structural analog ranking.
3. 5-trigger inflection distiller, <=25-line slicer, role_models.knowledge resolution, LLM + deterministic fallback.
4. Contrastive Triad WhisperCard (<=450 tokens / 1620 B, including CJK), cooldown, win-streak silence, novelty guard.
5. Bi-temporal refutation -> automatic dead_end_boundary derivation.
6. Stigmergic pheromone decay, cold-pool demotion, and >=2-problem auto-promotion to 5-Pillar Triad KB.
7. parhelion_recall(scope="collective") + backward compatibility of scope="local".
8. guidance/monitor.py (attach piggyback, follow_whisper objective attribution, dossier collective.md) & startup_pack.
9. daemon/hot_reload.py reload of memory modules.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from opsb_core import config as _cfg  # noqa: E402
from opsb_core.daemon import hot_reload  # noqa: E402
from opsb_core.drivers import startup_pack as sp  # noqa: E402
from opsb_core.guidance import cards, dossier, gap, monitor, settings as guidance_settings  # noqa: E402
from opsb_core.knowledge.query import list_kb_entries  # noqa: E402
from opsb_core.ledger import store as lstore  # noqa: E402
from opsb_core.mcp.tools import call_tool  # noqa: E402
from opsb_core.memory import (  # noqa: E402
    CRYSTAL_MAX_TOKENS,
    WHISPER_MAX_BYTES,
    WHISPER_MAX_TOKENS,
    BottleneckSignature,
    CrystalEvidence,
    CrystalOrigin,
    ThoughtCrystal,
    UtilityStats,
    apply_time_decay,
    build_whisper_for_worker,
    consolidate_crystal,
    detect_inflection,
    distill_event,
    estimate_tokens,
    extract_signature_from_text,
    get_crystal,
    is_on_improvement_streak,
    load_crystals,
    on_delivery,
    on_outcome,
    promote_to_kb,
    recall_collective,
    refute_crystal,
    render_collective_md,
    resolve_distiller_target,
    save_crystal,
    score_crystal_for_worker,
    signature_similarity,
    slice_context_window,
)

NOW = datetime.datetime(2026, 12, 1, 8, 0, 0, tzinfo=datetime.timezone.utc)


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    ph = (tmp_path / "ph").resolve()
    monkeypatch.setenv("PARHELION_HOME", str(ph))
    monkeypatch.setenv("PARHELION_DISABLE_DAEMON_PROXY", "1")
    root = (tmp_path / "contest").resolve()
    root.mkdir()
    (root / "opsb.workspace.json").write_text(
        json.dumps({"problems": [
            {"title": "SgemmFp16Cube", "path": "SgemmFp16Cube"},
            {"title": "CGTensorProduct", "path": "CGTensorProduct"},
            {"title": "FFT3DBatchComplex", "path": "FFT3DBatchComplex"},
            {"title": "MeshEdgeMessagePassing", "path": "MeshEdgeMessagePassing"},
        ]}),
        encoding="utf-8",
    )
    return root


def _seed_receipt(ws: Path, problem: str, sha: str, score: float = 55.0) -> None:
    out = ws / "results" / "submit-queue-outcome.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"title": problem, "sha": sha, "status": "Pass", "score": score}) + "\n")


def test_memory_settings_merge_defaults_at_the_config_boundary(monkeypatch):
    from opsb_core.memory import settings

    defaults = _cfg.DEFAULT_CONFIG["collective_memory"]
    assert settings({"collective_memory": {"enabled": not defaults["enabled"]}}) == {
        **defaults, "enabled": not defaults["enabled"],
    }
    assert settings({"collective_memory": None}) == defaults

    def unreadable_config():
        raise OSError("config no longer readable")

    monkeypatch.setattr(_cfg.ConfigRepository, "load", unreadable_config)
    fallback = settings()
    assert fallback == defaults
    fallback["enabled"] = not fallback["enabled"]
    assert settings()["enabled"] == defaults["enabled"]

    # A reloaded config module can replace the function without reloading memory.
    reloaded_settings = {}
    monkeypatch.setattr(_cfg, "collective_memory_settings", lambda cfg: reloaded_settings)
    assert settings() is reloaded_settings


# ---------------------------------------------------------------- 1. Crystal CRUD & Mem0 Consolidation

def test_crystal_token_cap_crud_and_anti_poisoning(ws):
    long_body = "Rewrite inner FP32 tensor contraction to Native FP32 Cube Mmad 16x16x8 block multiply. " * 25
    c = ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="Very long title " * 10,
        origin=CrystalOrigin(problem="SgemmFp16Cube", agent_id="cod-1", model_family="codex", sha="deadbeef1234"),
        signature=extract_signature_from_text("pipe_v vec-bound fp32 cube mmad algorithm M_MID_UB"),
        thought_template=long_body,
        trigger_condition="When PipeV saturates and ratio > 5x tbest " * 10,
        boundary_and_pitfall="Avoid small shape < 2KB pad overhead " * 10,
        evidence=CrystalEvidence(tier="online_receipt", metric="score=57.44"),
    )
    # SHA not in submit-queue-outcome.jsonl -> anti-poisoning downgrades online_receipt to hypothesis
    saved = save_crystal(ws, c, verify_evidence=True, now=NOW)
    assert saved.crystal_id.startswith("TC-20261201-")
    assert saved.est_tokens() <= CRYSTAL_MAX_TOKENS
    assert saved.evidence.tier == "hypothesis"
    assert not saved.evidence.verified

    # Now seed a real official receipt and re-verify
    _seed_receipt(ws, "SgemmFp16Cube", "43b12f61ed", 57.44)
    c2 = ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="Native FP32 Cube Mmad",
        origin=CrystalOrigin(problem="SgemmFp16Cube", agent_id="cod-1", model_family="codex", sha="43b12f61ed"),
        signature=extract_signature_from_text("pipe_v vec-bound fp32 cube mmad algorithm M_MID_UB"),
        thought_template="Remap FP32 inner-product contraction to Native FP32 Cube Mmad 16x16x8 blocks.",
        trigger_condition="PipeV saturated and ratio > 5x tbest on M_MID_UB/L_HBM_TILED.",
        boundary_and_pitfall="Do not use Cube pad on <2KB tiny shapes; fallback to Zero-TPipe Vec.",
        evidence=CrystalEvidence(tier="online_receipt", metric="Pass 57.44"),
    )
    saved2 = save_crystal(ws, c2, verify_evidence=True, now=NOW)
    assert saved2.evidence.tier == "online_receipt"
    assert saved2.evidence.verified is True
    fetched = get_crystal(ws, saved2.crystal_id)
    assert fetched is not None and fetched.crystal_id == saved2.crystal_id


def test_consolidate_add_noop_update_refute_and_linking(ws):
    _seed_receipt(ws, "SgemmFp16Cube", "43b12f61ed", 57.44)
    base_sig = extract_signature_from_text("pipe_v vec-bound fp32 cube mmad M_MID_UB algorithm")
    c1 = ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="FP32 Cube Mmad contraction",
        origin=CrystalOrigin(problem="SgemmFp16Cube", agent_id="cod-1", model_family="codex", sha="43b12f61ed"),
        signature=base_sig,
        thought_template="Remap dense FP32 inner products to Cube Mmad 16x16x8 bypassing PipeV throughput ceiling.",
        trigger_condition="PipeV bound on M_MID_UB fp32.",
        boundary_and_pitfall="Tiny shapes <2KB regress.",
        evidence=CrystalEvidence(tier="probe", metric="probe 2.8x"),
    )
    act1, stored1 = consolidate_crystal(ws, c1, verify_evidence=False, now=NOW)
    assert act1 == "ADD"

    # Exact duplicate with same/weaker evidence -> NOOP
    dup = ThoughtCrystal.from_dict({**stored1.to_dict(), "crystal_id": ""})
    act_noop, stored_noop = consolidate_crystal(ws, dup, verify_evidence=False, now=NOW)
    assert act_noop == "NOOP" and stored_noop.crystal_id == stored1.crystal_id

    # Same insight with stronger evidence & richer boundary -> UPDATE
    upgraded = ThoughtCrystal.from_dict({
        **stored1.to_dict(),
        "crystal_id": "",
        "evidence": {"tier": "online_receipt", "metric": "Pass 57.44"},
        "boundary_and_pitfall": "Tiny shapes <2KB regress; keep mix block count <= 8 to avoid +4.2us dispatch cliff.",
    })
    act_upd, stored_upd = consolidate_crystal(ws, upgraded, verify_evidence=True, now=NOW)
    assert act_upd == "UPDATE"
    assert stored_upd.crystal_id == stored1.crystal_id
    assert stored_upd.evidence.tier == "online_receipt"
    assert "<= 8" in stored_upd.boundary_and_pitfall

    # Related second crystal gets dynamically Zettelkasten-linked
    c2 = ThoughtCrystal(
        crystal_id="",
        kind="micro_cliff",
        title="Mix block <=8 dispatch cliff",
        origin=CrystalOrigin(problem="SgemmFp16Cube", agent_id="ant-1", model_family="antigravity"),
        signature=extract_signature_from_text("mix-block <=8 dispatch cliff fp32 cube mmad M_MID_UB"),
        thought_template="Cap fused MIX Cube launch to <=8 blocks on 910B3 to stay below dispatch cliff.",
        trigger_condition="Mix kernel on M_MID_UB.",
        boundary_and_pitfall=">8 mix blocks adds +4.2us startup cliff.",
        evidence=CrystalEvidence(tier="final_msprof", metric="-4.2us"),
    )
    act2, stored2 = consolidate_crystal(ws, c2, verify_evidence=False, now=NOW)
    assert act2 == "ADD"
    assert stored1.crystal_id in stored2.links

    # REFUTE consolidation marks old crystal bi-temporally refuted and adds linked dead_end_boundary
    refuter = ThoughtCrystal(
        crystal_id="",
        kind="dead_end_boundary",
        title="Pure __cube__ RE on CANN 9.0.0",
        origin=CrystalOrigin(problem="SgemmFp16Cube", agent_id="ant-1", sha="54c7866092"),
        signature=base_sig,
        thought_template="Pure __cube__ standalone kernel triggers CANN 9.0.0 online RE.",
        boundary_and_pitfall="Use __mix__ or __vector__ instead of standalone __cube__.",
        evidence=CrystalEvidence(tier="online_receipt", metric="RE online"),
    )
    act_ref, ref_stored = consolidate_crystal(
        ws, refuter, refutes_id=stored2.crystal_id, refutation_reason="Empirical RE on CANN 9.0.0",
        verify_evidence=False, now=NOW,
    )
    assert act_ref == "REFUTE"
    old_after = get_crystal(ws, stored2.crystal_id)
    assert old_after is not None and old_after.temporal.status == "refuted"
    assert old_after.temporal.valid_until is not None and old_after.temporal.refuted_by
    assert stored2.crystal_id in ref_stored.links


# ---------------------------------------------------------------- 2. 7-dim Signature & Cross-Problem Routing

def test_cross_problem_structural_analog_outranks_same_problem_unrelated():
    worker_sig = extract_signature_from_text(
        "CGTensorProduct algorithm tier pipe_v vec-bound float32 contraction M_MID_UB"
    )
    # Cross-problem structural analog (SgemmFp16Cube, codex -> same vec-bound/fp32/algorithm/cube structure)
    cross_analog = ThoughtCrystal(
        crystal_id="TC-20261201-010",
        kind="analog_template",
        origin=CrystalOrigin(problem="SgemmFp16Cube", model_family="codex"),
        signature=extract_signature_from_text("pipe_v vec-bound float32 cube mmad contraction algorithm M_MID_UB"),
        thought_template="Remap dense FP32 inner contraction to Cube Mmad 16x16x8.",
        evidence=CrystalEvidence(tier="online_receipt", metric="Pass 57.44"),
        pheromone_weight=0.82,
    )
    # Same-problem crystal with completely different bottleneck (sync-hazard/int8/tuning)
    same_prob_unrelated = ThoughtCrystal(
        crystal_id="TC-20261201-011",
        kind="pivot",
        origin=CrystalOrigin(problem="CGTensorProduct", model_family="claude"),
        signature=BottleneckSignature(
            bottlenecks=("sync-hazard", "icache-bloat"),
            exec_unit_shift="syncall -> zero_sync",
            regimes=("X_EXTREME",),
            dtypes=("int8",),
            tbest_tier="tuning",
            memory_pattern="direct_gm",
        ),
        thought_template="Trim cold3 ELF symbols on int8 tail path.",
        evidence=CrystalEvidence(tier="probe", metric="probe 1.05x"),
        pheromone_weight=0.60,
    )
    s_cross = score_crystal_for_worker(
        cross_analog, worker_sig, worker_problem="CGTensorProduct", worker_model="claude", now=NOW
    )
    s_same = score_crystal_for_worker(
        same_prob_unrelated, worker_sig, worker_problem="CGTensorProduct", worker_model="claude", now=NOW
    )
    assert s_cross["cross_problem"] is True and s_cross["cross_model"] is True
    assert s_cross["sim"] > s_same["sim"]
    assert s_cross["score"] > s_same["score"] + 0.25


# ---------------------------------------------------------------- 3. 5-Trigger Distiller & Hydrogen Target

def test_distiller_five_triggers_slicer_and_llm_fallback(ws, monkeypatch):
    # Role target defaults / reads role_models.knowledge -> gemini-4-hydrogen-high
    cfg = _cfg.ConfigRepository.load()
    cfg.setdefault("agents", {}).setdefault("role_models", {})["knowledge"] = {
        "driver": "antigravity",
        "model": "gemini-4-hydrogen-high",
    }
    target = resolve_distiller_target(cfg)
    assert target["model"] == "gemini-4-hydrogen-high"

    # <=25-line context slicer
    many_lines = [f"line {i}: mte2 dma bandwidth trace" for i in range(100)]
    sliced = slice_context_window(many_lines, anchor_idx=50, max_lines=25, max_input_tokens=3000)
    assert len(sliced.splitlines()) == 25
    assert "line 50:" in sliced
    assert estimate_tokens(sliced) <= 3000

    # Trigger 1: speedup_jump (>= 1.15x)
    inf1 = detect_inflection("experiment", {"outcome": "better", "speedup": 1.32, "claim": "Z-slab halo zero SyncAll"})
    assert inf1 is not None and inf1["trigger"] == "speedup_jump"

    # Trigger 2: near_miss_crash (small max_abs_err < 1e-2)
    inf2 = detect_inflection("experiment", {"outcome": "WA", "max_abs_err": 3.2e-3, "claim": "Ping-pong UB 1.8x"})
    assert inf2 is not None and inf2["trigger"] == "near_miss_crash"

    # Trigger 3: consecutive_fail_pivot (>=2 fails -> green)
    hist = [{"outcome": "compile_fail"}, {"outcome": "WA"}]
    inf3 = detect_inflection("experiment", {"outcome": "better", "speedup": 1.02, "claim": "Fixed L0C layout"}, history=hist)
    assert inf3 is not None and inf3["trigger"] == "consecutive_fail_pivot"

    # Trigger 4: explicit_insight
    inf4 = detect_inflection("parhelion_note", {"type": "insight", "claim": "Scalar address calc dominates 70% time"})
    assert inf4 is not None and inf4["trigger"] == "explicit_insight"

    # Trigger 5: handoff_compaction
    inf5 = detect_inflection("handoff_compaction", {"narrative_final": "Brcb-W8 + W_merged removed scatter overhead"})
    assert inf5 is not None and inf5["trigger"] == "handoff_compaction"

    # End-to-end LLM distillation with mock llm_fn
    called = []
    def _fake_llm(prompt: str, tgt: dict) -> str:
        called.append(tgt["model"])
        return json.dumps({
            "action": "ADD",
            "crystal": {
                "kind": "analog_template",
                "title": "Zero-SyncAll Z-slab halo",
                "thought_template": "Partition spatial domain into overlapping Z-slabs so each AIV computes independently with zero SyncAll.",
                "trigger_condition": "Cross-core SyncAll stalls on spatial/graph halo workloads.",
                "boundary_and_pitfall": "Ensure halo overlap fits within 192KB UB budget.",
                "tags": ["zero-syncall", "halo"],
            },
        })

    res_llm = distill_event(
        ws,
        {"problem": "NeighborListPbcFixedK", "outcome": "better", "speedup": 1.45, "claim": "Z-slab halo", "level": "probe"},
        event_type="experiment",
        log_lines=many_lines,
        llm_fn=_fake_llm,
        verify_evidence=False,
        now=NOW,
    )
    assert res_llm["ok"] and res_llm["mode"] == "llm" and res_llm["action"] == "ADD"
    assert called == ["gemini-4-hydrogen-high"]

    # Deterministic fallback when LLM raises
    def _broken_llm(prompt: str, tgt: dict) -> str:
        raise RuntimeError("transient 503")

    res_fb = distill_event(
        ws,
        {"problem": "QuantScaleCalib", "type": "insight", "claim": "Online availableCoreNum==10 requires 32c zero-SyncAll resident tree"},
        event_type="parhelion_note",
        llm_fn=_broken_llm,
        verify_evidence=False,
        now=NOW,
    )
    assert res_fb["ok"] and res_fb["mode"] == "deterministic" and res_fb["action"] == "ADD"


# ---------------------------------------------------------------- 4. WhisperCard Budget, Triad & Anti-Spam

def test_whisper_card_contrastive_triad_budget_cooldown_streak_and_novelty(ws):
    # Seed 3 distinct crystals (analog, dead_end_boundary, heterogeneous orthogonal seed)
    save_crystal(ws, ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="Native FP32 Cube Mmad",
        origin=CrystalOrigin(problem="SgemmFp16Cube", model_family="codex"),
        signature=extract_signature_from_text("pipe_v vec-bound float32 cube mmad algorithm M_MID_UB"),
        thought_template="将高维稠密归约/张量缩并重构为 Native FP32 Cube Mmad(16x16x8)，绕过 PipeV 算力墙（实测大幅提速）" * 2,
        trigger_condition="PipeV 算力打满且 ratio > 5x tbest，内层可表达为小块矩阵乘。",
        boundary_and_pitfall="小 shape < 2KB 垫零反亏。",
        evidence=CrystalEvidence(tier="online_receipt", metric="Pass 57.44"),
        pheromone_weight=0.88,
    ), verify_evidence=False, now=NOW)

    save_crystal(ws, ThoughtCrystal(
        crystal_id="",
        kind="dead_end_boundary",
        title="Mix block >8 cliff & CANN 9.0.0 __cube__ RE",
        origin=CrystalOrigin(problem="SgemmFp16Cube", model_family="antigravity"),
        signature=extract_signature_from_text("mix-block >8 dispatch cliff runtime error float32 algorithm M_MID_UB"),
        thought_template="Standalone __cube__ or >8 mix blocks triggers CANN 9.0.0 RE / +4.2us cliff.",
        trigger_condition="Launching fused Cube/Mix kernels on Ascend 910B3.",
        boundary_and_pitfall="禁止在 CANN 9.0.0 使用独立 __cube__ 核函数（线上 RE），且 mix block 数量必须 <= 8 以避开 +4.2us 派发悬崖。",
        evidence=CrystalEvidence(tier="online_receipt", metric="RE 54c7866"),
        pheromone_weight=0.85,
    ), verify_evidence=False, now=NOW)

    save_crystal(ws, ThoughtCrystal(
        crystal_id="",
        kind="pivot",
        title="Brcb-W8 + W_merged vectorization",
        origin=CrystalOrigin(problem="CGTensorProduct", model_family="deepseek"),
        signature=extract_signature_from_text("scalar pipe_v vec-bound brcb w_merged float32 M_MID_UB algorithm"),
        thought_template="Without switching to Cube, pack broadcast weights via Brcb-W8 + W_merged to eliminate scalar gather overhead.",
        trigger_condition="Gather/scalar bound inner loops on M_MID_UB fp32.",
        boundary_and_pitfall="Keep merged weight buffer <= 32KB in UB.",
        evidence=CrystalEvidence(tier="final_msprof", metric="Pass 44.24"),
        pheromone_weight=0.80,
    ), verify_evidence=False, now=NOW)

    sig = extract_signature_from_text("MeshEdgeMessagePassing pipe_v vec-bound float32 algorithm M_MID_UB")
    # Build with delivery recorded
    card = build_whisper_for_worker(
        ws, "MeshEdgeMessagePassing", agent_id="cla-mesh01", worker_model="claude",
        worker_sig=sig, exps=[], record_delivery=True, now=NOW,
    )
    assert card is not None
    assert card["bytes"] <= WHISPER_MAX_BYTES
    assert card["est_tokens"] <= WHISPER_MAX_TOKENS
    assert "[Working Analog" in card["text"]
    assert "[Dead-End Boundary" in card["text"]
    assert "[Orthogonal Seed" in card["text"]
    assert "Non-binding leads" in card["text"]
    assert len(card["crystal_ids"]) == 3

    # Cooldown guard: within 20 minutes -> None
    blocked_cool = build_whisper_for_worker(
        ws, "MeshEdgeMessagePassing", agent_id="cla-mesh01", worker_model="claude",
        worker_sig=sig, exps=[], record_delivery=False,
        now=NOW + datetime.timedelta(minutes=10),
    )
    assert blocked_cool is None

    # Active improvement streak guard -> silent even for fresh worker
    streak_exps = [
        {"type": "experiment", "outcome": "better", "actual_outcome": {"speedup": 1.12}},
    ]
    assert is_on_improvement_streak(streak_exps) is True
    blocked_streak = build_whisper_for_worker(
        ws, "MeshEdgeMessagePassing", agent_id="cla-mesh02", worker_model="claude",
        worker_sig=sig, exps=streak_exps, record_delivery=False, now=NOW,
    )
    assert blocked_streak is None

    # Novelty guard: after cooldown expires (25 min), previously seen crystals are filtered out
    after_cool = build_whisper_for_worker(
        ws, "MeshEdgeMessagePassing", agent_id="cla-mesh01", worker_model="claude",
        worker_sig=sig, exps=[], record_delivery=False,
        now=NOW + datetime.timedelta(minutes=25),
    )
    assert after_cool is None  # all 3 crystals already in seen_crystal_ids!


# ---------------------------------------------------------------- 5 & 6. Bi-Temporal Refutation & Stigmergy -> KB Promotion

def test_bitemporal_refutation_derives_dead_end_boundary(ws):
    c = save_crystal(ws, ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="Standalone __cube__ kernel",
        origin=CrystalOrigin(problem="SgemmFp16Cube", model_family="antigravity", sha="54c7866092"),
        signature=extract_signature_from_text("cube mmad float32 M_MID_UB"),
        thought_template="Split kernel into standalone __cube__ and __vector__ stages.",
        evidence=CrystalEvidence(tier="probe", metric="local pass"),
        pheromone_weight=0.75,
    ), verify_evidence=False, now=NOW)

    refuted, derived = refute_crystal(
        ws, c.crystal_id, refuted_by="receipt:54c7866", reason="CANN 9.0.0 online Runtime Error on standalone __cube__",
        now=NOW + datetime.timedelta(minutes=5),
    )
    assert refuted is not None and refuted.temporal.status == "refuted"
    assert refuted.temporal.refuted_by == "receipt:54c7866"
    assert refuted.temporal.valid_until is not None
    assert derived is not None and derived.kind == "dead_end_boundary"
    assert derived.is_active is True
    assert c.crystal_id in derived.links

    # Active load excludes refuted crystal, includes derived dead_end_boundary
    active_ids = {x.crystal_id for x in load_crystals(ws, status="active")}
    assert c.crystal_id not in active_ids
    assert derived.crystal_id in active_ids


def test_stigmergic_decay_cold_pool_and_two_problem_kb_promotion(ws):
    c = save_crystal(ws, ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="Zero-SyncAll Resident Reduction Tree",
        origin=CrystalOrigin(problem="QuantScaleCalib", model_family="codex", sha="3d8bc8b57f"),
        signature=extract_signature_from_text("sync-hazard zero-syncall availablecorenum 10-core float32 tuning"),
        thought_template="Use 32c resident reduction tree with zero SyncAll so online availableCoreNum==10 never hangs or spikes.",
        trigger_condition="Cross-core reduction on 910B3 with online 10-core variance.",
        boundary_and_pitfall="Do not hardcode blockDim=40 with cross-core SyncAll.",
        evidence=CrystalEvidence(tier="final_msprof", metric="paired 1.42x"),
        pheromone_weight=0.72,
    ), verify_evidence=False, now=NOW)

    # 3 ignored deliveries move crystal to cold_pool
    for i in range(3):
        on_delivery(ws, [c.crystal_id], agent_id=f"w-{i}", problem="OtherOp", now=NOW)
    cold = get_crystal(ws, c.crystal_id)
    assert cold is not None and cold.utility_stats.cold_pool is True

    # Objective win on Problem 1 wakes it from cold_pool (not yet promoted since < 2 problems)
    r1 = on_outcome(
        ws, agent_id="w-1", problem="FFT3DBatchComplex", crystal_ids=[c.crystal_id],
        outcome="next_best", speedup=1.25, sha="c1852c69d5", now=NOW + datetime.timedelta(minutes=30),
    )
    assert r1["promoted"] == []
    after1 = get_crystal(ws, c.crystal_id)
    assert after1 is not None and after1.utility_stats.cold_pool is False
    assert after1.utility_stats.objective_wins == 1

    # Objective win on Problem 2 -> automatic promotion into 5-Pillar Triad KB!
    r2 = on_outcome(
        ws, agent_id="w-2", problem="MeshEdgeMessagePassing", crystal_ids=[c.crystal_id],
        outcome="next_best", speedup=1.31, sha="5cb24c7e9e", now=NOW + datetime.timedelta(minutes=60),
    )
    assert len(r2["promoted"]) == 1 and r2["promoted"][0]["ok"] is True
    kb_id = r2["promoted"][0]["kb_id"]
    assert kb_id
    after2 = get_crystal(ws, c.crystal_id)
    assert after2 is not None and after2.utility_stats.promoted_kb_id == kb_id
    entry = next(e for e in list_kb_entries(auto_seed=False)["entries"] if e["id"] == kb_id)
    assert entry["status"] == "unverified"
    assert entry["author_role"] == "ctmm_auto"
    assert [(r["problem"], r["sha"], r.get("speedup"), r["evidence_class"]) for r in entry["evidence"]] == [
        ("QuantScaleCalib", "3d8bc8b57f", None, "local"),
        ("FFT3DBatchComplex", "c1852c69d5", 1.25, "local"),
        ("MeshEdgeMessagePassing", "5cb24c7e9e", 1.31, "local"),
    ]
    assert "speedup" not in entry["evidence"][0]

    on_outcome(ws, agent_id="w-2", problem="MeshEdgeMessagePassing", crystal_ids=[c.crystal_id],
               outcome="win", sha=" 5cb24c7e9e ", exp_ref="w-2/L-0003", now=NOW)
    records = get_crystal(ws, c.crystal_id).utility_stats.win_records
    assert len(records) == 2
    assert records[-1] == {"problem": "MeshEdgeMessagePassing", "sha": "5cb24c7e9e", "speedup": 1.31,
                           "exp_ref": "w-2/L-0003", "ts": NOW.isoformat()}

    # Exponential time decay after 48 hours strictly reduces pheromone_weight
    before_decay = after2.pheromone_weight
    dec = apply_time_decay(ws, now=NOW + datetime.timedelta(hours=48))
    assert dec["decayed"] >= 1
    after_decay = get_crystal(ws, c.crystal_id)
    assert after_decay is not None and after_decay.pheromone_weight < before_decay


def test_kb_promotion_without_valid_sha_skips_before_writing(ws):
    c = ThoughtCrystal("legacy", "pivot", "Stage each input tile once.",
                       origin=CrystalOrigin(problem="Op", sha="abcdef"))
    c.utility_stats = UtilityStats.from_dict({"win_problems": ["Op", "Other"]})
    assert c.utility_stats.win_records == []
    c.utility_stats.win_records.append({"problem": "Other", "sha": "not-a-sha", "speedup": 1.3})
    home = ws / "empty-kb"
    assert promote_to_kb(ws, c, parhelion_home=home) == {
        "ok": False, "skipped": True, "reason": "no real SHA evidence for KB promotion",
    }
    assert not home.exists()


@pytest.mark.parametrize(("verified", "evidence_class"), [(False, "local"), (True, "online_receipt")])
def test_kb_promotion_keeps_receipt_verification_scoped_to_origin(ws, verified, evidence_class):
    crystal = ThoughtCrystal("source", "pivot", "Reuse the resident tile.",
                             origin=CrystalOrigin(problem="Origin", sha="daaf00d"),
                             evidence=CrystalEvidence(tier="online_receipt", metric="Pass 54.5", verified=verified))
    result = promote_to_kb(ws, crystal, problem="Target", sha="badd00d", speedup=1.28)
    entry = next(e for e in list_kb_entries(auto_seed=False)["entries"] if e["id"] == result["kb_id"])
    assert entry["status"] == "unverified"
    assert [(r["problem"], r["sha"], r["evidence_class"], r.get("speedup")) for r in entry["evidence"]] == [
        ("Origin", "daaf00d", evidence_class, None), ("Target", "badd00d", "local", 1.28),
    ]


# ---------------------------------------------------------------- 7 & 8. Recall, Monitor Attach & Follow, Dossier, Startup Pack

def test_parhelion_recall_collective_and_local_backward_compat(ws):
    c = save_crystal(ws, ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="Brcb-W8 + W_merged CG contraction",
        origin=CrystalOrigin(problem="CGTensorProduct", model_family="codex", sha="1a8d6eb9df"),
        signature=extract_signature_from_text("vec-bound brcb w_merged float32 M_MID_UB"),
        thought_template="Use Brcb-W8 broadcast with W_merged layout to fuse tensor contraction in UB.",
        evidence=CrystalEvidence(tier="final_msprof", metric="Pass 44.24"),
        pheromone_weight=0.80,
    ), verify_evidence=False, now=NOW)

    # Recall by scope="collective" & ids
    by_id = call_tool(
        "parhelion_recall", {"scope": "collective", "ids": [c.crystal_id]},
        ws, role="worker", agent_id="dee-fft01",
    )
    assert by_id["ok"] is True and by_id["scope"] == "collective" and by_id["count"] == 1
    assert by_id["results"][0]["crystal_id"] == c.crystal_id

    # Recall by scope="collective" & query
    by_q = call_tool(
        "parhelion_recall", {"scope": "collective", "query": "Brcb-W8 W_merged", "problem": "FFT3DBatchComplex"},
        ws, role="worker", agent_id="dee-fft01",
    )
    assert by_q["ok"] is True and by_q["count"] >= 1

    # Default local scope stays 100% backward compatible
    led = lstore.Ledger(ws, "FFT3DBatchComplex", "dee-fft01")
    led.append("insight", {"claim": "radix4 twiddle table fits in UB", "actionable_next": "cache twiddles"}, source="worker")
    local_res = call_tool(
        "parhelion_recall", {"problem": "FFT3DBatchComplex", "query": "radix4 twiddle"},
        ws, role="worker", agent_id="dee-fft01",
    )
    assert local_res["ok"] is True and local_res["count"] >= 1


def test_monitor_attach_piggyback_follow_whisper_and_dossier(ws, monkeypatch):
    # Seed a strong cross-problem crystal
    c = save_crystal(ws, ThoughtCrystal(
        crystal_id="",
        kind="analog_template",
        title="Zero-SyncAll Z-slab halo",
        origin=CrystalOrigin(problem="NeighborListPbcFixedK", model_family="codex", sha="9a97e58ff1"),
        signature=extract_signature_from_text("sync-hazard halo mte2-bound float32 L_HBM_TILED algorithm"),
        thought_template="Decompose graph/mesh partitions into Z-slab halos eliminating cross-core SyncAll.",
        trigger_condition="SyncAll or gather-scatter stalls on L_HBM_TILED.",
        boundary_and_pitfall="Validate halo width against 192KB UB.",
        evidence=CrystalEvidence(tier="online_receipt", metric="Pass"),
        pheromone_weight=0.86,
    ), verify_evidence=False, now=NOW)

    # Set seat problem in guidance seats.json
    cards.update_seat(ws, "cla-mesh01", {"problem": "MeshEdgeMessagePassing", "class": "plateau"})
    # Seed a ledger row establishing the worker's bottleneck signature
    led = lstore.Ledger(ws, "MeshEdgeMessagePassing", "cla-mesh01")
    led.append("insight", {"claim": "SyncAll barrier and halo gather stall on L_HBM_TILED float32"}, source="worker")

    # monitor.attach() piggybacks whisper onto test_wait reply!
    reply1 = monitor.attach({"request_id": "r1", "status": "finished", "problem": "MeshEdgeMessagePassing"}, ws, "cla-mesh01")
    assert "whisper" in reply1
    assert reply1["whisper"]["bytes"] <= WHISPER_MAX_BYTES
    assert c.crystal_id in reply1["whisper"]["crystal_ids"]

    # Immediate second attach respects 20-min cooldown -> no second whisper
    reply2 = monitor.attach({"request_id": "r2", "status": "finished", "problem": "MeshEdgeMessagePassing"}, ws, "cla-mesh01")
    assert "whisper" not in reply2

    # Objective next_best experiment after delivery -> follow_whisper attributes win to crystal!
    after_ts = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5)).isoformat(timespec="seconds")
    exps = [
        {"id": "L-0001", "type": "experiment", "ts": "2026-12-01T00:00:00+00:00", "sha": "1111111",
         "outcome": "neutral", "actual_outcome": {"speedup": 1.00, "base_sha": "0000000"}},
        {"id": "L-0002", "type": "experiment", "ts": after_ts, "sha": "2222222",
         "outcome": "better", "actual_outcome": {"speedup": 1.38, "base_sha": "0000000"}},
    ]
    ctx = monitor.Context(ws, guidance_settings({}), datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=6))
    monitor.follow_whisper(ctx, "cla-mesh01", "MeshEdgeMessagePassing", exps)
    boosted = get_crystal(ws, c.crystal_id)
    assert boosted is not None and boosted.utility_stats.objective_wins >= 1
    assert "MeshEdgeMessagePassing" in boosted.utility_stats.win_problems

    # collective.md projection fits <= 1600 B
    md = render_collective_md(ws, "MeshEdgeMessagePassing")
    assert len(md.encode("utf-8")) <= 1600
    assert c.crystal_id in md

    # Startup pack carries Collective Seeds within budget
    repo = ws / "MeshEdgeMessagePassing"
    repo.mkdir()
    (repo / "kernel.asc").write_text("// kernel\n", encoding="utf-8")
    pack = sp.build(ws, "MeshEdgeMessagePassing", contract="# MeshEdgeMessagePassing\nGoal: optimize.",
                    worktree=repo, tokens=6000)
    assert pack["bytes"] <= pack["budget_bytes"]
    assert "Collective Seeds" in pack["text"]


def test_hot_reload_reloads_memory_modules_cleanly():
    reloader = hot_reload.daemon_reloader()
    res = reloader.reload([f"{hot_reload._PACKAGE}.memory.whisper", f"{hot_reload._PACKAGE}.memory.signature"])
    assert res["ok"] is True
    assert len(res["modules"]) == 2
