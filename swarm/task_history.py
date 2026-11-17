"""What was already tried on the same problem, told to the agent that comes next.

An agent starts from its task description. Three things it should have known
were lost on the way during the Switchyard run (2026-11-17):

* A continuation task got two 400-character message tails from the agent it
  continued, not what that agent had worked out.
* A note the operator sent to a running agent died with that agent; the
  operator had to send it again to the next one.
* QA reported a failure, an agent changed the game, the task was marked
  completed, and QA reported the same failure again as a brand new bug. The
  third agent on the screenshot bug started exactly where the first one had.
  The cause was outside the game, so no number of attempts could have fixed it,
  and none of them counted as a failed attempt.

This module keeps those links (``metadata.operator_hints``,
``metadata.closing_summary``, ``metadata.refiled_from`` /
``possible_refile_of`` / ``refile_count``) and turns them into prompt text.
When a failure comes back for the second time a read-only research task runs
before the next fix attempt with one question: can this be fixed inside the
project at all?

Everything here is a note to the agent, never a refusal: the task still runs.
"""

from __future__ import annotations

import math
import re
import uuid
from datetime import datetime
from typing import Any, Iterable, Optional

OPERATOR_HINTS_KEEP = 5
HINT_CHARS = 1200
CLOSING_SUMMARY_CHARS = 1200
LINEAGE_DEPTH = 6
BLOCK_CHARS = 6000

# How many times a failure must have come back before research runs first.
# 1 = the first time it comes back, 2 = the second (default), 0 = never.
REFILE_RESEARCH_THRESHOLD = 2

# Fallback for a QA agent that did not say `same_as`: a new report is taken to
# be "possibly the same" as one of the bugs its QA run followed when the two
# descriptions are close enough and clearly closer than the runner-up. Tuned on
# the six Switchyard reports only (two real pairs scored 0.13 and 0.20, the
# closest unrelated pair 0.09), so it is a weak signal and is worded as one.
SIMILARITY_FLOOR = 0.12
SIMILARITY_LEAD = 1.5

# A task that carries on another task's work (same problem, same branch).
_WORK_PARENT_KEYS = ("continuation_of", "lock_conflict_followup_for")
_QA_TYPES = ("qa", "harness_qa", "hybrid_qa", "scenario_qa")


def _meta(task: Optional[dict]) -> dict:
    return dict((task or {}).get("metadata") or {})


def _short(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _tail(text: Any, limit: int) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else "..." + text[-(limit - 3):]


# ---------------------------------------------------------------------------
# Operator hints
# ---------------------------------------------------------------------------

def record_operator_hint(db: Any, task_id: str, message: str, agent_id: str = "") -> bool:
    """Keep a note the operator sent to a running agent on the task itself.

    The hint file is read once by the agent that is running; a continuation, a
    retry or a re-filed bug is a different agent and never saw it.
    """
    task = db.task_get(task_id) if task_id else None
    if not task or not (message or "").strip():
        return False
    meta = _meta(task)
    hints = list(meta.get("operator_hints") or [])
    hints.append({
        "ts": datetime.now().isoformat(timespec="seconds"),
        "agent_id": agent_id or "",
        "message": message.strip()[:HINT_CHARS],
    })
    meta["operator_hints"] = hints[-OPERATOR_HINTS_KEEP:]
    db.task_update(task_id, {"metadata": meta})
    return True


# ---------------------------------------------------------------------------
# Lineage
# ---------------------------------------------------------------------------

def _work_parent_id(task: Optional[dict]) -> str:
    meta = _meta(task)
    for key in _WORK_PARENT_KEYS:
        if meta.get(key):
            return str(meta[key])
    return ""


def work_parents(db: Any, task: dict) -> list:
    """Tasks whose work this one carries on, nearest first."""
    out, seen, current = [], {task.get("id")}, task
    for _ in range(LINEAGE_DEPTH):
        parent_id = _work_parent_id(current)
        if not parent_id or parent_id in seen:
            break
        parent = db.task_get(parent_id)
        if not parent:
            break
        out.append(parent)
        seen.add(parent_id)
        current = parent
    return out


def root_report(db: Any, task: dict) -> dict:
    """The task a chain of continuations started from (the task itself if none)."""
    parents = work_parents(db, task)
    return parents[-1] if parents else task


def _family(db: Any, root: dict, project_tasks: Optional[list] = None) -> list:
    """A report and every task that carried on its work, oldest first."""
    tasks = project_tasks if project_tasks is not None else (db.task_get_by_project(root.get("project", "")) or [])
    by_id = {t["id"]: t for t in tasks}
    by_id.setdefault(root["id"], root)
    members = [root]
    for t in tasks:
        if t["id"] == root["id"]:
            continue
        current, hops = t, 0
        while current and hops < LINEAGE_DEPTH:
            parent_id = _work_parent_id(current)
            if not parent_id:
                break
            if parent_id == root["id"]:
                members.append(t)
                break
            current, hops = by_id.get(parent_id), hops + 1
    members.sort(key=lambda t: str(t.get("created") or ""))
    return members


def _refile_link(task: dict) -> tuple:
    meta = _meta(task)
    if meta.get("refiled_from"):
        return str(meta["refiled_from"]), True
    if meta.get("possible_refile_of"):
        return str(meta["possible_refile_of"]), False
    return "", False


def earlier_reports(db: Any, task: dict) -> list:
    """Earlier reports of the failure `task` is about, oldest first.

    Each entry: {"report": task, "family": [tasks that worked on it], "sure": bool}.
    """
    out, seen = [], {task.get("id")}
    current = root_report(db, task)
    seen.add(current.get("id"))
    project_tasks = None
    for _ in range(LINEAGE_DEPTH):
        prev_id, sure = _refile_link(current)
        if not prev_id or prev_id in seen:
            break
        prev = db.task_get(prev_id)
        if not prev:
            break
        if project_tasks is None:
            project_tasks = db.task_get_by_project(prev.get("project", "")) or []
        out.append({"report": prev, "family": _family(db, prev, project_tasks), "sure": sure})
        seen.add(prev_id)
        current = prev
    out.reverse()
    return out


# ---------------------------------------------------------------------------
# Was this failure reported before?
# ---------------------------------------------------------------------------

def _words(text: str) -> set:
    text = str(text or "").split("OPERATOR NOTE")[0].split("Evidence screenshot")[0]
    return set(re.findall(r"[a-z][a-z_]{3,}", text.lower()))


def closest_report(description: str, candidates: Iterable[dict], corpus: Iterable[dict] = ()) -> Optional[dict]:
    """The candidate whose description reads most like `description`, or None.

    Rare-word (idf) weighted cosine over the project's bug reports. None unless
    the best candidate clears SIMILARITY_FLOOR and leads the runner-up by
    SIMILARITY_LEAD.
    """
    candidates = [c for c in candidates if c and c.get("description")]
    if not candidates:
        return None
    new_words = _words(description)
    docs = {c["id"]: _words(c["description"]) for c in candidates}
    background = {t["id"]: _words(t.get("description", "")) for t in corpus if t and t.get("id") not in docs}
    everything = list(docs.values()) + list(background.values()) + [new_words]
    df: dict = {}
    for words in everything:
        for w in words:
            df[w] = df.get(w, 0) + 1
    total = len(everything)

    def weight(word: str) -> float:
        return math.log((total + 1) / df[word])

    def norm(words: set) -> float:
        return math.sqrt(sum(weight(w) ** 2 for w in words))

    scored = []
    for cand in candidates:
        words = docs[cand["id"]]
        denom = norm(words) * norm(new_words)
        score = (sum(weight(w) ** 2 for w in words & new_words) / denom) if denom else 0.0
        scored.append((score, cand))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best = scored[0]
    if best_score < SIMILARITY_FLOOR:
        return None
    if len(scored) > 1 and best_score < SIMILARITY_LEAD * scored[1][0]:
        return None
    return best


def followed_bugs(db: Any, qa_task: Optional[dict]) -> list:
    """The bug reports a QA re-run comes after (its dependencies, continuations resolved)."""
    out, seen = [], set()
    for dep_id in (qa_task or {}).get("dependencies") or []:
        dep = db.task_get(dep_id)
        if not dep:
            continue
        root = root_report(db, dep)
        if root.get("type") != "bug" or root["id"] in seen:
            continue
        seen.add(root["id"])
        out.append(root)
    return out


def stamp_refile(db: Any, task: dict) -> dict:
    """Metadata for a new task, with the link to an earlier report of the same failure.

    Called by the controller when a task is created. `refiled_from` as sent by
    the QA agent (create_bug_task's `same_as`) is checked, never trusted: it
    must name a finished bug of the same project. Without it, the bugs the
    filing QA run followed are compared by description (`possible_refile_of`).
    `refile_count` is always computed here.
    """
    meta = _meta(task)
    claimed = meta.pop("refiled_from", None)
    meta.pop("possible_refile_of", None)
    meta.pop("refile_count", None)
    if task.get("type") != "bug":
        return meta
    project = task.get("project", "")
    project_tasks = None

    def finished_report(candidate: Optional[dict]) -> Optional[dict]:
        nonlocal project_tasks
        if not candidate or candidate.get("project") != project:
            return None
        root = root_report(db, candidate)
        if root.get("type") != "bug" or root.get("id") == task.get("id"):
            return None
        if project_tasks is None:
            project_tasks = db.task_get_by_project(project) or []
        # Still being worked on = a duplicate report, not a fix that did not hold.
        if any(t.get("status") != "completed" for t in _family(db, root, project_tasks)):
            return None
        return root

    previous, sure = None, False
    if claimed:
        previous = finished_report(db.task_get(str(claimed)))
        sure = previous is not None
    if previous is None and meta.get("filed_by_task"):
        filer = db.task_get(str(meta["filed_by_task"]))
        if filer and filer.get("project") == project and filer.get("type") in _QA_TYPES:
            candidates = [r for r in (finished_report(b) for b in followed_bugs(db, filer)) if r]
            if project_tasks is None:
                project_tasks = db.task_get_by_project(project) or []
            corpus = [t for t in project_tasks if t.get("type") == "bug" and not _work_parent_id(t)]
            previous = closest_report(task.get("description", ""), candidates, corpus)
    if previous is None:
        return meta
    meta["refiled_from" if sure else "possible_refile_of"] = previous["id"]
    meta["refile_count"] = int(_meta(previous).get("refile_count") or 0) + 1
    return meta


# ---------------------------------------------------------------------------
# Prompt text
# ---------------------------------------------------------------------------

def _what_was_done(task: dict, indent: str = "  ") -> list:
    """Lines saying what the agent(s) on `task` changed, learned and were told."""
    meta = _meta(task)
    lines = []
    evidence = meta.get("completion_evidence") or {}
    diff_stat = str(evidence.get("diff_stat") or meta.get("diff_stat") or "").strip()
    if diff_stat:
        commit = str(evidence.get("commit_hash") or "")[:10]
        lines.append(f"{indent}Changed" + (f" (commit {commit})" if commit else "") + ":")
        stat_lines = [ln.strip() for ln in diff_stat.splitlines() if ln.strip()]
        shown = stat_lines if len(stat_lines) <= 8 else stat_lines[:6] + ["...", stat_lines[-1]]
        lines.extend(f"{indent}  {ln}" for ln in shown)
    if meta.get("closing_summary"):
        lines.append(f"{indent}Its agent said when it finished: {_short(meta['closing_summary'], 700)}")
    notes = meta.get("attempt_notes") or []
    if notes:
        lines.append(f"{indent}Notes from its last unfinished run: {_short(notes[-1].get('notes', ''), 800)}")
    for hint in (meta.get("operator_hints") or [])[-2:]:
        lines.append(f"{indent}The operator told its agent: \"{_short(hint.get('message', ''), 700)}\"")
    return lines


def _refile_section(db: Any, task: dict) -> str:
    reports = earlier_reports(db, task)
    if not reports:
        return ""
    sure = all(r["sure"] for r in reports)
    count = len(reports)
    lines = []
    if sure:
        lines.append("// THIS FAILURE WAS REPORTED AND WORKED ON BEFORE (read before anything else)")
        lines.append(
            "QA reported this failure before. An agent changed the project, the task was marked completed,\n"
            f"and QA then saw the failure again. This is report number {count + 1}."
        )
    else:
        lines.append("// THIS MAY BE A FAILURE THAT WAS WORKED ON BEFORE (read before anything else)")
        lines.append(
            "QA filed this right after the task below was marked completed, and the two reports read alike.\n"
            "QA did not say they are the same failure, so check that first. If they are, the earlier change\n"
            "did not make it go away."
        )
    for entry in reports:
        report = entry["report"]
        lines.append("")
        lines.append(f"Earlier report {report['id']} ({report.get('status', '?')}):")
        lines.append(f"  \"{_short(report.get('description', ''), 320)}\"")
        for member in entry["family"]:
            done = _what_was_done(member, indent="    ")
            if not done:
                continue
            if member["id"] != report["id"]:
                lines.append(f"  Carried on by {member['id']} ({member.get('status', '?')}):")
            lines.extend(done if member["id"] != report["id"] else [ln[2:] for ln in done])
    lines.append("")
    lines.append(
        ("So those changes did not make the failure go away. " if sure else "If it is the same failure: ")
        + "Before you change anything:\n"
        "1. Work out whether this project's code can cause the failure at all. Reproduce it, read what the\n"
        "   earlier changes did, and find why QA still saw it afterwards.\n"
        "2. If the cause is in the project, fix that cause. Do not add another layer on top of the earlier attempts.\n"
        "3. If the cause is outside the project (the QA harness or how it launches and drives the game, the\n"
        "   engine, the machine), no change to the project can fix it. Do not build a workaround and do not\n"
        "   report it fixed. End with report_blocked(done, not_done, why) and say what you found. That is a\n"
        "   good outcome: it is how the real cause gets fixed where it lives."
    )
    return "\n".join(lines)


def _continuation_section(db: Any, task: dict) -> str:
    parents = work_parents(db, task)
    lines = []
    for parent in parents[:2]:
        done = _what_was_done(parent)
        if done:
            lines.append(f"From {parent['id']} ({parent.get('status', '?')}):")
            lines.extend(done)
    if not lines:
        return ""
    return (
        "// WHAT THE AGENT BEFORE YOU LEFT (read before exploring)\n"
        "This task carries on work another agent started. Build on what it established; anything the\n"
        "operator told that agent applies to you too.\n\n" + "\n".join(lines)
    )


def _own_hints_section(task: dict) -> str:
    hints = (_meta(task).get("operator_hints") or [])[-2:]
    if not hints:
        return ""
    return (
        "// THE OPERATOR SENT THIS DURING AN EARLIER RUN OF THIS TASK (it still applies)\n"
        + "\n".join(f"\"{_short(h.get('message', ''), 900)}\"" for h in hints)
    )


def prompt_block(db: Any, task: dict) -> str:
    """Fenced text for the top of `task`'s prompt, or "" when it has no history."""
    try:
        sections = [s for s in (
            _refile_section(db, task),
            _continuation_section(db, task),
            _own_hints_section(task),
        ) if s]
    except Exception as exc:  # history is a help, never a reason not to spawn
        print(f"[TaskHistory] could not build history for {task.get('id', '?')}: {exc}")
        return ""
    if not sections:
        return ""
    text = "\n\n".join(sections)
    if len(text) > BLOCK_CHARS:
        text = text[:BLOCK_CHARS].rstrip() + "\n[...shortened]"
    return "\n```\n" + text + "\n```\n\n"


def rerun_block(db: Any, task: dict) -> str:
    """For a QA re-run: the bugs it follows, and how to say one of them is back."""
    try:
        if task.get("type") not in _QA_TYPES:
            return ""
        bugs = followed_bugs(db, task)
    except Exception as exc:
        print(f"[TaskHistory] could not list followed bugs for {task.get('id', '?')}: {exc}")
        return ""
    if not bugs:
        return ""
    lines = [
        "// BUGS THIS QA RUN FOLLOWS",
        "This run comes after these bug tasks were worked on and marked completed:",
    ]
    for bug in bugs[:8]:
        lines.append(f"- {bug['id']}: \"{_short(bug.get('description', ''), 220)}\"")
    lines.append(
        "Check each of them. If a failure you see is one of these coming back (the change did not make it\n"
        "go away), file it with create_bug_task(..., same_as=\"<that task id>\"). The next agent is then told\n"
        "what was already tried instead of starting from nothing. A different failure is filed as usual."
    )
    return "\n```\n" + "\n".join(lines) + "\n```\n\n"


# ---------------------------------------------------------------------------
# Research before the next attempt
# ---------------------------------------------------------------------------

def maybe_research_first(db: Any, task_id: str, threshold: Optional[int] = None,
                         config: Optional[dict] = None) -> Optional[str]:
    """Put a read-only research task in front of a bug whose failure keeps coming back.

    The research feeder otherwise fires only when attempts fail. A bug that is
    completed and then re-filed never fails, so it never got one. Returns the
    research task id, or None when nothing was created.
    """
    threshold = REFILE_RESEARCH_THRESHOLD if threshold is None else int(threshold)
    task = db.task_get(task_id)
    if not task or threshold <= 0:
        return None
    meta = _meta(task)
    count = int(meta.get("refile_count") or 0)
    if count < threshold or meta.get("awaiting_research_feeder") or meta.get("research_context"):
        return None
    reports = earlier_reports(db, task)
    if not reports:
        return None

    history = []
    for entry in reports:
        report = entry["report"]
        history.append(f"{report['id']} ({report.get('status', '?')}): \"{_short(report.get('description', ''), 400)}\"")
        for member in entry["family"]:
            done = _what_was_done(member, indent="    ")
            if done:
                history.append(f"  worked on as {member['id']}:")
                history.extend(done)
    research_id = f"research-feeder-{uuid.uuid4().hex[:8]}"
    description = (
        f"RESEARCH FEEDER: QA has now reported what looks like the same failure {count + 1} times. Each time an "
        "agent changed the project, the task was marked completed, and QA saw the failure again.\n\n"
        f"THE CURRENT REPORT ({task_id}):\n{str(task.get('description') or '')[:1500]}\n\n"
        "EARLIER REPORTS AND WHAT WAS CHANGED:\n" + "\n".join(history)[:3500] + "\n\n"
        "ONE QUESTION (read-only: do not change code, do not create tasks):\n"
        "Can this be fixed inside this project at all?\n"
        "1. Check that the reports describe the same failure. If they do not, say so and stop there.\n"
        "2. Trace the failure far enough to say where it comes from: the project's own code, or something\n"
        "   outside it (the QA harness and how it launches or drives the game, the engine, the machine).\n"
        "3. Read what the earlier changes did and say why QA still saw the failure after them.\n"
        "4. Put a plain answer in your findings: FIXABLE IN PROJECT: yes or no, the evidence, and then either\n"
        "   the exact files, lines and fix (yes) or what outside the project would have to change (no).\n"
        f"Your findings go straight into task {task_id}. If the answer is no, its agent is told to end with\n"
        "report_blocked instead of trying another workaround.\n"
        "End with TASK_COMPLETE.\n"
    )
    research_meta = {
        "feeds_into_task_id": task_id,
        "research_root_task_id": root_report(db, task).get("id", task_id),
        "is_research_feeder": True,
        "refile_question": True,
        "refile_count": count,
    }
    try:
        from swarm.agent_recovery import _pin_research_feeder_pipeline
        from swarm.experiment_metadata import stamp_experiment_metadata
        research_meta = _pin_research_feeder_pipeline(
            stamp_experiment_metadata(task.get("project", ""), research_meta, config=config))
    except Exception as exc:
        print(f"[TaskHistory] research task keeps default pipeline: {exc}")
    # The research waits for whatever the bug waits for (so it reads the project
    # as the bug's agent will find it), or for the project head when the bug
    # waits for nothing. Never for the bug itself.
    deps = list(task.get("dependencies") or [])
    research_deps = list(deps)
    if not research_deps:
        from swarm.task_chains import chain_to_project_head
        research_deps = [d for d in chain_to_project_head(db, task.get("project", ""), ensure_head=False)
                         if d != task_id]
    db.task_upsert({
        "id": research_id,
        "project": task.get("project", ""),
        "type": "research",
        "description": description,
        "priority": 85,
        "status": "pending",
        "attempts": 0,
        "max_attempts": 2,
        "dependencies": research_deps,
        "metadata": research_meta,
        "created": datetime.now().isoformat(),
    })
    deps.append(research_id)
    meta["awaiting_research_feeder"] = research_id
    db.task_update(task_id, {"dependencies": deps, "metadata": meta})
    print(f"[TaskHistory] {task_id[:24]} is report {count + 1} of the same failure -- research {research_id} runs first")
    return research_id
