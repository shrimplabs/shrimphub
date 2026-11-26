# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

Swarm Controller is a modular agent orchestration system. It spawns LLM-powered subprocesses to build, refactor, and maintain multiple code projects (Godot, Python, TypeScript, Swift/iOS, Unity, Rust, Go, C++, C#). Key properties:

- SQLite-backed state (WAL mode, thread-safe)
- Multiple LLM providers: Minimax, Claude, OpenRouter, Kimi, a local OpenAI-compatible example, custom
- Automatic task retry with failure context fed back into prompts
- Research feeder escalation: on attempt exhaustion a research task is spawned, feeds diagnosis back into the original task (no reparenting -- original task stays the dep-graph node)
- Dependency self-healing: chains unblock when pruned-failed deps are detected
- Post-task validation with auto-spawned bug tasks on failure (runs in a per-agent finish thread, never on the monitor thread)
- Real-time log streaming via SSE, per-project health metrics
- Loop stall detection: injects a redirect prompt when the same tool call repeats 3× identically
- Token tracking: input/output tokens recorded per agent, visible in dashboard
- Auto-QA: game projects (Godot or Unreal) automatically receive an art pass → polish → QA chain every 10 completions, or when their queue runs out of non-QA work
- Auto-audit: cross-project auditing handled by the meta-auditor meta-agent (`api_meta_auditor.py`); per-project `audit` tasks can be created manually or by the Gardener
- Auto-replan: per-project opt-in toggle that spawns `project_plan` when a project's task queue empties
- Context compaction: long agent conversations are summarised mid-run to reduce token usage; threshold is dynamic based on provider context window and max output tokens (~159k for MiniMax's 200k window)
- Jitter: random 1-6 s sleep before every LLM call to spread RPM load (`LLM_JITTER_MIN` / `LLM_JITTER_MAX`)
- Project registry persistence: all managed projects are registered on startup so they always appear in the dashboard
- QA cycle cap: QA agents stop requeuing themselves after `qa_max_cycles` (default 3, configurable); prevents infinite QA loops
- Dep violation checker: monitor kills any agent whose task has unmet dependencies (catches both in-memory and DB-tracked agents after restart)
- Worktree `.godot` cache seeding: new worktrees copy the `.godot/` directory from the main project so Godot class_name resolution works correctly during validation
- Integrity diagnostics: on-demand dependency-graph and task-ownership report (missing deps, cycles, orphaned agents, dead blockers, stale heads) with opt-in repair, shown in the dashboard
- Unified Chat: first-class co-pilot (`/api/unified-chat`) -- scope-aware (global or project), persistent sessions, two-tier memory injection, session compaction, emergency stop, and catastrophic action prevention
- Project Creation Wizard: chat-based new project scaffolding (`/api/wizard/plan`, `/api/wizard/create`)
- RAG backend: optional ChromaDB vector search for agent code context
- Task auto-chaining: tasks created within a project are chained to the project HEAD to prevent floating chains
- Event bus: intra-process pub/sub for `AGENT_FINISHED` / `AGENT_EXITED` lifecycle events. Sourced from `swarm.constants.EVENT_BUS_ENABLED_DEFAULT` (flipped to `True` 2026-08-08 after soak validated p50=1.8s ≤3s target, handler_errors=0). The bus is the primary finish wake-up path alongside the monitor thread's polling loop. Rollback: `POST /api/event-bus {"enabled": false}`, `event_bus_enabled: false` in `config.json`, or `SWARM_EVENT_BUS=0` env var.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt

cp config.example.json config.json   # then edit workspace path

# .env in project root
echo "MINIMAX_API_KEY=your_key" > .env
# or ANTHROPIC_API_KEY / OPENROUTER_API_KEY / KIMI_API_KEY
```

## Running

```bash
.venv/bin/python swarm_runner.py api        # API server + dashboard at http://localhost:5001
.venv/bin/pytest                            # full test suite (includes the dashboard tests -- see below)
.venv/bin/pytest tests/test_api.py          # single file
.venv/bin/pytest tests/test_api.py::TestClass::test_name  # single test

# Dashboard tests need Playwright browsers (one-time install):
.venv/bin/playwright install chromium
.venv/bin/pytest tests/test_dashboard.py
```

## CLI Tools

`tools/swarm-code.py` -- standalone terminal harness for the swarm API (no extra deps):

```bash
# Create a task and block until it finishes (streams agent log)
python3 tools/swarm-code.py <project> "<description>" --wait
python3 tools/swarm-code.py raccoon-city "fix the save bug" --type=bug --wait

# Fire and forget (creates task, prints ID, exits immediately)
python3 tools/swarm-code.py raccoon-city "add a leaderboard"

# Interactive chat REPL -- global or project-scoped
python3 tools/swarm-code.py --chat
python3 tools/swarm-code.py --chat raccoon-city

# Scriptable chat (pipe input)
echo "how many agents running?" | python3 tools/swarm-code.py --chat

# Tail a running agent's log
python3 tools/swarm-code.py --watch <agent_id>

# Health + active agents + task counts
python3 tools/swarm-code.py --status
```

Config: `SWARM_URL` (default `http://localhost:5001`), `SWARM_TOKEN` (if `login_required: true`).

## Interactive Task Work (Claude Code)

You can pick up and complete swarm tasks yourself instead of delegating to background agents. Use the `/swarm-task` skill (`docs/agent-ops/skills/swarm-task.md`; copy it to `~/.claude/skills/swarm-task/SKILL.md` to install):

```
/swarm-task                        # pick highest-priority ready task
/swarm-task shrimp-router          # filter to a project
/swarm-task bug-668875300-0152     # claim a specific task by ID
```

The skill handles claiming (PATCH status→in_progress), doing the work, running tests, and marking complete. It follows the same rules as background agents: no service restarts, one file at a time, fail fast if blocked.

## Milestone skill (the task graph without the controller)

The milestone skill is not in this repository: it ships with [shrimp-pi](https://github.com/shrimplabs/shrimp-pi) (`skills/milestone/`: `SKILL.md` for a lead agent, `taskgraph.py` on the Python standard library, tests in `test/milestone/`). It is the controller's task graph in small, for people who never run the swarm: a lead agent plans a milestone as a task graph kept in the target project (`.milestone/`), starts one sub-agent per ready task in its own worktree (or a sandboxed Pi worker in its own clone), and recording how each ended rewires the graph by the same rules as here -- retry with the failure in the brief, a research task in front, a hold on a blocked report until the user answers, a continuation that dependents move to, a fix inserted after a done task, refile history. A branch merges only after the project's check passes on it. Install from a shrimp-pi checkout: `ln -s "$PWD/skills/milestone" ~/.claude/skills/milestone`. Changes to it go to that repository, not here.

## Issue Tracking

This repo uses **bd** (beads) for issue tracking -- not TodoWrite or markdown TODO lists.

```bash
bd prime                    # full workflow context + session-close protocol
bd ready                    # find available work
bd show <id>                # view issue details
bd update <id> --claim      # claim work
bd close <id>               # complete work
bd dolt push                # sync beads data (only if a Dolt remote is configured)
```

## Shell Commands in Agents

Always use non-interactive flags to avoid agents hanging on confirmation prompts (some systems alias `cp`/`mv`/`rm` to interactive mode):

```bash
cp -f src dst      # not: cp src dst
mv -f src dst      # not: mv src dst
rm -f file         # not: rm file
rm -rf dir         # not: rm -r dir
```

## Architecture

```
swarm_runner.py              entry point + generate_task_script() (builds each agent's prompt and wrapper script)
swarm_mcp_server.py          MCP server exposing swarm API as tools (register in ~/.claude/settings.json)
sync_templates.py            sync state_server.gd + test_harness.gd to all managed Godot projects
sync_state_port.py           sync the STATE_PORT env-var fix to all Godot projects
validate_godot.py            run Godot validation without GUI popups
scan_learnings.py            summarise data/learnings/ into data/AUDIT_LEARNINGS_REPORT.md
swarm/api.py                 Flask app factory, registers all api_*.py route modules, monitor thread, quota watcher
swarm/orchestrator.py        high-level scheduling, fill_slots, quota, infra-freeze check
swarm/agent_runtime.py       agent entry (main): phase pipeline or flat LLM tool loop, prompt selection, continuation logic
swarm/agent_lifecycle.py     agent spawning, subprocess env, timeouts, status checking, finish threads, prune_history
swarm/agent_finish.py        agent completion pipeline (_finish_agent): worktree phase, diff, validation, auto-tasks
swarm/agent_recovery.py      task retry, research feeder escalation, project_plan subtask validation
swarm/agent_loop_helpers.py  loop stall detection, wrap-up warnings, continuation spawning, context compaction
swarm/agent_auto_tasks.py    auto-QA, auto-integration, sprint QA and playthrough-bot spawning
swarm/agent_token.py         agent-side helpers for the per-spawn API token
swarm/runtime_config.py      agent config variables (WORKSPACE, PROJECT, etc.) and sync helpers
swarm/runtime_helpers.py     file locking, path normalization, API helpers, project activity context, lock-conflict handoff
swarm/tool_dispatch.py       tool validation (_TOOL_REQUIRED_ARGS), authority gating and dispatch table (execute_tool)
swarm/meta_investigation.py  out-of-band LLM investigator for repeated errors
swarm/db.py                  SQLite layer (WAL, thread-local connections, schema evolution)
swarm/tasks.py               Task dataclass + SQLiteTaskSource
swarm/projects.py            Project dataclass + SQLiteProjectRegistry
swarm/agents.py              Agent dataclass + SQLiteAgentTracker
swarm/strategies.py          Task selection strategies
swarm/dependencies.py        DAG + cycle detection
swarm/task_chains.py         Auto-chain tasks to project HEAD
swarm/task_mutations.py      Centralized task mutation helpers
swarm/task_history.py        refile history: what earlier reports of the same bug tried, for the next agent
swarm/integrity.py           Shared integrity predicates (task status, project HEAD, agent/task match)
swarm/blocked.py             report_blocked holds: store the report, release with an operator reply
swarm/controller_issues.py   operator inbox in data/controller_issues.jsonl
swarm/analytics.py           Read-only aggregate queries for the dashboard Analytics panel
swarm/circuit_breaker.py     Per-provider circuit breaker (open/half-open/closed state machine)
swarm/config_store.py        safe read-modify-write of config.json (the only sanctioned writer)
swarm/constants.py           Module-level constants (MAX_TOOL_LOOPS, AGENT_TIMEOUT, phase loop limits, etc.)
swarm/events.py              Intra-process event bus for AGENT_FINISHED/AGENT_EXITED lifecycle events
swarm/gardener_knowledge.py  Shared pattern-memory store written by the Gardener meta-agent
swarm/learnings.py           capture observations from completed runs, inject them into later prompts
swarm/log_rotation.py        Log file rotation + signal extraction at agent-finish time
swarm/guard_log.py           fixed-prefix [GUARD] / [EGRESS] log lines counted by log_rotation
swarm/containment_breaker.py suspend auto-mode on a spike of guard-blocked calls (containment_breaker_enabled)
swarm/sandbox.py             macOS seatbelt (sandbox-exec) wrapper for agent subprocesses (sandbox_agents)
swarm/api_authz.py           request classification + agent-token scope enforcement (before_request)
swarm/git_push.py            controller-side git fetch / push for agent projects (push_after_merge)
swarm/provider_utils.py      LLM provider configs + resolution helpers
swarm/provider_usage.py      subscription usage for every provider, normalized to percent used
swarm/llm_utils.py           LLM call helpers and tool-call parsing shared across modules
swarm/model_routing.py       tool-lookahead heuristics for fast/strong switching within a loop
swarm/model_policy.py        strategic routing policy: task_type x phase x complexity -> tier
swarm/model_faults.py        empty replies / provider faults per provider, phase and backend (for /api/health)
swarm/pipeline.py            Pipeline phase definitions and execution (run_pipeline)
swarm/project_graph_policy.py  task-graph validation and repair-prompt policy
swarm/project_kind.py        single source of truth for "is this a Godot / Python / TypeScript project?"
swarm/plugins.py             agent profile plugin loader
swarm/platform.py            OS helpers: process trees, Godot binary lookup, game/orphan process discovery
swarm/godot_bootstrap.py     cache GUT and install it into Godot projects
swarm/branch_intent.py       keep the original task objective across bug/recovery chains
swarm/experiment_metadata.py Experiment arm tagging + metrics stamping
swarm/validation.py          Post-task validation per project type, baseline capture, Unreal builds
swarm/worktree.py            per-agent git worktrees: create, merge (per-project lock), cleanup
swarm/vision.py              Vision model dispatch (MCP, local mlx-vlm, REST)
swarm/mcp_client.py          MCP server subprocess management
swarm/qa_tools.py            QA/vision tools: StateServer, click_element, vision_query
swarm/balance_check.py       game-vs-bot check for playthrough bots that stop making progress
swarm/game_log.py            warnings/errors from an Unreal game log (game_log tool)
swarm/unreal.py              Unreal support: engine discovery, build command, error parsing, crash-reporter reaping
swarm/unreal_remote.py       remote Unreal build worker over SSH (unreal_build_host)
swarm/unreal_timing.py       where an Unreal task's time goes (data/unreal_timings.jsonl)
swarm/unreal_template.py     render templates/unreal into a new project directory
swarm/telemetry_db.py        anonymous play-telemetry SQLite layer (data/telemetry.db)
swarm/player_data.py         turn telemetry aggregates into a prompt text block
swarm/prompts.py             Prompt loading and template rendering
swarm/plan_cleanup.py        backward-compatible re-export of swarm/maintenance/plans.py
swarm/login.py               Auth helpers
swarm/rag/                   RAG adapter (optional): ChromaDB and FAISS backends
swarm/tools/                 agent tool functions (__init__.py re-exports them):
  core.py                    MCP calls, rag_query, web_search, fetch_url, broadcast, delegate_helper; re-exports file/shell tools
  files.py                   file I/O tools
  shell.py                   run_command / run_python, Godot detection, git commit/push/fetch/sync
  tasks.py                   task graph tools: create, list, split, prune, cancel, insert dependency
  knowledge.py               scratchpad, per-project knowledge and shared knowledge tools
  _shared.py                 config vars shared by core.py and path_guard.py
  path_guard.py              path protection and command safety helpers
  shell_guard.py             command / Python-source denylist for agent shells
  controller_notice.py       the note shown to agents that reach into the controller
  blocked.py                 report_blocked tool
  observe_common.py          shared observe layer for QA agents, scenario replayer and playthrough bots
  scenario_qa.py             deterministic scenario executor for Godot QA
  playthrough_kit.py         genre-agnostic scaffold for per-project completion bots
  gpu_scheduler.py           generate_image / generate_3d_asset via a GPU job scheduler
  unreal_assets.py           unreal_edit_assets: the only way agents change Unreal binary assets
  unreal_editor.py           unreal_editor: a live headless editor per agent, driven through Unreal MCP
swarm/closure/               Closure/verification system: specs, proposals, runs, regressions, status, verification, repair planning, documents, escalation, seeds
swarm/phases/                Per-phase agent loop implementations (plan, scout, diagnose, synthesize, work, validate, art, create_tasks)
swarm/maintenance/
  agents.py                  Agent maintenance (restart, reconciliation)
  plans.py                   Sprint plan snapshot management
  project_heads.py           Project HEAD reconciliation & repair
  recovery.py                Recovery branch cleanup
  file_locks.py              File lock tracking and cleanup

# Route modules (registered into api.py)
swarm/api_agents.py          Agent lifecycle endpoints
swarm/api_auth.py            Authentication
swarm/api_broadcast.py       Broadcast read/write (shared knowledge)
swarm/api_analytics.py       Analytics aggregate query endpoints
swarm/api_chat.py            Unified chat co-pilot, legacy chats, project creation from an overview, phase gates
swarm/api_config.py          Configuration, provider, strategy and thinking routes
swarm/api_deps.py            Dependency graph + integrity diagnostics
swarm/api_history.py         Task/agent history
swarm/api_metrics.py         Health metrics
swarm/api_plans.py           Sprint planner management
swarm/api_projects.py        Project management
swarm/api_spawn.py           Agent spawning
swarm/api_snapshots.py       Project snapshot and clone routes
swarm/api_tasks.py           Task CRUD & batch creation
swarm/api_telemetry.py       anonymous play-telemetry ingest and aggregates (no IPs stored)
swarm/api_tools.py           controller-side web_search and fetch_url for sandboxed agents
swarm/api_webhook.py         Webhook firing
swarm/api_wizard.py          Project creation wizard routes
swarm/api_gardener.py        Gardener meta-agent routes + scheduler
swarm/api_librarian.py       Librarian meta-agent routes + trigger logic
swarm/api_cartographer.py    Cartographer meta-agent routes + interval scheduling
swarm/api_archaeologist.py   Archaeologist meta-agent routes + stall detection
swarm/api_scheduler.py       Scheduler meta-agent routes + periodic task creation
swarm/api_meta_auditor.py    Meta-auditor routes + cross-project audit scheduling
swarm/api_meta.py            Meta-agent coordination + mode flag

# Standalone tools (details in tools/README.md)
tools/swarm-code.py          CLI harness: fire-and-wait, --chat, --watch, --status (stdlib only)
tools/shrimp-agent.py        interactive local coding agent on agent_runtime
tools/pipeline-probe.py      run one task through chosen pipeline phases, no server
tools/probe-batch.py         run many pipeline probes from a spec (tools/specs/*.json) and compare
tools/probe_analytics.py     analytics instrumentation for pipeline-probe.py
tools/pipeline-metrics.py    work-phase read/write ratio from agent logs
tools/task_probe.py          dispatcher for per-task-type probes (*_probe.py)
tools/qa_probe.py            QA stack check against a live Godot game, no LLM
tools/feature_probe.py       feature critical path against a temporary Godot repo
tools/harness_qa_probe.py    harness_qa checkpoint handshake check
tools/art_pass_probe.py      art_pass critical path probe
tools/plan_probe.py          plan critical path probe (task creation, write tools blocked)
tools/game_harness.py        LLM-driven game player over the QA tools
tools/graph_to_gif.py        render a project's dep-graph playback as an animated GIF
tools/package_unreal.py      package an Unreal project for macOS and smoke-test the package
tools/mistral_sign_in.py     sign in to a Mistral subscription and store the issued API key in .env
tools/swarm-watchdog.sh      cron dead-man's switch: alert when the swarm is idle with pending work
```

### Key flow

1. `swarm/api.py` `create_app()` initialises SQLite, syncs `swarm_runner` module globals (`_wire_runtime()`), starts the monitor and quota-watcher threads, registers all `api_*.py` route modules
2. Monitor calls `orchestrator.check_dep_violations()` → `orchestrator.check_agent_status()` (reap finished processes) → `orchestrator.fill_slots(generate_task_script)` when auto mode is on
3. `generate_task_script(task)` in `swarm_runner.py` builds a thin Python wrapper that sets config vars then calls `swarm.agent_runtime.main()`
4. `agent_runtime.main()` runs the phase pipeline (`pipeline.run_pipeline`, phases in `swarm/phases/`) when the task has one, otherwise the flat tool loop: call LLM → parse `[TOOL_CALL]` → execute tool → repeat until `TASK_COMPLETE` (max `MAX_TOOL_LOOPS`)
5. `agent_finish._finish_agent()` (re-exported by `agent_lifecycle`) captures diff stat + token usage, handles retry logic, runs post-validation -- all in a per-agent finish thread (`agent_lifecycle.start_finish_thread`), so slow validation never stalls the monitor. The thread publishes `AGENT_FINISHED` on the event bus when done

### Important: module globals sync

`swarm/api.py` (`_wire_runtime()`, called from `create_app()`) imports `generate_task_script` from `swarm_runner` **and** syncs `swarm_runner`'s module-level globals before doing so:

```python
import swarm_runner as _runner_mod
_runner_mod.WORKSPACE = workspace
_runner_mod.LLM_PROVIDER = config.get("llm_provider", "minimax")
# ...
from swarm_runner import generate_task_script
```

This ensures the wrapper scripts get the resolved config, not the defaults baked in at import time.

### Important: config file isolation

`create_app()` accepts a `config_file` parameter. **Tests must pass `config_file=tmp_path/"config.json"`** to avoid writing to the real `config.json`. File config provides defaults; explicit config passed to `create_app()` always takes priority (merged with file first, then explicit values overwrite).

```python
# In tests:
flask_app = create_app(
    config={...},
    data_dir=tmp_path / "data",
    config_file=tmp_path / "config.json",  # REQUIRED to prevent real config corruption
)
```

### Timeout design

Two independent limits apply to agents:
- **Loop limit** -- the primary governor; agents exit cleanly when it is reached. The flat loop uses `MAX_TOOL_LOOPS = 200` (`swarm/constants.py`; `playthrough_bot` gets 500, set in `swarm_runner.py`). Pipeline phases have their own limits in `constants.py` (work phase `WORK_MAX_LOOPS = 150`), overridable per task type with `phase_loop_limits_by_type` (built-in: art_pass work=300, refactor work=200)
- **Wall-clock watchdog** (`AGENT_TIMEOUT = 7200s` default in `constants.py`, overridable via `config.json` `agent_timeout`) -- safety net for truly hung processes only; should not fire on working agents. `agent_lifecycle.effective_agent_timeout()` picks the value per task: task `metadata.agent_timeout` > `agent_timeout_by_type` > `agent_timeout_assets` (4 h) for long work (art_pass, playthrough_bot, or a description naming the headless editor or `unreal_edit_assets`) > `agent_timeout`

### Escalation and self-healing (progressive refinement model)

A task that fails its first attempt is not a failure -- it is the first pass of a multi-pass process. The system uses **progressive refinement** rather than recovery task replacement.

#### Normal retry (attempts < max_attempts)
Task resets to `pending` with `metadata.last_failure` set. Prompt context is tiered by attempt number:
- Attempt 1: description only (clean first try)
- Attempt 2: description + `last_failure` excerpt
- Attempt 3+: description + `last_failure` + `git diff HEAD~1 --stat` and the last 5 commits + directive to try a fundamentally different approach
- After a research feeder: description + `metadata.research_context` (replaces the tiers above)

The tiers are built in `generate_task_script()` (`swarm_runner.py`) from `metadata.failure_attempt`.

#### Exhaustion → research feeder (bug/feature/refactor/integration/playthrough_bot)
When attempts are exhausted for implementation task types (`on_exhaust: "research"` in escalation policy; `_spawn_research_feeder()` in `swarm/agent_recovery.py`):
1. A **research feeder task** is spawned (`type: "research"`, `metadata.feeds_into_task_id=<original_id>`)
2. The **original task** is reset to `pending` (attempts=0), with the research task added as a temporary dependency
3. **Dependents never move** -- the original task stays the authoritative dep-graph node. No reparenting.
4. When research completes, `_apply_research_feeder_result()` injects findings into `metadata.research_context`, removes the research dep, and unblocks the original task
5. Original task retries with the research diagnosis prepended to its prompt

Dedupe guard: only one pending/in_progress research feeder per original task ID. `attempt_history` in metadata accumulates across all resets so agents can see the full failure chain.

Cycle cap: one task gets at most `MAX_RESEARCH_FEEDER_CYCLES` (3, `swarm/constants.py`) feeders. Past the cap no feeder is spawned and the task is flagged `needs_human_review`. A research feeder that itself exhausts its attempts is `cancelled`, and its partial output is still applied to the original task with `needs_human_review` set.

#### Exhaustion → soft gate (art_pass/polish)
`art_pass` and `polish` have `on_exhaust: "research"` in the table, but `_handle_task_failure()` checks `_SOFT_QUALITY_GATE_TYPES` first: an exhausted art or polish pass is marked `completed` with `soft_gate_failed`, `quality_gate_incomplete` and `needs_human_review` in its metadata, and each live dependent gets a warning to inspect visual/UX quality. The chain keeps moving instead of stalling behind a qualitative gate.

#### Exhaustion → cancel (QA/research/plan types)
Task types with `on_exhaust: "cancel"` in escalation policy (qa, harness_qa, hybrid_qa, scenario_qa, research, plan, project_plan, audit; also any type not in the table) are set to `cancelled` -- no feeder spawned. If live (pending/in_progress) tasks still depend on the exhausted task, `_spawn_review_task()` first creates a continuity task so the cancelled node does not strand them (`metadata.cancel_reason = "exhausted_with_dependents"`). QA agents use their own `requeue_self()` mechanism (`swarm/qa_tools.py`).

#### A failure that comes back (task history)
A QA bug that is "fixed", completed and then filed again is a new task, so the retry tiers above never see it: each agent starts from the description alone and repeats the last one's fix (Switchyard, 2026-11-17: a harness artefact was "fixed" in the game three times). `swarm/task_history.py` carries the history across tasks:

- **The link.** QA's `create_bug_task(..., same_as="<earlier bug id>")` sends `metadata.refiled_from`. The controller checks it when the task is created (`stamp_refile`, called from `POST /api/tasks` and `/api/tasks/batch`): it must name a bug of the same project whose whole family (the report plus its continuations and lock follow-ups) is `completed`; anything else is dropped and the tool result tells QA. Without `same_as`, the bugs the filing QA run follows (its dependencies; `metadata.filed_by_task`) are compared by description and a clear best match is recorded as `possible_refile_of` -- a guess, worded as one in the prompt. `refile_count` is always computed by the controller, never taken from the request.
- **What the next agent is shown** (`prompt_block`, prepended in `generate_task_script`): for each earlier report, what was changed (diff stat + commit), what its agent said when it finished (`metadata.closing_summary`, the last assistant message of a completed run, no LLM call), its attempt notes and any operator hints; then three steps -- work out whether this project's code can cause the failure at all, try something different if it can, end with `report_blocked` if it cannot. A continuation gets "what the agent before you left" the same way, and a QA re-run gets the list of bugs it follows with the `same_as` instruction (`rerun_block`).
- **Operator hints are kept.** `POST /api/agents/<id>/hint` from an operator is also stored on the task (`metadata.operator_hints`, last 5), so a retry or continuation still sees it. Hints sent with an agent token are not stored.
- **Research first.** At `refile_count >= refile_research_threshold` (default 2: the second time it comes back) `maybe_research_first` puts a research feeder in front of the new bug with one question: can this be fixed inside the project at all? It uses the ordinary feeder plumbing (`feeds_into_task_id`, `_apply_research_feeder_result`), so the answer arrives as `research_context` and the bug then runs once. The create response carries `research_first`.

`prompts/common/coding_agent_identity.md` ("your sole deliverable is modified source code") names the one exception: a cause outside the project, or a missing tool, ends with `report_blocked`, not a workaround.

#### Game-vs-bot balance check
A playthrough bot that keeps failing may be facing an unwinnable game (`swarm/balance_check.py`). Each bot run is logged as a `PLAYTHROUGH_RUN:` line; at finish every bot-chain agent's best run goes to `data/playthrough_progress.jsonl` (chain = the `playthrough-auto-*` root, followed through retries, continuations and legacy recovery). When 3 agents in a row set no new high-water mark, a `balance-check-*` bug task (`prompts/common/balance_check.md`) is inserted before the bot's next node: it models the game's best case in `tools/balance_sim.py`, and if a perfect player cannot win with margin it retunes one or two numbers itself (no mechanic changes; GAME_DESIGN.md gets a dated "Balance decisions" entry). Its `BALANCE_REPORT.md` becomes the bot's `research_context`. Auto-spawned bots get one check up front unless the project already has a report. Cap: 2 checks per chain.

#### Escalation policy
Defined in `swarm/agent_recovery.py:_DEFAULT_ESCALATION_POLICY` and overridable per-type in `config.json` under `escalation_policy`. Defaults come from `swarm/constants.py`: `max_attempts` 3 (`DEFAULT_MAX_ATTEMPTS`) for bug, feature, refactor, integration, polish, art_pass and playthrough_bot, all `on_exhaust: "research"` with `research_max_attempts` 2; `max_attempts` 2 (`DEFAULT_MAX_ATTEMPTS_QA`) for qa, harness_qa, hybrid_qa, scenario_qa, audit, research, plan and project_plan, all `on_exhaust: "cancel"`. A type missing from the table gets `{"max_attempts": 3, "on_exhaust": "cancel"}`. Example override:
```json
{
  "escalation_policy": {
    "bug":        {"max_attempts": 3, "on_exhaust": "research", "research_max_attempts": 2},
    "qa":         {"max_attempts": 2, "on_exhaust": "cancel"}
  }
}
```

#### Pre-flight baseline validation
Before an agent starts (at worktree creation), `capture_validation_baseline()` runs validation and records which errors already exist as normalised signatures. After the agent finishes, `filter_new_errors()` diffs the post-agent output -- only **new** errors introduced by the agent count as failures. Pre-existing errors are reported as inherited blockers and do not block the merge.

This eliminates false-positive validation cascades caused by environmental issues (e.g. missing `class_name` declarations, removed Godot 4 properties) that pre-date the agent's work.

#### What is NOT used anymore
- `_spawn_review_task()` / recovery task creation as the exhaustion path for bug/feature/refactor types (replaced by research feeder)
- Dep reparenting on exhaustion of those types (dependents stay on original task)
- `is_recovery_task` flag on new tasks (legacy only)

`_spawn_review_task()` itself is still live in three places: the continuity task for an exhausted cancel-type task that has live dependents (above), the deep-chain hard stop in `_spawn_validation_bug_task()` (see below), and the fallback in `_handle_task_failure()` for an `on_exhaust` value it does not know. Legacy `is_recovery_task` rows already in the DB are handled in `_handle_task_failure()`: an exhausted legacy recovery `bug` goes to a research feeder; any other legacy recovery type gets a terminal continuation (`_spawn_terminal_recovery_continuation`).

- `_get_next_task()` treats a dep as "met" if its status is `completed` in the tasks table, OR if it is entirely absent from the tasks table (escape hatch for manually deleted tasks). Failed and cancelled tasks block their dependents

### Continuation task dependency reparenting

When an agent hits the loop or context limit and spawns a continuation task, `_finish_agent()` parses `"Continuation task created: <id>"` from the agent log and reparents all downstream tasks that depended on the original task to depend on the continuation instead. This prevents the chain from fragmenting.

Lock conflicts also serialize via continuation nodes -- the second agent creates a continuation task pointing to the lock holder rather than running in parallel.

### Validation bug task reparenting

`_spawn_validation_bug_task()` (`swarm/validation.py`) similarly reparents all tasks that depended on the original completed task to depend on the new validation bug task (`bug-<original id>`). The original task is marked `completed` (not retried) so the chain is correctly: original → validation_bug → dependents. Lock-conflict continuations of the original are re-gated on the bug task too.

- Priority decays with nesting: 100 for a first-level bug, minus 5 per further `bug-` level, never below 70.
- A pending/in-progress bug in the same project with the same normalised error signatures suppresses a new one.
- Deep-chain hard stop: at 4 nested `bug-` levels or `cascade_count >= 6`, no bug task is created; the original is marked failed with its attempts exhausted and `_spawn_review_task()` creates a recovery task.
- When validation fails in the worktree but the main checkout validates clean, the error is treated as stale: the task is marked completed and no bug task is spawned.

**Important**: when updating an existing validation bug task, use `db.task_update()` (not `db.task_upsert()`) to avoid wiping dependencies that were set externally.

### Dependency violation checker

`orchestrator.check_dep_violations()` (defined in `swarm/agent_lifecycle.py`, re-exported by the orchestrator) is called by the monitor thread before `check_agent_status()`. It kills and resets to `pending` any agent whose task has unmet dependencies. A dependency is unmet when it is still in the tasks table and not `completed`; completed IDs are backfilled first so a task that has just finished is not mistaken for unmet. Checks two sources:
1. `_active_handles` -- in-memory handles for agents spawned in the current server session
2. `db.agent_get_active()` -- DB-tracked agents (survive server restarts as separate PIDs)

This catches the "two agents running the same chain" scenario that can arise after restarts or dep reparenting races.

### Worktree `.godot` cache seeding

Godot requires `.godot/global_script_class_cache.cfg` to resolve `class_name` types. This file is gitignored, so fresh worktrees don't have it -- causing validation runs to fail with "Could not find type X", spawning false-positive bug tasks.

Fix: `_create_worktree()` (`swarm/worktree.py`) and `_post_task_validation_in_worktree()` (`swarm/validation.py`) both copy `.godot/` from the main project path into the worktree if it exists and isn't already there. If there is still no `.godot/`, validation runs `godot --headless --import` once to build it.

### Binary assets: sync before edit

A file lock stops two agents editing a `.umap`/`.uasset` at the same time. It does not stop a worktree that branched before another task's edit merged from holding the old copy, and an edit of that copy is a binary conflict at merge. So `unreal_edit_assets` and `unreal_editor` call `sync_assets_with_main()` (`swarm/tools/unreal_assets.py`) right after taking the locks: when main's copy of a locked asset is newer than the one the branch started from, main is merged into the worktree first (the live editor is restarted to load it) and the result carries a `note` saying so. If the branch has changed that asset too, or the merge conflicts elsewhere, nothing is edited and the agent gets the steps (merge main, take the project's copy, re-run its generator script) -- the same recipe as the MERGE CONFLICT retry block. An agent's own merge in progress is left alone.

Known gap: locks are released when the agent exits, before its branch is validated and merged, so a second agent can still take the lock in that window and edit the pre-merge copy. That case is caught at merge time by the MERGE CONFLICT retry.

### Integrity diagnostics

`GET /api/dependencies/integrity` (`swarm/api_deps.py`, using the shared predicates in `swarm/integrity.py`) builds the report on request; the monitor thread does not run it. Optional `?project=` scopes it. It reports:
- Self-dependencies, dependencies missing from the tasks table, and cycle nodes among active tasks
- Orphaned agents: an active agent whose task is missing, or whose task names a different agent (`ownership_mismatch`)
- Stale or missing project heads, stale sprint plans, recursive recovery chains, and dead blockers (active tasks whose every unfinished dependency is failed, cancelled or missing, with the continuation that could replace each one when it exists)
- With `?include_history=true`, a sample of missing dependencies in historical tasks

Repair runs only with `?repair=true` (GET or POST): it reconciles stale file locks, drops missing and cancelled dependency edges, and points a pending dead-blocked task at the continuations it can use; a task with no continuation for any of its dependencies is cancelled. The dashboard shows it in the deps integrity panel (`dashboard_deps_integrity.js`).

Separately, the monitor runs a ghost-dependency sweep every 20 cycles (`_sweep_ghost_deps` in `swarm/api.py`), removing edges from unfinished tasks to IDs that are in neither the tasks table nor the completed-ID record.

## Meta-agents

Meta-agents are background agents that maintain and improve the swarm itself. They run on a schedule or are triggered by events, and are distinct from task agents (which work on game projects). Each run is an ordinary task on the `swarm-controller` project (types `gardener`, `librarian`, `cartographer`, `archaeologist`, `meta_scheduler`, `meta_auditor`), chained to that project's HEAD.

| Agent | Route module | What it does | Config keys |
|-------|-------------|--------------|-------------|
| **Gardener** | `api_gardener.py` | Surveys all active projects for cross-project failure patterns and creates targeted fix tasks; writes `data/swarm_knowledge.jsonl` and `data/GARDENER_REPORT.md`. Runs every `gardener_schedule` seconds (default 6 h) and when the swarm goes idle | `gardener_enabled`, `gardener_schedule`, `gardener_max_tasks_per_run`, `gardener_skip_projects` |
| **Librarian** | `api_librarian.py` | Groups recent failures by task type, finds instruction gaps in `prompts/*.yaml` and creates up to `librarian_max_prompt_tasks` refactor tasks describing prompt edits (or edits and commits them itself when `librarian_autonomous_edits` is on); writes `data/LIBRARIAN_REPORT.md`. Fires every `librarian_trigger_interval` completions (default 50) | `librarian_enabled`, `librarian_trigger_interval`, `librarian_max_prompt_tasks`, `librarian_autonomous_edits` |
| **Cartographer** | `api_cartographer.py` | Read-only survey of managed projects: writes `PROJECT_MAP.md` and `SWARM_SUMMARY.json` to the data directory, cross-referencing `data/swarm_knowledge.jsonl` | `cartographer_enabled`, `cartographer_interval_hours` (default 2) |
| **Archaeologist** | `api_archaeologist.py` | Diagnoses a stalled project (no completion in `archaeologist_stall_threshold_hours`, default 72; or every task failed/cancelled with an empty queue; or a recovery chain past 5 failed attempts), writes `ARCHAEOLOGY_REPORT.md` in the project and creates a recovery task DAG. Only checks when no agents are running | `archaeologist_enabled`, `archaeologist_stall_threshold_hours`, `archaeologist_max_concurrent` (default 2) |
| **Scheduler** | `api_scheduler.py` | Capacity manager: every `scheduler_interval_minutes` (default 15) reads agents, quota, tasks and metrics, and may adjust `max_active_agents`, pause/unpause projects or set `run_after` on expensive task types. Never kills agents or pauses every project. Logs to `data/SCHEDULER_LOG.md` | `scheduler_enabled`, `scheduler_interval_minutes`, `scheduler_off_peak_hours`, `scheduler_allow_pause`, `scheduler_allow_agent_ceiling_adjust` |
| **Meta-auditor** | `api_meta_auditor.py` | Surveys managed Godot projects for systemic issues (template drift in `state_server.gd`/`test_harness.gd`, missing StateServer registration, GUT without tests, structural anti-patterns), creates up to 20 fix tasks chained by project, writes `data/AUDIT_REPORT.md` | `meta_auditor_enabled`, `meta_auditor_interval_days` (default 7), `meta_auditor_max_tasks` |

`meta_mode_enabled` (global flag, `orchestrator.META_MODE_ENABLED`, toggled with `POST /api/meta-mode`) gates whether the orchestrator runs meta-agent checks: with it off, no meta-agent fires regardless of its own flag. All meta-agents are **off by default** -- enable individually in `config.json`.

## Closure system

`swarm/closure/` implements a formal verification layer for project milestones. It tracks whether a project has met its acceptance criteria before allowing new expansion work.

| Module | Purpose |
|--------|---------|
| `closure/specs.py` | Per-project closure spec (what "done" looks like) |
| `closure/proposals.py` | Heuristic closure-spec proposals for new and existing projects |
| `closure/runs.py` | Verification run state machine |
| `closure/regressions.py` | Regression tracking across runs |
| `closure/verification.py` | Runs validation checks against closure spec |
| `closure/status.py` | Computes `closure_status` for each project |
| `closure/repair_planning.py` | Creates repair tasks for failed checks |
| `closure/documents.py` | Renders and syncs the repo-local closure contract documents |
| `closure/project_seeds.py` | Representative closure seeds for rollout and manual application |
| `closure/escalation.py` | Bounded evidence bundle for a stalled project (`build_stalled_project_bundle`) |

**Statuses** (`derive_closure_status()` in `closure/status.py`): `green` (verification seen and boot, tests, smoke, critical flows and regression limit all pass), `yellow` (default: nothing failing yet, not all proven), `red` (boot, smoke or critical flows failing), `frozen` (red, and the spec has `feature_freeze_on_red` in `stabilize` or `ship` mode), `stalled` (`stall_count` at the spec's `stall_threshold` with open regressions).

**Scheduling effects** (task selection in `swarm/orchestrator.py`, not task creation):
- In a `frozen` or `stalled` project with open regressions, ready `feature`/`polish`/`refactor` tasks are passed over while any other ready task exists (`_is_expansion_blocked`). Tasks marked `is_recovery_task` or `is_closure_repair_task` are exempt. If every ready task is blocked, `_get_next_task()` still returns the top one, but `fill_slots()` does not spawn it when the project has no pending non-expansion task: it starts a closure verification run for the project instead, so QA/triage can clear the gate.
- In a `yellow`/`red`/`frozen`/`stalled` project with open regressions, repair tasks (`bug`, `triage`, closure repair) sort before other tasks and expansion tasks sort last.
- When `fill_slots()` spawns nothing, no agent is running and quota allows, managed unpaused projects that were never verified or are not yet `green` with zero regressions get a closure verification run in the background (`_run_idle_closure_verification_cycle` → `_start_closure_verification`).

`phase_gate` is a task type that pauses the graph: the scheduler never runs it, so everything behind it waits until an operator releases it with `POST /api/projects/<name>/phase-gates/<gate_id>/release` (which marks it completed). Gates are created by `POST /api/projects/<name>/append-phase` with `phase_gate: true`; `POST /api/tasks/<gate_id>/insert-before-gate` adds work in front of a pending gate. This is the mechanism used to enforce "fix all QA bugs before proceeding to next feature phase."

## Configuration

`config.json` (gitignored) -- all optional:

| Key | Default | Description |
|-----|---------|-------------|
| `workspace` | `~/workspace` | Root directory for projects |
| `managed_projects` | `[]` | Projects to assign work |
| `paused_projects` | `[]` | Projects to skip |
| `max_active_agents` | `3` | Concurrent agent limit |
| `max_lines` | `5000` | Refactor threshold |
| `file_extensions` | `[".gd"]` | Source extensions counted by project scans (file and line counts, refactor threshold) |
| `language` | `"GDScript"` | Language name put into the prompt context built by `swarm/agents.py` |
| `ignore_dirs` | `["addons", ".git", ".godot"]` | Directories skipped by project scans |
| `ignore_extensions` | media/binary list | File extensions skipped by project scans (images, audio, fonts, archives, `.import`, `.uid`) |
| `lock_project` | `false` | `true` = one agent/project |
| `max_agents_per_project` | `0` | Fair-share cap on concurrent agents per project (in-progress tasks); `0` = no cap. Running agents are never killed -- an over-cap project just gets no new spawns until it drops below |
| `max_agents_per_project_overrides` | `{}` | Per-project caps replacing `max_agents_per_project` for the named projects, e.g. `{"wide-game": 8, "tangled-game": 4}`: more agents for a wide task graph, fewer for one whose agents keep colliding on shared files. Same never-kill rule |
| `agent_timeout` | `7200` | Seconds before watchdog kills agent (safety net only; the loop limit is the primary governor) |
| `agent_timeout_by_type` | `{}` | Per-task-type watchdog seconds, e.g. `{"playthrough_bot": 10800}`. Task `metadata.agent_timeout` wins over it (`agent_lifecycle.effective_agent_timeout`) |
| `agent_timeout_assets` | `14400` | Watchdog seconds for long work (`art_pass`, `playthrough_bot`, or a description naming the headless editor or `unreal_edit_assets`); never lower than `agent_timeout` |
| `quota_limit_percent` | `90` | Stop spawning at this API usage % |
| `llm_provider` | `"minimax"` | Active provider |
| `llm_providers` | `{}` | Per-provider overrides (model, base_url, etc.) |
| `mcp_servers` | `{}` | MCP server definitions |
| `task_selection_strategy` | `"priority"` | Task picker: `priority`, `least_recently_worked`, `round_robin`, `refactor_first`, `dependency_aware`, `skill_match` (the last two sort as `priority`). `config.example.json` sets `"least_recently_worked"` |
| `auto_replan_projects` | `[]` | Projects that auto-spawn `project_plan` when task queue empties |
| `qa_max_cycles` | `3` | Max times a QA agent may requeue itself before stopping |
| `refile_research_threshold` | `2` | How many times a QA bug may come back after being completed before a research task runs first, asking whether it is fixable inside the project (`swarm/task_history.py`). `0` = off |
| `escalation_policy` | built-in table | Per-task-type `max_attempts` / `on_exhaust` / `research_max_attempts` overrides, merged over `_DEFAULT_ESCALATION_POLICY` in `swarm/agent_recovery.py` (see Escalation policy above) |
| `meta_investigation` | `true` | **EXPERIMENT** -- fires an out-of-band LLM investigator when the same error repeats 3+ times; injects a hint into the agent context. Set `false` to disable. |
| `meta_investigation_provider` | `""` | LLM provider used for investigation calls (defaults to the main provider; set to `"claude"` etc. to override) |
| `chat_provider` | `""` | Provider for the dashboard chat (unified chat, wizard); empty = `llm_provider`. Replies are capped at `project_chat_max_tokens` (default `16384`) |
| `thinking_task_types` | `[]` | Task types that get thinking enabled (e.g. `["bug", "qa"]`) |
| `thinking_task_budget` | `10000` | Thinking budget tokens for task types listed in `thinking_task_types` |
| `thinking_enabled` / `thinking_budget` | `false` / `0` | Global thinking budget for the active provider, written by `POST /api/thinking` and re-applied at startup |
| `vision_provider` | `"minimax-mcp"` | Vision model backend for QA agents |
| `vision_provider_fast` | `""` | Vision backend for `model_tier="fast"` calls; empty = use `vision_provider` |
| `vision_providers` | `{}` | Per-vision-provider config overrides |
| `rag` | `{}` | RAG config (`enabled`, `index_path`, `backend`, `top_k`) -- see RAG section below |
| `completion_webhook_url` | `""` | URL to POST when an agent completes |
| `fallback_providers` | `[]` | Provider names to try if primary fails |
| `godot_path` | `""` | Absolute path to Godot binary; inherited by agents as `GODOT_PATH` |
| `xogot_path` / `xogot_projects` | `""` / `[]` | Projects listed in `xogot_projects` use the Xogot binary at `xogot_path` instead of Godot. Toggle per project via `POST /api/xogot-projects/<name>` |
| `blender_path` | `""` | Blender binary given to agents as `BLENDER_PATH` (else `$BLENDER_PATH`, else `blender` on `PATH`) |
| `unreal_engine_path` | `""` | Unreal engine root (e.g. `/Users/Shared/Epic Games/UE_5.8`); default = launcher install matching the `.uproject` EngineAssociation. See `swarm/unreal.py` |
| `unreal_xcode_path` | `""` | Xcode.app used for Unreal builds (exported as `DEVELOPER_DIR`); UE 5.8 rejects Xcode 26.4, so point this at e.g. `/Applications/Xcode-26.1.1.app` |
| `unreal_build_timeout` | `1800` | Seconds per Unreal editor-target build (also the max wait for a build slot) |
| `unreal_max_builds` | `1` | Concurrent local Unreal builds (machine-wide flock slots). Agents themselves are not capped -- only builds queue |
| `unreal_build_jobs` | `0` | UBT `-MaxParallelActions` per build; 0 = UBT decides. Lower to fit more concurrent builds in RAM |
| `unreal_max_editors` | `2` | Concurrent live editors for agents (`unreal_editor` tool, `swarm/tools/unreal_editor.py`): each agent that calls it gets its own headless editor (~3 GB) running Unreal MCP (`-EnablePlugins=ModelContextProtocol,AllToolsets`, port 18100-18115, allowed outbound in sandbox/agent.sb) as its sandboxed child, with a local editor build first when the Mac binaries are stale. Only allowlisted toolsets; edits need declared, locked assets; run_command/run_python cannot address the server; the controller kills a leftover editor at agent finish |
| `unreal_editor_idle_seconds` | `600` | An agent's live editor stops after this long without a call (none in flight, no automation tests running), freeing its slot; the next call starts a fresh one and tells the agent unsaved state was discarded |
| `unreal_crash_reporter_reap_minutes` | `10` | The monitor kills an Unreal CrashReportClient left by a crashed run of a swarm project once it is this many minutes old (`swarm/unreal.py::reap_crash_reporters`). Swarm-launched games already suppress the dialog; an agent that starts the editor itself without `-unattended` still gets one that would otherwise sit on screen for hours. Only clients whose crash folder names a managed project's `.uproject` are touched; the crash report stays on disk. `0` = off |
| `unreal_build_host` | `""` | SSH target of a remote Linux build worker (`swarm/unreal_remote.py`); falls back to local builds when unreachable |
| `unreal_remote_workspace` | `"swarm-builds"` | Build root on the worker, relative to the remote home |
| `unreal_remote_engine_path` | `"UnrealEngine/UE_5.8"` | Engine root on the worker, relative to the remote home |
| `unreal_remote_max_builds` | `2` | Concurrent builds on the remote worker |
| `unreal_remote_qa` | `true` | When `unreal_build_host` is set, QA agents' `launch_game`/`harness_launch_game` run Unreal games on the worker's GPU (off-screen) via the controller (`POST /api/projects/<own>/qa-game`; agents cannot ssh) with the StateServer/TestHarness ports tunnelled to 127.0.0.1. Falls back to a local game if the worker is unreachable. Bots started from `run_command` run locally unless given `--no-launch --port` of a tool-launched game Agents read a game's warnings/errors with the `game_log()` tool (`swarm/game_log.py`): their own last game, else the project's last remote QA game (`qa-game` action `log`, fetched over ssh by the controller) |
| `minimax_base_url` | -- | **Not read by the code.** Set the MiniMax endpoint with `llm_providers.minimax.base_url` |
| `disable_remote_repo` | `false` | Set `true` to skip remote repo creation in the wizard. Creation also needs `gitea_host`, `gitea_user`, `gitea_pass` and `gitea_org` (default `"example-org"`); without them it is skipped. `config.example.json` sets `true` |
| `login_required` | `false` | Set `true` to enable session auth; the server then binds to `127.0.0.1` instead of `0.0.0.0`. Credentials: `login_username`, `login_password_hash`, `login_salt` (see Security below) |
| `agent_api_enforcement` | `"header"` | Agent-token scope enforcement mode (`swarm/api_authz.py`). `"header"`: requests carrying a per-spawn `X-Swarm-Agent-Token` are scoped to the agent's own project; requests without one (dashboard/CLI) behave exactly as before. `"strict"`: every mutating request (non-GET) must carry a valid agent token or an operator credential (`X-Swarm-Operator-Token` == `operator_token`, or a login session) -- otherwise 401. |
| `operator_token` | `""` | Shared secret operators send as `X-Swarm-Operator-Token` in `strict` mode. `tools/swarm-code.py` and `swarm_mcp_server.py` read it from `SWARM_OPERATOR_TOKEN`; the dashboard reads `localStorage.swarm_operator_token`. Never forwarded to agents. |
| `adaptive_flat` | `true` | Route each LLM call to fast/strong provider based on tool type (read-only → fast, write/commit → strong). Toggle live via `POST /api/adaptive-flat`. Set `false` to revert to phase-based pipelines. |
| `loop_model_routing` | `{}` | Providers for adaptive-flat routing: `fast_provider`, `strong_provider` (top-level `fast_provider` / `strong_provider` also work). Merged with `project_pipelines.<p>._loop_model_routing` and task `metadata.loop_model_routing` (task wins) |
| `model_policy` | `{}` | Strategic routing policy table: `task_type × phase × complexity → tier` (`fast`\|`strong`\|`either`) + whether intra-phase adaptive tool-lookahead is enabled. Opt-in per project via `model_policy.projects.<project>`; falls back to legacy `_work_provider`-style keys, then to a built-in default table that reproduces pre-graduation behavior exactly. See `swarm/model_policy.py`. |
| `model_policy_enabled` | `true` | Master rollback switch for the `model_policy` layer. Toggle live via `POST /api/model-policy`. Set `false` to collapse every routing decision to the legacy-fallback path, without touching `model_routing.py`. |
| `project_quota_caps` | `{}` | Opt-in per-project RPM/quota budget: `{"<project>": {"max_strong_loops_per_day": N}}`. Soft enforcement only — downgrades ambiguous ("either"-tier) routing decisions to fast once a project exceeds its budget; never downgrades an explicit `strong` ceiling (e.g. `complexity="complex"`) and never overrides the `STRONG_TOOLS` tool-lookahead safety net (a write/commit call always forces strong). Usage tracked in the `project_tier_usage` DB table, surfaced via `GET /api/analytics/cost`'s `tier_usage_by_project_7d`. |
| `auto_scale` | `false` | Dynamically adjust concurrency based on 429 rate-limit responses; `max_active_agents` becomes the ceiling |
| `auto_scale_floor` | `1` | Concurrency that auto-scale starts from after a restart; it never goes below this |
| `spawn_per_cycle` | `3` | Max agents to spawn per monitor fill cycle (`config.example.json` sets `1`) |
| `auto_mode_enabled` | `false` | Auto-mode state, written by `POST /api/auto-mode` and restored at startup |
| `event_bus_enabled` | `true` | Event bus for agent finish wake-ups (`swarm/events.py`). Toggle live via `POST /api/event-bus`; env `SWARM_EVENT_BUS=0` also turns it off |
| `infra_freeze_threshold` | `5` | Consecutive infrastructure failures (which cost no attempt) before the monitor charges the task one real attempt |
| `use_worktrees` | `true` | Run validation in git worktrees (isolated from main) |
| `allow_self_modification` | `false` | Allow agents to edit swarm-controller's own code |
| `fetch_url_allowed_hosts` | built-in doc list | Hosts agents may `fetch_url` (besides URLs from their own search results); replaces `DEFAULT_FETCH_ALLOWED_HOSTS` in `swarm/tools/core.py` |
| `sandbox_agents` | `false` | macOS only. Wrap each agent subprocess in the `sandbox/agent.sb` seatbelt profile (`swarm/sandbox.py`). Kernel-enforced Layer 2 backstop to the in-process guards: denies reads/writes of `~/.ssh`, `~/.aws`, `~/.config/gh` and the keychain, denies writes outside the agent's OWN project, its worktree and its project's `_remotes/<project>.git` (plus data/tmp/caches) -- sibling projects and other agents' worktrees are read-only -- and denies outbound ports 80/443 so agents reach models only through the local proxies. Pushes to GitHub go through the controller (see `push_after_merge`). Never fails a spawn -- if unsupported it logs and runs with Layer 1 guards only. |
| `asset_library_paths` | `[]` | Read-only asset folders agents may copy FROM (art passes). Agents can read them and use them as `cp` sources; they are never a write, `mv` or `rm` target. Home or filesystem root entries are ignored. Shown in the art_pass prompt. |
| `push_after_merge` | `true` | After an agent's worktree branch merges, the controller pushes the project's current branch to `origin` with the operator's credentials (`swarm/git_push.py`). Sandboxed agents cannot reach GitHub themselves; agent `git_push` from a worktree defers to this, and outside a worktree calls `POST /api/projects/<own>/push`. Never forces. Reconciliation stays with agents: `git_sync` / `git_fetch` (and typed `git pull/fetch/push` in run_command) fetch through `POST /api/projects/<own>/fetch` and merge locally; a push rejected because origin moved spawns one `sync-origin-*` bug task (priority 90) for an agent to merge, resolve and commit. |
| `containment_breaker_enabled` | `false` | **Opt-in debugging aid** (the guards always run regardless). Containment breaker (`swarm/containment_breaker.py`, checked by the monitor every 30s). When guard-blocked calls across all agents (from `agent_signals.blocked_calls`) reach the threshold inside the window, auto-mode is suspended and each offending task is put on `containment_hold` + `needs_human_review`. Held tasks are never scheduled or manually spawned, and agent tokens cannot change the hold metadata. Unlike quota suspension it never lifts itself: release each task with `POST /api/tasks/<id>/containment-release` (operator-only), then re-enable auto-mode, which records `containment_ack_at` so already-seen rows do not re-trip it. |
| `containment_spike_threshold` | `10` | Blocked calls (summed across agents) that trip the containment breaker |
| `containment_spike_window_minutes` | `60` | Look-back window for the containment breaker |
| `local_fallback_on_quota` | `false` | Fall back to a local LLM when quota is exhausted |
| `quota_router_cutover` | `false` | At `quota_limit_percent`, keep agents running and spawning instead of suspending auto-mode and SIGSTOPping them: shrimp-router's MiniMax poller (`quota.cutover_percent`, default 90) skips every MiniMax backend until the window resets and serves each phase from its fallbacks. Once every fallback (OpenCode Go, Mistral; `swarm/provider_usage.py`) is also used up, the swarm suspends and freezes as before. Meta agents still pause |
| `human_review_flag_enabled` | `false` | Surface tasks flagged by agents for human review |
| `playthrough_auto_enabled` | `false` | Auto-spawn (and re-run) a per-project `playthrough_bot` task once QA shows the game is ready (`agent_auto_tasks.auto_spawn_playthrough_task`) |
| `integration_every` | `3` | Feature/polish completions on a game project between auto-spawned integration tasks |
| `pipelines` | `{}` | Global phase list per task type, e.g. `{"feature": ["diagnose", "work"]}`; used only when adaptive-flat is off for the task |
| `project_pipelines` | `{}` | Per-project overrides: `{project: {"<task_type>" or "*": [phases], "_flat_provider", "_work_provider", "_pipeline_mode", "_phase_loop_limits", "_loop_model_routing", "_experiment": {...}}}`. Task metadata wins over the project entry, which wins over `pipelines` |
| `work_provider` / `plan_provider` / `scout_provider` / `synthesize_provider` / `compaction_provider` | `""` | Provider for that phase (or for compaction); empty = the active provider. `scout_loops` (`{task_type: N}`) caps scout loops when `scout_provider` is set |
| `phase_loop_limits_by_type` | `{}` | Per-task-type phase loop limits, e.g. `{"art_pass": {"work": 300}}`. Default: art_pass work=300, refactor work=200, everything else=150. |
| `meta_mode_enabled` | `false` | Master gate for all meta-agent scheduling |
| `gardener_enabled` | `false` | Enable Gardener meta-agent (project survey + task pruning) |
| `gardener_schedule` | `21600` | Seconds between Gardener runs |
| `gardener_max_tasks_per_run` | `10` | Max tasks Gardener may create per run |
| `gardener_skip_projects` | `[]` | Projects Gardener should not touch |
| `librarian_enabled` | `false` | Enable Librarian meta-agent (prompt YAML auditing) |
| `librarian_trigger_interval` | `50` | Completions between Librarian runs |
| `librarian_max_prompt_tasks` | `3` | Max prompt-edit tasks Librarian may create |
| `librarian_autonomous_edits` | `false` | Allow Librarian to edit prompts without human review |
| `cartographer_enabled` | `false` | Enable Cartographer meta-agent (project knowledge mapping) |
| `cartographer_interval_hours` | `2` | Hours between Cartographer runs |
| `archaeologist_enabled` | `false` | Enable Archaeologist meta-agent (stall detection) |
| `archaeologist_stall_threshold_hours` | `72` | Hours of inactivity before Archaeologist fires |
| `archaeologist_max_concurrent` | `2` | Max concurrent Archaeologist tasks |
| `scheduler_enabled` | `false` | Enable Scheduler meta-agent (time-based task creation) |
| `scheduler_interval_minutes` | `15` | Minutes between Scheduler runs |
| `scheduler_allow_pause` / `scheduler_allow_agent_ceiling_adjust` | `true` / `true` | What the Scheduler agent is told it may do (pause projects, change the agent ceiling) |
| `scheduler_off_peak_hours` | `[0, 6]` | Off-peak hour window given to the Scheduler agent |
| `meta_auditor_enabled` | `false` | Enable the Meta-auditor (cross-project audit) |
| `meta_auditor_interval_days` | `7` | Days between Meta-auditor runs (minimum 1) |
| `meta_auditor_max_tasks` | `20` | Max tasks the Meta-auditor may create per run |
| `log_retention_days` | `0` | Days to keep agent log files; 0 = disabled (no rotation) |
| `log_rotation_action` | `"delete"` | What to do with old logs: `"delete"` or `"compress"` (gzip to `data/archives/YYYY-MM/`) |
| `log_extract_signals` | `false` | Extract analytics signals from each agent log at finish time into `agent_signals` DB table |

## Security / Authentication

Authentication is **off by default** -- the API is open to anyone on the network. To enable it, add `"login_required": true` to `config.json`. Default credentials are then `admin` / `admin`.

To set a strong password before enabling:

```bash
python - <<'PY'
from swarm.login import hash_password_for_storage
pw, salt = hash_password_for_storage(input("Password: "))
print(f'"login_password_hash": "{pw}",\n"login_salt": "{salt}"')
PY
```

Add the printed values plus `"login_username": "admin"` and `"login_required": true` to `config.json`.

### Agent API tokens (scope enforcement)

Agent subprocesses reach the API on `:5001` from the same host, so network origin cannot tell them apart from the dashboard. Instead every agent is given a **per-spawn token**:

- `agent_lifecycle.spawn_agent()` mints `secrets.token_urlsafe(32)`, stores it in the `agent_tokens` table (survives controller restarts) and passes it as env `SWARM_AGENT_TOKEN` (an explicit `extra` in `build_agent_env`; never inherited).
- The token is revoked the moment the agent leaves `active` (`claim_finish()` and any `db.agent_update_status()` to a non-active status).
- The tool layer always sends it: `swarm/tools/core.py::_api_request`, every raw `urllib` caller (`tools/tasks.py`, `agent_runtime.py`, `agent_loop_helpers.py`, `runtime_helpers.py`, `qa_tools.py`, `tools/scenario_qa.py`) and a global `urllib` opener installed in `agent_runtime.main()` (`swarm/agent_token.py`).
- `run_command` shell children never see the token (`shell.run()` strips it) and `shell_guard` blocks `curl`/`wget` to `:5001` with any non-GET method.

**Controller notice (a nudge, not a guard).** An agent that imports controller code (`import swarm...`, other than `swarm.tools.playthrough_kit`), names its database or tokens, or names a path inside the controller checkout (resolved, `~`/`$HOME` or `SWARM_CONTROLLER_PATH` spelling; `templates/`, `tools/`, `data/` and the playthrough kit are exempt because prompts hand them out) in `run_command` / `run_python` is not refused: the call runs, and the result carries a `note` saying that this is the system guiding its work, that poking it can break its own and other agents' runs, that a real controller bug goes to `report_controller_issue(summary, details)` and that a task that cannot be finished ends with `report_blocked` (`swarm/tools/controller_notice.py`). The first note of a run is the full one; later ones are a two-sentence reminder with a count. Reports are appended to `data/controller_issues.jsonl` (3 per task; `swarm/controller_issues.py`) and read with `GET /api/controller-issues?project=&kind=&limit=`. Nothing is logged as `[GUARD]`. Agents working on the controller project itself get no notice.

**Blocked exit (`report_blocked`).** A third ending beside completed and failed, for a task the agent cannot finish from where it is (a tool, service, file or credential it does not have): `report_blocked(done, not_done, why)` (`swarm/tools/blocked.py`, every task type) posts to `POST /api/projects/<own>/blocked`, and an accepted report ends the run (work phase and legacy loop; exit 0). `swarm/blocked.py` puts the report under `metadata.blocked_report`; `_finish_agent` sees the hold filed by the finishing agent and, whatever the log says, merges nothing, keeps the worktree, marks the agent row `blocked` and returns the task to `pending` with no attempt spent -- no retry, research feeder or continuation, and dependents keep waiting. The scheduler, `/api/spawn` and `spawn_agent` pass over a held task. Operator: `GET /api/blocked-tasks?project=` to read reports, `POST /api/tasks/<id>/unblock {"reply"}` to release (MCP: `swarm_blocked_tasks`, `swarm_unblock_task`). The run after a release reuses the worktree and opens with the report and the reply (`blocked.prompt_block`). Agent tokens cannot clear the hold (PATCH that drops `blocked_report` is 403) or call `/unblock`. Reports and releases also land in the inbox as `kind` `blocked` / `unblocked`. Added after the 2026-11-16 trial, where an agent given a task naming a tool that does not exist built a stand-in and was marked completed.

`swarm/api_authz.py` (`before_request` in `create_app`) classifies each request. With a valid agent token (project *P*, agent *A*):

| Allowed | Denied (403 `agent token not permitted for <METHOD> <path>`) |
|---------|------|
| GET on `/api/tasks*`, `/api/task-lookup/*`, `/api/task-history`, `/api/dependencies*`, `/api/broadcast*`, `/api/knowledge*`, `/api/learnings*`, `/api/history`, `/api/health`, `/api/ping`, `/api/quota`, `/api/config` (secrets scrubbed), `/api/projects` (list), `/api/projects/P/...`, `/api/plans/P`, `/api/agents`, `/api/agents/active`, `/api/agents/A/...`, `/api/agent/A/...`, `/api/authz` | GET `/api/projects/<other>/...`, `/api/plans/<other>`, `/api/agents/<other>/...`, `/api/providers`, everything else |
| `POST /api/tasks` (body.project == P), `POST /api/tasks/batch` (all items in P), `POST /api/tasks/batch-status` (all ids in P), `PATCH/PUT /api/tasks/<id>` (task in P, deps in P, no project move, containment and `blocked_report` metadata unchanged), `PUT/POST /api/tasks/<id>/dependencies` (deps in P), `DELETE /api/tasks/<id>/dependencies/<dep>`, `POST /api/tasks/<id>/reset`, `/insert-after`, `/insert-before-gate`, `POST /api/dependencies/bulk` (all ops in P) | `DELETE /api/tasks/<id>`, `POST /api/tasks/import`, `/api/tasks/<id>/containment-release`, any task mutation touching another project |
| `POST /api/tools/web_search`, `POST /api/tools/fetch_url` (controller-side fetch: doc allowlist + this agent's own search-result URLs), `POST /api/broadcast/P`, `POST /api/projects/P/lock|unlock|lock-conflict-handoff|notes|push|fetch|qa-game|build|controller-issue|blocked` (`lock`/`unlock`/`lock-conflict-handoff` are the file-lock endpoints the runtime needs; `push`/`fetch` the controller-side git; `qa-game`/`build` the remote Unreal worker; `controller-issue` is the `report_controller_issue` tool, `blocked` the `report_blocked` tool), `POST /api/agents/A/*`, `/api/kill/A` | `/api/managed-projects`, `/api/provider*`, `/api/max-agents`, `/api/auto-mode`, `/api/auto-scale`, `/api/quota-limit`, `/api/qa-max-cycles`, `/api/strategy`, `/api/thinking`, `/api/mcp-servers`, `/api/adaptive-flat`, `/api/model-policy`, `/api/event-bus`, `/api/auto-replan*`, `/api/spawn*`, `/api/projects/*/spawn|restart|repair|replan|...`, `/api/agents/<other>/kill`, `/api/kill/<other>`, `/api/wizard/*`, `/api/create-project*`, gardener/librarian/cartographer/archaeologist/scheduler/meta-auditor/meta-mode, `/api/blocked-tasks`, `/api/tasks/<id>/unblock`, `/api/unified-chat*`, `/api/chat`, `/api/project-chat`, `/api/log-rotation*`, `POST /api/dependencies/integrity`, `POST /api/config` |

An unknown or revoked token is always 403. Requests without a token are operator requests: unchanged in `header` mode; in `strict` mode mutations need `X-Swarm-Operator-Token` (or a login session) or get 401 (`/api/login`, `/api/logout`, `/api/session`, `POST /api/telemetry` stay open).

## LLM Providers

Built-in providers in `swarm/provider_utils.py`:

| Name | Format | Env var | Model | `max_tokens` |
|------|--------|---------|-------|--------------|
| `minimax` | `anthropic` (Bearer) | `MINIMAX_API_KEY` | MiniMax-M3.1-Flash (`context_window` 200000, `thinking_budget` 0) | 32768 |
| `claude` | `anthropic_native` (x-api-key) | `ANTHROPIC_API_KEY` | claude-sonnet-4-6 | 8096 |
| `openrouter` | `openai` | `OPENROUTER_API_KEY` | anthropic/claude-3.5-sonnet | 8096 |
| `kimi` | `anthropic` (Bearer) | `KIMI_API_KEY` | k2p5 | 32768 |
| `local` | `openai` | none | `your-local-model` placeholder at `http://localhost:10098/v1`; replace with your own server | 32768 |

A provider without `context_window` is treated as 120000 tokens when the compaction threshold is computed (`swarm/runtime_config.py::_get_provider_runtime_limits`).

`format` values:
- `anthropic` -- `Authorization: Bearer`, `/messages` endpoint, Anthropic body
- `anthropic_native` -- `x-api-key` + `anthropic-version: 2023-06-01`, `/messages` endpoint
- `openai` -- `Authorization: Bearer`, `/chat/completions`, OpenAI body

Custom providers can be registered at runtime via `POST /api/provider`.

## Task Model

```python
@dataclass
class Task:                  # swarm/tasks.py
    id: str
    project: str
    type: str                # see the type list below
    description: str
    priority: int = 50       # 100=critical/refactor, 80=bug, 75=qa, 50=feature/polish
    status: str = "pending"  # pending | in_progress | completed | failed | cancelled
    created: str             # ISO timestamp
    started: str | None      # set when the task goes in_progress
    completed: str | None    # set when it ends (completed, failed or cancelled)
    agent_id: str | None     # agent running it, or the last one that did
    dependencies: list       # task IDs that must complete first (or be absent from DB)
    metadata: dict           # last_failure, failure_attempt, diff_stat, is_recovery_task, qa_cycle, blocked_report (held until an operator releases it), refiled_from / possible_refile_of / refile_count, closing_summary, operator_hints, research_context, worktree_path, etc.
    acceptance_test: dict | None  # {"lang": "gdscript"|"python", "code": "..."}
    attempts: int = 0        # incremented on each failure
    max_attempts: int = 3    # what happens at the cap is set by the escalation policy for the type
    run_after: str | None    # optional ISO datetime; task skipped until this time
    plan_id: str | None      # the sprint plan (plans table) that created it
```

Task types the code handles:

| Group | Types |
|-------|-------|
| Code work (merged from a worktree, retried, research feeder on exhaustion) | `feature`, `bug`, `refactor`, `polish`, `art_pass`, `playthrough_bot`, `integration` (no prompt of its own; runs with the feature prompt) |
| QA (stay `failed` on exhaustion) | `qa`, `harness_qa`, `hybrid_qa`, `scenario_qa` |
| Read-only / planning | `research`, `plan`, `python_plan`, `project_plan`, `audit`, `audit_learnings`, `triage` |
| Meta-agents (`orchestrator._META_TASK_TYPES`, plus `pruner`) | `gardener`, `librarian`, `meta_auditor`, `cartographer`, `archaeologist`, `meta_scheduler`, `pruner` |
| Graph control | `phase_gate` -- never given an agent; completed by `POST /api/projects/<name>/phase-gates/<id>/release` |
| Legacy | `manager`, `project_create` (queued by `POST /api/create-project`); their prompt files are gone and the wrapper bakes an empty prompt |

Any other type string is accepted and runs with the feature prompt.

On failure: if `attempts < max_attempts`, task resets to `pending` with `metadata.last_failure` set. On exhausted attempts the type's escalation policy applies (research feeder for code work, stay `failed` for the rest; see "Escalation and self-healing"). Dependents are not reparented.

## Data Files

| Path | Description |
|------|-------------|
| `data/swarm.db` | Primary SQLite DB (tasks, projects, agents tables) |
| `data/agent-history.jsonl` | Archived agents (pruned from DB after completion) |
| `data/task-history.jsonl` | Legacy export of completed/failed tasks. No longer written (`prune_history` keeps finished tasks in the tasks table, the canonical record); still read as a fallback for pre-migration data (project repair, dependency/history endpoints) |
| `data/agent_<id>.log` | Per-agent stdout/stderr |
| `data/agent_<id>.py` | Generated wrapper script (deleted on completion) |
| `data/agent_<id>.exit` | Exit code written by the agent runtime; read and deleted at finish (preferred over the process exit code) |
| `data/controller_issues.jsonl` | What agents tell the operator, append-only: suspected controller bugs (`report_controller_issue`, `kind` `controller`), blocked reports (`report_blocked`, `kind` `blocked`) and their releases (`unblocked`) |
| `data/agent_<task_id>_tokens.json` | Transient token counts written by agent, read by orchestrator on finish |
| `data/playthrough_progress.jsonl` | Best playthrough-bot run per agent, per bot chain (balance check ledger, `swarm/balance_check.py`) |
| `data/unreal_timings.jsonl` | Where Unreal tasks spend time (`swarm/unreal_timing.py`; read by `GET /api/unreal-timings`) |
| `data/chat_sessions/<scope>/<id>.jsonl` | Unified chat sessions (`_global` or a project name), 7-day TTL |
| `data/SWARM_KNOWLEDGE.md`, `data/project_knowledge/<project>.md`, `data/gardener_patterns.md` | Unified chat memory: swarm-level and project-level (chat-written) and the Gardener's patterns view |
| `data/swarm_knowledge.jsonl` | Gardener pattern store (`swarm/gardener_knowledge.py`) |
| `data/GARDENER_REPORT.md`, `LIBRARIAN_REPORT.md`, `AUDIT_REPORT.md`, `SCHEDULER_LOG.md`, `PROJECT_MAP.md`, `SWARM_SUMMARY.json` | Meta-agent outputs |

SQLite schema evolution: `swarm/db.py:_evolve_schema()` adds new columns to existing DBs via `ALTER TABLE` on startup -- safe to run on any DB version.

## Prompt Types

Prompt YAML files live in `prompts/`. `swarm_runner.generate_task_script()` renders them (`_load_prompt`, Jinja with `<< >>` / `<% %>` delimiters) and bakes them into the agent's wrapper script; `agent_runtime.main()` then picks one by task type and project kind (`swarm/project_kind.py`). A plugin registered for the task type (`swarm/plugins.py`) replaces the built-in prompt. `swarm/prompts.py` and `prompts/__init__.py` (`PromptLoader`, used by the older `AgentSpawner` class) are not on the agent path.

| File | Task type | Notes |
|------|-----------|-------|
| `feature.yaml` | `feature` | Godot feature work; also used for `integration`, for a Godot `refactor` in the flat loop, and for any type without a prompt |
| `bug.yaml` | `bug` | Godot bug fix |
| `refactor.yaml` | `refactor` | Code quality / size reduction. Read only as the work-phase profile (see below) |
| `polish.yaml` | `polish` | UX/visual polish (all project kinds except Python) |
| `qa.yaml` | `qa` | Vision-capable QA agent |
| `harness_qa.yaml` | `harness_qa` | Deterministic checkpoint QA |
| `hybrid_qa.yaml` | `hybrid_qa` | Hybrid vision QA mode |
| `scenario_qa.yaml` | `scenario_qa` | Scenario-driven QA |
| `art_pass.yaml` | `art_pass` | Asset integration + visual improvement |
| `playthrough_bot.yaml` | `playthrough_bot` | Builds a deterministic, zero-LLM-in-loop completion bot for this project on top of `swarm/tools/playthrough_kit.py` |
| `audit.yaml` | `audit` | Project code audit |
| `audit_learnings.yaml` | `audit_learnings` | Audit learning accumulation |
| `research.yaml` | `research` | Read-only research / analysis |
| `triage.yaml` | `triage` | Issue triage |
| `plan.yaml` | `plan` | Universal read-only planner (write-blocked); used for `plan` on every project kind |
| `project_plan.yaml` | `project_plan` | Game sprint planner |
| `gardener.yaml` | `gardener` | Meta-agent |
| `librarian.yaml` | `librarian` | Meta-agent |
| `auditor.yaml` | `meta_auditor` | Meta-agent |
| `cartographer.yaml` | `cartographer` | Meta-agent |
| `archaeologist.yaml` | `archaeologist` | Meta-agent |
| `scheduler.yaml` | `meta_scheduler` | Meta-agent |
| `pruner.yaml` | `pruner` | Judges pending/failed bug tasks; the wrapper pre-loads each with git evidence |
| `python/feature.yaml` | `feature` (Python) | Python feature work; also every Python task type not listed below (polish, qa, ...) |
| `python/bug.yaml` | `bug` (Python) | Python bug fix |
| `python/refactor.yaml` | `refactor` (Python) | Python refactoring |
| `python/plan.yaml` | `python_plan` | Python read-only planner (a `plan` task on a Python project uses `plan.yaml`) |
| `typescript/feature.yaml` `bug.yaml` `refactor.yaml` | `feature` / `bug` / `refactor` (TypeScript) | `package.json` + `tsconfig.json` projects |
| `unreal/feature.yaml` `bug.yaml` `refactor.yaml` `art_pass.yaml` | `feature` / `bug` / `refactor` / `art_pass` (Unreal) | `.uproject` projects |

The phase pipeline's work phase (`swarm/phases/work.py::_load_work_profile`) also reads `prompts/<type>.yaml` as a "work profile" for `feature`, `bug`, `polish`, `refactor` and `art_pass`. On Unreal projects it reads `prompts/unreal/<type>.yaml` and has no Godot fallback; the lookup does not distinguish other project kinds.

`prompts/common/` contains shared fragments included across multiple prompts (acceptance criteria, tool lists, scratchpad, etc.). `prompts/python/knowledge-python.md` is not loaded by any code.

`plan` task type: write tools are hard-blocked; creating tasks via the API IS the deliverable.

## API Endpoints

Routes are registered by `swarm/api.py` and the `swarm/api_*.py` modules. "Operator only" means an agent token gets 403 (see the allow/deny table under Agent API tokens). The dashboard pages and scripts are served from `/`, `/dashboard` and `/dashboard*.js|css`.

### Core
- `GET /api/projects` `/api/tasks` `/api/agents`
- `GET /api/health` -- `status`, `monitor_alive`, `monitor_lag_seconds`, `active_agents`/`max_agents`, `uptime_seconds`, `prompt_warnings`, `running_commit`/`repo_commit`/`code_stale`, frozen-handle counts, shrimp-router check
- `GET /api/ping`
- `POST /api/spawn` -- spawn one agent: `{task_id}` runs that task; `{project, type?, description?, priority?}` runs the project's best ready task, or creates one when none is ready. Refused (403) while auto-mode is off unless `force: true`; 507 over the quota limit; 429 at the agent cap (unless `force`)
- `POST /api/spawn-batch` -- fill all slots (checks quota first)
- `GET /api/auto-mode` -- returns `{enabled, suspended_for_quota, suspended_for_containment, containment_trip}`
- `POST /api/auto-mode {"enabled": true}` -- enable auto-mode (clears any suspension; also acknowledges a containment trip)
- `POST /api/auto-mode {"enabled": false}` -- disable auto-mode (manual off; quota watcher won't auto-resume)
- `POST /api/auto-mode {"enabled": true, "suspend": true}` -- manually engage quota suspension (auto-mode stays enabled but paused; watcher lifts it automatically when quota drops below threshold)
- `GET /api/quota` -- MiniMax coding-plan quota, passed through from MiniMax; `GET /api/provider-usage` -- subscription usage (percent used) for MiniMax, OpenCode Go and Mistral
- `GET /api/history?since=2h&limit=` -- archived agents from `data/agent-history.jsonl`; `POST /api/history/prune?hours=24` drops older entries
- `GET /api/controller-issues?project=&kind=&limit=50` -- the operator inbox: suspected controller bugs agents reported with `report_controller_issue` (`kind=controller`), blocked reports (`blocked`) and releases (`unblocked`) (operator only)
- `GET /api/blocked-tasks?project=` -- tasks held by a `report_blocked` report, each with the report (operator only)
- `POST /api/tasks/<id>/unblock {"reply": "..."}` -- release a blocked task; the reply opens the next run's prompt (operator only; 409 when the task is not blocked)
- `GET /api/unreal-timings?project=&hours=24` -- where Unreal tasks spend time: per-step totals/median/p90 (`slot_wait`, `sync`, `compile`, `editor_script`, `editor_start`, `editor_call`, `game_ready`, each `local`/`remote`) and the costliest tasks. Source: `data/unreal_timings.jsonl`, written by the controller and agents (`swarm/unreal_timing.py`)
- `GET /api/authz` -- the enforcement mode, whether an operator token is configured, and who the caller is (`principal`)
- `POST /api/login` `/api/logout`, `GET /api/session` -- session auth (`login_required`)

### Projects
- `GET /api/projects` -- list; `POST /api/projects {name, profile?, closure_spec?}` -- register a project
- `GET/PUT/DELETE /api/projects/<name>` -- read, update, or remove from the registry together with all its tasks
- `GET /api/projects/<name>/health` -- `health_score`, completed/failed counts, avg and max file lines, last commit age
- `POST /api/projects/<name>/repair` -- reset failed/orphaned tasks, resurrect missing dep tasks
- `POST /api/projects/<name>/restart` -- reset ALL tasks to pending, attempts=0
- `POST /api/projects/<name>/reconcile-head` -- repair the project's HEAD task (`maintenance/project_heads.py`); `POST /api/projects/<name>/cleanup-recovery` -- delete leftover recovery branches
- `POST /api/projects/<name>/scan` -- rescan source files and mark the project managed; `POST /api/rescan` rescans all
- `POST /api/projects/<name>/spawn {count, files?, task_type?}` -- create and spawn `count` parallel tasks (default type `refactor`)
- `POST /api/projects/<name>/replan` -- immediately spawn a `project_plan` task
- `POST /api/projects/<name>/append-phase {phase_name, overview, tasks, anchor_task_id?}` -- append a validated task DAG phase behind a `phase_gate`; `POST /api/projects/<name>/phase-gates/<gate_id>/release` marks the gate completed
- `GET /api/projects/<name>/godot-readiness`; `POST /api/projects/<name>/bootstrap {new?}` -- install or refresh the Godot harness (StateServer, TestHarness, GUT, `check_scripts.gd`) in an existing game; `new: true` writes a full skeleton
- `GET /api/projects/<name>/locks` -- file locks; `POST /api/projects/<name>/lock|unlock {file_path, agent_id, task_id}` -- take/release a file lock (agent runtime)
- `POST /api/projects/<name>/lock-conflict-handoff {owner_task_id, blocked_task_id, locked_path, task_type, priority, description, dependencies}` -- atomic check-or-create of the continuation task for a lock conflict
- `GET/POST /api/projects/<name>/notes {notes}` -- free-text project notes (GET also returns the first line of `GAME_DESIGN.md` as `concept`)
- `POST /api/projects/<name>/fetch` / `push` -- controller-side `git fetch origin` / push of the current branch with the operator's credentials; no arguments, never a force push
- `POST /api/projects/<name>/qa-game {action: "launch"|"stop"|"log", harness}` -- run an Unreal QA game on the remote worker and tunnel its ports; `{"fallback_local": true}` when there is no reachable worker
- `POST /api/projects/<name>/build` -- an agent's `unreal_build` on the remote worker from its own worktree; `{"fallback_local": true}` when there is no reachable worker
- `POST /api/projects/<name>/controller-issue {summary, details}` -- the `report_controller_issue` tool; `POST /api/projects/<name>/blocked` -- the `report_blocked` tool (the task id comes from the agent token)
- Closure (`swarm/closure/`): `GET /api/projects/<name>/closure`, `GET .../closure/proposal`, `POST .../closure/proposal/apply`, `POST .../closure/spec {profile?, closure_spec}`, `POST .../closure/mode {mode}`, `POST .../closure/doc/regenerate`, `POST .../closure/verify {trigger_task_id?}`, `POST .../closure/repair {verification_run_id}`, `GET .../closure/escalation`, `GET /api/projects/<name>/regressions?status=`
- Snapshots (`api_snapshots.py`): `POST /api/projects/<name>/snapshot {tag?}` (DB state + git tag), `GET .../snapshots`, `DELETE .../snapshots/<tag>`, `POST .../restore {tag}`, `POST .../clone {tag, new_name, pipeline?, ...}` (clone into a new project, used for experiment arms)
- Sprint plans (`api_plans.py`): `GET /api/plans`, `GET /api/plans/<project>`, `POST /api/plans/<project>/reset {create_replacement?, delete_cancelled_tasks?}`, `POST /api/plans/<project>/cleanup`

### Tasks
- `GET /api/tasks` -- list tasks (default: pending + in_progress + failed; failed rows are slimmed to ids/status/deps, full record via `GET /api/tasks/<id>`); `?include_completed=true` to include completed/cancelled; `?status=X` to filter by exact status; `?project=X` to filter by project; `?ids=a,b` to fetch those tasks whatever their status
- `POST /api/tasks` -- create one task `{project, type, description, priority, dependencies, metadata, max_attempts?, acceptance_test?, id?}`; with no dependencies it is chained to the project HEAD. The response may carry `warning` and `research_first`
- `GET /api/tasks/<id>` -- get task
- `PUT/PATCH /api/tasks/<id>` -- update task (merge: only fields present in body are touched; a `metadata` value replaces the whole dict)
- `DELETE /api/tasks/<id>` -- delete task (operator only)
- `POST /api/tasks/batch-status {ids, status, metadata?}` -- set one status on many tasks (`metadata` is merged in)
- `GET /api/tasks/<id>/dependencies` -- read dep list
- `PUT /api/tasks/<id>/dependencies` -- replace full dep list `{dependencies: [...]}`
- `POST /api/tasks/<id>/dependencies` -- add deps without replacing `{dependency: "<id>"}` or `{dependencies: [...]}`
- `DELETE /api/tasks/<id>/dependencies/<dep_id>` -- remove single dep edge
- `GET /api/tasks/<id>/dependents` -- pending/in-progress tasks that depend on it
- `GET /api/tasks/<id>/delegation` -- children, successor and helper activity of a task that delegated work
- `POST /api/tasks/<id>/reset {reset_attempts?, note?, description?, max_attempts?}` -- back to pending; attempts cleared unless `reset_attempts: false`; `note` is prepended to the description as a `RECOVERY NOTE`
- `POST /api/tasks/<id>/insert-after {type, description, priority?, metadata?}` -- create a task that depends on `<id>` and move `<id>`'s dependents onto it
- `POST /api/tasks/<gate_id>/insert-before-gate {description, type?, priority?, metadata?, id?}` -- the new task takes the pending `phase_gate`'s dependencies and the gate then depends only on it
- `POST /api/tasks/<id>/containment-release` -- lift a containment-breaker hold (operator only)
- `GET /api/tasks/export` -- pending tasks as YAML; `POST /api/tasks/import` -- bulk import from YAML or a JSON list (operator only)
- `POST /api/history/<agent_id>/requeue {note?}` -- resurrect task from agent/task history

#### Batch task creation (`POST /api/tasks/batch`)

Creates multiple tasks in one call with reliable dep wiring. Use this instead of N individual POSTs.

```json
{
  "project": "swarm-controller",
  "tasks": [
    {"type": "bug",     "description": "Fix X",        "priority": 80},
    {"type": "bug",     "description": "Fix Y",        "priority": 80},
    {"type": "feature", "description": "Fix Z",        "priority": 50, "depends_on": [0, 1]},
    {"type": "feature", "description": "Fix W (after Z)", "priority": 50, "depends_on": [2]}
  ]
}
```

- **`depends_on`** -- list of integer indices into the `tasks` array; resolved to actual IDs before any task is created (no chicken-and-egg, no hardcoded IDs)
- **`dependencies`** -- explicit task ID strings; merged with `depends_on` results
- **`project`** -- top-level default; per-item `project` overrides it
- **`chain: true`** -- each task automatically depends on the previous one (linear sequence)
- **`chain_to_head`** -- always `true` (hardcoded); root tasks (no deps) are automatically chained to the project's current HEAD task. Off-chain task creation is not allowed.
- IDs are generated upfront with an index suffix so same-millisecond creation never collides
- Response includes `id_map: {"0": "<id>", "1": "<id>", ...}` for referencing generated IDs afterward

### Agents
- `GET /api/agents/<id>` -- agent record; `GET /api/agents/<id>/output` (alias `/api/agent/<id>/output`) -- last 8000 chars of its log, also for agents already archived
- `GET /api/agents/<id>/stream?tail=200` -- SSE live log stream
- `POST /api/agents/<id>/kill` (alias `POST /api/kill/<id>`)
- `POST /api/agents/<id>/hint {message, reason?}` -- inject a message into a running agent; an operator hint is also kept on the task (`metadata.operator_hints`) and every hint is logged to `data/hints.jsonl`
- `GET /api/agents/active` -- `{active_count, max_active}`
- `POST /api/agents/reconcile` -- repair drift between DB-tracked agents and live task ownership

### Agent-side tools
- `POST /api/tools/web_search {query, max_results?}` -- the controller runs the search chain for the agent
- `POST /api/tools/fetch_url {url, extract_text?}` -- controller-side fetch limited to the doc allowlist (`fetch_url_allowed_hosts`) plus the calling agent's own search-result URLs
- `GET/POST /api/broadcast/<project>` -- shared knowledge broadcast for a project

### Unified Chat
- `POST /api/unified-chat` -- unified co-pilot: `{message, session_id, project?}`; `project` omitted = global scope; returns `{reply, session_id, tool_calls, scope}`
- `POST /api/unified-chat/<session_id>/stop` -- emergency stop for active tool loop
- `DELETE /api/unified-chat/<session_id>` -- delete session `{project?}`
- `DELETE /api/unified-chat/<session_id>/last` -- roll back last exchange `{project?}`
- `POST /api/project-debug {project, message, session_id}` -- persistent project-scoped debugging chat; `POST /api/project-debug/<session_id>/stop`, `DELETE /api/project-debug/<session_id>` and `DELETE .../last` as for unified chat
- `POST /api/chat` -- legacy manager chat `{message, history}` (kept for backward compat)
- `POST /api/project-chat {message, history, project_type}` -- conversational new-project designer: asks questions, then returns a PRD with `tasks_preview` for `/api/create-project-tasks`
- `POST /api/project-ideas {kind, history}` -- short project ideas for the new-project chat
- `POST /api/create-project-tasks {project_name, project_type, tasks, ...}` -- create a project and its tasks from a confirmed task list and add it to `managed_projects`

### Project Creation Wizard
- `POST /api/wizard/plan {project_name, project_type, description, min_tasks?, max_tasks?}` -- generate a project plan (git repo + task DAG) from a description
- `POST /api/wizard/create {project_name, project_type, notes, tasks}` -- execute a wizard plan (create repo, scaffold, seed tasks)
- `POST /api/wizard/imagine {project_type?, hint?}` -- have the LLM invent a project concept
- `POST /api/wizard/create-instant {project_type?, hint?, count?, min_tasks?, max_tasks?}` -- imagine + plan + create in one call; streams SSE progress
- `POST /api/create-project {name, description}` -- queue a `project_create` task (on the `_swarm` pseudo-project) and register the project

### LLM Providers
- `GET /api/providers` -- all providers + key status
- `GET/POST /api/provider` -- get/set active provider `{provider, model?}`; POST can register a new provider with `base_url` and `api_key_env` (or `api_key`)

### Config
These persist to `config.json` unless noted.
- `GET /api/config` (agents get a copy with secrets removed); `POST /api/config` -- merge keys into the running config, in memory only (not persisted; operator only)
- `GET/POST /api/managed-projects` -- live update managed_projects and paused_projects (`merge: true` adds without unmanaging others)
- `GET/POST /api/max-agents {max_active_agents}` `/api/quota-limit {limit_percent}` `/api/mcp-servers {mcp_servers}` `/api/vision-providers`
- `GET/POST /api/qa-max-cycles {qa_max_cycles}` -- get/set max QA requeue cycles (default 3)
- `GET /api/strategies`; `GET/POST /api/strategy {strategy}` -- task selection strategy
- `GET/POST /api/thinking {enabled, budget_tokens}` -- enable/disable thinking budget (MiniMax: budget controls whether thinking blocks appear in response)
- `GET/POST /api/auto-scale {enabled}`; `GET /api/auto-scale/history` -- 429 events by hour and date
- `GET/POST` `{enabled}` toggles: `/api/adaptive-flat`, `/api/model-policy`, `/api/event-bus` (GET also returns bus stats), `/api/worktrees` (`use_worktrees`), `/api/human-review-flag`
- `GET /api/auto-replan` -- list projects with auto-replan enabled; `POST /api/auto-replan/<name> {enabled}` -- toggle it
- `GET /api/xogot-projects`; `POST /api/xogot-projects/<name> {enabled}` -- the `xogot_projects` list
- `GET/POST /api/webhook {url}` -- `completion_webhook_url`; `POST /api/webhook/test {url?}` sends a test payload
- `GET /api/log-rotation`; `POST /api/log-rotation/run?project=` -- run rotation now; `GET /api/log-rotation/signals?project=` -- extracted `agent_signals` summary

### Meta-agents
Each of `gardener`, `librarian`, `cartographer`, `archaeologist`, `scheduler` and `meta-auditor` has `GET /api/<name>/status`, `POST /api/<name>/run` and `GET/POST /api/<name>/config`. Extras: `GET /api/gardener/knowledge`, `POST /api/librarian/autonomous-edits {enabled}`, `POST /api/archaeologist/investigate/<project> {stall_reason?}`. `GET/POST /api/meta-mode` reads and sets `meta_mode_enabled`. All operator only.

### Metrics, analytics and telemetry
- `GET /api/metrics` -- agent effectiveness metrics (cached); `GET /api/metrics/knowledge-files` -- every `AGENT_KNOWLEDGE.md` with its content
- `GET /api/experiment/results` and `/api/experiment/source-tasks` -- pipeline A/B experiment aggregates from `experiment_metrics.jsonl`
- `GET /api/analytics/overview|value-repair|cost|deaths|mechanisms|research-roi|economics?project=` and `/api/analytics/ship-candidates?managed=1`, `/api/analytics/plan-accuracy?plan_id=` -- dashboard Analytics panel (`swarm/analytics.py`)
- `POST /api/telemetry` -- game telemetry ingest (open even in strict mode); `GET /api/telemetry/<game>/summary`, `/heatmap?scene=`, `/sessions?limit=`

### Dependencies & Integrity
- `GET /api/dependencies` `/api/dependencies/dot` `/api/dependencies/svg` (`?project=&history_depth=&history_limit=`) `/api/dependencies/ready?project=` `/api/dependencies/execution-order` (`{levels}`)
- `GET /api/dependencies/integrity?project=&include_history=` -- live integrity report (orphans, dep violations, state ownership)
- `POST /api/dependencies/integrity?repair=true` -- run the repairs (same handler as GET; `repair` is a query parameter)
- `GET /api/task-lookup/<task_id>` -- resolve task by partial ID or description match
- `GET /api/task-history?project=&q=&status=completed|failed&limit=50` -- search task history
- `POST /api/dependencies/bulk` -- apply N add/remove dep ops atomically; cycle-checks before each add; body: `{ops: [{action: "add"|"remove", task_id, dep_id}]}`; returns `{applied, skipped, errors}`
- `GET /api/dependencies/subgraph?root=<id>&direction=upstream|downstream|both&depth=<n>&include_completed=` -- BFS from a task; returns reachable tasks and edges up to `depth` hops
- `GET /api/dependencies/critical-path?project=<name>` -- longest pending chain (blocking bottleneck); returns `{project, length, path}` with `path` the ordered tasks
- `GET /api/dependencies/playback-events?project=` and `/api/dependencies/dot-at?project=&at=<ISO>` -- graph history for the playback view (and the graph-to-gif skill)

## Known Test Failures

The four tests previously tracked here as open bugs (`test_closure_status.py::test_closure_status_green_when_required_gates_pass`, `test_closure_verification.py::test_resolve_godot_command_rewrites_legacy_gut`, `test_orchestrator.py::TestPostTaskValidation::test_main_scene_startup_script_error_fails_validation`, `test_script_generation.py::TestProjectTypeDetection::test_godot_path_is_embedded_in_generated_prompts`) are confirmed passing as of 2026-09-14 -- fixed at some point without this doc being updated. The suite was green then at 1705 tests; it has since grown to about 3,340 (`pytest --collect-only -q`, 2026-11-26).

Three tests in `tests/test_guard_false_positives.py` fail when the checkout itself sits under a temp directory (a worktree in `/tmp` or `$TMPDIR`, for example): `test_escape_targets_are_not_temp_paths` and the two `test_shell_blocked` cases that write to `<checkout>/validate_godot.py`. They use the real controller checkout as the "not scratch space" escape target, and the path guard trusts temp paths as scratch. Run the suite from a checkout outside temp directories; these are not product bugs.

These two are network-flaky and allowed to fail in CI:
- `test_web_search_fetch.py::TestWebSearch::test_web_search_returns_false_on_network_error_without_raising`
- `test_web_search_fetch.py::TestWebSearch::test_duckduckgo_fallback_when_no_api_keys`

## Key Constraints

- Never exceed `MAX_ACTIVE_AGENTS`
- `PAUSED_PROJECTS` get no work assignments (and no recovery tasks)
- `MANAGED_PROJECTS` (if non-empty) restricts which projects receive work
- With `lock_project: true`, `db.project_set_locked()` gates concurrent access
- Task dependencies must be acyclic; `swarm/dependencies.py` validates this
- Agents use `[TOOL_CALL]{...}[/TOOL_CALL]` format; the runtime also accepts `<tool_call>` tags
- Write one file at a time in prompts to avoid LLM truncation
- Never kill/restart the server process from within an agent -- use task tools only
- Shell variable interpolation fails in JSON curl -- hardcode task IDs in dependency arrays
- Completed and failed tasks are never deleted from the tasks table -- they are the immutable historical record. The dependency graph is append-only in history. Manual deletion via `DELETE /api/tasks/<id>` is still available as an escape hatch.

## Post-task Validation

After a successful run, `_post_task_validation_in_worktree()` (`swarm/validation.py`) runs in the agent's finish thread, not the monitor thread. Idle-project closure verification also runs in a background thread (`orchestrator._start_closure_verification`, one run per project at a time), so slow checks -- GUT tests, Unreal builds -- never stall spawning. GUT tests only run when `addons/gut/` has a complete install (`swarm/godot_bootstrap.py::_gut_installation_complete()` -- requires `gut_cmdln.gd`, `plugin.cfg` and `gut_loader.gd`) AND a `test/` or `tests/` directory exists.

Project type is auto-detected by `_detect_type()`, a helper inside `_post_task_validation_in_worktree()`, checked in this order (the Godot/Unreal/Python/TypeScript rules come from `swarm/project_kind.py`, shared with prompt selection):

| Type | Detection | Validation |
|------|-----------|------------|
| `custom` | `.swarm_validate` in the root (always wins) | runs its one-line shell command; exit code is the result |
| `godot` | `project.godot` | `godot --headless --import` if `.godot/` is missing; then temporary validator scripts run with `--headless --script ... --quit`: load every `.gd` (`_swarm_check.gd`), load scenes (`_swarm_scene_check.gd`), and, when `run/main_scene` is set, instantiate the main scene (`_swarm_main_check.gd`) and run an `--editor --quit` startup check; then GUT (`addons/gut/gut_cmdln.gd -gdir=res://test[s] -gexit`) |
| `unreal` | a `*.uproject` in the root | builds the editor target with UnrealBuildTool (`_validate_unreal`); Blueprint-only projects are skipped |
| `python` | `requirements.txt` / `pyproject.toml` / `setup.py` / `setup.cfg`, or `*.py` in root, `src/` or `tests/` (never for Godot/Unreal) | pytest from the project's own `.venv` when `tests/` or `test/` exists (tests without a local pytest is a failure); otherwise `python -m py_compile` on `*.py` and `src/*.py` |
| `swift` | `Package.swift`, `*.xcodeproj` or `*.xcworkspace` | `swiftc -parse` on all `.swift` files |
| `unity` | `ProjectSettings/ProjectVersion.txt` | `mcs --parse` (Unity bundled or system) on up to 200 `.cs` files |
| `node` | `package.json` | `tsc --noEmit` (local `node_modules/.bin/tsc` first) when `tsconfig.json` exists, else `node --check` on the `main`/`module` entry |
| `rust` | `Cargo.toml` | `cargo check --quiet` |
| `go` | `go.mod` | `go build ./...` |
| `csharp` | `*.csproj` / `*.sln` | `dotnet build` on the solution (or first project) |
| `cpp` | `CMakeLists.txt`, `*.vcxproj` or `Makefile` | `cmake --build build` (or `cmake -S . -B build` if not configured), `make -n`, or `dotnet build` on the `.vcxproj` |

A missing toolchain (no `swiftc`, `tsc`, `dotnet`, ...) is logged and the check is skipped, not failed. A project that matches nothing is `unknown` and gets no check.

Agents use generic prompts (no language-specific prompt files for Swift/Unity/Rust/etc.) -- the task description carries enough context. The Godot-specific parts of prompts are ignored for non-Godot projects.

Failure → `_spawn_validation_bug_task()` creates a bug task (priority 100 at the first level, decaying to 70 for nested ones; see "Validation bug task reparenting"). Errors that say the controller itself is misconfigured (for example no Godot binary) go through `_handle_task_failure()` instead of spawning a bug.

## Auto-QA

`auto_spawn_qa_task()` (`swarm/agent_auto_tasks.py`, called from `_finish_agent()`) counts successful completions per game project (`project_kind.is_game`: Godot or Unreal; other projects are never auto-QA'd). QA, audit and planning tasks, failed validations, continuations and legacy recovery tasks do not count. The threshold in effect is `agent_lifecycle.QA_AUTO_THRESHOLD` = 10: `api.py` does not pass a value to `agent_lifecycle.configure()`, so the module default applies, and `constants.QA_AUTO_THRESHOLD` (8) is not used here. There is no config key for it.

It fires when the counter reaches the threshold, or earlier when the project has no open non-QA work left. It then:
- does nothing if a QA task (any QA type) is already pending, in progress or failed;
- waits (counter held at the threshold) while any bug task is pending or in progress, so QA does not race the fixes;
- otherwise creates an `art_pass` (priority 60) and a `polish` (priority 60) task unless one is already queued, then a `harness_qa` task when `autoload/test_harness.gd` exists or a `qa` task otherwise (priority 75), chained art_pass → polish → QA and appended to the project HEAD.

Projects in `auto_replan_projects` are skipped here; they get sprint QA from the auto-replan cycle instead.

Cross-project auditing is handled by the **meta-auditor** meta-agent (`swarm/api_meta_auditor.py`) on a configurable schedule — not a per-completion threshold. Enable with `meta_auditor_*` config keys.

### QA Cycle Cap

QA agents may requeue themselves after finding bugs (each requeue depends on the spawned bug tasks and the project HEAD). To prevent infinite loops, `qa_requeue_self()` (alias `requeue_self()`) in `swarm/qa_tools.py` tracks the current cycle (`QA_CYCLE`) and refuses to requeue once the next cycle would pass `QA_MAX_CYCLES` (default: 3), returning `cycle_limit_reached`. On the final cycle the prompt (`prompts/qa.yaml`, `prompts/hybrid_qa.yaml`) tells the agent not to call `requeue_self` and to write `QA_REPORT.md` listing any remaining known issues instead.

- `QA_CYCLE` is stored in task `metadata.qa_cycle` and incremented each requeue
- `QA_MAX_CYCLES` is read from `config.json` (`qa_max_cycles`, default 3) at wrapper generation time (`generate_task_script` in `swarm_runner.py`)
- Configurable live via `POST /api/qa-max-cycles` or the **QA cycles max** input in the dashboard spawn bar
- The QA prompt displays the current cycle and warns the agent on its final cycle

### QA Bug Task Dependencies

When QA finds multiple bugs, it performs **file ownership analysis** before creating tasks:
1. Lists which files each bug fix will likely touch
2. Chains any two bugs that share a file (second depends on first) -- prevents merge conflicts from parallel agents
3. Applies system-level grouping as a secondary check (same-system bugs chained even if different files)

This is prompt guidance (STEP A in `prompts/qa.yaml`), not controller logic, and mirrors the file ownership analysis in `project_plan.yaml` and `plan.yaml`.

## Loop Stall Detection

`StallDetector` (`swarm/agent_loop_helpers.py`) keeps the last 3 loops that made a single tool call. If all 3 are identical (same tool + same args), `StallDetector.injected_message()` (a redirect telling the agent to try a fundamentally different approach) is added to the conversation before the next LLM call and the window is cleared, so it fires once per stall. The legacy loop in `agent_runtime.main()` and the work phase (`swarm/phases/work.py`) both use it; the legacy loop skips it while a wrap-up warning is active.

## Token Tracking

`call_llm()` (`swarm/llm_utils.py`) returns the reply text, a token dict and any thinking blocks. `main()` accumulates input, output, cache-read and cache-write tokens and writes them to `data/agent_<task_id>_tokens.json` after each call (so the dashboard sees live counts) and again on exit, with the loop count, provider and model. `_finish_agent()` reads this file (`swarm/agent_finish.py`), stores the values on the agent row (`input_tokens`, `output_tokens` and the cache columns), and deletes the file. Dashboard displays per-agent token counts and a project-level total.

## QA Agent

QA tasks (`type: "qa"`) launch a vision-capable agent that:
1. Launches the game via `launch_game()`
2. Reads `GAME_DESIGN.md` to derive a test plan
3. Interacts with the game using screenshots + `vision_query` + `click_element`
4. Reads live state from the in-game `StateServer` via `get_game_state()`
5. Creates bug tasks for every deviation from the design doc, then requeues itself via `requeue_self()`

The `StateServer` autoload (`autoload/state_server.gd`) must be present in the Godot project and registered in `project.godot`. It listens on port 11009 by default; `-- --state-port N` on the game's command line (or the `STATE_PORT` env var) moves it. `launch_game()` picks a free port pair per game in 11009-11209 (`_find_free_port_pair` in `swarm/qa_tools.py`) so agents' games do not collide. The server only starts in debug/editor/headless runs, never in an exported release build.

Vision tools live in `swarm/qa_tools.py` and `swarm/vision.py`. The vision backend is configured via `vision_provider` and `vision_providers` in `config.json`.

### StateServer commands

| Command | Response |
|---------|----------|
| `{"command":"state"}` | Full game state (see shape below) |
| `{"command":"screenshot_b64"}` | `{"image_base64":"<png>"}` |
| `{"command":"input","type":"click","x":N,"y":N}` | Inject mouse click. Other `type`s: `move`, `right_click`, `double_click`, `drag`, `scroll`, `key`, `key_combo`, `type` (text), `hold` |
| `{"command":"input","type":"action","action":"ui_accept"}` | Inject Godot action |
| `{"command":"play_macro","actions":[{"type":"hold","action":"move_right","duration":2.0},{"type":"wait","seconds":0.5}]}` | Replies `ok` at once, then plays the timed sequence in the game with no round-trips (`wait`, `hold`, `key`, `key_combo`, `click`, `right_click`, `drag`, `action`) |
| `{"command":"press_button","id":"..."}` | Find button by node name **or `qa_label` metadata**, fire it. Fires even when the button is hidden or disabled; the reply then says so (`button_hidden` / `button_disabled`) |
| `{"command":"a11y_tree"}` | Flat list of all visible `Control` nodes |
| `{"command":"persistent_press","action":"move_right"}` / `persistent_release` | Hold an input action (`Input.action_press`) until released -- for games that read `is_action_pressed` every physics frame. Unknown action: `{"error":"input action not found: ..."}` |
| `{"command":"set_time_scale","scale":4.0}` | Run the game at `scale`× (clamped 0.1-10); reply `{"ok":true,"time_scale":<applied>}`. Sent by the playthrough kit's `--time-scale`, which uses the applied value (1.0× when a game's older StateServer does not know the command) |

`screenshot_base64` is accepted as an alias of `screenshot_b64`. An unknown command replies `{"error":"unknown command: ..."}`. A bare connection with no command still returns `state`.

### StateServer `state` response shape

```json
{
  "timestamp": 1712345678.0,
  "paused": false,
  "in_checkpoint": false,
  "time_scale": 1.0,
  "mouse_mode": "visible",
  "scene_tree": {
    "name": "Main", "type": "Node2D", "path": "/root/Main",
    "visible": true, "position": [0, 0],
    "children": [
      {
        "name": "StartButton", "type": "Button", "qa_label": "start",
        "visible": true, "position": [400, 300],
        "bounds": [375, 285, 150, 50]
      }
    ]
  },
  "game_state": {}
}
```

`scene_tree` is a **full node hierarchy** (not type counts). Every node has `name`, `type`, `path`. CanvasItem nodes add `visible`. Node2D adds `position` (global). Control nodes add `position` (local) and `bounds` (global rect `[x,y,w,h]`). Nodes tagged with `node.set_meta("qa_label", "start")` expose `qa_label`.

`game_state` is filled from the first child of the root window (other than the StateServer itself) that implements `get_game_state() -> Dictionary`; otherwise it is `{}`. `mouse_mode` is one of `visible`, `hidden`, `captured`, `confined`, `confined_hidden` -- useful for spotting a title screen or captured cursor that blocks UI input.

### `a11y_tree` response shape

```json
{
  "a11y_tree": [
    {"role": "button", "label": "Start Game", "path": "/root/Main/StartButton", "bounds": [375, 285, 150, 50], "visible": true},
    {"role": "label",  "label": "Score: 0",   "path": "/root/Main/ScoreLabel",  "bounds": [10, 10, 100, 20],  "visible": true}
  ]
}
```

Every visible `Control` is listed. Roles: `button` (any BaseButton subclass), `label` (Label, RichTextLabel), `input` (LineEdit, TextEdit), `progressbar`, `slider`, `listbox` (ItemList), `widget` (anything else). Label priority: `qa_label` metadata → `node.text` → `node.name`.

### `click_element` grounding behaviour

`click_element(image_path, element_description)` uses a **grounding-first** approach:
1. Queries `a11y_tree` from StateServer
2. Picks the best element with `match_a11y_element(..., mode="scored")` (`swarm/tools/observe_common.py`): case-insensitive weighted match on `label` and `qa_label` (exact match, substring, role bonus, token overlap)
3. Presses it via `press_button` using the element's scene path -- **no VLM coordinate prediction**
4. Falls back to color detection for common button words, then VLM coordinates, only if StateServer is unavailable, nothing matched or the press failed

### `vision_query` timeout

`vision_query(image_path, question, model_tier="fast", timeout=120)` -- the `timeout` parameter (default 120s) caps the VLM call. `image_path` may also be a list of paths (for example from `screenshot_burst`). Returns `{"ok": false, "error": "vision_query timed out after <N>s"}` on timeout.

### StateServer click injection

`StateServer` injects mouse clicks via `Input.parse_input_event` -- **not** via `DisplayServer.window_move_to_foreground()` or `Window.grab_focus()`. Those calls require macOS window focus and silently no-op when the screen is locked.

**Never add focus calls to the click path.** Action/keyboard events work regardless of screen lock.

### The harness says what it could not do

A QA agent cannot tell "the game ignored my input" from "the harness never delivered it", and files the second as a game bug that no game change can fix. So the harness reports its own limits in the reply (Godot autoloads, `swarm/qa_tools.py` and the Unreal SwarmQA plugin alike; full rules in `docs/game_test_harness_spec.md`):

- `state` carries `paused` and `in_checkpoint`. `input`, `play_macro` and `press_button` sent while the TestHarness holds the game at a checkpoint reply with `in_checkpoint: true` and a `note`: a paused game drops gameplay input, release it with `harness_step` and send again.
- Harness tools connect to their own game's port only, never a neighbouring one (those are other agents' games).
- `harness_launch_game` starts the game with a renderer so screenshots have pixels, also with the screen locked; it goes `--headless` only when there is no display, and a headless game answers a screenshot request with an error that says so. The game's output goes to `/tmp/godot-harness-<project>-<state_port>.log`.
- `a11y_tree` lists only elements visible in the tree; a drag replies after the release.
- The monitor's orphan sweep (`api.py::_sweep_orphaned_godot_processes`) kills a game on the swarm's ports (11009-11209) only when no live agent owns it: a live agent is its ancestor at any depth, or its command line names a live agent's worktree (`platform.orphaned_game_pids`). A game started through a shell wrapper is no longer killed under its agent.

### What game projects must implement for QA to work well

**Minimum (required for any structured state):**
- Register `StateServer` autoload in `project.godot`: `StateServer="res://autoload/state_server.gd"`
- Copy `state_server.gd` from `templates/godot/autoload/` -- never write from scratch

**Recommended (for meaningful state reads):**
- Implement `get_game_state() -> Dictionary` on the root scene node. Return the fields the QA agent needs to verify game logic: scores, lives, level, active scene, player state, etc.

**Optional (enables label-based button clicking without coordinates):**
- Tag interactive nodes: `$PlayButton.set_meta("qa_label", "play")` -- then `press_button{"id":"play"}` works regardless of internal node name. Use short lowercase labels.

**For `harness_qa` mode (deterministic checkpoint testing):**
- Also register `TestHarness` autoload: `TestHarness="res://autoload/test_harness.gd"`
- Call `await TestHarness.checkpoint(state_dict)` at each stable game state
- State dict should include all fields needed to validate correctness at that point

## Godot Project Templates

Canonical Godot support files live in `templates/godot/`. New Godot projects get them installed by `_bootstrap_godot_project_support()` (`swarm/api_wizard.py`), which the wizard and `POST /api/create-project-tasks` call through `_scaffold_project_repo()` -- never write these from scratch. `POST /api/projects/<name>/bootstrap` runs it non-destructively on an existing project (only fills in what is missing), and `GET /api/projects/<name>/godot-readiness` reports drift from the templates.

```
templates/godot/
  autoload/
    state_server.gd       -- TCP state/screenshot/input server for QA agents (port 11009)
    test_harness.gd       -- Automated test harness for harness_qa agents
    analytics_reporter.gd -- Passive telemetry autoload (tier 1 always on, tier 2 opt-in)
  check_scripts.gd        -- Headless script validator (run with --headless --script ... --quit)
  export_presets.cfg, icon.svg
  test/unit/              -- Example GUT test (copied into the game's test/ or tests/)
  test/project.godot      -- only verifies the analytics autoload in this repo; never copied
```

GUT itself is not in the repo: `swarm/godot_bootstrap.py` clones a pinned version (`GUT_VERSION`, v9.6.0) into `~/.cache/swarm-controller/gut/` once (`SWARM_GUT_CACHE_DIR` / `SWARM_GUT_SOURCE_DIR` override) and copies `addons/gut/` from there.

### Unreal templates

`templates/unreal/` is the Unreal counterpart (`project_type: unreal` in the wizard): a generic UE 5.8 C++ starter plus `Plugins/SwarmQA`, the StateServer/TestHarness implementation for Unreal (same wire protocol; see the Unreal section of `docs/game_test_harness_spec.md`). Fixes to the protocol must land in both the Godot autoloads and the SwarmQA plugin.

### Keeping templates in sync

When a fix is applied to `state_server.gd` or `test_harness.gd` in any game project, **also update `templates/godot/autoload/`** so new projects get the correct version. The template is the source of truth. Full wire-protocol and Python-client-layer spec: `docs/game_test_harness_spec.md`.

This sync obligation extends beyond game projects: the `game-harness` research project (separate repo) consumes this same canonical protocol via its tooling in this repo's `tools/` directory (`tools/qa_probe.py`, `tools/game_harness.py`) rather than keeping its own copy — do not let a research project re-fork the Godot template the way it briefly did before 2026-09-11.

When the template is updated, existing game projects need their local copies replaced. `sync_templates.py` overwrites `state_server.gd`, `test_harness.gd` and `analytics_reporter.gd` in every Godot project under `WORKSPACE` (plus `SWARM_TEMPLATE_SEARCH_ROOTS`) where they already exist and differ, and commits the change in each project. By hand, per project:
```bash
cp templates/godot/autoload/state_server.gd /path/to/project/autoload/state_server.gd
cp templates/godot/autoload/test_harness.gd /path/to/project/autoload/test_harness.gd
```

To check all game projects for stale click injection code:
```bash
grep -rl "window_move_to_foreground\|grab_focus" /path/to/workspace --include="*.gd"
```

## Art Pass Agent

`art_pass` tasks are vision-capable agents that improve game visuals by:
1. Assessing current visual state via screenshot + vision model
2. Browsing the configured asset library
3. Copying relevant assets into the project and wiring them up
4. Verifying improvements with screenshots before committing

Has full write access (unlike QA) -- commits its changes; `TASK_COMPLETE` is only valid after a `git_commit()` of real asset or scene changes. The branch is merged and pushed by the controller like any other task (`push_after_merge`). Uses vision tools from the QA pipeline, with a 3-screenshot budget before it must change a file. Focused on placeholder replacement, icon integration, UI polish, and asset wiring.

The asset library is `asset_library_paths` in `config.json` (folders outside this repo). It is rendered into the prompt (`prompts/art_pass.yaml`) as read-only: agents copy FROM it with `cp` and never edit or delete it. Auto-QA inserts an art pass before polish and QA; an art pass that exhausts its attempts soft-completes (see "Exhaustion → soft gate").

## RAG (Retrieval-Augmented Generation) -- Optional Experimental

RAG gives agents code-aware documentation context from an operator-supplied
local vector index. It is opt-in and disabled by default. See
`docs/rag.md` for current setup notes.

## MCP Integration


```json
{
  "mcp_servers": {
    "godot": {
      "command": "$(which godot-mcp)",
      "env": { "GODOT_PROJECT_PATH": "/path/to/project" }
    }
  }
}
```

`MCPClient` in `swarm/mcp_client.py` manages subprocess lifecycle for MCP servers.

## Godot Validation Command

Post-task validation writes its own temporary validator scripts into the worktree and runs them
(`swarm/validation.py`; see "Post-task Validation" above):

```
godot --headless --path . --script res://_swarm_check.gd --quit        # every .gd loads
godot --headless --path . --script res://_swarm_scene_check.gd --quit  # every scene loads
godot --headless --path . --script res://_swarm_main_check.gd --quit   # the main scene starts
```

The template's `check_scripts.gd` (`templates/godot/`) is for agents and operators to run by hand:
`godot --headless --path <project_path> --script res://check_scripts.gd --quit`.

Use the `godot_path` config key to set the exact binary path if `godot` is not on `PATH` (required on macOS where it is typically `/Applications/Godot.app/Contents/MacOS/Godot` or `/opt/homebrew/bin/godot`).

## Auto-Replan

For projects listed in `auto_replan_projects` (config.json), `fill_slots()` runs a sprint cycle: queue empty → sprint QA → bugs fixed → queue empty → `project_plan` → next sprint.

1. When the project has no tasks, `fill_slots()` creates a sprint QA task (`harness_qa` if `autoload/test_harness.gd` exists, else `qa`; priority 90).
2. When that QA completes, `auto_handle_sprint_qa()` (`swarm/agent_auto_tasks.py`) marks the sprint QA done.
3. The next time the project has no tasks, `fill_slots()` creates a `project_plan` task (priority 100). The planner reads `GAME_DESIGN.md` and the existing codebase, then creates 5-8 dependency-ordered tasks via the API.

- Only fires for game projects (`project_kind.is_game`: Godot or Unreal) that have `GAME_DESIGN.md`
- Only fires when auto mode is ON (the monitor calls `fill_slots()` only then) and not over quota
- Auto-QA (`auto_spawn_qa_task`) skips these projects; the sprint QA replaces it
- Known gap: "no tasks" is checked with `db.task_get_all(projects=...)`, which has no status filter, and finished tasks are never deleted from the tasks table. A project with any task row at all therefore never counts as empty -- and every registered project has at least its completed `<project>-genesis` HEAD task (`ensure_project_head`, also run at startup) -- so as written the automatic cycle does not start. Use the force-replan endpoint below.
- Toggle via dashboard **♻ Auto** button per project, or `POST /api/auto-replan/<name>`
- Read current state: `GET /api/auto-replan`
- Force immediate replan: `POST /api/projects/<name>/replan` (creates a priority-100 `project_plan` task)
- Persisted in `config.json` as `auto_replan_projects: [...]`

## Rate Limit Mitigations (MiniMax)

MiniMax rate limits are RPM-based (~50 req/min). Measures in place:

- **Jitter** (`call_llm()` in `swarm/llm_utils.py`): `time.sleep(random.uniform(1.0, 6.0))` before every LLM call -- spreads requests across the minute window. Bounds come from the `LLM_JITTER_MIN` / `LLM_JITTER_MAX` env vars.
- **Quota pre-call sleep**: for `minimax`, `_quota_sleep_if_needed()` reads `GET /api/quota` before each call and, at or above `QUOTA_SLEEP_THRESHOLD` (env, default 88%), polls every 60 s until the interval resets -- just below `quota_limit_percent` (90) so agents pause before the controller suspends spawning.
- **Retry backoff**: 7 attempts with `[10, 30, 60, 120, 240]` second delays (the last delay repeats) on 429/529, stream errors, gateway errors and MiniMax 999 errors
- **Context compaction** (`compact_conversation()` in `swarm/agent_loop_helpers.py`): when estimated conversation tokens exceed the threshold from `_get_compaction_threshold()` (`swarm/runtime_config.py`), the middle of the conversation is summarised via a separate LLM call. The system prompt, the first user message (the task, trimmed to 16k chars) and the last 4 messages are kept verbatim. Threshold = context window − max(12k, min(max output + 8k, window/4)), never below 60k; `project_plan` gets 12k more. For MiniMax (200k window, 32,768 max output) that is about 159k. Token estimate is `sum(len(content)) // 2` (2 chars/token approximation).
- **Prompt caching**: MiniMax caches automatically at 512+ token threshold (90% cost discount on cache hits). No code changes needed. Cache hits logged as `[LLM] cache read=N write=N`.
- **Thinking budget**: set to `0` by default (`thinking_budget` in the `minimax` provider entry) -- MiniMax models reason internally regardless; budget only controls whether thinking *blocks* appear in the response. Enabling it (5000+) massively increases output tokens and worsens rate limits.
- **Fallback providers**: `fallback_providers` lists the providers `orchestrator.rotate_provider()` may switch an agent to (preferring one whose API key is set). An agent switches when a loopback provider (a local proxy) refuses connections twice, or after 3 empty replies in a row from a provider with no router phase (`EMPTY_REPLY_LIMIT`; with a router phase, the phase hint is dropped instead and the router's default backend answers). A 429 is retried with backoff, not failed over.

## Project Registry Persistence

The project registry is `SQLiteProjectRegistry` (`swarm/projects.py`), backed by the `projects` table in `data/swarm.db`, so it survives restarts. `create_app()` (`swarm/api.py`) still runs a startup loop over `managed_projects` so a project listed in `config.json` but never added through the API gets a row:

```python
for _proj in config.get("managed_projects", []):
    _proj_path = orchestrator.WORKSPACE / _proj
    if _proj_path.exists() and not project_registry.get(_proj):
        project_registry.add_project(_proj)
        _files = project_registry.scan_project_files(_proj, _startup_exts, _startup_ignore)
        project_registry.update_file_counts(_proj, _files)
    # then: ensure a genesis HEAD task, and set managed=True on the row
```

The same loop gives every registered project a HEAD task (`ensure_project_head`, which creates a completed `<project>-genesis` anchor when none exists) and marks the row managed. This ensures all managed projects always appear in the dashboard after a restart.

## Unified Chat

`POST /api/unified-chat` is the primary dashboard chat interface. It supports two scopes:
- **Global** (no `project` field): full swarm context -- all tasks, agents, projects
- **Project** (`project: "my-project"`): project-scoped tools including file read/write and git commit

Sessions are persisted at `data/chat_sessions/_global/<id>.jsonl` (global) or `data/chat_sessions/<project>/<id>.jsonl` (project scope). 7-day TTL.

**Two-tier memory** is injected into every session (`_load_unified_memory`):
- Swarm-level: `data/SWARM_KNOWLEDGE.md` (human/chat-authored; write via `write_swarm_memory` tool), plus `data/gardener_patterns.md` as a separate section (the Gardener's view of `data/swarm_knowledge.jsonl`, never written by chat)
- Project-level: `data/project_knowledge/<project>.md` (write via `write_project_memory` tool)

**Catastrophic action prevention**: `delete_task` and `kill_agent` first return a challenge; the call only runs when re-sent with its single-use `confirm_token`, which expires after 60 s. Destructive shell patterns (`_UNIFIED_HARD_BLOCKED`: `rm -rf /`, `rm -rf ~`, `git push --force`, `sudo rm`, `mkfs`, `dd if=`, `DROP TABLE`, `TRUNCATE TABLE`, etc.) are hard-blocked server-side.

**Session compaction**: conversations exceeding 80k estimated tokens (`_COMPACT_TOKEN_THRESHOLD`) are automatically summarized: the first 2 messages and the last 4 are kept verbatim and the middle is replaced by a summary.

**Emergency stop**: `POST /api/unified-chat/<session_id>/stop` sets a threading.Event that halts the tool loop between tool calls. Escape key triggers this from the dashboard.

`_build_state_snapshot()` in `api_chat.py` assembles a full snapshot of tasks, agents, and projects for the global scope system prompt.

## Project Creation Wizard

`POST /api/wizard/imagine` -- asks the LLM to invent a project concept for a type (`godot`, `xogot`, `python`, `typescript`, `unreal`, other), with an optional `hint`.

`POST /api/wizard/plan` -- given `project_name`, `project_type` and `description` (optional `min_tasks`/`max_tasks`, default 10/80), asks the LLM for a task list and returns `{"tasks": [...], "estimated_tokens", "estimate_detail"}`. Each task carries `depends_on` indices into the list.

`POST /api/wizard/create` -- executes a plan (`project_name`, `project_type`, `notes`, `tasks`):
1. Generates the design doc (an LLM-written game design for Godot/Unreal, a project brief otherwise) and, for Godot, a closure spec (`PROJECT_CLOSURE.md`). The doc is written as `PROJECT_BRIEF.md` for Python and `GAME_DESIGN.md` for every other type
2. Scaffolds the repo (`_scaffold_project_repo`): `git init`, canonical Godot bootstrap from `templates/godot/` (or the Unreal template, or a Python skeleton), first commit; a Gitea repo is created and pushed only when `disable_remote_repo` is false and the `gitea_*` keys are set
3. Registers the project (managed, persisted to `managed_projects` in `config.json`) and ensures its genesis HEAD task
4. Resolves each task's `depends_on` indices (or explicit IDs) to generated IDs `<project>-t<n>-<hex>`, appends the sprint-close chain for Godot projects (`_inject_sprint_close_chain`: art_pass → polish → qa/harness_qa → audit, after the plan's leaf tasks), anchors only the batch's root tasks to the HEAD (`anchor_project_batch_roots`) and writes the tasks straight to the DB
5. Validates the created graph; on a cycle or validation error the whole project creation is rolled back

DAG structure is preserved (not flattened to a genesis anchor) -- the full dependency graph is created as-is.

`POST /api/create-project-tasks` (the chat "new project" flow, and the `swarm_create_project` MCP tool) does the same scaffold, registration, sprint-close chain and root anchoring, plus a closure proposal and up to `project_creation_retry_rounds` (default 2) LLM repair rounds for an invalid graph. Known gap: it only reads explicit `dependencies` IDs from each task. Integer `depends_on` indices are ignored, so a task list written with `depends_on` (as the MCP tool's docstring describes) ends up with every task depending only on the genesis HEAD.
