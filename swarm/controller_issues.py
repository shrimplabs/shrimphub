"""Controller bug reports filed by agents (report_controller_issue tool).

One JSON line per report in ``data/controller_issues.jsonl``. The file is the
operator's inbox and part of the research record: nothing here deletes or
rewrites a line.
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


def record(data_dir, *, project: str, summary: str, details: str = "", task_id: str = "",
           agent_id: str = "") -> dict:
    """Append one report. A task may file MAX_PER_TASK; later ones are turned
    away with a message, not an error the agent should chase."""
    summary = " ".join(str(summary or "").split())[:SUMMARY_MAX]
    if not summary:
        return {"ok": False, "error": "summary is required: one sentence saying what the controller did wrong."}
    with _lock:
        if task_id and sum(1 for r in read(data_dir) if r.get("task_id") == task_id) >= MAX_PER_TASK:
            return {"ok": False, "error": f"This task has already filed {MAX_PER_TASK} controller reports and "
                                          "they are kept. Carry on with your task."}
        row = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "project": project, "task_id": task_id or "", "agent_id": agent_id or "",
            "summary": summary, "details": str(details or "")[:DETAILS_MAX],
        }
        path = Path(data_dir) / FILE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    return {"ok": True, "message": "Reported -- thank you. Carry on with your task."}
