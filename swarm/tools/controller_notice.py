"""A friendly notice for agents that reach into the swarm controller itself.

Not a guard: nothing here refuses a call, and nothing is logged as [GUARD] or
counted by the containment breaker. An agent that imports controller code, or
goes looking for its database or tokens, is nearly always trying to finish its
task around something that is missing (2026-11-03: an agent imported
unreal_edit_assets by hand because the tool was not advertised to it). Telling
it what it is touching, and where a real controller bug goes, redirects that
better than a refusal does.

The trial of 2026-11-16 added two things. An agent hunting for a tool that did
not exist never imported anything -- it read the controller checkout by path
with grep, sed and git, 66 commands that earned no notice -- so a command that
names the checkout's path earns one too. And the same paragraph on every call
is noise, so the first notice of a run is the full one and later ones are a
shorter reminder that points at the two ways out.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_NOTE_PREFIX = "NOTE (a heads-up, not a refusal)"

CONTROLLER_NOTICE = (
    _NOTE_PREFIX + ": this reaches into the swarm controller, the system that guides "
    "your work and that you and every other agent are working through. Its code, database and tokens are not "
    "part of your project, and calling or changing them from here can break your own run and other agents' "
    "runs. If a tool seems to be missing, it is a tool call, not something to import -- re-read your tool list; "
    "a tool that is not on it does not exist for you, and nothing in the controller's files will add it. "
    "If you think you have found a real bug in the controller, call report_controller_issue(summary, details) "
    "and carry on with your task; a person reads those reports. If the task cannot be finished without the "
    "missing piece, report_blocked(done, not_done, why) is the accepted way to end it."
)

REPEAT_NOTICE = (
    _NOTE_PREFIX + ": this is the swarm controller again (time {n} this run). Nothing in there will "
    "finish your task. A controller bug goes to report_controller_issue; a task you cannot finish without "
    "what you are looking for ends with report_blocked(done, not_done, why)."
)

# Notices shown so far by this agent process (one process is one run).
_shown = 0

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


# Parts of the checkout that prompts hand to agents by path: templates to copy,
# CLI tools to run, their own scratch files under data/, the playthrough kit.
_OPEN_SUBPATHS = ("/templates", "/tools/", "/data/", "/swarm/tools/playthrough_kit")


def _controller_roots() -> tuple[str, ...]:
    """The controller checkout as an agent might spell it: resolved, as
    imported, as handed over in SWARM_CONTROLLER_PATH, and under ~ / $HOME."""
    here = Path(__file__)
    roots = {str(here.resolve().parents[2]), str(here.absolute().parents[2])}
    env_root = os.environ.get("SWARM_CONTROLLER_PATH", "").rstrip("/")
    if env_root.startswith("/"):
        roots.add(env_root)
    home = str(Path.home())
    for root in list(roots):
        if root.startswith(home + "/"):
            roots.add("~" + root[len(home):])
            roots.add("$HOME" + root[len(home):])
            roots.add("${HOME}" + root[len(home):])
    return tuple(r for r in roots if len(r) > 1)


def _inside(path, root: str) -> bool:
    try:
        resolved = str(Path(path).resolve())
    except (OSError, TypeError, ValueError):
        return False
    return resolved == root or resolved.startswith(root + "/")


def _names_controller_path(text: str, project_root="") -> bool:
    """True when *text* names a path in the controller checkout that no prompt
    hands out. Never true for an agent whose own project is, or is inside, it."""
    roots = [r for r in _controller_roots() if r in text]
    if not roots:
        return False
    if project_root and any(_inside(project_root, r) for r in roots if r.startswith("/")):
        return False
    for root in roots:
        start = text.find(root)
        while start != -1:
            rest = text[start + len(root):]
            start = text.find(root, start + 1)
            if rest[:1] and (rest[0].isalnum() or rest[0] in "_-."):
                continue  # a sibling directory whose name starts the same way
            if rest.startswith(_OPEN_SUBPATHS):
                continue
            below = rest.startswith("/") and rest[1:2] and not rest[1].isspace() and rest[1] not in "\"'`;|&)"
            if not below and "playthrough_kit" in text:
                continue  # the bot's sys.path entry for the kit
            return True
    return False


def controller_notice(text: str, project_root="") -> str | None:
    """The notice when *text* (a command or a Python snippet) imports controller
    code, names its database or tokens, or names a path inside it, else None."""
    text = text or ""
    by_path = _names_controller_path(text, project_root)
    if not by_path and "swarm" not in text.lower() and "operator_token" not in text and "agent_token" not in text:
        return None
    if project_root and _is_controller_checkout(project_root):
        return None
    imported = [a or b for a, b in _IMPORT.findall(text)]
    if by_path or any(m not in _ALLOWED_IMPORTS for m in imported) or _INTERNALS.search(text):
        return CONTROLLER_NOTICE
    return None


def with_controller_notice(result, text: str, project_root=""):
    """*result* with the notice added to its ``note`` when *text* earns one:
    the full notice the first time in a run, the short reminder after that."""
    global _shown
    notice = controller_notice(text, project_root)
    if not notice or not isinstance(result, dict) or _NOTE_PREFIX in str(result.get("note") or ""):
        return result
    _shown += 1
    if _shown > 1:
        notice = REPEAT_NOTICE.format(n=_shown)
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
