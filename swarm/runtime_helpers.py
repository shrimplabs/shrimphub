"""
swarm.runtime_helpers -- path normalization, file locking, API helpers,
                         project activity context, and lock-conflict handoff.

Extracted from agent_runtime.py. All functions read config from
agent_runtime at call-time via lazy import to avoid capturing stale values.
"""

from __future__ import annotations

import json
import os
import sqlite3
import urllib.request as _ur
from swarm.agent_token import agent_auth_headers
from pathlib import Path


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _normalized_report_path(path: str) -> str:
    raw = (path or "").strip()
    if not raw:
        return ""
    try:
        from swarm.tools._shared import _project_root
        candidate = Path(raw)
        if candidate.is_absolute():
            root = Path(_project_root()).resolve()
            resolved = candidate.resolve()
            if resolved == root:
                return ""
            if root in resolved.parents:
                return resolved.relative_to(root).as_posix()
    except Exception:
        pass
    return raw.replace("\\", "/").lstrip("./")


def _normalized_project_file_path(path: str) -> str:
    import swarm.agent_runtime as _rt
    from swarm.tools._shared import _project_root
    raw = (path or "").strip()
    if not raw:
        return ""
    try:
        project_root = Path(_project_root())
        root_resolved = project_root.resolve()
        raw_path = Path(raw)
        if raw_path.is_absolute():
            candidate = raw_path.resolve()
        else:
            candidate = (root_resolved / raw_path).resolve()
        if os.path.commonpath([str(root_resolved), str(candidate)]) == str(root_resolved):
            return candidate.relative_to(root_resolved).as_posix()
        return candidate.as_posix().lstrip("./")
    except Exception:
        return Path(raw).as_posix().lstrip("./")


# ---------------------------------------------------------------------------
# Project activity context (for sibling-task coordination)
# ---------------------------------------------------------------------------

def _load_project_activity_context(limit: int = 8) -> str:
    import swarm.agent_runtime as _rt
    if not _rt.PROJECT:
        return ""
    try:
        db_path = Path(_rt.DATA_DIR) / "swarm.db"
        if not db_path.exists():
            return ""
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                select id, type, status, dependencies, description
                from tasks
                where project = ?
                  and id != ?
                  and status in ('in_progress', 'pending')
                order by
                  case status when 'in_progress' then 0 else 1 end,
                  created asc
                limit ?
                """,
                (_rt.PROJECT, _rt.TASK_ID, limit),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return ""

        active: list[str] = []
        pending: list[str] = []
        for row in rows:
            desc = (row["description"] or "").splitlines()[0].strip()
            short = desc[:100] + ("..." if len(desc) > 100 else "")
            try:
                deps = json.loads(row["dependencies"] or "[]")
            except Exception:
                deps = []
            item = f"{row['id']} ({row['type']}) — {short or 'no description'}"
            if deps:
                item += f" | deps: {', '.join(deps[:3])}"
                if len(deps) > 3:
                    item += ", ..."
            if row["status"] == "in_progress":
                active.append(item)
            else:
                pending.append(item)

        lines = [
            "## Live Project Activity",
            "Other tasks on this project may be running in parallel. Coordinate to avoid duplicate work, shared-file collisions, and repeated broad validation.",
        ]
        if active:
            lines.append("Active sibling tasks:")
            lines.extend(f"- {item}" for item in active)
        if pending:
            lines.append("Nearby pending tasks:")
            lines.extend(f"- {item}" for item in pending[: max(0, limit - len(active))])
        lines.append(
            "Use broadcast_read() early and before shared-file edits or broad validation. "
            "Use broadcast_write() as a bounded checkpoint: one early shared-file claim if needed, one finding when you discover a blocker/root cause that affects siblings, and one final handoff when you finish or create bug/recovery follow-up. "
            "Do not turn broadcasts into routine progress chatter."
        )
        return "\n".join(lines)
    except Exception:
        return ""


_PLAN_CONTEXT_MAX_TASKS = 80


def _is_integration_task(task_id: str, desc: str, metadata: dict | None) -> bool:
    if (metadata or {}).get("is_integration_task") or task_id.startswith("integration-"):
        return True
    head = (desc or "").lstrip()
    return head.startswith("Integration:") or "CONTINUATION of task integration-" in head[:200]


def _load_plan_context() -> str:
    """The project's remaining plan, for pipeline agents.

    Pipeline phases build their own prompts, so the legacy loop's
    _load_project_activity_context never reached them: no agent knew which
    pending task owned what, and integration passes built systems that later
    tasks were planned to build (lantern-keeper integration wrote
    ALanternGameMode while t14 was pending).  Lists in-progress siblings,
    tasks that build on this one, and every pending task; integration tasks
    get extra rules."""
    import swarm.agent_runtime as _rt
    if not _rt.PROJECT:
        return ""
    try:
        db_path = Path(_rt.DATA_DIR) / "swarm.db"
        if not db_path.exists():
            return ""
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "select id, type, status, dependencies, description from tasks "
                "where project = ? and id != ? and status in ('in_progress', 'pending') "
                "order by case status when 'in_progress' then 0 else 1 end, priority desc, created asc",
                (_rt.PROJECT, _rt.TASK_ID),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return ""
    if not rows:
        return ""

    def first_line(desc: str) -> str:
        line = ""
        for raw in (desc or "").splitlines():
            raw = raw.strip()
            if raw and not raw.startswith("#") and not raw.startswith("CONTINUATION") and not raw.startswith("RECOVERY NOTE"):
                line = raw
                break
        return line[:160] + ("..." if len(line) > 160 else "")

    def deps_of(row) -> list:
        try:
            return json.loads(row["dependencies"] or "[]")
        except Exception:
            return []

    active = [r for r in rows if r["status"] == "in_progress"]
    pending = [r for r in rows if r["status"] == "pending"]
    dependents = [r for r in pending if _rt.TASK_ID in deps_of(r)]

    lines = ["## Project Plan (remaining work)",
             "Other tasks own the work below. Do NOT implement what a listed task will build -- "
             "stay inside your own task. If you need something a pending task will provide, "
             "use the narrowest interface you can and note it; do not build that task's system."]
    if active:
        lines.append("In progress now (running in parallel; do not edit their files):")
        lines.extend(f"- {r['id']} ({r['type']}): {first_line(r['description'])}" for r in active)
    if dependents:
        lines.append("Tasks that build on yours (leave these parts to them; make your work easy to extend):")
        lines.extend(f"- {r['id']}: {first_line(r['description'])}" for r in dependents)
    shown = pending[:_PLAN_CONTEXT_MAX_TASKS]
    lines.append(f"All pending tasks ({len(pending)}):")
    lines.extend(f"- {r['id']}: {first_line(r['description'])}" for r in shown)
    if len(pending) > len(shown):
        lines.append(f"- ... and {len(pending) - len(shown)} more")

    if _is_integration_task(_rt.TASK_ID, _rt.TASK_DESC, getattr(_rt, "TASK_METADATA", {})):
        lines += [
            "",
            "INTEGRATION RULES (you are an integration pass):",
            "1. Connect COMPLETED work only: fix broken references, missing includes/registrations, "
            "mismatched names or signatures, and make everything compile together.",
            "2. Never build a system that a pending task above covers (e.g. a GameMode, HUD, level, "
            "or spawner that has its own task). Leave it for that task.",
            "3. If completed work needs a connection that NO pending task covers, do not build it "
            "inline: create a task for it with create_task (depending on the tasks it needs), "
            "then finish.",
            "4. If everything completed is already connected, say so and output the completion "
            "signal -- an integration pass with nothing to fix is a success.",
        ]
    return "\n".join(lines)


def _has_active_sibling_tasks() -> bool:
    import swarm.agent_runtime as _rt
    if not _rt.PROJECT or not _rt.TASK_ID:
        return False
    try:
        db_path = Path(_rt.DATA_DIR) / "swarm.db"
        if not db_path.exists():
            return False
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                """
                select 1
                from tasks
                where project = ?
                  and id != ?
                  and status = 'in_progress'
                limit 1
                """,
                (_rt.PROJECT, _rt.TASK_ID),
            ).fetchone()
        finally:
            conn.close()
        return row is not None
    except Exception:
        return False


# ---------------------------------------------------------------------------
# File locking via API
# ---------------------------------------------------------------------------

def _take_operator_hint(log_fn=None) -> str | None:
    """Return (and consume) a hint written by POST /api/agents/<id>/hint.

    Every agent loop calls this once per turn -- the legacy loop and each
    pipeline phase -- so an operator can steer a running agent.
    """
    import swarm.agent_runtime as _rt
    hint_path = Path(_rt.DATA_DIR) / f"agent_{_rt.TASK_ID}.hint"
    if not hint_path.exists():
        return None
    try:
        content = hint_path.read_text(encoding="utf-8", errors="replace").strip()
        hint_path.unlink(missing_ok=True)
    except Exception as exc:
        if log_fn:
            log_fn(f"[Hint] Failed to read hint file: {exc}")
        return None
    if not content:
        return None
    if log_fn:
        log_fn(f"[Hint] Injected operator hint ({len(content)} chars)")
    return f"[OPERATOR HINT]\n{content}\n\nTake this into account before your next action."


def _lock_project_file(path: str) -> dict:
    import swarm.agent_runtime as _rt
    rel_path = _normalized_project_file_path(path)
    if not _rt.PROJECT or not _rt.TASK_ID or not rel_path:
        return {"ok": False, "error": "cannot lock empty file path"}
    try:
        payload = json.dumps({
            "file_path": rel_path,
            "agent_id": _rt.TASK_ID,
            "task_id": _rt.TASK_ID,
        }).encode()
        req = _ur.Request(
            f"http://localhost:{_rt.API_PORT}/api/projects/{_rt.PROJECT}/lock",
            data=payload,
            headers={"Content-Type": "application/json", **agent_auth_headers()},
            method="POST",
        )
        with _ur.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
        if result.get("success"):
            _rt.CLAIMED_FILE_PATHS.add(rel_path)
            return {"ok": True, "file_path": rel_path}
        lock = result.get("lock") or {}
        owner = lock.get("task_id") or lock.get("locked_by")
        if owner and owner != _rt.TASK_ID:
            return {
                "ok": False,
                "error": f"file '{rel_path}' is currently locked by {owner}",
                "locked_by": lock.get("locked_by"),
                "task_id": lock.get("task_id"),
                "file_path": lock.get("file_path") or rel_path,
            }
    except Exception:
        pass

    try:
        with _ur.urlopen(f"http://localhost:{_rt.API_PORT}/api/projects/{_rt.PROJECT}/locks", timeout=10) as resp:
            locks = json.loads(resp.read()).get("locks", {})
        lock = locks.get(rel_path)
        if lock and lock.get("locked_by") != _rt.TASK_ID:
            owner = lock.get("task_id") or lock.get("locked_by") or "another task"
            return {
                "ok": False,
                "error": f"file '{rel_path}' is currently locked by {owner}",
                "locked_by": lock.get("locked_by"),
                "task_id": lock.get("task_id"),
            }
    except Exception:
        pass

    return {"ok": False, "error": f"failed to lock file '{rel_path}'"}


def _unlock_claimed_files() -> None:
    import swarm.agent_runtime as _rt
    if not _rt.PROJECT or not _rt.TASK_ID or not _rt.CLAIMED_FILE_PATHS:
        return
    for rel_path in list(_rt.CLAIMED_FILE_PATHS):
        try:
            payload = json.dumps({
                "file_path": rel_path,
                "agent_id": _rt.TASK_ID,
            }).encode()
            req = _ur.Request(
                f"http://localhost:{_rt.API_PORT}/api/projects/{_rt.PROJECT}/unlock",
                data=payload,
                headers={"Content-Type": "application/json", **agent_auth_headers()},
                method="POST",
            )
            with _ur.urlopen(req, timeout=10):
                pass
        except Exception:
            pass
        finally:
            _rt.CLAIMED_FILE_PATHS.discard(rel_path)


# ---------------------------------------------------------------------------
# Low-level API helpers
# ---------------------------------------------------------------------------

def _api_get_json(path: str) -> dict:
    import swarm.agent_runtime as _rt
    with _ur.urlopen(f"http://localhost:{_rt.API_PORT}{path}", timeout=10) as resp:
        return json.loads(resp.read())


def _api_patch_json(path: str, payload: dict) -> dict:
    import swarm.agent_runtime as _rt
    body = json.dumps(payload).encode()
    req = _ur.Request(
        f"http://localhost:{_rt.API_PORT}{path}",
        data=body,
        headers={"Content-Type": "application/json", **agent_auth_headers()},
        method="PATCH",
    )
    with _ur.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def _api_post_json(path: str, payload: dict) -> dict:
    import swarm.agent_runtime as _rt
    body = json.dumps(payload).encode()
    req = _ur.Request(
        f"http://localhost:{_rt.API_PORT}{path}",
        data=body,
        headers={"Content-Type": "application/json", **agent_auth_headers()},
        method="POST",
    )
    with _ur.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


# ---------------------------------------------------------------------------
# Archive check
# ---------------------------------------------------------------------------

def _is_archived(task_id: str) -> bool:
    """Return True if task_id is in the archived task history."""
    import swarm.orchestrator as _orc
    from swarm import db
    history_file = getattr(_orc, "HISTORY_FILE", None)
    if history_file and history_file.exists():
        try:
            for line in history_file.read_text().splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if entry.get("id") == task_id:
                    return True
        except Exception:
            pass
    try:
        task = db.task_get(task_id)
        if task is not None:
            return task.get("status") in ("completed", "failed", "cancelled")
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Lock-conflict handoff
# ---------------------------------------------------------------------------

def _spawn_lock_conflict_handoff(locked_path: str, owner_task_id: str) -> dict:
    import swarm.agent_runtime as _rt
    from swarm.branch_intent import format_branch_intent, branch_intent_metadata
    if not owner_task_id or owner_task_id == _rt.TASK_ID:
        return {"ok": False, "error": "missing valid owner task for lock handoff"}
    if _rt.LOCK_CONFLICT_HANDOFF and _rt.LOCK_CONFLICT_HANDOFF.get("followup_task_id"):
        return {"ok": True, **_rt.LOCK_CONFLICT_HANDOFF}

    try:
        current_task = (_api_get_json(f"/api/tasks/{_rt.TASK_ID}").get("task") or {})
    except Exception:
        current_task = {}
    inherited_deps: list[str] = []
    seen_deps: set[str] = set()
    for dep in current_task.get("dependencies") or []:
        if not isinstance(dep, str):
            continue
        dep_id = dep.strip()
        if not dep_id or dep_id in seen_deps:
            continue
        seen_deps.add(dep_id)
        inherited_deps.append(dep_id)
    if owner_task_id not in seen_deps:
        inherited_deps.append(owner_task_id)

    intent_task = {
        "id": _rt.TASK_ID,
        "type": _rt.TASK_TYPE,
        "description": _rt.TASK_DESC,
        "metadata": dict(_rt.TASK_METADATA or {}),
    }
    if current_task:
        merged_metadata = dict(intent_task.get("metadata") or {})
        merged_metadata.update(current_task.get("metadata") or {})
        intent_task.update(dict(current_task))
        intent_task["metadata"] = merged_metadata
        if not (intent_task.get("description") or "").strip():
            intent_task["description"] = _rt.TASK_DESC
        if not (intent_task.get("type") or "").strip():
            intent_task["type"] = _rt.TASK_TYPE

    handoff_desc = (
        f"CONTINUATION of task {_rt.TASK_ID} after lock conflict.\n\n"
        f"{format_branch_intent(intent_task, heading='ORIGINAL TASK OBJECTIVE')}\n\n"
        f"This work was blocked because `{locked_path}` is currently owned by sibling task `{owner_task_id}`.\n"
        f"Continue this task only after `{owner_task_id}` completes. Re-check HEAD first: the sibling may have already satisfied part of the requirement.\n"
        f"If the needed change is already present, validate and finish without duplicating work."
    )

    handoff_resp = _api_post_json(
        f"/api/projects/{_rt.PROJECT}/lock-conflict-handoff",
        {
            "blocked_task_id": _rt.TASK_ID,
            "owner_task_id":   owner_task_id,
            "locked_path":     locked_path,
            "task_type":       _rt.TASK_TYPE,
            "priority":        _rt.TASK_PRIORITY,
            "description":     handoff_desc,
            "dependencies":    inherited_deps,
            "metadata":        branch_intent_metadata(intent_task),
        },
    )
    was_created = handoff_resp.get("created", True)
    followup_task = handoff_resp.get("task") or {}
    followup_id = followup_task.get("id")
    if not was_created:
        from swarm.tools.core import log
        log(f"[Swarm] Lock conflict: reusing existing continuation {followup_id} for owner {owner_task_id}")
    if not followup_id:
        return {"ok": False, "error": "failed to create follow-up task"}
    # Safety net: never hand our dependents to a continuation carrying some
    # other task's work (pre-fix servers deduped on lock owner alone).
    own_root = branch_intent_metadata(intent_task).get("branch_intent_root_task_id")
    fu_meta = followup_task.get("metadata") or {}
    fu_root = fu_meta.get("branch_intent_root_task_id") or fu_meta.get("lock_conflict_followup_for")
    if own_root and fu_root and fu_root != own_root:
        from swarm.tools.core import log
        log(f"WARNING: lock handoff returned {followup_id} for {fu_root}, not {own_root} -- not reparenting")
        return {"ok": False, "error": f"handoff returned another task's continuation ({followup_id})"}

    try:
        dependents = _api_get_json(f"/api/tasks/{_rt.TASK_ID}/dependents").get("dependents", [])
    except Exception:
        dependents = []
    reparented: list[str] = []
    for dep in dependents:
        dep_id = dep.get("id")
        if not dep_id:
            continue
        try:
            dep_task = _api_get_json(f"/api/tasks/{dep_id}").get("task") or {}
            deps = list(dep_task.get("dependencies") or [])
            new_deps = [followup_id if d == _rt.TASK_ID else d for d in deps]
            _api_patch_json(f"/api/tasks/{dep_id}", {"dependencies": new_deps})
            reparented.append(dep_id)
        except Exception as exc:
            from swarm.tools.core import log
            log(f"WARNING: failed to reparent dependent {dep_id} to {followup_id}: {exc}")

    try:
        current_meta = dict(_rt.TASK_METADATA or {})
        current_meta.update({
            "lock_conflict_handoff_to": followup_id,
            "lock_conflict_blocked_file": locked_path,
            "lock_conflict_blocked_by": owner_task_id,
            "lock_conflict_reparented_dependents": reparented,
        })
        _api_patch_json(f"/api/tasks/{_rt.TASK_ID}", {"metadata": current_meta})
    except Exception as exc:
        from swarm.tools.core import log
        log(f"WARNING: failed to persist lock conflict metadata on {_rt.TASK_ID}: {exc}")

    _rt.LOCK_CONFLICT_HANDOFF = {
        "followup_task_id": followup_id,
        "blocked_file_path": locked_path,
        "blocked_by_task_id": owner_task_id,
        "reparented_dependents": reparented,
    }
    return {"ok": True, **_rt.LOCK_CONFLICT_HANDOFF}
