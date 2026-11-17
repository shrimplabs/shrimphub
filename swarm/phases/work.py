"""
Work Phase

Uses the main model to implement changes. Receives the plan and scout report
from TaskState and has full tool access including writes, git commit, etc.

Runs a tool loop similar to the existing agent_runtime loop but scoped to
the implementation step only -- no planning, no validation.
"""

from __future__ import annotations

import collections
import json
import re
from pathlib import Path

import yaml

from swarm import balance_check as _balance
from swarm.tools import blocked as _blocked_tool
from swarm.pipeline import Phase, TaskState, format_tool_result, register_phase
from swarm.tool_dispatch import execute_tool, validate_tool_call
from swarm.runtime_helpers import _take_operator_hint
from swarm.llm_utils import call_llm, parse_tool_calls
from swarm.agent_loop_helpers import (
    compact_conversation,
    StallDetector,
    ProgressMonitor,
    record_attempt_notes,
    record_closing_summary,
    build_wrap_up_message,
    spawn_continuation_task,
)
from swarm.runtime_config import _get_compaction_threshold


from swarm.constants import WORK_MAX_LOOPS as _MAX_WORK_LOOPS
from swarm.meta_investigation import _run_meta_investigation

_WORK_SYSTEM = """\
You are a software engineer implementing a specific change.
A plan and scout phase have already been completed. Their findings are in your conversation history.
The scout summary describes files but does not contain their full current text. Before patching, use
read_file_range to get the exact lines you are about to modify -- but do NOT re-explore the codebase or
re-derive what scout already identified. Read only what you are about to change.
Implement the change, commit it, and output WORK_COMPLETE.

To call a tool, output EXACTLY this format (no markdown, no explanation before/after):
[TOOL_CALL]{"tool": "read_file", "args": {"path": "/absolute/path/to/file"}}[/TOOL_CALL]

Available tools:
- read_file(path) -- read a file
- read_file_range(path, start_line, end_line) -- read part of a file
- list_files(path) -- list directory contents
- search_code(query) -- search code
- write_file(path, content) -- write/overwrite a file (max ~12KB; use append_file for larger files)
- patch_file(path, old, new) -- replace a string in a file (preferred for editing existing files)
- append_file(path, content) -- append to a file (use this for large new files: write_file a small header, then append_file the rest in chunks)
- run_command(command, timeout) -- run a shell command
- run_python(code, timeout) -- run a Python snippet (use this instead of trying to invoke python/perl via shell)
- git_commit(message, files) -- commit changes
- git_sync(strategy) -- fetch origin and merge its default branch into yours (resolve conflicts, then git_commit)
- broadcast_read(tail) -- read recent coordination messages from other agents on this project
- broadcast_write(message) -- post a one-line claim/handoff to other agents (required before your first edit while sibling tasks are active)
- launch_game(project_path) -- launch a Godot game for live verification
- get_game_state(command) -- read live state from the running game; use command="screenshot_b64" for renderer screenshots
- game_input(type, ...) -- send input to the running game via StateServer: type="key" key="escape"; type="action" action="ui_accept"; type="click" x y; type="press_button" id="play" (never use nc/sockets)
- take_screenshot(filename) -- save a screenshot after launch_game
- screenshot_burst(filename_prefix, count, interval) -- capture multiple screenshots
- vision_query(image_path, question, model) -- analyze screenshots with the configured vision model
- kill_game() -- stop the launched game (pkill/killall are blocked)
- report_controller_issue(summary, details) -- you work through the swarm controller (these tools, the task system); if it seems to have a real bug, report it here and carry on -- do not import or patch its code
- report_blocked(done, not_done, why) -- the honest ending when part of the task cannot be done from here (it names a tool, service, file or credential you do not have and cannot reasonably make): finish and commit what you can, then call this. It ends your run; the task is held for a person instead of being marked complete or failed

When done, output: WORK_COMPLETE
WORK_COMPLETE means the whole task was done as written. If a step could not be done, do not build a
stand-in for the missing piece or invent its result -- call report_blocked. That is an accepted ending, not a failure.

IMPORTANT: Every action must use the [TOOL_CALL] format above. Never describe what you would do -- always output the tool call directly.
"""


_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"

# Unreal projects get the asset tool and engine rules appended to the work
# system prompt; the base tool list above is engine-neutral/Godot-flavoured.
_UNREAL_WORK_ADDENDUM = """\

UNREAL ENGINE PROJECT -- extra tool (a TOOL CALL like the others, NOT a shell command; do not search for it):
- unreal_edit_assets(script, assets) -- run a headless-editor Python script (the `unreal` module) that creates or changes .uasset/.umap files. `assets` lists EVERY asset it creates or modifies as /Game/... package paths. Example:
[TOOL_CALL]{"tool": "unreal_edit_assets", "args": {"script": "import unreal\\nat = unreal.AssetToolsHelpers.get_asset_tools()\\n...", "assets": ["/Game/Input/IA_Move"]}}[/TOOL_CALL]
  To inspect without changing anything, pass "assets": []. Everything the script prints (print / unreal.log) comes back in script_output.
- unreal_editor_tools(toolset?) -- list the live editor's toolsets (scene, actors, object properties, assets, Blueprints, UMG widgets, automation tests, logs), or pass one toolset name to get its tools and input schemas. The first call starts your own editor (about 30 s); after that every call takes well under a second.
- unreal_editor(toolset, tool, arguments, assets?) -- call one tool on that editor, e.g.
[TOOL_CALL]{"tool": "unreal_editor", "args": {"toolset": "AutomationTestToolset.AutomationTestToolset", "tool": "RunTestsByFilter", "arguments": {"filterExpression": "MyGame"}}}[/TOOL_CALL]
  Pass EVERY parameter in the tool's schema, even ones described as optional ("" or [] when unused); object references are {"refPath": "/Game/Maps/L_Main.L_Main:PersistentLevel.Actor_0"}. A tool that changes anything needs every asset it touches in "assets" (/Game/... paths) before it saves. Prefer it over unreal_edit_assets for inspecting levels/actors/properties, running automation tests and small edits; keep unreal_edit_assets for imports and long scripted edits.
- unreal_build() -- compile the editor target and get the errors back. The ONLY way to check that C++ compiles; never run Build.sh / UnrealBuildTool yourself. Call it when your change is complete; fix the errors it reports and call it again until it succeeds.
launch_game / get_game_state / game_input work for Unreal games too (SwarmQA plugin).
- game_log() -- warnings/errors of the last game run (yours, else the project's last QA game), deduplicated with engine noise removed. Read it first for bugs found in the running game; never ssh / nc / ~/Library/Logs for logs.
- game_navigation(project?, path?, extent?) -- after launch_game: navigation diagnostics from the RUNNING game (navmesh tiles, every AI's move status/speed/path, and "problems" in plain language). Optional "project": [[x,y,z],...] projects points onto the navmesh; "path": {"from": [x,y,z] or "<actor>", "to": ...} tests a path. Use it for any AI-movement or pathing bug: the editor rebuilds navigation itself, so editor-side checks pass even when the game's navmesh is empty.

"""
_WORK_PROFILE_TASK_TYPES = {"art_pass", "polish", "feature", "bug", "refactor"}
_INCLUDE_RE = re.compile(r"<%\s*include\s+'([^']+)'\s*%>")
_WORK_PROFILE_CACHE: dict[str, str] = {}


_VISUAL_TASK_FALLBACK_GUIDANCE = """\
VISUAL VERIFICATION REQUIRED:
- Before visual/UI changes, launch the game and capture a baseline screenshot.
- Use vision_query(..., model="powerful") to assess the current visual state.
- After each meaningful art/polish change, run validation, launch the game again, capture an after screenshot, and use vision_query to verify the result.
- Do not claim WORK_COMPLETE for art_pass or polish unless you have either verified screenshots with vision_query or documented why visual capture was impossible.
- For art_pass, make a concrete file change after at most three screenshot/vision calls.
"""


def _work_profile_context(state: TaskState) -> dict[str, str]:
    project_path_arg = state.project_path
    # Best-effort: include a Player Data block as a profile placeholder so
    # YAML templates that reference ``<< player_data >>`` render the
    # current telemetry summary when available, and an empty string when not.
    try:
        from swarm.player_data import player_data_block_for_task
        player_data = player_data_block_for_task(state)
    except Exception:
        player_data = ""
    return {
        "project": state.project,
        "project_name": state.project,
        "project_path": state.project_path,
        "project_path_arg": project_path_arg,
        "description": state.description,
        "task_description": state.description,
        "player_data": player_data,
        "godot_command": "godot",
        "godot_status": (
            "Godot status: pipeline mode. If Godot is unavailable, document the "
            "configuration blocker and use the configured validation phase result."
        ),
        "validation_block": (
            "Run the project's available validation before committing. For Godot "
            "projects, prefer a headless Godot check when available."
        ),
    }


def _render_profile_text(template: str, context: dict[str, str]) -> str:
    result = template
    for key, value in context.items():
        result = result.replace(f"<< {key} >>", str(value))
        result = result.replace(f"<<{key}>>", str(value))
        result = result.replace(f"{{{{{key}}}}}", str(value))
    return result.replace("TASK_COMPLETE", "WORK_COMPLETE")


def _expand_profile_includes(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        include_path = match.group(1)
        path = (_PROMPTS_DIR / include_path).resolve()
        try:
            path.relative_to(_PROMPTS_DIR.resolve())
        except ValueError:
            return f"[include skipped: {include_path}]"
        if not path.exists():
            return f"[include missing: {include_path}]"
        return path.read_text(encoding="utf-8").strip()

    return _INCLUDE_RE.sub(replace, text)


def _is_unreal_state(state: TaskState) -> bool:
    try:
        from swarm import project_kind
        return bool(state.project_path) and project_kind.is_unreal(state.project_path)
    except Exception:
        return False


def _load_work_profile(task_type: str, unreal: bool = False) -> str:
    if task_type not in _WORK_PROFILE_TASK_TYPES:
        return ""
    cache_key = f"unreal/{task_type}" if unreal else task_type
    if cache_key in _WORK_PROFILE_CACHE:
        return _WORK_PROFILE_CACHE[cache_key]

    # Unreal projects never fall back to the Godot profile.
    path = _PROMPTS_DIR / f"{cache_key}.yaml"
    if not path.exists():
        return ""

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    system = data.get("system") or data.get("system_prompt") or ""
    user = data.get("user") or data.get("user_template") or ""
    parts = []
    if system:
        parts.append("SYSTEM CONTRACT:\n" + _expand_profile_includes(str(system)).strip())
    if user:
        parts.append("TASK BRIEF:\n" + _expand_profile_includes(str(user)).strip())
    profile = "\n\n".join(parts).strip()
    _WORK_PROFILE_CACHE[cache_key] = profile
    return profile


def _build_work_profile_section(state: TaskState) -> str:
    profile = _load_work_profile(state.task_type, unreal=_is_unreal_state(state))
    if profile:
        rendered = _render_profile_text(profile, _work_profile_context(state))
        return (
            "TASK-TYPE WORK PROFILE:\n"
            "Follow this task-type contract inside the pipeline work phase. "
            "Where it refers to WORK_COMPLETE, that is the completion signal for this phase.\n\n"
            f"{rendered}"
        )
    if state.task_type in {"art_pass", "polish"}:
        return _VISUAL_TASK_FALLBACK_GUIDANCE
    return ""


_SCOUT_HANDOFF_PROMPT = (
    "You are summarising a read-only recon phase (plan + scout) performed before implementation.\n"
    "Produce a concise but complete summary covering:\n"
    "- The task goal\n"
    "- Files read and their key contents relevant to the task\n"
    "- The root cause or problem location identified\n"
    "- Specific functions, classes, variables, and line numbers found\n"
    "- Any errors or patterns observed\n"
    "- A clear recommended implementation approach\n"
    "Be specific and actionable. This summary is the implementation agent's only memory of the scout's findings."
)

def _compact_scout_handoff(state: TaskState, provider: str, log_fn) -> list:
    """Summarise accumulated plan+scout messages into a single compact prefix.

    Without this, the work phase inherits the full raw transcript of every
    plan and scout loop (10+24 loops × 4k-char tool results) and re-sends
    it on every work call -- burying plan context and burning quota.

    Returns a fresh 3-message list: [original_user_prompt, summary_block, ack].
    Falls back to returning state.messages unchanged if the LLM call fails.
    """
    if not state.messages:
        return state.messages

    n = len(state.messages)
    char_count = sum(
        len(m["content"]) if isinstance(m["content"], str) else len(str(m["content"]))
        for m in state.messages
    )
    # Only compact if there's meaningful history to collapse (>2 messages, >4k chars).
    if n <= 2 or char_count < 4_000:
        log_fn(f"Scout handoff: {n} messages, {char_count} chars -- small enough to skip compaction")
        return state.messages

    history_text = "\n\n".join(
        f"[{m['role'].upper()}]: {m['content'] if isinstance(m['content'], str) else str(m['content'])}"
        for m in state.messages[1:]  # skip initial user prompt
    )
    try:
        summary, _, _ = call_llm(
            _SCOUT_HANDOFF_PROMPT,
            [{"role": "user", "content": history_text}],
            provider=provider,
        )
        compacted = [
            state.messages[0],  # original task prompt
            {"role": "user", "content": (
                f"[SCOUT RECON SUMMARY -- {n} messages of read-only exploration]\n\n"
                f"{summary}\n\n"
                "You are now in the implementation phase. Proceed with the changes."
            )},
            {"role": "assistant", "content": "Understood. I have reviewed the plan and scout findings and will now implement the solution."},
        ]
        log_fn(
            f"Scout handoff: compacted {n} messages ({char_count} chars) → 3 messages "
            f"({len(summary)} char summary)"
        )
        return compacted
    except Exception as exc:
        log_fn(f"Scout handoff compaction failed ({exc}) -- proceeding with full history")
        return state.messages


def _git_out(cmd: str) -> str | None:
    try:
        from swarm.tools.shell import run as _run
        rc, out, _err = _run(cmd)
        return out if rc == 0 else None
    except Exception:
        return None


CHECKPOINT_EVERY_LOOPS = 25
CHECKPOINT_EXCLUDE = ("data/locks", "data/godot_pids.json")


def _checkpoint_commit(loop: int, log_fn) -> bool:
    """Commit in-progress work on the agent's own worktree branch.

    A killed or crashed agent's worktree is kept only if its branch has
    commits, and the gate agents carried hundreds of uncommitted lines for
    hours. Worktree branches only -- nothing reaches main without the normal
    validation and merge.
    """
    import swarm.agent_runtime as _rt
    if not getattr(_rt, "PROJECT_PATH_OVERRIDE", ""):
        return False
    dirty = _git_out("git status --porcelain")
    if not dirty or not dirty.strip():
        return False
    # Mid-merge/rebase: `git add -A` would mark conflict markers as resolved.
    git_dir = (_git_out("git rev-parse --git-dir") or "").strip()
    if not git_dir or any(line[:2] in ("UU", "AA", "DD", "AU", "UA", "DU", "UD") for line in dirty.splitlines()) \
            or (_git_out(f"ls -d {git_dir}/MERGE_HEAD {git_dir}/rebase-merge {git_dir}/rebase-apply 2>/dev/null") or "").strip():
        return False
    from swarm.tools.shell import run as _run
    # Swarm runtime files a tool can leave in the tree are never project work.
    rc, _out, err = _run("git add -A -- . " + " ".join(f"':!{p}'" for p in CHECKPOINT_EXCLUDE)
                         + f" && git commit -q --no-verify -m 'WIP checkpoint (auto, loop {loop})'")
    if rc == 0:
        log_fn(f"[Checkpoint] Committed in-progress work at loop {loop}")
        return True
    log_fn(f"[Checkpoint] Could not commit at loop {loop}: {(err or '').strip()[:160]}")
    return False


def _committed_since(head_at_start: str | None) -> bool:
    """True when the agent committed during this phase (by any route) and left
    no tracked changes behind.  Untracked files are ignored: the swarm's own
    tools (update_knowledge, update_validation_state) and earlier runs leave
    some, and requiring a fully clean tree rejected finished work forever."""
    if not head_at_start:
        return False
    head = (_git_out("git rev-parse HEAD") or "").strip()
    tracked_dirty = _git_out("git status --porcelain --untracked-files=no")
    return bool(head) and head != head_at_start and tracked_dirty is not None and not tracked_dirty.strip()


def _build_work_prompt_slim(state: TaskState) -> str:
    """Slim work directive used when continuous context is active.

    The model already has full file contents and findings in its message history
    from the plan and scout phases. We only inject genuinely new info:
    - Known failures from prior attempts (not in this conversation)
    - Synthesis implementation steps (if a synthesize phase ran)
    - Validation repair errors (if this is a repair loop)
    - Work profile (art_pass/polish contracts)
    """
    plan = state.plan
    lines = [
        f"GOAL: {plan.get('goal', state.description)}",
        "",
    ]

    # Inject Player Data block when the project has telemetry. Best-effort --
    # absence of telemetry produces no section at all (spec).
    try:
        from swarm.player_data import player_data_block_for_task
        _pd_block = player_data_block_for_task(state)
    except Exception:
        _pd_block = ""
    if _pd_block:
        lines.append(_pd_block)
        lines.append("")

    # Inject success criteria and constraints as a quick goal anchor
    if plan.get("success_criteria"):
        lines.append("SUCCESS CRITERIA:")
        for sc in plan.get("success_criteria", []):
            lines.append(f"  - {sc}")
        lines.append("")

    if plan.get("constraints"):
        lines.append("CONSTRAINTS:")
        for c in plan.get("constraints", []):
            lines.append(f"  - {c}")
        lines.append("")

    # Scout recommended actions -- the most valuable output of the scout phase.
    # Injected explicitly so work doesn't re-derive what scout already found.
    scout = state.scout_report or {}
    if scout.get("recommended_actions"):
        lines.append("SCOUT RECOMMENDED ACTIONS (implement these directly):")
        for a in scout.get("recommended_actions", []):
            lines.append(f"  - {a}")
        lines.append("")

    # Known failures -- from prior attempts, not visible in this conversation
    handoff = state.handoff or {}
    if handoff.get("known_failures"):
        lines.append("KNOWN FAILURES FROM PRIOR RUNS:")
        for kf in handoff.get("known_failures", []):
            lines.append(f"  {kf[:300]}")
        lines.append("")

    # Synthesis steps -- only produced if a synthesize phase ran
    synthesis = state.synthesis
    if synthesis and synthesis.get("implementation_steps"):
        lines.append("IMPLEMENTATION BRIEF (from synthesize phase):")
        lines.append(f"  {synthesis.get('summary', '')}")
        lines.append("")
        lines.append("STEPS:")
        for step in synthesis.get("implementation_steps", []):
            lines.append(f"  [{step.get('action','modify').upper()}] {step.get('file','')}")
            lines.append(f"    {step.get('description','')}")
            if step.get("code_hint"):
                lines.append(f"    Hint: {step['code_hint'][:200]}")
        if synthesis.get("risks"):
            lines.append("")
            lines.append("RISKS:")
            for r in synthesis.get("risks", []):
                lines.append(f"  ⚠ {r}")
        lines.append("")

    work_profile = _build_work_profile_section(state)
    if work_profile:
        lines.append(work_profile)
        lines.append("")

    # Repair context: injected when this is a re-work after a validation failure
    validation = state.validation or {}
    if state.repair_attempts > 0 and not validation.get("passed"):
        val_errors = validation.get("errors", [])
        error_text = "\n".join(val_errors)[:2000]
        lines.append(
            f"VALIDATION REPAIR (attempt {state.repair_attempts}):\n"
            f"Your previous implementation failed validation. Fix these errors before "
            f"committing again:\n\n{error_text}"
        )
        lines.append("")

    lines.append(
        "The scout summary above describes files and root cause but does not contain their full text. "
        "Use read_file_range on specific lines you are about to patch, but do NOT re-explore the codebase "
        "or re-derive what scout already found. Implement, commit, then output WORK_COMPLETE."
    )
    if state.project_context:
        lines += ["", state.project_context]
    return "\n".join(lines)


def _build_work_prompt(state: TaskState) -> str:
    plan = state.plan
    scout = state.scout_report
    lines = [
        f"Project: {state.project}",
        f"Path: {state.project_path}",
        f"",
        f"GOAL: {plan.get('goal', state.description)}",
        f"",
        f"SUCCESS CRITERIA:",
    ]

    # Inject a Player Data block when the project has telemetry. Best-effort
    # -- absence of telemetry produces no section at all (spec).
    try:
        from swarm.player_data import player_data_block_for_task
        _pd_block = player_data_block_for_task(state)
    except Exception:
        _pd_block = ""
    if _pd_block:
        lines.append("")
        lines.append(_pd_block)
        lines.append("")
    for sc in plan.get("success_criteria", []):
        lines.append(f"  - {sc}")
    lines.append("")
    lines.append("CONSTRAINTS:")
    for c in plan.get("constraints", []):
        lines.append(f"  - {c}")
    lines.append("")

    if plan.get("implementation_steps"):
        lines.append("IMPLEMENTATION PLAN:")
        for step in plan.get("implementation_steps", []):
            lines.append(f"  - {step}")
        lines.append("")

    if plan.get("likely_files_to_change"):
        lines.append("LIKELY FILES TO CHANGE:")
        for f in plan.get("likely_files_to_change", []):
            lines.append(f"  {f}")
        lines.append("")

    if plan.get("test_plan"):
        lines.append("TEST PLAN:")
        for t in plan.get("test_plan", []):
            lines.append(f"  - {t}")
        lines.append("")

    if scout.get("findings"):
        lines.append("SCOUT FINDINGS:")
        for f in scout.get("findings", []):
            lines.append(f"  - {f}")
        lines.append("")

    if scout.get("recommended_actions"):
        lines.append("RECOMMENDED ACTIONS (from scout):")
        for a in scout.get("recommended_actions", []):
            lines.append(f"  - {a}")
        lines.append("")

    if scout.get("files_inspected"):
        lines.append("FILES ALREADY INSPECTED BY SCOUT:")
        for f in scout.get("files_inspected", [])[:20]:
            lines.append(f"  {f}")
        lines.append("")

    # Known failures from prior attempts
    handoff = state.handoff or {}
    if handoff.get("known_failures"):
        lines.append("KNOWN FAILURES FROM PRIOR RUNS:")
        for kf in handoff.get("known_failures", []):
            lines.append(f"  {kf[:300]}")
        lines.append("")

    # Handoff hypotheses from prior phases (scout/synthesize/etc).
    # Rendered even when scout_report also has findings so downstream agents
    # see the most-upstream hypotheses alongside native findings.
    if handoff.get("hypotheses"):
        lines.append("HYPOTHESES (from scout):")
        for h in handoff.get("hypotheses", []):
            lines.append(f"  - {h}")
        lines.append("")

    synthesis = state.synthesis
    if synthesis and synthesis.get("implementation_steps"):
        lines.append("IMPLEMENTATION BRIEF (from synthesize phase):")
        lines.append(f"  {synthesis.get('summary', '')}")
        lines.append("")
        lines.append("STEPS:")
        for step in synthesis.get("implementation_steps", []):
            lines.append(f"  [{step.get('action','modify').upper()}] {step.get('file','')}")
            lines.append(f"    {step.get('description','')}")
            if step.get("code_hint"):
                lines.append(f"    Hint: {step['code_hint'][:200]}")
        if synthesis.get("risks"):
            lines.append("")
            lines.append("RISKS:")
            for r in synthesis.get("risks", []):
                lines.append(f"  ⚠ {r}")
        lines.append("")

    # Art brief -- injected by the art phase for art_pass tasks.
    art_brief = (scout or {}).get("_art_brief") or (handoff or {}).get("art_brief")
    if art_brief:
        lines.append("ART BRIEF (visual assessment from art phase):")
        lines.append(f"  Style: {art_brief.get('visual_style', '')}")
        lines.append("")
        work_order = art_brief.get("work_order", [])
        if work_order:
            lines.append(f"  Work order (implement in this order): {', '.join(work_order)}")
            lines.append("")
        elements_by_name = {e.get("name"): e for e in art_brief.get("elements", [])}
        for name in work_order:
            e = elements_by_name.get(name)
            if not e or e.get("priority") == "skip":
                continue
            lines.append(f"  ELEMENT: {name}")
            lines.append(f"    Current: {e.get('current_state', '')}")
            lines.append(f"    Target: {e.get('target', '')}")
            lines.append(f"    Method: {e.get('method', '')}")
            if e.get("prompt_hint"):
                w = e.get("width", 512)
                h = e.get("height", 512)
                lines.append(f"    Prompt: \"{e['prompt_hint']}\" ({w}x{h})")
            lines.append("")
        if art_brief.get("asset_library_notes"):
            lines.append(f"  Asset library: {art_brief['asset_library_notes']}")
            lines.append("")
        lines.append(
            "  generate_image and generate_3d_asset are BUILT-IN TOOL CALLS -- call them directly. "
            "Do NOT search the project code for them. They work like run_command()."
        )
        lines.append("")

    work_profile = _build_work_profile_section(state)
    if work_profile:
        lines.append(work_profile)
        lines.append("")

    # Repair context: injected when this is a re-work after a validation failure
    validation = state.validation or {}
    if state.repair_attempts > 0 and not validation.get("passed"):
        val_errors = validation.get("errors", [])
        error_text = "\n".join(val_errors)[:2000]
        lines.append(
            f"VALIDATION REPAIR (attempt {state.repair_attempts}):\n"
            f"Your previous implementation failed validation. Fix these errors before "
            f"committing again:\n\n{error_text}"
        )
        lines.append("")

    lines.append(
        "The scout summary above describes files and root cause but does not contain their full text. "
        "Use read_file_range on specific lines you are about to patch, but do NOT re-explore the codebase "
        "or re-derive what scout already found. Implement, commit, then output WORK_COMPLETE."
    )
    if state.project_context:
        lines += ["", state.project_context]
    return "\n".join(lines)


@register_phase
class WorkPhase(Phase):
    name = "work"

    def run(self, state: TaskState) -> TaskState:
        import swarm.agent_runtime as rt

        provider = self.config.get("work_provider") or rt.LLM_PROVIDER
        rt._ROUTING_PHASE = "work"
        self.log(f"Using provider: {provider}")

        # Roadmap #8: strategic policy layer decides whether this phase's
        # internal loop should do per-loop tool-lookahead routing at all.
        # Opt-in only (see model_policy.DEFAULT_POLICY_TABLE) -- a project
        # with no explicit model_policy entry keeps today's exact behavior:
        # `provider` above stays fixed for the whole loop.
        from swarm.model_policy import resolve_policy
        _work_policy = resolve_policy(
            {
                "model_policy": self.config.get("model_policy") or {},
                "loop_model_routing": self.config.get("loop_model_routing") or {},
                "project_quota_caps": self.config.get("project_quota_caps") or {},
            },
            project=state.project,
            task_type=state.task_type,
            phase="work",
            complexity=str(self.config.get("complexity") or "normal"),
            default_provider=provider,
        )
        _work_adaptive = bool(_work_policy.adaptive_enabled)
        _work_strong_bias = (
            True if _work_policy.tier_ceiling == "strong"
            else False if _work_policy.tier_ceiling == "fast"
            else None
        )
        _work_loop_routing_cfg = self.config.get("loop_model_routing") or {}
        _work_tier_stats = {"cheap_loops": 0, "strong_loops": 0, "default_loops": 0}
        _work_prior_tools: list[str] = []
        _work_consecutive_cheap_loops = 0
        if _work_adaptive:
            self.log(
                f"[ModelPolicy] work phase adaptive routing enabled "
                f"(tier_ceiling={_work_policy.tier_ceiling}, fast={_work_policy.fast_provider}, "
                f"strong={_work_policy.strong_provider or provider})"
            )

        if state.messages:
            # Compact the accumulated plan+scout conversation into a clean scout
            # handoff summary before handing off to the work phase. Without this,
            # work sends all raw plan/scout tool dumps (10+24 loops of 4k-char results)
            # on every call -- burying the plan in noise and burning quota on stale context.
            state.messages = _compact_scout_handoff(state, provider, self.log)
            # Inject slim directive with genuinely new info (scout actions, repair context).
            state.messages.append({"role": "user", "content": _build_work_prompt_slim(state)})
            messages = state.messages
        else:
            # Isolated context (legacy): start fresh with full context summary.
            messages = [{"role": "user", "content": _build_work_prompt(state)}]
        commit_sha = None
        _head_at_start = (_git_out("git rev-parse HEAD") or "").strip() or None
        completed = False
        blocked_report = None  # the agent's report_blocked args, once the controller accepted them
        vision_calls_since_write = 0
        mutation_tool_calls = 0
        _stall_detector = StallDetector()
        _pc_cfg = dict(self.config.get("progress_check") or {})
        _progress = ProgressMonitor(
            task_type=state.task_type,
            soft_loops=int(_pc_cfg.get("soft_loops", 60)),
            hard_gap=int(_pc_cfg.get("hard_gap", 40)),
            stale_ratio=float(_pc_cfg.get("stale_ratio", 0.8)),
            enabled=bool(_pc_cfg.get("enabled", True)),
        )
        _premature_complete_count = 0
        _checkpointed_at_mutations = 0
        _wrap_up_injected = False
        _error_counts: collections.Counter = collections.Counter()
        _error_loop_history: dict = {}
        phase_limits = self.config.get("phase_loop_limits") or {}
        max_work_loops = int(phase_limits.get("work") or self.config.get("work_max_loops") or _MAX_WORK_LOOPS)
        max_work_loops = max(1, max_work_loops)

        # art_pass tasks use their YAML system block as the system prompt so the
        # LLM is framed as an asset-integration agent, not a code engineer.
        _is_unreal = _is_unreal_state(state)
        _effective_work_system = _WORK_SYSTEM
        if _is_unreal:
            _effective_work_system = _WORK_SYSTEM + _UNREAL_WORK_ADDENDUM + (
                _PROMPTS_DIR / "common" / "unreal_rules.md"
            ).read_text(encoding="utf-8")
        if state.task_type == "art_pass":
            _art_yaml_path = _PROMPTS_DIR / ("unreal/art_pass.yaml" if _is_unreal else "art_pass.yaml")
            if _art_yaml_path.exists():
                import yaml as _yaml
                try:
                    _art_data = _yaml.safe_load(_art_yaml_path.read_text())
                    _art_system = _art_data.get("system", "")
                    if _art_system:
                        _effective_work_system = _art_system.replace(
                            "<< project >>", state.project
                        ).replace(
                            "<< project_path >>", state.project_path
                        ).replace(
                            "<< godot_status >>", ""
                        ).replace(
                            "<< godot_command >>", rt.GODOT_PATH or "godot"
                        ).replace(
                            "<< project_path_arg >>", state.project_path
                        )
                except Exception:
                    pass

        for loop in range(1, max_work_loops + 1):
            self.log(f"Work loop {loop}/{max_work_loops}")
            _hint = _take_operator_hint(self.log)
            if _hint:
                messages.append({"role": "user", "content": _hint})

            if loop % CHECKPOINT_EVERY_LOOPS == 0 and mutation_tool_calls > _checkpointed_at_mutations:
                if _checkpoint_commit(loop, self.log):
                    _checkpointed_at_mutations = mutation_tool_calls

            _pc_msg = None if _wrap_up_injected else _progress.check(loop)
            if _pc_msg:
                messages.append({"role": "user", "content": _pc_msg})
                self.log(f"[Mechanism] progress_check fired at loop {loop} "
                         f"(level {_progress._level}, stale={_progress.stale_fraction():.2f}, mutations={mutation_tool_calls})")

            # Wrap-up nudge: inject before calling LLM so the model knows to close out
            if not _wrap_up_injected:
                _loops_left = max_work_loops - loop
                _wrap_up_threshold = max(10, max_work_loops // 8)
                if _loops_left <= _wrap_up_threshold:
                    _wumsg = build_wrap_up_message(
                        state.task_type, _loops_left, has_mutations=mutation_tool_calls > 0
                    )
                    messages.append({"role": "user", "content": _wumsg})
                    _wrap_up_injected = True
                    self.log(f"[WrapUp] Injected at loop {loop}/{max_work_loops} (mutations={mutation_tool_calls})")

            _active_work_provider = provider
            if _work_adaptive:
                try:
                    from swarm.model_routing import choose_adaptive_flat_provider
                    _work_decision = choose_adaptive_flat_provider(
                        _work_loop_routing_cfg,
                        default_provider=provider,
                        fast_provider=_work_policy.fast_provider,
                        strong_provider=_work_policy.strong_provider or provider,
                        task_type=state.task_type,
                        loop_index=loop - 1,
                        last_tools=_work_prior_tools,
                        consecutive_cheap_loops=_work_consecutive_cheap_loops,
                        strong_bias=_work_strong_bias,
                        tier_ceiling=_work_policy.tier_ceiling,
                    )
                    _active_work_provider = _work_decision.provider or provider
                    if _work_decision.tier == "cheap":
                        _work_tier_stats["cheap_loops"] += 1
                        _work_consecutive_cheap_loops += 1
                    elif _work_decision.tier == "strong":
                        _work_tier_stats["strong_loops"] += 1
                        _work_consecutive_cheap_loops = 0
                    else:
                        _work_tier_stats["default_loops"] += 1
                        _work_consecutive_cheap_loops = 0
                    self.log(
                        f"[ModelPolicy] loop {loop}: provider={_active_work_provider} "
                        f"tier={_work_decision.tier} reason={_work_decision.reason}"
                    )
                except Exception as _work_route_err:
                    self.log(f"[ModelPolicy] work-phase routing failed, using fixed provider: {_work_route_err}")
                    _active_work_provider = provider

            text, _tokens, _thinking = call_llm(_effective_work_system, messages, provider=_active_work_provider)

            if text.startswith("Error:") or text.startswith("API error"):
                self.log(f"LLM error at loop {loop}: {text[:120]} -- aborting work phase")
                state.errors.append(f"work: LLM error at loop {loop}: {text[:120]}")
                raise RuntimeError(f"LLM call failed: {text[:120]}")

            if "WORK_COMPLETE" in text and mutation_tool_calls > 0 and commit_sha is None:
                # Check if agent committed via run_command (bypassing git_commit tool)
                try:
                    from swarm.tools.shell import run as _run
                    _rc, _out, _err = _run("git status --porcelain")
                    if _rc == 0 and not _out.strip():
                        self.log("WORK_COMPLETE accepted: working tree clean (committed via run_command)")
                        commit_sha = "run_command"
                        messages.append({"role": "assistant", "content": text})
                        completed = True
                        break
                except Exception:
                    pass
                if _committed_since(_head_at_start):
                    self.log("WORK_COMPLETE accepted: committed during this phase; only untracked files remain")
                    commit_sha = "run_command"
                    messages.append({"role": "assistant", "content": text})
                    completed = True
                    break
                _premature_complete_count += 1
                self.log(
                    f"Work tried to complete at loop {loop} with {mutation_tool_calls} write(s) but no commit "
                    f"(attempt #{_premature_complete_count}) -- requiring git_commit"
                )
                if _premature_complete_count >= 3:
                    # Model is ignoring nudges -- check git status and auto-commit if needed
                    from swarm.tools.shell import run as _run2
                    _rc2, _status, _ = _run2("git status --porcelain")
                    if _rc2 == 0 and not _status.strip():
                        # Working tree already clean -- treat as committed
                        self.log("Auto-accept: working tree already clean after repeated premature completions")
                        commit_sha = "run_command"
                        messages.append({"role": "assistant", "content": text})
                        completed = True
                        break
                    elif _rc2 == 0 and _status.strip():
                        # There are uncommitted changes -- commit them
                        self.log("Auto-committing after repeated premature completions")
                        from swarm.tools.shell import git_commit as _git_commit_fn
                        auto_result = _git_commit_fn("feat: implement task changes")
                        if auto_result.get("ok"):
                            commit_sha = auto_result.get("sha") or "auto"
                            self.log(f"Auto-commit succeeded: {commit_sha}")
                            messages.append({"role": "assistant", "content": text})
                            completed = True
                            break
                        else:
                            self.log(f"Auto-commit failed: {auto_result.get('error')} -- continuing")
                    else:
                        self.log(f"git status failed (rc={_rc2}) -- continuing")
                # Strip the premature marker so it doesn't anchor the model's next response
                scrubbed = text.replace("WORK_COMPLETE", "[BLOCKED: must commit first]")
                messages.append({"role": "assistant", "content": scrubbed})
                messages.append({
                    "role": "user",
                    "content": (
                        "You wrote files but did not commit them. "
                        + (f"Uncommitted changes to tracked files:\n{_dirty}\n" if (_dirty := (_git_out("git status --short --untracked-files=no") or "").strip()) else "")
                        + "Call [TOOL_CALL]{\"tool\": \"git_commit\", \"args\": {\"message\": \"feat: implement changes\", \"files\": []}}[/TOOL_CALL] "
                        "(replace the commit message with a meaningful description of your changes). "
                        "After git_commit succeeds, output WORK_COMPLETE."
                    ),
                })
                continue

            messages.append({"role": "assistant", "content": text})

            if "WORK_COMPLETE" in text:
                self.log(f"Work complete at loop {loop}")
                record_closing_summary(messages, state.task_id, log_fn=self.log)
                completed = True
                break

            tool_calls = parse_tool_calls(text)
            if _work_adaptive:
                _work_prior_tools = [str(tc.get("tool", "")) for tc in tool_calls if tc.get("tool")]
            if not tool_calls:
                # Head and tail: a new model's call syntax goes wrong at the closing tag.
                preview = (text if len(text) <= 360 else text[:200] + " ... " + text[-150:]).replace("\n", " ")
                self.log(f"No tool calls at loop {loop}: {preview!r}")
                # No-tool-call counts as a stall (same as "no_op" tool call)
                if _stall_detector.record("__no_tool__", {}) and not _wrap_up_injected:
                    messages.append({"role": "user", "content": StallDetector.injected_message()})
                else:
                    nudge = (
                        "Continue. Use [TOOL_CALL]{\"tool\": \"...\", \"args\": {...}}[/TOOL_CALL] "
                        "for every tool call. Commit your changes and output WORK_COMPLETE when done."
                    )
                    messages.append({"role": "user", "content": nudge})
                continue

            tool_results = []
            tool_names = [tc.get("tool", "") for tc in tool_calls]
            self.log(f"Tools: {', '.join(tool_names)}")

            # Stall detection: single identical tool+args repeated 3× in a row
            if len(tool_calls) == 1:
                _tc0 = tool_calls[0]
                if _stall_detector.record(_tc0.get("tool", ""), _tc0.get("args", {})) and not _wrap_up_injected:
                    messages.append({"role": "user", "content": StallDetector.injected_message()})
                    self.log(f"[Stall] Identical tool call detected -- injected redirect at loop {loop}")

            for tc in tool_calls:
                tool_name = tc.get("tool", "")
                err = validate_tool_call(tc)
                if err:
                    tool_results.append(f"[{tool_name}] Validation error: {err}")
                    continue
                if state.task_type == "art_pass" and tool_name in {"vision_query", "take_screenshot", "screenshot_burst"}:
                    if vision_calls_since_write >= 3:
                        tool_results.append(
                            f"[{tool_name}]\n"
                            "[VISION CAP] You have used three visual assessment calls without a file change. "
                            "Make a concrete asset/UI file change with write_file, patch_file, append_file, "
                            "run_command, or git_commit before taking more screenshots or vision queries."
                        )
                        continue
                    vision_calls_since_write += 1
                result = execute_tool(tc)
                if _blocked_tool.ended_run(tool_name, result):
                    # The agent said it cannot finish and the controller recorded it:
                    # stop here. Not a completion and not a failure (swarm.blocked).
                    blocked_report = dict(tc.get("args") or {})
                    self.log(f"[Blocked] report_blocked accepted at loop {loop}: "
                             f"{str(blocked_report.get('why', ''))[:200]!r}")
                    break
                if tool_name in {"write_file", "patch_file", "append_file", "git_commit"}:
                    vision_calls_since_write = 0
                    mutation_tool_calls += 1
                elif tool_name == "run_command":
                    cmd = tc.get("args", {}).get("command", "")
                    if any(op in cmd for op in ("cp ", "mv ", "rsvg-convert", "inkscape", "ffmpeg", "convert ")):
                        vision_calls_since_write = 0
                # Track successful commit
                if tool_name == "git_commit" and isinstance(result, dict):
                    if result.get("ok"):
                        commit_sha = result.get("sha") or result.get("commit_sha") or "ok"
                    self.log(f"Committed: {commit_sha} (ok={result.get('ok')}, err={result.get('error')})")
                result_str = json.dumps(result) if isinstance(result, dict) else str(result)
                _changed = (
                    tool_name in {"write_file", "patch_file", "append_file", "git_commit"}
                    or (tool_name in ("unreal_edit_assets", "unreal_editor") and bool(tc.get("args", {}).get("assets"))
                        and isinstance(result, dict) and result.get("ok"))
                )
                _progress.observe(tool_name, tc.get("args", {}), result_str, _changed, loop)
                # Short record of what the agent saw (the full result is not logged):
                # lets operators see failures and lets stall checks be replayed.
                _ok = result.get("ok") if isinstance(result, dict) else None
                _err = (result.get("error") or "") if isinstance(result, dict) else ""
                self.log(f"[Result] {tool_name} ok={_ok} chars={len(result_str)} "
                         f"h={hash(result_str[:20000]) & 0xffffffff:08x}"
                         + (f" error={str(_err)[:160]!r}" if _err else ""))
                _run_line = _balance.run_log_line(tool_name, tc.get("args", {}), result)
                if _run_line:
                    self.log(_run_line)  # bot progress for the plateau check
                tool_results.append(f"[{tool_name}]\n{format_tool_result(result)}")

                # Meta-investigation: fire when the same error repeats 3+ times
                _result_lower = result_str.lower()
                if "error" in _result_lower or "failed" in _result_lower or result_str.startswith("Error"):
                    _err_key = result_str[:200]
                    _error_counts[_err_key] += 1
                    _error_loop_history.setdefault(_err_key, []).append(
                        {"tool": tool_name, "args": tc.get("args", {}), "result": result_str[:500], "loop": loop}
                    )
                    if _error_counts[_err_key] == 3:
                        self.log(f"[MetaInv] Same error seen 3×, firing investigation: {_err_key[:100]}")
                        try:
                            hint = _run_meta_investigation(
                                repeated_error=_err_key,
                                loop_history=_error_loop_history[_err_key],
                                task_desc=state.objective or state.description,
                            )
                            if hint:
                                messages.append({"role": "user", "content": f"[META-INVESTIGATION HINT]\n{hint}"})
                                self.log(f"[MetaInv] Injected hint ({len(hint)} chars)")
                        except Exception as _mi_exc:
                            self.log(f"[MetaInv] Failed: {_mi_exc}")

            if blocked_report is not None:
                break
            messages.append({"role": "user", "content": "\n\n".join(tool_results)})

            # Mid-loop compaction: keep the work conversation from growing unboundedly.
            # Use the same provider-aware threshold as the legacy agent loop.
            messages = compact_conversation(
                messages, _effective_work_system,
                compact_token_threshold=_get_compaction_threshold(),
                log_fn=self.log,
                compaction_provider=getattr(rt, "COMPACTION_PROVIDER", None) or None,
            )
            if messages is not state.messages:
                state.messages = messages

        # One machine-readable line per run (log_rotation -> agent_signals.mechanism_fires),
        # so progress-check firings can be compared against outcomes.
        _fires = {k: v for k, v in _progress.fires.items() if v}
        if _fires:
            self.log("[MechanismSummary] " + json.dumps(_fires, sort_keys=True))
        no_op = completed and mutation_tool_calls == 0 and commit_sha is None
        if no_op:
            self.log(
                f"[NoOp] Work completed at loop {loop} with zero mutating tool calls and no commit -- "
                "may be genuine (prior agent) or hallucinated completion; flagged for review"
            )
        elif completed and mutation_tool_calls > 0 and commit_sha is None:
            self.log(
                f"[UncommittedWrites] Work completed with {mutation_tool_calls} write(s) but no git_commit -- "
                "changes may be lost if worktree is discarded"
            )

        state.work_report = {
            "completed": completed,
            "loops_used": loop,
            "commit_sha": commit_sha,
            "patches_applied": completed,
            "mutation_tool_calls": mutation_tool_calls,
            "no_op": no_op,
            # Roadmap #8: dark until agent_finish.py reads it (M5).
            "tier_stats": _work_tier_stats if _work_adaptive else None,
        }
        state.record_phase_loops("work", loop)

        if blocked_report is not None:
            # Uncommitted edits go onto the worktree branch (never main) so the
            # kept worktree shows the next run exactly what was finished.
            if mutation_tool_calls > _checkpointed_at_mutations:
                _checkpoint_commit(loop, self.log)
            state.blocked = True
            state.work_report["blocked"] = blocked_report
            return state

        if not completed:
            self.log("Work hit loop limit without completing")
            state.errors.append("work: hit loop limit without WORK_COMPLETE")
            state.failed = True
            # Write progress file then spawn a continuation so the task chain continues.
            # agent_runtime holds the live run settings; runtime_config has none of
            # these names, so every getattr below fell back to its default and the
            # continuation lost its worktree (and priority) -- its predecessor's
            # uncommitted work was then swept away with the unreferenced worktree.
            import swarm.agent_runtime as rt
            _prog_path = Path(state.project_path) / "_swarm_progress.md"
            try:
                _prog_lines = [f"# Progress: {(state.objective or state.description)[:80]}\n"]
                if commit_sha:
                    _prog_lines.append(f"- Committed: {commit_sha}\n")
                _prog_lines.append(f"- Loops used: {loop}/{max_work_loops}\n")
                _prog_lines.append(f"- Mutations: {mutation_tool_calls}\n")
                _prog_path.write_text("".join(_prog_lines))
            except Exception as _pe:
                self.log(f"[Continuation] Could not write progress file: {_pe}")
            # Leave what this attempt learned on the task: a retry reads it as
            # its own notes, a continuation as "what the agent before you left"
            # (swarm/task_history.py) -- its description carries only two
            # 400-character message tails. Before the continuation exists, so
            # the notes are there whenever it is spawned.
            record_attempt_notes(messages, state.task_id, log_fn=self.log, provider=provider)
            spawn_continuation_task(
                task_id=state.task_id,
                task_type=state.task_type,
                task_desc=state.objective or state.description,
                project=state.project,
                priority=getattr(rt, "TASK_PRIORITY", 50),
                managed_projects=list(getattr(rt, "MANAGED_PROJECTS", None) or []),
                conversation=messages,
                api_port=getattr(rt, "API_PORT", 5001),
                project_path_override=getattr(rt, "PROJECT_PATH_OVERRIDE", "") or "",
                worktree_branch=getattr(rt, "WORKTREE_BRANCH", "") or "",
                log_fn=self.log,
            )

        return state
