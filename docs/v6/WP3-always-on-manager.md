# WP3：Always-On Worker 生命周期（休眠 Reviewer/Dreamer、并发池 Architect、AIMD 429 与缓存安全注入）

> 归属主计划：[00-MASTER-PLAN.md](00-MASTER-PLAN.md) · 波次：Wave 2（依赖 WP1 + WP2 合入 `feat/v6.0`）· 分支：`feat/v6-wp3-always-on-manager`

## 1. 目标

将 `AgentMeshManager` 升级为真正的 Always-On 事件驱动编排引擎：
1. **`bench_reviewer` 零空转休眠唤醒**：平时 `status="sleeping"`（0 进程、0 token、0 并发），由 `event_inbox("reviewer:<problem>")` 单活租约 + 事件合并驱动单次 Run，完成后立即回收进程回到 `sleeping`。
2. **Track-1 / Track-2 Architect 保持会话 + 并发池排队**：跑测试期间会话不断开（`lifecycle_mode="pooled_session"`），每次 `send_turn` 受 `LLMConcurrencyPool`（`P2_ARCHITECT`）并发上限调度，排队期间显示 `status="queued"`。
3. **429 AIMD 自愈替代一刀切停机**：单次 429 调用 `pool.on_rate_limit()` 降并发并退避重排当前回合，不杀席位、不熔断整条驱动；仅鉴权/余额故障或退避到底仍连续失败才硬暂停并向 Outbox 发 `PROVIDER_DEGRADED`。
4. **缓存最优黑板注入**：将动态未读黑板增量移至 prompt **尾部**，确保前缀 `System + Tools + REDLINES.md + WAR_ROOM.md` 跨 turn 100% 稳定吃满 Prompt Caching。
5. **自动驱动 `Dreamer` 与 Quiet Outbox**：回执/逃逸/停滞自动投递 `event_inbox("dreamer:<problem>")` 并按白名单向 `outbox_events` 发高信号告警。

## 2. 独占文件范围（严禁修改范围外文件）

- 修改：`cli/opsb_core/agents/manager.py`
- 修改：`cli/opsb_core/agents/sprint.py`
- 修改：`cli/opsb_core/agents/seat_plan.py`
- 修改：`cli/opsb_core/agents/blackboard.py`
- 修改：`cli/opsb_core/agents/event_hub.py`
- 修改：`cli/opsb_core/agents/event_sources.py`
- 新增：`cli/tests/test_v6_always_on_manager.py`

## 3. 详细规格

### 3.1 `cli/opsb_core/agents/manager.py`
1. **全局 `LLMConcurrencyPool` 集成**：
   - `AgentMeshManager.__init__` 持有 `self.concurrency_pool = LLMConcurrencyPool(...)`（从 `config.always_on` 读默认上限与 AIMD 参数，测试可注入自定义 pool）。
   - `_WorkerRunner._run_turns`：
     - 进入 `adapter.send_turn` 前：先将 agent 状态更新为 `"queued"`，通过 `with self.concurrency_pool.acquire(driver, model, priority=P2_ARCHITECT, agent_id=self.agent_id, cancel_event=self._stop_flag):` 获取槽位，拿到槽位后更新为 `"working"` 再调用 `send_turn`；
     - 正常返回后调用 `self.concurrency_pool.on_success(driver, model)`；
     - 捕获 429/rate-limit 错误（区分 `RATE_LIMIT_FAULT` 与 `AUTH_OR_QUOTA_FAULT`）时：调用 `res = self.concurrency_pool.on_rate_limit(driver, model, reason=err_s)`；若 `not res["hard_fault"]`，不置 `status="error"`、不杀进程，而是将当前 `(prompt, squad_turn)` 放回队头等待退避后自动重试（单回合最多自动重试 3 次）！仅 `hard_fault=True` 或鉴权/余额彻底耗尽才调用 `suspend_driver` 并向 Outbox 写 `PROVIDER_DEGRADED`（按 `dedup_key` 每故障窗口只告警一次）。
2. **缓存最优黑板注入（Static-First, Dynamic-Last）**：
   - 将 `_run_turns` 中的 `prompt = f"{updates}\n\n{prompt}"` 改为 `prompt = f"{prompt}\n\n{updates}"`（当 `prompt == BOARD_SYNC_PROMPT` 时同理保持固定提示在前、增量附后），避免动态更新破坏前缀缓存。
3. **`bench_reviewer` Sleep/Wake Inbox 消费者**：
   - 当 `role_label in REVIEWER_ROLES` 且 `always_on.reviewer_sleep_wake` 开启（默认 `True`）时：
     - `spawn_agent` 不启动常驻 `_WorkerRunner` 进程，只登记 `agents` 行：`status="sleeping"`, `lifecycle_mode="sleep_wake"`, `pid=None`, `pgid=None`（如果携带了非空初始 `task`，可写入一条 `INITIAL_BRIEF` 事件进 `event_inbox("reviewer:<problem>")` 或直接待命，确保无待办事件时绝对零进程、零 token）。
     - `AgentMeshManager` 提供轻量事件派发方法 `process_pending_inboxes(ws)`（同时在 `board_post`、`deliver_judgements` 与后台守护 tick 自动唤醒）：
       - 对每个 `reviewer:<problem>`：用 `inbox_runtime.claim_batch(store, inbox_key, lease_owner=agent_id)` 原子领取合并后的全部待处理事件；
       - 在后台线程中以 `P1_REVIEWER` 优先级向 `self.concurrency_pool` 申请槽位；
       - 构造包含 L4 `REDLINES.md` + `WAR_ROOM.md` + 本批合并事件摘要的一次性 prompt，创建临时 adapter 跑完单次 Run，立即调用 `adapter.stop()` 销毁进程，写回 `status="sleeping", pid=None, pgid=None`，并调用 `inbox_runtime.complete_batch(...)`。
       - 若运行中发生异常则 `fail_batch(..., requeue=is_rate_limit)` 并保证清理进程与租约，绝不泄漏僵尸进程。
4. **Sleep-Time `Dreamer` 触发与执行**：
   - `process_pending_inboxes(ws)` 同时消费 `dreamer:<problem>` 事件（在 `P3_DREAMER` 优先级槽或独立低开销线程执行 `memory_v6.dreamer.run_dream(ws, problem, reason=...)`）。
   - 当 `dream_res["changed"]` 为真或发现 `split_opportunity=True` / `refuted_count > 0` 时，自动向本题黑板发一条简洁 `[INSIGHT]` 摘要通知双轨 Architect（不发 Outbox 噪音）。
   - 遇到 `DRIFT_ALERT` 回执、线上逃逸或停滞（`no_gain_streak >= dreamer_no_gain_threshold`）时，自动 `enqueue_event` 到 `dreamer:<problem>`。
5. **Quiet Outbox 自动对接**：
   - `deliver_judgements` 收到新官方回执时：
     - 照常发黑板 `[RECEIPT]` 并投递 `JUDGE_RECEIPT` 到 `reviewer:<problem>`；
     - 同步调用 `outbox.emit_outbox(store, "OFFICIAL_RECEIPT", ..., dedup_key=f"outbox:receipt:{sid}")`；
     - 若判定为 WA/RE/TLE/CE 逃逸，同时调用 `outbox.emit_outbox(store, "ESCAPE_DETECTED", ..., dedup_key=f"outbox:escape:{sid}")` 并投递 `ESCAPE` 到 `reviewer:<problem>` 和 `dreamer:<problem>`；
     - 若命中停滞窗，调用 `outbox.emit_outbox(store, "STAGNATION_HANDOFF", ...)`。
6. **Hot Mesh 投影 (`build_hot_mesh`)**：
   - 按 `00-MASTER-PLAN.md` 契约 C.1 输出 `concurrency_pool`、`outbox_unacked_count`、`pending_approvals_count` 及每个 worker 的 `lifecycle_mode`。
   - 清理 `manager.py` 中任何残留的 `dossier` 引用。

### 3.2 `cli/opsb_core/agents/blackboard.py`
- 在 `post_board_message` 中：
  - 当新消息（非去重）的 `scope != "global"` 且 `tag in ("SUBMIT_REQ", "RECEIPT", "ESCAPE")` 时，自动调用 `inbox_runtime.enqueue_event(store, reviewer_inbox_key(scope), tag, payload=..., dedup_key=f"board:{seq}:reviewer")`；
  - 若 `tag == "ESCAPE"` 或 (`tag == "RECEIPT"` 且 `meta.get("drift_alerts")`)，同时投递给 `dreamer_inbox_key(scope)`。

### 3.3 `cli/opsb_core/agents/sprint.py` & `seat_plan.py`
- `bench_reviewer` 席位明确设置 `lifecycle_mode="sleep_wake"`；Track-1 / Track-2 Architect 保持 `lifecycle_mode="pooled_session"`。
- 停滞换席（`_replace_seats`）前先触发一次 `dreamer.run_dream` 刷新 `WAR_ROOM.md`，让接手的新席位开局就看到纠错后的最新作战图与 Pareto 表。
- 避免将 `status="sleeping"` 的 `bench_reviewer` 误判为已死亡席位而重复 spawn！

### 3.4 `cli/opsb_core/agents/event_hub.py` & `event_sources.py`
- 新增 `"outbox"` 和 `"approvals"` 两种事件源（`normalize_sources` 兼容默认与显式指定），支持主控通过 `wait(sources=["outbox", "approvals"])` 零噪音订阅关键告警与延迟审批！

## 4. 验收测试

- 新增 `cli/tests/test_v6_always_on_manager.py`，验证：
  1. `bench_reviewer` 启动后保持 `sleeping` 且 0 adapter 进程；连发 2 条 `SUBMIT_REQ` 被合并为单次 Run，完成后立即 `adapter.stop()` 并回到 `sleeping`；
  2. 两个 Architect 并发提交 turn 时会话保持复用，同时严格受 `LLMConcurrencyPool(default_limit=1)` 串行排队，且 `P1_REVIEWER` 插队优先于 `P2_ARCHITECT`；
  3. 模拟 429 错误触发 AIMD 限流降半并自动重试成功，不触发 `suspend_driver`；连续鉴权/极限失败才触发 `PROVIDER_DEGRADED` Outbox；
  4. 动态黑板未读注入位于 prompt 尾部；
  5. `deliver_judgements` 正确产出 `OFFICIAL_RECEIPT` / `ESCAPE_DETECTED` Outbox 事件并唤醒 `dreamer`；
  6. `build_hot_mesh` 包含 `concurrency_pool`、`outbox_unacked_count`、`pending_approvals_count`、`lifecycle_mode`。
- 运行 `pytest cli/tests/test_v6_always_on_manager.py cli/tests/test_agent_mesh_bus.py cli/tests/test_v5_7_blackboard_and_reviewer_gate.py cli/tests/test_sprint_seats_p26.py cli/tests/test_event_hub.py`，100% 通过。
