# WP4 · 第一性原理 `architect` 席位、高带宽同伴看板与防误杀编排开发规范

## 目标
把 `ops-bench` 11-22 / 11-23 产生爆发式涨分的三大编排法宝正式产品化：
1. 第一性原理/天马行空 **`architect`** 席位与 **`mode="explore"`**；
2. 高带宽、低摩擦的同伴技术看板 `peer.py`；
3. 阻止主控在 `compacting` 或有活跃在途实验时误杀席位。

## 独占文件清单
- 修改：`cli/opsb_core/agents/seat_plan.py`
- 修改：`cli/opsb_core/agents/sprint.py`
- 修改：`cli/opsb_core/agents/peer.py`
- 修改：`cli/tests/test_sprint_seats_p26.py`
- 新增：`cli/tests/test_v5_architect_peer.py`

> 严禁修改上述清单之外的任何文件（`schemas.py`/`tools.py`/`handlers_agents.py` 由 WP5 接线）。

## 详细设计

### 1. `cli/opsb_core/agents/seat_plan.py`
- 扩展常量：
  - `MODES = ("solo", "dual", "full", "race", "pipeline", "explore")`
  - `CONTRACT_ROLES = ("race", "recon", "integrator", "knowledge", "architect")`
  - 注意：`architect` **不在** `NON_TEST_ROLES` 中！`architect` 可以用 `parhelion_inspect`（SDK/ELF/History）和 `parhelion_test(level="probe")` 原型验证大胆假设，并在自己的独立分支上产出蓝图或原型 SHA 交给 `solo`/实现席！
- 在 `TASKS` 中新增 `"architect"` 任务契约：
  - 明确要求从数学公式、算子语义与芯片存储/指令层次的第一性原理出发，挑战当前在榜实现的核心假设，提出 2–3 套正交颠覆式架构（如算法重写、零 TPipe/裸 UB、执行单元切换、热冷路径拆解），可用 `parhelion_inspect` 查 SDK/ELF、用 `parhelion_test(level="probe")` 验证核心原型，并将蓝图与实测/原型 SHA 通过 `parhelion_squad` 分享给本题队友。
- `seat_role(seat)`: 当 `seat == "architect"` 或 `seat.startswith("architect-")` 时返回 `"architect"`。
- `expand_seats(mode, tracks)`:
  - 当 `mode == "explore"` 时，展开为 `["solo", "architect"]`（若 `tracks` > 1 则展开为 `["solo", *[f"architect-{i}" for i in range(1, tracks + 1)]]`），`collab = "orthogonal"`。
- `normalize_specs(...)`: 允许 `role` ∈ `("worker", "knowledge", "architect")`。

### 2. `cli/opsb_core/agents/sprint.py`
- 支持 `role="architect"` 单席启动（类似 `scout_seat`，在 `start_sprint` 中可按题单独加开 `architect` 席位，复用独立 `.worktrees/sprint-architect` 分支）。
- **防主控误杀席位保护**（`_stop_seats` 与 `start_sprint`）：
  - 扩展签名：`_stop_seats(manager, ws, names, *, preview: bool, force: bool = False, reason: str = "")` 与 `start_sprint(..., force_stop: bool = False, stop_reason: str = "")`（默认全向后兼容）。
  - 当 `preview=False` 且 `force=False` 时：
    - 若目标席位状态为 `"compacting"`，**拒绝停席**，在 slot 中返回 `state="protected"`, `reason="seat is compacting; wait for compaction to finish or pass force_stop=true with stop_reason"`；
    - 若目标席位有正在运行/排队的活跃测试（通过 `test_runs` 查到该 `agent_id` 有 `status in ("queued", "running")` 的记录），且未提供 `stop_reason` / `force=True`，**拒绝停席**并返回 `state="protected"`, `reason="seat has an in-flight test run; pass force_stop=true with stop_reason to override"`。
  - 当 `force=True` 时照常停席并把 `stop_reason` 写入系统生命周期消息。

### 3. `cli/opsb_core/agents/peer.py`
- 提升技术沟通带宽：
  - `CLAIM_MAX = 600`（原 280）
  - `ATTACH_MAX = 2400`（原 1200）
  - `BROADCAST_VERIFIED_MIN_SEC = 180`（对 `evidence.class in ("paired", "online_receipt")` 的已验证突破，跨题全员广播冷却降至 180 秒；未验证 `local` 仍保持 600 秒防噪声刷屏）。
- **零摩擦证据默认回填**：
  - 在 `envelope(...)` 中，当 `evidence` 为 `None` 或空 dict/空串时，**不再抛出 `ValueError`**，而是自动回填 `{"class": "local", "ref": "worker-analysis"}`（由 `_evidence.marker()` 自动挂上 `待验证` 标记，既防假证据污染知识库，又绝不因少填一个 JSON 字段打断同伴技术讨论！）；若调用方显式传入了非法 `class`（如 `"magic"`），仍保持校验报错。
  - 更新 `CLAIM_HINT` 中的数字说明（600 字符）。

## 验收与自测
- 运行 `~/.parhelion/venv/bin/python -m pytest cli/tests/test_sprint_seats_p26.py cli/tests/test_v5_architect_peer.py cli/tests/test_peer*.py -q` 全绿。
- 验证 `mode="explore"` 展开 `solo + architect`、`compacting`/在途测试席位防误杀与 `force_stop=True` 覆盖、`peer.envelope` 缺省 evidence 自动标 `local/待验证` 以及 600/2400 字符高带宽传递。
