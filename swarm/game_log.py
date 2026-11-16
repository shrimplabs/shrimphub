"""The part of an Unreal game log an agent should read: warnings and errors.

A QA game writes ~100 KB of log, almost all engine start-up. Agents went to
ssh, ~/Library/Logs and nc to find the few lines that mattered ("Unable to
find RecastNavMesh instance" explained a whole stationary-creatures bug), so
game_log() returns those lines, deduplicated, with engine noise dropped.
"""
from __future__ import annotations

import re
from collections import OrderedDict

_TIMESTAMP = re.compile(r"^\[[\d.:\-]+\]\[\s*\d+\]")
_LEVEL = re.compile(r"\b(Error|Warning|Fatal|Ensure|Assert(?:ion)? failed|Exception|Callstack)\b|LogScript:|"
                    r"Script Stack|Accessed None|failed|Unable to", re.IGNORECASE)
# Categories that warn on every start-up and say nothing about the game.
_NOISE_CATEGORIES = (
    "LogShaderCompilers", "LogDerivedDataCache", "LogConfig", "LogPluginManager", "LogInit",
    "LogTrace", "LogAudio", "LogAudioMixer", "LogHMD", "LogEOSSDK", "LogEOSShared", "LogOnline",
    "LogStreaming", "LogTexture", "LogRHI", "LogVulkan", "LogVulkanRHI", "LogMetal", "LogSlate",
    "LogICUInternationalization", "LogLinux", "LogMac", "LogCore: Warning: Setting CPU affinity",
    "LogTurnkeySupport", "LogDeviceProfileManager", "LogAssetRegistry", "LogPakFile",
    "LogNetVersion", "LogUObjectArray", "LogCsvProfiler", "LogMemory", "LogFileManager",
    "LogTargetPlatformManager", "LogEditorDataStorage", "LogTemp: Error test:", "LogTemp: Error with",
    # Printed before the log categories start, on every launch.
    "Unable to find required SDK version", "Failed to find game directory",
)
# Never noise, whatever the category: LogMac/LogLinux report crashes.
_CRASH = re.compile(r"appError|Assertion failed|Fatal error|Unhandled Exception|Array index out of bounds", re.IGNORECASE)
MAX_LINES = 120


def _message(line: str) -> str:
    return _TIMESTAMP.sub("", line).strip()


def summarize(text: str, max_lines: int = MAX_LINES, tail: int = 30) -> dict:
    """Warnings/errors (deduplicated, counted, first-seen order) plus the raw tail."""
    seen: "OrderedDict[str, int]" = OrderedDict()
    for line in (text or "").splitlines():
        msg = _message(line)
        if not msg or not (_LEVEL.search(msg) or _CRASH.search(msg)):
            continue
        if any(msg.startswith(cat) for cat in _NOISE_CATEGORIES) and not _CRASH.search(msg):
            continue
        seen[msg] = seen.get(msg, 0) + 1
    lines = [f"{msg}  (x{n})" if n > 1 else msg for msg, n in seen.items()]
    dropped = max(0, len(lines) - max_lines)
    if dropped:
        lines = lines[:max_lines // 2] + [f"[... {dropped} more distinct lines ...]"] + lines[-max_lines // 2:]
    raw = (text or "").splitlines()
    return {"problems": "\n".join(lines), "distinct_problems": len(seen),
            "log_lines": len(raw), "tail": "\n".join(_message(l) for l in raw[-tail:])}
