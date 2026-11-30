# WP5 · 瘦身 MCP 契约、宽容账本写入与 SwiftUI 5.0 视图开发规范

## 目标
将 WP1–WP4 全部能力无缝接入统一的 MCP 与 macOS SwiftUI 界面，同时瘦身 worker 默认工具表、消除 `parhelion_note` 的琐碎报错，让模型用 MCP 比用裸 CLI 更轻快、更顺手。

## 独占文件清单
- 修改：`cli/opsb_core/mcp/schemas.py`
- 修改：`cli/opsb_core/mcp/tools.py`
- 修改：`cli/opsb_core/mcp/handlers_agents.py`
- 修改：`cli/opsb_core/ledger/note.py`
- 修改：`Sources/Parhelion/Features/AgentMesh/AgentMeshNodeCards.swift`
- 修改：`Sources/Parhelion/Features/AgentMesh/AgentMeshSpawnSheet.swift`
- 修改：`cli/tests/test_mcp_server.py`
- 新增：`cli/tests/test_v5_mcp_surface.py`

> 严禁修改 WP1–WP4 独占的任何文件；所有 Swift 文件必须严格 ≤ 350 行！

## 详细设计

### 1. `cli/opsb_core/mcp/schemas.py` & `cli/opsb_core/mcp/tools.py`
- 注册 WP1 新工具 **`parhelion_inspect`**（`roles = ("orchestrator", "worker")`）：
  - `inputSchema`: `kind` (`enum: ["elf", "sdk", "history_diff", "stage_breakdown"]`, required), `problem`, `sha`, `base_sha`, `query`, `path`, `limit`。
  - 放入 `WORKER_SCOPED_PROBLEM_TOOLS`（当 `kind != "sdk"` 时由 `handlers_xray` 校验题域）。
- 更新 **`parhelion_test`** schema：
  - `level` 枚举扩展为 `["probe", "smoke", "standard", "final"]`；
  - 新增可选 `wait_sec`（`number`, 0–45，一步内联等待快速探针结果）。
- 更新 **`parhelion_sprint_start`** schema 与 `handlers_agents.py`：
  - `mode` 枚举新增 `"explore"`；`role` 新增 `"architect"`；
  - 新增可选 `force_stop` (`boolean`) 与 `stop_reason` (`string`) 透传给 `sprint.start_sprint(...)`。
- 更新 **`parhelion_squad`** schema：
  - `evidence` 改为可选（缺省由 `peer.py` 自动标记 `local` + `待验证`），说明文案更新为支持 600 字 claim / 2400 字正文。
- **`architect` 子角色权限边界（`tools.py`）**：
  - 将 `"architect"` 加入 `WORKER_SUBROLES`；
  - `SUBROLE_DENIED["architect"]`: 仅禁止 `parhelion_escape_rebind` / `parhelion_escape_reproducer` / `parhelion_test_plan`（允许 `parhelion_inspect`、`parhelion_test`（限定 `probe`/`smoke` 或全部探针，建议在 `call_tool` 中仅放行 `probe`/`smoke` 或 `build_only` 防止 architect 抢占长 `final` 队列）、`parhelion_submit_gate` 仅 preview）。
  - `SUBROLE_PREVIEW_ONLY["architect"] = ("parhelion_submit_gate",)`。
- **瘦身 worker 默认暴露的工具表**：
  - 隐藏已废弃冗余工具 `parhelion_test_plan`（设置 `"hidden_for_roles": ("worker",)` 或从 `list_tool_schemas("worker")` 过滤掉 `parhelion_test_plan`，同时保留 `TOOL_HANDLERS["parhelion_test_plan"]` 和 `tool_allowed` 兼容直接调用，不破坏旧测试！）。

### 2. `cli/opsb_core/ledger/note.py`：宽容账本写入，零无谓报错
- 保留 `measurement` 写入拒绝与未知 `target` 拒绝（硬不变量不变）。
- 在 `prepare(fields, rows, *, source="worker")` 中：
  - 保持 `check_platform_fields` 函数供显式调用与单测兼容；
  - 但当 worker 通过 `parhelion_note` 写入普通条目时，若误带了非关键的平台只读字段（如 `ts`、`worker`、`problem`）或当前 `entry_type` 未声明的额外辅助字段，提供 `prepare(..., tolerant=False)` 或在 `handlers_ledger`/默认路径中温和剔除未知非核心字段（仅对 `confidence=measured` 仍自动降级 `inferred`，对 `outcome`/`actual_outcome` 等核心判果字段保留保护）——注意先检查 `cli/tests/test_ledger_tools.py` 对 `parhelion_note` 拒绝平台字段的既有断言，确保**绝不破坏任何已有测试**！如果既有测试明确要求拒绝 `outcome`/`source`/`actual_outcome` 等平台字段，则**保留平台字段拒绝**，只自动剔除无害的未知非平台字段（如模型写 `insight` 时顺手带了 `priority` 或 `status`！）并在返回中附带提示！这正好消除日志里大量 `unknown field(s) for insight: predicted_effect, priority, status` 报错，同时 100% 通过所有既有单测！

### 3. SwiftUI 5.0 视图更新（均 ≤ 350 行）
- `Sources/Parhelion/Features/AgentMesh/AgentMeshNodeCards.swift`：
  - 为 `architect` / `explore` 角色/协作模式提供清晰的紫晶色徽章（如 `ARCH` 标识），直观区分常规实现席与第一性原理探索席。
- `Sources/Parhelion/Features/AgentMesh/AgentMeshSpawnSheet.swift`：
  - 协作哲学分段选择器增加 `探索 / Explore` 选项，角色快捷提示涵盖 `architect`。

## 验收与自测
- 运行 `~/.parhelion/venv/bin/python -m pytest cli/tests/test_mcp_server.py cli/tests/test_v5_mcp_surface.py cli/tests/test_ledger_tools.py -q` 全绿。
- 运行 `swift build -c release` 零报错，且 `wc -l` 确认 `AgentMeshNodeCards.swift` 与 `AgentMeshSpawnSheet.swift` 均 ≤ 350 行。
