# WP2 · 秒级 `probe` 探针闭环与零协议税测试开发规范

## 目标
让 worker 验证一个大胆假设的摩擦比裸 CLI 更低：支持 1–3 用例 Q0 秒级 `probe` 级别、单次 `parhelion_test` 内联等待、将近似补丁拦截降级为非阻塞提醒，并让 `parhelion_submit_gate` 实现零仪式感自动关联假设与清晰的 `probe` 回滚预算提示。

## 独占文件清单
- 修改：`cli/opsb_core/services/test_runs.py`
- 修改：`cli/opsb_core/ledger/retest.py`
- 修改：`cli/opsb_core/mcp/handlers_bench.py`
- 修改：`cli/tests/test_test_runs.py`
- 新增：`cli/tests/test_v5_probe_loop.py`

> 严禁修改上述清单之外的任何文件（`schemas.py`/`tools.py` 由 WP5 接线）。

## 详细设计

### 1. `cli/opsb_core/services/test_runs.py`
- 扩展 `LEVELS = ("probe", "smoke", "standard", "final")`。
- 在 `submit(...)` 与 `_normalize_cases(...)` 中处理 `level == "probe"`：
  - `level == "probe"` 要求非空 `cases` 且最多 3 个用例（超过 3 个抛 `ValueError("probe level accepts 1 to 3 focused cases; use smoke or standard for broader runs")`）。
  - 在 `build_command(...)` 中，当 `level == "probe"` 时，底层 CLI 传 `--level smoke`（兼容底层 `scheduler/cli_bridge.py` 无需改调度器契约！）并透传每个 `--case <id>`，同时在 `record` 中保留 `"level": "probe"`、`"formal": False`（标记该运行为探索探针，不污染正式 `standard`/`final` 缓存和门禁基线）。
- 保持 `smoke` / `standard` / `final` 原有行为 100% 不变。

### 2. `cli/opsb_core/ledger/retest.py`
- 精确缓存复用 `intercept(...)`：
  - 当 `level == "probe"` 时，永远返回 `None`（快探实验不被缓存拦截，允许快速验证微变体/冷启差异）。
  - `smoke` / `standard` / `final` 仍保留对精确同 `(sha, level, cases, suite_version)` 正式结果的复用（省设备时间）。
- `near_duplicate` 降级为**非阻塞提醒**：
  - 保留 `near_duplicate(...)` 与 `duplicate_note(...)` 函数签名向后兼容（确保现有测试不炸）。
  - 在 `handlers_bench.py` 的 `_retest_reply(...)` 中：
    - 仅当 `retest.intercept(...)` 命中精确缓存时才短路拦截；
    - 当 `near_duplicate` 命中且 `level != "probe"` 时，**不再阻止排队（不再返回 `queued: False, intercepted: True`）**，而是收集为 `advisory` 字典，在 `tool_parhelion_test` 正常排队后的返回中附带 `"advisory_near_duplicate": found` 字段提醒 worker（既给信息，又不阻断大胆探索！）。
    - 注意检查现有测试 `cli/tests/` 是否有断言旧 `near_duplicate` 硬拦截的用例：如果 `test_test_runs.py` 或其他测试中有，确认其预期——只改 `WP2` 独占文件内的测试，并核对是否影响其他测试文件。

### 3. `cli/opsb_core/mcp/handlers_bench.py`
- `tool_parhelion_test(args, workspace)`:
  - 允许 `level` ∈ `test_runs.LEVELS`（含 `"probe"`），错误文案更新为 `"level must be probe, smoke, standard or final"`。
  - 新增可选参数 `wait_sec`（`None` 或 `0` 保持立即异步返回；`> 0` 时上限截断至 `test_runs.WAIT_MAX_SEC` = 45s）：
    - 提交后若 `wait_sec > 0` 且 `view.get("status") not in test_runs.TERMINAL`，直接内联调用与 `tool_parhelion_test_wait` 相同的等待逻辑（含 daemon hub 阻塞或 `test_runs.wait`），一步到位返回结果（如果超时仍返回 `status=running` + `request_id` 供后续继续 `test_wait`），并附带 `guidance.attach`、`warnings`、`advisory_near_duplicate`！
- `tool_parhelion_submit_gate(args, workspace)`:
  - 当 `intent == "probe"` 时，在返回结果中增加 `"probe_safety"` 字段（含 `rollback_target_sha`：取当前可安全回滚的线上 Pass SHA，以及 `rollback_ready: bool`），让 worker 清楚知道自己“有退路”，敢于提交投机性大突破。
  - 保持零报错静默关联假设（已有 `auto.guard(auto.on_gate_link, ...)`，且在预览模式严格零写）。

## 验收与自测
- 运行 `~/.parhelion/venv/bin/python -m pytest cli/tests/test_test_runs.py cli/tests/test_v5_probe_loop.py cli/tests/test_ledger_retest.py -q`（若存在）全绿。
- 重点验证：`level="probe"` 校验 1–3 用例、`wait_sec` 单次内联返回终态结果、`near_duplicate` 附带 `advisory_near_duplicate` 但照常排队、`intent="probe"` 返回 `probe_safety`。
