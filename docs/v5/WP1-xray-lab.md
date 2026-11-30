# WP1 · X-Ray 硬件与历史实验室开发规范

## 目标
打破隔离席位的“单提交盲盒”与“芯片不可见”限制，在不放开 `ssh npu`、不泄露凭据和隐藏测例的前提下，把**公开代码演进历史**、**只读 SDK/文档镜像**和**统一物理 X 光工具 `parhelion_inspect`** 交给每个席位。

## 独占文件清单
- 修改：`cli/opsb_core/agents/seat_checkout.py`
- 修改：`cli/opsb_core/agents/seat_environment.py`
- 新增：`cli/opsb_core/services/xray_inspect.py`
- 新增：`cli/opsb_core/mcp/handlers_xray.py`
- 新增：`cli/tests/test_xray_inspect.py`
- 修改：`cli/tests/test_codex_seat_environment.py`

> 严禁修改上述清单之外的任何文件（如 `tools.py`、`schemas.py` 由 WP5 负责接线）。

## 详细设计

### 1. `seat_checkout.py`：公开白名单多提交历史打包
- 为 `snapshot(tree: Path, *, history_depth: int = 20) -> Snapshot` 增加可选参数 `history_depth: int = 20`（默认 `20`，传 `1` 时与旧行为完全一致）。
- 在 `Snapshot` dataclass 中增加 `shallow_boundary: str = ""`（最老包含提交的 SHA，用于写 `.git/shallow`；当 `history_depth <= 1` 或只有 1 个提交时等于 `base`）。
- 遍历 `git rev-list --first-parent -n <history_depth> HEAD`：
  - 仅收集每一步 commit 对象、其 root/subtree 对象，以及其中满足 `public_file(path)` 且模式在 `{100644, 100755}` 的 blob（绝不打包任何非公开路径或隐藏测例文件，且总包大小不超过 `MAX_PACK_BYTES`；若多提交超过预算则自动优雅回退到 `history_depth=1`）。
  - `files` 与 `hidden_paths` 仍严格对应 `HEAD` 树（用于工作区检出和 `--skip-worktree`）。
  - 导出时（`seat_environment.export_candidate`）仍以 `io.parhelion.base`（即 `HEAD` 起点）为基线，绝不破坏候选审核边界。

### 2. `seat_environment.py`：兼容多提交 shallow 与可选只读 SDK 镜像挂载
- `_seed(snap)`: 写 `.git/shallow` 时使用 `snap.shallow_boundary or snap.base`（当 `snap.shallow_boundary` 非空且其存在父提交时写 `.git/shallow`，保证容器内 `git log` / `git diff` 正常且不触发 promisor 缺失错误）。
- 新增常量 `SDK_MOUNT = "/opt/parhelion-sdk"` 与辅助函数 `_resolve_sdk_mirror_dir() -> Path | None`：
  - 优先读取 `ConfigRepository.load().get("seat", {}).get("sdk_mirror_dir")` 或环境变量 `PARHELION_SDK_MIRROR`，回退检测 `resolve_parhelion_home() / "docs-mirror"`；仅当是真实存在目录（非符号链接到敏感路径）且包含至少 1 个文件时返回。
  - 若 `_resolve_sdk_mirror_dir()` 非空，在 `docker run` 中额外挂载 `--mount type=bind,src=<dir>,dst=/opt/parhelion-sdk,readonly`，并在安全核验中接受 `[("volume", self.volume, CHECKOUT)]` 或 `[("volume", self.volume, CHECKOUT), ("bind", str(sdk_dir), SDK_MOUNT)]`（必须校验 `ReadOnly == True`）。
  - 注意不要破坏既有 `test_codex_seat_environment.py` 中对无 SDK 镜像时默认 mounts 的断言（当目录不存在或为空时不添加 bind mount！）。

### 3. `cli/opsb_core/services/xray_inspect.py`（新模块）
实现 4 类只读、有字节上限（默认 `MAX_BYTES = 3800`）的物理诊断查询函数：
1. `inspect_elf(workspace: Path, problem: str, sha: str | None = None, limit: int = 15) -> dict`:
   - 复用 `opsb_core.fast_feedback.elf_guard.evaluate_elf_guard` 或读取 `results/<problem>/<sha*>` 中的 ELF/构建产物与 `result.json`；若存在 `.o` 文件则尝试用 `nm` / `llvm-nm` 提取按大小降序的前 `limit` 个热符号及是否超 16KB AIV L1I 红线；无产物时清晰返回 `available: False` 及建议先跑 `build_only`/`probe`。
2. `inspect_sdk(query: str = "", path: str = "", limit: int = 20) -> dict`:
   - 只读扫描本地 SDK/文档镜像目录（`_resolve_sdk_mirror_dir()` + `templates/hardware` + `templates/snippets`），严禁访问 `~/.parhelion` 凭证或工作区 `state/`。
   - 传 `path` 时（严格路径穿越校验）分页读取文件内容（≤3KB）；传 `query` 时大小写不敏感检索匹配文件名与行片段（最多 `limit` 条命中）。
3. `inspect_history_diff(workspace: Path, problem: str, *, base_sha: str = "", sha: str = "HEAD", limit: int = 15) -> dict`:
   - 仅针对满足 `seat_checkout.public_file` 的路径执行只读 `git log` / `git diff --stat` / 截断 patch（≤3.5KB）；自动解析 `base_sha="best"` 或 `"board"` 为当前榜单/历史最优 SHA；绝不暴露隐藏路径或非公开文件。
4. `inspect_stage_breakdown(workspace: Path, problem: str, sha: str | None = None, top_n: int = 6) -> dict`:
   - 聚合 `pmu_torch_card` + `cold3_probe` + 最近正式/probe 测试 `report.json` 中最慢 `top_n` 用例（热态/冷态对比、主导管道、ours/tbest 倍率），一屏给出瓶颈分布。

### 4. `cli/opsb_core/mcp/handlers_xray.py`（新模块）
- 导出 `tool_parhelion_inspect(args: dict[str, Any], workspace: Path) -> dict[str, Any]`。
- 校验 `kind` ∈ `("elf", "sdk", "history_diff", "stage_breakdown")`；对于 worker 调用且 `kind != "sdk"`，若未传 `problem` 则从 `_caller_agent_id` 对应 bus 记录自动补齐，若传入其他题目则抛 `PermissionError`（守住题间边界）。

## 验收与自测
- 运行 `~/.parhelion/venv/bin/python -m pytest cli/tests/test_xray_inspect.py cli/tests/test_codex_seat_environment.py -q` 全绿。
- 验证 `seat_checkout.snapshot()` 多提交打包绝不包含非白名单文件、容器内 `git log` 可见历史、`inspect_sdk` 拒绝 `../` 路径穿越。
