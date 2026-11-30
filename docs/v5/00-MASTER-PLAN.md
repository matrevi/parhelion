# Parhelion 5.0「Glass Lab（透明实验室）」主架构与并行开发总纲

> 状态：已批准实施 · 目标版本：`5.0.0` · 基线：`4.5.0` (`d9f06ac`)

## 1. 改革目标

Parhelion 5.0 解决历史上两个对立痛点：
1. **v3 时代平台被绕过**（`ops-bench` 93 段对话中 MCP 调用 0 次）：工具输出臃肿、单步慢、不如裸 CLI/SSH 顺手；
2. **v4.4–4.5 时代模型创新力被过度禁锢**：离线 Colima 1-commit shallow 盲盒看不到历史与 SDK/ELF、引导卡片用 `Change one thing / Cite G-?` 微操大模型、近似补丁与严苛账本 schema 打断思考、主控在 `compacting` 期间误停活跃席位。

**核心原则**：
- **硬底线由基础设施静默兜死**：凭据隔离、冻结 oracle、`device_broker` 串行排队、供应商余额熔断、重启恢复、`latest` 榜型回滚保底全部保留。
- **把物理“X 光机”与架构自由度还给模型**：开放公开白名单的 Git 历史（20 commits）、只读 SDK/文档镜像、`parhelion_inspect`（ELF/SDK/Diff/Stage）、秒级 `probe` 快探通道、诊断型雷达卡片（零微操）、第一性原理 `architect` 席位与高带宽同伴看板。
- **零协议税**：所有 v5 改动严格向后兼容现有 1,089 个测试与既有调用路径。

## 2. 严格文件归属矩阵（5 路并行，零冲突）

| 工作包 | 文档 | 独占修改/新增文件 |
|---|---|---|
| **WP1** | [WP1-xray-lab.md](WP1-xray-lab.md) | `cli/opsb_core/agents/seat_checkout.py`, `cli/opsb_core/agents/seat_environment.py`, `cli/opsb_core/services/xray_inspect.py` (new), `cli/opsb_core/mcp/handlers_xray.py` (new), `cli/tests/test_xray_inspect.py` (new), `cli/tests/test_codex_seat_environment.py` |
| **WP2** | [WP2-probe-loop.md](WP2-probe-loop.md) | `cli/opsb_core/services/test_runs.py`, `cli/opsb_core/ledger/retest.py`, `cli/opsb_core/mcp/handlers_bench.py`, `cli/tests/test_test_runs.py`, `cli/tests/test_v5_probe_loop.py` (new) |
| **WP3** | [WP3-radar-brief.md](WP3-radar-brief.md) | `cli/opsb_core/guidance/cards.py`, `cli/opsb_core/guidance/monitor.py`, `cli/opsb_core/guidance/dossier.py`, `cli/opsb_core/drivers/brief.py`, `cli/opsb_core/services/state_card.py`, `cli/tests/test_v5_radar_brief.py` (new) |
| **WP4** | [WP4-architect-peer.md](WP4-architect-peer.md) | `cli/opsb_core/agents/seat_plan.py`, `cli/opsb_core/agents/sprint.py`, `cli/opsb_core/agents/peer.py`, `cli/tests/test_sprint_seats_p26.py`, `cli/tests/test_v5_architect_peer.py` (new) |
| **WP5** | [WP5-mcp-ui.md](WP5-mcp-ui.md) | `cli/opsb_core/mcp/schemas.py`, `cli/opsb_core/mcp/tools.py`, `cli/opsb_core/mcp/handlers_agents.py`, `cli/opsb_core/ledger/note.py`, `Sources/Parhelion/Features/AgentMesh/AgentMeshNodeCards.swift`, `Sources/Parhelion/Features/AgentMesh/AgentMeshSpawnSheet.swift`, `cli/tests/test_mcp_server.py`, `cli/tests/test_v5_mcp_surface.py` (new) |

## 3. 锁定跨包接口契约

1. **WP1 → WP5**: `cli/opsb_core/mcp/handlers_xray.py` 导出 `tool_parhelion_inspect(args: dict[str, Any], workspace: Path) -> dict[str, Any]`，支持 `kind` ∈ `("elf", "sdk", "history_diff", "stage_breakdown")`。
2. **WP2 → WP5**: `cli/opsb_core/services/test_runs.py` 定义 `LEVELS = ("probe", "smoke", "standard", "final")`；`tool_parhelion_test` 接受可选 `wait_sec: float | int | None = None`（上限 `45` 秒）。
3. **WP4 → WP5**: `cli/opsb_core/agents/seat_plan.py` 定义 `MODES = ("solo", "dual", "full", "race", "pipeline", "explore")`，`CONTRACT_ROLES = ("race", "recon", "integrator", "knowledge", "architect")`，`seat_role("architect") == "architect"`。
4. **WP4 → WP5**: `cli/opsb_core/agents/sprint.py` `_stop_seats(..., force: bool = False, reason: str = "")` 与 `start_sprint(..., force_stop: bool = False, stop_reason: str = "")`。
5. **WP4 → WP5**: `cli/opsb_core/agents/peer.py` `envelope(..., evidence=None)` 缺省自动回填 `{"class": "local", "ref": "worker-analysis"}`（显式传入非法 `class` 时仍校验报错）。
