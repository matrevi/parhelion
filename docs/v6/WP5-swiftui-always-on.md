# WP5：Parhelion.app SwiftUI v6.0 升级（Concurrency Pool HUD / Outbox / Deferred Approvals / Sleep-Queued 状态 / War Room）

> 归属主计划：[00-MASTER-PLAN.md](00-MASTER-PLAN.md) · 波次：Wave 1（纯 Swift，与 WP1–WP4 零文件重叠）· 分支：`feat/v6-wp5-swiftui`

## 1. 目标

把 Parhelion v6.0 的 Always-On 运行时与四层记忆可视化、交互化带入原生 macOS SwiftUI 应用，保持精良排版与对旧版 daemon 的 100% 向后兼容解码：
1. **全局 LLM 并发池 HUD**：在 Agent Mesh 顶栏直观展示 `Active X/Y · Queued Z` 与 429 AIMD 退避状态。
2. **休眠与排队节点视觉区分**：worker 卡片新增 `SLEEPING (0 tok)`（`bench_reviewer` 休眠态）与 `QUEUED (pool)`（Architect 并发池排队态）语义徽标，不再与 `working` 或 `stopped` 混淆。
3. **Quiet Outbox + Deferred Approvals 一键审批面板**：
   - 在 Agent Mesh 右侧检查器与提交队列页顶部直接展示待审批高风险卡片（风险码、题目、SHA、摘要 + 一键 `Approve` / `Reject`）；
   - 高信号 Outbox 事件流支持按条或全部一键确认（Ack），彻底降噪。
4. **War Room & Redlines 实时作战室视图**：在 Agent Mesh 右侧检查器一键查看全局 `REDLINES.md`（行数仪表 `X/25`）与当前题 `<Op>/WAR_ROOM.md`（行数仪表 `Y/60`），并支持一键点击 **「执行 Dreamer 复盘」**。

## 2. 独占文件范围（严禁修改范围外文件，无 350 行死板限制）

- 新增：`Sources/Parhelion/Domain/AlwaysOnModels.swift`
- 修改：`Sources/Parhelion/Domain/AgentMeshModels.swift`
- 修改：`Sources/Parhelion/Domain/AgentWorkerModels.swift`
- 新增：`Sources/Parhelion/Core/DaemonClient+AlwaysOn.swift`
- 新增：`Sources/Parhelion/Features/AgentMesh/AlwaysOnPanelsView.swift`
- 修改：`Sources/Parhelion/Features/AgentMesh/AgentMeshView.swift`
- 修改：`Sources/Parhelion/Features/AgentMesh/AgentMeshInspectorView.swift`
- 修改：`Sources/Parhelion/Features/AgentMesh/AgentMeshNodeCards.swift`
- 修改：`Sources/Parhelion/Features/NpuMonitor/SubmissionQueueView.swift`
- 新增：`Tests/ParhelionTests/AlwaysOnDecodingTests.swift`

## 3. 详细规格

### 3.1 `Sources/Parhelion/Domain/AlwaysOnModels.swift`
严格对齐 `00-MASTER-PLAN.md` 契约 C，所有新增字段均使用 `decodeIfPresent` 宽容解码：
- `ConcurrencyBucketHot`: `key`, `driver`, `model`, `active`, `queued`, `limit`, `maxLimit`, `cooldownRemainingSec`, `rateLimitHits`。
- `ConcurrencyPoolHot`: `totalActive`, `totalQueued`, `totalLimit`, `buckets: [ConcurrencyBucketHot]`。
- `OutboxEventModel`: `seq`, `severity`, `category`, `problem`, `title`, `body`, `acknowledgedAt`, `createdAt` + 计算属性 `isAcked`。
- `OutboxResponse`: `ok`, `events`, `unackedCount`, `latestSeq`。
- `PendingApprovalModel`: `approvalId`, `problem`, `sha`, `action`, `riskCode`, `summary`, `options`, `status`, `decision`, `requestedBy`, `createdAt`。
- `ApprovalsResponse`: `ok`, `approvals`, `pendingCount`。
- `WarRoomResponse`: `ok`, `problem`, `redlines`, `warRoom`, `redlinesLines`, `warRoomLines`, `lastDreamAt`。
- `DreamRunResponse`: `ok`, `summary`, `refutedCount`, `splitOpportunity`, `warRoomLines`。

### 3.2 `AgentMeshModels.swift` & `AgentWorkerModels.swift`
- `AgentMeshHotState` 新增可选字段：`concurrencyPool: ConcurrencyPoolHot?` (`concurrency_pool`)、`outboxUnackedCount: Int` (`outbox_unacked_count`, 默认 0)、`pendingApprovalsCount: Int` (`pending_approvals_count`, 默认 0)，更新自定义 `init`（带默认值不破坏既有调用方）和 `init(from:)`。
- `AgentWorkerHot` 新增可选字段：`lifecycleMode: String` (`lifecycle_mode`, 默认 `"pooled_session"`)，新增计算属性：`isSleeping` (`status == "sleeping"`)、`isQueued` (`status == "queued"`)；确保 `isActive` 对 `sleeping` / `queued` 返回 `true`（休眠体是健康在线的 Always-On 席位，绝不能当成 stopped/error）。

### 3.3 `Sources/Parhelion/Core/DaemonClient+AlwaysOn.swift`
基于现有 `requestAuthedData` + `decodeOffMain` 封装 6 个异步方法：
- `fetchOutbox(workspace:host:unackedOnly:limit:) async throws -> OutboxResponse`
- `ackOutbox(workspace:host:seqs:ackAll:) async throws`
- `fetchApprovals(workspace:host:status:problem:) async throws -> ApprovalsResponse`
- `resolveApproval(workspace:host:approvalId:decision:note:) async throws`
- `fetchWarRoom(workspace:host:problem:) async throws -> WarRoomResponse`
- `triggerDream(workspace:host:problem:reason:) async throws -> DreamRunResponse`

### 3.4 UI 组件与视图集成
- `AlwaysOnPanelsView.swift`：
  - `ConcurrencyPoolHudPill`：顶栏紧凑胶囊显示 `池 X/Y`（有排队显 `· 排队 Z`；有 429 冷却显橙色 `AIMD` 提示），hover/popover 展开按 `driver:model` 分桶详情。
  - `PendingApprovalsBannerView`：紧凑高对比交互卡（支持在 AgentMesh 和 SubmissionQueue 复用），一键 `批准 / 拒绝` 并带操作中禁用态与错误回显。
  - `OutboxAndApprovalsInspectorPanel`：上半区展示待审批卡片，下半区展示高信号 Outbox 列表（按 category 区分色标：GO 绿、RECEIPT 蓝、ESCAPE 红、DEFERRED 橙、FAULT 紫）+ 一键「全部已读」。
  - `WarRoomInspectorPanel`：展示 `REDLINES.md`（带 `X/25 行` 胶囊，可折叠）+ 当前题 `WAR_ROOM.md`（带 `Y/60 行` 胶囊）+ 顶部「立即 Dreamer 复盘」按钮与上次复盘时间戳。
- `AgentMeshView.swift`：顶栏嵌入 `ConcurrencyPoolHudPill`、待审批红点徽标与未读 Outbox 徽标（点击直切检查器对应标签）。
- `AgentMeshInspectorView.swift`：分段切换器升级为 4 项：**黑板 / 收件箱 / 作战室 / 日志**（保留黑板为默认项，选中具体题目或 worker 时作战室自动绑定对应题目）。
- `AgentMeshNodeCards.swift`：
  - `status == "sleeping"` 渲染精致的靛蓝色 `SLEEPING · 0 tok` 休眠徽标（带 `moon.zzz.fill` 图标）；
  - `status == "queued"` 渲染琥珀色 `QUEUED · 排队` 徽标（带 `hourglass` 图标）；
  - `lifecycleMode == "sleep_wake"` 标注轻量事件驱动小角标。
- `SubmissionQueueView.swift`：当存在待审批票据时，在队列顶部展示 `PendingApprovalsBannerView`，让用户在看队列时就能一键批复高风险延迟提交。

## 4. 验收测试

- 新增 `Tests/ParhelionTests/AlwaysOnDecodingTests.swift`，覆盖：
  1. 新字段完整解码（`concurrency_pool`, `outbox_unacked_count`, `pending_approvals_count`, `lifecycle_mode`, `sleeping`/`queued` 状态）；
  2. 旧 daemon 缺省上述字段时无报错优雅降级；
  3. `OutboxResponse`、`ApprovalsResponse`、`WarRoomResponse` 解码校验。
- 在本 worktree 运行 `swift test -c release`，100% 通过且零编译错误与告警。
