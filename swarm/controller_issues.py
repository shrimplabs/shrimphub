"""What agents tell the operator: the inbox in ``data/controller_issues.jsonl``.

One JSON line per report. ``kind`` says which: ``controller`` (a suspected
controller bug, report_controller_issue tool; rows written before 2026-11-16
have no ``kind``), ``blocked`` (a task its agent could not finish, see
swarm.blocked) and ``unblocked`` (the operator's release of one). The file is
part of the research record: nothing here deletes or rewrites a line.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

FILE_NAME = "controller_issues.jsonl"
MAX_PER_TASK = 3
SUMMARY_MAX = 300
DETAILS_MAX = 4000

# The trial agent (2026-11-16) filed its report and then spent sixteen minutes
# looking for the missing tool anyway: the reply has to say its part is done.
REPORTED_MESSAGE = (
    "Reported -- thank you. A person will read it; there is nothing more for you to do about it, and nothing "
    "in the controller's files that will fix it from here. Carry on with the rest of your task. If the task "
    "cannot be finished without it, finish what you can and call report_blocked(done, not_done, why)."
)

_lock = threading.Lock()


def read(data_dir, limit: int = 0) -> list[dict]:
    """Reports oldest first; the last *limit* when it is positive."""
    try:
        lines = (Path(data_dir) / FILE_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    reports = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            reports.append(row)
    return reports[-limit:] if limit > 0 else reports


def kind_of(row: dict) -> str:
    return row.get("kind") or "controller"


def _write(data_dir, row: dict) -> None:
    path = Path(data_dir) / FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def append(data_dir, *, kind: str, project: str, summary: str, details: str = "", task_id: str = "",
           agent_id: str = "") -> dict:
    """Append one row of *kind* with no per-task cap; returns the row."""
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind,
        "project": project, "task_id": task_id or "", "agent_id": agent_id or "",
        "summary": " ".join(str(summary or "").split())[:SUMMARY_MAX], "details": str(details or "")[:DETAILS_MAX],
    }
    with _lock:
        _write(data_dir, row)
    return row


def record(data_dir, *, project: str, summary: str, details: str = "", task_id: str = "",
           agent_id: str = "") -> dict:
    """Append one report. A task may file MAX_PER_TASK; later ones are turned
    away with a message, not an error the agent should chase."""
    summary = " ".join(str(summary or "").split())[:SUMMARY_MAX]
    if not summary:
        return {"ok": False, "error": "summary is required: one sentence saying what the controller did wrong."}
    with _lock:
        if task_id and sum(1 for r in read(data_dir)
                           if r.get("task_id") == task_id and kind_of(r) == "controller") >= MAX_PER_TASK:
            return {"ok": False, "error": f"This task has already filed {MAX_PER_TASK} controller reports and "
                                          "they are kept. Carry on with your task."}
        _write(data_dir, {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": "controller",
            "project": project, "task_id": task_id or "", "agent_id": agent_id or "",
            "summary": summary, "details": str(details or "")[:DETAILS_MAX],
        })
    return {"ok": True, "message": REPORTED_MESSAGE}
