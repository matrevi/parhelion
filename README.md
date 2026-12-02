# Parhelion

Native macOS SwiftUI telemetry & Bayesian submission supervisor + modular `opsb` CLI for heterogeneous NPU kernel engineering.

## Architecture

See the [architecture map and incremental refactoring log](docs/architecture/README.md).

Parhelion is a standalone, workspace-agnostic macOS application. All user configuration, credentials, per-workspace benchmark specs, scheduler runtime state, and cross-contest breakthroughs live cleanly under `~/.parhelion/` (`PARHELION_HOME`), never inside the application repository or `.app` bundle.

```text
parhelion/
├── Package.swift                      # SwiftPM macOS 14+ App (`Parhelion`)
├── Sources/Parhelion/                 # Native SwiftUI UI (App, Core, Domain, DesignSystem, Features)
├── scripts/
│   ├── generate_icon.swift            # CoreGraphics vector AppIcon generator
│   ├── bundle_app.sh                  # Release build + codesigned `/Applications/Parhelion.app` bundler
│   └── build_dmg.sh                   # Compressed UDZO `.dmg` + SHA-256 release packager
├── cli/
│   ├── opsb                           # Thin executable entrypoint (`~/.local/bin/opsb`)
│   └── opsb_core/                     # Layered Python CLI + local HTTP/SSE telemetry daemon
├── scheduler/                         # Paired-kperf Simplex-MAP estimator, 4-stage gate & WSPT scheduler
├── runtime/                           # Generic 3-phase NPU runner (`npu-test.py`, `npu_runtime/`) & judge client
├── templates/
│   └── breakthrough/schema.json       # Empty schema template (zero contest data)
├── skills/
│   └── kernelc-deep-reference/        # Optional generic KernelC reference skill
└── docs/
    ├── SCHEDULER_DESIGN.md
    ├── BENCH_EVOLUTION_DESIGN.md
    └── REALTIME_TELEMETRY_PLAN.md
```

## Runtime Data Layout (`~/.parhelion/`)

```text
~/.parhelion/
├── config.json                        # Registered workspaces, active workspace, SSH hosts & gate config
├── cj_accounts.json                   # Multi-account judge credentials (0600)
├── daemon.json / daemon.lock          # Localhost HTTP/SSE daemon endpoint & bearer token
├── cache/                             # TTL & code-fingerprint caches
├── logs/                              # Daemon & submission worker logs
├── sessions/                          # Auth sessions
├── breakthrough/                      # Cross-contest shared structured KernelC playbook
│   ├── schema.json
│   ├── index.json
│   └── entries/*.md
└── workspaces/
    └── <slug>-<sha1[:8]>/             # Per-workspace isolated specs & scheduler state
        ├── meta.json
        ├── bench-specs/               # Per-problem cases_*.json & bench_feedback.json
        └── state/                     # scheduler_state.json, backfill_ledger.jsonl, verified_escapes.json, agent_bus.db
```

## Multi-Harness Agent Mesh (v3.2)

The fifth sidebar tab「Agent 协作流 / Agent Mesh」renders the whole collaboration topology on one canvas:
the active Harness as orchestrator in the centre, its native subagents on dashed branches, and
cross-Harness external workers on solid bidirectional Bézier lanes (pulses travel on the arcs).

- **Bus & lifecycle** — `opsb daemon` owns an `AgentMeshManager`; agent state and the monotonic message
  log live in a stdlib SQLite WAL file at `~/.parhelion/workspaces/<id>/state/agent_bus.db`.
  Every worker runs as its own process group (`-pgid` teardown) in an isolated git worktree
  (`readonly` / `shared` modes available).
- **HTTP control plane** — `GET /v1/agents/pool`, `POST /v1/agents/spawn|wait|directive|cleanup`,
  `POST /v1/agents/<id>/send|stop|report`, `GET /v1/agents/<id>/messages|inbox`; all bearer-token guarded.
- **Role-scoped MCP** — orchestrator sees 15 `parhelion_*` tools, a worker sees 11
  (`parhelion_agent_report` / `parhelion_agent_inbox`, no orchestration tools).
  `parhelion_agent_spawn` rejects `driver == active_driver` (homogeneous subagents stay native),
  and `parhelion_agent_wait` defaults to 25 s with a hard 45 s ceiling.
- **Zero-poll UI** — the compact `agent_mesh` projection rides the existing 1 Hz `/v1/stream/hot` SSE frame;
  full message history is fetched only when a node is selected.

## Test Platform & Worker Economy (v4.0)

Design: [docs/v4/00-OVERVIEW.md](docs/v4/00-OVERVIEW.md) · release notes: [docs/v4/RELEASE-NOTES.md](docs/v4/RELEASE-NOTES.md).

- **One suite per problem** — `bench-specs/<Problem>/suite.json` is owned by the platform and versioned
  (`opsb bench suite show|migrate|add-variant`). Cases are the unit; buckets are labels. Every official case
  is timed by default: warmup samples are discarded and warm minima are reported.
- **Three levels** — `opsb test <Problem> --level smoke|standard|final`. Standard is formal evidence for the
  submit gate. Workers may only pick a level; the profile/experiment/timing/repeats options are rejected for them.
- **Device broker** — one resident process on the device host executes jobs in WSPT order, owns the device lock,
  re-queues the remainder after a TLE and reaps dead tickets.
- **Asynchronous MCP tests** — `parhelion_test` returns a request id within a couple of seconds and
  `parhelion_test_wait` waits at most 45 s. Identical requests join or reuse a run. Finished runs reach the
  requester's inbox as a `test_result`. The stdio MCP server handles requests on worker threads.
- **Worker economy** — sprints default to one worker per problem (`mode=solo|dual|full`). A provider balance or
  quota fault suspends the driver once. Compaction follows the model window (30 %, clamped to 120k–400k tokens).
  A ≤2 KB state card seeds briefs and compactions.
- **Hygiene** — tests run against a temporary `PARHELION_HOME`. Gate verdicts are logged only when they change.
  `opsb doctor clean [--remote] [--apply]` moves test residue to `~/.parhelion/trash/` and clears dead device tickets.

## Contest Problem Scraping

A contest link (or bare contest name / Judge object id) resolves to the real problem set through
three read-only public endpoints, so a new workspace never starts from placeholder operators:

```bash
opsb workspace init ~/Competitions/<contest> --contest-url https://judge.invalid/public/<contest> --activate
opsb workspace sync-problems ~/Competitions/<contest>        # refresh an existing workspace
```

`/api/groups/public` → `/api/contests/group/<group_id>` → `/api/problems/contest/<contest_id>`
yields titles, slugs, difficulty tiers, kernel pattern and judge ids; existing repo slugs and paths
are preserved on re-sync, and removed problems are reported (their directories are never deleted).

## Per-Problem Template & Private Repo Bootstrap

`workspace init` / `workspace sync-problems` also wire each problem directory to the two
external systems the submission pipeline expects:

- **Official template** — `GET /api/problems/<problem_id>/template` (public, no login)
  returns the starter `CMakeLists.txt`, `kernel.asc`, `main.asc`, `reference.py`,
  `sample.py`, `run.sh` … They are written only when missing, so user edits survive a
  re-sync, and Parhelion-owned names (`AGENTS.md`, `PROBLEM.md`, `DESIGN.md`,
  `SCORE_HISTORY.md`) are never replaced.
- **Private repo** — `gc repo create <repo_slug> --private` creates `owner/accel-…-<slug>`
  (an already existing repo counts as success), then the directory is `git init`-ed on
  `main`, committed and pushed to `https://gitcode.com/<owner>/<repo_slug>.git`. The first
  push after creation is forced because GitCode seeds a README; later pushes are never
  forced and a rejection is reported instead of overwritten.

Add `--no-repos` to either command to skip both steps (offline or CI scaffolding).

## Python tests

From the repository root, install test dependencies with `python -m pip install -r requirements-test.txt`
and run the suites with `python -m pytest -q`.
For changes to judge receipts, scoring, or dispatch, use the focused suite first:

```bash
python -m pytest -q scheduler/tests/test_receipts.py cli/tests/test_sync_reconciler.py \
  cli/tests/test_dispatch_lifecycle.py cli/tests/test_mcp_server.py::test_sprint_replay_and_candidate_feedback
```

For a faster full run, use `python -m pytest -n 4 --dist loadfile -q`.
Add `--durations=15` to either full run to see which tests take the most time.

## Build, Install & Release DMG

```bash
chmod +x scripts/bundle_app.sh scripts/build_dmg.sh
./scripts/bundle_app.sh --install      # Build & install /Applications/Parhelion.app + ~/.local/bin/opsb
./scripts/build_dmg.sh                 # Package dist/Parhelion-v<ver>-<arch>.dmg + .sha256
```

This builds `Parhelion.app`, installs it to `/Applications/Parhelion.app`, and symlinks `~/.local/bin/opsb`.

The app bundle and DMG use `__version__` in `cli/opsb_core/__init__.py`. Increment the separate macOS build number (`CFBundleVersion`) in `scripts/bundle_app.sh` when cutting a release.
