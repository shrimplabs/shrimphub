# Game Test Harness — Protocol Specification

Generic protocol for synchronous AI-driven testing of real-time Godot games.
Games implement the checkpoint interface; the swarm uses it uniformly.

Two complementary servers run in the game process:

- **Port 11009 — StateServer**: continuous polling, screenshots, input injection
- **Port 11010 — TestHarness**: synchronous checkpoint handshake for deterministic QA

---

## StateServer (port 11009)

Used by `qa` and `art_pass` agents. Provides live access to the running game
without pausing it.

### Setup

1. Copy `templates/godot/autoload/state_server.gd` into your project — never write from scratch
2. Register it in `project.godot`:
   ```ini
   [autoload]
   StateServer="res://autoload/state_server.gd"
   ```
3. The server starts automatically on port 11009 when the game runs

### Commands (send JSON over TCP, receive JSON response)

| Command | Response |
|---------|----------|
| `{"command":"state"}` | Full scene tree + `game_state` dict |
| `{"command":"screenshot_b64"}` | `{"image_base64":"<png>"}` |
| `{"command":"input","type":"click","x":N,"y":N}` | Inject mouse click |
| `{"command":"input","type":"action","action":"ui_accept"}` | Inject Godot action |
| `{"command":"input","type":"drag","x1":N,"y1":N,"x2":N,"y2":N,"duration":S}` | Drag over `duration` seconds of wall-clock time; the reply comes after the button is released |
| `{"command":"press_button","id":"start"}` | Fire button by `qa_label` or node name. Fires even when the button is hidden or disabled; the reply then carries `button_hidden` / `button_disabled` and a `note` |
| `{"command":"a11y_tree"}` | Flat list of the interactive elements a player can see (a control inside a hidden parent is left out) |
| `{"command":"persistent_press","action":"move_right"}` / `persistent_release` | Hold an input action (`Input.action_press`) until released -- for games that read `is_action_pressed` every physics frame. Unknown action: `{"error":"input action not found: ..."}` |
| `{"command":"set_time_scale","scale":4.0}` | Run the game at `scale`× (`Engine.time_scale`, clamped to 0.1-10). Reply: `{"ok":true,"time_scale":<applied>}`. The playthrough kit divides its waits by the applied value and falls back to 1.0× when the reply has none |

A client has 1 second after connecting to send its command. Only a client that
sends nothing in that time is treated as a bare connect and answered with
`state`. (A shorter wait drops commands on a loaded machine or through an ssh
tunnel: the client gets a state reply and its command is never run.)

### `state` response shape

```json
{
  "timestamp": 1712345678.0,
  "paused": false,
  "in_checkpoint": false,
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

`game_state` is populated only if the root scene implements
`get_game_state() -> Dictionary`. Implement this for domain-specific assertions
(score, lives, level, player state, etc.).

### `a11y_tree` response shape

```json
{
  "a11y_tree": [
    {"role": "button", "label": "Start Game", "path": "/root/Main/StartButton", "bounds": [375, 285, 150, 50], "visible": true},
    {"role": "label",  "label": "Score: 0",   "path": "/root/Main/ScoreLabel",  "bounds": [10, 10, 100, 20],  "visible": true}
  ]
}
```

Roles: `button`, `label`, `input`, `progressbar`, `slider`, `listbox`, `widget`.
Label priority: `qa_label` metadata → `node.text` → `node.name`.

### Tagging nodes for reliable button targeting

```gdscript
# In your scene _ready():
$PlayButton.set_meta("qa_label", "play")
$MenuButton.set_meta("qa_label", "menu")
```

Then agents can call `press_button{"id":"play"}` regardless of internal node name.

### Click injection note

Clicks are injected via `Input.parse_input_event` — **not** via window focus
calls. This works regardless of screen lock. Never add `grab_focus()` or
`window_move_to_foreground()` to the click path.

---

## TestHarness (port 11010)

Used by `harness_qa` agents. Pauses the game at discrete checkpoints and
waits for the agent to send an action before resuming. Fully deterministic —
no vision model needed.

### Setup

1. Copy `templates/godot/autoload/test_harness.gd` into your project
2. Register it in `project.godot`:
   ```ini
   [autoload]
   TestHarness="res://autoload/test_harness.gd"
   ```
3. In your game code, call `TestHarness.checkpoint(state_dict)` at each
   stable, testable state

### Game-side contract

```gdscript
# In your game scene:
func _ready():
    await TestHarness.checkpoint({"scene": "main_menu", "buttons_visible": true})
    # game pauses here until harness_step() is called

func _on_play_pressed():
    await TestHarness.checkpoint({"scene": "gameplay", "score": 0, "lives": 3})
    # pauses again
```

`checkpoint()` blocks until the external controller sends an action. The
state dict is sent to the agent as the checkpoint payload.

### Agent-side tools

| Tool | Description |
|------|-------------|
| `harness_step(action)` | Send action to resume from current checkpoint; returns next checkpoint state |
| `harness_poll_state()` | Poll current game state via StateServer (port 11009) |
| `harness_inject(command)` | Send a StateServer command (click, action, press_button) |
| `launch_game(project_path, args=["--test-harness"])` | Launch game in headless test mode |

### Typical harness_qa flow

```python
# Agent receives task: "verify main menu loads and game starts"
launch_game(project_path, args=["--test-harness"])

# Wait for first checkpoint
state = harness_step({"action": "none"})
# state == {"scene": "main_menu", "buttons_visible": true}
assert state["scene"] == "main_menu"

# Click Play via StateServer
harness_inject({"command": "press_button", "id": "play"})

# Advance to next checkpoint
state = harness_step({"action": "none"})
# state == {"scene": "gameplay", "score": 0, "lives": 3}
assert state["lives"] == 3
```

### Checkpoint protocol (TCP, port 11010)

The TestHarness server listens on port 11010. The handshake per checkpoint:

1. Game calls `checkpoint(state_dict)` → server sends `state_dict` as JSON
2. Controller (agent) receives JSON, inspects state
3. Controller sends JSON action: `{"action": "continue"}` or `{"action": "fail", "reason": "..."}`
4. Game resumes (or marks test failed and halts)

A `{"type":"screenshot"}` request is not an action. Sent at a checkpoint, it is
answered with `{"image_base64": ...}` as a second line on the same connection
and the game stays at the checkpoint; the next client is sent the checkpoint
state again. In the navigation phase (no checkpoint pending) the harness waits
up to 1 second for the client's command, then answers `{"status":"navigating"}`.

### What a checkpoint means for StateServer commands

The game is paused from `checkpoint()` until the controller's action arrives
(and goes back to whatever pause state it had before). StateServer keeps
answering, so the replies say where the game is:

- `state` has `paused` (the game is paused, by anyone) and `in_checkpoint`
  (the TestHarness is holding it). `harness_poll_state` adds a `note` when
  `in_checkpoint` is true.
- `input` and `play_macro` at a checkpoint still reply `ok`, with
  `in_checkpoint: true` and a `note`: a paused game does not run gameplay
  input, so the event is most likely dropped. Release the checkpoint with
  `harness_step`, then send the input again.
- `press_button` at a checkpoint fires the handler and replies with
  `in_checkpoint: true` and a `note`: nothing advances until `harness_step`.

Without these fields a dropped key press looks like "the game ignored my
input" and gets filed as a game bug (Switchyard, 2026-11-17: "Space does not
retry after defeat" was the harness holding the game paused).

### Harness client rules (`swarm/qa_tools.py`)

- A harness tool connects to its own game's harness port only. It never falls
  back to neighbouring ports: with several agents running games side by side
  those belong to other agents' games.
- `harness_launch_game` starts the game with a renderer (sound on the Dummy
  driver) so screenshots have pixels, also with the screen locked, and falls back to
  `--headless` only when no display is available; a headless game answers
  screenshot requests with an error that says so.
- The game's stdout/stderr go to `/tmp/godot-harness-<project>-<state_port>.log`
  (returned as `log`), not to a pipe nobody reads: a game that prints more than
  the pipe buffer holds would stall.

---

## Python client layer

The wire protocol above is consumed through one canonical Python client, not
duplicated per-tool (roadmap #10, converged 2026-09-11 — this used to be a
second, hand-rolled TCP client in `qa_tools.py` plus a duplicated a11y-label
matcher in `playthrough_kit.py`; both now delegate to the same code):

- **`swarm.tools.scenario_qa.StateServerClient`** — the TCP client. Every
  consumer (`qa_tools.py`, `scenario_qa.py`'s own scenario executor,
  `playthrough_kit.py`) either instantiates this directly or delegates to it.
  Methods: `send(command, timeout=None)`, `ping()`, `wait_ready()`,
  `get_state()`, `screenshot_b64()`, `press_button(id)`, `play_macro(actions)`,
  `a11y_tree()`.
- **`swarm.tools.observe_common`** — pure-function helpers with no TCP
  dependency:
  - `screen_to_viewport(x, y, window)` / `viewport_to_screen(vx, vy, window)`
    — OS-screen ↔ game-viewport coordinate conversion, parameterized on a
    window-geometry dict (`{x, y, pixel_ratio}` or `{x, y, viewport_w, w}`).
  - `resolve_image_coords_from_model(raw_x, raw_y, img_w, img_h, provider_name, raw_text)`
    — maps a vision model's reported coordinates into image pixels, handling
    the 0–1000-normalized-vs-raw-pixel ambiguity different providers exhibit.
  - `match_a11y_element(a11y_tree, description, mode, require_visible)` —
    finds the best-matching element in an `a11y_tree` response.
    `mode="scored"` is a weighted match (exact/substring/token-overlap plus a
    role bonus) used by `qa_tools.py`'s LLM-driven `click_element`, which has
    a vision fallback if grounding misses. `mode="substring"` is a simpler
    first-match-wins search used by `playthrough_kit.py`'s deterministic
    bots, which have **no** LLM fallback — do not switch it to `"scored"`
    without re-validating bot behavior, since tightening or loosening the
    match changes what a zero-LLM-in-loop bot can click.

Each caller owns its own *click strategy* on top of a match
(`press_button` by node path vs. clicking the bounds centroid) — only the
*matching* logic is shared.

---

## QA agent types

| Type | Port | Vision model | Deterministic | Use when |
|------|------|-------------|---------------|----------|
| `qa` | 11009 | Yes | No | Free-play exploration, visual validation |
| `harness_qa` | 11009 + 11010 | No | Yes | Scripted flows, regression testing |
| `hybrid_qa` | 11009 + 11010 | Yes | Partial | Both structured checkpoints and visual checks |
| `scenario_qa` | 11009 | No | Yes | Replay compiled JSON scenario files |

---

## Implementation status

| Component | File | Port | Status |
|-----------|------|------|--------|
| StateServer | `templates/godot/autoload/state_server.gd` | 11009 | Implemented |
| TestHarness | `templates/godot/autoload/test_harness.gd` | 11010 | Implemented |
| TCP client | `swarm/tools/scenario_qa.py::StateServerClient` | — | Implemented (canonical) |
| Coordinate/a11y helpers | `swarm/tools/observe_common.py` | — | Implemented (canonical) |
| Agent tools | `swarm/qa_tools.py` | — | Implemented |
| Scenario replayer | `swarm/tools/scenario_qa.py` | — | Implemented |
| Playthrough bots | `swarm/tools/playthrough_kit.py` | — | Implemented |
| `qa` prompt | `prompts/qa.yaml` | — | Implemented |
| `harness_qa` prompt | `prompts/harness_qa.yaml` | — | Implemented |

The `game-harness` research project (separate repo,
`game-harness/`) consumes this
same canonical protocol and client layer directly — its tooling
(`tools/qa_probe.py`, `tools/game_harness.py`) lives in this repo's `tools/`
directory and imports `swarm.qa_tools`. It no longer carries its own
Godot-side StateServer implementation (an early, diverged fork was removed
2026-09-11 once confirmed unused).

---

## Minimum game requirements for QA to work

**Required (any structured state reads):**
- Register `StateServer` autoload in `project.godot`

**Recommended (meaningful state assertions):**
- Implement `get_game_state() -> Dictionary` on the root scene

**Optional (label-based button targeting without coordinates):**
- Tag interactive nodes with `set_meta("qa_label", "...")`

**For `harness_qa`:**
- Register `TestHarness` autoload in `project.godot`
- Call `await TestHarness.checkpoint(state_dict)` at each stable state

## Unreal Engine (SwarmQA plugin)

Unreal projects get the same protocol from `templates/unreal/Plugins/SwarmQA`
(a game-instance subsystem, C++), so `qa_tools`, `scenario_qa`, harness tools
and `playthrough_kit` drive Unreal games unchanged. `launch_game` /
`harness_launch_game` detect a `.uproject` and start
`UnrealEditor <project> -game -StatePort=N -HarnessPort=M [-TestHarness] [-RenderOffScreen]`.

| Godot | Unreal |
|-------|--------|
| `StateServer` autoload | `USwarmQASubsystem` (Development/Debug builds only; compiled out of Shipping) |
| root scene `get_game_state()` | `ISwarmQAStateProvider::GetQAStateJson` on GameMode / GameState / PlayerController / Pawn |
| `node.set_meta("qa_label", ...)` | `USwarmQASubsystem::SetQALabel(ctx, Widget, "play")`; actors: tag `qa:play` |
| `await TestHarness.checkpoint(d)` | `QA->Checkpoint(State, Callback)`; Blueprint node "SwarmQA Checkpoint" |
| scene tree (Node/Control) | `scene_tree`: `/root/<Level>/<Actor>` (world `position` [x,y,z]) and `/root/UI/...` (UMG, pixel `bounds`) |
| InputMap actions | Enhanced Input actions `IA_<name>` (or key names: `space`, `w`, `ui_accept` -> Enter) |
| `goto_scene res://...` | `goto_scene` with a map name/path (`OpenLevel`) |

Coordinates for `input`, `a11y_tree` bounds and screenshots are all game
viewport pixels. Clicks and keys go through Slate (hit-tested like a real
player); gameplay keys move focus back to the game viewport the way a player
clicking into the game does, `ui_*` keys keep widget focus for menu navigation.
Extra fields in `state`: `engine: "unreal"`, `level`, `time_scale`.

The checkpoint and timing rules above hold for the plugin too: `paused` /
`in_checkpoint` in `state`, the `in_checkpoint` note on `input`, `play_macro`
and `press_button`, `button_hidden` / `button_disabled` on `press_button`, the
screenshot at a checkpoint as a second line, the 1 second command wait on both
ports, and the drag reply after release. While paused, Unreal runs only input
bindings marked to execute when paused and UMG buttons, so a key sent at a
checkpoint does nothing (checked on Lantern Keeper, 2026-11-17: `W` at a
checkpoint left the player where it was; the same key after `harness_step`
moved it).

Unreal-only command `{"command":"navigation"}` (agent tool `game_navigation`):
read-only navigation diagnostics for the live game world -- what "show
navigation" and the Gameplay Debugger show a human, as JSON. The reply has
`navigation_system`, `build_in_progress`, `bounds` (`min`/`max`), `nav_data`
(`active_tiles`, `runtime_generation`, `agent_radius`/`agent_height`),
`ai_agents` (each AI pawn's `position`, `speed`, `move_status`
idle/waiting/paused/moving, `has_path`, `path_points`, `next_target`,
`navmesh_projection`) and `problems`: plain-language findings (empty navmesh,
AI off the mesh, AI "moving" at ~0 speed). Optional `"project": [[x,y,z],...]`
returns `projections`; `"path": {"from": [x,y,z] | "<actor>", "to": ...}`
returns `valid`, `partial`, `length`, `points`. `"extent": [x,y,z]` sets the
projection box (default 100,100,250). It answers in the game world on purpose:
the editor rebuilds navigation itself, so editor checks hide runtime nav bugs.

### Remote GPU QA (Unreal)

With `unreal_build_host` set, a QA agent's `launch_game()` asks the controller
(`POST /api/projects/<project>/qa-game {"action":"launch","harness":bool}`) to
sync the project to `<worker>:~/swarm-builds/<project>/qa`, build the editor
target, start the game with `-game -RenderOffScreen` on the worker GPU, and
forward the StateServer/TestHarness ports to this machine with `ssh -N -L`.
The game binds 127.0.0.1 on the worker, so only the tunnel reaches it. All
Python clients then use the forwarded local ports unchanged. `kill_game()`
sends `{"action":"stop"}`, which kills the remote game and the tunnel.

