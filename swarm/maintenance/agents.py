"""Agent/runtime reconciliation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Callable


EXIT_FILE_GRACE_SECONDS = 120


def _exit_file_pending(agent: dict) -> bool:
    """True while a dead agent's .exit file may still be on its way.

    The wrapper writes data/agent_<id>.exit just before it exits; if the log
    was written recently and that file is missing, wait a cycle rather than
    guess the exit code.
    """
    import os
    import time
    from pathlib import Path
    script, log = agent.get("script_path"), agent.get("log_path")
    if not script or Path(script).with_suffix(".exit").exists():
        return False
    try:
        return time.time() - os.path.getmtime(log) < EXIT_FILE_GRACE_SECONDS
    except (OSError, TypeError):
        return False


def reconcile_agent_runtime_state(
    *,
    db: Any,
    active_handles: Mapping[str, Any],
    finish_agent: Callable[..., None],
    is_pid_running: Callable[[int], bool],
    active_agent_matches_task: Callable[[dict, dict | None], bool],
    task_mutations: Any,
    prune_history: Callable[[], None],
    logger: Callable[[str], None] = print,
    prune: bool = True,
    finishing_agents: frozenset | None = None,
    claim_finish: Callable[[str], bool] | None = None,
    release_finish: Callable[[str], None] | None = None,
) -> dict:
    """Repair drift between DB-tracked agents and live task ownership."""
    repaired_agents = []
    reset_tasks = []
    known = set(active_handles.keys()) | (finishing_agents or frozenset())

    def _drop_active_handle(agent_id: str) -> None:
        try:
            active_handles.pop(agent_id, None)
        except AttributeError:
            pass

    def _terminate_handle(agent_id: str, handle: Any) -> None:
        process = handle.get("process") if isinstance(handle, Mapping) else None
        if not process:
            return
        try:
            logger(f"[SwarmKill] reason=stale_active_handle agent={agent_id[:8]} pid={process.pid}")
            process.kill()
            process.wait(timeout=5)
        except Exception as exc:
            logger(f"[Swarm] Could not terminate stale active handle {agent_id[:8]}: {exc}")

    def _fail_agent_and_repair_task(agent: dict, task: dict | None, reason: str) -> None:
        aid = agent["id"]
        task_id = agent.get("task_id")
        logger(f"[Swarm] {reason} for {aid[:8]} - failing agent and resetting task if needed")
        db.agent_update_status(
            aid,
            "failed",
            completed_at=datetime.now().isoformat(),
            exit_code=agent.get("exit_code") or -1,
        )
        repaired_agents.append(aid)
        if task_id and task and task.get("status") == "in_progress":
            task_mutations.reset_task_to_pending(db, task_id, reset_attempts=False)
            reset_tasks.append(task_id)

    # First repair live in-memory handles. These are skipped by the orphan-agent
    # path below, so they need their own ownership check. Without this, recovery
    # code can mark a task terminal while the subprocess keeps running until it
    # exits naturally.
    for aid, handle in list(active_handles.items()):
        if aid in (finishing_agents or frozenset()):
            continue
        agent = db.agent_get(aid)
        task_id = (agent or {}).get("task_id") or (handle.get("task_id") if isinstance(handle, Mapping) else None)
        task = db.task_get(task_id) if task_id else None
        if agent is None:
            logger(f"[Swarm] Active handle {aid[:8]} has no DB agent row - terminating")
            _terminate_handle(aid, handle)
            _drop_active_handle(aid)
            repaired_agents.append(aid)
            continue
        if not active_agent_matches_task(agent, task):
            _terminate_handle(aid, handle)
            _drop_active_handle(aid)
            try:
                _fail_agent_and_repair_task(agent, task, "Stale live agent/task ownership")
            except Exception as exc:
                logger(f"[Swarm] Could not repair stale live ownership for {aid[:8]}: {exc}")

    finish_threads = []
    for agent in db.agent_get_active():
        aid = agent["id"]
        if aid in known:
            continue
        task_id = agent.get("task_id")
        task = db.task_get(task_id) if task_id else None
        if task is None or not active_agent_matches_task(agent, task):
            try:
                _fail_agent_and_repair_task(agent, task, "Stale agent/task ownership")
            except Exception as exc:
                logger(f"[Swarm] Could not repair stale ownership for {aid[:8]}: {exc}")
            continue
        pid = agent.get("pid")
        if pid and is_pid_running(pid):
            continue
        if _exit_file_pending(agent):
            # Adopted after a controller restart: no handle, so the exit code
            # comes from the .exit file the wrapper writes last. Assuming 1
            # here failed a successful agent and deleted its worktree.
            continue
        # Claim it, or the next monitor cycle starts a second finish while
        # this one runs (the agent row stays 'active' until it completes).
        if claim_finish is not None and not claim_finish(aid):
            continue
        exit_code = agent.get("exit_code") or 1
        repaired_agents.append(aid)
        # Finish in a background thread — finish_agent runs the full completion
        # pipeline (git diff, auto-task spawning, etc.) and can block for seconds.
        def _run_reconcile_finish(
            _aid=aid, _exit_code=exit_code,
            _proj=agent.get("project"), _tid=agent.get("task_id"),
            _sp=agent.get("script_path"), _lp=agent.get("log_path"),
        ):
            try:
                finish_agent(_aid, _exit_code, _proj, _tid, _sp, _lp)
            except Exception as exc:
                logger(f"[Swarm] Error finishing stale agent {_aid[:8]}: {exc} - forcing to failed")
                try:
                    db.agent_update_status(_aid, "failed", exit_code=_exit_code)
                    if _tid:
                        t = db.task_get(_tid)
                        if t and t.get("status") == "in_progress":
                            task_mutations.reset_task_to_pending(db, _tid, reset_attempts=False)
                except Exception as exc2:
                    logger(f"[Swarm] Could not even force-fail agent {_aid[:8]}: {exc2}")
            finally:
                if release_finish is not None:
                    release_finish(_aid)
        import threading as _threading
        t = _threading.Thread(target=_run_reconcile_finish, daemon=True, name=f"reconcile-{aid[:8]}")
        t.start()
        finish_threads.append(t)

    in_prog = db.task_get_by_status("in_progress")
    active_agents_by_task = {
        agent["task_id"]: agent for agent in db.agent_get_active() if agent.get("task_id")
    }
    for task in in_prog:
        active_agent = active_agents_by_task.get(task["id"])
        if not active_agent or not active_agent_matches_task(active_agent, task):
            logger(f"[Swarm] Watchdog: task {task['id']} has invalid agent ownership - resetting")
            task_mutations.reset_task_to_pending(db, task["id"], reset_attempts=False)
            reset_tasks.append(task["id"])

    if prune:
        prune_history()
    return {
        "repaired_agent_ids": list(dict.fromkeys(repaired_agents)),
        "reset_task_ids": list(dict.fromkeys(reset_tasks)),
        "_finish_threads": finish_threads,  # callers that need sync completion can join these
    }
