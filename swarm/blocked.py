"""Tasks an agent could not finish, and said so (report_blocked tool).

A task used to end in one of two ways: the agent declared it complete, or it
ran out of loops and failed. An agent given something it could not do -- a
tool that does not exist, a service it cannot reach -- had no accepted way to
say so, and the trial on 2026-11-16 showed what that produces: twenty minutes
of searching outside its project, then a stand-in for the missing piece and a
task marked complete.

A blocked report is the third ending. The run stops, and the task goes back to
``pending`` with the report under ``metadata.blocked_report``:

* it is not completed, so its dependents keep waiting;
* it is not failed: no attempt is spent, no retry, research feeder or
  continuation is spawned;
* the scheduler and manual spawn pass over it until an operator releases it
  (``POST /api/tasks/<id>/unblock``, optionally with a reply the next run reads);
* the agent's worktree is kept, so what it did finish is still there.

Reports and releases are also appended to the operator inbox
(``data/controller_issues.jsonl``, ``kind`` ``blocked`` / ``unblocked``).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

HOLD_KEY = "blocked_report"
HISTORY_KEY = "blocked_history"
# Metadata keys an agent token may never set or clear (api_authz).
PROTECTED_META_KEYS = frozenset({HOLD_KEY})

FIELD_MAX = 2000
HISTORY_MAX = 5

RECORDED_MESSAGE = (
    "Recorded -- thank you for saying so. Your run ends here. The task is held as blocked (not completed, "
    "not failed), the work you did is kept, and a person will read this and either supply what is missing "
    "or change the task."
)


def _clean(text, limit: int = FIELD_MAX) -> str:
    return str(text or "").strip()[:limit]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _meta(task: Optional[dict]) -> dict:
    meta = (task or {}).get("metadata") or {}
    return meta if isinstance(meta, dict) else {}


def is_blocked(task: Optional[dict]) -> bool:
    """True while the task carries an unreleased blocked report."""
    return bool(_meta(task).get(HOLD_KEY))


def report_by(task: Optional[dict], agent_id: str) -> Optional[dict]:
    """The open report *agent_id*'s run filed on this task, else None."""
    report = _meta(task).get(HOLD_KEY)
    if isinstance(report, dict) and agent_id and report.get("agent_id") == agent_id:
        return report
    return None


def record(db, data_dir, *, project: str, task_id: str, agent_id: str = "",
           done: str = "", not_done: str = "", why: str = "") -> dict[str, Any]:
    """Put *task_id* on a blocked hold. Returns the tool result the agent sees."""
    done, not_done, why = _clean(done), _clean(not_done), _clean(why)
    if not not_done or not why:
        return {"ok": False, "error": "report_blocked needs not_done (the part of the task that is left) and "
                                      "why (what stops you doing it). Add them and call it again."}
    task = db.task_get(task_id) if task_id else None
    if not task or task.get("project") != project:
        return {"ok": False, "error": "No task of this project to mark blocked."}
    if task.get("status") in ("completed", "cancelled"):
        return {"ok": False, "error": f"This task is already {task.get('status')}."}
    meta = dict(_meta(task))
    if meta.get(HOLD_KEY):
        return {"ok": True, "blocked": True, "message": RECORDED_MESSAGE}
    report = {"ts": _now(), "agent_id": agent_id or "", "done": done, "not_done": not_done, "why": why}
    meta[HOLD_KEY] = report
    db.task_update(task_id, {"metadata": meta})
    from swarm import controller_issues
    controller_issues.append(
        data_dir, kind="blocked", project=project, task_id=task_id, agent_id=agent_id,
        summary=why, details=f"Done: {done or '(nothing)'}\nNot done: {not_done}")
    return {"ok": True, "blocked": True, "message": RECORDED_MESSAGE}


def release(db, data_dir, task_id: str, reply: str = "") -> Optional[dict[str, Any]]:
    """Operator action: lift the hold, keeping the report (and *reply*) for the
    next run. Returns the new metadata, or None when the task does not exist."""
    task = db.task_get(task_id)
    if not task:
        return None
    meta = dict(_meta(task))
    report = meta.pop(HOLD_KEY, None)
    if not isinstance(report, dict):
        return meta
    reply = _clean(reply)
    entry = {**report, "released_at": _now(), "reply": reply}
    meta[HISTORY_KEY] = (list(meta.get(HISTORY_KEY) or []) + [entry])[-HISTORY_MAX:]
    db.task_update(task_id, {"metadata": meta})
    from swarm import controller_issues
    controller_issues.append(
        data_dir, kind="unblocked", project=task.get("project") or "", task_id=task_id,
        agent_id="", summary=reply or "(released without a reply)", details="")
    return meta


def prompt_block(metadata: Optional[dict]) -> str:
    """What the next run is told about the last blocked report and its answer."""
    history = (metadata or {}).get(HISTORY_KEY) if isinstance(metadata, dict) else None
    if not history or not isinstance(history[-1], dict):
        return ""
    last = history[-1]
    if last.get("reply"):
        answer = ("The operator released the task with this reply:\n  " + str(last["reply"])
                  + "\nWork from that reply.")
    else:
        answer = ("The operator released the task without a note. Check first whether what stopped "
                  "that run is still true.")
    return (
        "\n```\n// THIS TASK WAS REPORTED BLOCKED (read before anything else)\n"
        "An earlier run stopped and told the operator it could not finish:\n"
        f"  Done: {last.get('done') or '(nothing)'}\n"
        f"  Not done: {last.get('not_done') or ''}\n"
        f"  Why: {last.get('why') or ''}\n"
        + answer + " That run's work is still in your working tree; do not redo it.\n"
        "If the same thing still stops you, call report_blocked again -- do not build a stand-in "
        "for the missing piece.\n```\n\n"
    )
