# WP3 · 诊断型雷达与情报优先 Brief 开发规范

## 目标
彻底去除保姆式微操（`Change one thing` / `run ... exactly as written` / `Cite G-?`），把 `guidance` 从“处方型监工”改造成“高密度物理雷达”，并把 `brief.py` 翻转为“情报与创新授权优先、规则极简后置”。

## 独占文件清单
- 修改：`cli/opsb_core/guidance/cards.py`
- 修改：`cli/opsb_core/guidance/monitor.py`
- 修改：`cli/opsb_core/guidance/dossier.py`
- 修改：`cli/opsb_core/drivers/brief.py`
- 修改：`cli/opsb_core/services/state_card.py`
- 新增：`cli/tests/test_v5_radar_brief.py`

> 严禁修改上述清单之外的任何文件。

## 详细设计

### 1. `cli/opsb_core/guidance/cards.py`：处方型卡片 → 诊断型雷达
- 保持 `build(cls, problem, stuck, gap, *, lead=None, kb=None, limit=800) -> tuple[str, dict]` 签名与 `limit=800` 字节上限完全兼容。
- 彻底移除所有保姆式措辞（`Change one thing:`、`run the first finding's suggested experiment exactly as written`、`Cite G-? in your next note`）：
  - `scale_mismatch`（数量级差距）：输出精准 `ours/tbest` 倍率、加权剩余空间与最近小改停滞信号；明确给出**创新绿灯**：*"Current architecture is likely ceiling-bound; full algorithm/dataflow redesign (multi-part rewrite, zero-TPipe, execution-unit switch) is encouraged. Use `parhelion_inspect` (elf/sdk/stage_breakdown) and `parhelion_test(level='probe')` to test bold ideas fast."*
  - `plateau`（平台期）：输出当前局部天花板与瓶颈桶，建议用 `parhelion_inspect` 排查 ELF/L1I/SDK 或切换正交算法思路，不再要求只调单变量。
  - `build_loop` / `wa_loop`：只陈述精确编译错误签名 / 连续失败用例 / 最近通过 SHA 与 `level="probe"` 快速定位入口，不教大模型按步操作。
  - `scout`（侦察发现）：不再要求“照搬第一条实验执行”，而是在卡片中直接提供精炼的发现摘要/定位指针（可从 `ev.get("highlights")` 或 `ev.get("refs")` 展示），声明 *"Scout leads for your evaluation (adopt, adapt, or discard)"*。
  - `no_candidate`：简洁提示自最近一次通过运行以来的耗时与最近通过 SHA，鼓励快速 `probe` 验证新想法或整理当前工作树。
- 卡片尾部 `Sources:` 只列文件指针（如 `gap.md, hardware.md`），**不再要求 `Cite G-?`**。
- 保留 `adoption(card, rows)` 函数签名兼容性（既有测试可能直接调用它检查显式引用），同时在 `monitor.py` 中扩展客观采纳判定。

### 2. `cli/opsb_core/guidance/monitor.py` & `dossier.py`
- 在 `monitor.py` `follow(...)` 中：除了显式引用 `G-N` 外，只要卡片送达后该席位产生了新的实验提交并取得客观加速（`next_best`），即使模型没有在 note 中写 `G-N`，也自动将卡片状态推进为 `"adopted"`（`adopted_by=exp_ref`），不再因“忘记打卡”误判为 `not_adopted`！
- 在 `monitor.py` 构建 `scout` 卡片的 `ev` 时，顺带把侦察席最新 2–3 条 `claim` 摘要（各 ≤90 字）放入 `ev["highlights"]`，让 worker 不必多跑一轮读文件就能先看懂侦察结论。
- 在 `dossier.py` 的 `render_index(...)` 中，把指引措辞改为探索友好语气，并补充 `parhelion_inspect`（`elf`/`sdk`/`history_diff`/`stage_breakdown`）和 `level="probe"` 快探提示。

### 3. `cli/opsb_core/drivers/brief.py` & `cli/opsb_core/services/state_card.py`
- 翻转 `compose_session_brief(...)` 内容结构（仍严格控制在 `MAX_BRIEF_BYTES = 1500` 内）：
  - **顶部（情报与创新授权优先）**：
    1. 题目、角色、权重 + 目标分与榜首差距行 `_board_line`（扩展包含 `leader` 分与剩余加权空间，若缓存中有 `leader_score`）+ 逃逸锁（如有）；
    2. 明确一句**架构创新授权**：`"You own the architecture: bold algorithmic/dataflow redesigns and multi-part rewrites are encouraged; validate fast with probe runs."`
    3. 工作树/分支与可编辑文件边界（1 行）。
  - **底部（精简实验室接口，4 行以内）**：
    1. `Lab: parhelion_inspect (elf/sdk/history_diff/stage_breakdown) -> parhelion_test (level=probe|smoke|standard|final, optional wait_sec) -> parhelion_submit_gate (intent=exploit|probe|restore).`
    2. `Peers: parhelion_squad (share designs/data freely; platform auto-tags evidence); parhelion_kb_query when needed.`
    3. 保留核心数据通道规则（`DATA_CHANNEL` 精简为 1 行，避免被截断）。
- `state_card.py` 中精简 `RULES_LINE` 为面向实验室能力的表述（不再重复堆叠消极禁令）。

## 验收与自测
- 运行 `~/.parhelion/venv/bin/python -m pytest cli/tests/test_v5_radar_brief.py cli/tests/test_guidance*.py cli/tests/test_driver_runtime.py -q`（核对所有既有 guidance/brief 测试全部通过，如有旧测试强断言已废弃的 `"Change one thing"` 文案请审慎检查并说明或兼容）。
- 验证所有 5 类卡片均 ≤ 800 bytes、无 `"Change one thing"` / `"Cite G-"` 强制打卡，且 `brief` 在 `1500` 字节内保留完整情报与创新授权。
