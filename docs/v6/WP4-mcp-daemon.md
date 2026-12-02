# WP4：MCP 工具面、Deferred Approvals 延迟审批协议、Daemon HTTP 路由与 Outbox API

> 归属主计划：[00-MASTER-PLAN.md](00-MASTER-PLAN.md) · 波次：Wave 2（依赖 WP1 + WP2 合入 `feat/v6.0`）· 分支：`feat/v6-wp4-mcp-daemon`

## 1. 目标

完成面向 Agent（MCP）和面向 Parhelion.app（Daemon HTTP）的完整 v6.0 接口层，并彻底清理旧 `/v1/memory/*` CTMM 路由与 `handlers_ledger.py` 中的 CTMM 残留：
1. **Deferred Approvals（延迟审批票据）**：高风险门控决策（覆盖逃逸锁、动用最后配额/收官预留、高漂移告警强交、`latest` 缺回滚目标等）自动挂起为可交互 `approval_id`，不阻塞调用者；审批落盘后通过 `Event Inbox` 自动续跑。
2. **Daemon HTTP v6 路由**：`/v1/outbox`、`/v1/approvals`、`/v1/war-room`、`/v1/dream`、`/v1/timers`，并在 `daemon/server.py` 后台循环定期触发 `fire_due_timers` 与 `process_pending_inboxes`。
3. **精简 MCP 工具面**：全部保持无 `parhelion_` 前缀的简洁命名，新增 `outbox`、`approval`、`war_room`、`timer` 四个精简工具（并保持 `TOOL_ALIASES` 旧别名兼容）。

## 2. 独占文件范围（严禁修改范围外文件）

- 修改：`cli/opsb_core/daemon/server.py`
- 修改：`cli/opsb_core/daemon/agent_routes.py`
- 修改：`cli/opsb_core/mcp/handlers_board.py`
- 修改：`cli/opsb_core/mcp/handlers_bench.py`
- 修改：`cli/opsb_core/mcp/handlers_ledger.py`
- 修改：`cli/opsb_core/mcp/handlers_agents.py`
- 修改：`cli/opsb_core/mcp/schemas.py`
- 修改：`cli/opsb_core/mcp/tools.py`
- 新增：`cli/tests/test_v6_mcp_and_daemon.py`
- 按需更新受工具数/CTMM 移除影响的测试：`cli/tests/test_mcp_server.py`, `cli/tests/test_ledger_tools.py`, `cli/tests/test_v5_8_concise_tool_names.py`

## 3. 详细规格

### 3.1 `cli/opsb_core/daemon/server.py`
- **移除**所有 `/v1/memory/overview`、`/v1/memory/crystals`、`/v1/memory/decay`、`/v1/memory/crystals/<id>/refute` 路由及其 `opsb_core.memory` 导入。
- 在 daemon 后台维护线程中每 ~5 秒安全调用：
  1. `inbox_runtime.fire_due_timers(store)`（触发到期定时器写入收件箱）；
  2. 若 `agent_mesh` 存在 `process_pending_inboxes`，触发待处理收件箱唤醒（兼容 WP3 合入前后，用 `getattr` 保护）。
- 热流帧（`build_hot_frame`）透传 `agent_mesh` 中已有的 `concurrency_pool`、`outbox_unacked_count`、`pending_approvals_count`（无需额外扫盘）。

### 3.2 `cli/opsb_core/daemon/agent_routes.py`
严格按 `00-MASTER-PLAN.md` 契约 C.2 实现 7 条 HTTP 路由：
- `GET /v1/outbox` (`since_seq`, `unacked_only`, `limit`) -> `{"ok": True, "events": [...], "unacked_count": int, "latest_seq": int}`
- `POST /v1/outbox/ack` (`seqs` / `ack_all`) -> `{"ok": True, "acked": int}`
- `GET /v1/approvals` (`status`, `problem`, `limit`) -> `{"ok": True, "approvals": [...], "pending_count": int}`
- `POST /v1/approvals/<approval_id>/resolve` (`decision`, `note`, `decided_by`) -> 调用 `outbox.resolve_approval(...)`；若 `decision == "APPROVE"` 且该审批动作是 `reviewer_gate_submit`，执行完 resolve 后同时触发 `process_pending_inboxes`（如果已挂载），返回 `{"ok": True, "approval": ...}`。
- `GET /v1/war-room?problem=<Op>` -> 返回 `redlines`, `war_room`, `redlines_lines`, `war_room_lines`, `pareto`, `last_dream_at`。
- `POST /v1/dream` (`problem`, `reason`) -> 调用 `memory_v6.dreamer.run_dream(ws, problem, reason=...)` 返回 `{"ok": True, "dream": ...}`。
- `GET /v1/timers` & `POST /v1/timers`（创建或取消 timer）。

### 3.3 `cli/opsb_core/mcp/handlers_board.py`（Deferred Approvals + v6 MCP 处理器）
1. **升级 `tool_reviewer_gate` 支持 Deferred Tool Call**：
   - 新增可选参数 `approval_id: str = ""`、`allow_defer: bool = True`。
   - 当 `decision == "APPROVE"` 时，先执行不可绕过的静态合规预检（`check_preflight`）与单题 24h 预算检查（预算超限或硬红线依旧直接拒绝）。
   - 新增高风险边界判定 `_high_risk_reason(ws, problem, sha, args)`：
     - 命中以下任一条件且未提供已批准的 `approval_id`：
       a. 活跃逃逸锁（`ESCAPE_LOCK`）要求覆盖；
       b. 显式传入 `force_high_risk=True` 或存在 `DRIFT_ALERT` 标明漂移异常且无线上配对；
       c. 账号剩余额度仅剩最后 1 发（`available_shots <= 1`）且请求非 `restore`。
     - 当命中且 `allow_defer=True` 时：**不阻塞、不硬报错**，调用 `outbox.create_approval(...)` 落盘延迟审批票据，在黑板发 `[GATE_DECISION]` 标明 `DEFERRED (<approval_id>)`，立即返回：
       `{"ok": True, "status": "deferred", "decision": "DEFERRED", "approval_id": ..., "risk_code": ..., "summary": ..., "next_step": "Non-blocking: continue other work; platform will resume upon approval."}`。
   - 当成功放行提交时，同步向 Outbox 发送 `GO_SUBMITTED`（`dedup_key=f"outbox:go:{problem}:{sha[:12]}"`）。
2. **新增 4 个精简处理器**：
   - `tool_outbox(args, ws)`：`action="list"|"ack"`（主控读/确认 Quiet Outbox）。
   - `tool_approval(args, ws)`：`action="list"|"resolve"`（主控/管理员查看并一键批复延迟审批票据）。
   - `tool_war_room(args, ws)`：`action="read"|"dream"|"append_note"`（读写 L4 `REDLINES.md` + `WAR_ROOM.md`、追加 L2 自由笔记或手动触发一次 Dreamer 复盘；worker 仅限本题）。
   - `tool_timer(args, ws)`：`action="schedule"|"list"|"cancel"`（Agent 自主设置延时回访或周期 timer，如提交后 180s 查回执）。

### 3.4 `cli/opsb_core/mcp/handlers_bench.py`、`handlers_ledger.py`、`handlers_agents.py`
- `handlers_bench.py`：移除一切 `guidance.monitor.attach` 中涉及 CTMM `whisper` 的残余逻辑（保持干净测试回复）。
- `handlers_ledger.py`：彻底移除 `opsb_core.memory`（`async_distiller`, `projection.recall_collective`）导入与调用；`tool_recall` 专注于本题 L1/L2 笔记 + 账本检索；`tool_note` 透传 L2 自由笔记落盘。
- `handlers_agents.py`：`tool_wait` 支持 `sources` 含 `"outbox"` 与 `"approvals"`，透传到 daemon `/v1/events/wait`。

### 3.5 `cli/opsb_core/mcp/schemas.py` & `tools.py`
- 注册 4 个精简新工具：`outbox`（orchestrator）、`approval`（orchestrator）、`war_room`（all roles）、`timer`（all roles）。
- 全部工具名**严禁带 `parhelion_` 前缀**，处理器统一 `tool_*` 命名，保持工具表描述紧凑。
- 在 `TOOL_ALIASES` 中兼容 `parhelion_outbox` / `parhelion_approval` / `parhelion_war_room` / `parhelion_timer`。

## 4. 验收测试

- 新增 `cli/tests/test_v6_mcp_and_daemon.py` 验证：
  1. `reviewer_gate` 命中逃逸锁 / 最后 1 发配额时非阻塞返回 `status="deferred"` + `approval_id`，自动进入 Outbox，调用 `approval(action="resolve", decision="APPROVE")` 后回流 `event_inbox`；
  2. `GET/POST /v1/outbox`, `/v1/approvals`, `/v1/war-room`, `/v1/dream`, `/v1/timers` 全部 HTTP 端到端通过；
  3. `/v1/memory/*` 旧路由已彻底移除（返回 404）；
  4. `war_room`、`timer`、`outbox`、`approval` MCP 工具权限边界（worker 仅限本题、禁止操作 `outbox`/`approval`）；
  5. 所有 44 个 MCP 工具名均无 `parhelion_` 前缀且无任何 `opsb_core.memory` 导入。
- 运行 `pytest cli/tests/test_v6_mcp_and_daemon.py cli/tests/test_mcp_server.py cli/tests/test_ledger_tools.py cli/tests/test_v5_7_blackboard_and_reviewer_gate.py cli/tests/test_v5_8_concise_tool_names.py`，100% 通过。
