"""
swarm.agent_auto_tasks -- auto-spawned follow-on task logic.

Extracted from agent_lifecycle._finish_agent. Contains three post-completion
auto-spawn behaviours:

1. auto_spawn_integration_task  -- wire newly added game systems into the game
2. auto_handle_sprint_qa        -- mark sprint QA complete for auto-replan projects
3. auto_spawn_qa_task           -- periodic QA trigger for non-sprint Godot projects
4. auto_spawn_playthrough_task  -- schedule per-project playthrough bot after QA

Each function accepts the values it needs as arguments so it can be called
from _finish_agent without the extracted module needing to hold global state.
All access to db / _task_chains is done via the agent_lifecycle lazy-import
helpers at call-time.
"""

from __future__ import annotations

import time

from swarm import project_kind as _project_kind
from pathlib import Path

from swarm.experiment_metadata import stamp_experiment_metadata


def _al():
    """Return the agent_lifecycle module (lazy, to avoid circular imports)."""
    import swarm.agent_lifecycle as _lifecycle
    return _lifecycle


def _db():
    import swarm.agent_lifecycle as _lifecycle
    _lifecycle._lazy_imports()
    return _lifecycle.db


def _task_chains():
    import swarm.agent_lifecycle as _lifecycle
    _lifecycle._lazy_imports()
    return _lifecycle._task_chains


# ---------------------------------------------------------------------------
# 1. Auto-integration
# ---------------------------------------------------------------------------

# Feature/polish completions batched into one integration pass.  One pass per
# completion took the next slot after every small task (a constants header).
INTEGRATION_EVERY_DEFAULT = 3

_GODOT_WIRING = (
    "Ensure they are properly connected to existing game systems (SignalBus, "
    "GameManager, scene tree, UI)."
)
_UNREAL_WIRING = (
    "Ensure they are properly connected to existing game systems: spawned or "
    "referenced by the GameMode/GameState/PlayerController, placed in or loaded "
    "by the level, UPROPERTY defaults pointing at the right assets, Enhanced "
    "Input actions bound and the mapping context added, HUD/UMG widgets created "
    "and updated, and new state exposed through the GameMode's "
    "ISwarmQAStateProvider JSON. Change .uasset/.umap files only with "
    "unreal_edit_assets."
)


def _integration_every() -> int:
    try:
        cfg = getattr(_al(), "_CONFIG", None) or {}
        return max(1, int(cfg.get("integration_every", INTEGRATION_EVERY_DEFAULT)))
    except (TypeError, ValueError):
        return INTEGRATION_EVERY_DEFAULT


def _completions_since_last_integration(existing_tasks: list) -> int:
    """Completed feature/polish tasks newer than the latest integration task."""
    last = max(
        (str(t.get("created") or "") for t in existing_tasks
         if (t.get("metadata") or {}).get("is_integration_task")),
        default="",
    )
    return sum(
        1 for t in existing_tasks
        if t.get("type") in ("feature", "polish")
        and t.get("status") == "completed"
        and not (t.get("metadata") or {}).get("is_integration_task")
        and str(t.get("completed") or "") > last
    )


def auto_spawn_integration_task(
    project: str,
    task_id: str,
    task_type_finished: str,
    task_for_val: dict | None,
    diff_stat: str,
    workspace: Path,
    validation_failed: bool,
) -> None:
    """Spawn an integration task once every few feature/polish completions on a game project."""
    if validation_failed:
        return
    if not (diff_stat or "").strip():
        return
    if task_type_finished not in ("feature", "polish"):
        return
    if not task_for_val:
        return
    if task_for_val.get("metadata", {}).get("is_integration_task"):
        return

    project_path = workspace / project
    if not _project_kind.is_game(project_path):
        return

    db = _db()
    existing_tasks = db.task_get_by_project(project)
    has_integration = any(
        t.get("metadata", {}).get("is_integration_task")
        and t.get("status") in ("pending", "in_progress", "failed")
        for t in existing_tasks
    )
    if has_integration:
        return
    # The finishing task may not be marked completed yet; count it.
    done = _completions_since_last_integration(
        [t for t in existing_tasks if t.get("id") != task_id]) + 1
    if done < _integration_every():
        return

    wiring = _UNREAL_WIRING if _project_kind.is_unreal(project_path) else _GODOT_WIRING

    orig_desc = task_for_val.get("description", "")[:300]
    integ_id = f"integration-{project}-{int(time.time())}"
    integ_desc = (
        f"Integration: wire up recently completed features into the game.\n\n"
        f"Triggering task: {orig_desc}\n\n"
        f"Files changed by triggering task:\n{diff_stat[:400]}\n\n"
        f"IMPORTANT: Other features may have completed while a previous integration "
        f"task was running. Before doing anything, run:\n"
        f"  git log --oneline -15\n"
        f"  git diff HEAD~10..HEAD --stat\n"
        f"to find ALL recently committed work, not just the triggering task. "
        f"Read every changed file. Identify any new systems (classes, signals or "
        f"delegates, nodes or actors, autoloads or subsystems, assets) that were "
        f"added across all recent commits. {wiring} "
        f"Fix any disconnections. "
        f"Do NOT rewrite existing working systems \u2014 only add the missing wiring. "
        f"Do NOT build systems that a pending task owns (your prompt lists the remaining "
        f"plan); if a needed connection has no task, create one instead of building it."
    )
    metadata = stamp_experiment_metadata(project, {"is_integration_task": True}, stable=True)
    db.task_upsert({
        "id": integ_id,
        "project": project,
        "type": "bug",
        "description": integ_desc,
        "priority": 85,
        "status": "pending",
        "dependencies": [task_id],
        "metadata": metadata,
        "attempts": 0,
        "max_attempts": 2,
    })
    print(f"[Swarm] Auto-spawned integration task {integ_id} for {project} after feature completion")


# ---------------------------------------------------------------------------
# 2. Sprint QA marker
# ---------------------------------------------------------------------------

def auto_handle_sprint_qa(
    project: str,
    task_type_finished: str,
    auto_replan_projects: list,
    projects_sprint_qa_done: set,
    validation_failed: bool,
) -> None:
    """Mark a project's sprint QA as done when a QA task completes for an auto-replan project."""
    if validation_failed:
        return
    if task_type_finished not in ("qa", "harness_qa", "hybrid_qa"):
        return
    if project not in auto_replan_projects:
        return
    projects_sprint_qa_done.add(project)
    print(f"[Swarm] Sprint QA complete for {project} \u2014 planner fires on next empty queue")


# ---------------------------------------------------------------------------
# 3. Auto-QA
# ---------------------------------------------------------------------------

def auto_spawn_qa_task(
    project: str,
    task_id: str,
    task_type_finished: str,
    task_for_val: dict | None,
    workspace: Path,
    auto_replan_projects: list,
    qa_completion_counter: dict,
    qa_auto_threshold: int,
    validation_failed: bool,
    spawned_continuation: bool,
    is_recovery_task: bool,
) -> None:
    """Increment QA counter and auto-spawn a QA task when the threshold is reached."""
    _skip = {"qa", "harness_qa", "hybrid_qa", "scenario_qa", "audit", "manager", "project_create", "project_plan"}
    if validation_failed or spawned_continuation or is_recovery_task:
        return
    if task_type_finished in _skip:
        return

    project_path = workspace / project
    if not _project_kind.is_game(project_path):
        return
    if project in auto_replan_projects:
        return

    db = _db()
    qa_completion_counter[project] = qa_completion_counter.get(project, 0) + 1
    existing = db.task_get_by_project(project)
    _qa_types = {"qa", "harness_qa", "hybrid_qa", "scenario_qa"}
    # Suppress if the full sprint-close sequence is already in the pipeline.
    # Check QA specifically — if QA is queued, art_pass and polish must already be there too.
    has_qa = any(
        t.get("type") in _qa_types
        and t.get("status") in ("pending", "in_progress", "failed")
        for t in existing
    )
    open_nonqa = [
        t for t in existing
        if t.get("status") in ("pending", "in_progress")
        and t.get("id") != task_id
        and t.get("type") not in (_qa_types | {"audit", "manager"})
    ]
    # Don't spawn QA while bug tasks are still active — QA will race with fixes
    # and get killed by the dep violation checker. Wait for a clean project state.
    has_active_bugs = any(
        t.get("type") == "bug"
        and t.get("status") in ("pending", "in_progress")
        for t in existing
    )
    threshold_due = qa_completion_counter[project] >= qa_auto_threshold
    empty_queue_due = not open_nonqa
    if not (threshold_due or empty_queue_due):
        return

    qa_completion_counter[project] = 0
    if has_qa:
        return
    if has_active_bugs:
        print(f"[Swarm] Deferring auto-QA for {project}: {sum(1 for t in existing if t.get('type')=='bug' and t.get('status') in ('pending','in_progress'))} bug task(s) still active")
        # Don't zero the counter — recheck next completion
        qa_completion_counter[project] = qa_auto_threshold
        return

    tc = _task_chains()
    has_harness = (project_path / "autoload" / "test_harness.gd").exists()
    qa_type = "harness_qa" if has_harness else "qa"
    now = int(time.time())
    qa_reason = (
        f"after {qa_auto_threshold} completions"
        if threshold_due else
        "because the Godot project queue is empty"
    )

    # If no art_pass is already queued, insert one before the polish + QA tasks.
    # Art pass must always precede polish and QA so visual gaps are fixed first.
    has_art_pass = any(
        t.get("type") == "art_pass" and t.get("status") in ("pending", "in_progress", "failed")
        for t in existing
    )
    has_polish = any(
        t.get("type") == "polish" and t.get("status") in ("pending", "in_progress", "failed")
        for t in existing
    )
    upstream_id = task_id  # chain builds: triggering task → art_pass → polish → qa
    if not has_art_pass:
        art_id = f"art-auto-{project}-{now}"
        art_deps = tc.append_project_head(
            db, project, [task_id], task_id=art_id, ensure_head=True
        )
        db.task_upsert({
            "id": art_id,
            "project": project,
            "type": "art_pass",
            "description": f"Auto art pass: ensure game entities are visible on screen, sprites/textures are attached, and no placeholder geometry remains before QA ({qa_reason})",
            "priority": 60,
            "status": "pending",
            "dependencies": art_deps,
            "metadata": stamp_experiment_metadata(project, {"auto_spawned": True}, stable=True),
            "attempts": 0,
            "max_attempts": 2,
        })
        upstream_id = art_id
        print(f"[Swarm] Auto-spawned art_pass task {art_id} for {project} before QA")
    else:
        # Art pass already queued — find its ID so polish chains to it, not to the triggering task
        art_task = next(
            (t for t in existing if t.get("type") == "art_pass" and t.get("status") in ("pending", "in_progress", "failed")),
            None,
        )
        if art_task:
            upstream_id = art_task["id"]

    if not has_polish:
        pol_id = f"pol-auto-{project}-{now}"
        pol_deps = tc.append_project_head(
            db, project, [upstream_id], task_id=pol_id, ensure_head=True
        )
        db.task_upsert({
            "id": pol_id,
            "project": project,
            "type": "polish",
            "description": f"Auto UI/UX polish: ensure screen transitions, button feedback, menu flow, HUD clarity, and game feel are correct before QA ({qa_reason})",
            "priority": 60,
            "status": "pending",
            "dependencies": pol_deps,
            "metadata": stamp_experiment_metadata(project, {"auto_spawned": True}, stable=True),
            "attempts": 0,
            "max_attempts": 2,
        })
        upstream_id = pol_id
        print(f"[Swarm] Auto-spawned polish task {pol_id} for {project} before QA")
    else:
        # Polish already queued — find its ID so QA chains to it, not to the triggering task
        pol_task = next(
            (t for t in existing if t.get("type") == "polish" and t.get("status") in ("pending", "in_progress", "failed")),
            None,
        )
        if pol_task:
            upstream_id = pol_task["id"]

    qa_id = f"qa-auto-{project}-{now}"
    qa_desc = (
        f"Auto harness QA: run synchronous checkpoint tests against the game logic ({qa_reason})"
        if has_harness else
        f"Auto QA: playtest and verify core game loop is functional after recent changes ({qa_reason})"
    )
    qa_deps = tc.append_project_head(
        db, project, [upstream_id], task_id=qa_id, ensure_head=True
    )
    db.task_upsert({
        "id": qa_id,
        "project": project,
        "type": qa_type,
        "description": qa_desc,
        "priority": 75,
        "status": "pending",
        "dependencies": qa_deps,
        "metadata": stamp_experiment_metadata(project, {}),
        "attempts": 0,
        "max_attempts": 2,
    })
    print(f"[Swarm] Auto-spawned {qa_type} task {qa_id} for {project} {qa_reason} (deps: {len(qa_deps)} task(s))")


# ---------------------------------------------------------------------------
# 4. Auto-playthrough
# ---------------------------------------------------------------------------

def auto_spawn_playthrough_task(
    project: str,
    task_id: str,
    task_type_finished: str,
    workspace: Path,
    validation_failed: bool,
    spawned_continuation: bool,
    is_recovery_task: bool,
    enabled: bool,
) -> None:
    """Spawn/rerun a per-project playthrough bot after QA proves basic readiness."""
    if not enabled:
        return
    if validation_failed or spawned_continuation or is_recovery_task:
        return
    if task_type_finished not in {"qa", "harness_qa", "hybrid_qa", "scenario_qa"}:
        return

    project_path = workspace / project
    if not _project_kind.is_game(project_path):
        return

    db = _db()
    existing = db.task_get_by_project(project)
    has_active_playthrough = any(
        t.get("type") == "playthrough_bot"
        and t.get("status") in ("pending", "in_progress")
        for t in existing
    )
    if has_active_playthrough:
        return

    now = int(time.time())
    play_id = f"playthrough-auto-{project}-{now}"
    tc = _task_chains()
    deps = tc.append_project_head(
        db, project, [task_id], task_id=play_id, ensure_head=True
    )
    desc = (
        "Auto playthrough bot: build or update this project's deterministic "
        "completion bot on top of swarm.tools.playthrough_kit. Infer the "
        "intended player loop from this project's code/UI/state, write or "
        "update tests/playthrough_bot.py, and self-test until a fresh run "
        "exits 0 with PLAYTHROUGH_RESULT outcome=complete, "
        "progress.completed=true, and project-specific agency evidence. "
        "Do not centralize game-specific bot logic in swarm-controller; this "
        "project owns its own bot."
    )
    db.task_upsert({
        "id": play_id,
        "project": project,
        "type": "playthrough_bot",
        "description": desc,
        "priority": 70,
        "status": "pending",
        "dependencies": deps,
        "metadata": stamp_experiment_metadata(project, {
            "auto_spawned": True,
            "playthrough_auto": True,
            "trigger_task_id": task_id,
            "trigger_task_type": task_type_finished,
        }, stable=True),
        "attempts": 0,
        "max_attempts": 2,
    })
    print(f"[Swarm] Auto-spawned playthrough_bot task {play_id} for {project} after {task_type_finished}")

    # Check the game can be won before spending bot hours on it -- once per
    # project; a later bot rerun reuses the committed BALANCE_REPORT.md.
    if not (project_path / "BALANCE_REPORT.md").exists():
        from swarm import balance_check as _balance
        _balance.spawn_balance_check(
            db, _al().DATA_DIR, project, play_id, play_id,
            reason="a new playthrough bot is about to be built; check the game is winnable first",
            extra_deps=[d for d in deps if d != play_id],
        )
