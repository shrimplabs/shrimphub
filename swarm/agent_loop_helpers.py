"""
Agent Loop Helpers

Stall detection, wrap-up messaging, continuation-task spawning, and context
compaction helpers shared by both the flat agent_runtime loop and the phase
pipeline work phase. Add shared mechanisms here so both paths stay in sync.
"""

import collections
from typing import Optional
import re
import json
import urllib.request as _ur
from swarm.agent_token import agent_auth_headers

from swarm.llm_utils import call_llm  # noqa: F401 — re-exported for callers that imported it from agent_runtime
from swarm.tools.core import log  # noqa: F401 — re-exported for callers that imported it from agent_runtime


# ---------------------------------------------------------------------------
# Stall Detection
# ---------------------------------------------------------------------------

_STALL_MESSAGE = (
    "You have called the same tool with identical arguments 3 times in a row "
    "and received the same result. This approach is not working. Stop and try "
    "a fundamentally different approach to solve the problem."
)


class StallDetector:
    """Detect when a single tool call repeats 3 times identically in a row.

    Usage in the agent loop::


        detector = StallDetector()
        ...
        if detector.record(tool_name, tool_args):
            conversation.append({"role": "user", "content": StallDetector.injected_message()})
        ...
        if len(tool_calls) == 1:
            detector.append((tool_calls[0].get("tool"), json.dumps(tool_calls[0].get("args"), sort_keys=True)))
    """

    def __init__(self) -> None:
        self._deque: collections.deque = collections.deque(maxlen=3)

    def record(self, tool_name: str, args: dict) -> bool:
        """Return True if stall is detected (same tool+args seen 3 times).

        Clears the internal deque after detecting so the same warning isnt
        injected on every subsequent loop tick.
        """
        entry = (tool_name, json.dumps(args, sort_keys=True))
        self._deque.append(entry)
        if len(self._deque) == 3 and len(set(self._deque)) == 1:
            self._deque.clear()
            return True
        return False

    def check(self) -> bool:
        """Return True if stall is currently detected (deque is full and all equal).

        Clears the deque on detection so the warning is only injected once per stall.
        """
        if len(self._deque) == 3 and len(set(self._deque)) == 1:
            self._deque.clear()
            return True
        return False

    def append(self, entry: tuple) -> None:
        """Append a (tool_name, args_json) tuple to the history deque."""
        self._deque.append(entry)

    @staticmethod
    def injected_message() -> str:
        """Message to inject into the conversation when a stall is detected."""
        return _STALL_MESSAGE


# ---------------------------------------------------------------------------
# Wrap-up Message Builder
# ---------------------------------------------------------------------------

def build_wrap_up_message(task_type: str, loops_left: int, has_mutations: bool) -> str:
    """Return the wrap-up nudge message appropriate for task_type.

    Called by both agent_runtime (flat loop) and work.py (phase loop) so the
    wording stays in sync automatically.
    """
    if task_type == "qa":
        return (
            f"WARNING: You have {loops_left} loops remaining. "
            "Stop testing immediately and wrap up:\n"
            "1. If you have already reproduced the same failure 2 or more times, do not investigate further.\n"
            "2. kill_game() if the game is still running.\n"
            "3. For every bug found: create_bug_task(description, evidence_path, priority, dependencies=[...]).\n"
            "   Chain bugs in the same system sequentially via dependencies. Different systems run in parallel.\n"
            "4. Call requeue_self(bug_task_ids=[...all ids...]).\n"
            "5. If no bugs: write QA_REPORT.md summarising what passed.\n"
            "6. TASK_COMPLETE\n"
            "Do not take more screenshots or play further."
        )
    if task_type == "bug":
        return (
            f"WARNING: You have {loops_left} loops remaining. "
            "Stop investigating and wrap up the fix now:\n"
            "1. Re-run the narrowest validation that proves the original bug is fixed.\n"
            "2. If that passes, run the broader required validation once.\n"
            "3. Summarise: repro, fix applied, targeted verification, broader verification.\n"
            "4. Commit all changes you have made (git add, git commit, git push).\n"
            "5. If the bug is not fully fixed, commit what you have with a clear message "
            "describing what still needs to be done.\n"
            "6. TASK_COMPLETE\n"
            "Do not start any new changes, and do not use grep/tail output as your only proof."
        )
    # feature, refactor, polish, art_pass — generic implementation wrap-up
    if has_mutations:
        return (
            f"WARNING: You have {loops_left} loops remaining in the work phase. "
            "Wrap up now:\n"
            "1. Run targeted validation to confirm your change works.\n"
            "2. git_commit all changes with a clear message.\n"
            "3. Output WORK_COMPLETE.\n"
            "Do not start new changes. Commit what you have."
        )
    return (
        f"WARNING: You have {loops_left} loops remaining and no commits yet. "
        "You must make a concrete change now:\n"
        "1. Pick the single most important file to edit and write it.\n"
        "2. git_commit immediately after.\n"
        "3. Output WORK_COMPLETE.\n"
        "Do not read more files or plan further."
    )


# ---------------------------------------------------------------------------
# Continuation Task Spawning
# ---------------------------------------------------------------------------

def project_is_unmanaged(project: str, baked: list, api_port: int = 5001) -> bool:
    """True if *project* is no longer managed, per the controller's CURRENT config.

    The agent's MANAGED_PROJECTS is a copy taken at spawn; a project added
    later (POST /api/managed-projects) is missing from it, which stopped a
    live project's continuation. Ask the controller; fall back to the copy.
    """
    try:
        with _ur.urlopen(_ur.Request(f"http://localhost:{api_port}/api/config",
                                     headers=agent_auth_headers()), timeout=10) as resp:
            cfg = json.loads(resp.read())
        cfg = cfg.get("config", cfg)
        current = cfg.get("managed_projects")
        if isinstance(current, list):
            return bool(current) and project not in current
    except Exception:
        pass
    return bool(baked) and project not in baked


def spawn_continuation_task(
    task_id: str,
    task_type: str,
    task_desc: str,
    project: str,
    priority: int,
    managed_projects: list,
    conversation: list,
    api_port: int = 5001,
    project_path_override: str = "",
    worktree_branch: str = "",
    log_fn=log,
) -> str | None:
    """Spawn a continuation task when an agent hits the loop or context limit.

    Guards against deep chains, unmanaged projects, and existing continuations.
    Returns the new task ID on success, None if skipped or failed.
    Mirrors the logic in agent_runtime.py so both paths behave identically.
    """
    is_continuation = task_desc.startswith("CONTINUATION of task")
    chain_depth = task_id.count("bug-")
    deep_chain = chain_depth >= 3
    project_unmanaged = project_is_unmanaged(project, managed_projects, api_port)

    if is_continuation:
        log_fn("Loop/context limit on a continuation task — stopping chain")
        return None
    if deep_chain:
        log_fn(f"Loop/context limit on a deep chain task (depth {chain_depth}) — no continuation spawned")
        return None
    if project_unmanaged:
        log_fn(f"Loop/context limit but {project} is not in managed_projects — skipping continuation spawn")
        return None

    try:
        recent = conversation[-6:] if len(conversation) >= 6 else conversation
        summary_parts = [
            msg["content"][:400]
            for msg in recent
            if msg.get("role") == "assistant" and msg.get("content")
        ]
        remaining_context = "\n---\n".join(summary_parts[-2:]) if summary_parts else ""

        cont_desc = (
            f"CONTINUATION of task {task_id} (hit loop limit mid-task).\n\n"
            f"Original task: {task_desc[:1500]}\n\n"
            f"The previous agent ran out of loops. It committed partial progress. "
            f"Read _swarm_progress.md in the project root for full context on what was done.\n"
            f"Then run the validation check to see what still needs fixing and continue.\n\n"
            f"Last agent progress:\n{remaining_context}"
        )
        meta: dict = {"continuation_of": task_id}
        # Carry role flags, or the continuation of an integration pass is not
        # seen as one and auto-integration spawns a second, parallel pass.
        try:
            import swarm.agent_runtime as _rt
            if (_rt.TASK_METADATA or {}).get("is_integration_task"):
                meta["is_integration_task"] = True
        except Exception:
            pass
        if project_path_override:
            meta["worktree_path"] = project_path_override
            if worktree_branch:
                meta["worktree_branch"] = worktree_branch
                meta["worktree_inherited"] = True

        payload = json.dumps({
            "project": project,
            "type": task_type,
            "description": cont_desc,
            "priority": priority,
            "max_attempts": 5,
            "dependencies": [task_id],
            **({"metadata": meta} if meta else {}),
        }).encode()
        req = _ur.Request(
            f"http://localhost:{api_port}/api/tasks",
            data=payload,
            headers={"Content-Type": "application/json", **agent_auth_headers()},
            method="POST",
        )
        with _ur.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read())
            new_id = result.get("task", {}).get("id", "?")
            log_fn(f"Continuation task created: {new_id}")
            return new_id
    except Exception as e:
        log_fn(f"WARNING: failed to spawn continuation task: {e}")
        return None


class ProgressMonitor:
    """Graded "no progress" check for write-capable work loops.

    Two signals (see the 2026-11-04 calibration on 108 pipeline runs: successful
    runs explore 19 loops median / 61 at p95 before their first change, so an
    early "write something" nudge would interrupt good runs):

    * no new information -- most recent tool calls returned results the agent
      had already seen (same call AND same result; a repeated call with a new
      result is progress -- e.g. a build whose errors changed);
    * a loop budget since the last change, as a backstop (default 60, ~p95).

    Interventions escalate: first a reflection prompt (state what you know, what
    blocks a change, your next step), then -- only if the stall persists -- a
    directive to make the smallest concrete change. Every firing is logged.
    """

    READ_ONLY_TYPES = frozenset({"research", "plan", "project_plan", "python_plan", "qa", "harness_qa",
                                 "hybrid_qa", "scenario_qa", "audit", "audit_learnings", "triage"})

    def __init__(self, task_type: str = "", soft_loops: int = 60, hard_gap: int = 40,
                 window: int = 10, stale_ratio: float = 0.8, min_loops_for_stale: int = 15,
                 enabled: bool = True) -> None:
        self.enabled = enabled and task_type not in self.READ_ONLY_TYPES
        self.soft_loops, self.hard_gap = soft_loops, hard_gap
        self.window, self.stale_ratio, self.min_loops_for_stale = window, stale_ratio, min_loops_for_stale
        self._seen: set = set()
        self._recent: collections.deque = collections.deque(maxlen=window)
        self._last_change_loop = 0
        self._level = 0
        self._level_loop = 0
        self.fires = {"progress_check_reflect": 0, "progress_check_directive": 0}

    def observe(self, tool: str, args: dict, result_text: str, changed: bool, loop: int) -> None:
        key = (tool, json.dumps(args, sort_keys=True, default=str)[:2000], hash((result_text or "")[:20000]))
        self._recent.append(key not in self._seen)
        self._seen.add(key)
        if changed:
            self._last_change_loop = loop
            self._level = 0
            self._recent.clear()

    def stale_fraction(self) -> float:
        if len(self._recent) < self.window:
            return 0.0
        return 1.0 - (sum(self._recent) / len(self._recent))

    def check(self, loop: int) -> Optional[str]:
        """Return a message to inject now, or None."""
        if not self.enabled:
            return None
        since = loop - self._last_change_loop
        stale = self.stale_fraction() >= self.stale_ratio
        if self._level == 0 and (since >= self.soft_loops or (stale and since >= self.min_loops_for_stale)):
            self._level, self._level_loop = 1, loop
            self.fires["progress_check_reflect"] += 1
            self._recent.clear()
            return (
                f"[PROGRESS CHECK] {since} loops since your last change"
                + (", and most recent tool results repeat what you have already seen" if stale else "")
                + ". Before your next tool call, state briefly: (1) what you have established, (2) what you "
                "still do not know that blocks a concrete change, (3) your single next step. If you already know "
                "enough to make a change, make it now -- build/test feedback is faster than more reading."
            )
        if self._level == 1 and loop - self._level_loop >= self.hard_gap and since >= self.soft_loops:
            self._level, self._level_loop = 2, loop
            self.fires["progress_check_directive"] += 1
            return (
                f"[PROGRESS CHECK] Still no change after {since} loops. Make the smallest concrete change "
                "toward the task now (write the file, then build/test) and iterate on what the feedback tells "
                "you. If you genuinely cannot proceed, state the blocker and finish so the task can be re-planned."
            )
        return None


ATTEMPT_NOTES_KEEP = 3
_ATTEMPT_NOTES_PROMPT = (
    "An AI agent's attempt at a task just ended without completing. Write handoff notes for the NEXT "
    "attempt, which starts fresh and sees only these notes. Under 1200 characters, plain bullets:\n"
    "- ESTABLISHED: concrete facts learned (file names, APIs that work, exact error causes)\n"
    "- TRIED AND FAILED: approaches that did not work, and why -- so they are not repeated\n"
    "- STATE: what is already written/committed in the worktree\n"
    "- NEXT: the single most promising next step\n"
    "No preamble. Be specific; omit anything generic."
)


def record_attempt_notes(conversation: list, task_id: str, log_fn=log, provider: str | None = None) -> str | None:
    """Distil a failed attempt into notes stored on the task (metadata.attempt_notes).

    A retry otherwise sees only a log tail, so what one attempt learned was lost
    and the next rediscovered it (lantern-keeper playthrough gate, 3 attempts).
    Best effort: any failure is logged and ignored.
    """
    try:
        history = "\n\n".join(
            f"[{m.get('role', '').upper()}]: {m['content'] if isinstance(m.get('content'), str) else str(m.get('content'))}"
            for m in conversation[1:]
        )[-COMPACT_HISTORY_MAX_CHARS:]
        if not history.strip():
            return None
        text, _tok, thinking = call_llm(_ATTEMPT_NOTES_PROMPT, [{"role": "user", "content": history}], provider=provider)
        notes = (text or "").strip()
        if not notes and isinstance(thinking, str):
            notes = thinking.strip()  # MiniMax sometimes answers only in its reasoning
        notes = notes[:1500]
        if not notes:
            return None
        from swarm.runtime_helpers import _api_get_json, _api_patch_json
        task = _api_get_json(f"/api/tasks/{task_id}")
        task = task.get("task", task)
        meta = dict(task.get("metadata") or {})
        attempt = int(task.get("attempts") or 0) + 1
        history_notes = list(meta.get("attempt_notes") or [])
        history_notes.append({"attempt": attempt, "notes": notes})
        meta["attempt_notes"] = history_notes[-ATTEMPT_NOTES_KEEP:]
        _api_patch_json(f"/api/tasks/{task_id}", {"metadata": meta})
        log_fn(f"[AttemptNotes] Recorded {len(notes)} chars for the next attempt")
        return notes
    except Exception as e:
        log_fn(f"[AttemptNotes] Could not record notes: {e}")
        return None


CLOSING_SUMMARY_CHARS = 1200
_CLOSING_SUMMARY_MIN_CHARS = 40
_TOOL_CALL_BLOCK_RE = re.compile(
    r"(?:\[TOOL_CALL\]|<tool_call>).*?(?:\[/TOOL_CALL\]|</tool_call>)", re.DOTALL)


def closing_summary_text(conversation: list) -> str:
    """What the agent said as it finished: its last message with the completion
    marker and tool calls removed. A bare marker falls back to the message before."""
    for message in reversed(conversation or []):
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        text = content if isinstance(content, str) else str(content or "")
        text = _TOOL_CALL_BLOCK_RE.sub("", text)
        text = re.sub(r"\b(?:WORK_COMPLETE|TASK_COMPLETE)\b", "", text).strip()
        if len(text) >= _CLOSING_SUMMARY_MIN_CHARS:
            return text[:CLOSING_SUMMARY_CHARS]
    return ""


def record_closing_summary(conversation: list, task_id: str, log_fn=log) -> str | None:
    """Keep the agent's closing message on the task (metadata.closing_summary).

    A completed task otherwise leaves only a diff stat. When QA files the same
    failure again, the next agent is shown what this one believed it had fixed
    (swarm/task_history.py). No LLM call; best effort.
    """
    try:
        summary = closing_summary_text(conversation)
        if not summary:
            return None
        from swarm.runtime_helpers import _api_get_json, _api_patch_json
        task = _api_get_json(f"/api/tasks/{task_id}")
        task = task.get("task", task)
        meta = dict(task.get("metadata") or {})
        meta["closing_summary"] = summary
        _api_patch_json(f"/api/tasks/{task_id}", {"metadata": meta})
        log_fn(f"[ClosingSummary] Kept {len(summary)} chars for whoever works on this next")
        return summary
    except Exception as e:
        log_fn(f"[ClosingSummary] Could not record: {e}")
        return None


# ---------------------------------------------------------------------------
# Context Compaction
# ---------------------------------------------------------------------------

COMPACT_KEEP_TAIL = 4
COMPACT_TASK_MAX_CHARS = 16_000
COMPACT_HISTORY_MAX_CHARS = 240_000
COMPACT_MIN_SUMMARY_CHARS = 1_500
COMPACT_THINKING_MAX_CHARS = 8_000
_DIGEST_MAX_ITEMS = 60


def _tool_call_digest(messages: list) -> str:
    """Mechanical record of the tool calls in ``messages``: what was read,
    written and run, newest last. Used when the model's summary is too thin."""
    import json as _json
    calls = []
    for m in messages:
        if m.get("role") != "assistant":
            continue
        content = m["content"] if isinstance(m["content"], str) else str(m["content"])
        for raw in re.findall(r"(?:\[TOOL_CALL\]|<tool_call>)(.*?)(?:\[/TOOL_CALL\]|</tool_call>)", content, re.DOTALL):
            try:
                call = _json.loads(raw, strict=False)  # literal newlines in args are common
                args = call.get("args") or {}
                tool = call.get("tool", "?")
                detail = args.get("path") or args.get("command") or args.get("message") or ""
            except Exception:
                tool_m = re.search(r'"tool"\s*:\s*"([^"]+)"', raw)
                if not tool_m:
                    continue
                tool = tool_m.group(1)
                detail_m = re.search(r'"(?:path|command|message)"\s*:\s*"((?:\\.|[^"\\])*)', raw)
                detail = detail_m.group(1) if detail_m else ""
            calls.append(f"- {tool}: {str(detail)[:160]}")
    if not calls:
        return "[No tool calls recorded in the compressed history.]"
    shown = calls[-_DIGEST_MAX_ITEMS:]
    more = f" (last {len(shown)} of {len(calls)})" if len(calls) > len(shown) else ""
    return "Tool calls made before this point" + more + ":\n" + "\n".join(shown)


def compact_conversation(
    conversation: list,
    system_prompt: str,
    compact_token_threshold: int,
    log_fn=log,
    compaction_provider: str | None = None,
) -> list:
    """Compress the middle of a conversation when it exceeds the token threshold.


    Summarises all messages except the system prompt and the last N messages,
    replacing them with a single compact summary + acknowledgement pair.


    Returns the compacted conversation list (may be the original if compaction
    was not triggered or failed).

    Args:
        conversation: current conversation list
        system_prompt: used only for length estimation
        compact_token_threshold: estimated-token count above which compaction fires
        log_fn: logging function (defaults to swarm.tools.core.log)
    """
    _conv_token_estimate = sum(
        len(m["content"]) if isinstance(m["content"], str) else len(str(m["content"]))
        for m in conversation
    ) // 2

    if _conv_token_estimate <= compact_token_threshold:
        return conversation

    # The first user message is the task itself: keep it verbatim. Summarised
    # away, a near-empty summary left agents not knowing what they were doing
    # (lantern-keeper gate: 160k tokens -> 292-char summary, then a re-read of
    # GAME_DESIGN.md from scratch).
    head = conversation[:1]
    body_start = 1
    if len(conversation) > 1 + COMPACT_KEEP_TAIL and conversation[1].get("role") == "user":
        task_msg = conversation[1]
        task_text = task_msg["content"] if isinstance(task_msg["content"], str) else str(task_msg["content"])
        if len(task_text) > COMPACT_TASK_MAX_CHARS:
            task_text = task_text[:COMPACT_TASK_MAX_CHARS] + "\n[... task prompt trimmed for compaction ...]"
        head = head + [{**task_msg, "content": task_text}]
        body_start = 2
    to_summarise = conversation[body_start:-COMPACT_KEEP_TAIL]
    raw_tail = conversation[-COMPACT_KEEP_TAIL:]
    trimmed_tail = []
    for msg in raw_tail:
        content = msg["content"] if isinstance(msg["content"], str) else str(msg["content"])
        if msg["role"] == "user" and len(content) > 2000:
            content = content[:2000] + "\n[... trimmed for compaction ...]"
        trimmed_tail.append({**msg, "content": content})

    history_text = "\n\n".join(
        f"[{m['role'].upper()}]: {m['content'] if isinstance(m['content'], str) else str(m['content'])}"
        for m in to_summarise
    )
    if len(history_text) > COMPACT_HISTORY_MAX_CHARS:
        # Near the model's window the visible summary comes back almost empty;
        # the most recent work matters most, so keep the end.
        history_text = ("[... earliest history omitted ...]\n\n"
                        + history_text[-COMPACT_HISTORY_MAX_CHARS:])

    summary_prompt = (
        "You are summarising an AI agent's work session to compress its context.\n"
        "Produce a concise but complete summary covering:\n"
        "- What the task is and the current goal\n"
        "- What files have been read and their key contents\n"
        "- What changes have already been made (files written/edited)\n"
        "- What problems or bugs were found\n"
        "- What still needs to be done\n"
        "Be specific — include file names, function names, variable names, and error messages. "
        "The agent will use this summary as its only memory of prior work."
    )

    try:
        _compact_provider = compaction_provider or None
        summary_text, _, _thinking = call_llm(
            summary_prompt,
            [{"role": "user", "content": history_text}],
            provider=_compact_provider,
        )
        summary_text = (summary_text or "").strip()
        if len(summary_text) < COMPACT_MIN_SUMMARY_CHARS:
            # MiniMax often does the summarising in its thinking and returns a
            # one-liner; that reasoning is the better record, so keep its end.
            thinking = (_thinking or "").strip() if isinstance(_thinking, str) else ""
            notes = ("\n\nSummary notes (model reasoning):\n" + thinking[-COMPACT_THINKING_MAX_CHARS:]) \
                if len(thinking) > len(summary_text) else ""
            digest = _tool_call_digest(to_summarise)
            log_fn(f"[Compaction] Summary only {len(summary_text)} chars -- adding "
                   f"{'model reasoning and ' if notes else ''}a tool-call digest")
            summary_text = (summary_text + notes + "\n\n" + digest).strip()
        compacted = (
            head
            + [{"role": "user", "content": f"[CONTEXT SUMMARY — previous work compressed]\n{summary_text}"},
               {"role": "assistant", "content": "Understood. I'll continue from where I left off based on the summary."}]
            + trimmed_tail
        )
        _provider_note = f" via {_compact_provider}" if _compact_provider else ""
        log_fn(
            f"[Compaction] Compressed {len(to_summarise)} messages into summary "
            f"({len(summary_text)} chars){_provider_note}; conv was ~{_conv_token_estimate} tokens "
            f"(threshold {compact_token_threshold})"
        )
        return compacted
    except Exception as e:
        log_fn(f"[Compaction] Failed: {e} — continuing with full history")
        return conversation
