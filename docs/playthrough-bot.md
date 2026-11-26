# Playthrough Bot

A deterministic, zero-LLM completion bot system for Godot games. An agent
writes a small per-project bot script; the bot then plays the game
start-to-finish using only structured state and real coordinate-based clicks,
with no LLM or vision calls in its decision loop.

---

## Why it exists

Two problems with vision-based QA that playthrough bots solve:

1. **Dead signal connections are invisible to `press_button`.** StateServer's
   `press_button` command fires `button.emit_signal("pressed")` directly,
   bypassing Godot's real input pipeline. A button whose signal connection
   silently failed to bind looks functional to QA agents — but is dead to a
   real player's mouse click. A bot using real coordinate injection
   (`Input.parse_input_event`) catches this: a real click on a dead button
   produces no state change, which the stuck detector reports as a failure.

2. **Vision QA is slow and capped.** Every QA action round-trips through an
   LLM + vision model call. `qa_max_cycles` (default 3) limits how far a
   session plays before giving up. A bot runs at native game speed with no
   inference-latency bottleneck.

---

## Architecture

```
swarm/tools/playthrough_kit.py      Genre-agnostic scaffold (shared, zero game logic)
tests/playthrough_bot.py            Per-project bot (written by a swarm agent)
prompts/playthrough_bot.yaml        Agent prompt for building per-project bots
```

**The key invariant**: `playthrough_kit.py` contains zero game-specific logic
— no genre names, no "shooter/puzzle" branches, no assumptions about
`get_game_state()` shape. Verify with:
```bash
grep -in "void\|patrol\|shooter\|puzzle\|platformer" swarm/tools/playthrough_kit.py
```
Only doc-comment hits are acceptable. All game-specific logic lives in the
project's own `tests/playthrough_bot.py`.

---

## How it works

1. A `playthrough_bot` swarm task is created for a game project
2. An agent reads `GAME_DESIGN.md`, studies `get_game_state()`, and writes
   `tests/playthrough_bot.py` in the game repo
3. The bot imports `playthrough_kit` for the shared scaffold and supplies:
   - `decide(state, a11y, history) -> Action` — project-specific decision logic
   - `MILESTONES` — ordered ladder of completion predicates (recommended)
   - optionally `is_complete(state) -> bool` for simple single-screen games
4. The task is only marked `completed` after the agent actually runs the bot
   through `run_command`, the kit prints `✓ PASSED:`, and its
   `PLAYTHROUGH_RESULT:` receipt has `status=success`, `outcome=complete`,
   `progress.completed=true` and non-empty `progress.agency_evidence` — bare
   `TASK_COMPLETE` without a real bot invocation is rejected

---

## Writing a per-project bot

Agents follow `prompts/playthrough_bot.yaml`. The resulting
`tests/playthrough_bot.py` looks like:

```python
from swarm.tools.playthrough_kit import run_bot_cli, Action, Milestone

# Ordered completion milestones — last one is the win condition
MILESTONES = [
    Milestone("menu_passed",    lambda s: s.get("game_state", {}).get("scene") == "game"),
    Milestone("reached_wave_3", lambda s: s.get("game_state", {}).get("wave", 0) >= 3),
    Milestone("boss_killed",    lambda s: s.get("game_state", {}).get("boss_hp", 1) == 0),
    Milestone("victory",        lambda s: s.get("game_state", {}).get("status") == "victory"),
]

def decide(state, a11y, history):
    """Return an Action based on current game state and a11y tree."""
    gs = state.get("game_state", {})
    tree = a11y.get("a11y_tree", [])

    # Example: click the first visible button labelled "Play" or "Start"
    for node in tree:
        if node.get("visible") and any(w in node.get("label","") for w in ("Play","Start")):
            x, y = node["bounds"][0] + node["bounds"][2]//2, node["bounds"][1] + node["bounds"][3]//2
            return Action(kind="click", x=x, y=y)

    return Action(kind="wait", seconds=0.2)

if __name__ == "__main__":
    run_bot_cli(decide, milestones=MILESTONES)
```

### Action types

`Action` is a dataclass; `kind` picks what it does. The common ones:

| Action | Description |
|--------|-------------|
| `Action(kind="click", x=.., y=..)` | Real coordinate click via `Input.parse_input_event` |
| `Action(kind="click_label", label="start")` | Click by `qa_label` or node label (resolves coords via a11y tree) |
| `Action(kind="key", key="space", duration=0.2)` | Inject a keypress |
| `Action(kind="key_combo", keys=["a", "space"])` | Several keys together |
| `Action(kind="hold", action="move_right", duration=0.5)` | Hold an input action |
| `Action(kind="wait", seconds=..)` | Pause |
| `Action(kind="noop")` | Do nothing this tick |

Also: `right_click`, `drag`, `type_text`, `persistent_press`,
`persistent_release`. `seconds` is in game-seconds; the kit divides it by
`--time-scale` before sleeping.

### Milestone ladder

The milestone ladder gives the stuck detector a monotone progress signal. A
run that advances no milestone for N game-seconds is reported as stuck
(regardless of visual churn). The receipt records the furthest milestone
reached, making `"reached_wave_3, failed at boss_killed"` a richer failure
report than `"GAME_OVER"`.

For simple single-screen arcade games, `is_complete(state) -> bool` is
sufficient instead of a ladder.

---

## Running a bot manually

```bash
# From the game project directory (the kit launches the game)
python3 tests/playthrough_bot.py --project-path .

# Fast-forward at 4× game speed
python3 tests/playthrough_bot.py --project-path . --time-scale 4

# Give up after 600 wall-clock seconds (default 300)
python3 tests/playthrough_bot.py --project-path . --timeout 600

# Attach to a game that is already running on a given port
python3 tests/playthrough_bot.py --no-launch --port 11009
```

Other flags: `--max-ticks` (default 2000), `--stuck-window`,
`--milestone-stuck-seconds`, `--out-dir` (default `/tmp/playthrough_bot`),
`--record` (MP4, needs ffmpeg).

Exit codes: `0` = passed (all milestones reached), `1` = failed or stuck.

Output:
- a `PLAYTHROUGH_RESULT: {...}` line on stdout — the receipt: status,
  outcome, reason, time-scale, progress, furthest milestone, milestones fired
- `<out-dir>/playthrough_trace.jsonl` — tick-by-tick state log
- on failure, `<out-dir>/failure_context.json` (and `failure_screenshot.png`)

For `playthrough_bot` tasks the controller copies the trace and receipt to
`data/playthrough_artifacts/<task>/<agent>/` when the agent finishes.

---

## Stuck detection

In milestone mode the kit tracks game-time between milestone advances. If no
milestone fires within `--milestone-stuck-seconds` game-seconds (default 60),
the run is aborted as stuck. Without milestones it fingerprints the state
instead: `--stuck-window` ticks (default 30) with no state change is stuck.
Either way it writes `failure_context.json` with the last 50 ticks.

This fires on both real stuck states (bot is looping on the same action) and
bugs (game froze, transition never completed, state never updated).

---

## Wiring into closure

Once a bot reliably completes a full playthrough, wire it into the project's
closure spec as a `smoke_checks` / `critical_flows` entry. The existing
`type: "command"` dispatch in `swarm/closure/verification.py` already handles
bot exit codes — no changes to closure core needed.

```python
# In swarm/closure/project_seeds.py, add to the project's seed:
{
    "id": "playthrough_complete",
    "type": "command",
    "command": "python3 tests/playthrough_bot.py --project-path . --time-scale 4",
    "description": "Bot completes full game without getting stuck",
}
```

Do not add to closure until the bot has demonstrated a full playthrough (all
milestones reached, not just an early GAME_OVER).

---

## Task type reference

| Field | Value |
|-------|-------|
| Task type | `playthrough_bot` |
| Priority | 70 when auto-spawned |
| Prompt | `prompts/playthrough_bot.yaml` |
| Escalation | `on_exhaust: "research"` (research feeder, like bug/feature) |
| Completion guard | Requires `✓ PASSED:` and a complete receipt from a real `run_command` invocation |
| Auto-scheduled | With `playthrough_auto_enabled: true` (default off): after a QA task (`qa`, `harness_qa`, `hybrid_qa`, `scenario_qa`) completes on a game project with no playthrough bot task pending (`swarm/agent_auto_tasks.py::auto_spawn_playthrough_task`) |
| Balance check | A bot chain that stops improving gets a `balance-check-*` task (`swarm/balance_check.py`; see CLAUDE.md) |

---

## Open items (as of v0.3.0)

- **Full end-to-end completion not yet demonstrated** on a non-trivial game.
  Early GAME_OVER (losing quickly) satisfies the task guard but is not a
  meaningful playthrough. The run-12 baseline (`void-patrol-bot-proof-run12`)
  is the intended test subject — paused until a full victory trace is produced.
- **Closure wiring** (above) blocked on the above.
- **Spawn-refusal 500 bug** (minor, pre-existing): `POST /api/spawn` against a
  project whose only pending task is already `in_progress` returns HTTP 500
  instead of a clean 409. See `swarm/agent_lifecycle.py:247`.

---

## Key files

```
swarm/tools/playthrough_kit.py           Shared scaffold (~920 lines)
prompts/playthrough_bot.yaml             Agent prompt
swarm/agent_runtime.py                   TASK_TYPE dispatch (grep PLAYTHROUGH_BOT)
swarm/agent_recovery.py                  Escalation policy
swarm/agent_auto_tasks.py                Auto-spawn after QA
swarm/agent_finish.py                    Receipt check and artifact capture
templates/godot/check_scripts.gd         Connection-binding validator (Part 1)
docs/playthrough-bot-design-plan.md      Original implementation design
docs/handoff-playthrough-bot-2026-07-05.md  Post-build handoff and open items
```
