# WP2：四层冷热记忆、缓存锁定前缀、离线 Dreamer 与彻底移除 CTMM + 8 文件 Dossier

> 归属主计划：[00-MASTER-PLAN.md](00-MASTER-PLAN.md) · 波次：Wave 1 · 分支：`feat/v6-wp2-memory-dreamer`

## 1. 目标

1. **彻底移除历史重资产**：删除 `cli/opsb_core/memory/`（全部 12 文件，CTMM）、`cli/opsb_core/guidance/dossier.py`（8 文件卷宗）、`cli/opsb_core/commands/memory_cmd.py` 及其全部引用与专属旧测试。
2. **建立极简四层冷热记忆 `cli/opsb_core/memory_v6/`**：
   - L1：原始客观证据（`submit-queue-outcome.jsonl` / `bench-runs/` / git）仅存指针；
   - L2：`<Op>/.parhelion/notes/<seat>.md` 自由笔记，取消对强模型的死板模板管制；
   - L3：沿用 `parhelion-kb` 按需查询，绝不全量注入；
   - L4：Prompt 最前端缓存锁定两张硬限额卡——全局 `REDLINES.md`（≤25 行）+ 题级 `<Op>/WAR_ROOM.md`（≤60 行）。
3. **实现离线 `Dreamer`（Sleep-Time Compute）**：回读 L1 官方回执与 `bench-runs/` 对 L2/L4 做向后真值对账纠错、计算跨 SHA 逐例 Pareto 最优包络表、将 `WAR_ROOM.md` 强制瘦身至 ≤60 行，并对多题/线上验证机制输出 L3 KB 草稿。

## 2. 独占文件范围（严禁修改范围外文件）

- **删除**：
  - `cli/opsb_core/memory/`（整个目录）
  - `cli/opsb_core/guidance/dossier.py`
  - `cli/opsb_core/commands/memory_cmd.py`
  - `cli/tests/test_memory_distiller.py`, `cli/tests/test_memory_whisper.py`, `cli/tests/test_v5_3_collective_memory.py`, `cli/tests/test_v5_3_1_ctmm_phase2.py`, `cli/tests/test_guidance_dossier.py`
- **新增**：
  - `cli/opsb_core/memory_v6/__init__.py`
  - `cli/opsb_core/memory_v6/redlines.py`
  - `cli/opsb_core/memory_v6/war_room.py`
  - `cli/opsb_core/memory_v6/notes.py`
  - `cli/opsb_core/memory_v6/dreamer.py`
  - `cli/opsb_core/commands/dream_cmd.py`（注册 `opsb dream` / `opsb war-room`）
  - `cli/tests/test_v6_memory_and_dreamer.py`
- **修改**：
  - `cli/opsb_core/config.py`, `cli/opsb_core/cli_app.py`, `cli/opsb_core/drivers/base.py`
  - `cli/opsb_core/drivers/brief.py`, `cli/opsb_core/drivers/startup_pack.py`
  - `cli/opsb_core/guidance/__init__.py`, `cli/opsb_core/guidance/cards.py`, `cli/opsb_core/guidance/monitor.py`, `cli/opsb_core/guidance/scout.py`
  - `cli/opsb_core/ledger/auto.py`, `cli/opsb_core/ledger/handoff.py`, `cli/opsb_core/ledger/seed.py`, `cli/opsb_core/ledger/note.py`
  - `cli/opsb_core/daemon/hot_reload.py`
  - 受旧 CTMM/dossier 影响的测试：`cli/tests/test_guidance_cards.py`, `cli/tests/test_guidance_scout.py`, `cli/tests/test_v5_radar_brief.py`, `cli/tests/test_v5_1_aux_workers.py`, `scheduler/tests/test_v5_4_track_c.py`（仅移除 `graph_store` 测例，保留其余全部 Track C 测例！），以及 `cli/tests/test_daemon_hot_reload.py`（如引用了 `memory.*`）。

> 注意：不要修改 `cli/opsb_core/daemon/server.py`、`cli/opsb_core/mcp/handlers_ledger.py` 或 `cli/opsb_core/agents/manager.py`（它们归属 WP3 / WP4）。不过在 WP2 里测试运行期间，如果有测试导入 `server.py` 或 `handlers_ledger.py`，只需确保它们对 `memory` 的导入本来就是延迟导入（已在函数内部导入），不会在模块 import 时崩溃；若有顶层 import 则在 WP2 说明并在 Wave 2 由 WP3/WP4 清理。

## 3. 详细规格

### 3.1 `cli/opsb_core/memory_v6/redlines.py`
- 常量 `MAX_LINES = 25`。
- 默认全局静态红线内容涵盖：
  - 严禁触碰只读评测模板（`main.asc`、`sample.py`、`reference.py`、`CMakeLists.txt`）；
  - 单次 `run_kernel` 路径禁止多核 launch（Rule-12）及静态全局 device 指针；
  - 严格遵守目标芯片工具链禁用算子/类型转换红线与 10-core DVFS 禁用铁律；
  - 零硬编码形状/输入作弊，先保数值精度正确再追性能；
  - 候选必须先 commit 到隔离分支并按精确 SHA 交给平台 `test` / `board_post`。
- 不得写死具体设备型号或厂商保密路径，保持中性清晰。
- `read_redlines(workspace)`：若 `<ws>/.parhelion/REDLINES.md` 存在则读取并硬截断到 ≤25 行，否则返回确定性默认文本（字节级完全恒定以吃满 Prompt Caching）。

### 3.2 `cli/opsb_core/memory_v6/war_room.py`
- 常量 `MAX_LINES = 60`。
- 落盘位置：`<problem_repo>/.parhelion/WAR_ROOM.md`（并写 `<problem_repo>/.parhelion/.gitignore` 含 `*` 防止污染 git status；若题目目录不存在则落到 `<workspace_state_dir>/war_rooms/<problem>.md`）。
- **`build_pareto_envelope(workspace, problem)`**：
  - 扫描 `results/<problem>/bench-runs/` 下正式运行报告与 `submit-queue-outcome.jsonl` 的官方逐例时间，按 case 找出所有历史 SHA 中的最优（最小 `us`）SHA、最优时间、`tbest_us` 和比值。
  - 计算 `unique_winners`（去重后的胜出 SHA 列表）与 `split_opportunity = len(unique_winners) >= 2`（当不同 case 由不同 SHA 称霸时直接暴露分段融合机会！）。
- **`refresh_war_room(workspace, problem, ...)`**：
  - 聚合 5 段极精炼结构化内容：
    1. `# WAR ROOM: <problem>` + 当前官方榜首、加权空间与 Top-3 瓶颈 case（复用 `guidance/gap.py`）；
    2. `## Pareto Envelope`（最多 8 行，标注跨 SHA 分段优势与 `split_opportunity`）；
    3. `## Active Tracks`（当前双轨分工边界）；
    4. `## Verified Facts`（显式带 `[ONLINE]` 或 `[LOCAL]` 标签）；
    5. `## Refuted Dead Ends`（带 `[REFUTED @ sid/sha]` 标签，防重蹈覆辙）。
  - 经 `enforce_line_budget(text, MAX_LINES)` 严格封顶 ≤60 行，仅在内容变化时原子覆写（保留 mtime 稳定性）。

### 3.3 `cli/opsb_core/memory_v6/notes.py`
- 自由笔记位置：`<problem_repo>/.parhelion/notes/<seat>.md`（不存在题库时回落 `<workspace_state_dir>/notes/<problem>/<seat>.md`）。
- `append_note(ws, problem, seat, body, *, tag="")`：无任何繁琐字段校验，追加时间戳标题 + 自由正文，自动创建 `.parhelion/.gitignore`。
- `read_notes(ws, problem, *, max_bytes=12000)`：按最新修改时间读取全部席位笔记尾部，供 `Dreamer` 消化。

### 3.4 `cli/opsb_core/memory_v6/dreamer.py`
- `run_dream(ws, problem, *, reason="manual", trigger_meta=None)`：
  1. **真值对账（Backward Truth Reconciliation）**：
     - 读取 `scheduler/receipts.py` 规范化的本题官方回执（含 WA/RE/TLE/CE 与掉分 Pass）和最新 `bench-runs` 证据；
     - 扫描当前 `WAR_ROOM.md` 与 `notes/*.md` 中提到的 SHA / 结论：凡指向已在线上失败（WA/RE/TLE/CE）或实测退化 >5% 的 SHA，自动归入 `refuted` 列表（`[REFUTED @ sid]`）并从活跃事实中剔除；凡指向官方 Pass 刷新高分或 `DRIFT_ALERT` 的回执，自动提炼为 `[ONLINE]` 真值事实。
  2. **Pareto 综合**：调用 `war_room.build_pareto_envelope(ws, problem)` 生成最新逐例 Pareto 包络。
  3. **热区瘦身与 L3 KB 草稿提炼**：调用 `war_room.refresh_war_room(...)` 将 `WAR_ROOM.md` 压回 ≤60 行；若发现经过 `online_receipt` 验证的显著正向机制且尚未记入 KB，则可选写入一条受证据门控的 L3 草稿（`force_unverified=True`, `author_role="dreamer"`，出错静默降级不阻塞）。
  4. 追加记录到 `<workspace_state_dir>/dreams/<problem>.jsonl`，供 `last_dream_meta` 查询。

### 3.5 配置、启动包、Brief、Guidance 与 Ledger 清理
- `config.py`：移除 `collective_memory` 默认段（加载旧 config 时忽略不报错），新增：
  ```python
  "always_on": {
      "llm_concurrency_default": 6,
      "aimd_recovery_sec": 300,
      "aimd_base_backoff_sec": 15,
      "aimd_max_backoff_sec": 180,
      "hard_fault_threshold": 3,
      "reviewer_sleep_wake": True,
      "dreamer_idle_sec": 900,
      "dreamer_no_gain_threshold": 3,
  },
  "memory_v6": {
      "redlines_max_lines": 25,
      "war_room_max_lines": 60,
  },
  ```
- `drivers/brief.py` & `drivers/startup_pack.py`：
  - **Prompt Cache 最优排布**：将 `REDLINES.md`（全局静态 ≤25 行）置于最前端，紧跟 `<Op>/WAR_ROOM.md`（题级 ≤60 行），再跟契约、工作树和改动目标；彻底删除对 `.parhelion/dossier/` 和 `memory.projection` 的引用。
- `guidance/monitor.py` & `guidance/cards.py` & `guidance/scout.py`：
  - 删除所有 `memory.*`（`whisper`, `async_distiller`, `stigmergy`）与 `dossier` 导入和调用；
  - `refresh_dossier` 替换为 `memory_v6.war_room.refresh_war_room`；当 `stuck.classify` 检出停滞时可触发一次幂等的 `dreamer.run_dream`。
- `ledger/auto.py`, `ledger/handoff.py`, `ledger/seed.py`, `ledger/note.py`：
  - 移除全部 `memory.async_distiller` 调用；保留平台自动写入的 L1 客观事件行（`auto.py`）；`handoff.py` 不再强制要求 5 标题重试，自由交接文本直接放行；`note.py` 允许自由文本笔记并同步镜像写入 `memory_v6.notes`（同时保留旧 JSONL 兼容性）。
- `cli/opsb_core/daemon/hot_reload.py`：移除已删除的 `memory.*` 模块名，加入无状态的 `memory_v6.redlines`, `memory_v6.war_room`, `memory_v6.notes`, `memory_v6.dreamer`。
- `cli/opsb_core/commands/dream_cmd.py` + `cli/opsb_core/cli_app.py`：移除 `memory_cmd`，注册 `opsb dream --problem <Op>` 与 `opsb war-room --problem <Op>` 子命令（支持 `--json`）。

## 4. 验收测试

- 新增 `cli/tests/test_v6_memory_and_dreamer.py` 验证：
  1. `REDLINES.md` 永远 ≤25 行且字节级恒定；
  2. `WAR_ROOM.md` 永远 ≤60 行，准确产出多 SHA 逐例 Pareto 表及 `split_opportunity=True`；
  3. `Dreamer` 能把官方回执 WA/掉分的旧假设标 `[REFUTED]` 并清除过期错误记忆；
  4. L2 自由笔记读写无 schema 报错；
  5. 启动包将 `REDLINES.md` 置于最前端以保 Prompt Cache；
  6. 全仓零 `opsb_core.memory` 或 `guidance.dossier` 导入残留（WP3/WP4 管辖文件除外）。
- 在本 worktree 运行 `pytest cli/tests/test_v6_memory_and_dreamer.py cli/tests/test_guidance_cards.py cli/tests/test_guidance_scout.py cli/tests/test_v5_radar_brief.py cli/tests/test_v5_1_aux_workers.py cli/tests/test_startup_pack_p08.py cli/tests/test_ledger_core.py cli/tests/test_ledger_tools.py scheduler/tests/test_v5_4_track_c.py`，100% 通过。
