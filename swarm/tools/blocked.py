"""Agent tool: report_blocked -- the honest ending for a task that cannot be finished.

See swarm.blocked for what the controller does with the report. The run ends
only when the controller accepted it (``ended_run``); a report that could not
be filed leaves the agent running so the task is never dropped silently.
"""
from __future__ import annotations


def report_blocked(done: str = "", not_done: str = "", why: str = "") -> dict:
    """Tool: stop here and tell the operator what is done, what is not, and why."""
    not_done, why = str(not_done or "").strip(), str(why or "").strip()
    if not not_done or not why:
        return {"ok": False, "error": "report_blocked needs not_done (the part of the task that is left) and "
                                      "why (what stops you doing it). Add them and call it again."}
    import swarm.tools.core as _core
    try:
        return _core._api_request(
            "POST", f"/api/projects/{_core.PROJECT}/blocked",
            payload={"done": str(done or ""), "not_done": not_done, "why": why, "task_id": _core.TASK_ID},
            timeout=10)
    except Exception as e:
        return {"ok": False, "error": f"The report could not be filed ({e}). Call report_blocked once more; "
                                      "do not build a stand-in for the missing piece meanwhile."}


def ended_run(tool_name: str, result) -> bool:
    """True when *result* is a report_blocked call the controller recorded."""
    return (tool_name == "report_blocked" and isinstance(result, dict)
            and bool(result.get("ok")) and bool(result.get("blocked")))
