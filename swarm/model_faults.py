"""Models that answer with nothing, as seen in recent agent logs.

call_llm logs ``[LLM] EMPTY_REPLY`` for every reply with no text and
``[LLM] PROVIDER_FAULT`` once a provider/phase returns EMPTY_REPLY_LIMIT empty
replies in a row (the agent then routes around it). /api/health reports both
per provider/phase/backend for the last hour, so a misconfigured model shows
up in minutes -- the router bug of 2026-11-04 went unnoticed for five days
while 557 calls came back empty.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

WINDOW_SECONDS = 3600
_CACHE_SECONDS = 60
_LINE = re.compile(r"\[LLM\] (EMPTY_REPLY|PROVIDER_FAULT) provider=(\S+) phase=(\S+) backend=(\S+)")
_cache: dict = {"at": 0.0, "key": None, "value": {}}


def scan(data_dir, window_seconds: int = WINDOW_SECONDS, now: float | None = None) -> dict:
    """{"<provider>/<phase>/<backend>": {"empty_replies", "faults", "agents"}} for logs
    written in the last *window_seconds*; only entries with at least one empty reply."""
    now = time.time() if now is None else now
    out: dict = {}
    try:
        entries = list(os.scandir(data_dir))
    except OSError:
        return out
    for entry in entries:
        name = entry.name
        if not (name.startswith("agent_") and name.endswith(".log")):
            continue
        try:
            if now - entry.stat().st_mtime > window_seconds:
                continue
            text = Path(entry.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "[LLM] EMPTY_REPLY" not in text and "[LLM] PROVIDER_FAULT" not in text:
            continue
        agent = name[len("agent_"):-len(".log")]
        for kind, provider, phase, backend in _LINE.findall(text):
            row = out.setdefault(f"{provider}/{phase}/{backend}",
                                 {"empty_replies": 0, "faults": 0, "agents": set()})
            row["empty_replies" if kind == "EMPTY_REPLY" else "faults"] += 1
            row["agents"].add(agent[:8])
    for row in out.values():
        row["agents"] = len(row["agents"])
    return out


def cached_scan(data_dir) -> dict:
    now = time.time()
    if _cache["key"] == str(data_dir) and now - _cache["at"] < _CACHE_SECONDS:
        return _cache["value"]
    value = scan(data_dir, now=now)
    _cache.update(at=now, key=str(data_dir), value=value)
    return value
