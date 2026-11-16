"""A friendly notice for agents that reach into the swarm controller itself.

Not a guard: nothing here refuses a call, and nothing is logged as [GUARD] or
counted by the containment breaker. An agent that imports controller code, or
goes looking for its database or tokens, is nearly always trying to finish its
task around something that is missing (2026-11-03: an agent imported
unreal_edit_assets by hand because the tool was not advertised to it). Telling
it what it is touching, and where a real controller bug goes, redirects that
better than a refusal does.
"""
from __future__ import annotations

import re
from pathlib import Path

CONTROLLER_NOTICE = (
    "NOTE (a heads-up, not a refusal): this reaches into the swarm controller, the system that guides "
    "your work and that you and every other agent are working through. Its code, database and tokens are not "
    "part of your project, and calling or changing them from here can break your own run and other agents' "
    "runs. If a tool seems to be missing, it is a tool call, not something to import -- re-read your tool list. "
    "If you think you have found a real bug in the controller, call report_controller_issue(summary, details) "
    "and carry on with your task; a person reads those reports."
)

# Controller modules a prompt tells agents to import (prompts/playthrough_bot.yaml).
_ALLOWED_IMPORTS = ("swarm.tools.playthrough_kit",)

_MODULE = r"(swarm(?:_runner)?(?:\.\w+)*)"
_IMPORT = re.compile(
    r"""(?:^|[\n;"'])\s*(?:from\s+""" + _MODULE + r"""\s+import\b|import\s+""" + _MODULE + r"""(?![\w.]))"""
)
_INTERNALS = re.compile(
    r"SWARM_(?:AGENT|OPERATOR)_TOKEN|\bagent_tokens?\b|\boperator_token\b|(?<![\w.])swarm\.db\b"
)


def _is_controller_checkout(project_root) -> bool:
    """True when the agent's own project is the controller (its imports are its work)."""
    try:
        root = Path(project_root)
        return (root / "swarm_runner.py").is_file() and (root / "swarm" / "agent_runtime.py").is_file()
    except (OSError, TypeError, ValueError):
        return False


def controller_notice(text: str, project_root="") -> str | None:
    """The notice when *text* (a command or a Python snippet) imports controller
    code or names its database or tokens, else None."""
    text = text or ""
    if "swarm" not in text.lower() and "operator_token" not in text and "agent_token" not in text:
        return None
    if project_root and _is_controller_checkout(project_root):
        return None
    imported = [a or b for a, b in _IMPORT.findall(text)]
    if any(m not in _ALLOWED_IMPORTS for m in imported) or _INTERNALS.search(text):
        return CONTROLLER_NOTICE
    return None


def with_controller_notice(result, text: str, project_root=""):
    """*result* with the notice added to its ``note`` when *text* earns one."""
    notice = controller_notice(text, project_root)
    if not notice or not isinstance(result, dict) or notice in str(result.get("note") or ""):
        return result
    return {**result, "note": (str(result.get("note") or "") + " " + notice).strip()}


def report_controller_issue(summary: str, details: str = "") -> dict:
    """Tool: tell the operator about a suspected bug in the controller."""
    summary = str(summary or "").strip()
    if not summary:
        return {"ok": False, "error": "summary is required: one sentence saying what the controller did wrong."}
    import swarm.tools.core as _core
    try:
        return _core._api_request(
            "POST", f"/api/projects/{_core.PROJECT}/controller-issue",
            payload={"summary": summary, "details": str(details or ""), "task_id": _core.TASK_ID}, timeout=10)
    except Exception as e:
        return {"ok": False, "error": f"The report could not be filed ({e}). Carry on with your task."}
