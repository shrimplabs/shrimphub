# Pipeline Configuration

Every task runs through a **pipeline** — an ordered list of phases that
structure how the agent approaches work. The default pipelines are sensible
for most situations, but you can override them globally, per project, per task
type, or per individual task.

---

## How the pipeline works

Each phase is a named segment of the agent's tool loop. Within a phase the
agent calls the LLM repeatedly (up to a loop limit) using a system prompt
tailored to that phase's goal. At the phase boundary the conversation resets
and the next phase begins with a fresh context containing only the handoff
from the previous phase.

Available phases:

| Phase | Purpose |
|-------|---------|
| `plan` | Read the codebase, form a strategy, output a concrete work plan |
| `scout` | Fast read-only exploration — find the relevant files and surface findings |
| `diagnose` | Verify the problem is real and locate the root cause before writing any code |
| `synthesize` | Merge scout findings into actionable work packets |
| `work` | Write code, make changes, run tests |
| `validate` | Run post-task checks (Godot headless, pytest, etc.) |

**Adaptive flat** is a special mode with no phases — a single continuous loop
where the model provider is swapped per-call based on what tools were just
used (read-only calls → cheap/fast model; write/commit calls → strong model).

---

## Default pipelines

If no override is set, these defaults apply:

| Task type | Default pipeline |
|-----------|-----------------|
| `feature` | `diagnose → work → validate` |
| `bug` | `diagnose → work → validate` |
| `polish` | `work → validate` |
| `art_pass` | `diagnose → work → validate` |
| `refactor` | `plan → scout → work → validate` |
| everything else | `[]` (flat loop, no phases) |

Defaults are based on pipeline probe research (batches 1–9, July–August 2026). Key results:
- **Feature**: `diagnose→work` — the D-shape (`plan→scout→work`) hallucinated 2/2 without a diagnose phase; diagnose acts as a reality-check that prevents agents from assuming a feature is done. The v2 probe (4/4) showed diagnose alone is enough; plan and scout in front of it added calls without benefit.
- **Bug**: `diagnose→work` — fastest safe shape for well-described bugs (109s vs 196s for scout→work). Plan is only needed for ambiguous/unclear bugs; adding plan *after* diagnose overwrites correct context and caused the only failure in batch-5 stress test.
- **Refactor**: `plan→scout→work` — the v1 refactor probe (2026-08-04) went 2/2 against 1/2 for `plan→diagnose→work`; scout earns its place for large structural changes.

See [pipeline-probe-findings-2026-07.md](pipeline-probe-findings-2026-07.md) for the full data.

As of run-12, **adaptive flat** is the system-wide default for all tasks
(`adaptive_flat` defaults to `true`; `generate_task_script()` in
`swarm_runner.py` reads it). The phase-based defaults above apply only when
adaptive flat is off for the task (see below).

---

## Resolution priority

When a task runs, adaptive flat is decided first. It is on when
`adaptive_flat` is `true` (the default) and neither the task's
`metadata.pipeline_mode` nor the project's `_pipeline_mode` is `"fixed"`,
`"flat"` or `"phase"`. When it is on, phases are skipped entirely and none of
the pipeline settings below apply.

Otherwise the pipeline is resolved in this order (first match wins):

1. **Task metadata** — `pipeline` key set at task creation time (used for A/B experiments via clone); an explicit `[]` means a flat loop
2. **Per-project, per-task-type** — `project_pipelines.<project>.<task_type>` in `config.json`
3. **Per-project wildcard** — `project_pipelines.<project>.*` in `config.json`
4. **Global per-task-type** — `pipelines.<task_type>` in `config.json`
5. **Built-in default** — the table above

---

## Global overrides (`config.json`)

### Override pipelines for all projects

```json
{
  "pipelines": {
    "bug":     ["plan", "scout", "work", "validate"],
    "feature": ["scout", "work", "validate"],
    "refactor": ["plan", "scout", "work", "validate"]
  }
}
```

### Global per-phase provider routing

Route specific phases to different LLM providers:

```json
{
  "scout_provider":      "minimax",
  "work_provider":       "athena",
  "plan_provider":       "minimax",
  "synthesize_provider": "minimax",
  "compaction_provider": "minimax"
}
```

Leave a key empty (`""`) to use the global `llm_provider` for that phase.

### Scout loop limits by task type

Control how many loops the scout phase gets before handing off to work.
Only used when `scout_provider` is set:

```json
{
  "scout_loops": {
    "bug":     10,
    "feature": 20,
    "refactor": 25
  }
}
```

Defaults: `bug=15`, `feature=25`, `refactor=20`, `polish=15`, `art_pass=15`.

### Adaptive flat model routing

Configure the tool-based routing policy used in adaptive flat mode:

```json
{
  "loop_model_routing": {
    "enabled":         true,
    "strong_provider": "minimax",
    "fast_provider":   "athena"
  }
}
```

When a loop's tool calls were all read-only (`read_file`, `search_code`,
etc.), the next call uses the fast provider. When any write/commit/vision tool
was called, it uses the strong provider. If a tool type is unknown, defaults
to strong. Full rules: [adaptive-flat.md](adaptive-flat.md).

---

## Per-project overrides (`project_pipelines` in `config.json`)

The `project_pipelines` key lets you configure a specific project differently
from the rest of the swarm without touching global defaults.

```json
{
  "project_pipelines": {
    "my-game": {
      "bug":     ["scout", "work", "validate"],
      "feature": ["plan", "scout", "work", "validate"],
      "*":       ["scout", "work"]
    }
  }
}
```

The `"*"` key is a wildcard — it applies to any task type not explicitly listed.

### Per-project provider overrides

```json
{
  "project_pipelines": {
    "my-game": {
      "_work_provider": "athena",
      "_flat_provider": "minimax",
      "_pipeline_mode": "adaptive_flat"
    }
  }
}
```

Special keys (prefixed with `_`):

| Key | Description |
|-----|-------------|
| `_work_provider` | Provider for the work phase (overrides global `work_provider`) |
| `_flat_provider` | Provider for flat-loop mode (no phases) |
| `_pipeline_mode` | `"fixed"`, `"flat"` or `"phase"` turns adaptive flat off for this project; `"adaptive_flat"` keeps it on |
| `_phase_loop_limits` | Per-phase loop limit overrides (see below) |
| `_loop_model_routing` | Adaptive flat routing config for this project |

### Per-project phase loop limits

Limit how many loops each phase can run before being cut off. The first of
these that is set wins: task `metadata.phase_loop_limits`, the project's
`_phase_loop_limits`, global `phase_loop_limits_by_type.<task_type>`, then the
built-in defaults (`art_pass` work 300, `refactor` work 200):

```json
{
  "project_pipelines": {
    "my-game": {
      "_phase_loop_limits": {
        "plan":  15,
        "scout": 20,
        "work":  80
      }
    }
  }
}
```

---

## Per-task pipeline (at creation time)

Set the pipeline directly on a task when creating it. This is how the clone
system wires pipeline variants into A/B experiments — each cloned task gets
its pipeline baked into its metadata.

```bash
curl -X POST http://localhost:5001/api/tasks \
  -H "Content-Type: application/json" \
  -d '{
    "project":     "my-game",
    "type":        "bug",
    "description": "Fix the collision bug",
    "metadata": {
      "pipeline":      ["scout", "work", "validate"],
      "pipeline_mode": "phase"
    }
  }'
```

Task-level metadata keys:

| Key | Description |
|-----|-------------|
| `pipeline` | Explicit phase list, e.g. `["scout","work","validate"]`. Empty list `[]` = flat loop |
| `pipeline_mode` | `"fixed"`, `"flat"` or `"phase"` turns adaptive flat off for this task (needed for `pipeline` to take effect while `adaptive_flat` is on); `"adaptive_flat"` keeps it on |
| `flat_provider` | Provider when running flat (no phases) |
| `loop_model_routing` | Adaptive routing config merged with project/global routing |
| `phase_loop_limits` | Per-phase loop limits for this task only |

---

## Choosing a pipeline

| Situation | Recommended pipeline |
|-----------|---------------------|
| Bug, cause is clear | `["diagnose", "work", "validate"]` (default) |
| Bug, cause is ambiguous | `["plan", "diagnose", "work", "validate"]` |
| Feature (any size) | `["diagnose", "work", "validate"]` (default) — skipping diagnose causes hallucination |
| Refactor, scope is clear | `["plan", "scout", "work", "validate"]` (default) |
| Polish | `["work", "validate"]` (default) |
| Art pass | `["diagnose", "work", "validate"]` (default) — diagnose primes visual verification (v3c probe) |
| Cost-sensitive, mixed workload | `adaptive_flat` with `fast=athena`, `strong=minimax` |
| Speed test / cheap provider only | `[]` (flat) + `_flat_provider: "athena"` |
| A/B pipeline experiment | Use snapshot + clone with preset (see [snapshots-and-clones.md](snapshots-and-clones.md)) |

---

## Toggling adaptive flat

Adaptive flat is controlled by `"adaptive_flat"` in `config.json` (default `true`). Toggle it live without restarting:

```bash
# Disable globally
curl -X POST http://localhost:5001/api/adaptive-flat \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'

# Re-enable
curl -X POST http://localhost:5001/api/adaptive-flat \
  -H "Content-Type: application/json" \
  -d '{"enabled": true}'

# Check current state
curl http://localhost:5001/api/adaptive-flat
```

The change takes effect for the next agent spawned — running agents are not affected.

## Disabling adaptive flat (reverting to phase-based)

Adaptive flat is the current system default. To disable it globally and use
the phase pipelines instead, set `"adaptive_flat": false` (or use the toggle
above). Optional explicit pipelines then apply:

```json
{
  "adaptive_flat": false,
  "pipelines": {
    "bug":      ["diagnose", "work", "validate"],
    "feature":  ["diagnose", "work", "validate"],
    "refactor": ["plan", "scout", "work", "validate"]
  }
}
```

Explicit pipelines alone do not turn adaptive flat off. You can also disable
it for a single project:

```json
{
  "project_pipelines": {
    "my-game": {
      "_pipeline_mode": "fixed",
      "bug":     ["scout", "work", "validate"],
      "feature": ["plan", "scout", "work", "validate"]
    }
  }
}
```

---

## Related

- [Adaptive Flat](adaptive-flat.md) — deep dive into how the interception mechanism works, routing decisions, stats, and known limitations
- [Snapshots and Clones](snapshots-and-clones.md) — running pipeline A/B experiments across project clones
- [task-pipeline-architecture.md](task-pipeline-architecture.md) — original design rationale for the phase model
- `swarm_runner.py` `generate_task_script()` (around lines 1120–1270) — full resolution logic
- `swarm/model_routing.py` — adaptive flat routing policy implementation
