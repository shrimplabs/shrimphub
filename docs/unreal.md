# Unreal Engine projects

The swarm can build and test Unreal Engine 5.8 C++ games: agents write C++,
change assets through a live editor, compile, run automation tests, launch the
game for QA and package it. This page covers what a machine needs for that and
the `config.json` keys that control it.

Blueprint-only projects (no `Source/`) are not supported: there is nothing for
an agent to compile, so validation skips them.

## Prerequisites (the controller machine)

| Need | Why |
|------|-----|
| Unreal Engine 5.8 (Epic Games Launcher install) | Builds, the live editor, automation tests, local QA games, packaging |
| **macOS:** Xcode 26.1.x as a second Xcode | UE 5.8 rejects Xcode 26.4. Install an older Xcode next to the current one (e.g. `/Applications/Xcode-26.1.1.app`) and point `unreal_xcode_path` at it |
| **macOS, packaging only:** the Metal toolchain in that Xcode | Cooking for `SF_METAL_SM5` (M1/Intel Macs) needs it: `DEVELOPER_DIR=/Applications/Xcode-26.1.1.app/Contents/Developer xcodebuild -downloadComponent MetalToolchain` |
| 16 GB+ free RAM per concurrent build | Each editor-target build takes 8-16 GB; builds queue for a slot (`unreal_max_builds`) |
| ~3 GB RAM per live editor | Agents that edit assets get their own headless editor (`unreal_max_editors`) |

Engine discovery: `unreal_engine_path` (or env `UNREAL_ENGINE_PATH`) wins;
otherwise the launcher install matching the `.uproject`'s `EngineAssociation`,
else the newest one under `/Users/Shared/Epic Games` (macOS),
`C:/Program Files/Epic Games` (Windows) or `~/UnrealEngine`, `/opt/UnrealEngine`
(Linux).

Minimal macOS config:

```json
{
  "unreal_engine_path": "/Users/Shared/Epic Games/UE_5.8",
  "unreal_xcode_path": "/Applications/Xcode-26.1.1.app"
}
```

## Creating an Unreal project

Use the project wizard (dashboard chat or `POST /api/wizard/plan` +
`/api/wizard/create`) with `project_type: "unreal"`. It renders
`templates/unreal/` into the new repo:

- a blank UE 5.8 C++ game module (`Source/<Module>/`, editor and game targets);
- `Config/Default*.ini` targeting both `SF_METAL_SM5` and `SF_METAL_SM6` on Mac,
  and the Python editor scripting plugin enabled in the `.uproject`, so agents
  can change assets through editor scripts;
- `Plugins/SwarmQA/`, the Unreal implementation of the QA protocol (below).

The template has no game content. To bring an existing Unreal project under the
swarm instead, copy `templates/unreal/Plugins/SwarmQA/` into its `Plugins/`,
enable it in the `.uproject`, and register the project
(`swarm_register_project` or `POST /api/managed-projects`).

### SwarmQA

SwarmQA is the Unreal counterpart of the Godot `StateServer`/`TestHarness`
autoloads and speaks the same wire protocol
([`game_test_harness_spec.md`](game_test_harness_spec.md)):

- **StateServer** on `127.0.0.1:11009` (`-StatePort=N`): `state`,
  `screenshot_b64`, `input`, `press_button`, `a11y_tree`.
- **TestHarness** on `:11010` (`-HarnessPort=N`), only with `-TestHarness`.
- Both stay off in Shipping builds: a shipped game never opens a control port.

Implement `ISwarmQAStateProvider` on your game mode or game state to return the
fields QA agents and playthrough bots should check (`status`, scores, level...).
Fixes to the protocol must land in both the Godot autoloads and SwarmQA.

## What agents do with an Unreal project

| Step | How |
|------|-----|
| Validation after each task | Compiles the editor target (`<Project>Editor`, Development) with UnrealBuildTool. Only errors the agent introduced count ([baseline validation](../README.md#validation)) |
| Asset changes | `unreal_editor` tool: a headless editor per agent running UE 5.8's Model Context Protocol plugin, restricted to an allowlist of toolsets; edited assets must be declared and are file-locked. `unreal_edit_assets` runs a one-shot editor Python script instead |
| QA / playthrough bots | `launch_game` starts the game with SwarmQA listening; agents read its warnings and errors with `game_log()` |
| Timing | Every slot wait, compile, editor start and game launch is logged; `GET /api/unreal-timings?project=&hours=24` shows totals, median/p90 and the slowest tasks |

## Build slots and editors

| Key | Default | Description |
|-----|---------|-------------|
| `unreal_engine_path` | `""` | Engine root; default is auto-discovery (above) |
| `unreal_xcode_path` | `""` | Xcode.app for builds, exported as `DEVELOPER_DIR` (macOS) |
| `unreal_build_timeout` | `1800` | Seconds per editor-target build; also the longest wait for a build slot |
| `unreal_max_builds` | `1` | Local builds at once, across all Unreal projects and agents. Agents are not capped, only builds queue |
| `unreal_build_jobs` | `0` | UBT `-MaxParallelActions` per build; `0` = UBT decides. Lower it to fit two builds in RAM |
| `unreal_max_editors` | `2` | Live agent editors at once (ports 18100-18115) |
| `unreal_editor_idle_seconds` | `600` | A live editor stops after this long without a call; the next call starts a fresh one and tells the agent unsaved state was discarded |
| `unreal_crash_reporter_reap_minutes` | `10` | The monitor closes a crash reporter window left by a crashed run of a swarm project once it is this old; the crash report stays on disk. `0` = off |

The controller kills an agent's editor when the agent finishes. With
`sandbox_agents` on, the editor runs inside the agent's sandbox and can only
write to the agent's own worktree.

## Remote Linux build and QA worker (optional)

Compiles and QA games can move to a Linux machine with a GPU, so the controller
machine keeps its RAM for agents and editors. The controller rsyncs each
agent's working tree (uncommitted changes included, build outputs excluded) to
a per-slot directory on the worker and runs UnrealBuildTool there over SSH.
Each slot keeps its own `Intermediate/` and `Binaries/`, so builds stay
incremental. When the worker is unreachable (asleep, off the network) builds and
games fall back to the local machine.

Live agent editors always run locally, and remote builds never refresh the
local editor binaries, so the controller machine still needs the engine.

### Worker setup

1. **A dedicated build user** (e.g. `ubuild`) with no sudo. The controller logs
   in as this user with the operator's SSH key:
   ```bash
   sudo useradd -m ubuild
   sudo -u ubuild mkdir -p ~ubuild/.ssh
   # append the controller machine's public key:
   sudo -u ubuild tee -a ~ubuild/.ssh/authorized_keys < id_ed25519.pub
   ```
2. **SSH from the controller works non-interactively.** Connect once by hand so
   the host key lands in `known_hosts`; the controller uses `BatchMode=yes` and
   never answers prompts:
   ```bash
   ssh ubuild@build-worker true
   ```
3. **UE 5.8 for Linux** in the build user's home, at
   `~/UnrealEngine/UE_5.8` by default (a source build, or Epic's Linux binary
   release). It must be the same engine version as the controller's.
4. **`rsync`** on both machines.
5. **For remote QA: a Vulkan-capable GPU and driver.** Games run with
   `-RenderOffScreen`, so no display or login session is needed. An 8 GB card
   runs one game; stop other GPU users (local LLM servers and the like) first,
   or the game dies at startup with a Vulkan `LowLevelFatalError` in
   `VulkanMemory.cpp`.

### Worker config

```json
{
  "unreal_build_host": "ubuild@build-worker",
  "unreal_remote_workspace": "swarm-builds",
  "unreal_remote_engine_path": "UnrealEngine/UE_5.8",
  "unreal_remote_max_builds": 2,
  "unreal_remote_qa": true
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `unreal_build_host` | `""` | SSH target of the worker. Empty = remote builds off |
| `unreal_remote_workspace` | `"swarm-builds"` | Build root on the worker, relative to the remote home |
| `unreal_remote_engine_path` | `"UnrealEngine/UE_5.8"` | Engine root on the worker, relative to the remote home |
| `unreal_remote_max_builds` | `2` | Concurrent builds on the worker (slots are held on the controller) |
| `unreal_remote_qa` | `true` | Run QA agents' games on the worker's GPU |

### Remote QA games

Agents never SSH anywhere. `launch_game` asks the controller
(`POST /api/projects/<project>/qa-game`), which syncs the build, starts the game
on the worker and tunnels its StateServer and TestHarness ports back to
`127.0.0.1` on the controller, so agent tools and bots talk to it as if it were
local. One game per project at a time: an agent whose project's game belongs
to another live agent waits up to 10 minutes for it, then gets a "busy" result
(not a crash) and carries on without it. A dead agent's game is reclaimed.

A playthrough bot started from `run_command` launches its own local game
unless it is given `--no-launch --port <port>` of a tool-launched game.

## Packaging

### macOS

```bash
.venv/bin/python tools/package_unreal.py ~/workspace/<project> --out /tmp/pkg [--name Team_Game]
```

It refreshes stale editor binaries, runs `BuildCookRun` (build, cook, stage,
pak, package, archive) under a build slot, zips the result, checks it against a
1 GB limit, then launches the packaged app off-screen and waits for SwarmQA to
answer. It exits 0 only if every step passed. Keep `SF_METAL_SM5` in the
project's `TargetedRHIs` (the template does): UE 5.8 runs SM6 only on Apple M2
and newer, so an SM6-only package quits on M1 and Intel Macs.

### Linux and Windows

Run `BuildCookRun` on a machine of the target platform, e.g. on the Linux
worker:

```bash
~/UnrealEngine/UE_5.8/Engine/Build/BatchFiles/RunUAT.sh BuildCookRun \
  -project=$HOME/packaging/<Project>/<Project>.uproject -platform=Linux \
  -clientconfig=Shipping -build -cook -stage -pak -package -archive \
  -archivedirectory=$HOME/packaging/out/<Project> -nop4 -utf8output -unattended
```

On Windows use `RunUAT.bat` and `-platform=Win64`. Keep game code MSVC-clean if
it is developed on macOS or Linux. SwarmQA is off in Shipping builds, so
smoke-test a Development package if you want the StateServer check.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| UBT refuses the Xcode version | Set `unreal_xcode_path` to Xcode 26.1.x |
| Builds wait minutes for a slot | Raise `unreal_max_builds` (lower `unreal_build_jobs` to fit RAM) or add a remote worker |
| `Remote build host unreachable -- building locally` | `ssh <unreal_build_host> true` from the controller must succeed without a prompt |
| Remote QA game exits immediately, Vulkan out of memory | Free the worker's GPU (other processes holding VRAM) |
| Packaged Mac app quits with `SF_METAL_SM5 was not cooked` | Install the Metal toolchain in the build Xcode and repackage |
| Packaged game crashes where the editor does not | Cooked-only code paths; read the packaged game's log from the smoke test |
