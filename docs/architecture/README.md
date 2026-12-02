# Parhelion 架构地图

当前基线为 v6.0.1（`0c21f15`）。本文记录产品边界、依赖和数据所有者。实施进展见[进度](progress.md)，已选方案见[架构决策](decisions.md)，证据与待办见[任务池](backlog.md)。

## 产品链路

1. 主控按题和席位启动 worker。平台绑定身份、工作树、分支、题目和权限。worker 交付精确 Git SHA。
2. MCP 接受验证请求。平台选套件，CPU 负责编译、输入、期望输出和比对。设备代理串行执行整批用例，逐例超时释放锁并为余下用例重新排票。
3. 门禁用可配对证据估分。预览和入队是两个动作。消费器处理排序、额度、冷却、在途互斥、编译预检和上传。
4. 判题回执进入日志及指定席位收件箱。Always-On 休眠席位由事件或定时器唤醒，主控从 Outbox 接收重点事件并处理延迟审批。Dreamer 从已有判题和实验记录更新作战室与待验证知识。
5. macOS 应用通过 CLI 与守护进程读取状态、发送管理操作。主表读取冷快照，遥测与协作页面接收热流。

```mermaid
flowchart LR
    UI[SwiftUI] --> CLI[opsb CLI]
    UI -->|HTTP / SSE| Daemon[本机守护进程]
    Worker[题组席位] --> MCP[MCP 与角色鉴权]
    Operator[主控] --> MCP
    MCP --> Mesh[席位与消息总线]
    Daemon --> Mesh
    CLI --> Verify[验证编排]
    MCP --> Verify
    Verify --> CPU[编译与参考结果]
    Verify --> Broker[设备代理与逐例执行]
    Verify --> Evidence[运行证据]
    CLI --> Gate[提交门禁]
    MCP --> Gate
    Evidence --> Gate
    Gate --> Queue[候选队列]
    Queue --> Daemon
    Daemon --> Judge[官方判题]
    Judge --> Receipts[规范回执]
    Receipts --> Mesh
    Receipts --> Gate
    Mesh --> Ledger[实验账本]
    Mesh --> Inbox[休眠席位收件箱与定时器]
    Mesh --> Outbox[Outbox 与延迟审批]
    Ledger --> Dreamer[Dreamer 与作战室]
    Receipts --> Dreamer
    Dreamer --> Knowledge[五元知识库]
```

## 模块与外部契约

| 领域 | 当前入口与职责 | 相邻边界 |
| --- | --- | --- |
| SwiftUI | [app](../../sources/parhelion/app) 装配窗口和导航，[features](../../sources/parhelion/features) 组织比赛、设备、协作、知识库及设置，[domain](../../sources/parhelion/domain) 解码后端数据，[design_system](../../sources/parhelion/design_system) 绘制通用控件 | [core](../../sources/parhelion/core) 的 `DaemonClient` 持有 HTTP/SSE，`OpsRepository` 和 `ProcessClient` 持有 CLI/子进程协议。设置表单经仓库提交操作 |
| 公共入口 | [opsb](../../cli/opsb) 提供 CLI，[MCP](../../cli/opsb_core/mcp) 注册工具和角色，[daemon](../../cli/opsb_core/daemon) 提供回环 HTTP/SSE 和后台派发 | MCP 代理经[回环客户端](../../cli/opsb_core/daemon/client.py)发现和调用 daemon。CLI 和 MCP 都接同一套调度服务，保留旧路由回退、工具表上限和分页 |
| 比赛与仓库 | [比赛发现](../../cli/opsb_core/services/contest_scrape_service.py)、[脚手架](../../cli/opsb_core/services/scaffold_service.py)、[规则快照](../../cli/opsb_core/services/judge_rules.py) 管题目、公开模板和比赛规则。[工作区元数据](../../cli/opsb_core/services/workspace_meta.py) 为控制端定位题目仓库并识别官方模板 | `opsb.workspace.json` 与旧清单均能读。Git 分支和 SHA 定位源码，oracle 与受保护模板由平台冻结 |
| 运行与验证 | [test_runs](../../cli/opsb_core/services/test_runs.py) 管登记、缓存身份及历史运行查询，[case_reference](../../scheduler/case_reference.py) 从 Git 读取参考用例，[suite](../../scheduler/suite.py) 管套件和门禁证据复核，[case_bench](../../scheduler/case_bench.py) 编排和落盘，[timing](../../scheduler/timing.py) 比较计时，[runtime](../../runtime) 管远端进程 | 账本重测附上历史运行的证据引用。成对和单臂运行分开复用，sim/probe 保留非正式证据，CPU/NPU 分开执行 |
| 估分与提交 | [estimator](../../scheduler/estimator.py) 提供候选估分，[gate](../../scheduler/gate.py) 判定准入，[receipts](../../scheduler/receipts.py) 持有回执读入、时间和同代折算，[judge_noise](../../scheduler/judge_noise.py) 提供实测噪声和缺省值，[submit_intent](../../scheduler/submit_intent.py) 持有意图和试探预算，[gate_config](../../scheduler/gate_config.py) 提供门禁配置。由 [queue_service](../../cli/opsb_core/services/queue_service.py)、[dispatch](../../cli/opsb_core/daemon/dispatch.py) 和 [submit_runner](../../cli/opsb_core/services/submit_runner.py) 持久化和派发 | best/latest、exploit/probe/restore、开局豁免、逃逸锁、在途互斥与按提交 ID 去重 |
| 席位与权限 | [agents](../../cli/opsb_core/agents)、[drivers](../../cli/opsb_core/drivers) 管工作树、Harness 生命周期、消息、回执、休眠唤醒及并发池，[session_store](../../cli/opsb_core/drivers/session_store.py) 管已落盘的驱动会话，[worker_access](../../cli/opsb_core/worker_access.py) 和 [worker_sandbox](../../cli/opsb_core/worker_sandbox.py) 管路由和隔离 | 五种 Harness 与只读席位的能力真实有别。访问角色由认证或平台登记给出。高风险提交走[延迟审批](../../cli/opsb_core/agents/outbox.py) |
| 主机与账号 | [device_hosts](../../cli/opsb_core/device_hosts.py) 维护 CPU/NPU 池，[auth_service](../../cli/opsb_core/services/auth_service.py) 管 Judge/GitCode 会话，[cannlab_core](../../cli/opsb_core/services/cannlab_core.py) 从磁盘投影云环境轮询任务 | 轮询执行器持有作业的锁和写入。Keychain、SSH、CANNLab 进程及 Judge HTTP 分属外部适配。凭据经受限存储或 stdin 传递 |
| 遥测与日志 | [probe](../../cli/opsb_core/probe) 采样远端状态，[npu_probe](../../cli/opsb_core/probe/npu_probe.py) 负责共用卡片和占用率，[npu_stream](../../cli/opsb_core/daemon/npu_stream.py) 管连接，[state_cache](../../cli/opsb_core/daemon/state_cache.py) 组装状态，[metrics](../../cli/opsb_core/metrics) 记录用量 | 采样不得抢设备锁。单次探针维护本地主机采样历史，流式探针持有内存环。高频数据可合并，已有日志可回放 |
| 经验与指导 | [ledger](../../cli/opsb_core/ledger) 是实验记录，[knowledge](../../cli/opsb_core/knowledge) 管五元知识与进化记录，[memory_v6](../../cli/opsb_core/memory_v6) 管自由笔记、红线、作战室和离线 Dreamer，[guidance](../../cli/opsb_core/guidance) 管题内诊断 | 三档证据由 [evidence](../../cli/opsb_core/evidence.py) 定义。Dreamer 写入的知识草稿仍需独立证据验证 |
| 工具链 | [replay](../../cli/opsb_core/replay) 在只读输入或隔离副本上重放，`Package.swift` 管 SwiftPM，[scripts](../../scripts) 管发布，[tools](../../tools) 管隔离席位镜像 | Python 全量、Swift 单测和离线交付链是基础验证，默认发现和导入路径来自 [pytest.ini](../../pytest.ini)，[GitHub CI](../../.github/workflows/verify.yml) 在 macOS 运行两套测试。真机和判题联网验收按改动领域单独安排 |

## 目录命名

- Git 跟踪的目录统一小写。Swift 和 Python 的代码目录使用 `snake_case`，例如 `sources/parhelion/features/npu_monitor`、`cli/opsb_core`。
- SwiftPM 在 `Package.swift` 明确指定 `sources/parhelion` 与 `tests/parhelion_tests`。模块和构建产物名称仍使用 `Parhelion`。
- 文档、工具和其他仓库目录使用小写。允许版本点号及连字符，例如 `docs/v4.2` 和 `tools/codex-seat`。
- 测试夹具的数据目录允许小写连字符，例如 `bench-runs`。测试在临时目录中重现真实题名 `Op` 和采集器输出 `PROF_000001`。CI 也检查大小写折叠后的目录冲突。

历史报告引用当时的 `Sources/Parhelion` 和 `Tests/ParhelionTests` 时，可以从对应 Git 版本查阅。

CI 运行 `python scripts/architecture_audit.py --check-directory-names`，检查 Git 跟踪的路径。改动已有目录时，同步更新构建、脚本、路径引用及 AOCI。

## 状态所有权

`<状态>` 指 `PARHELION_HOME/workspaces/<workspace-id>/state`。`<比赛>` 为已登记比赛根。权威状态与投影可有独立生命周期。

| 数据 | 权威写入边界 | 读取与派生 |
| --- | --- | --- |
| 全局配置与比赛身份 | `ConfigRepository` 保存 `config.json`，比赛脚手架管理 `opsb.workspace.json` | `config.py` 解释判题重建开关，`parhelion_paths.py` 持有共享路径与原子发布逻辑。见[归一任务](backlog.md) |
| 账号及令牌 | 鉴权服务管理会话和账号登记，`judge_credentials` 管 Keychain，CANNLab 按账号隔离配置 | Swift 与状态接口只消费脱敏字段；结束会话不等于删除账号 |
| 套件和运行 | `suite` 管套件版本，`test_runs` 管请求、进度与终态，运行器写不可变的逐例报告 | 热流和测试等待是投影，进度和耗时不做验收事实替代 |
| B0 补测 | [backfill](../../scheduler/backfill.py) 持有队列与会话账本，[backfill_timings](../../scheduler/backfill_timings.py) 持有完成的逐桶测量 | 校准从同一存储按题和 SHA 读取，显式状态目录同时用于读取和补测写入 |
| 设备占用 | 设备主机的 broker 持锁，写票据和运行进度 | `npu_probe` 与流式探针只读推断，本地界面按主机与任务标识合并 |
| 候选与在途提交 | 队列服务在 `.submit-queue-io.lock` 下改写候选。`inflight_io` 管每账号在途文件，[quota_helpers](../../cli/opsb_core/services/quota_helpers.py) 统一账号归属、用量与冷却，[judge_sync](../../cli/opsb_core/services/judge_sync.py) 投影在途卡与状态优先级 | 冷路径复用本次读取的回执，热路径复用缓存并在后台补齐远端判题。预测和门禁消息可派生，账号在途所有权需要文件级互斥 |
| 响应不明的回滚 | 上传前记录原账号、排队时间与源码指纹。[回执恢复](../../cli/opsb_core/services/restore_receipts.py) 核实后在派发锁和日志锁内落盘 | 守护进程独立于自动派发核对历史。回执带原始 Judge 提交时间，按提交 ID 进入当前结算链 |
| 官方回执与榜单 | 判题结果为业务权威，上传轮询、对账和历史补全向 `<比赛>/results/submit-queue-outcome.jsonl` 追加，`judge_rules` 维护规则快照 | `receipts` 去重及判分，规则、成绩和榜单快照共用原子发布，榜单和同代估分均有观察时间及来源 |
| 评分证据 | [ScoreState](../../scheduler/score_state.py) 读取工作区评分数据并重放同代账本，[candidate_revision](../../scheduler/candidate_revision.py) 统一精确提交定位与源码指纹 | 估分和校准共用账本能力。每次构造从同一份实时榜单取 tbest、前沿和当前分。历史截止按回执计算 |
| 席位与消息 | `AgentBusStore` 写 `<状态>/agent_bus.db`，`AgentMeshManager` 拥有本进程执行器与租约。收件箱、定时器、Outbox 和审批记录也在总线库 | 用户浏览与各类收件箱有独立进度。休眠与排队保留席位。审批只接受首个决定，超时租约可回收 |
| 供应商停派 | [provider_health](../../cli/opsb_core/agents/provider_health.py) 在工作区文件锁内增删停派记录，再向总线发布告警 | 守护进程停止和恢复本进程的席位。分离式驱动任务先记录会话失败，再提交同一份停派记录 |
| Harness 能力与派发 | [catalog](../../cli/opsb_core/drivers/catalog.py) 登记内置驱动，[availability](../../cli/opsb_core/drivers/availability.py) 解释管理员设置 | 派发和诊断消费同一可用性规则，会话读取独立于启动器 |
| 实验账本 | `ledger/store.py` 按题及席位追加 JSONL | 摘要、压缩交接及回放折叠 supersedes，保留原记录 |
| 知识与记忆 | `knowledge/evolution.py` 与 `knowledge/store.py` 持有知识写入及审计。自由笔记、红线和作战室在比赛或题目目录下的 `.parhelion`，缺题库时按模块规则回退本地状态目录 | 作战室由正式运行与官方回执派生。用户编辑的红线保留，红线和作战室作为固定缓存前缀 |
| UI 与临时状态 | SwiftUI 自己持有选择、在途交互和缓存。daemon 持有连接、ETag、刷新及重载状态 | UI 重新连接可回读平台状态，旧工作区响应需经代际检查 |

## 依赖方向与目标

生产 Python 静态导入已无循环。估分和校准都依赖共享评分状态，校准构造可以直接读取账本或使用调用方传入的估分器。SSH 下发、JSON/SSE 和 SQLite 状态仍须通过行为测试验证。

```bash
python3 scripts/architecture_audit.py
python3 scripts/architecture_audit.py --dot > /tmp/parhelion-imports.dot
```

脚本遍历生产 Python 源码的静态 import，包括函数内导入，并拒绝通过旧的 `cli.opsb_core` 路径加载同一包。动态载入、进程边界与 Swift 依赖以模块表和行为测试为准。当前静态图有 283 个模块、1,157 条边。pytest 拒绝全部循环，另检查压缩、交接、驱动可用性、补测、会话、运行登记和云状态的依赖方向。独立进程检查总线读取、分离式驱动故障、跨进程停派和评分读入口。

目标路径为 **入口 → 应用用例 → 领域规则**。外部调用、设备、持久化与显示均由当前入口组合。跨领域读写经领域所有者的有限接口。历史格式的兼容放在该格式的读取边界。状态投影应能从权威数据或实时源重建。拆分文件仅在它能封装完整职责和减少调用方需要知道的细节时进行。参考 [John Ousterhout 的设计讨论](https://web.stanford.edu/~ouster/cgi-bin/book.php)。

## 并行开发边界

- UI 改动默认落在一个 feature 和必要的边界解码。跨语言字段变更需同时证明新旧载荷行为。
- 设备验证、提交、编排、知识与主机适配可分批独立工作。仓库范围的配置、发布、热重载、角色鉴权属于共享接缝，修改这些接缝的批次先串行落地。
- 每批先定真实读写者和协议，再选择最小迁移范围。上线后仍需支持的旧入口应有名字、调用方与表征测试。一个治理阶段可包含多批独立提交，阶段收口或准备交付、合并时统一对齐 AOCI。
