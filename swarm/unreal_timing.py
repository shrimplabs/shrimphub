"""Where an Unreal task's time goes: slot waits, syncs, compiles, editor runs, game launches.

Every step appends one JSON line to ``<data>/unreal_timings.jsonl``; the
controller and every agent process write the same file (O_APPEND, one short
line per write). ``GET /api/unreal-timings`` aggregates it.

Recording is off until ``configure()`` names the file -- the controller does
that in create_app and each agent in agent_runtime.main -- so tests and
one-off scripts never write to the live data directory.

Steps (``where`` is ``local`` or ``remote``):
  slot_wait      waiting for a build slot (local pool, or the remote worker's)
  sync           rsync of the project to the worker
  compile        UnrealBuildTool
  editor_script  a headless editor run (unreal_edit_assets)
  editor_start   an agent's live editor until its MCP server answers (unreal_editor)
  editor_call    one tool call on that editor
  editor_idle_stop  idle time when the watcher stopped that editor
  game_ready     game start until its StateServer answers
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from pathlib import Path
from statistics import median
from typing import Iterator, Optional

LOG_PATH: Optional[Path] = None
_defaults: dict = {}
_local = threading.local()


def configure(path, **defaults) -> None:
    """Start recording to *path*; *defaults* (project, task_id) tag every line."""
    global LOG_PATH, _defaults
    LOG_PATH = Path(path) if path else None
    _defaults = {k: v for k, v in defaults.items() if v}


@contextlib.contextmanager
def context(**tags) -> Iterator[None]:
    """Tag steps recorded on this thread (controller threads serve many tasks)."""
    prev = getattr(_local, "tags", {})
    _local.tags = {**prev, **{k: v for k, v in tags.items() if v}}
    try:
        yield
    finally:
        _local.tags = prev


def record(step: str, seconds: float, *, where: str = "local", ok: bool = True, **extra) -> None:
    """Append one timing line. Never raises: timing must not break a build."""
    if LOG_PATH is None:
        return
    row = {"ts": round(time.time(), 1), "step": step, "where": where,
           "seconds": round(float(seconds), 2), "ok": bool(ok),
           **_defaults, **getattr(_local, "tags", {}), **extra}
    try:
        fd = os.open(LOG_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(row, default=str) + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass


@contextlib.contextmanager
def timed(step: str, *, where: str = "local", **extra) -> Iterator[dict]:
    """Record the block's duration; ok=False if it raises. Callers may set
    ``info["ok"] = False`` (or add fields) for a result that did not raise."""
    info: dict = {"ok": True}
    start = time.monotonic()
    try:
        yield info
    except BaseException:
        info["ok"] = False
        raise
    finally:
        ok = info.pop("ok", True)
        record(step, time.monotonic() - start, where=where, ok=ok, **extra, **info)


def load(path=None, *, since: float = 0.0, project: str = "") -> list[dict]:
    path = Path(path) if path else LOG_PATH
    rows: list[dict] = []
    if path is None or not path.exists():
        return rows
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("ts", 0) < since or (project and row.get("project") != project):
                continue
            rows.append(row)
    return rows


def summarize(rows: list[dict], top_tasks: int = 15) -> dict:
    """Per-step totals and percentiles, plus the tasks that spent the most time."""
    by_step: dict[str, list[float]] = {}
    failed: dict[str, int] = {}
    tasks: dict[str, dict] = {}
    for r in rows:
        key = f"{r.get('step')}/{r.get('where', 'local')}"
        by_step.setdefault(key, []).append(float(r.get("seconds") or 0))
        if not r.get("ok", True):
            failed[key] = failed.get(key, 0) + 1
        tid = r.get("task_id") or "(none)"
        t = tasks.setdefault(tid, {"task_id": tid, "project": r.get("project", ""), "total_s": 0.0})
        t["total_s"] += float(r.get("seconds") or 0)
        t[key] = round(t.get(key, 0.0) + float(r.get("seconds") or 0), 1)

    def _p(values: list[float], q: float) -> float:
        s = sorted(values)
        return round(s[min(len(s) - 1, int(q * len(s)))], 1)

    steps = {
        key: {"count": len(v), "failed": failed.get(key, 0), "total_s": round(sum(v), 1),
              "median_s": round(median(v), 1), "p90_s": _p(v, 0.9), "max_s": round(max(v), 1)}
        for key, v in sorted(by_step.items(), key=lambda kv: -sum(kv[1]))
    }
    ranked = sorted(tasks.values(), key=lambda t: -t["total_s"])[:top_tasks]
    for t in ranked:
        t["total_s"] = round(t["total_s"], 1)
    return {"rows": len(rows), "total_s": round(sum(sum(v) for v in by_step.values()), 1),
            "steps": steps, "tasks": ranked}
