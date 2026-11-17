"""Game-vs-bot diagnosis for playthrough bots that stop making progress.

A playthrough bot that keeps failing may be a bad bot or an unwinnable game,
and another bot attempt cannot tell the difference. Each agent's bot runs are
logged as ``PLAYTHROUGH_RUN:`` lines (agent_runtime) and summarised per bot
chain in ``<data>/playthrough_progress.jsonl`` at finish. When
``PLATEAU_RUNS`` agents in a row set no new high-water mark, a balance-check
task (prompts/common/balance_check.md) is inserted before the bot: it models
the game's best case, and if a perfect player cannot win with margin it tunes
the numbers itself. Its BALANCE_REPORT.md is handed to the bot's next attempt.

Auto-spawned bots get the same check up front (``spawn_balance_check`` from
agent_auto_tasks), so most unwinnable games are caught before any bot hours.
"""
from __future__ import annotations

import json
import re
import secrets
import time
from pathlib import Path
from typing import Optional

PLATEAU_RUNS = 3
MAX_CHECKS_PER_CHAIN = 2
LEDGER_NAME = "playthrough_progress.jsonl"
REPORT_NAME = "BALANCE_REPORT.md"
RUN_MARKER = "PLAYTHROUGH_RUN: "

_ROOT_RE = re.compile(r"\b(playthrough-auto-[A-Za-z0-9._-]+?)(?=[)\s:,]|$)")
# Game-agnostic progress counters, most specific first. Bots report these in
# progress or progress.agency_evidence.
_PROGRESS_KEYS = (
    "waves_cleared", "levels_completed", "levels_cleared", "stages_cleared",
    "rooms_cleared", "floors_cleared", "checkpoints_reached", "wave", "level", "stage",
)
_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "common" / "balance_check.md"


def playthrough_root(task: Optional[dict]) -> Optional[str]:
    """The id that names a bot chain across retries, continuations and recovery."""
    if not task:
        return None
    meta = task.get("metadata") or {}
    if meta.get("playthrough_root"):
        return meta["playthrough_root"]
    if meta.get("balance_check_for"):
        return None  # the check itself is not part of the bot chain
    m = _ROOT_RE.search(task.get("description") or "")
    if m:
        return m.group(1)
    if task.get("type") == "playthrough_bot":
        return task.get("id")
    return None


def progress_score(receipt: dict) -> float:
    """How far a run got: milestones first, then the game's own progress counter."""
    if receipt.get("status") == "success" and receipt.get("outcome") == "complete":
        return float("inf")
    milestones = receipt.get("milestones_fired") or []
    progress = receipt.get("progress") if isinstance(receipt.get("progress"), dict) else {}
    agency = progress.get("agency_evidence") if isinstance(progress.get("agency_evidence"), dict) else {}
    counter = 0.0
    for key in _PROGRESS_KEYS:
        value = progress.get(key, agency.get(key))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            counter = float(value)
            break
    return 1000.0 * len(milestones) + counter


def compact_receipt(receipt: dict) -> dict:
    """The one-line summary of a bot run that goes into the agent log."""
    return {
        "status": receipt.get("status"),
        "outcome": receipt.get("outcome"),
        "furthest_milestone": receipt.get("furthest_milestone"),
        "score": progress_score(receipt),
        "reason": str(receipt.get("reason") or "")[:160],
    }


_BOT_COMMAND_RE = re.compile(r"(?:^|[\s;&|/])tests/playthrough_bot\.py(?:\s|$)")


def run_log_line(tool_name: str, args: dict, result) -> Optional[str]:
    """The PLAYTHROUGH_RUN line for a run_command that ran the bot, else None."""
    if tool_name != "run_command" or not isinstance(result, dict):
        return None
    if not _BOT_COMMAND_RE.search(str((args or {}).get("command", ""))):
        return None
    receipt = None
    for line in ((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")).splitlines():
        if line.startswith("PLAYTHROUGH_RESULT: "):
            try:
                parsed = json.loads(line.split(": ", 1)[1])
            except (ValueError, IndexError):
                continue
            if isinstance(parsed, dict):
                receipt = parsed
    return RUN_MARKER + json.dumps(compact_receipt(receipt)) if receipt else None


def runs_in_log(full_output: str) -> list[dict]:
    runs = []
    for line in (full_output or "").splitlines():
        idx = line.find(RUN_MARKER)
        if idx < 0:
            continue
        try:
            parsed = json.loads(line[idx + len(RUN_MARKER):])
        except ValueError:
            continue
        if isinstance(parsed, dict):
            runs.append(parsed)
    return runs


def _ledger(data_dir: Path) -> Path:
    return Path(data_dir) / LEDGER_NAME


def load_chain(data_dir: Path, root: str) -> list[dict]:
    path = _ledger(data_dir)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("root") == root:
            rows.append(row)
    return rows


def _append(data_dir: Path, row: dict) -> None:
    path = _ledger(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def record_agent(data_dir: Path, root: str, task_id: str, agent_id: str, full_output: str) -> dict:
    """Append this agent's best bot run (or none) to the chain's ledger."""
    runs = runs_in_log(full_output)
    best = max(runs, key=lambda r: float(r.get("score") or 0.0)) if runs else None
    row = {
        "ts": round(time.time(), 1), "event": "agent", "root": root,
        "task_id": task_id, "agent_id": agent_id, "runs": len(runs),
        "best_score": float(best.get("score") or 0.0) if best else None,
        "best_outcome": best.get("outcome") if best else None,
        "best_reason": best.get("reason") if best else None,
    }
    _append(data_dir, row)
    return row


def plateau(rows: list[dict], runs: int = PLATEAU_RUNS) -> bool:
    """True when the last ``runs`` agents since the last check set no new high-water mark.

    The first agent after a check always sets a mark, so a plateau needs at
    least ``runs + 1`` agents. An agent that never ran the bot made no progress.
    """
    since_check = []
    for row in rows:
        if row.get("event") == "balance_check":
            since_check = []
        elif row.get("event") == "agent":
            since_check.append(row)
    hwm = None
    stale = 0
    for row in since_check:
        score = row.get("best_score")
        if score is not None and (hwm is None or score > hwm):
            hwm, stale = score, 0
        else:
            stale += 1
    return hwm is not None and stale >= runs


def _history_text(rows: list[dict]) -> str:
    agents = [r for r in rows if r.get("event") == "agent"][-8:]
    if not agents:
        return ""
    lines = ["Recent bot agents (best run each):"]
    for r in agents:
        if r.get("runs"):
            lines.append(f"- {r['agent_id'][:8]}: {r['runs']} run(s), best {r.get('best_outcome')} "
                         f"score={r.get('best_score')} {r.get('best_reason') or ''}".rstrip())
        else:
            lines.append(f"- {r['agent_id'][:8]}: never completed a bot run")
    return "\n".join(lines) + "\n"


def describe(bot_task_id: str, reason: str, rows: Optional[list[dict]] = None) -> str:
    template = _PROMPT_PATH.read_text(encoding="utf-8")
    return (template.replace("{reason}", reason)
            .replace("{bot_task_id}", bot_task_id)
            .replace("{history}", _history_text(rows or [])))


def spawn_balance_check(db, data_dir: Path, project: str, bot_task_id: str, root: str,
                        reason: str, extra_deps: Optional[list] = None) -> Optional[str]:
    """Insert a balance check before ``bot_task_id``; returns its id, or None if capped/duplicate."""
    rows = load_chain(data_dir, root)
    if sum(1 for r in rows if r.get("event") == "balance_check") >= MAX_CHECKS_PER_CHAIN:
        print(f"[Balance] {root}: {MAX_CHECKS_PER_CHAIN} balance checks already run -- not spawning another")
        return None
    for t in db.task_get_by_project(project):
        meta = t.get("metadata") or {}
        if meta.get("balance_check_root") == root and t.get("status") in ("pending", "in_progress"):
            return t["id"]

    # The suffix keeps two checks created in the same millisecond apart.
    check_id = f"balance-check-{int(time.time() * 1000) % 10**10}-{secrets.token_hex(2)}"
    db.task_upsert({
        "id": check_id,
        "project": project,
        "type": "bug",
        "description": describe(bot_task_id, reason, rows),
        "priority": 90,
        "status": "pending",
        "dependencies": list(extra_deps or []),
        "metadata": {"balance_check_for": bot_task_id, "balance_check_root": root},
        "attempts": 0,
        "max_attempts": 2,
    })
    bot = db.task_get(bot_task_id)
    if bot:
        deps = list(bot.get("dependencies") or [])
        if check_id not in deps:
            deps.append(check_id)
        meta = dict(bot.get("metadata") or {})
        meta["playthrough_root"] = root
        db.task_update(bot_task_id, {"dependencies": deps, "metadata": meta})
    _append(data_dir, {"ts": round(time.time(), 1), "event": "balance_check", "root": root,
                       "task_id": check_id, "bot_task_id": bot_task_id, "reason": reason})
    print(f"[Balance] Spawned {check_id} before bot {bot_task_id}: {reason}")
    return check_id


def after_bot_agent(db, data_dir: Path, task: dict, agent_id: str, full_output: str) -> Optional[str]:
    """Finish hook for a bot-chain agent: log its progress, spawn a check on a plateau."""
    root = playthrough_root(task)
    if not root:
        return None
    record_agent(data_dir, root, task["id"], agent_id, full_output)
    # The chain's next node: the continuation this agent spawned, else the task itself.
    m = re.search(r"Continuation task created: ([^\s(]+)", full_output or "")
    target = db.task_get(m.group(1)) if m else None
    if not target or target.get("status") != "pending":
        target = db.task_get(task["id"])
    if not target or target.get("status") != "pending":
        return None  # completed, or failed for good: nothing left to unblock
    rows = load_chain(data_dir, root)
    if not plateau(rows):
        return None
    return spawn_balance_check(
        db, data_dir, task.get("project", ""), target["id"], root,
        reason=f"{PLATEAU_RUNS} bot agents in a row made no new progress",
        # Same upstream as the bot, so the check sits on the project graph.
        extra_deps=[d for d in target.get("dependencies") or [] if not d.startswith("balance-check-")],
    )


def after_check_completed(db, workspace: Path, task: dict) -> bool:
    """Hand BALANCE_REPORT.md to the bot the check was inserted before."""
    meta = task.get("metadata") or {}
    bot_id = meta.get("balance_check_for")
    if not bot_id:
        return False
    report_path = Path(workspace) / task.get("project", "") / REPORT_NAME
    try:
        report = report_path.read_text(encoding="utf-8")
    except OSError:
        report = ""
    bot = db.task_get(bot_id)
    if not bot or bot.get("status") == "completed":
        return False
    bot_meta = dict(bot.get("metadata") or {})
    verdict = report.splitlines()[0].strip() if report else "Verdict: unknown (no BALANCE_REPORT.md)"
    bot_meta["balance_report"] = report[:6000]
    bot_meta["research_context"] = (
        f"BALANCE CHECK {task['id']} -- {verdict}. If the verdict is game, the game was retuned: "
        f"re-read GAME_DESIGN.md and test against the new numbers.\n\n{report[:1800]}"
    )
    db.task_update(bot_id, {"metadata": bot_meta})
    print(f"[Balance] {task['id']} done ({verdict}) -- report handed to bot {bot_id}")
    return True
