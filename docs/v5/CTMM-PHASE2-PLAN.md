# Parhelion v5.3.1 / CTMM Phase-2 Implementation Plan

> Baseline: `Parhelion v5.3.0` (commit `0618b03`, `1252 passed`).
> Target: Implement CTMM Phase-2 (`v5.3.1`) inside `/Users/winbeau/Developer/personal/parhelion` while strictly preserving:
> 1. `WhisperCard <= 1,620 bytes (~450 tokens)` hard cap;
> 2. Zero main-thread blocking (every daemon/hook wrapped in safe guards & graceful fallback);
> 3. 100% backward compatibility with all existing `1252` unit tests.

## Work Packages

### WP1: Async Incremental Distiller + Missing Inflection Hooks + Periodic Decay
- Create `cli/opsb_core/memory/async_distiller.py`:
  - Persistent deduplicated queue (`<workspace_state>/memory/distill_queue.jsonl` or SQLite table `distill_jobs`) keyed by `event_key`:
    - `enqueue_distill_job(ws, event, *, event_type, log_path=None, anchor_idx=None, event_key="") -> dict`
    - `drain_distill_queue(ws, *, llm_fn=None, max_jobs=4, now=None) -> dict` (reads at most `<=25` tail lines from `log_path` via `slice_context_window`, caps input `<=3,000 tokens`, calls `distill_event(...)`, silently falls back to deterministic distillation on any LLM error/timeout).
    - `build_default_llm_adapter(cfg)` (opt-in via `collective_memory.llm_distill_enabled`, default `False` so offline tests are 100% deterministic).
  - Wire missing inflection hooks (wrapped in `try/except` guards):
    - Online receipt settlement (`submit-queue-outcome` / receipt recorder): `beat_board=True` & raw gain `>= 1.5` -> `speedup_jump` (`tier="online_receipt"`); online `RE`/`WA`/`TLE` escape -> `near_miss_crash` / `micro_cliff` / `dead_end_boundary`.
    - Worker handoff/compaction summary persistence -> `handoff_compaction`.
  - Wire `memory_housekeeping(ctx)` in `cli/opsb_core/guidance/monitor.py::tick()`:
    - Throttled `drain_distill_queue(ctx.ws, max_jobs=2)` every `distill_poll_sec` (default `180s`).
    - Throttled `stigmergy.apply_time_decay(ctx.ws, now=ctx.now)` every `decay_interval_sec` (default `3600s`).

### WP2: SQLite WAL Bi-Temporal Crystal Graph (`agent_bus.db`) + A-MEM Reverse Evolution + 1-Hop Safety Expansion
- Create `cli/opsb_core/memory/graph_store.py`:
  - Uses existing `agent_bus.db` WAL database (`opsb_core.agents.bus_store.agent_bus_db_path(ws)`), idempotent DDL:
    - `thought_crystals(crystal_id PRIMARY KEY, kind, problem, model_family, status, evidence_tier, pheromone_weight, cold_pool, created_at, updated_at, payload_json)` + indexes on `(status, kind)` and `(problem)`.
    - `crystal_edges(edge_id AUTOINCREMENT, src_id, dst_id, edge_type, weight, valid_at, invalid_at, evidence_ref, note, UNIQUE(src_id, dst_id, edge_type, valid_at))` where `edge_type in ('analog_of','refutes','specializes','derived_from','co_adopted')` and `invalid_at IS NULL` means active.
    - `whisper_deliveries(whisper_id PRIMARY KEY, agent_id, problem, worker_model, stuck_class, crystal_ids_json, source_models_json, exec_shifts_json, tokens_est, delivered_at, outcome, speedup, attributed_at)`.
  - Dual-write & seamless auto-migration:
    - Keep `crystals.jsonl` as human-readable mirror. Every `save_crystal`, `update_crystal`, `consolidate_crystal`, `refute_crystal` in `crystals.py` mirrors to `graph_store` (guarded so failures never break `crystals.jsonl` writes).
    - Auto-import `crystals.jsonl` into `thought_crystals` + initial edges if DB table is empty while JSONL is non-empty.
  - A-MEM Reverse Evolution:
    - On `consolidate_crystal()` for a new `micro_cliff` or `dead_end_boundary`, find Top-3 active `analog_template` crystals with signature similarity `>= 0.45`, create `new_c --[specializes]--> old_c` edges, and append a concise caveat `[Caveat via <id>]: ...` to `old_c.boundary_and_pitfall` while enforcing the 180-token cap.
    - On `refute_crystal()`, create `dead_end_c --[refutes]--> target_id` edge and bi-temporally set `invalid_at = now` on active `analog_of` edges referencing `target_id` (preserve full history).
  - 1-Hop Safety Expansion in `whisper.py::select_contrastive_triad()`:
    - After picking Slot 1 (`Working Analog`), query active `refutes`/`specializes` neighbors of Slot 1 in `graph_store` and prioritize an unseen neighbor cliff/dead-end for Slot 2 (`Dead-End Boundary`) so positive templates ship paired with their known cliffs.

### WP3: ShinkaEvolve Cross-Model Bandit Routing + Stuck-Plateau Orthogonal Escalation
- Create `cli/opsb_core/memory/bandit.py`:
  - Pure-stdlib UCB1 / Beta-smoothed bandit aggregating outcomes (`next_best` vs `not_adopted`) from `whisper_deliveries` over `(source_model_family, target_model_family)` and `exec_unit_shift` arms.
  - `bandit_bonus(ws, crystal, *, worker_model="", stuck_class="") -> float` in `[0.0, 0.20]`.
  - `summarize_bandit_arms(ws) -> list[dict]` for ROI observability.
- Wire into `signature.py`, `whisper.py`, and `guidance/monitor.py`:
  - `score_crystal_for_worker()` accepts optional `bandit_bonus: float | None = None` (backward-compatible default preserves Phase-1 scoring when `None`).
  - `select_contrastive_triad()` accepts optional `stuck_class: str = ""` and `ws`: when `stuck_class in ("plateau", "scale_mismatch")`, strongly prefer different `model_family` and/or different `exec_unit_shift` for Slot 3 (`Orthogonal Seed`).
  - Record every delivered `WhisperCard` into `whisper_deliveries` and update its outcome on `mark_whisper_attributed()`.
  - In `guidance/monitor.py::seat()`, when issuing a `plateau` or `scale_mismatch` stuck card, optionally append a compact orthogonal seed teaser (respecting `card_max_bytes`) and attach `crystal_ids` so `follow()` attributes outcomes back to stigmergy + bandit.

### WP4: Daemon HTTP API + CLI `opsb memory` + Hot-Reload + Release 5.3.1
- Create `cli/opsb_core/memory/api.py`:
  - `build_memory_overview(ws, *, limit=30) -> dict` returning `summary`, `roi` (`avg_whisper_tokens`, `total_whisper_tokens`, `adoption_rate`, `objective_win_rate`, `tokens_per_objective_win`, `top_bandit_arms`), `crystals`, `edges`, and `recent_whispers`.
- Add Daemon HTTP routes in `cli/opsb_core/daemon/server.py`:
  - `GET /v1/memory/overview`
  - `POST /v1/memory/crystals`
  - `POST /v1/memory/crystals/<id>/refute`
  - `POST /v1/memory/decay`
- Add CLI subcommand `opsb memory {status,list,graph,roi,distill,decay}` in `cli/opsb_core/cli_app.py` (with `--json` support).
- Update `cli/opsb_core/config.py` (`DEFAULT_CONFIG["collective_memory"]`), `cli/opsb_core/daemon/hot_reload.py` (`HOT_MODULES`), `cli/opsb_core/__init__.py` (`5.3.1`), and `docs/v4/RELEASE-NOTES.md`.

## Verification Checklist
1. Add comprehensive unit test suite `cli/tests/test_v5_3_1_ctmm_phase2.py` covering WP1–WP4 + token cap + hot-reload.
2. Run full `pytest cli/tests` — all tests must pass (`0 failed`).
3. Verify live migration & read-only CLI on `/Users/winbeau/Competitions/mat-chem-sim-pred` (`opsb memory status`, `opsb memory graph`, `opsb memory roi`).
4. Commit cleanly on `main` (do NOT `git push`, do NOT restart the live daemon).
