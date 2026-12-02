# WP1：Always-On 运行时存储底座（Event Inbox / Timers / Concurrency Pool / Quiet Outbox / Deferred Approvals）

> 归属主计划：[00-MASTER-PLAN.md](00-MASTER-PLAN.md) · 波次：Wave 1 · 分支：`feat/v6-wp1-runtime-core`

## 1. 目标

在 `agent_bus.db` 中幂等扩展 4 张 Always-On 核心表，并实现 3 个高内聚、零外部依赖（纯 Python 标准库）的运行时核心模块，为 WP3（Always-On Manager）与 WP4（MCP & Daemon 路由）提供严格锁定的持久化原语与并发控制引擎。

## 2. 独占文件范围（严禁修改范围外文件）

- 修改：`cli/opsb_core/agents/bus_store.py`
- 新增：`cli/opsb_core/agents/concurrency_pool.py`
- 新增：`cli/opsb_core/agents/inbox_runtime.py`
- 新增：`cli/opsb_core/agents/outbox.py`
- 新增：`cli/tests/test_v6_runtime_core.py`

## 3. 详细规格

### 3.1 `cli/opsb_core/agents/bus_store.py`
在现有 `_SCHEMA_SQL` 与 `_init_db()` 中幂等新增以下 4 张表及索引（并补充 `agents.lifecycle_mode TEXT NOT NULL DEFAULT 'pooled_session'` 列迁移），不破坏既有 `agents`、`messages`、`board_messages`、`board_cursors` 全部行为与测试：
1. `event_inbox`：
   - 列：`id INTEGER PRIMARY KEY AUTOINCREMENT`, `inbox_key TEXT NOT NULL`, `event_type TEXT NOT NULL`, `dedup_key TEXT`, `payload_json TEXT NOT NULL DEFAULT '{}'`, `status TEXT NOT NULL DEFAULT 'pending'`, `lease_owner TEXT NOT NULL DEFAULT ''`, `lease_until REAL NOT NULL DEFAULT 0`, `error TEXT NOT NULL DEFAULT ''`, `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`, `epoch REAL NOT NULL`。
   - 索引：`idx_event_inbox_key_status (inbox_key, status, id)`、`UNIQUE idx_event_inbox_dedup (dedup_key)`。
2. `timers`：
   - 列：`timer_id TEXT PRIMARY KEY`, `workspace TEXT NOT NULL DEFAULT ''`, `target_inbox TEXT NOT NULL`, `event_type TEXT NOT NULL`, `payload_json TEXT NOT NULL DEFAULT '{}'`, `fire_at REAL NOT NULL`, `interval_sec REAL NOT NULL DEFAULT 0`, `status TEXT NOT NULL DEFAULT 'armed'`, `created_by TEXT NOT NULL DEFAULT 'platform'`, `dedup_key TEXT`, `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`。
   - 索引：`idx_timers_status_fire (status, fire_at)`、`UNIQUE idx_timers_dedup (dedup_key)`。
3. `outbox_events`：
   - 列：`seq INTEGER PRIMARY KEY AUTOINCREMENT`, `severity TEXT NOT NULL DEFAULT 'info'`, `category TEXT NOT NULL`, `problem TEXT NOT NULL DEFAULT ''`, `title TEXT NOT NULL`, `body TEXT NOT NULL`, `meta_json TEXT NOT NULL DEFAULT '{}'`, `dedup_key TEXT`, `acknowledged_at TEXT NOT NULL DEFAULT ''`, `created_at TEXT NOT NULL`, `epoch REAL NOT NULL`。
   - 索引：`idx_outbox_ack_seq (acknowledged_at, seq)`、`UNIQUE idx_outbox_dedup (dedup_key)`。
4. `pending_approvals`：
   - 列：`approval_id TEXT PRIMARY KEY`, `problem TEXT NOT NULL`, `sha TEXT NOT NULL DEFAULT ''`, `action TEXT NOT NULL`, `risk_code TEXT NOT NULL`, `summary TEXT NOT NULL`, `options_json TEXT NOT NULL DEFAULT '["APPROVE","REJECT"]'`, `meta_json TEXT NOT NULL DEFAULT '{}'`, `requested_by TEXT NOT NULL DEFAULT ''`, `inbox_key TEXT NOT NULL DEFAULT ''`, `status TEXT NOT NULL DEFAULT 'pending'`, `decision TEXT NOT NULL DEFAULT ''`, `decided_by TEXT NOT NULL DEFAULT ''`, `note TEXT NOT NULL DEFAULT ''`, `created_at TEXT NOT NULL`, `decided_at TEXT NOT NULL DEFAULT ''`, `epoch REAL NOT NULL`。
   - 索引：`idx_approvals_status (status, epoch)`。

在 `AgentBusStore` 上暴露轻量事务友好的低层读写方法，供 `inbox_runtime.py` 与 `outbox.py` 调用（或通过 `self._lock` + `self._connect()` 保持线程安全与 WAL 一致）。

### 3.2 `cli/opsb_core/agents/concurrency_pool.py`
实现全局按 `(driver, model)` 分桶的 LLM 并发池 `LLMConcurrencyPool`：
- 优先级常量：`P0_CRITICAL = 0`, `P1_REVIEWER = 1`, `P2_ARCHITECT = 2`, `P3_DREAMER = 3`。
- 使用 `threading.Condition` + `heapq` 优先队列实现严格公平的优先级调度（同优先级 FIFO）。
- `acquire(driver, model="", *, priority=P2_ARCHITECT, agent_id="", cancel_event=None, timeout=None) -> PoolLease`：
  - 返回支持 `with` 上下文管理器和显式 `.release()` 的 `PoolLease`（幂等释放）。
  - 若该桶处于 429 退避期（`now < cooldown_until`），阻塞等待直至退避结束且有空槽。
  - 若 `cancel_event` 被置位或超时，立刻从队列摘除并抛出 `TimeoutError` / `InterruptedError`，绝不泄漏槽位。
- **AIMD 429 控制器**：
  - `on_rate_limit(driver, model="", *, reason="")`：将当前有效 `limit = max(min_limit, limit // 2)`，按指数退避设置 `cooldown_until = now + min(max_backoff_sec, base_backoff_sec * (2 ** min(hits-1, 4)))`；若已在 `min_limit` 下连续失败达 `hard_fault_threshold`（默认 3），返回 `hard_fault=True`，否则 `hard_fault=False`。
  - `on_success(driver, model="")`：清零连续失败计数；若当前 `limit < max_limit` 且距上次限流已超过 `recovery_window_sec`（默认 300s），则 `limit += 1`。
  - 允许通过可选 `clock: Callable[[], float]` 注入时钟，便于单测确定性验证退避与 AIMD 恢复。
- `snapshot()` 严格遵循 `00-MASTER-PLAN.md` 契约 A.1 返回格式。

### 3.3 `cli/opsb_core/agents/inbox_runtime.py`
严格实现 `00-MASTER-PLAN.md` 契约 A.2 全部函数：
- `enqueue_event`：`dedup_key` 命中已存在行时不重复插入，返回 `{"id", "deduplicated": True, ...}`。
- `claim_batch`：在 `BEGIN IMMEDIATE` 事务中先释放过期租约（`status='leased' AND lease_until <= now` 重置为 `'pending'`）；检查同一 `inbox_key` 是否已有未过期 `leased` 行，若有则立刻返回 `[]`（严格单活租约！）；否则将该 `inbox_key` 下全部 `pending` 行（按 `id ASC`，最多 `limit` 条）原子标记为 `status='leased', lease_owner=..., lease_until=now+lease_sec` 并返回列表（实现天然事件合并 Coalescing）。
- `complete_batch` / `fail_batch`（支持 `requeue=True` 回到 `pending`）/ `pending_inboxes`。
- `schedule_timer` / `cancel_timer` / `list_timers` / `fire_due_timers`：按 `now` 扫描 `status='armed' AND fire_at <= now`，原子写入 `event_inbox` 并更新 timer 状态（`interval_sec > 0` 则推进 `fire_at = now + interval_sec`，否则 `status='fired'`）。

### 3.4 `cli/opsb_core/agents/outbox.py`
严格实现 `00-MASTER-PLAN.md` 契约 A.3 全部函数：
- `OUTBOX_CATEGORIES = ("GO_SUBMITTED", "OFFICIAL_RECEIPT", "ESCAPE_DETECTED", "DEFERRED_APPROVAL", "PROVIDER_DEGRADED", "STAGNATION_HANDOFF")`。
- `emit_outbox`：严格默认静默——不在白名单中的 category 直接返回 `None` 不落盘；命中 `dedup_key` 幂等返回旧行。
- `create_approval`：生成 `apr-<10hex>` ID，写入 `pending_approvals`，并自动调用 `emit_outbox(..., category="DEFERRED_APPROVAL", dedup_key=f"outbox:approval:{approval_id}")`。
- `resolve_approval`：校验 `decision` 归一化为 `"APPROVE"` 或 `"REJECT"`（或 `options` 中允许的值），状态从 `pending` 原子流转为 `approved`/`rejected`（重复 resolve 返回已决结果不报错），自动 ack 对应的 Outbox 条目，并将 `APPROVAL_RESOLVED` 事件推入 `inbox_key`（若为空则默认 `reviewer:<problem>`）的 `event_inbox`！

## 4. 验收测试

- 新增 `cli/tests/test_v6_runtime_core.py`，完整覆盖上述 4 个模块的边界与并发场景。
- 在本 worktree 运行 `pytest cli/tests/test_v6_runtime_core.py cli/tests/test_agent_mesh_bus.py cli/tests/test_v5_7_blackboard_and_reviewer_gate.py`，全部 100% 通过。
