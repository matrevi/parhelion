# 优化任务池

所有条目以源码入口、现有协议或可复放测试为证据。优先处理已经证明重复或使状态分裂的实现。需要产品取舍、线上迁移或真机观测的项单列。

| 优先 | 区域 | 证据与治理方向 | 验收 |
| --- | --- | --- | --- |
| P0 | 导入与共享状态 | `cli/opsb` 启动 `opsb_core`，`scheduler/estimator.py`、`scheduler/parhelion_paths.py` 等延迟导入 `cli.opsb_core`。两种身份及 scheduler→CLI 依赖一起盘点 | 同一进程配置及缓存只有一个实例，实际 CLI、直接 scheduler 和 bundle 均可运行 |
| P0 | 配置与环境 | scheduler 内九份配置适配和两份入口工作区发现、集体记忆的五份默认值合并、驱动与配置仓库的重复读写已收敛。控制端与远端仍重复定义部分设备默认值 | 逐入口核对默认值和原子写入，保留隔离 home、离线脚本和已有环境变量优先级 |
| P0 | 提交与判题 | CLI、MCP、daemon 和 history reconcile 各自持有部分派发或回写语义。统一回执读口后对照 `queue_service`、`submit_runner`、`submit_reconcile`、`sync_reconciler` 的状态迁移矩阵 | 同一 SHA 从验证到收件箱，重试/回放不重复计费及投递，best/latest 和三种 intent 均覆盖 |
| P1 | 测试与 CI | pytest 已统一发现与 CLI 导入路径并迁移 40 个 pytest 模块。独立 unittest、SSH 与设备运行器仍有专用装配。macOS 工作流在分支中已定义 | 首次托管运行确认 Python 与 Swift；后续按真实入口审计剩余测试路径与可重复耗时 |
| P1 | 依赖方向 | `mcp/handlers_agents.py` 代理 daemon，daemon 注册 MCP 路由；`agents/manager.py`、`drivers/registry.py` 与 `guidance/monitor.py` 有相互调用。剔除回放中的一处循环后，AST 仍发现 6 个循环组件，最大组件横跨 97 个模块 | 协议入口只做身份、解析和接线。明确应用用例所有者，按已清理模块增加依赖方向检查 |
| P1 | API 与数据模型 | MCP schema/角色清单、CLI argparse 和 Swift Codable 各自描述部分公共字段。热/冷队列卡还根据 badge 文本分流 | 以字段契约和真实载荷测试覆盖两端。对旧 daemon 和 CLI 载荷留兼容读口 |
| P1 | UI 和状态 | `ContestStore` 同时持有装配、冷刷新、配置、知识库和云环境。容器应让各业务状态的生命周期清楚。设计系统存在多个状态映射入口 | 保留旧工作区结果丢弃、刷新合并、热帧不阻塞、SwiftUI 卡片稳定身份 |
| P1 | 持久化与缓存 | `config.py`、`parhelion_paths.py`、`judge_score_fetch.py`、知识库、CANNLab 各有原子读写。mode、加锁、NaN 修复和文件布局有真实差异 | 按协议逐类收敛，保留权限、原子性、重放顺序与线上数据兼容。热/冷缓存各自有明确失效原因 |
| P1 | 知识库首次播种 | `knowledge/seeding.py` 在取得索引锁前检查目标存在，两个入口同时初始化时后进者可用模板覆盖刚写入的索引。`knowledge/store.py` 对正文也先检查、再以覆盖式操作发布 | 用交错调用验证已经发布的索引和正文不会被覆盖，保持初始化幂等、现有模板和索引格式 |
| P1 | 重试与进程 | Judge 匹配、补偿、CANNLab 轮询、SSH 流、Harness 恢复均有重试。每种失败是否可重试、退避所有者、退出责任需显式记录 | 优先统一同一外部服务内的策略。保留判题与设备的不同终态和失败分类 |
| P1 | 权限与身份 | worker 配置净化、运行隔离与越界报告由不同边界实现，各 Harness 有 ABI 差异 | 以输入角色、文件权限和安全现有策略建立契约表。未经授权的角色收窄或扩大记录待确认 |
| P1 | 设备运行 | 一次性 probe 与 stream 的身份分类已合并。两份 `npu-smi` 解析、锁扫描与历史计算仍有差异。runtime 有 SSH 拼接、管道与结果格式兼容 | 先收集已部署版本与 fixture，保持只读、远端仅标准库、整批独占、TLE 重排和原始证据 |
| P2 | 计量与日志 | 应用、工具流量、会话用量与回放分别有读写路径，工单与公开说明涉及时间和来源 | 统一可确定的结构化字段，保持旧回放可读并避免高频重复写入 |
| P2 | 构建与发布 | Python `__version__` 已被运行时读取，`bundle_app.sh` 仍硬编码产品版本，DMG 再次解析 | 发布 semver 只需修改一处。保留独立的 macOS 构建编号及覆盖参数 |
| P2 | 历史说明与浅转发 | 多代运行手册、`fast_feedback_service` 和知识库兼容门面同时存在 | 历史比赛记录继续可读。能证实无真实调用的转发层迁移后删除，更新当前入口和索引 |

## 待确认

- 删除旧版独立探针、工作区旧清单、旧 Swift/daemon 载荷或旧知识图记录，需要部署存量证据及明确的支持周期。
- 合并独立存储、取消 Harness 或关闭已有可选模式属于产品或迁移决策。
- 真实比赛判题和实机可用性需测试工作区、设备及额度安排。先保持离线回放与传输测试可运行。
