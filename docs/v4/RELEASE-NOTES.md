# Parhelion 发布说明

> 设计：[00-OVERVIEW.md](00-OVERVIEW.md) · 详细设计：[10-DETAILED-INDEX.md](10-DETAILED-INDEX.md) · v5.0 Glass Lab：[../v5/00-MASTER-PLAN.md](../v5/00-MASTER-PLAN.md) · v6.0 Always-On：[../v6/00-MASTER-PLAN.md](../v6/00-MASTER-PLAN.md)

## 6.1.0 — 极简 MCP 模式与按题 A/B 分流、华为云 SSH 一键导入部署、统一云算力设置页与传统工作区提交链路修复

- **修复传统多仓工作区提交消费与对账链路（解除线上提交拦截）**：
  - `runtime/submit-validated.py`：`_load_problems()` 改由 `scheduler.parhelion_paths.load_problem_manifest()` 优先解析清单，并补齐 `<subdir>/problems.json` 回退路径，彻底兼容 `opsb.workspace.json` 与 `<work_prefix>/problems.json` 两种布局。
  - `runtime/judge/project_files.py` 与 `runtime/judge/ict_cli.py`：新增 `find_manifest()`，同时兼容 `.judge-project.json` 与传统 `.cannjudge-project.json` 工程清单，避免传统赛题仓库在打包提交阶段报 `Missing .judge-project.json`。
  - `cli/opsb_core/services/submit_reconcile.py`：`run()` 改用 `load_problem_manifest()` 读取赛题清单，修复传统工作区对账缺失 `opsb.workspace.json` 报错。
- **华为云 ModelArts 等外部 SSH 主机一键导入与环境部署，以及统一「云算力主机」设置页**：
  - `cli/opsb_core/services/ssh_service.py`、`commands/admin_cmd.py`、`cli_app.py`：新增 `opsb ssh import` / `opsb ssh deploy`，自动解析 `ssh ...` 命令、按 `0600` 权限安装私钥至 `~/.ssh/`、生成受管 SSH 别名块并接入 NPU/CPU 池，支持一键部署远端运行时与探针。
  - `runtime/npu-test.py`、`runtime/npu_runtime/device_broker.py`、`scheduler/case_transport.py`、`cli/opsb_core/probe/npu_probe.py`、`npu_stream_probe.py`：适配 ModelArts 容器环境（cgroup vCPU 配额探测、可写工作目录回退、`ascend-toolkit/set_env.sh` 路径兼容与 `run-npu.sh` 运行期重写、设备 profiler 环境变量透传）。
  - SwiftUI 设置页（`SettingsRootView.swift`、`CANNLabSettingsTab.swift`、`ExternalSSHHostsSection.swift`、`SettingsModels.swift`、`OpsRepository+SSH.swift`、`ContestStore.swift`）：将华为云外部 SSH 一键导入/部署与 CANNLab 整合至统一的「云算力主机」页。
- **极简 MCP 模式（全局与按题 A/B 分流）与高并发 Always-On 增强**：
  - `cli/opsb_core/drivers/availability.py`、`mcp/tools.py`、`mcp/server.py`、`mcp/handlers_bench.py`、`drivers/brief.py`、`agents/manager.py`、`guidance/monitor.py`、`scheduler/gate.py`、`cli_bridge.py`、`parhelion_paths.py` 与 `DriverSettingsTab.swift`：支持全局 `minimal_mode` 与按题 `minimal_problems` A/B 分流；命中极简模式的 worker 收窄至 6 个核心 MCP 工具、采用精简提示词并走 `stats_gate` 直通提交门禁，跳过黑板劫持、收件箱唤醒与 Dreamer；提供 CLI（`opsb driver minimal-mode`）与设置页开关。
  - 纳入自 `6.0.1` 以来的主干改进：LLM 并发池默认上限提升至 50 并支持热同步（`40d8e71`）、允许同 Harness 派发 worker 开关与在途僵尸卡修复（`23f401c`）、Quiet Outbox 防历史刷屏与时间戳格式优化（`c05df62`）、Agent Mesh 卡片与泳道视觉打磨（`05dc53f`）及 Codex 隔离席位校验摘要更新（`fbf1f6b`）。
- **CANNLab、GitCode 与榜单查询稳定性修复**：
  - `cli/opsb_core/services/cannlab_errors.py` 与 `cannlab_poll.py`：将 `HTTP 423`（每账号频控锁）归类为可重试瞬态错误，抢卡轮询按 `10s → 20s → 30s` 退避冷却而非直接中止任务。
  - `cli/opsb_core/services/auth_service.py`：为 `gc`（pnpm wrapper）自动补齐 nvm `node` 目录至 `PATH`，修复 macOS GUI/守护进程精简环境下误报 GitCode 未登录。
  - `cli/opsb_core/services/ranking_service.py`：比赛 `/registration` 返回 `HTTP 422 LOCAL_SIGNUP_DISABLED` 时自动回退 `GET /api/contests/<cid>` `signup_status` 并从 `/stats` 补全 `team_id`，恢复全场比赛排名查询。
- App 版本为 `6.1.0` build `77`（需重装 `Parhelion.app` 并按需重启守护进程激活）。

## 6.0.1 — Codex 0.173 隔离镜像、CANNLab 多私钥 SSH 修复、War Room 降噪、历史回执防海啸与 UI 状态修正

- **升级 Codex 隔离执行镜像至 `0.173.0-alpha.4.1`**：
  - `cli/opsb_core/agents/seat_environment.py` 与 `tools/codex-seat/build.py` 同步升级 `VERSION = "0.173.0-alpha.4.1"` 及官方 `codex-exec-server` 校验摘要，解除 Codex Architect 隔离容器启动版本锁。
- **修复 CANNLab 同账号多私钥导致 `Permission denied (publickey,password)`（exit 255）**：
  - `cli/opsb_core/services/cannlab_tunnels.py` 与 `ssh_service.py`：新增 `ensure_account_key_symlinks` 为同一账号全部 `account-v1-*` 私钥建软链并写入多行 `IdentityFile`；`sync_account_authorized_keys` 在无 `.pub` 文件时自动经 `ssh-keygen -y -f` 导出全部公钥并幂等同步，避免新开机器覆盖旧机密钥。
- **放宽零空转 `sleep_wake` 评审员的 `max_aux_workers` 限制**：
  - `cli/opsb_core/agents/manager.py`：`lifecycle_mode="sleep_wake"` 的 `bench_reviewer` / `dreamer` 休眠态零进程、零 token，不再占用 `max_aux_workers`（4/4）常驻辅助配额，支持 8–14 题全部独立挂载常驻休眠评审员。
- **消除历史回执与已解决逃逸的「日志海啸」并落实 Anthropic Quiet-Run / `reported.md` 防复读**：
  - `cli/opsb_core/agents/manager.py`：`_deliver_judgements` 对超过 1 小时窗口或冷启动历史积压回执仅静默写入 L1 账本，不再向黑板与 Outbox 刷屏；已被后续 `Pass` 覆盖的历史失败不再重复触发 `[ESCAPE]` 告警。
  - `_review_inbox` 与 `REVIEWER_BRIEF`：唤醒 Prompt 尾部自动注入 `[RECENTLY REPORTED BY YOU — DO NOT REPEAT]`（最近 3 条已发黑板卡，遵循 Anthropic `reported.md` 模式），明确「无待审 `SUBMIT_REQ` 且无实际 `suite_update` 或新可行动发现时静默结束」，禁止向黑板发 `No suite edit / No SUBMIT_REQ` 废话或 SSH 报错；`readonly` 席位不再误显主仓库未提交 `diff_stat`。
  - `_dream_inbox`：仅在 `changed=True` 且存在新纠错、Pareto 领先变化或新 KB 草稿时发 `[INSIGHT]`，彻底消除 `0 refuted SHA(s), N Pareto winner(s)` 重复刷屏。
- **重构 `WAR_ROOM.md` 与 `Pareto Envelope` 真正高信噪比输出**：
  - `cli/opsb_core/memory_v6/war_room.py`：将旧版 `#01..#NN` 位置键归并至规范 `testcase_id` 名册并过滤未映射本地占位键，消除古早慢速基线（如 `a1b3d5db 8463us`）霸占 Pareto 表的问题；展示 7 位短 SHA + git 提交主题与领先分布，平衡各段行配额确保 `## Refuted Dead Ends` 永不被截断。
  - `cli/opsb_core/memory_v6/dreamer.py`：彻底清除「`refreshed the official best to ...`」历史刷分流水账，仅保留 Top-2 最高分突破（附提交主题/机制）、去重最新 2 条 `DRIFT_ALERT`、worker 账本洞见与最近在线失败死路。
- **修复 NPU 遥测甲板 CPU 误显 `DIE0` 与离线主机计入空闲的 UI Bug**：
  - `Sources/Parhelion/Features/Contest/HotTelemetryStore.swift`、`BtopTelemetryDeckView.swift`、`BtopDeviceRosterView.swift`：选中 CPU 主机时顶栏改为 CPU 状态胶囊（不再显示 `DIE0` 与 NPU 持锁速率），离线主机单独计数（如 `0 占用 · 3 空闲 · 1 离线`）不再归为空闲。
- App 版本为 `6.0.1` build `76`（需重装 `Parhelion.app` 并重启守护进程激活）。

## 6.0.0 — Always-On 事件驱动运行时与四层冷热记忆架构

- **Always-On 休眠唤醒与全局 LLM 并发池（429 AIMD 自愈）**：
  - `bench_reviewer` 与 `dreamer` 升级为事件驱动的无状态休眠体（`status="sleeping"`、`pid=None`、零空转 token），通过每题独立 `event_inbox` 单活租约与事件合并批处理唤醒，执行完毕立即退出回休眠；
  - Track-1 / Track-2 Architect 与常规实现席位在跑测试期间保持活跃会话（`lifecycle_mode="pooled_session"`），所有 LLM 回合受按 `(driver, model)` 分桶的 `LLMConcurrencyPool` 优先级队列（`P0 > P1_REVIEWER > P2_ARCHITECT > P3_DREAMER`）限流；单次 429 自动 AIMD 并发减半并退避重试，不再一刀切熔断整条驱动；
  - 新增一等 `timers` 表与后台 5s 定时触发器，支持周期与 Agent 自设定时回访；动态黑板未读增量改为追加在 Prompt 尾部，锁定前缀缓存命中率。
- **四层冷热记忆、离线 `Dreamer` 与激进做减法**：
  - 彻底移除旧 CTMM（`cli/opsb_core/memory/`，12 文件）、8 文件 `guidance/dossier.py`、`commands/memory_cmd.py` 与 `/v1/memory/*` 路由（净减 5,500+ 行）；
  - 落地 `cli/opsb_core/memory_v6/`：L1 原始证据仅存指针、L2 `.parhelion/notes/<seat>.md` 自由笔记（取消强模型 5 标题交接硬校验）、L3 `parhelion-kb` 按需检索、L4 缓存锁定前缀（全局 `REDLINES.md` ≤25 行 + 题级 `WAR_ROOM.md` ≤60 行）；
  - 新增离线 `Dreamer`（`opsb dream` / `POST /v1/dream` / `war_room(action="dream")`）：向后对账 L1 官方回执纠错（标 `[REFUTED]`）、生成跨 SHA 逐例 Pareto 最优包络表暴露分段融合机会、硬修剪 `WAR_ROOM.md` ≤60 行并提炼 L3 KB 草稿。
- **Quiet Outbox、Deferred Approvals 延迟审批与 SwiftUI 全面升级**：
  - 内部协作统一走 `Blackboard`，对外通告通过 `outbox_events` 仅推送高信号事件（`GO_SUBMITTED` / `OFFICIAL_RECEIPT` / `ESCAPE_DETECTED` / `DEFERRED_APPROVAL` / `PROVIDER_DEGRADED` / `STAGNATION_HANDOFF`）；
  - `reviewer_gate` 命中逃逸锁覆盖、高漂移告警或最后 1 发配额等高风险边界时非阻塞挂起为 `pending_approvals` 延迟审批票据，审批后自动回流 `event_inbox` 续跑；新增 `outbox`、`approval`、`war_room`、`timer` 四个精简 MCP 工具（共 44 工具，零 `parhelion_` 前缀）；
  - Parhelion.app 新增并发池 HUD、`SLEEPING · 0 tok` / `QUEUED` 节点徽标、Outbox 与一键审批交互卡、作战室与 Dreamer 实时面板，同时纳入只读 `main.asc` 预检排除修复（`a4692e9`）。
- App 版本为 `6.0.0` build `75`（需重装 `Parhelion.app` 并重启守护进程激活）。

## 5.8.0 — 精简 MCP 工具名

- 40 个 MCP 工具统一使用 `wait`、`test`、`board_post` 等短名，39 个 Python 处理函数同步改为 `tool_*`。
- 旧版 `parhelion_*` 调用继续按原有权限处理，回放和用量统计兼容新旧工具名。
- `opsb mcp list-tools --json` 默认列出完整工具目录，可用 `--role` 筛选。
- App 版本为 `5.8.0` build `74`。

## 5.7.0 — 共享黑板与赛题评审门禁

- Agent 页新增按赛题筛选的共享黑板，支持发卡、提及席位和查看官方逐例计时漂移。忙碌席位在下一轮自动收到相关更新。
- 新增 `bench_reviewer` 只读席位、赛题提交预算和三种提交门控模式。评审员可检查同题工作树、审批指定 SHA，并通过 MCP 更新验证套件。
- 两层测试缓存都按套件版本、用例变体和逃逸锁失效。提交前检查静态设备指针、单路径多次 launch 和禁用算子。ELF 对象体积与源文件行数作为诊断信息展示。
- App 版本为 `5.7.0` build `73`。

## 5.6.10 — 隐藏已运行主机上的过期抢卡失败横幅并支持手动关闭历史记录

- **修复 CANNLab 服务器卡片残留过期抢卡失败横幅**：
  - `Sources/Parhelion/Features/Settings/CANNLabServerCardView.swift`：当实例已处于 `RUNNING` 时自动隐藏历史 `failed`/`cancelled` 抢卡横幅，终态记录超过 15 分钟自动隐藏，并为近期终态面板增加右上角关闭按钮。
- App 版本为 `5.6.10` build `72`（重装 `Parhelion.app` 即生效）。

## 5.6.9 — macOS 钥匙串记住判题账号与自动续登、CANNLab 真正 1s 抢卡与快速占卡

- **Judge 账号钥匙串记住密码与过期前自动续登**：
  - 新增 `cli/opsb_core/services/judge_credentials.py`：仅经 `/usr/bin/security -i` 标准输入将 base64url 编码凭据加密存入 macOS 钥匙串（`dev.winbeau.Parhelion.judge`），绝不落盘至 `session.json`/`cj_accounts.json`/`config.json`/`UserDefaults` 或命令行参数。
  - `cli/opsb_core/services/auth_service.py`、`commands/admin_cmd.py`、`cli_app.py` 与 `daemon/server.py`：新增 `judge-login --remember-password`、`judge-refresh`、`judge-forget` 与 `judge-logout --forget-password`；守护进程每 5 分钟在后台非阻塞检查启用槽位，到期前 12 小时或已过期自动静默续登并刷新缓存（遇验证码或错误时记录脱敏原因并退避 30 分钟，绝不绕过验证码）。
  - SwiftUI 账号设置页（`SettingsModels.swift`、`OpsRepository+Auth.swift`、`JudgeAccountRowView.swift`、`AccountsSettingsTab.swift`）：支持记住密码开关、单槽一键刷新/原位重登、清除已存密码与全部刷新。
- **修复 CANNLab 1s 抢卡轮询与连上后快速占卡**：
  - `cli/opsb_core/services/cannlab_errors.py`：将高峰期无资源 `HTTP 400` 归入可重试 `no_resources`，并将 `HTTP 429/5xx` 归入可重试 `transient_api`，不再在第 1 次失败即中断抢卡。
  - `cli/opsb_core/services/cannlab_poll.py`、`cannlab_service.py` 与 `cannlab_tunnels.py`：解除 5s 下限支持真正 `1s` 节拍与非阻塞快速启动，监控 `polling → booting → connecting → locking → succeeded` 全阶段，遇到开机回滚至 `STOPPED`/`CREATE_FAILED` 时自动计数并立即续抢；隧道建好后校验免密 SSH，遇多私钥鉴权失败自动经 `cannlab exec` 幂等同步本账号全部公钥至 `~/.ssh/authorized_keys` 快速占卡就绪。
  - SwiftUI 云主机设置页（`CANNLabModels.swift`、`OpsRepository+CANNLab.swift`、`ContestStore+CANNLab.swift`、`CANNLabSheets.swift`、`CANNLabServerCardView.swift`、`CANNLabSettingsTab.swift`）：支持 1s 本地轻量轮询刷新、卡片直接提供「1s 抢卡」与「停止抢卡」、直观展示实时尝试次数/阶段/耗时/回滚次数，配置弹窗提供 `1s/3s/5s/15s` 快捷预设。
- App 版本为 `5.6.9` build `71`（需重装 `Parhelion.app` 并重启守护进程激活）。

## 5.6.8 — 用量游标去空写、热 Mesh 按题封顶已停席位、SSE 突发合并与长驻 MCP 惰性热重载

- **消除已停 worker 用量游标每 20 秒全量落盘与重复轮询**：
  - `cli/opsb_core/metrics/store.py`：`refresh()` 在日志与状态未变化且游标文件已存在时跳过磁盘覆写；`UsageMonitor` 对 `stopped=True` 目标仅加载一次后不再每 20 秒重扫。
- **热 Mesh 按题封顶历史已停席位，削减 1 Hz SSE 负载**：
  - `cli/opsb_core/agents/manager.py`：`build_hot_mesh()` 保留全部活跃/错误席位，历史已停席位代表按题封顶 `MAX_STOPPED_SEATS_PER_PROBLEM = 2`（按 `updated_at`/`created_at` 取最新），并向 `UsageMonitor` 传入 `stopped` 标记。
- **合并 `/v1/stream/hot` 突发唤醒**：
  - `cli/opsb_core/daemon/server.py`：在 SSE 帧之间加入 `min(0.4s, interval * 0.4)` 最小间隔合并，避免 `on_cold_updated` 与 1 Hz 主遥测帧紧邻双发。
- **长驻 `opsb mcp serve` 惰性无状态热重载**：
  - `cli/opsb_core/daemon/hot_reload.py` 与 `cli/opsb_core/mcp/server.py`：新增 `ModuleReloader(..., lazy=True)`、`opsb_core`/`scheduler` 跨包重绑定与 `mcp_reloader()`；`serve_stdio()` 在空闲无在途请求时按 2 秒节流自动热重载已改动的无状态服务与调度模块（诊断仅输出至 `stderr`），防止 IDE 长驻 MCP 进程跨版本执行旧代码。
- App 版本为 `5.6.8` build `70`（需重启守护进程与重连 MCP 激活）。

## 5.6.7 — 守护进程与 App 热流 CPU 降载：共享回执扫描、多机 SSE 防倍频与热 Mesh 瘦身

- **消除每帧两次全量扫描数千回执目录与每秒 1 MB JSON 反序列化**：
  - `cli/opsb_core/daemon/state_cache.py`：合并 `compute_cold_fingerprint()` 与 `_get_receipts_cached()` 为共享 5 秒 TTL 扫描（`invalidate()` 或 `submit-queue`/`outcome`/`inflight` 变动立即刷新），并将稳态冷指纹节流从 `0.25s` 提升至 `1.5s`，新增 `get_snapshot_dict()` 直接复用内存冷快照。
  - `cli/opsb_core/daemon/server.py`：`consume_queue` 改调 `get_snapshot_dict()`，消除 1 Hz 对 1 MB 冷快照的重复 `json.loads()`。
- **多主机遥测流不再将 `/v1/stream/hot` 推至 2–3 FPS**：
  - `cli/opsb_core/daemon/server.py`：仅主主机流触发 `notify_subscribers()`，辅助 NPU/CPU 主机流数据仍随主帧合并下发而不重复唤醒 SSE 订阅者。
- **修复 `build_hot_mesh()` 泄漏全部历史已停 worker 导致热帧膨胀至 92 KB**：
  - `cli/opsb_core/agents/manager.py`：修复 `seats.get((problem, seat), w)` 缺省回退自身导致 76 个历史已停 worker（82 KB）每帧全量推送给 `Parhelion.app` 的 Bug，改为仅保留非停止席位及命名席位当前代表。
- App 版本为 `5.6.7` build `69`（需重启守护进程激活 `state_cache.py`/`server.py`/`manager.py`）。

## 5.6.6 — 终结对账重复回填风暴、打破 Profiler 冷跑死循环与消除子进程管道 FD 泄漏

- **终结 `sync_reconciler.py` 对已超越 `Pass(score=None)` 提交的无限重复回填**：
  - `cli/opsb_core/services/sync_reconciler.py`：`needs_score_backfill()` 对已具备其他榜首 `board_submission_id` 的 `best_score_bound` 且已有逐例计时的超越提交返回 `False`；`_reconcile_one_candidate()` 按 `board_submission_id` 身份比对而非浮点分值比对，彻底阻止榜首 0.01 分衰减触发重复追加 `submit-queue-outcome.jsonl` 与反复冲刷 `cli_bridge` 缓存。
- **打破 `plausibility.py` × `device_broker.py` 冷跑禁 Profiler 死循环（消除 146–204s 空烧 NPU 锁）**：
  - `scheduler/plausibility.py` & `scheduler/case_bench.py`：硬件 `msprof` 纯倍速告警改由独立 `profiler` 复测（10% 内）或跨 SHA/多次运行共识（≥2 不同 SHA 或 ≥3 次运行在 25% 内）确认并推进 `previous_best_us`，不再触发禁 profiler 的冷跑；`pending()` 仅在存在需冷校验的 `event` 或带宽下限告警且该 SHA 尚未跑过冷会话时返回 `True`，避免单 SHA 陷入无限冷跑循环。
- **修复守护进程子进程 `PIPE` FD 泄漏并加固账本回归**：
  - 新增 `cli/opsb_core/process_io.py`，并在 `agents/adapters.py`、`daemon/npu_stream.py`、`drivers/antigravity_acp.py`、`drivers/codex_appserver.py` 退出/重连路径中显式关闭 `stdin`/`stdout`/`stderr` 与 RPC 日志句柄；补充 `measurement` ID 误传作 `hypothesis_id` 的回归测试。
- App 版本为 `5.6.6` build `68`（`scheduler/plausibility.py` 与 `scheduler/case_bench.py` 在独立子进程即时生效；`sync_reconciler.py`/`adapters.py`/`npu_stream.py` 待下次安全重启守护进程生效）。

## 5.6.5 — 同 SoC 跨主机 Profiler 配对、防瞬时 `board=0.00` 门禁风暴、RE 尾部错误提取与 RESTORE 文案修复

- **切换 NPU 主机（如 `npu → npu2`）后保留同 SoC 硬件 Profiler 估分配对**：
  - `scheduler/estimator.py`：`_case_bench_pair()` 优先沿用同主机配对与 A/B 交替配对；仅当无可用同机基线时，新增同官方输入、同非空 SoC（如 `ascend910b3`）且**仅限 `profiler` 硬件任务计时**的跨主机兜底配对，彻底解决换机后 `case_map=unmapped` 题（如 `QuantScaleCalib`/`SgemmFp16Cube`）退回 `0 receipt(s)` 失明的问题（`event` 计时仍严格同机隔离）。
- **消除队长排名缓存瞬时缺失引发的 `board=0.00` 门禁误放风暴**：
  - `cli/opsb_core/services/board_refresh_service.py`：`current_board()` 在队长 `target` 一致且仅瞬时缺失 `team_id`/`team_name` 时复用已落盘的 `live-board-tbest.json`，不再把榜单清空为 `{}`。
  - `scheduler/estimator.py`：`get_problem_ledger()` 记录 `_board_matched`，在 `best` 榜型下若榜单未匹配且无条目（`board-unknown`）而本地已有 `Pass` 回执时回落 `replayed_score`，防止瞬时 `board=0.00` 对旧 SHA 打出虚假高增益 `READY`。
- **修复 `RE` 摘要截头隐藏真实 ACL 错误码**：
  - `scheduler/case_bench.py`：`failure_detail()` 对多行日志反向匹配错误行（`RUN ERROR` / `ACL call failed` / `Traceback` / `SIGSEGV` 等）并从错误行起输出，无匹配时取尾部 200 字符，确保 `digest` 与压缩截断后仍保留关键错误码。
- **修复 `[RESTORE]` 暂缓文案自相矛盾**：
  - `scheduler/gate.py`：`BELOW_BEST_IN_RESTORE` 在 `UCB_vs_best >= floor` 时准确标注 `but restore-explore gate not met`，不再输出矛盾的 `UCB_vs_best=+2.93 < +1.90`。
- App 版本为 `5.6.5` build `67`（`scheduler/*` 与 `board_refresh_service.py` 在独立子进程即时生效）。

## 5.6.4 — 消除守护进程热帧 CPU 飙高、SSH 255 断线报错、负均值门禁降级与校准回执防泛洪

- **消除守护进程每秒全量扫描数千测试记录引发的 129% CPU 与 `/v1/stream/hot` 卡顿**：
  - `cli/opsb_core/services/test_runs.py`：`registry_view()` 改用 `os.scandir` 按 `mtime` 取 Top `max(limit*4, 64)` 窗口叠加活跃运行集，并配 512 项文件指纹 `lru_cache`，稳态重复热帧零 JSON 解析。
  - `cli/opsb_core/daemon/server.py`：`_test_registry(ws)` 增加 0.8s 跨 SSE 订阅者共享 TTL 缓存，避免多连接重复扫描。
- **修复 NPU 隧道中途掉线（`SSH exit 255` / 零用例执行）误报 `finished 0/N`**：
  - `scheduler/case_bench.py`：即使 CPU 预编译成功（`built=True`），若远端返回 `255` 或非零退出且所有阻塞用例均为 `NOT_RUN`，则产出 `exit_code=1` 并写入明确 `report["error"]`，不再误导 worker 排查正常内核。
- **防止 `keep-best` 榜型下负均值宽 σ 候选被标为满优先级 `READY`**：
  - `scheduler/gate.py`：`EXPECTED_IMPROVEMENT` 命中但 `delta_expected <= 0` 时降级为 `EXPLORE` 档与 `0.0` 优先级，保留探索可提交性同时防止压过正向增益候选。
- **限制新派发 `bench-author`/`harness` 席位的历史回执泛洪**：
  - `cli/opsb_core/agents/manager.py`：`deliver_judgements()` 仅投递席位创建前 5 分钟至今的全部回执，以及更早历史中最近 3 条终态回执（`MAX_BACKFILL_CALIBRATION = 3`），避免新席位开局被数十条多日前旧回执灌满上下文。
- App 版本为 `5.6.4` build `66`（`scheduler/case_bench.py` 与 `scheduler/gate.py` 在独立子进程即时生效；`test_runs.py`/`server.py`/`manager.py` 待下次安全重启守护进程生效）。

## 5.6.3 — 变体 Oracle `run()` 校验、队列视图细粒度缓存与空窗 Profiler 快速退出

- **拦截损坏的 `local/*` 校准变体进入套件**：
  - `scheduler/suite.py`：`_ORACLE_CHECK_SCRIPT` 新增官方模板 `reference.py:run()` 执行校验路径（临时目录隔离并在 `finally` 还原 `base_case`），对 `parhelion_suite_propose` 提交的变体在落盘前实际运行参考实现并校验输出有限性，拦截诸如形状约束冲突或非有限值的坏变体进入 `suite.json`。
- **细粒度解耦 `cli_bridge` 队列缓存并缓存 `PENDING` 判定**：
  - `scheduler/cli_bridge.py`：`shared_sig` 改用 `Pass` 回执的 `calibration_marks` 替代整文件 `submit-queue.jsonl` mtime；`estimate_evidence` 仅依赖当前 `sha` 及 `baseline_shas(title)` 的报告签名与 `.case-map.json`，避免其他题目/SHA 的测试或无关队列写入冲刷全部缓存；新增 `pending_verdict_cache.json`（上限 64 条，跳过带动态秒级倒计时的 `RATE_WAIT`）。
- **消除早期 RE 触发的 300s `msprof` 导出空等**：
  - `runtime/npu_runtime/profiler_capture.py`：`ProfiledSample.close()` 在 `run["windows"]` 为空（零个通过的计时用例）时立即终止 profiler 进程组，跳过无效的 300s `msprof` 导出等待，并避免对已主动终止的进程误记导出超时。
- App 版本为 `5.6.3` build `65`（本次全部 3 项修复均位于独立子进程 `scheduler/*` 与随 broker 分发的 `runtime/*`，无需重启守护进程即可即时生效）。

## 5.6.2 — 冷刷新跨进程加速、ACP 压缩防卡死与 CTMM 蒸馏提速

- **消除 `cold_recompute_ms` 21s 尖峰（跨进程签名磁盘缓存）**：
  - `scheduler/case_map.py`：将 `evidence_sig` 持久化进 `.case-map.json` 并统一 `write=True/False` 缓存查找，冷启动子进程在证据未变时跳过全量 `build()`。
  - `scheduler/cli_bridge.py`：在 `state_dir` 下新增带证据/配置签名校验的有界磁盘缓存 `held_verdict_cache.json` 与 `history_est_cache.json`，大幅削减重复的 `HELD` 门禁评估与历史 `COMPLETED` 回放估算。
- **修复 ACP `compact()` 把 worker 困在 `status="compacting"` 及 404 会话自愈**：
  - `cli/opsb_core/agents/adapters.py`：`AcpWorkerAdapter.compact()` 在调用 `send_prompt` 前立即落位 `native_session_id`，并为真实生产压缩种子追加禁调工具只回 `ACK` 护栏（`COMPACT_SEED_ACK_GUARD`），避免模型在种子回合直接展开多分钟编码循环；`send_turn()` 捕获上游 `NOT_FOUND (code 404)` 时自动清会话并标记 `context_lost=True`，下回合自动无缝重建。
- **提升 CTMM 蒸馏消费吞吐 3×**：
  - `cli/opsb_core/guidance/monitor.py`：`memory_housekeeping` 每次轮询默认消费 `max_jobs=6`（可由 `collective_memory.distill_batch_size` 配置），消除 19 并发席位下的队列积压滞后。
- App 版本为 `5.6.2` build `64`（`scheduler/*` 独立子进程变更即时生效；`adapters.py` 与 `monitor.py` 变更待下次安全重启守护进程生效）。

## 5.6.1 — 实战稳定性修复：`cli_bridge` 提速防超时、`build_only` 回退、自动代交护栏与 SIM/登记表优化

- **消除 `cli_bridge status` 30s 超时风暴（`29.9s → 16.8s`）**：
  - `scheduler/case_map.py`：`local_catalog` 按 `mtime` 降序仅解析最新至多 10 份正式报告（避免全量反序列化数千份历史报告）；`current` 增加基于轻量证据签名的进程内缓存。
  - `scheduler/case_bench.py`：`catalog` 对不可变 40 位提交 SHA 增加进程内缓存，消除重复 `git show` 子进程。
  - `cli/opsb_core/ipc_bridge.py`：缓存态桥接超时或失败时增加 15s 退避并回落至 5 分钟内陈旧缓存（`opsb daemon reload` 可热加载生效），避免连续 30s 阻塞守护进程冷刷新。
- **修复 `build_only` 回退 NPU 编译 `rc=128`**：`runtime/npu-test.py` 对所有模板 `build_only`（含 CPU 失联后回退到 NPU 主机）统一优先走 `cpu_build.run` 本地归档无锁编译，不再依赖远端 `git fetch origin` 检出未推送 SHA。
- **自动代交护栏与校准席配额修复**：
  - `scheduler/cli_bridge.py`：`_clean_pass` 要求点估计 `delta_expected > 0`，阻止 120s 无人值守平台自动代交在高 `sigma` 下发出负期望候选（保留 worker 显式提交 `EXPECTED_IMPROVEMENT` 的权限）。
  - `scheduler/suite.py`：`propose_variants` 的每题 20 条上限按 `origin` 独立计数，不再因预置 `local/*` 变体锁死 `bench-calibrator`。
- **SIM 防踩坑与测试登记表 UI 修复**：
  - `cli/opsb_core/services/state_card.py`、`scheduler/cpu_sim.py` 与 `cli/opsb_core/services/test_runs.py`：状态卡改为优先引导 `build_only/probe/smoke/standard/final`，自动识别 TmSim 与 `__schedmode__`/`__mix__`/Zero-TPipe 不兼容并提示勿写 `#ifdef __CCE_KT_TEST__` 垫片。
  - `Sources/Parhelion/Domain/TestRunModels.swift` 与 `TestRunRegistryView.swift`：`SIM`/`BUILD` 行显示 `PASS`/`OK`/`FAIL` 而非 `0/0 例`，展开区展示状态、主机、耗时、不兼容提示与可复制的 `detail.error`。
- App 版本为 `5.6.1` build `63`（热重载模块执行 `opsb daemon reload` 即时生效；其余守护进程内变更待下次安全重启生效）。

## 5.6.0 — NPU 与 CPU 异构调度

- 独立管理 NPU 执行池和 CPU 编译/仿真池。用 `opsb ssh pool --cpu --add <alias>` 加入 CPU 主机。CANNLab 设置和监控同时显示两类主机。
- `opsb test --level sim` 和 `parhelion_test(level="sim")` 在 CPU 上仿真已提交的 SHA。仿真不占用 NPU 锁，仅提供正确性反馈。正式验证与 A/B 测速继续在真实 NPU 上执行。
- 模板的 `--build-only` 和判题工具链检查优先使用 CPU 池。参考用例在 ABI 兼容时复用 CPU 编译出的二进制。同一次 A/B 的两个版本使用同一主机编译，传输或加载故障时整组在 NPU 主机重编。用 `cpu_compile_offload: "off"` 可关闭正式验证的跨主机编译。
- S1 体检新增配置驱动的源码静态预检（`device.kernel_preflight_rules` 与 `<ws>/.parhelion/preflight-rules.json`），默认剥离注释并在已提交树上扫描，命中 `severity="block"` 时由 `health_preflight_holds`（默认开）拦截为 `KERNEL_PREFLIGHT_BLOCK`（显式 `intent=probe` 仍放行提示）。
- S2 门控新增 `low_gain_min_weighted_delta` 开关（默认 `0.0` 保持兼容，可经 `opsb queue config --gate low_gain_min_weighted_delta=4.0` 按 `weight * delta_expected` 过滤低权重微调噪音提交）。
- App 版本为 `5.6.0` build `62`。

## 5.5.0 — 多账号 CANNLab 云主机编排、卡时监控、轮询抢卡与隧道直连

> 取代原设置中的 NPU SSH 配置页；需重启守护进程并重编安装 `Parhelion.app`（`5.5.0` build `61`）。

- **多账号 CANNLab 凭据与配置隔离（CLI + GUI）**：
  - 新增 `cli/opsb_core/services/cannlab_core.py`、`cannlab_login.py`、`cannlab_service.py` 与 `opsb cannlab account add|login|logout|remove|web-token|import-zip`。
  - 默认自动识别系统 `cannlab` 主账号；其余账号使用独立 `~/.parhelion/cannlab-profiles/<id>` 隔离 `HOME`、`credentials.json`、私钥与隧道操作记录。支持无痕/手动回调（PTY `cannlab login --manual`）、浏览器回调与凭据 ZIP 导入。
  - `cli/opsb_core/worker_sandbox.py` 将 `cannlab_accounts.json`、`cannlab-profiles` 与 OAuth 回调目录 `cannlab-logins` 纳入 macOS Seatbelt 禁读列表。网页 Token 推荐通过 `web-token --stdin` 输入。
- **1-N 服务器启停、隧道绑定与错误诊断**：
  - 支持单/多服务器并发或批量启停、异常重启恢复（`env recover`）与信息检查（`env inspect`）。
  - 结构化识别资源不足（`devenv.0003` / `unschedulable` / `no_resources`）、卡时耗尽（`quota_exhausted`）、认证失效（`auth_error`）、运行异常（`runtime_exception`）与隧道故障（`tunnel_error`）。
  - `opsb cannlab connect` 自动建立后台 `cannlab port-forward` 隧道、软链账号私钥至 `~/.ssh/`、写入受管 `~/.ssh/config`（含 `IdentitiesOnly yes` 与 `StrictHostKeyChecking accept-new`），NPU 可设为主机或加入设备池。CPU 默认仅连接 SSH；命令行显式传入 `--force-npu-bind` 后可绑定至 NPU 池。隧道切换端口或断开时会清理对应的 SSH ControlMaster。
- **后台轮询抢卡（`opsb cannlab poll`）**：
  - 新增 `cli/opsb_core/services/cannlab_poll.py`，针对资源不足自动按配置间隔后台重试，遇到认证或额度错误立即停并报错；成功开机后可自动建立隧道并绑定 Parhelion 主机/设备池。
- **卡时状态与设置界面替换**：
  - 新增 `cli/opsb_core/services/cannlab_quota.py`：支持接入 GitCode 网页 Token 查询 `overview?type=cann`（A2/A3/A5 卡时与 CPU 核时、CANN 积分），并持续记录本地观测运行时长与估算卡时。
  - 新增 `Sources/Parhelion/Features/Settings/CANNLabSettingsTab.swift`、`CANNLabSheets.swift`、`Domain/CANNLabModels.swift`、`Core/OpsRepository+CANNLab.swift` 与 `Features/Contest/ContestStore+CANNLab.swift`，在 `SettingsRootView.swift` 中替换 `SSHSettingsTab`（保留折叠式外部非 CANNLab SSH 主机列表以兼容既有别名）。

## 5.4.1 — 三题端到端实测修复包：CTMM 归因净化、隔离流水线合流、ACP 兼容与一键整组派发

> 需重启守护进程生效；建议同步重编安装 `Parhelion.app`（`5.4.1` build `60`）。

- **CTMM WhisperCard 归因防污染与空心蒸馏拦截**：
  - `cli/opsb_core/guidance/monitor.py` 与 `config.py` 新增 `whisper_win_speedup_min`（默认 `1.03`）与 `whisper_min_lag_sec`（默认 `10s`），并核对测试启动时间晚于下发时间，杜绝负提速/退化或在途测试被误算为 `next_best` 客观胜利与 Bandit 胜率。
  - `cli/opsb_core/memory/distiller.py` 扩展过滤空心 `probe` 摘要与纯后勤/DNS/分支同步抱怨文本，避免无机制噪声落入 `crystals.jsonl`。
- **隔离 Codex 流水线 `integrator` 跨席位安全同步**：
  - `cli/opsb_core/agents/seat_checkout.py`、`seat_environment.py`、`adapters.py` 与 `seat_plan.py` 新增 `snapshot_refs` / `sync_refs`，严守 `public_file` 白名单，启动与每轮前自动将同题已发布 `sprint-impl-*` / `board-champion` / `latest-pass` 同步到容器内 `refs/remotes/squad/*`，断网 Colima 下即可直接 `git merge --squash squad/sprint-impl-*` 完成合流。
- **工作树与多 Harness 稳定性修复**：
  - `cli/opsb_core/drivers/brief.py` 与 `seat_checkout.py` 在复用已有工作树前自动检测并恢复 `(detached HEAD)`（保留提交与未提交改动），修复 Codex 启动时 `symbolic-ref` 退出 128 崩溃。
  - `cli/opsb_core/drivers/antigravity_acp.py` 兼容 `agy acp 1.5.20` 启动目录超时返回 `models: null` 的场景，在目录缺失时回落直接调用 `session/set_model`。
  - `cli/opsb_core/drivers/codex_appserver.py` 对零工具调用、零输出的瞬时传输/路由断连（如 `workspace routing discovery failed` / `responseStreamDisconnected`）增加 1 次退避重试，绝不重试 401/402/429 鉴权或配额故障。
- **GUI 一键整组协作与 S1 Host/Event 倒挂告警**：
  - `Sources/Parhelion/Core/DaemonClient+Agents.swift`、`AgentMeshSpawnSheet.swift`、`AgentMeshView.swift` 及 `AgentMeshView+Navigation.swift` 在派发弹窗中新增「整组协作（`pipeline` / `dual` / `full` / `explore` / `race`）」一键启动与席位预览，并新增 `ParhelionTests` Swift 测试目标。
  - `scheduler/health.py` 在 S1 体检中新增 `host_overhead_inversion` 告警：当同输入 `profiler` 变快但 `event_min_us` 相对基线恶化超 1.5× 且差值 ≥ 30 µs（如每次调用 `aclrtMalloc/Free` 隐藏在 `msprof` 之外）时即时标黄降权。

## 5.4.0 — 全量提交审计驱动的“快·好·省”提交引擎升级与 CTMM 生产加固

> 需重启守护进程生效；建议同步重编安装 `Parhelion.app`（`5.4.0` build `59`）。

- **Track A · CTMM 生产加固与反投毒闭环**：
  - **KB 反投毒对齐 `v5.1.0`**：`memory/schema.py` 在 `UtilityStats` 新增向后兼容 `win_records`；`memory/stigmergy.py` 的 `promote_to_kb()` 不再伪造 `"a1b2c3d"` SHA、不再编造 `1.15` 加速比、不再把单题 SHA 复制为跨题 `paired` 证据，且强制 `force_unverified=True` 与 `author_role="ctmm_auto"` 隔离为待核验草稿。
  - **截断空心回执噪声蒸馏**：`memory/async_distiller.py` 的 `enqueue_receipt()` 先从工作区账本、git commit subject 与判题错误提取真实机制；`memory/distiller.py` 在确定性模式下拒绝将裸 `"<Problem> receipt Pass score=..."` 写入 `crystals.jsonl`（返回 `NOOP`）；`drain_distill_queue()` 将已完成队列行封顶保留最近 2,000 条；`build_default_llm_adapter()` 严校 `http://`/`https://` scheme。
  - **热重载安全与 SQLite 图隔离**：将持后台线程与队列的 `memory.async_distiller` 从 `HOT_MODULES` 移入 `STATEFUL_MODULES` 并在热重载请求中显式拒绝；`memory/graph_store.py` 将 CTMM WAL 投影拆至独立 `state/memory/graph.db`（迁移时无损导入旧 `agent_bus.db` 的 `whisper_deliveries`），彻底移除有并发撕裂风险的 `immutable=1`（空闲只读走临时快照，macOS `cp -c` 跨卷失败自动回落普通 `cp`）。
- **Track B · 基于 754 发历史回执审计的提交引擎与标定修复**：
  - **`Compile Error` 纳入逃逸锁与 `escape_zero`**：`scheduler/calibration.py` 与 `agents/manager.py` 将线上 `Compile Error` 纳入逃逸判定，阻断本地/线上工具链差异导致的连续 CE 空烧。
  - **`ESCAPE_ENV_MISMATCH` 连败熔断**：`scheduler/wa_repro.py`、`scheduler/gate.py`、`services/gate_view.py` 新增 `max_unrepro_streak`（默认 `2`，可经 `opsb queue config --gate` 调节，`0` 关闭），连续 `>=2` 次未复现线上失败且无新 Pass 时暂停自动放行（单次未复现仍保留原 `ESCAPE_UNREPRODUCED` 出口）。
  - **消除停滞告警回填重放风暴与回执时序倒置**：`agents/judge_feedback.py` 先规范去重并将全部终态付费发数计入 6 发窗口，`agents/manager.py` 对早于本题最新回执 24 小时以上的历史停滞不重发告警；`scheduler/receipts.py` `placed()` 对全部覆盖行（含 `judge-reconcile`/`judge-history`）一律保回首个日志槽位。
  - **`best` 榜不因失败/旧快照清零基线分**：`scheduler/estimator.py` 在 `best` 赛制下保留最高 Pass 与 `replayed_best`，避免 `current_score=0.0` 造成虚假正增益。
  - **19 vs 15 逐对边际共识用例映射**：`scheduler/case_map.py` 新增 `assignment_consensus` 映射模式，在整组全排列无法一致时按逐对投票恢复稳定映射。
- **Track C · “快·好·省”进攻型刷分架构升级**：
  - **快（NPU 防饥饿 + SSH 复用）**：`runtime/npu_runtime/device_broker.py` 将 `STARVATION_SEC` 从 `1800s` 降至默认 `90s`（`OPSB_STARVATION_SEC` 可配），防止大量投机 `probe` 饿死 `final` 验证；`scheduler/case_bench.py` 与 `runtime/npu-test.py` 接入共享 `ControlMaster=auto / ControlPersist=120 / ControlPath=/tmp/opsb-ssh-%C`（`OPSB_SSH_MULTIPLEX=0` 可关），消除并发 `kex_exchange` 断连并省去逐次握手延迟。
  - **好（去 `event_warm` 赢家诅咒）**：`scheduler/timing.py` 新增 `best_minima(..., stat, across_runs)` 与 `minima_by_regime(..., event_robust=True)`；`scheduler/receipt_predict.py` 对事件计时改用“单次下模中位数 + 跨次中位数”，消除多跑取 `min()` 带来的正向噪声偏置（`profiler` 仍沿用精确最小值）。
  - **省（Frontier Top-5 空间 ROI 调度与雷达）**：`scheduler/gate.py` 新增 `headroom_roi_weighting` 开关（默认开，按 `frontier_top5 - current_score` 加权队列排序，不改变 S1–S3 门禁门槛）；`parhelion_report(view="sweep", metric="roi")` 输出按 Top-5 加权空间排序的全场 ROI 雷达（严守 4KB 与 MCP 工具表字节预算）。

## 5.3.1 — Collective Thought & Memory Mesh (CTMM) Phase 2

- 本地实验、线上回执与交接摘要进入持久化去重队列，默认每 180 秒后台蒸馏一批、每小时衰减信息素。默认使用确定性蒸馏。可在 `collective_memory` 启用 `llm_distill_enabled` 并设置 `llm_distill_endpoint`（完整的 OpenAI 兼容 chat completions URL）及可选 `llm_distill_api_key_env`，模型请求超时后走确定性路径。
- 晶体继续保存为 JSONL，并同步到 `agent_bus.db` 的 WAL 图。历史边保留生效与失效时间，新发现的边界给相似模板补充 caveat，低语卡优先配对相连的边界。
- 已归因的低语卡驱动跨模型与执行单元路由。停滞或规模失配时，指导卡可附正交种子。低语卡上限仍为 1,620 字节。
- `opsb memory status|list|graph|roi` 支持只读检查及 `--json`，`distill` 和 `decay` 显式运行维护。守护进程提供 `/v1/memory/overview`、`/v1/memory/crystals`、`/v1/memory/crystals/<id>/refute` 和 `/v1/memory/decay`，Phase 2 内存模块纳入热重载。

## 5.3.0 — Collective Thought & Memory Mesh (CTMM) Phase-1 MVP（集体思维结晶、7 维跨题瓶颈路由、对比式低语卡与信息素闭环）

- **新增轻量独立子包 `cli/opsb_core/memory/`（零第三方依赖、纯 Python stdlib + 文件锁原子 JSONL、支持热重载）**：
  - `schema.py` / `crystals.py`：定义 5 类原子 `ThoughtCrystal`（`pivot`、`analog_template`、`near_miss`、`micro_cliff`、`dead_end_boundary`），强制执行 `<= 180 tokens` 叙事预算、4 级证据阶梯（`online_receipt` / `final_msprof` / `probe` / `hypothesis`）、复核 `verify_workspace_evidence()` 防幻觉降级、Mem0 风格 `ADD / UPDATE / REFUTE / NOOP` 去重整合、A-MEM 卡片盒动态联结与 Graphiti 双时态证伪（`status: active|refuted|superseded` + `valid_until` / `refuted_by`）。
  - `signature.py`：复用 `knowledge/store.py::_BOTTLENECK_KEYWORDS` 构建 7 维 `BottleneckSignature`（`bottlenecks`、`exec_unit_shift`、`regimes`、`dtypes`、`tbest_tier`、`error_class`、`memory_pattern`）与跨题结构同构打分公式（`0.40*sim + 0.25*decayed_pheromone + 0.20*evidence + 0.15*cross_bonus`），使跨题底层硬件瓶颈同构优先于表面同题词面重合。
  - `distiller.py`：监听 5 类认知拐点（`>=1.15x` 提速跃迁 / `+1.5` 线上增益、Near-Miss 精度/资源边界、连续失败转绿顿悟、显式 `parhelion_note` 洞察/失败、上下文压缩交接），以 `<=25` 行 / `<=3K` 输入 Token 滑动窗口调用 `agents.role_models.knowledge`（默认 `gemini-4-hydrogen-high`）异步蒸馏，并内置 100% 确定性零 LLM 结构化降级通道。
  - `whisper.py`：构建严格控制在 **`<= 450 tokens / 1620 bytes`** 内的对比三元组 `WhisperCard`（`Working Analog + Dead-End Boundary + Orthogonal Seed`），落实抗盲从与防骚扰护栏：20 分钟每席位冷却、连续提速心流期绝对静默（`speedup >= 1.05x`）、已见晶体与近期账本 Shingle Jaccard `>= 0.75` 新颖性过滤。
  - `stigmergy.py`：实现信息素贝叶斯更新、指数半衰期衰减 $e^{-\lambda \Delta t}$（$\lambda = 0.03/\text{hr}$）、连续 3 次忽略移入冷检索池、经验性证伪自动派生 `dead_end_boundary` 警示晶体，以及跨 `>=2` 题产生客观 `next_best` 提速时自动晋升至 5-Pillar Triad KB。
  - `projection.py`：生成 `.parhelion/dossier/collective.md`（`< 1.6 KB` 渐进式披露索引）、`Startup Pack` `Collective Seeds`（共享 Section 5 预算、严格守住 6000-token 总上限）及 `parhelion_recall(scope="collective")` 全量下钻检索。
- **无缝挂钩与零打断热重载**：
  - `config.py` / `drivers/base.py` 新增向后兼容 `collective_memory` 配置段（默认启用）；
  - `guidance/monitor.py` / `dossier.py` / `cards.py` 集成 `collective.md` 刷新、`parhelion_test_wait` 顺风车 `whisper` 投递与 `follow_whisper()` 客观提速归因；
  - `mcp/handlers_ledger.py` / `mcp/schemas.py` 支持 `parhelion_recall(scope="collective", ids=...)` 并保持 MCP 工具表严格低于 `14,950 B` 上限；`ledger/auto.py` 接入零阻塞确定性拐点蒸馏；
  - `daemon/hot_reload.py` 将全部无状态 `memory.*` 模块纳入 `HOT_MODULES`，支持 `opsb daemon reload` 零中断原地热更新。
- **测试与验证**：新增 `cli/tests/test_v5_3_collective_memory.py`，全量 `pytest` 100% 通过（0 失败），并在真实赛场工作区完成突破晶体冷启动与跨题 `WhisperCard` 实测校验。

## 5.2.0 — 计时与门控系统性修复（周期-2 双峰 `msprof` 振荡、4× 假回退与跨计时源隔离、`probe`/`final` 计时护栏）

- **Bug #1 · 根治 Ascend 910B3 周期-2 双峰 `msprof` 振荡与朴素中位数锁死**：
  - **硬件根因定位**：在全量 7,337 条历史 `msprof` 采样中定位 1,592 条双峰/984 条严格奇偶交替案例——Ascend 910B3（20 AI Core × 2 AIV = 40 AIV）对 `blockDim=1` 微内核轮询分发至相邻 AIV 对时，首个 AIV 唤醒休眠 AI Core 引入固定 `+1.5~2.4 µs`（高模），同核第二个 AIV 命中已唤醒核心运行在真实热态（低模，与线上评测一致），在连续 40 次发射后（以及大张量 I/O 空闲导致核心重新休眠后的用例 15）均呈严格奇偶交替。此前 `FAST_CASE_REPEATS = 7` 为奇数，50% 运行落入 4 高 3 低相位导致 `median_us` 锁死在高模（+100%~150% 假回退）且 `verdicts.cv()` 将 55%+ 振荡用例误标 `noisy=True`。
  - **采样层与统计层双修复**：`scheduler/suite.py` 将 `FAST_CASE_REPEATS` 从 `7` 调整为偶数 `8`（保证 4 低 + 4 高相位对称）；`scheduler/timing.py` 新增 `lower_mode_samples()` 与 `robust_median()`（双簇各 `>=2` 样本、间距 `>=1.15×` 且 `>=0.25 µs`、簇内紧致且带反热节流单调升阶保护），接入 `source_minima()`、`scheduler/case_bench.py` 的 `warm_timing()`（记录 `bimodal=True` 与 `raw_median_us`）及 `scheduler/verdicts.py` 的 `cv()`，同时对磁盘上已有的 7 样本历史报告相位不变。
- **Bug #2 · 根治 `case_bench_paired` 4× 假回退（`QuantScaleCalib 2fd410f`）与 `receipt_per_case` 单侧 `despike` 误伤（`BucketPackMask e3c78ef`）**：
  - **同源与同仪器隔离**：`scheduler/timing.py` 新增 `is_profiled_run()`、`minima_by_regime()` 与更新后的 `common_source()`：只要硬件 `profiler` 覆盖达到共享 `event` 用例的 `>= 2/3`（如 14/15 vs 15/15），优先使用 `profiler` 而非因单用例 `implausible` 丢弃全部 `msprof` 读数；同时在事件计时回退路径严格拆分 `event_clean`（未开 `msprof`）与 `event_profiled`（`msprof` 注入导致 `aclrtEvent` 膨胀 4~6×），**绝不**将开 `msprof` 的 `event_us`（20–32 µs）与未开 `msprof` 的 `event_warm`（4–5 µs）交叉配对，同时消除 `QuantScaleCalib 2fd410f` 的 4× 假回退（`-24.38` → `+1.45` 投影）与 `CGTensorProduct 88ef695` 的 `-33.4 pt` 假正例。
  - **修复 `receipt_predict.despike()`**：`scheduler/receipt_predict.py` 在 `source == "profiler"` 时跳过事件慢模式去毛刺，并在 `event` 模式下传入 `cand` 跳过基线与候选同量级（`0.5x~2.0x`）的跨规模本地用例（如 `BucketPackMask` 用例 14 本地 1518 µs vs 线上 29 µs），消除 `0.18×` 假回退。
  - **Rule-12 多内核发射可见性**：`runtime/npu_runtime/profiler_capture.py` 新增 `assign_with_counts()`，在单次执行窗口含多于 1 个设备任务时标记 `profiler_tasks_per_exec` / `profiler_multi_kernel=True` 并在 `case_bench.build_digest()` 发出 Rule-12 单发射提示，同时保持累计任务时长完整。
- **Bug #3 · `probe`（`aclrtEvent`）与 `standard`/`final`（`msprof`）计时源明确护栏**：
  - `scheduler/verdicts.py`、`scheduler/case_bench.py`（`baseline_comparison()` / `compare_runs()` / `build_digest()`）、`cli/opsb_core/mcp/handlers_report.py`（`view="diff"` / `view="per_case"`）与 `cli/opsb_core/services/test_runs.py`（`level="probe"`）在检测到 `aclrtEvent` 与 `msprof` 计时源不匹配时一律显式标记 `timing_source_mismatch=True` 并附带提示，拒绝静默输出跨计时源伪加速比。
- **验证与回测**：
  - 148 条历史官方 `Pass` 回执全量离线回测：`receipt_per_case` MAE `2.24 → 2.03` / RMSE `4.56 → 3.54`（-22.4%），`case_bench_paired` MAE `6.50 → 5.59`（-14.0%），综合门控 MAE `2.86 → 2.60` / RMSE `5.76 → 5.05`（-12.3%），误放行 FP `10 → 9`，漏放行 FN `3 → 1`。
  - 新增 `cli/tests/test_v5_2_timing_and_gate.py`（9 项专项回归测试），全量 `pytest` 100% 通过。
- **运维提示**：本次改动全为 Python（`scheduler/*`、`runtime/npu_runtime/*`、`cli/opsb_core/*`），未改动 Swift 代码，**无需重编 `Parhelion.app`**；`runtime/npu_runtime/*` 随 `case_bench` 自动按哈希热下发至远端 broker；可在无在途评测窗口重启 `opsb daemon` 与 MCP 会话使新版本生效。

## 5.1.0 — 辅助席位架构（按角色路由与模型级配额隔离、OS 只读沙箱、门控校准与反投毒、两项生产缺陷修复）

- **WP-1 · 按角色模型路由与 `(driver, model)` 配额隔离**：
  - `cli/opsb_core/config.py` 新增向后兼容配置项：`agents.max_aux_workers`（默认 `4`）、`agents.role_models`（按角色映射主/备 `(driver, model)`）、`guidance.scout`（`max_per_problem_per_day=4`、`idle_ttl_minutes=20`）、`guidance.calibrator`（默认 `auto_spawn=false`）与 `guidance.kb_harvester`（默认 `force_unverified=true`）。
  - `cli/opsb_core/drivers/registry.py` 新增 `resolve_role_target()`（支持 `bench-author`/`calibration`→`bench_calibrator`、`doc_scout`→`scout`、`kb_harvester`→`knowledge` 别名归一化、显式覆盖优先、跳过熔断 `(driver, model)` 与不可用驱动自动沿 `fallback[]` 降级）及 `opsb driver role-model` CLI。
  - 全链路透传 `model` 与 `worktree_mode`：`agents/adapters.py`、`agents/bus_store.py`（幂等迁移 `ALTER TABLE agents ADD COLUMN model TEXT NOT NULL DEFAULT ''`）、`agents/manager.py`（`parhelion_agent_spawn` 支持可选 `model`；允许主控同驱动在**不同廉价模型**下派发 `scout`/`bench_calibrator`/`knowledge` 辅助席位同时保留主力席位防同质化门禁；`suspend_target()` 按故障分类拆分——429/配额/容量/`1308` 仅熔断 `driver:model` 而不波及同驱动其他模型，401/402/账单认证故障仍整驱动熔断；`build_hot_mesh()` 输出 `model`）、`agents/sprint.py`（新增 `role="bench_calibrator"`，对 `scout`/`recon`/`bench_calibrator` 统一使用 `worktree_mode="readonly"`）、`Sources/Parhelion/Domain/AgentMeshModels.swift`（`AgentWorkerHot.model: String?` 兼容旧守护进程解码）。
- **WP-2 · OS 级 Seatbelt 只读沙箱与子角色权限收紧**：
  - `cli/opsb_core/worker_access.py` 新增 `readonly_seatbelt_rules()`，对 `worktree_mode="readonly"` 及 `scout`/`bench_calibrator`/`knowledge` 发出 macOS `sandbox-exec` `(deny file-write* ...)`（封锁仓库/工作区、`bench-specs/`、`.agents/`，以及 `knowledge` 直写 `hardware`/`snippets`/`bugs`/`community` 目录），仅按角色白名单放行 `docs_mirror/web`、`staging/knowledge` 与 `/tmp`；同步在 `adapters.py` 为 Codex 下发 `sandbox="read-only"`、为 DSH 下发 `DSH_PERMISSION_MODE="read-only"`。
  - `cli/opsb_core/mcp/tools.py` 将 `bench_calibrator` 纳入 `WORKER_SUBROLES`（并映射旧 `bench-author`/`calibration`）：禁止 `bench_calibrator` 调用 `parhelion_submit_gate` / `escape_rebind` / `escape_reproducer`；禁止 `scout` 调用 `kb_record` / `test` / `submit_gate` / `suite_propose`；禁止 `knowledge` 调用 `submit_gate` / `test` / `suite_propose` 及将条目晋升为 `verified`。
- **WP-3 · 门控辅助闭环与反投毒治理**：
  - 新增 `parhelion_suite_propose` MCP 工具（`mcp/schemas.py`、`mcp/handlers_bench.py`、`scheduler/suite.py`）：仅允许 `orchestrator` 与 `bench_calibrator` 追加 `local/*` 变体，拒绝任何套件全局字段修改，限制单次 `<=4` 条、单题 `<=20` 条，标记 `origin="bench-calibrator"` 且默认 `perf=False`（`perf=True` 需在 `rationale` 中给出未解释残差依据），写入前强制经过 `normalize_variant()`、`case_bench.catalog()` 与有界纯 CPU `reference.py` Oracle 有限性/非 OOM 预检。
  - KB 反投毒门禁（`knowledge/evolution.py`、`mcp/handlers_kb.py`、`knowledge/query.py`）：对 `knowledge`/辅助角色核验 `(problem, sha)` 必须真实存在于 `submit-queue-outcome.jsonl`、`test_runs/`、`results/` 或题目 Git 提交（声称 `online_receipt` 必须命中官方回执账本）；强制隔离为 `status="unverified"` 并记录 `author_role`/`author_model`；禁止 `knowledge` 经 `parhelion_kb_feedback` 自晋升为 `verified`。
  - `doc_scout` 引文门禁与日配额（`mcp/handlers_ledger.py`、`guidance/scout.py`）：`scout` 提交 `parhelion_note(type="insight")` 必须给出可验证的磁盘文件路径或 `https://` URL 与非空 `actionable_next`；`scout.due()` 强制执行 `max_per_problem_per_day`。
  - 新增辅助席位并发上限（`agents.max_aux_workers`）、守护进程周期空闲回收器（`reap_idle_aux_workers()`）及 `guidance/calibrator.py` 触发助手（默认 `auto_spawn=false`）。
- **WP-4 · 两项线上生产缺陷修复**：
  - **修复 `Expected a dedicated seat branch` 误拒 `parhelion_agent_spawn` 分支**：`cli/opsb_core/agents/candidate_publish.py` 新增 `is_dedicated_seat_branch()`，在严格拒绝默认保护分支（`main`/`master`/`HEAD`/`develop`/`release`）的前提下，放行 `codex-*`/`antigravity-*`/`deepseek-*`/`claude-*`/`pi-*` 及与隔离工作树绑定一致的 `assigned_branch`，解除 `codex-architect-*` 等席位提交发布阻塞。
  - **修复 `escape_lock` 在 `2/2 formal final runs passed every variant` 后停留在 `pending` 的死锁**：定位根因为 P24 要求已记录 `reuse_session` 时至少需 1 次冷会话（`reuse_session=false`）复验，但 `case_bench.py` 未对挂起中的 `wa-repro` 坏 SHA 自动触发 `cold=True`，且 `retest.intercept` 会缓存拦截第二次复验。现于 `scheduler/wa_repro.py` 新增 `needs_cold_repro()` / `needs_repro_run()` 并在 `next_step()` 明确提示冷复验需求，`scheduler/case_bench.py` 在 `level="final"` 正式运行挂起坏 SHA 时自动启用 `cold=True`（`reuse_session=False`），`cli/opsb_core/ledger/retest.py` 放行挂起逃逸锁的 `final` 复验不再误命中缓存。
- **测试与构建**：新增 `cli/tests/test_v5_1_aux_workers.py`（13 项回归测试），全量 `pytest` 与 `swift build -c release` 全部通过。
- **运维提示**：本次改动涉及 `agents/manager.py`、`mcp/*`、`worker_access.py`、`scheduler/wa_repro.py`、`scheduler/case_bench.py` 及 Swift `AgentMeshModels.swift`；建议在零上传窗口重启一次 `opsb daemon` 并重新打包安装 `Parhelion.app`（`scripts/bundle_app.sh --install`）以启用模型徽章解码与守护进程新能力。

## 5.0.6 — 补齐 Codex ELF `.o` 遥测、榜首 SHA 播种新工作树与亚百微秒自适应采样

- **修复 `parhelion_elf_cold3_check` 对 `build_only` / `probe` Codex 席位缺失 `.o` 大小的问题**：
  - `cli/opsb_core/fast_feedback/common.py` 的 `_load_run_artifacts()` 在顶层 `result*.json` 缺失或不含二进制统计时，自动回退读取 `latest-bench.json` → `bench-runs/<run_id>/report.json["build_metrics"]`（兼容 `kernel_o_max_bytes` / `kernel_o_sum_bytes` / `kernel_o_total_bytes` / `kernel_o_files` / `compile_sec` / `template_instantiations`），同步惠及 `evaluate_elf_guard` 与 `parhelion_inspect(view="elf")`。
  - `runtime/npu-test.py` 的官方模板远端脚本（`REMOTE_TEMPLATE`）与 `run_3phase_validation()` 在 `build_only` 与全量模板路径下统一扫描 `*.o`、输出 `KERNEL_BINARY_STATS`，并将 `kernel_o_count` / `kernel_o_max_bytes` / `kernel_o_sum_bytes` / `kernel_o_max_text_bytes` / `kernel_o_files` / `top_symbols` / `template_instantiations` 持久化写入 `result-build.json`（及 `result.json`）。
- **新开冲刺工作树默认从当前在榜最高分通过 SHA 播种**：
  - `cli/opsb_core/drivers/brief.py` 新增 `resolve_board_champion_sha()`，结合 `results/score-snapshot.json` 与 `results/submit-queue-outcome.jsonl` 解析题目当前最高分 `Pass` 提交并校验其对象存在于本地 Git 仓库（支持跨工作树分支如 `sprint-dataflow` / `sprint-architect` 共享对象库）；
  - `prepare_session_worktree()` 在无显式 `base_sha` 且新建工作树/分支（覆盖 `replace` / `solo` / `architect` 等席位）时以该榜首 SHA 作为起点，本地不可用时平滑回退 `HEAD`，且严格不触碰已有工作树及未提交改动。
- **亚百微秒用例自适应 `repeats` 与毛刺裁剪 CV（保留 `v5.0.4` 10× 提速并消除 `<20µs` `noisy` 误杀）**：
  - `scheduler/suite.py` 新增 `FAST_CASE_US = 100.0` / `FAST_CASE_REPEATS = 7` 与 `fast_case_policy()`，经 `scheduler/case_bench.py` 下发至 `runtime/npu_runtime/case_batch.py` 与 `device_broker.py`；仅当计时用例首次热采样 `< 100 µs` 时自动扩展至 `7` 次重复（单用例额外 Die 耗时 `< 0.5 ms`），`>= 100 µs` 用例保持 `3` 次重复、非计时 `wa-repro`/`hidden-final` 变体保持 `1` 次，`keep_executed()` 与 `profiler_capture` 路径裁剪保持一致。
  - `scheduler/verdicts.py` 的 `cv()` 在样本数 `>= 7` 时对最低 `ceil(0.6 * N)` 个热样本计算变异系数（7 样本取最佳 5 个，滤除单/双次 `+2 µs` 调度毛刺同时保留真实抖动检出），3 样本路径行为保持不变。
- **测试覆盖**：新增 `cli/tests/test_v5_0_6_platform_fixes.py`（8 项回归测试），全量 `pytest` 通过（`1220 passed`）。
- **运维提示**：`cli/opsb_core/drivers/brief.py` 与 `fast_feedback/common.py` 不在守护进程热重载白名单内，需执行一次 `opsb daemon stop && opsb daemon start --background` 使新工作树播种与守护进程内 ELF 遥测生效；`runtime/npu_runtime/*` 随每次 `case_bench` 经 SSH 自动下发并由 `device_broker.ensure_broker()` 按哈希热替换，**无需手动同步远端 `runtime/`**，未改动 Swift 代码，**无需重编 `Parhelion.app`**。

## 5.0.5 — 多席位效率与配额保护：同题 `squad(all)` 隔离、ACP 配额熔断与边界压缩降噪

- **同题席位 `parhelion_squad(recipient="all")` 严格收敛至同题队友**：`cli/opsb_core/agents/manager.py` 的 `AgentMeshManager.squad()` 对绑定题目的 worker 席位将 `recipient="all"` / `to="all"` 仅投递至同题运行中的 `mates`（排除发送者），彻底消除 80%+ 跨题广播噪声与无效唤醒；仅主控（`orchestrator`）与无绑定题目的工作区级席位（如全局 `knowledge` / `problem == ""`）保留全工作区 `all` 广播能力。同步更新 `cli/opsb_core/drivers/brief.py` 与 `cli/opsb_core/agents/seat_plan.py` 明确 `all` 仅触达同题队友。
- **识别 Gemini 4 Neon / Antigravity ACP 纯文本配额与容量熔断**：`cli/opsb_core/agents/manager.py` 的 `PROVIDER_FAULT` 新增 `individual quota reached|model capacity` 匹配；`cli/opsb_core/drivers/antigravity_acp.py` 新增 `detect_acp_text_provider_fault()` 并在 `AcpSessionClient.send_prompt()` 检测到 `⚠ Individual quota reached` / `model capacity` 等 `end_turn` 文本横幅时直接抛出 `RuntimeError`（同时避免误判含 `429 us` 等普通正文回复），立即触发 `antigravity` 驱动级熔断，杜绝配额耗尽后的空转压缩与重试风暴。
- **跳过 `squad_turn` 与轻量 `build`/`probe` 完成时的边界压缩**：`cli/opsb_core/agents/compact_window.py` 新增 `is_test_boundary()`（仅 `standard` / `final` 且非 `build_only` 触发 `test_terminal`），并在 `should_compact()` 中支持 `squad_turn=True` 时跳过边界压缩（仅在触及 `agents.compact_tokens` 硬上限或 `70%` 窗口安全阀时仍触发 `hard_cap`）；`manager.py` 在 `squad_turn` 跳过期间保留未消费边界供下一正常回合评估。确认配置键精确为 `agents.compact_tokens`（区间 `[80000, 600000]`）与 `agents.compact_floor_percent`（区间 `[10, 100]`）。
- **修复 `parhelion_test(force_rerun=True, reason=...)` 30 分钟内仍命中去重缓存的问题**：`cli/opsb_core/mcp/handlers_bench.py` 在同时传入 `force_rerun=True` 与非空 `reason` 时自动透传 `remeasure=True` 至 `test_runs.submit`，确保端到端绕过 `retest.intercept` 与 30 分钟结果复用窗口。
- **测试覆盖**：新增 `cli/tests/test_v5_0_5_efficiency.py`（14 项回归测试）并更新既有广播断言，全量 `pytest` 通过（`1212 passed`）。
- **运维提示**：本次改动涉及 `agents/manager.py`、`agents/compact_window.py`、`drivers/antigravity_acp.py`（均不在守护进程热重载白名单内），需执行一次 `opsb daemon stop && opsb daemon start --background` 生效；未改动 Swift 代码，无需重编 `Parhelion.app`。

## 5.0.4 — 本地 Bench 6×–10× 提速：非计时正确性变体免重复采样、`final` 瘦身与 `plausibility` 同源比对

- **排除 `wa-repro` / `hidden-final` 变体的冗余计时与 Profiler 采样**：`scheduler/suite.py` 的 `timed_ids()` 显式排除 `origin` 属于 `("wa-repro", "hidden-final", "hidden_final")` 或 ID 以 `local/wa-`、`local/hf-` 开头的平台正确性变体（除非在 `suite["timed"]` 显式列出），`scheduler/wa_repro.py` 同步写入 `perf=False` 并将新增变体 `SEEDS` 由 `12` 收敛至 `6`。`runtime/npu_runtime/case_batch.py`、`device_broker.py` 与 `profiler_capture.py` 协同避免对非计时正确性用例记录冗余 profiler 窗口与多轮冷启动，彻底消除 46 例 `final` 单次独占 NPU 5–7.5 分钟的拥堵。
- **精简默认计时协议**：`scheduler/suite.py` 将 `DEFAULTS` 调整为 `warmup=1, repeats=3`，`final` 级别将 `repeats` 下限由 `7` 收敛至 `3`（保持满足门禁准入 `warmup >= 1, repeats >= 3`），在独占 Die 上保留高精度 `min_us` 同时把官方用例设备耗时减半以上。
- **修复 `plausibility` 跨源误报触发不必要 `cold=True`**：`scheduler/plausibility.py` 按同一计时来源（`profiler` vs `event`）比对历史最佳与复验一致性，避免跨源差异误触发 `reuse_session=False` 冷启动放大。
- **测试覆盖**：全量 `pytest` 通过（`1198 passed`），涵盖 `scheduler/tests/test_suite.py` 与 `scheduler/tests/test_case_bench.py` 的新增回归断言。

## 5.0.3 — 修复本地 `TLE`/`ERROR` 无法解除 `Runtime Error` 逃逸复现死锁

- **将 `"TLE"` 与 `"ERROR"` 纳入 `wa_repro.LOCAL_FAILURES`**：`scheduler/wa_repro.py` 此前仅将 `("WA", "RE")` 视为本地复现失败。当线上 `Runtime Error`（如核函数挂起触发设备 watchdog）在本地 `final` 复现变体上表现为 `TLE` 或 `ERROR` 时，`status()` 既不进入 `reproduced`，又因状态非 `PASS` 永不进入 `unreproduced`，导致逃逸锁永久死锁在 `pending`。现改为 `LOCAL_FAILURES = ("WA", "RE", "TLE", "ERROR")`，本地 `TLE`/`ERROR` 正常转入 `reproduced`，后续候选在同输入上全部 `PASS` 即可转入 `fixed` 并通过 S1 门禁。
- **测试覆盖**：`scheduler/tests/test_wa_repro.py` 新增参数化单测，覆盖 `bad_sha` 报 `TLE` / `ERROR` 复现转 `reproduced` 及候选全 `PASS` 转 `fixed` 并通过 `SubmissionGate.evaluate_safety()` 的端到端路径。
- **运维提示**：`parhelion_submit_gate`、`opsb bench wa-repro` 及守护进程 `invoke_bridge` 均经子进程加载 `scheduler/wa_repro.py`，**无需重启守护进程或重编应用**（`state_cache` 15 秒 TTL 到期或执行一次 `opsb daemon reload` 即可刷新缓存）；仅已常驻的 MCP stdio 进程内直调 `parhelion_escape_*` 需待该 MCP 会话重连后刷新内存中的 `wa_repro` 模块。

## 5.0.2 — 修复高并发桥接超时卡死自动提交、`opsb mcp call` 缺 `scheduler` 路径与非 `shape` 算子 `wa-repro --like`

- **解除 25 席位冲刺下 `ipc_bridge` 8 秒硬超时导致的自动提交冻结**：`cli/opsb_core/ipc_bridge.py` 将 `invoke_bridge` 默认子进程超时由 `8.0s` 提升至 `30.0s`（支持 `PARHELION_BRIDGE_TIMEOUT_SEC` 环境变量覆盖），不再静默吞掉超时或非零退出，改为向 `stderr` 输出单行诊断日志。14 题 / 百余次基准运行的冲刺中 `scheduler.cli_bridge status` / `drain` 耗时 9–12 秒时不再被误杀，队列卡片与自动提交恢复正常推进。
- **修复 `opsb mcp call parhelion_submit_gate` 报 `ModuleNotFoundError: No module named 'scheduler'`**：`cli/opsb` 入口与 `cli/opsb_core/config.py` 在存在同级 `scheduler/` 目录时自动将仓库根路径 `SUPERVISOR_ROOT` 加入 `sys.path`，并在 `handlers_bench.tool_parhelion_submit_gate` 中显式调用 `ensure_scheduler_path()`，CLI 直接调用与独立导入 `opsb_core` 均可稳定解析 `scheduler.*`。
- **修复 `wa-repro --like` 仅识别 `params["shape"]` 导致非 `shape` 算子（如 `SgemmFp16Cube`）长期困于 `ESCAPE_LOCK`**：
  - `scheduler/wa_repro.py` 的 `select_bases()` 支持在 `--like` 中通过 `"id"` / `"case_id"`（含去零整型如 `6`→`"06"`）直接命中官方用例；
  - `_elements(params)` 在无 `shape` 时支持按常见正整数维度组（如 GEMM `(B, M, N, K)`、3D 网格 `(batch, Nx, Ny, Nz)`）及通用维度键计算规模代理，忽略 `s_a`/`s_b`/布尔开关等非尺寸参数；
  - `plan_variants()` 同步支持对非 `shape` 命名维度生成精准的 `params` 覆盖。
- **运维提示**：`ipc_bridge` 位于守护进程热重载白名单（`HOT_MODULES`），`cli/opsb` 与 `scheduler/wa_repro.py` 经子进程执行；执行一次 `opsb daemon reload` 即可零停机激活全部修复，无需重启守护进程或重编应用。

## 5.0.1 — 修复双席位实验锁冲突与 `build_only` 失败结算/卡片显示

- **按席位隔离每题实验名额锁**：`test_runs.submit` 透传 `PARHELION_AGENT_ID` 至测试子进程，`npu_scheduler.schedule_test` 传入 `case_bench.run`，`case_bench.active_bench` 将 `.worker-experiment.lock` 按席位隔离为 `.worker-experiment.<agent_id>.lock`（无 `agent_id` 时回退原锁文件）。同题并行运行的混合双席位（如 AGY `architect` + Codex `worker`）各自运行 `probe`/`smoke` 时不再互相以 `exit_code=75` 误伤，而同一席位重复提交并发实验仍按预期延后。
- **修正 `build_only` 失败结算与通知摘要格式**：
  - `test_runs._finalize` 仅在 `exit_code == 0` 时将 `build_only` 运行标为 `finished`；非零退出码（含 `cmake --build` 常见的 `exit_code == 2`）标为 `failed`，剥离尾行 JSON 并提取首个编译器错误写入 `error`。
  - `test_runs.compact_line` 不再为无用例统计的运行渲染 `?/?`：`build_only` 省略计数并在失败时展示首个编译错误（或 `exit_code`），`deferred`（`exit_code == 75`）显示 `deferred` 状态并省略 `?/?`，其余运行仅在 `summary` 存在实际计数时展示 `{passed}/{total}`。
- **运维提示**：`test_runs.py` 不在守护进程热重载白名单（仅 `ipc_bridge` / `daemon.dispatch`）内，需重启一次 `opsb daemon` 使两项修复同时生效；未改动 Swift 代码，无需重编应用。

## 5.0.0 — Glass Lab（透明实验室）：物理 X 光机、秒级探针、诊断雷达与第一性原理席位

设计蓝图见 [docs/v5/00-MASTER-PLAN.md](../v5/00-MASTER-PLAN.md)。本版本面向「既不绕过平台、又不禁锢模型架构创新」的目标，将 Parhelion 从偏指令式控制面演进为低摩擦、高透明度的硬件优化实验室：

- **WP1 透明硬件 X 光机与历史视野（X-Ray Lab）**：
  - 新增只读 MCP 工具 `parhelion_inspect`（`elf`、`sdk`、`history_diff`、`stage_breakdown` 四类诊断视图，单次输出严格 ≤ 3800B，覆盖符号/段/指令热区、只读 SDK 镜像、近期公开演化 diff 与阶段耗时拆解）。
  - 隔离席位离线 Git 快照（`seat_checkout.py`）默认放宽至最多 20 层公开历史提交（超体积上限时自动降级回 1 层），并在主机存在 SDK 镜像时以只读方式挂载至容器 `/opt/parhelion-sdk`（`seat_environment.py`）。
- **WP2 秒级探针闭环与非阻断提醒（Probe Loop）**：
  - `parhelion_test` 新增非正式 `level="probe"`（最多 3 个代表性用例、免正式缓存复用）与可选内联等待参数 `wait_sec`（0–45 秒），大幅压缩快速结构试错往返；`probe` 不污染正式证据与重测拦截。
  - 近似重复 diff 降级为非阻断的 `advisory_near_duplicate` 提示，不再强行拦截实验提交；`parhelion_submit_gate(intent="probe")` 返回 `probe_safety`（含 `rollback_target_sha` 与 `rollback_ready`）。
- **WP3 诊断雷达卡与情报优先 Brief（Radar & Brief）**：
  - 全面重写 `guidance/cards.py` 全部 6 类引导卡（≤ 800B），移除「只改一处」「强制引用 `G-N`」等指令式枷锁，改为纯客观差距与瓶颈雷达，在 `scale_mismatch` 上显式给予架构/数据流重写绿灯，并按客观 `next_best` 自动判别采纳。
  - `compose_session_brief` 升级为情报优先布局（≤ 1500B，首行即呈现榜首差距与加权提分空间），赋予 worker 端到端架构改写主权；`dossier.py` 与 `state_card.py` 同步引导使用 `parhelion_inspect` 与 `probe`。
- **WP4 第一性原理架构师席位、防误杀与高频同伴协作（Architect & Peer）**：
  - `parhelion_sprint_start` 新增 `mode="explore"`（每题并行开启 `solo` + `architect` 双席位）与 `role="architect"`（聚焦零 TPipe / 裸 UB / 专用调度等大跨度架构重写，限定使用 `probe`/`smoke`/`build_only` 与只读预览门禁）。
  - 停席保护（`_stop_seats`）：默认保护正在 `compacting` 或有在途 `queued`/`running` 测试的席位，防止主控在压缩或长测中途误杀有效席位；显式覆盖需提供 `force_stop=True` 与 `stop_reason`（经 MCP 与 `/v1/agents/sprint` 完整透传）。
  - 放宽同伴消息协议（`claim` 280→600 字、`attach` 1200→2400 字、已验证证据广播冷却降至 180 秒、缺省 `evidence` 自动补齐为 `local:worker-analysis` 并标「待验证」）。
- **WP5 精简 MCP 表面、容错账本与 SwiftUI Glass Lab 视图**：
  - worker 默认工具表隐藏冗余的 `parhelion_test_plan`（保留调用级向后兼容），压缩描述使主控 31 工具保持 14,804B（≤ 14,950B）、worker 25 工具保持 12,079B（≤ 13,000B）。
  - `ledger/note.py` 自动过滤跨类型字段并保留全部平台字段与只读护栏；`parhelion_report(view=rules)` 支持返回离线缓存的官方比赛页规则正文（`contest_url` / `scoring_rules_content`）。
  - SwiftUI Agent Mesh（`AgentMeshNodeCards.swift`、`AgentMeshSpawnSheet.swift`）新增紫水晶色 `ARCH` 徽标与 `探索 / Explore` 并发哲学及 `architect` 快捷预设。
- **运维提示**：正在进行中的冲刺无需立即重启守护进程，升级后的功能将在下次重启 `opsb daemon` 与重新打开应用后生效。

## 4.5.0 — 隔离 Codex 席位环境、显式基线与稳定性修复

- **Colima 隔离 Codex 席位与候选审核发布**：为注册的 Codex 席位构建独立 Linux ARM64 容器执行环境（`tools/codex-seat/`、`seat_environment.py`、`seat_checkout.py`），通过回环代理连接宿主校验的 exec-server，并由 `candidate_publish.py` 在临时仓库逐提交核对冻结文件与模式后，将精确 SHA 快进发布至远端席位分支。
- **隔离席位受控源码读取与版本化补丁预览**：新增 `seat_source.py`，向隔离席位提供分页模板读取与带源码摘要校验的未应用补丁预览；远程 Codex worker MCP 绑定宿主工作目录并核验工具清单。
- **冲刺席位显式基线与实验自主权**：新开冲刺工作树绑定题目显式基线并正确识别可编辑核函数；允许冲刺 worker 自主选择实验方案、区分手动重启与真实停滞；在回执与反馈中区分同批配对计时与历史摘要；缺失 S1 证据时直接指引精确的独立 `final` 测试。
- **Bug 修复**：
  - `ownership.owned_groups()` 捕获 `ps` 的 `PermissionError` / `OSError`，避免在受限环境下启动守护进程恢复 worker 时崩溃。
  - `ledger.auto.apply_link()` 在预览模式（`write=False`）下携带 `hypothesis_id` 与 `predicted_effect` 时不再写入账本，严格保持预览零写入契约。
- **仓库整理**：移出非平台核心的 `docs/competition/agentarts-entry.md` 参赛草稿并清理已合入的历史分支与 worktree。

## 4.4.9 — 设置页的 Worker 模型显示当前值

- 设置页的 Harness 诊断以前只在第一次打开时加载，用 CLI（`opsb driver model`）改了模型后，界面仍显示旧值。现在每次打开设置页都会重新加载。
- 点 ✓ 保存后，输入框显示保存下来的值，不再保留输入的文字；首尾空白会去掉。
- 只改了应用，不需要重启守护进程。
- 配置提示：DeepSeek Harness 走智谱 GLM 时，ACP 配置（`~/.dsh/profiles/acp/cordis.patch.yml`）的 `zhipu` 要写 `api: openai-completions`。写成 `openai-responses` 时，任何 GLM 模型都返回 404。

## 4.4.8 — 重启与供应商故障后自己恢复

计划与根因见 `docs/v4.4/restart-outage-fixes.md`。

- **卡住的运行由平台结算。**运行的进程还活着、却 45 分钟没有任何输出时，平台停掉它，记为 failed（原因含 stalled），释放这道题的实验名额，并通知原 worker 重新提交。阈值可用 `test_runs.stall_minutes` 调整。
- **供应商故障解除后自动续上。**后台主控遇到余额或配额故障时，也会暂停该驱动并发告警。管理员解除暂停后，平台给因这次故障停下的席位发跟进（管理员停掉的席位不动），并用 `--resume` 重新拉起失败的主控一次。`resume` 接口返回实际唤醒的席位和主控会话。
- **续会话失败时补交接。**Harness 载入不了旧会话时，新会话先收到冲刺交接：各题席位数和状态、未确认的 worker 问题条数以及提问的席位。会话记录写明这次是续上（loaded）还是新开（fresh）。
- **一个家目录只跑一个守护进程。**守护进程整个生命期都持有实例锁，绑定端口后立即写状态。启动者遇到正在启动的守护进程只等待，不再另起一个。健康等待放宽到 30 秒，停止时等 15 秒再强杀。
- **后台主控也用配置的模型。**以前主控的 ACP 会话从不绑定模型，总是用 Harness 的默认模型；现在和 worker 一样，用 `opsb driver model <驱动> <模型>` 设置的模型。
- 需要重启守护进程。重启时运行的还是旧代码，先退出应用。

## 4.4.7 — 提交时指向非假设条目也能关联假设

- 引导卡用账本引用号（多半是 insight）指出 worker 自己未测的线索，worker 提交时把它当作 `hypothesis_id`。平台以前会用假设字段改写那一行，账本拒绝后错误被吞掉，这个 SHA 就没有假设，判题回来也无从判定；2026-11-27 这场有 15 次。现在 `hypothesis_id` 不是假设行时，平台为该 SHA 生成假设并在回复里说明，被指的行不动。
- `parhelion_submit_gate` 的说明写明 `hypothesis_id` 要填假设条目。
- 需要重启守护进程。

## 4.4.6 — 重启后席位可恢复，侦察回答只认侦察席自己写的

- 重启守护进程不再让在线席位变成 stopped。stop_all 以前先停 runner 再查状态，被打断的回合已经自己写了 `stopped`，于是所有在线席位都被跳过，4.3.2「重启不丢冲刺」实际不成立。现在先读状态：管理员停掉的席位保持 stopped，其余改成可恢复的 error，跟进消息就能唤醒。
- 侦察回答只认侦察席自己写的行（source=worker）。主控的 squad 广播会以 source=peer 记进侦察席账本，4.4.5 把它当成了 4 个侦察席的回答。
- 需要重启一次守护进程（重启时用的是正在运行的旧代码，席位会停掉；在没有在线席位时重启最稳）。

## 4.4.5 — 侦察席的回答真正送到 worker

- 4.4.4 端到端里，QuantScaleCalib 的侦察席写下了 3 条带文档页码的发现，还把 3 页官方文档存进了镜像；可是平台把侦察席账本里一条平台写的越界约束当成了回答，提前关闭了请求，发出的卡片也指向这条约束，真正的发现没有送到 worker。现在只认侦察席自己写的行。
- 提问的席位被替换后（主控停席、管理员重开），请求转给这道题现在在跑的席位，回答照样能送到。
- 需要重启一次守护进程。

## 4.4.4 — 长用例不再被误判 WA（FFT case 05）

- 自 4.1 起（`77941cb`），单次执行 ≥2 秒的用例只跑 1 次预热和 2 次计时，可是校验仍然要求全部 5 个运行目录都有输出，没跑到的第 3 个目录必然是空的。于是每个 SHA 的 FFT case 05（2 GiB 输出）都报 WA "missing or unexpected output files"，在榜 SHA 也不例外；S1 因此拦下所有 FFT 候选，包括 worker 预计 13.95 → 26–27 的 `2ee5866`。现在只校验 broker 实际执行过的运行。
- 用例运行时随每次测试从主检出下发，不用重启守护进程。
- 越界检测不再把 worker 读自己的落盘结果（`state/spill/<自己的 id>/`，输出上限把大回复写到这里并把路径交给 worker）算成读平台状态；读别的席位的落盘结果或 `state/` 下的其他文件照常告警。这一条要重启一次守护进程才生效。

## 4.4.3 — 主控目标不再被截掉

- 主控 brief 上限 2950 字节，固定说明几乎占满，用户目标附在最后。4.4.2 端到端那次的目标在 "QuantScaleCali" 处被截断，主控因此按默认每题只开了一个 solo 席位，没有按目标开 race × 3。现在放不下时，目标（至多 1500 字节）紧跟标题，截掉的是通用说明的尾部；短目标的位置不变。
- 只影响 `opsb driver launch` 生成 brief，不用重启守护进程。

## 4.4.2 — worker 补充文档镜像，冲刺前清理

- 本地文档镜像初始为空，由 worker 联网时补充。侦察席契约与每份卷宗的 `index.md` 写明镜像路径与文件数，要求先读镜像再联网，并把取到的官方页面存成 `<镜像>/web/<名字>.md`，第一行写 `source: <网址>`。worker 沙箱与越界检测都放行这个目录，守护进程会建好 `web/`。
- 冲刺前清理（运维操作，不是代码改动）：结束一个失去控制的 Codex app-server 进程（属于总线里已经没有记录的 agent，挂了 1 天 15 小时）；停掉上一场留下的 17 个 error 席位；把 60 个已结束 agent 的沙箱和 5 个测试残留工作区移到 trash；总线备份后清空。两台设备主机上没有残留作业。
- 需要重启一次守护进程。

## 4.4.1 — 可用 Harness 勾选与文档侦察席（P34）

- **可用 Harness**：设置 › 驱动每行一个「可用」勾选框，对应 `opsb driver available --set deepseek,...`（`agents.available_drivers`）。开 worker、开冲刺席位、派发外部 worker 和开侦察席时，只能使用勾选的 Harness，其余一律拒绝并说明原因。部署配置目前只开 dsh（`deepseek`）。
- **文档侦察席**：席位按卡住类别仍然卡住时（`scale_mismatch`，或卡片送达 30 分钟后未采纳），平台给主控发一条 `scout_request`，附上可用的 Harness 和调用 `parhelion_sprint_start(problems=[题], role="scout", driver=...)`。侦察席只读：先读本地文档镜像，必要时再联网，最后写下至多 3 条带出处的发现。卡住的 worker 会收到一张指向这些发现的引导卡，这些发现也排在 `findings.md` 最前面。侦察的发现和其他发现同等对待，不另设证据等级。
- **本地文档镜像**：`opsb docs status | add | fetch` 管理 `<PARHELION_HOME>/docs-mirror`（也可用 `guidance.scout.docs_dir` 指定）。目前镜像为空，待确定要收录哪些文档。
- 需要重启一次守护进程。

## 4.4.0 — 卡住检测、题目卷宗与引导卡

设计与实现见 `docs/v4.4/stuck-guidance.md`，交付报告见 `docs/v4.4/reports/P30-P32.md`。不新增 MCP 工具。

### 卡住检测（P30）
- 守护进程每 30 秒给每个在线实现席位打一个类别：`build_loop`（连续编译失败，或同一编译错误重复）、`wa_loop`（同一用例连续 WA/RE）、`scale_mismatch`（前几位差距用例 ≥50 倍 tbest，而最近改动都 <10%）、`plateau`（本地最好在噪声带内不动，或 40 分钟没有新最好）、`no_candidate`（60 分钟没有可交候选）。数据全部来自账本、测试登记、判题回执和差距分诊。
- 热帧的 worker 行新增 `stuck` 与 `guide` 字段；协作页 worker 卡片显示紫色类别徽标，检查器显示卡号与状态。
- `opsb replay stuck -w <比赛> [--since --until --sessions]` 在过去冲刺的数据上只读回放检测器。4.3 冲刺里，运行日志点名的五道卡住题有 27% 的席位时间被判为卡住，其余题为 11%。

### 题目卷宗（P31）
- 每个席位工作树下的 `.parhelion/dossier/` 由代码生成，共七个文件。`gap.md` 按判题公式逐例列出与 tbest 的倍数、得分、加权空间，以及提速 2、10、100 倍各能多得几分，并分三档：算法或执行单元、数据通路、微调。`findings.md` 把各席位自己搜到、测到的发现排在知识库前面。另有 `dead-ends.md`、`hardware.md`、`prior-art.md`、`cards.md` 与 `index.md`。
- 目录自带内容为 `*` 的 `.gitignore`，不会进提交，打包时也不会被带上。卷宗原样引用知识库条目的文字。

### 引导卡（P32）
- 席位出现新类别时，平台生成一张不超过 800 字节的卡：假设、只改一处、预期效果、判定方法、出处。卡片随这个 worker 的下一次 `parhelion_test_wait` 回复送出；worker 空闲时走收件箱。每个席位同时只有一张有效卡，同一类别 30 分钟内不重复。
- 压缩与交接种子只保留一行卡号与状态。下发、送达、采纳、拒绝和送达后的下一次本地最好，都记进 `<工作区 state>/guidance/cards.jsonl`。
- 开关：`guidance.cards=false` 只检测、不推送；`guidance.enabled=false` 全部关闭。阈值见 `config.DEFAULT_CONFIG["guidance"]`。

### 设计
- P34 改成「文档侦察席」：由平台按卡住类别触发一个只读席位，查官方文档，把带出处的发现交给刷题 worker（设计第七节，尚未实现）。

### 升级
- 需要重启一次守护进程，`server.py` 与 `manager.py` 不会热重载。

## 4.3.2 — 多台设备、只代交干净的候选、重启不丢冲刺

来自 4.3.1 端到端冲刺第二轮（`docs/v4.3/RUN-LOG-2026-11-26-e2e.md`，问题 11–18）。

### 多台设备主机
- `npu_ssh_hosts` 列出设备池（ssh 别名）。每道题按清单顺序取模固定到一台设备，`npu_host_by_problem` 可逐题指定；`opsb test` 在所选主机上运行。两台设备是两件量具，估分只在同一台设备内配对比较（`<pairing_key>@<host>`）。
- 设备池的顺序决定固定关系。更换主主机不会把题目换到别的设备；增减设备会重新分配。
- `opsb ssh pool [--add A] [--remove A] [--set a,b]` 管理设备池，主主机始终在池内；`opsb ssh list` 给出 `pool` 与每台主机的 `in_pool`；`opsb ssh select` 保留池的顺序。
- 守护进程为池内每台主机开一条遥测流，每个 tick 与配置对账，增减设备不用重启。热帧新增 `npu_hosts`，`/v1/health` 列出各主机的连接状态。
- 应用：
  - 仪表盘右侧的「显存与内存」面板换成「NPU 设备 · N」名册：每台一行，显示温度、功耗、向量占用、Die 锁持有者与时长、等待与编译数和 10 分钟占空条；点一行，左侧两个面板和顶栏切换到这台设备。
  - 三车道合并所有设备的任务，卡片标出主机；取消与置顶发往任务所在的主机（以前固定发往主主机，可能误杀另一台设备上同 pid 的进程）。
  - 设置 › NPU SSH：每台主机有「设备池」勾选和「设为主」，悬停有说明。
- 新设备主机没有工作目录时，设备锁先建目录（`npu2` 的第一次冒烟就因此失败）。

### 平台只代为请求干净过线的候选
- 4.3.1 的代为请求会请求所有已批准却没人请求的候选，包括低于噪声底线的 EXPLORE。第一轮平台代交的 12 发里 5 发刷新本题最好，合计只有 4.2 加权分。
- 现在只代为请求 S2 为 `ABOVE_NOISE_FLOOR` / `EXPECTED_IMPROVEMENT`、熔断关闭、意图为 exploit 的候选；EXPLORE 由 worker 自己决定。
- 门禁参数弹窗新增「低增益试探门槛」（`low_gain_min_prob`），带语义说明；部署中已设为 0.6。

### 门禁开关不再被改回旧值
- 一个先读到旧配置的 bridge 进程连续保存两次时，会把别人刚设的门禁开关写回旧值（0.6 因此变回 0.5）。现在每次保存后用合并后的配置刷新内存。

### 重启守护进程不再结束冲刺
- 关闭时在线席位写成可恢复的 `error`（「send a follow-up to resume this seat」），不再写成 `stopped`。`stopped` 只表示管理员停席。
- DSH 没有 `session/load`，席位恢复时是新会话：平台在第一条提示前补发按原任务重建的席位 brief。
- `sprint_start` 遇到已停的席位时，如果该题有更晚开的在线 `replace-N` 席位，报 `existing`，不再报 blocked，避免主控再把在线 worker 换掉。

### 后台主控不再提前退出
- 后台（ACP）会话一个回合就是整个生命期；DSH 的 `create_goal` 只在它自己的桌面应用里续轮。第二轮主控两次写完总结就结束回合、进程退出。
- 现在全场主控回合结束时，只要冲刺里还有未停的席位，平台就追加一条继续提示，最多 120 轮；一轮不足 30 秒先等满 30 秒。

### 其他
- managed worker 的 MCP 等待上限从 60 秒降到 50 秒（DSH 在 60 秒时中断 MCP 请求）。
- worker 调用账本工具不带题名时默认用自己的题。
- 远端 BOOTSTRAP 监视 ssh 会话，会话断开就结束 engine（4.3.1 的修复扩展到 bootstrap）。
- 后台主控不套 worker 沙箱（`ALL-10`）。

### 升级
- 重装应用（build 37）并**重启一次守护进程**：多设备遥测、关闭与恢复逻辑都在守护进程里。重启后用跟进消息恢复席位（主控会做），或按运行记录 22:11 的步骤恢复。
- 设备池：`opsb ssh pool --add npu2`，或在设置页勾选。

## 4.3.1 — 冲刺首小时暴露的三处修复

来自 4.3.0 端到端冲刺（`docs/v4.3/RUN-LOG-2026-11-26-e2e.md`）。三处都是从 4.2 起就潜伏、直到真实冲刺才走到的路径。

### 已批准的候选没人请求时永远不提交
- 平台本该在 worker 没有请求时，于验证完成 120 秒后代为请求已批准的候选（`_auto_request`）。但它判断「本题有提交在途」时，按 `(题, SHA, queued_at)` 精确匹配队列行与结果行；旧队列行的结果行带着另一种 `queued_at` 格式，配不上，于是这些题被当成永远在途。
- 本场 14 题里有 11 题因此被卡住，例如 BodySliceExtract `9eda54e`：预计 +10.94，四阶段全过，卡片显示 READY，却一直没有提交。
- 现在「在途」直接读同一次状态调用里队列视图的 `pending` 项。队列视图还会按 SHA 退役已有判题回执的行，与卡片上看到的一致。

### 后台主控起不来
- 4.2 的 worker 沙箱也套在了 `opsb driver launch ALL` 的后台主控上。
- 沙箱里的 `opsb mcp serve` 在启动时 stat 不到 `~/.parhelion/sessions`，`mkdir(exist_ok=True)` 抛 `FileExistsError`。主控的 MCP 也读不到守护进程状态，开不了席位。
- 现在沙箱内的进程跳过凭据迁移；全场主控不套 worker 沙箱，与 4.2 之前相同，单题 worker 照旧在沙箱里。

### 取消了的测试还占着设备
- worker 取消一次测试时，本机只杀掉自己的 runner。设备主机上的启动进程被 init 收养后照样跑完整个 engine，于是一次没人在等的 final 运行（22 例 × 2 轮）会占住 Die 0 好几分钟。
- 本场 14 个 worker 共用一张卡：等太久的 worker 取消重试，被取消的旧运行仍留在设备队列里，队列越排越长，界面上看就是「卡死」。
- 现在远端启动进程监视自己的父进程。ssh 会话一断（取消或断线），就先 SIGTERM、5 秒后 SIGKILL 结束 engine；engine 的 broker 连接随之关闭，broker 取消该作业并释放设备。

### 升级
- 只需重装应用（build 36）。修复都在每次调用新起的子进程里生效，远端启动脚本也随每次运行下发，**不必重启守护进程**；冲刺中重启守护进程会停掉在跑的 worker。

## 4.3.0 — 试错更便宜、回滚更快、排序可度量

主题来自上一场的回放调研（`docs/v4.3/research/antigravity/`）：让一次试错更便宜、让回滚更快、让排序是否变准有尺子可量，不新增门槛。九个包 P21–P29 由 DSH 实现、主会话审查合入，审查记录在 `docs/v4.3/reviews/`。每项行为改动都有 `GateConfig` 开关，`opsb queue config --gate 名称=值` 可退回 4.2.1；回放的 `421` 组就是全部 4.3 开关关闭。自动提交开关、额度与强制提交的规则都没有改。

### 门禁回放与规则快照（P21、P22）
- `opsb replay gate -w <比赛>`：在只读副本上按时间重放全部回执，比较开关组（`default`、`421`、`420`、`sigma`、`ranking`）的拦截数、拦下的新高、带下一步的比例与收官差额。`--intents` 加意图重判，`--ranking` 加排序质量指标。
- 判题规则快照 `results/<题>/.judge-rule.json`：榜型、σ̂ 与公开/隐藏分解；`opsb workspace rules`、`parhelion_report(view=rules)` 与 `parhelion_status` 的 judge 行读它。

### 提交意图（P23）
- `intent=exploit|probe|restore`（`parhelion_submit_gate`、`opsb submit --intent`）。
- `probe`：免噪声底线，只要求 P(gain>0) 的下限；每题 12 小时最多 2 发；`latest` 下必须有线上 Pass 过、分数不低于榜面的回滚目标。条件不满足时按 exploit 评估并写明原因，不拒稿。
- `restore`：按该 SHA 自己的线上 Pass 回执折算到当前定价；榜面归零或上一发判题失败时直接放行。
- 开局豁免改为「直到该题首次出分，最多 8 发」（D1）；逃逸锁与身份类拒绝不再豁免。
- 每一种暂缓都给出下一步。force 与 override 回执不进校准样本。
- 开关：`submit_intents`、`opening_until_first_score`、`opening_max_probes`、`probe_per_window`、`probe_window_hours`、`probe_min_prob`、`calibration_excludes_forced`。

### 逃逸锁出口与 S1 体检（P24）
- 坏 SHA 自己至少 2 次正式 final 运行全部通过复现变体时，锁降为提示（`ESCAPE_UNREPRODUCED`，按 EXPLORE、优先级减半）；坏 SHA 本身仍不能原样重投。
- S1 体检读编译秒数、模板实例化数、内核目标文件大小与冷启动比，与在榜 SHA 比较增长；告警只降优先级。
- 判题时限风险（D3）：编译加预计判题耗时达到时限的 80% 时，exploit 暂缓，可改用 `intent=probe` 发。**本版没有配置判题时限，这一条不生效**，见「已知限制」。
- 开关：`escape_unreproduced_releases`、`unrepro_runs`、`health_checks`、`health_penalty`、`health_time_risk_holds`、`health_time_margin`、`judge_compile_factor`。

### 收官对账与槽位可见性（P25）
- `opsb close-sweep [--enqueue] [--json]` 与 `parhelion_report(view=close)`：按收盘重放的在榜分，逐题列出需要 restore、需要并入 main、需要刷新 `best/*` 的三张清单。`--enqueue` 把 restore 交给正常门禁，不 force、不 approve；只列分支，从不合并，也不打标签。
- 收官窗口（`scheduler.closing.contest_end` / `window_min` / `restore_boost`）内，restore 的优先级乘 `restore_boost`，只改排序。
- `QuotaStatus` 与 `opsb status` 给出每槽利用率与一行槽位提示，只用槽序号。认不出的账号 id 不再记到默认槽上。

### 席位与冲刺 v2（P26）
- 席位身份按（题，席位名）；新增 `mode=race`（N 个并行方向）与 `mode=pipeline`（侦察、K 个实现、集成与 harness）。一题可以单独指定 mode 与 seats；冲刺中可用 `adjust`、`stop`、`replace`。
- 停滞消息附可执行的 `parhelion_sprint_start(replace=[题])`；自动换席开关 `agents.auto_replace_on_stagnation` 默认关（D4）。

### 派活情报、全队广播与知识库证据等级（P27、P28）
- 启动包第 5 段加情报：榜首与加权空间、最近三发的机制与结果、尝试预算与停手条件、规则摘要。
- `parhelion_squad(to="all")` 全员广播，worker 每 10 分钟至多 1 条；消息必须带 `evidence{class, ref}`，等级为 `local`、`paired`、`online_receipt`，非线上回执标「待验证」。`parhelion_report(view=sweep)` 供主控做跨题横扫。
- 知识库条目带证据等级与机制字段；hardware 规律要 `paired` 或 `online_receipt` 证据才能晋升。新增 6 张过程卡；门禁回复附至多 2 条相关知识提示，只作提示。`opsb kb migrate-evidence` 显式迁移旧条目。

### 估分排序校准（P29）
- 估分器的同源抖动改用实测判题噪声（`jitter_sigma_from_judge_noise`，默认开）；两场回放里没有翻转任何一次放行或暂缓。
- 跨代两档预测（`ranking_v2`）在两场回放上都没达到启用标准，默认关，只合入了测量部分。

### 发布时的修正
- **worker brief 被截断。** 契约上限是 1500 B，但在当前比赛的真实工作树路径与逃逸锁行下，每一份 brief 都超了；被截掉的正是末尾的数据通道规则（board、tbest、回执只从 `parhelion_report` 读）。现在规则排在前面；超长时先让出 CLI 备用命令，测试钉住了规则必须保留。
- brief 补上证据等级的写法。
- `AGENTS.md` 按 D1、D4 改写第 3、6 条与末段的席位模式。

### 回放基准（发布前在 main 上从真实入口重跑）
| 比赛 | 组 | 拦截 | 拦下的新高 | 带下一步 | 收官差额 | 排序 Spearman / top-1 |
|---|---|---:|---:|---:|---:|---|
| ops-bench（latest） | default（4.3） | 50/233 | 18 | 50/50 | 10.19 | 0.481 / 0.688 |
| ops-bench | 420 | 132/233 | 39 | 132 | — | 0.323 / 0.273 |
| mat-chem-sim-pred（best） | default（4.3） | 66/78 | 35 | 66/66 | 0.00 | 0.476 / 0.333 |
| mat-chem-sim-pred | 420 | 70/78 | 37 | 70 | 0.00 | 0.524 / 0.500 |

- mat-chem 的 66 发拦截里有 42 发是证据格式漂移（旧回执早于参考套件取证），不是当天的门禁判定。
- 4.2.1 只有 6/50 发带下一步；4.3 是全部。

### 已知限制
- **判题时限未配置，D3 不生效。** 两场的规则快照都没有时限。ops-bench 的 TLE 回执集中在 420 s，mat-chem 有一条 TLE 跑了 600 s，口径对不上，所以没有写默认值。确认后写进部署配置 `judge.time_limit_sec`（不进仓库）。
- `close-sweep` 依赖部署前缀找题目仓库与清单；缺前缀时清单会静默变空。
- 收官窗口消息只在有人跑 `opsb close-sweep` 时发，守护进程不会自动发。
- 每槽利用率还没有在 Swift 调度条上显示（数据已由 CLI 与 MCP 提供），留到 4.4。
- `judge_noise` 没有 as_of，回放里的 σ 用到了 as_of 之后的回执。

### 升级
1. 重启守护进程，重新安装应用（build 35）。
2. 在当前工作区执行 `opsb workspace rules --refresh`。
3. 总线与知识库的新列在 4.3 进程第一次打开时自动补上；旧条目的证据等级迁移需显式执行 `opsb kb migrate-evidence`。

## 4.2.1 — 门禁修复：榜型、TLE、熔断与噪声底线

按上一场比赛的回放（`docs/v4.3/research/antigravity/00-SUMMARY.md` §4.1、§4.3、§4.4、§4.9），修了四条会拦错提交的门禁规则。每一项都有 `GateConfig` 开关，`opsb queue config --gate 名称=值` 可退回 4.2.0 的行为。自动提交开关、额度与强制提交的规则都没有改。

### 榜型跟随赛制
- 门禁按题读 `ranking_submission_mode`：先读工作区清单，`results/scoring-evidence/problems-all.json` 里有值时以它为准。`opsb workspace sync-problems` 从判题抓题时，接口给出这个字段就写进清单。
- `latest`（榜上显示最后一次提交）下不再用 E[max(0, gain)] 放行，因为这条只在保留最好分时成立；`[RESTORE]` 也不再要求超过历史最好分，改为与当前在榜分比较。
- 读不到榜型时按 `best` 处理，与 4.2.0 相同。当前工作区的清单是 4.2.1 之前抓的，没有这个字段；判题的赛题列表接口是否带它，还没在真实比赛上确认。
- 开关：`board_mode_from_rules`（默认 `true`）。

### TLE 不再锁题
- 判题侧 TLE 不再触发逃逸锁：本地复现变体只针对 WA/RE，TLE 触发的锁永远解不开。扫描会越过 TLE，继续找更早、尚未解决的 WA/RE。
- 超时的那个 SHA 在线上 Pass 之前不能原样再交（`TLE_SHA_REPEAT`，卡片显示 `REJECTED` 并给出下一步）；换一个提交，或恢复一个已经通过的 SHA。
- 开关：`tle_arms_escape_lock`（默认 `false`）。

### 熔断改为建议
- `OPEN` 与 `HALF_OPEN` 不再拒绝：候选照常批准，标为 `EXPLORE`，优先级减半，原因前缀 `[S3 advisory]` 并写明熔断状态。按回放，「6 发熔断」会拦掉 231 发里的 13 发，其中包括两个最终最好分。
- 开关：`circuit_blocks`（默认 `false`）。

### 噪声底线按实测判题噪声
- 新模块 `scheduler/judge_noise.py`：用回执日志里同一 SHA 的多次 Pass 官方分估计判题噪声 σ̂。相隔超过 12 小时的判分不配对，免得把 tbest 的逐日收紧当成噪声；一题的自由度不足 3 时用全场合并值。底线取 `clamp(σ̂, noise_floor_pts, 2 × noise_floor_pts)`。上一场 P19 测得 σ̂ ≈ 3.04；本场目前 σ̂ = 0.51（自由度 5），所以底线仍是 2.5。
- 低于底线、但期望增益为正且 P(gain>0) ≥ 0.5 的候选不再暂缓，以低优先级批准：`LOW_GAIN_POSITIVE`，标 `EXPLORE`，优先级为加权增益的一半。
- 开关：`noise_floor_from_judge_sigma`、`approve_low_gain_positive`（默认均为 `true`），以及 `low_gain_min_prob`（默认 `0.5`）。

### 升级
1. 重启守护进程，重新安装应用。
2. 门禁的保存状态里没有新字段时取默认值，也就是 4.2.1 的新行为。要退回某一项，例如 `opsb queue config --gate circuit_blocks=true`；`--gate` 可以重复使用。

## 4.2.0 — 上下文经济（第二部分）与 worker 边界

本版完成 4.2 的 D、E、F、G、K 与 J 的两项（含 4.1 #15），以及 4.1 遗留的小修。H（遮蔽旧工具输出）与 I（预算护栏）经 P16 测量后不做。各包的计划、报告、审查与合入提交见 `docs/plan-4.1-4.2/00-MASTER.md` §4、`reports/` 与 `reviews/`。为 4.3 做的调研（上一场比赛的涨分归因）在 `docs/v4.3/research/antigravity/`。

### 平台视图与输出上限（D、E；P12、P13）
- **`parhelion_report`。** 七个视图：`per_case`（逐例差距、三态判定、映射、正确性、复现标记）、`diff`（两个 SHA 的逐例比与区间，优先读已有的配对运行）、`history`、`queue`、`board`（只读缓存，不联网）、`bottleneck`、`env`；`view="help"` 返回各列含义。用来代替读 `report.json` 与回执日志的临时脚本。
- **统一输出上限。** 每个 MCP 工具回复不超过 `mcp.output_cap_bytes`（默认 5000 字节）。列表类工具先分页（`offset`/`limit` 或 `next_cursor`），仍超限时把全文写到 `<workspace state>/spill/`，回复只带开头、结尾与路径，用 `parhelion_spill_read` 读其余部分。`parhelion_status`、`parhelion_kb_query`、`parhelion_test_wait` 与测试结果消息支持 `format=brief|full`。按 11-26 冲刺回放，平台 MCP 回复字节减少 59%。
- `parhelion_kb_query` 的回复不再重复携带与 `results` 相同的 `entries` 列表（原占简要回复的 48%）。

### 同伴消息（F；P14）
- `parhelion_squad` 改为先写结论的信封：claim（≤280 字）、账本引用、证据路径；正文超过 1200 字时转为附件，消息只带路径。同一收件方的多条消息在它的回合结束时合并成一次投递；管理员指令与判题反馈仍立即投递。按回放，同伴消息字节减少 69%，阶段结果字节减少 81%。

### worker 启动包与 DSH 插件（G、4.1 #15；P08）
- worker 开局拿到由代码生成的启动包（约 4.5–4.9KB）：任务契约、工作树绝对路径与「用 `workdir`、别用 `cd && …`」的规则、要改的文件与行号段、本题账本摘要与逐例证据。仓库地图按调研结论默认关闭（`startup_pack.repo_map`）。
- 新工具 `parhelion_agent_peek`（仅主控）：查看 worker 工作树的文件、会话流水尾部与 `git diff --stat`。
- DSH 插件按 Agent 类型给角色：比赛根目录的主对话是主控，`.worktrees/*` 下的对话与原生子代理是 worker，识别不了的一律按 worker。

### worker 边界（K；P15）
- worker 进程的环境去掉平台私有变量与指向平台源码的 `PYTHONPATH`；在 macOS 沙箱里禁读判题账号、会话文件、守护进程 token 与远端判题缓存。
- worker 读取平台内部状态、导入平台源码、打开判题凭据或调用全队会话时，给主控与管理员各发一条告警（同一 worker 同一类只发一次），在协作页标记该 worker，并记一条账本约束；不会自动停止 worker。按回放扫描，上一场 13 个 worker 中有 11 个共越界 130 次。

### 工具表瘦身（J；P20）
- 平台工具表（每次模型调用都会带上）：主控 25,007 → 14,601 字节，worker 22,066 → 12,507 字节，测试钉住上限 15,000 / 13,000。

### 小修（P18）
- 显示的 `available_normal_shots` 不再扣除收尾预留，预留单独列在 `closing_reserve`；门禁不变。
- 设备代理的两条预算测试改用虚拟时钟，不再在机器高负载时偶发失败。
- 新配置 `device.case_cache_dir`、`device.case_tmp_dir`：把用例缓存放到持久盘，两者不在同一文件系统时会提示并改为复制。

### 升级
1. 重启守护进程并重新安装应用，MCP 改动随守护进程生效。DSH 插件的角色改动要等 Parhelion 下一次经驱动启动 DSH、改写 `~/.dsh` 下的插件块时才生效。
2. 新增配置项都有默认值：`mcp.output_cap_bytes` / `spill_keep_days` / `spill_max_mb`、`startup_pack.tokens` / `repo_map`、`device.case_cache_dir` / `case_tmp_dir`。
3. 凭据放在 `cj_accounts.json`，不要写进 `config.json`。`config.json` 一旦出现凭据形状的键，就会对 worker 整体禁读。
4. `opsb doctor clean` 会列出过期的 spill 与同伴附件，`--purge-retention --apply` 才删除。

### 已知限制
- 4.2 的目标（worker 起步上下文 ≤15K、上下文峰值中位 ≤150K）目前只有回放估算，要在下一场冲刺实测。
- 原生子代理拿到 worker 角色但没有绑定的 worker 身份，多数 worker 工具会拒绝它们。
- Codex 的权限配置块没有在真实 codex 上验证；分离式启动的会话读不到远端判题缓存。
- worker 契约离 1.5KB 上限只剩约 35 字节，更长的题名会截掉最后一行。
- `device.case_cache_dir` / `case_tmp_dir` 没有在设备主机上验证。

## 4.1.0 — 判题一致性、可信的本地测量与上下文经济（第一部分）

本版完成 4.1 路线 1–4 与「4.1 待办」#5–#14、#16–#20，并提前带上 4.2 的工作包 A、B、C（计量、变化驱动的等待、实验账本）。#15 随 4.2 的 P08 交付。各包的计划、报告与合入提交见 `docs/plan-4.1-4.2/00-MASTER.md` §4 与 `reports/`。

### 判题一致性（#5–#8，P01、P02）
- **回执归一。** `scheduler/receipts.py` 是回执的唯一读口：规范化官方分（未刷新最高分的 `timing_score.score` 也读得到），按 `submission_id` 去重，并给出判题计分公式。`opsb bench receipts backfill` 只用磁盘已有数据补写历史行。
- **用例映射。** `scheduler/case_map.py` 把本地 official 用例对应到判题用例，并标出规模不同的用例（如 FFT 05，是不同的工作量，标 `scale_mismatch`）。`opsb bench case-map` 查看或重建。
- **按回执逐例预测。** `scheduler/receipt_predict.py` 用已判 SHA 的官方逐例时间和本地配对比，按判题公式与最新 tbest 逐例计分。留一回测 MAE 从 2.75 降到 1.32。
- **WA 复现。** WA/RE 回执到达时，`scheduler/wa_repro.py` 为失败用例生成多 seed 变体和精确舍入平局变体，作为逃逸锁的复现入口（`opsb bench wa-repro`）。真机上 QuantScaleCalib a2717b5 在平局变体上复现 WA（24/8320 个元素错），榜上 SHA 全部通过。配对改按 official 输入的 `pairing_key`，追加 final 变体不再让旧证据失配。

### 本地测量可信度（路线 1–2，P10、P17）
- **profiler 任务时长。** `standard` 与 `final` 默认在 profiler 下计时（`device.profiler_levels`）；持锁期间只采集，导出和解析在锁外完成。同一 SHA 重复运行的计时 CV 从 61% 降到 0.9%。
- **A/B 交替配对。** `opsb test --compare <base|board>` 与 `parhelion_test(compare=…)` 在同一个设备作业里交替运行候选和基线，S2 优先使用配对证据。
- **计时归属与未公开变体。** 改动模板主程序、`sample.py` 或 `reference.py` 的运行只供诊断，不算正式证据；每次 `final` 运行派生只存在于本次运行的 seed、scale、shape 变体，不写入 `suite.json`。
- **物理合理性。** 低于带宽下限（`device.peak_bandwidth_gbps`）、比同输入此前最好快 3 倍以上，或超过历史最大跃升 2 倍的读数标为 implausible，在冷会话复测确认前不进入门禁证据。
- **校准表与三态判定。** 逐例记录本地预测与判题变化，给出 trusted / noisy / divergent 标签；门禁估分带区间，divergent 用例按未知处理。逐例判定为 improved / indistinguishable / regressed，CV 超过 3% 的用例只供查看，不作增益结论。

### 门禁与队列（#9–#12，P07、P07b）
- 队列灯、badge、理由和下一步只从门禁判定读取，不再本地重算；没有判定时显示 NOT EVALUATED。
- S4 只决定派发时机（账号槽与冷却），不再拒绝或暂缓候选；收尾预留只用于显示。
- `opsb queue approve` 如实报告入队结果；拒绝卡只显示判题返回的消息，完整堆栈写到 `logs/submit-errors/`。
- 新 MCP 工具 `parhelion_escape_status`、`parhelion_escape_rebind`、`parhelion_escape_reproducer`；每题保留前 3 名不同思路的候选档案。

### 编排与上下文（#13 #14，4.2 A B C；P03–P06）
- **计量与回放。** 按驱动解析提示缓存命中与未命中原因，记录每次 MCP 工具调用的字节与耗时；`opsb replay metrics` 与 `opsb replay bench` 只读地重算冲刺指标、跑压缩回放基准。本场缓存命中率已是 99.3–99.6%，成本杠杆在上下文大小。
- **变化驱动的等待。** `parhelion_wait` 阻塞到可见事件再返回，事件到返回 p50 262ms；`parhelion_status` 支持 `if_rev`，未变化时返回 `not_modified`。按本场回放，主控调用从每小时 136 次降到 67–91 次，单次返回中位数从 6.7KB 降到约 200B。
- **实验账本。** 测试终态、门禁请求和判题回执由平台自动写入只追加账本；worker 用 `parhelion_note`、`parhelion_ledger`、`parhelion_recall` 记录与查询。重测同 SHA 同级别、或与近期实验近似重复的改动，会先返回已有结果和账本 id，`force_rerun` 加书面理由才重测。同一失败指纹或瓶颈类达 3 次、或连续 5 次实验没有改进时给出警告（不阻断）。
- **压缩。** 交接叙述按五个固定标题校验，失败时回退到只用账本的种子；低于硬上限时只在测试终态、判题回执或阶段报告等边界上压缩，工具调用进行中不压缩。代码拼装的种子 `agents.seed_scheme=ledger_full` 已实现，但回放中与现方案打平，默认仍为 `ledger_core`。
- **扩展状态卡。** `parhelion_status(detail=true)` 返回逐例同代加速比与置信度、与 tbest 的差距、最近回执和期望收益最大的目标，与门禁读同一套数据。

### 设备主机、守护进程与界面（#16–#20，路线 3–4；P09、P11）
- 用例缓存加全局 LRU 上限（默认 24GiB，`device.case_cache_bytes`）和 7 天过期；`opsb doctor --cases [--remote]` 显示占用与命中率，`opsb doctor clean --purge-cases` 清除。
- `standard` 运行在前几个计时用例都明显慢于基线时提前停止，`final` 始终完整运行。不同题已就绪的作业可合并在一次持锁内（`device.merge_batches`）。
- 守护进程在派发间隙热加载 `ipc_bridge` 与 `daemon.dispatch`，也可手动 `opsb daemon reload`，不必重启、不中断 worker。总线清空后消息序号从 1 重新开始。
- 上传前可用判题版本的工具链做一次只编译检查（`device.judge_toolchain_root` 等），失败时 S1 以编译器错误行拒绝。
- 界面：测试登记表（可展开 digest）、驱动暂停横幅与解除、队列卡的门禁 badge 与下一步、协作页缓存命中率、菜单项「New Contest Chat」（⌘⇧N）。

### 升级
1. 重启守护进程并重新安装应用；新的设备代理、profiler 采集与用例缓存模块会在第一次测试时自动部署到设备主机。
2. 新增配置项都有中性默认值：`device` 段的 `profiler_levels`、`merge_batches`、`case_cache_bytes`、`judge_toolchain_root` / `judge_toolchain_env` / `judge_compile_flags`、`peak_bandwidth_gbps`；`agents` 段的 `seed_scheme`、`seed_budget_chars`、`compact_floor_percent`。
3. 历史回执需要规范字段时，先运行 `opsb bench receipts backfill` 查看，再加 `--apply` 补写。

### 已知限制
- 设备主机上没有判题版本的工具链，只编译检查默认跳过。本场线上失败都发生在编译通过之后（RE、WA、TLE），这项检查拦不住它们。
- 跨题合批在这台主机上没有可测的节省，`standard` 早停只有单测。
- 校准数据很薄：14 题中只有 4 题有可配对回执，两题达到 trusted。
- 设备主机是容器，重启会清空 `/tmp` 里的用例缓存，首轮准备会变慢。
- 显示用的 `available_normal_shots` 仍扣除收尾预留，数字偏低（不影响门禁）。
- `runtime/tests/test_device_broker.py` 两条基于 sleep 的预算测试在机器高负载时偶发失败，单独运行通过。
- 4.2 的 D（平台视图）、E（统一输出上限）、F（同伴消息协议）、G（启动包，含 #15）、K（worker 边界）尚未完成，H、I、J 待测量后决定。

## 4.0.4 — 修复 NPU 遥测断流

4.0.1–4.0.3 之后 `opsb npu status` 正常，但 daemon 的常驻遥测流一直连不上，界面显示 NPU 离线（`"error": "SSH stream closed (rc=None)"`）。两个缺陷叠加：

- **远端探针版本标记过期。** daemon 用 `OPSB_STREAM_PROBE_V5` 标记判断远端副本是否可用，旧副本没有该标记，远端命令直接 `exit 42`。自动重部署分支因此不可达，因为它依赖退出码 42：读线程先看到 stdout EOF，主线程随即 `poll()` 拿到 `None`，42 被丢掉。现在改为先 `wait(timeout=2.0)` 收割真实退出码，超时才回退 `poll()`。
- **设备事实没有随命令下发。** 探针是独立副本，读不到本机 `~/.parhelion/config.json`，`driver_root`、`dcmi_lib`、`driver_libs` 全为空，`libdcmi` 预载失败后退化成 `npu-smi`，SoC 变成占位值。现在 `device_env.device_env_exports()` 把所有标量与结构化设备设置渲染成 `OPSB_DEVICE_<KEY>` 前缀，随 ssh 命令下发；字典与列表走 JSON，探针侧的独立解析器同步支持 JSON 覆盖。仓库仍然零厂商字面量，设备值只存在于 `config.json` 与运行时环境。

修复后 `probe_backend=dcmi`、`soc_name` 正确、`stream_connected=true`，采样约 40ms，热帧构建约 5ms。新增 `cli/tests/test_device_env_exports.py` 覆盖结构化设置的导出与探针侧解析。

## 4.0.3 — 修复清理误伤与索引校正

### 修复
- **厂商名清理的误伤。** 那次替换把 "cannot" 里的子串也换掉了，留下 28 处 `sdkot`，分布在 18 个文件的报错文本、注释、文档和测试里，现已还原。同一次清理还把 `fast_profiler.py` 里 profiler 的运行时追踪参数改成了 profiler 不认的名字，并把程序名写死为占位符。现在两者都和 `npu-test.py` 一样，从 `OPSB_DEVICE_PROFILER_BIN` 和 `OPSB_DEVICE_PROFILER_ACL_FLAG` 读取，也可以用新参数 `--profiler-bin` / `--acl-flag` 指定。
- **`opsb doctor clean --agents` 不再回收 `error` 状态 worker 的沙箱。** 这类席位还能通过显式 followup 续跑，Codex 续跑还要用沙箱里的 `codex_home`。现在它们默认只列出（显示为 `agent error (resumable)`），加 `--include-errored` 才会回收。
- **`AGENTS.md` 的冲刺启动段落与 4.0 默认值对齐。** 默认每题一个 solo 席位，`dual` / `full` 需要显式开启；没有校准席位时，官方回执投给提交该 SHA 的 worker。

### 仓库认知索引
- `services/test_runs.py` 是 `parhelion_test` / `parhelion_test_wait` 背后的登记表，但因为文件名以 `test_` 开头被归入了观察层。现在通过项目 scope 规则把它纳入索引，并补写了条目。
- 修正了 4 条描述与源码不符的条目：
  - `status_cmd`：`--compact` 只去掉缩进，2KB 上限在 MCP 那边；
  - `__init__`：`bundle_app.sh` 的版本号写死在脚本里，需要手工同步；
  - `bundle_app.sh`：默认只在仓库外构建，加 `--install` 才安装；
  - `fast_profiler`：目前是手动工具，平台代码不调用。
- 索引共 248 条；`check` 0 个问题，`guide` 为 aligned / complete。

## 4.0.2 — 重建仓库认知索引

4.0.0 主动删除了旧的 AOCI 索引以便重建。本次按 AOCI 的正式流程从零建立仓库级认知层：`aoci init` → `aoci scan`（294 个受管文件，其中 247 个需要条目）→ 分批创作 → 对齐。

- 索引共 **247 条**条目，覆盖 `Sources/`（Swift 前端）、`cli/opsb_core/`（CLI、daemon、MCP、驱动）、`scheduler/`、`runtime/`、`docs/`、`templates/`、`scripts/` 与根文件。
- 每条按紧凑标签 `A+B+C+E` 与 F/R/A/S 语义书写；S 只记不可推断且能防错的约束（如：inflight 文件是账号提交的唯一锁、`cleanup_stopped` 的判定谓词被 doctor 复用、stdout 只留给 JSON-RPC 协议流）。
- 测试文件（`cli/tests/**`，44 个）保持在观察层，不单独建条目，与既有 scope 策略一致。
- 终局验证：`aoci verify` 结构与治理均对齐；`aoci check` ok、0 findings；`aoci guide` 为 `stage=aligned, complete=true`。
- `aoci init` 会重写 `AGENTS.md` 的托管块并留下 `*.backup.*` 副本，后者已加入 `.gitignore`。

## 4.0.1 — 卫生修复

4.0 的清理只覆盖了"测试污染的工作区目录"和"远端死票"，两条平台自己写入的路径因此无界增长：每个 worker 的 `workspaces/<id>/agents/<agent_id>/`（各带一份 ~100MB 的 `codex_home`，实测 175 个共 1.0GB）与驱动会话流水（125MB，其中 90% 来自单日）。本次补齐回收，并修正一处权限漂移。

### `opsb doctor clean`

- `--agents`：回收已结束 agent 的沙箱。判定与 `AgentBusStore.cleanup_stopped` 完全一致（`stopped`/`error` 且 `pid`、`pgid` 均已清空），数据库里无记录的孤儿沙箱一并回收。登记工作区的**状态目录本身仍不移动**，只回收其 `agents/` 下已被证明结束的沙箱；数据库不可读时只列出、不移动。`--apply` 移入 `trash/<UTC>/agents/<workspace>/<agent_id>`。
- `--logs DAYS`（默认 14 天）与 `--logs-max-mb MB`（默认 100，`0` 关闭）：驱动会话流水的时间窗 + 总量封顶，按 mtime 从新到旧装满预算，装不下的更旧文件回收。这类流水属平台诊断 telemetry，与远端死票同类，`--apply` 直接删除；用户数据仍只移动。
- `--purge-trash`：唯一会删除 trash 的操作，需显式指定，用于真正释放前两步腾出的空间。
- 默认仍是只列出不动手；`--json` 在带对应开关时追加 `agents` / `logs` / `trash_purge`。

### 配置权限

- `ConfigRepository.save()` 在原子替换前 `chmod 0600`：迁移表承诺 `config.json` 为 0600，但运行期保存会掉回 umask。

### 实测回收

- `workspaces/` 1.0GB → 5.2MB，`logs/` 125MB → 100MB，`~/.parhelion` 约 1.2GB → 144MB。

## 4.0.0

### 测试平台
- 每题一个平台持有的版本化套件 `suite.json`；用例是最小单元，桶只是标签。
- 三个级别 `smoke` / `standard` / `final`。standard 运行可以作为提交网关的正式证据。
- 默认对全部官方例计时：丢弃 warmup 样本，报告热态最小值和中位数；套件可以用 `timing_scope=perf` 缩小计时范围。
- 每次运行生成不超过 2KB 的 digest，包括：
  - 逐例判定和失败摘要；
  - 计时结果，以及本次运行相对该 SHA 最好成绩的漂移和慢档标记；
  - 公开例效率，分为扣除计时开销后的值和原始值；
  - 相对最佳官方 SHA 的几何平均提速。
- 计时开销校准：用官方对同一 SHA 的逐例时间，标定本地事件计时的附加开销，并缓存到 `results/.timing-offset.json`。
- worker 不能再传 profile / experiment / timing / repeats / runner / bucket。

### 设备主机
- 常驻设备代理按 WSPT 顺序串行执行作业并独占设备锁；TLE 后释放锁，把剩余用例续排；代理启动时清理死票。代理不可用时回退到 3.6.2 的车道逻辑。
- 探针把代理识别为持锁者，探针版本标记升到 `V5`，设备主机会自动重新部署。

### 控制面与 MCP
- 新工具 `parhelion_test`、`parhelion_test_wait`、`parhelion_test_cancel`。`parhelion_test_plan` 保留为兼容别名。
- 测试运行登记表放在 `state/test_runs/`：相同请求会加入正在进行的运行，或复用 30 分钟内的结果；结束后作为 `test_result` 消息投递到请求者的收件箱。
- stdio MCP 服务改为多线程分发，回复可以乱序返回，长调用不再挡住其他请求。
- 输出上限：`status` 默认不超过 2KB；`kb_query` 默认返回 3 条、每条摘要不超过 600 字符；`bench_diagnose` 精简。传错 SHA 时，报错里列出最近 5 个提交。

### 编排
- 冲刺默认每题 1 个 worker（`mode=solo`），`dual` 和 `full` 需要显式开启。
- 供应商故障熔断：余额、配额、401/402/429 错误会暂停该驱动，只发一次告警，并停掉同驱动的 worker；管理员显式派发时自动解除暂停。
- 压缩阈值随模型窗口自适应，取窗口的 30%，限制在 12 万到 40 万 token（`agents.compact_tokens` 可以覆盖）；不再要求先有阶段结果。
- 不超过 2KB 的状态卡用于 brief 和压缩检查点；worker brief 不超过 1500 字节。
- squad 支持按 agent_id、角色名或 `all` 寻址；报错时附上队友列表。
- 不再唤醒 error / stopped / 已暂停驱动的 worker。
- 修复：`allow_claude_workers` 配置项从未被读取。

### 卫生
- 测试使用临时的 `PARHELION_HOME`，跑前跑后真实目录数不变（293 → 293）。
- 网关判定只在变化时写日志；`feedback-log.jsonl` 超过 8MB 自动轮转。
- 工作树路径的 `workspace_id` 归并到所属比赛工作区，不再为每个工作树新建一个数据目录。
- 新命令 `opsb doctor clean [--remote] [--apply] [--json]`，把测试残留移到 `~/.parhelion/trash/`，并清理设备主机上的死票。

## 迁移
1. 可选：`opsb bench suite migrate <Problem>`，把旧的 `case-profile.json` 显式转成 `suite.json`。不转也能运行，旧 profile 会在内存里自动转换。
2. `opsb doctor clean` 先看一遍列表，再用 `--apply` 清理。
3. 已安装的 3.x 应用在重新安装之前，仍然使用旧的运行时。新的设备代理会在第一次 4.0 测试时自动部署到设备主机。

## 端到端实测（2026-11-25，真机）

| 用例 | 结果 |
|---|---|
| E1 全量测试 | 378 通过 / 18 跳过；测试前后 workspaces 目录数不变；Swift 编译通过 |
| E3 smoke（RevINNorm best） | 端到端 22s，代理已启用，等待 0.001s，持锁 3.9s |
| E4 standard | 15/15 通过，端到端 31–35s，持锁 2.9–3.9s，formal 证据成立 |
| E5 复用 | 相同请求 0.4s 返回 `reused` |
| E6 三题并发 | 端到端 31/38/70s，排队 ≤3.3s，串行执行，零残留票据 |
| E7 MCP 全流程 | `parhelion_test` 0.02s 返回；运行期间 `status` 1.07s 返回（1.8KB）；wait 33s 得到 15/15；网关预览 0.3s |
| E8 清理 | 本地 290 个残留移入回收目录；远端死票 0（代理启动时已清理 23 个） |

## 已知限制
- **事件计时带有主机侧启动延迟。** 同一 SHA，小内核在不同运行之间、甚至同一次运行的不同用例之间，读数会在约 5µs 和约 25µs 之间跳档；10µs 以上的内核与官方相差约 2%。4.0 的应对办法：比较时使用该 SHA 的最好成绩，扣除标定出的开销（实测约 2.4µs），并标记慢档运行。真正的修复是 profiler 任务时长（见 4.1）。
- 编排流程只用假 adapter 测过，没有调用真实模型（DeepSeek 余额已耗尽）。ACP / Codex 的压缩路径也没有实机验证。
- 加入同一运行的第二个 worker，能从调用返回值里拿到结果，但收件箱只投递给最初提交的 worker。

## 4.1 路线
1. 把 profiler 任务时长接入 reference 引擎，替换事件计时（最高优先级）。
2. A/B 交替配对，以及多轮轮转计时（把各用例的样本分散到不同时刻）。
3. 跨题合并设备批次。
4. Swift UI 显示测试登记表、digest 和驱动暂停状态。

## 4.2 路线

上下文经济与压缩记忆：变化驱动的等待取代轮询、实验账本与由代码构建的压缩种子、平台视图取代临时脚本、统一工具输出上限、同伴消息协议、worker 启动包与边界。计划、目标与验收方法见 `docs/v4.2/00-PLAN.md`。

## 2026-11-26 冲刺暴露的问题

来源：`mat-chem-sim-pred` 六题冲刺（DSH 主控，14 个 worker），完整过程见 `docs/v4/RUN-LOG-2026-11-26.md`。加权总分从 1047.13 升到约 1071.65。

### 已在 4.0.x 修复（随 4.1 一起发布）

| 问题 | 修复 |
|---|---|
| DSH 桌面对话没有 `parhelion_*` 工具：登记工作区不会挂载 MCP，主控第一步就停住 | 1192ce3：桌面配置安装按 Agent 挂载的插件，比赛目录内的对话自动挂上 `opsb mcp serve`；DSH 热加载，无需重启 |
| 用例准备每次都重算输入和期望输出，每个进程按 32 线程起 OpenBLAS，两题并发即 64 线程挤 32 核；FFT 一次准备约 50s | b2a7d17：按 oracle 与用例摘要缓存在设备主机，只读硬链接给每次运行；未命中的用例并行生成并限制 BLAS 线程。FFT 准备 46s → 0.09s |
| S2 门禁读不到 case-bench 证据，模板题退回 commit 说明估分（sigma 5.68、trust 0.25），并以「保留额度」为由暂缓；被暂缓的一发实得 +5.78 | 599d8cc：改用与榜上 SHA 的逐例配对，按官方回执校准偏差和 sigma；按期望提升 E[max(0, 增益)] 放行，上涨概率不低于 20%；额度不参与门槛 |
| 没刷新最高分的回执只在 `timing_score` 里有分数，同 SHA 历史和校准都看不到，判过的 SHA 会被反复推荐 | 599d8cc：估分器读取 `timing_score.score` |
| 逃逸复核绑定后不能改绑，即使绑定的 SHA 从未提交；worker 只能停下等人删文件 | db67e56：绑定的修复未提交、未排队时允许改绑一次 |
| 设备预算按整个用例（预热加全部重复）计时；FFT 用例 05 单次 7.4s，七次执行必然超过 15s，所有 FFT 候选本地 TLE、S1 全部拒绝 | 77941cb：预算按单次执行计，与判题一致；作业预算按执行次数放大 |
| 秒级用例按默认 2+5 次执行，FFT 一次测试独占设备 66s | 77941cb：单次 ≥2s 的用例只做 1 次预热、2 次计时 |
| 暂缓卡片对所有 S1 拦截都显示「缺少精度记录」，逃逸锁和本地用例失败无法区分 | 77941cb：区分逃逸硬锁、本地用例未通过（理由里列出失败用例）、缺少测试记录。**需要重新打包应用才能看到** |
| 每次 WA 开一把新逃逸锁、每把锁给一次免复现复核，复核可以无限串联（QuantScaleCalib 连续三次 WA） | 77941cb：复核放行的 SHA 再次线上失败后，下一个修复必须先在本地复现 |
| 门禁全部通过的候选若没有 worker 发起提交请求，就一直停在「待提交 · READY」；worker 又在等主控决定，主控忙于调度没有回复（Sgemm 10f21fd 预计 +8.88，空等约 6 分钟） | 自动提交开启时，平台对全部四关通过、且验证完成超过宽限期（默认 120s）仍无人请求的候选代为请求，再由守护进程照常复核门禁后提交；同题有排队或判题中的提交、或回执不到 1 分钟时不代为请求 |

### 4.1 待办

> 状态（4.1.0）：#5–#14、#16–#20 已完成，见本文件顶部「4.1.0」；#15 随 4.2 的 P08 交付。

**判题一致性（影响最大）**

5. **核对本地官方用例与判题用例的对应关系。** FFT 本地用例 05（8×256³）单次执行 7.4s，而判题对榜上 SHA 的公开用例最长只有 8.46ms，相差约 870 倍。要确认本地「official」用例是否就是判题用例，以及 `device_us` 是否把文件读写或 H2D 也算进去。这会直接影响 case-bench 预测和设备占用。
6. **让本地数据能复现数据相关的 WA。** QuantScaleCalib 三次线上 WA，本地所有用例都是零误差。WA 发生在 2048×2048、模式 0 这类舍入平局敏感的形状，而本地每个用例只用一个 seed。需要按判题回执给出的失败用例（testcase id 与形状）自动生成多 seed、富含平局的变体，作为逃逸锁的复现入口。
7. **用回执里的逐例时间直接校准预测。** 回执带有 `tbest_by_case`、`time_by_case` 和计分公式（`judge_log1p5_mean`）。用本地逐例时间配合标定的计时偏移，直接按公式算分，取代 `_project_score_from_speedup` 的经验投影。目前 NeighborList 的本地预测两次分别高估 3.5 和 5.1 分，靠回执偏差校正兜底。
8. **回执分数字段归一。** 在入库时把未刷新最高分的 `timing_score.score` 统一写入一个字段，再排查熔断器、队列视图、校准等其他读 `score` 的地方。

**门禁与队列**

9. **队列视图的展示门禁和真实门禁不一致。** `queue_service.eval_gates` 仍按「增益 ≥ 底线」画灯，S2 已改为期望提升；应直接使用门禁结论。
10. **`opsb queue approve` 的输出自相矛盾。** 已写入覆盖并入队，却同时打印 `enqueued: false / Already queued`。
11. **合规拒绝卡片显示原始 Python 堆栈。** 应只显示判题返回的消息。
12. **逃逸锁缺少 MCP 入口。** 改绑复核、提交复现用例目前只能走 CLI 或手工改文件（本场主控手工重命名过绑定文件）；应提供 `parhelion_escape_*` 工具，并在卡片上给出下一步。

**编排与上下文**

13. **主控和 worker 上下文增长过快。** 后台主控约 10 分钟涨到 136K（51 次 `cd`/`cat`），worker 10 分钟内到 150–193K；新 worker 起步就有 21–44K，大多来自读文件。状态卡应直接带上逐例加速比、最近回执摘要和工作树路径，让第一次调用就够用。
14. **主控手算逐例比例。** 状态卡应给出相对同代基线的逐例加速比和置信度，与门禁使用同一套数据。
15. **DSH 插件的副作用。** 比赛目录下每个打开的对话都会起一个 `opsb mcp serve`（本场 7 个），主控的原生子代理也拿到 orchestrator 角色；改为首次调用时再挂载，并按 Agent 类型区分角色。

**设备主机与界面**

16. **用例缓存的全局上限与可见性。** 现在按题 8GB 上限，FFT 15 个用例就占 2.1GB；需要全局上限，并在 `opsb doctor` 里显示命中率与占用。
17. **「新开对话」只能用指针点击。** 本场 Token Notch 浮层挡住按钮，只能改用等价 CLI；应加菜单项和快捷键。
18. **总线消息序号在清理后继续递增**（AUTOINCREMENT），清理后的第一条消息序号仍接着旧值；只影响观感，可与清理一起重置。
19. **守护进程内的代码改动要重启才生效，而重启会中断 worker。** 本场 `ipc_bridge.py` 的卡片文案和 `dispatch_next` 只能等下次重启；平台代为请求只好放在每次都新起子进程的桥里。需要让守护进程热加载调度相关模块，或把 worker 与守护进程解耦。
20. **本地 15/15 通过、线上 RE/WA 的比例偏高。** 本场 Quant 三次 WA、Sgemm 10f21fd 一次 RE，本地均为零误差。除第 5、6 项外，提交前应在与判题相同的 CANN 版本和编译选项下再做一次只编译不计时的检查。
