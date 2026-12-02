# Parhelion 6.0「Always-On & 4-Layer Memory」主架构与并行开发总纲

> 状态：已批准实施 · 目标版本：`6.0.0` (build `75`) · 基线：`5.8.0` + `main.asc` 预检热修
> 灵感来源：Anthropic《Building always-on agents》+《The components of agent memory》结合 Parhelion 8 题 × 24 路算子冲刺实战复盘

## 1. 已拍板的核心架构决策（D1–D4）

1. **D1 · 激进做减法（直接移除 CTMM 与 8 文件 Dossier）**：
   - 彻底移除 `cli/opsb_core/memory/`（CTMM 晶体 / 7D 签名 / 信息素 / Beta-UCB Bandit / `graph.db` / `WhisperCard`）、`cli/opsb_core/guidance/dossier.py`（8 文件卷宗）、`cli/opsb_core/commands/memory_cmd.py` 与 `/v1/memory/*` 路由，替换为极简文件优先的四层冷热记忆（`cli/opsb_core/memory_v6/`）。
   - 对旧 `config.json` 中遗留的 `collective_memory` 字段保持宽容读取不报错。
2. **D2 · 分角色运行生命周期（休眠唤醒 vs 并发池会话）**：
   - **`bench_reviewer` 与 `dreamer`**：真正的 **Event-Driven Sleep/Wake 无状态休眠体**。平时 `status="sleeping"`、`pid=None`（0 进程、0 token、0 并发）；只有 `event_inbox` 收到事件才由单活租约唤醒，一次消费合并后的事件批次后立即退出回休眠。
   - **Track-1 / Track-2 Architect 与常规实现席位**：保持**跑测试期间会话不断开（`lifecycle_mode="pooled_session"`）**，仅在 LLM `send_turn` 期间向全局 `LLMConcurrencyPool` 申请并发槽，等待 NPU 测试或空闲期间不占推理并发，彻底杜绝 24 路齐飞撞 `HTTP 429`。
3. **D3 · Phase A + B + C 一次性完整交付 `v6.0.0`**：
   - Phase A（Always-On 运行时底座：`event_inbox` / `timers` / `LLMConcurrencyPool` + 429 AIMD / `outbox_events`）
   - Phase B（四层冷热记忆：L1 指针 / L2 自由笔记 / L3 5-Pillar KB / L4 缓存锁定 `REDLINES.md` ≤25 行 + `WAR_ROOM.md` ≤60 行 + 离线 `Dreamer` 向后纠错与逐例 Pareto 挖掘）
   - Phase C（`pending_approvals` 延迟审批票据 + Parhelion.app SwiftUI 全套 v6.0 界面升级 + 清理旧包袱）
4. **D4 · 严禁直接修改 `main`**：
   - 全程在隔离集成工作树 `../parhelion-v6-int` (`feat/v6.0`) 与 5 个独立 WP worktree 中由 `codex` (`gpt-6.2-sol`) 分两波并行实施；全部测试通过并审核后再原子合入 `main`、对齐 AOCI 并发布 `v6.0.0`。

---

## 2. 子任务索引与严格文件归属矩阵（5 路零重叠）

| 波次 | 工作包 | 规格文档 | 分支 / Worktree | 独占修改/新增/删除范围 |
|---|---|---|---|---|
| **Wave 1** | **WP1** | [WP1-runtime-core.md](WP1-runtime-core.md) | `feat/v6-wp1-runtime-core` (`../parhelion-v6-wp1`) | `cli/opsb_core/agents/bus_store.py`, `cli/opsb_core/agents/concurrency_pool.py` (new), `cli/opsb_core/agents/inbox_runtime.py` (new), `cli/opsb_core/agents/outbox.py` (new), `cli/tests/test_v6_runtime_core.py` (new) |
| **Wave 1** | **WP2** | [WP2-memory-dreamer.md](WP2-memory-dreamer.md) | `feat/v6-wp2-memory-dreamer` (`../parhelion-v6-wp2`) | **DELETE** `cli/opsb_core/memory/*`, `cli/opsb_core/guidance/dossier.py`, `cli/opsb_core/commands/memory_cmd.py`, 旧 CTMM/dossier 专属测试；**NEW** `cli/opsb_core/memory_v6/*` (`__init__.py`, `redlines.py`, `war_room.py`, `notes.py`, `dreamer.py`), `cli/opsb_core/commands/dream_cmd.py`, `cli/tests/test_v6_memory_and_dreamer.py`；**EDIT** `cli/opsb_core/config.py`, `cli/opsb_core/cli_app.py`, `cli/opsb_core/drivers/base.py`, `cli/opsb_core/drivers/brief.py`, `cli/opsb_core/drivers/startup_pack.py`, `cli/opsb_core/guidance/__init__.py`, `cli/opsb_core/guidance/cards.py`, `cli/opsb_core/guidance/monitor.py`, `cli/opsb_core/guidance/scout.py`, `cli/opsb_core/ledger/auto.py`, `cli/opsb_core/ledger/handoff.py`, `cli/opsb_core/ledger/seed.py`, `cli/opsb_core/ledger/note.py`, `cli/opsb_core/daemon/hot_reload.py`, 受影响旧测试 (`test_guidance_cards.py`, `test_guidance_scout.py`, `test_v5_radar_brief.py`, `test_v5_1_aux_workers.py`, `scheduler/tests/test_v5_4_track_c.py`) |
| **Wave 1** | **WP5** | [WP5-swiftui-always-on.md](WP5-swiftui-always-on.md) | `feat/v6-wp5-swiftui` (`../parhelion-v6-wp5`) | **100% Swift**：`Sources/Parhelion/Domain/AlwaysOnModels.swift` (new), `Sources/Parhelion/Domain/AgentMeshModels.swift`, `Sources/Parhelion/Domain/AgentWorkerModels.swift`, `Sources/Parhelion/Core/DaemonClient+AlwaysOn.swift` (new), `Sources/Parhelion/Features/AgentMesh/AlwaysOnPanelsView.swift` (new), `Sources/Parhelion/Features/AgentMesh/AgentMeshView.swift`, `Sources/Parhelion/Features/AgentMesh/AgentMeshInspectorView.swift`, `Sources/Parhelion/Features/AgentMesh/AgentMeshNodeCards.swift`, `Sources/Parhelion/Features/NpuMonitor/SubmissionQueueView.swift`, `Tests/ParhelionTests/AlwaysOnDecodingTests.swift` (new) |
| **Wave 2** | **WP3** | [WP3-always-on-manager.md](WP3-always-on-manager.md) | `feat/v6-wp3-always-on-manager` (`../parhelion-v6-wp3`) | `cli/opsb_core/agents/manager.py`, `cli/opsb_core/agents/sprint.py`, `cli/opsb_core/agents/seat_plan.py`, `cli/opsb_core/agents/blackboard.py`, `cli/opsb_core/agents/event_hub.py`, `cli/opsb_core/agents/event_sources.py`, `cli/tests/test_v6_always_on_manager.py` (new) |
| **Wave 2** | **WP4** | [WP4-mcp-daemon.md](WP4-mcp-daemon.md) | `feat/v6-wp4-mcp-daemon` (`../parhelion-v6-wp4`) | `cli/opsb_core/daemon/server.py`, `cli/opsb_core/daemon/agent_routes.py`, `cli/opsb_core/mcp/handlers_board.py`, `cli/opsb_core/mcp/handlers_bench.py`, `cli/opsb_core/mcp/handlers_ledger.py`, `cli/opsb_core/mcp/handlers_agents.py`, `cli/opsb_core/mcp/schemas.py`, `cli/opsb_core/mcp/tools.py`, `cli/tests/test_v6_mcp_and_daemon.py` (new), 以及相关测试 (`test_mcp_server.py`, `test_ledger_tools.py`, `test_v5_8_concise_tool_names.py`) |

> **为什么分 2 波并行？**
> - **Wave 1（WP1 + WP2 + WP5 三路并发）**：彼此零代码依赖，各自在独立 worktree 中完成并通过完整单测，然后无冲突合入 `feat/v6.0`。
> - **Wave 2（WP3 + WP4 两路并发）**：直接从合入 Wave 1 后的 `feat/v6.0` 切出，直接调用**真实的** WP1 运行时模块与 WP2 `memory_v6` 模块，无需任何 mock 桩，端到端真实跑通全量测试！

---

## 3. 锁定跨包接口契约（严格遵守，禁止擅改签名）

### 契约 A：WP1 → WP3 / WP4（Runtime Core）

1. **`cli/opsb_core/agents/concurrency_pool.py`**:
   - 常量：`P0_CRITICAL = 0`, `P1_REVIEWER = 1`, `P2_ARCHITECT = 2`, `P3_DREAMER = 3`。
   - 类 `LLMConcurrencyPool(default_limit: int = 6, min_limit: int = 1, recovery_window_sec: float = 300.0, base_backoff_sec: float = 15.0, max_backoff_sec: float = 180.0, hard_fault_threshold: int = 3)`:
     - `acquire(driver: str, model: str = "", *, priority: int = P2_ARCHITECT, agent_id: str = "", cancel_event: threading.Event | None = None, timeout: float | None = None) -> PoolLease`（支持 `with pool.acquire(...) as lease:` 上下文管理；等待期间可被 `cancel_event` 中断）。
     - `on_rate_limit(driver: str, model: str = "", *, reason: str = "") -> dict[str, Any]`：执行 AIMD 减半（最小 `min_limit`）+ 指数退避，返回 `{"key", "new_limit", "cooldown_sec", "consecutive_at_min", "hard_fault": bool}`。
     - `on_success(driver: str, model: str = "") -> None`：重置连续失败计数，若满 `recovery_window_sec` 则 `+1` 爬升至 `max_limit`。
     - `set_limit(driver: str, model: str, limit: int) -> None`
     - `snapshot() -> dict[str, Any]`：返回 `{"total_active": int, "total_queued": int, "total_limit": int, "buckets": [{"key", "driver", "model", "active", "queued", "limit", "max_limit", "cooldown_remaining_sec", "rate_limit_hits"}]}`。

2. **`cli/opsb_core/agents/inbox_runtime.py`**:
   - `reviewer_inbox_key(problem: str) -> str` -> `f"reviewer:{problem}"`
   - `dreamer_inbox_key(problem: str) -> str` -> `f"dreamer:{problem}"`
   - `enqueue_event(store: AgentBusStore, inbox_key: str, event_type: str, payload: dict[str, Any] | None = None, *, dedup_key: str | None = None) -> dict[str, Any]`
   - `claim_batch(store: AgentBusStore, inbox_key: str, lease_owner: str, *, lease_sec: float = 300.0, limit: int = 20) -> list[dict[str, Any]]`（原子单活租约：同一 `inbox_key` 若已被未过期租约占用返回 `[]`；否则合并领取该收件箱全部 `pending` 事件！）
   - `complete_batch(store: AgentBusStore, event_ids: list[int], lease_owner: str) -> int`
   - `fail_batch(store: AgentBusStore, event_ids: list[int], lease_owner: str, *, error: str = "", requeue: bool = False) -> int`
   - `pending_inboxes(store: AgentBusStore) -> list[str]`（返回当前存在 `pending` 事件且无活跃租约的 `inbox_key` 列表）
   - `schedule_timer(store: AgentBusStore, target_inbox: str, event_type: str, *, delay_sec: float, interval_sec: float = 0.0, payload: dict[str, Any] | None = None, created_by: str = "platform", dedup_key: str | None = None) -> dict[str, Any]`
   - `cancel_timer(store: AgentBusStore, timer_id: str) -> bool`
   - `list_timers(store: AgentBusStore, *, status: str | None = "armed", limit: int = 50) -> list[dict[str, Any]]`
   - `fire_due_timers(store: AgentBusStore, *, now: float | None = None) -> list[dict[str, Any]]`（到期写入 `event_inbox`；周期 timer 自动推进 `fire_at` 重装，单次 timer 置 `fired`）。

3. **`cli/opsb_core/agents/outbox.py`**:
   - `OUTBOX_CATEGORIES = ("GO_SUBMITTED", "OFFICIAL_RECEIPT", "ESCAPE_DETECTED", "DEFERRED_APPROVAL", "PROVIDER_DEGRADED", "STAGNATION_HANDOFF")`
   - `emit_outbox(store: AgentBusStore, category: str, title: str, body: str, *, problem: str = "", severity: str = "info", meta: dict[str, Any] | None = None, dedup_key: str | None = None) -> dict[str, Any] | None`（非白名单分类静默丢弃返回 `None`；重复 `dedup_key` 幂等返回既有记录并标 `deduplicated=True`）
   - `list_outbox(store: AgentBusStore, *, since_seq: int = 0, unacked_only: bool = False, limit: int = 40) -> list[dict[str, Any]]`
   - `ack_outbox(store: AgentBusStore, seqs: list[int] | None = None, *, ack_all: bool = False) -> int`
   - `create_approval(store: AgentBusStore, *, problem: str, sha: str, action: str, risk_code: str, summary: str, requested_by: str = "", options: list[str] | None = None, meta: dict[str, Any] | None = None, inbox_key: str = "") -> dict[str, Any]`
   - `list_approvals(store: AgentBusStore, *, status: str | None = "pending", problem: str | None = None, limit: int = 40) -> list[dict[str, Any]]`
   - `get_approval(store: AgentBusStore, approval_id: str) -> dict[str, Any] | None`
   - `resolve_approval(store: AgentBusStore, approval_id: str, decision: str, *, decided_by: str = "admin", note: str = "") -> dict[str, Any]`

### 契约 B：WP2 → WP3 / WP4（4-Layer Memory & Dreamer）

1. **`cli/opsb_core/memory_v6/redlines.py`**:
   - `MAX_LINES = 25`
   - `read_redlines(workspace: Path | str) -> str`（永远返回 ≤25 行、字节级稳定的全局静态红线卡）
   - `ensure_redlines_file(workspace: Path | str) -> Path`
2. **`cli/opsb_core/memory_v6/war_room.py`**:
   - `MAX_LINES = 60`
   - `war_room_path(workspace: Path | str, problem: str) -> Path`
   - `build_pareto_envelope(workspace: Path | str, problem: str) -> dict[str, Any]` -> `{"problem", "cases": [{"case", "best_sha", "best_us", "tbest_us", "ratio"}], "unique_winners": list[str], "split_opportunity": bool}`
   - `refresh_war_room(workspace: Path | str, problem: str, *, active_tracks: list[str] | None = None, verified_facts: list[str] | None = None, refuted: list[str] | None = None) -> dict[str, Any]` -> `{"path", "text", "line_count", "pareto", "updated": bool}`
   - `read_war_room(workspace: Path | str, problem: str) -> str`（自动确保 ≤60 行）
3. **`cli/opsb_core/memory_v6/notes.py`**:
   - `append_note(workspace: Path | str, problem: str, seat: str, body: str, *, tag: str = "") -> Path`
   - `read_notes(workspace: Path | str, problem: str, *, max_bytes: int = 12000) -> list[dict[str, Any]]`
4. **`cli/opsb_core/memory_v6/dreamer.py`**:
   - `run_dream(workspace: Path | str, problem: str, *, reason: str = "manual", trigger_meta: dict[str, Any] | None = None) -> dict[str, Any]` -> `{"ok": True, "problem", "reason", "refuted_count", "pareto_winners", "split_opportunity", "war_room_lines", "kb_drafts_created", "changed": bool, "summary": str}`
   - `last_dream_meta(workspace: Path | str, problem: str) -> dict[str, Any] | None`

### 契约 C：WP3 / WP4 ↔ WP5（Daemon HTTP & Hot Mesh JSON 契约）

1. **Hot Mesh (`GET /v1/agents` & SSE `agent_mesh`)** 增量向后兼容字段：
   - 顶层新增可选字段：
     - `"concurrency_pool"`: `{"total_active": int, "total_queued": int, "total_limit": int, "buckets": [{"key", "driver", "model", "active", "queued", "limit", "max_limit", "cooldown_remaining_sec", "rate_limit_hits"}]}`
     - `"outbox_unacked_count"`: `int`
     - `"pending_approvals_count"`: `int`
   - 每个 `external_workers[]` 新增可选字段：
     - `"lifecycle_mode"`: `"sleep_wake"` | `"pooled_session"`
     - `"status"` 支持新枚举值：`"sleeping"`、`"queued"`
2. **Daemon HTTP 新增路由（统一返回 JSON，兼容 `X-Opsb-Token`）**：
   - `GET /v1/outbox?since_seq=0&unacked_only=1&limit=40` -> `{"ok": true, "events": [...], "unacked_count": int, "latest_seq": int}`
   - `POST /v1/outbox/ack` (`{"seqs": [1,2]}` 或 `{"ack_all": true}`) -> `{"ok": true, "acked": int}`
   - `GET /v1/approvals?status=pending&problem=` -> `{"ok": true, "approvals": [...], "pending_count": int}`
   - `POST /v1/approvals/<approval_id>/resolve` (`{"decision": "APPROVE"|"REJECT", "note": ""}`) -> `{"ok": true, "approval": {...}}`
   - `GET /v1/war-room?problem=<Op>` -> `{"ok": true, "problem": str, "redlines": str, "war_room": str, "redlines_lines": int, "war_room_lines": int, "pareto": {...}, "last_dream_at": str}`
   - `POST /v1/dream` (`{"problem": "<Op>", "reason": "manual"}`) -> `{"ok": true, "dream": {...}}`
   - `GET /v1/timers` / `POST /v1/timers` -> `{"ok": true, "timers": [...]}`

---

## 4. 全量验收与发布清单（v6.0.0, build 75）

1. Python 全量测试 (`pytest cli/tests scheduler/tests`) 100% 通过，零遗留 `opsb_core.memory` 或 `guidance.dossier` 导入。
2. Swift Release 构建与测试 (`swift test -c release`) 100% 通过，零编译告警。
3. 真实入口验证：`./cli/opsb mcp list-tools --json` 全部精简工具名且无 `parhelion_` 前缀；`./cli/opsb dream --help` 可直接从仓库外执行。
4. 版本同步：`cli/opsb_core/__init__.py` → `6.0.0`，`scripts/bundle_app.sh` → `6.0.0` (build `75`)，`docs/v4/RELEASE-NOTES.md` 补充 `v6.0.0` 发布说明。
5. 快进合入 `main`，完整对齐 AOCI (`aoci_maintain` -> `Verify` / `Check` / `Guide`)，构建安装 `/Applications/Parhelion.app` + 打包 DMG，打 tag `v6.0.0` 并推送发布。
