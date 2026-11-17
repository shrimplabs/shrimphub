#!/usr/bin/env python3
"""
Swarm Controller - Entry Point

Thin entry point that delegates to swarm.api (Flask) or swarm.orchestrator.
Also exposes generate_task_script which swarm.api imports to build agent wrappers.
"""

import json
import os

# Force unbuffered stdout so monitor thread prints appear immediately in logs
# even when running under nohup or other output-redirecting wrappers.
os.environ.setdefault("PYTHONUNBUFFERED", "1")

import sys
sys.stdout.reconfigure(line_buffering=True)
from pathlib import Path
import re
from collections.abc import Iterable

from swarm.platform import godot_binary_available, resolve_godot_binary, shell_quote_command_arg

# ---------------------------------------------------------------------------
# Config -- loaded once at module level; swarm.api syncs these vars at startup
# ---------------------------------------------------------------------------

_CONFIG_FILE = Path(__file__).parent / "config.json"
_config: dict = {}
if _CONFIG_FILE.exists():
    try:
        _config = json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass

_configured_godot_path = str(_config.get("godot_path") or "").strip()
if _configured_godot_path and not os.environ.get("GODOT_PATH"):
    os.environ["GODOT_PATH"] = _configured_godot_path

# Load .env if present
_ENV_FILE = Path(__file__).parent / ".env"
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text(encoding="utf-8").strip().splitlines():
        if "=" in _line and not _line.startswith("#"):
            _k, _v = _line.split("=", 1)
            os.environ[_k.strip()] = _v.strip()

WORKSPACE: Path = Path(os.path.expanduser(_config.get("workspace", "~/workspace")))
API_PORT: int = _config.get("port", 5001)
DATA_DIR: Path = Path(__file__).parent / "data"  # synced by api.py at startup
MAX_LINES: int = _config.get("max_lines", 5000)
IGNORE_DIRS: set = set(_config.get("ignore_dirs", ["addons", ".git", ".godot"]))
IGNORE_EXTENSIONS: set = set(_config.get("ignore_extensions", [
    ".fbx", ".obj", ".glb", ".gltf", ".blend",
    ".png", ".jpg", ".jpeg", ".webp", ".svg",
    ".wav", ".mp3", ".ogg", ".opus",
    ".ttf", ".otf", ".woff",
    ".zip", ".tar", ".gz",
    ".import", ".uid",
]))
MCP_SERVERS: dict = _config.get("mcp_servers", {})
PROJECT_INTENT_PROMPT_VARIANT: str = _config.get("project_intent_prompt_variant", "exploratory")

# Prompt template warning collector -- appended to by _WarnUndefined when a prompt
# variable is missing; exposed via /api/health so ops can see broken prompts.
_prompt_warnings: list = []

def _validate_all_prompts() -> None:
    """Scan all prompt YAML files at startup and populate _prompt_warnings for any broken ones."""
    import yaml as _yaml
    prompts_dir = Path(__file__).parent / "prompts"
    for prompt_file in sorted(prompts_dir.rglob("*.yaml")):
        try:
            _yaml.safe_load(prompt_file.read_text(encoding="utf-8"))
        except _yaml.YAMLError as e:
            rel = str(prompt_file.relative_to(prompts_dir))
            msg = f"prompt '{rel}': YAML parse error -- {e}"
            print(f"[Prompt] ERROR at startup: {msg}")
            if msg not in _prompt_warnings:
                _prompt_warnings.append(msg)

_validate_all_prompts()

# LLM provider config
LLM_PROVIDER: str = _config.get("llm_provider", "minimax")
LLM_PROVIDERS: dict = {
    "minimax": {
        "base_url": "https://api.minimax.io/anthropic/v1",
        "model": "MiniMax-M3.1-Flash",
        "api_key_env": "MINIMAX_API_KEY",
        "format": "anthropic",
        "context_window": 1048576,
        "max_tokens": 32768,
    },
    "claude": {
        "base_url": "https://api.anthropic.com/v1",
        "model": "claude-sonnet-4-6",
        "api_key_env": "ANTHROPIC_API_KEY",
        "format": "anthropic_native",
        "max_tokens": 8096,
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "anthropic/claude-3.5-sonnet",
        "api_key_env": "OPENROUTER_API_KEY",
        "format": "openai",
        "max_tokens": 8096,
    },
    "kimi": {
        "base_url": "https://api.kimi.com/coding/v1",
        "model": "k2p5",
        "api_key_env": "KIMI_API_KEY",
        "format": "anthropic",
        "max_tokens": 32768,
    },
}
# Merge any user-defined provider overrides from config
for _name, _cfg in _config.get("llm_providers", {}).items():
    if _name in LLM_PROVIDERS:
        LLM_PROVIDERS[_name].update(_cfg)
    else:
        LLM_PROVIDERS[_name] = _cfg


def _sanitize_learnings_text(learnings_text: str) -> str:
    if not learnings_text:
        return ""
    banned_patterns = (
        r"rm\s+-f\s+.*\.gd\.uid",
        r"rm\s+-f\s+.*uid_cache\.bin",
        r"delete\s+.*\.gd\.uid",
        r"delete\s+.*uid_cache\.bin",
        r"avoid deleting .*\.godot",
    )
    kept: list[str] = []
    for line in learnings_text.splitlines():
        lowered = line.lower()
        if any(re.search(pattern, lowered) for pattern in banned_patterns):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


_LEARNINGS_STOPWORDS = {
    "this", "that", "with", "from", "into", "only", "before", "after", "while",
    "when", "then", "than", "they", "them", "their", "there", "would", "could",
    "should", "about", "because", "using", "used", "use", "task", "project",
    "agent", "agents", "repo", "file", "files", "tests", "test", "python",
    "feature", "bug", "refactor", "polish", "work", "current", "needs", "need",
    "adding", "implement", "implementation", "follow", "same", "first", "next",
    "check", "run", "runs", "path", "paths", "write", "edits", "edit",
    "src", "utils", "helper", "helpers", "module",
}

_GENERIC_LEARNINGS_HINTS = (
    "broadcast_",
    "lock",
    "claim",
    "sibling",
    "validation",
    "git status",
    "working tree",
    "already implemented",
    "already in head",
    "commit",
    "retry",
    "timeout",
)


def _description_terms(description: str) -> set[str]:
    if not description:
        return set()
    parts = re.split(r"[^a-zA-Z0-9_/.\-]+", description.lower())
    terms: set[str] = set()
    for part in parts:
        if not part:
            continue
        for token in re.split(r"[/_.\-]", part):
            token = token.strip()
            if len(token) < 4 or token.isdigit() or token in _LEARNINGS_STOPWORDS:
                continue
            terms.add(token)
    return terms


def _fileish_terms(text: str) -> set[str]:
    hits: set[str] = set()
    for match in re.findall(r"[a-zA-Z0-9_/.\-]+\.(?:py|gd|tscn|tres|md|json)", text.lower()):
        for token in re.split(r"[/_.\-]", match):
            token = token.strip()
            if len(token) >= 4 and token not in _LEARNINGS_STOPWORDS:
                hits.add(token)
    return hits


def _iter_learning_entries(learnings_text: str) -> Iterable[tuple[str, list[str]]]:
    if not learnings_text:
        return []
    parts = [
        part.strip()
        for part in re.split(r"(?=^## \d{4}-\d{2}-\d{2})", learnings_text, flags=re.MULTILINE)
        if part.strip()
    ]
    entries: list[tuple[str, list[str]]] = []
    for part in parts:
        lines = [line.rstrip() for line in part.splitlines() if line.strip()]
        if not lines:
            continue
        header = lines[0]
        bullets = [line for line in lines[1:] if line.lstrip().startswith("- ")]
        if bullets:
            entries.append((header, bullets))
    return entries


def _filter_learnings_text(learnings_text: str, description: str) -> str:
    """Keep only recent and relevant learnings for the current task description."""
    entries = list(_iter_learning_entries(learnings_text))
    if not entries:
        return ""

    task_terms = _description_terms(description)
    task_file_terms = _fileish_terms(description)
    kept_entries: list[str] = []

    # File is written newest-first; keep only the freshest few entries.
    for header, bullets in entries[:3]:
        kept_bullets: list[str] = []
        for bullet in bullets:
            lowered = bullet.lower()
            if any(hint in lowered for hint in _GENERIC_LEARNINGS_HINTS):
                kept_bullets.append(bullet)
                continue
            bullet_file_terms = _fileish_terms(bullet)
            if bullet_file_terms:
                if task_file_terms and task_file_terms.intersection(bullet_file_terms):
                    kept_bullets.append(bullet)
                continue
            bullet_terms = _description_terms(bullet)
            if task_terms and task_terms.intersection(bullet_terms):
                kept_bullets.append(bullet)
        if kept_bullets:
            kept_entries.append("\n".join([header, *kept_bullets]))

    return "\n\n".join(kept_entries).strip()


def _compact_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _truncate_text(text: str, limit: int = 220) -> str:
    compact = _compact_whitespace(text)
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "..."


def _extract_markdown_section(text: str, headings: tuple[str, ...]) -> str:
    if not text:
        return ""
    lines = text.splitlines()
    capture = False
    collected: list[str] = []
    heading_set = {h.strip().lower() for h in headings}
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip().lower()
            if capture:
                break
            capture = heading in heading_set
            continue
        if not capture:
            continue
        if stripped:
            collected.append(stripped)
        elif collected:
            break
    return "\n".join(collected).strip()


def _extract_first_markdown_paragraph(text: str) -> str:
    if not text:
        return ""
    paragraph: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            if paragraph:
                break
            continue
        paragraph.append(line)
    return " ".join(paragraph).strip()


def _extract_markdown_bullets(text: str, heading: str) -> list[str]:
    section = _extract_markdown_section(text, (heading,))
    bullets: list[str] = []
    for line in section.splitlines():
        cleaned = re.sub(r"^\s*[-*]\s*", "", line).strip()
        if cleaned:
            bullets.append(cleaned)
    return bullets


def _doc_summary(project_path: Path) -> dict:
    found_docs: list[str] = []
    goal = ""
    quality_gates: list[str] = []
    for name in ("GAME_DESIGN.md", "README.md", "PROJECT_CLOSURE.md"):
        path = project_path / name
        if not path.exists():
            continue
        found_docs.append(name)
        try:
            text = path.read_text()
        except Exception:
            continue
        if name == "GAME_DESIGN.md":
            if not goal:
                goal = _extract_markdown_section(text, ("Overview", "Summary")) or _extract_first_markdown_paragraph(text)
            if not quality_gates:
                quality_gates = _extract_markdown_bullets(text, "Quality Gates")
        elif name == "README.md" and not goal:
            goal = _extract_first_markdown_paragraph(text)
    return {
        "found_docs": found_docs,
        "goal": _truncate_text(goal, 240),
        "quality_gates": [_truncate_text(g, 120) for g in quality_gates[:3]],
    }


def _task_memory_label(task: dict | None) -> str:
    if not task:
        return ""
    metadata = task.get("metadata") or {}
    for candidate in (metadata.get("title"), metadata.get("story_title"), task.get("title")):
        if isinstance(candidate, str) and candidate.strip():
            return _truncate_text(candidate.strip(), 90)
    desc = str(task.get("description") or "")
    for raw_line in desc.splitlines():
        cleaned = raw_line.strip().lstrip("#").strip()
        if not cleaned:
            continue
        lower = cleaned.lower()
        if lower.startswith(("acceptance criteria", "depends-on", "original task", "validation failed after")):
            continue
        if cleaned.startswith("-"):
            cleaned = cleaned.lstrip("-").strip()
        if cleaned:
            return _truncate_text(cleaned, 90)
    return task.get("id", "task")


def _task_memory_is_low_signal(label: str) -> bool:
    lowered = (label or "").strip().lower()
    if not lowered:
        return True
    noisy_prefixes = (
        "validation bug task",
        "closure repair task",
        "terminal recovery continuation",
        "recovery task:",
        "continuation of task",
    )
    return any(lowered.startswith(prefix) for prefix in noisy_prefixes)


def _read_task_history_tail(project: str, limit: int = 3, tail_lines: int = 400) -> list[dict]:
    history_path = DATA_DIR / "task-history.jsonl"
    if not history_path.exists():
        return []

    try:
        with history_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            remaining = handle.tell()
            chunk_size = 8192
            buffer = b""
            while remaining > 0 and buffer.count(b"\n") < tail_lines:
                read_size = min(chunk_size, remaining)
                remaining -= read_size
                handle.seek(remaining)
                buffer = handle.read(read_size) + buffer
        lines = buffer.decode("utf-8", errors="ignore").splitlines()
    except Exception:
        return []

    results: list[dict] = []
    seen: set[str] = set()
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except Exception:
            continue
        if record.get("project") != project or record.get("status") != "completed":
            continue
        task_id = str(record.get("id") or "").strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        results.append(record)
        if len(results) >= limit:
            break
    return results


def _recent_completed_task_memory(project: str, live_tasks: list[dict], limit: int = 3) -> list[str]:
    memories: list[str] = []
    seen: set[str] = set()

    live_completed = sorted(
        (t for t in live_tasks if t.get("status") == "completed"),
        key=lambda t: t.get("completed") or t.get("created") or "",
        reverse=True,
    )
    for task in live_completed:
        task_id = task.get("id")
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        label = _task_memory_label(task)
        if _task_memory_is_low_signal(label):
            continue
        memories.append(f"{task_id}: {label}")
        if len(memories) >= limit:
            return memories

    for task in _read_task_history_tail(project, limit=limit):
        task_id = task.get("id")
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        label = _task_memory_label(task)
        if _task_memory_is_low_signal(label):
            continue
        memories.append(f"{task_id}: {label}")
        if len(memories) >= limit:
            break
    return memories


def _latest_verification_summary(project: str) -> list[str]:
    try:
        from swarm import db as _db
        runs = _db.verification_run_list_by_project(project, limit=1)
    except Exception:
        return []
    if not runs:
        return []

    run = runs[0]
    results = dict(run.get("results_json") or {})
    summary: list[str] = []
    for key in ("boot_ok", "tests_ok", "smoke_ok"):
        if key in results and results.get(key) is not None:
            summary.append(f"{key}={results.get(key)}")
    critical_flows = results.get("critical_flows") or {}
    if isinstance(critical_flows, dict) and critical_flows:
        passed = sum(1 for value in critical_flows.values() if value)
        summary.append(f"critical_flows_passed={passed}/{len(critical_flows)}")
    errors = results.get("errors") or []
    if errors:
        summary.append(f"errors={len(errors)}")
    return summary[:4]


def _project_context_packet(task: dict, project_path: Path) -> str:
    try:
        from swarm import db as _db
        from swarm.closure.specs import normalize_project_spec
    except Exception:
        return ""

    try:
        project_row = _db.project_get(task["project"]) or {}
        live_tasks = _db.task_get_by_project(task["project"]) or []
    except Exception:
        project_row = {}
        live_tasks = []

    task_id = task.get("id", "unknown")
    live_task_map = {t.get("id"): t for t in live_tasks if t.get("id")}
    current_task = live_task_map.get(task_id, task)
    doc_info = _doc_summary(project_path)

    depends_on = []
    for dep_id in list(current_task.get("dependencies") or [])[:3]:
        dep_task = live_task_map.get(dep_id)
        depends_on.append(f"{dep_id} ({_task_memory_label(dep_task)})" if dep_task else dep_id)

    downstream = [
        t for t in live_tasks
        if task_id in set(t.get("dependencies") or [])
    ]
    unlocks = [f"{t.get('id')}: {_task_memory_label(t)}" for t in downstream[:3]]

    try:
        profile = project_row.get("profile")
        closure_spec = normalize_project_spec(project_row.get("closure_spec"), profile)
    except Exception:
        closure_spec = project_row.get("closure_spec") or {}

    critical_flows = list(closure_spec.get("critical_flows") or [])
    flow_labels = []
    for flow in critical_flows[:3]:
        if isinstance(flow, dict):
            label = flow.get("description") or flow.get("id")
        else:
            label = str(flow)
        if label:
            flow_labels.append(_truncate_text(label, 80))

    verification_lines = _latest_verification_summary(task["project"])
    invariant_lines: list[str] = list(verification_lines)
    for gate in doc_info.get("quality_gates", []):
        if len(invariant_lines) >= 5:
            break
        invariant_lines.append(gate)
    invariant_lines = [_truncate_text(line, 110) for line in invariant_lines[:5]]

    packet_lines = ["## PROJECT CONTEXT PACKET"]
    if doc_info.get("goal"):
        packet_lines.append(f"- Project goal: {doc_info['goal']}")
    if doc_info.get("found_docs"):
        packet_lines.append(f"- Intent docs: {', '.join(doc_info['found_docs'])}")

    position = [f"`{task_id}` ({current_task.get('type', task.get('type', 'task'))})"]
    if depends_on:
        position.append("depends on " + "; ".join(depends_on))
    if unlocks:
        position.append("unlocks " + "; ".join(unlocks))
    packet_lines.append("- Task position: " + " | ".join(position))

    closure_mode = project_row.get("closure_mode") or closure_spec.get("mode")
    closure_status = project_row.get("closure_status")
    closure_bits = []
    if closure_mode:
        closure_bits.append(f"mode `{closure_mode}`")
    if closure_status:
        closure_bits.append(f"status `{closure_status}`")
    if flow_labels:
        closure_bits.append("critical flows: " + "; ".join(flow_labels))
    if closure_bits:
        packet_lines.append("- Current closure target: " + " | ".join(closure_bits))

    if invariant_lines:
        packet_lines.append("- Invariants / quality gates:")
        for line in invariant_lines:
            packet_lines.append(f"  - {line}")

    recent_memory = _recent_completed_task_memory(task["project"], live_tasks, limit=3)
    if recent_memory:
        packet_lines.append("- Recent completed tasks:")
        for line in recent_memory:
            packet_lines.append(f"  - {line}")

    if len(packet_lines) <= 1:
        return ""
    return "\n".join(packet_lines) + "\n\n"


# ---------------------------------------------------------------------------
# Godot validation prompt block -- shared across feature/bug/polish prompts
# ---------------------------------------------------------------------------

def _godot_status_block(godot_bin: str, godot_command: str) -> str:
    if godot_binary_available(godot_bin):
        return (
            f"Godot executable configured by the swarm controller: {godot_bin}\n"
            f"Use this shell command prefix for Godot validation: {godot_command}"
        )
    return (
        "Godot executable is NOT configured or discoverable by the swarm controller.\n"
        "Use the controller configuration as the source of truth. Report this as a "
        "configuration blocker and ask the operator to set config.json `godot_path` "
        "or the GODOT_PATH environment variable."
    )


def _godot_validation_block(
    project_path_str: str,
    godot_bin: str,
    godot_command: str,
    godot_status: str,
    include_gut: bool = False,
) -> str:
    """Return the numbered validation steps for Godot agent prompts."""
    if not godot_binary_available(godot_bin):
        return f"""{godot_status}

BEFORE committing, do not attempt Godot validation until the controller provides a valid executable path.
You may still run non-Godot checks, but if this task requires Godot execution, stop and report the blocker."""

    project_arg = shell_quote_command_arg(project_path_str)
    gut_step = ""
    if include_gut:
        gut_step = f"""
   d) GUT unit tests (only if addons/gut/ exists):
      run_command("{godot_command} --headless --path {project_arg} --script res://addons/gut/gut_cmdln.gd -- -gdir=res://tests -gexit 2>&1", timeout=300)
      ALL tests must pass (exit 0, no FAILED lines). Fix failures before committing.
      NOTE: GUT runs take 2-3 minutes with many tests -- always pass timeout=300."""

    return f"""{godot_status}

BEFORE committing, run the full validation suite in order:

   a) Script parse check -- write res://_swarm_check.gd then run it:
      Content:
        extends SceneTree
        func _init():
            var errors = []
            _scan("res://", errors)
            if errors.size() > 0:
                for e in errors: print("SCRIPT ERROR: " + e)
                quit(1)
            else: print("All scripts OK"); quit(0)
        func _scan(path: String, errors: Array) -> void:
            var dir = DirAccess.open(path)
            if dir == null: return
            dir.list_dir_begin()
            var f = dir.get_next()
            while f != "":
                if dir.current_is_dir() and not f.begins_with(".") and f != "addons" and f != "tests":
                    _scan(path + f + "/", errors)
                elif f.ends_with(".gd"):
                    var s = load(path + f)
                    if s == null: errors.append("Failed to load: " + path + f)
                f = dir.get_next()
      Run: run_command("{godot_command} --headless --path {project_arg} --script res://_swarm_check.gd --quit 2>&1")

   b) Scene load check -- write res://_swarm_scene_check.gd then run it:
      Content:
        extends SceneTree
        func _init():
            var errors = []
            _scan("res://", errors)
            if errors.size() > 0:
                for e in errors: print("SCENE ERROR: " + e)
                quit(1)
            else: print("All scenes OK"); quit(0)
        func _scan(path: String, errors: Array) -> void:
            var dir = DirAccess.open(path)
            if dir == null: return
            dir.list_dir_begin()
            var f = dir.get_next()
            while f != "":
                if dir.current_is_dir() and not f.begins_with(".") and f != "addons":
                    _scan(path + f + "/", errors)
                elif f.ends_with(".tscn"):
                    var s = load(path + f)
                    if s == null: errors.append("Failed to load scene: " + path + f)
                f = dir.get_next()
      Run: run_command("{godot_command} --headless --path {project_arg} --script res://_swarm_scene_check.gd --quit 2>&1")

   c) Main scene instantiate check:
      - Read project.godot using read_file("{project_path_str}/project.godot") and find run/main_scene.
      - Write res://_swarm_main_check.gd using the path found (replace MAIN_SCENE_PATH below):
        extends SceneTree
        func _init():
            var packed = load("MAIN_SCENE_PATH")
            if packed == null: print("SCENE ERROR: Cannot load main scene"); quit(1)
            var instance = packed.instantiate()
            if instance == null: print("SCENE ERROR: Cannot instantiate main scene"); quit(1)
            instance.free(); print("Main scene OK"); quit(0)
      Run: run_command("{godot_command} --headless --path {project_arg} --script res://_swarm_main_check.gd --quit 2>&1")
{gut_step}
   z) Delete all temp files with delete_file/write-safe tooling or Python pathlib; do not use platform-specific rm.
   Fix ALL errors before committing. Only commit after every check above passes."""


# ---------------------------------------------------------------------------
# Player Data block -- fetches telemetry summary for the project and formats
# the "Player Data (last 30 days)" section per internal/docs/telemetry-spec.md.
# Returns "" when no telemetry exists so the conditional block in
# project_plan.yaml is dark/no-op for projects without a telemetry.db.
# ---------------------------------------------------------------------------


def _build_player_data_block(project: str) -> str:
    """Return a formatted Player Data block for *project* or "" if unavailable.

    Uses ``swarm.telemetry_db`` aggregates (same helpers ``api_telemetry.py``
    relies on: session_counts / victory_rate / median_playtime / top_quit_scenes /
    top_death_causes). The block is gated on a non-zero session count so it is
    dark for any project whose telemetry DB is missing, empty, or has no
    sessions yet -- matching telemetry-spec.md's "only when telemetry summary
    is available" rule.

    Format (multi-line, exact text):

        ## Player Data (last 30 days)
        - Sessions: <N> | Victory rate: <P>% | Median playtime: <M>m<Ss>s
        - Top quit point: <scene> (<P>% of sessions quit here)
        - Top death cause: <cause> (<count> deaths)

        Prioritize tasks that address the <scene> drop-off and <cause> difficulty.
    """
    try:
        from swarm import telemetry_db as _tdb
    except Exception:
        return ""

    # If the DB was never initialised in this process, init it lazily so the
    # cold-DB path returns zero aggregates rather than raising RuntimeError.
    try:
        if not _tdb._initialized or _tdb._db_path is None:
            _candidate = Path(DATA_DIR) / "telemetry.db"
            try:
                _tdb.init(_candidate)
            except Exception:
                return ""
    except Exception:
        return ""

    try:
        sessions = int(_tdb.session_counts(project).get("session_count", 0) or 0)
    except Exception:
        sessions = 0
    if sessions <= 0:
        return ""

    try:
        vr = float(_tdb.victory_rate(project).get("victory_rate", 0.0) or 0.0)
    except Exception:
        vr = 0.0
    try:
        mp_s = float(_tdb.median_playtime(project).get("median_playtime_s", 0.0) or 0.0)
    except Exception:
        mp_s = 0.0
    try:
        top_quits = _tdb.top_quit_scenes(project, limit=1) or []
    except Exception:
        top_quits = []
    try:
        top_causes = _tdb.top_death_causes(project, limit=1) or []
    except Exception:
        top_causes = []

    # Format helpers
    vr_pct = int(round(vr * 100))
    total_secs = int(round(mp_s))
    minutes = total_secs // 60
    seconds = total_secs % 60

    if top_quits:
        q = top_quits[0]
        quit_scene = str(q.get("scene") or "unknown")
        quit_count = int(q.get("count") or 0)
        quit_pct = int(round((quit_count / sessions) * 100)) if sessions else 0
        quit_line = (
            f"- Top quit point: {quit_scene} ({quit_pct}% of sessions quit here)"
        )
    else:
        quit_scene = "unknown"
        quit_line = "- Top quit point: unknown (no quit events recorded)"

    if top_causes:
        d = top_causes[0]
        death_cause = str(d.get("cause") or "unknown")
        death_count = int(d.get("count") or 0)
        death_line = f"- Top death cause: {death_cause} ({death_count} deaths)"
    else:
        death_cause = "unknown"
        death_line = "- Top death cause: unknown (no player_died events recorded)"

    header = (
        "## Player Data (last 30 days)\n"
        f"- Sessions: {sessions} | Victory rate: {vr_pct}% | "
        f"Median playtime: {minutes}m{seconds:02d}s"
    )
    instruction = (
        f"\nPrioritize tasks that address the {quit_scene} drop-off and "
        f"{death_cause} difficulty."
    )
    return f"{header}\n{quit_line}\n{death_line}\n{instruction}"


# ---------------------------------------------------------------------------
# Prompt loader -- Jinja2 + YAML with << >> delimiters (no {} escaping needed)
# ---------------------------------------------------------------------------

def _load_prompt(name: str, **vars) -> tuple:
    """Load prompts/<name>.yaml and render system+user with Jinja2.

    Templates may use `<% include 'common/foo.md' %>` to pull in shared blocks
    from prompts/common/. The FileSystemLoader makes includes work even when the
    parent template is loaded via from_string().

    Missing template variables are replaced with an empty string and logged as
    warnings rather than raising -- a broken prompt should never crash fill_slots
    for all other projects.
    """
    import yaml
    from jinja2 import Environment, FileSystemLoader, Undefined

    class _WarnUndefined(Undefined):
        """Renders as empty string but prints a warning so missing vars are visible."""
        def __str__(self):
            msg = f"prompt '{name}': undefined variable '{self._undefined_name}'"
            print(f"[Prompt] WARNING: {msg} -- rendered as empty string")
            import swarm_runner as _sr
            if msg not in _sr._prompt_warnings:
                _sr._prompt_warnings.append(msg)
            return ""
        def __iter__(self):
            return iter([])
        def __bool__(self):
            return False

    prompts_dir = Path(__file__).parent / "prompts"
    parts = name.split("/")
    prompt_file = prompts_dir / "/".join(parts[:-1]) / (parts[-1] + ".yaml")
    try:
        data = yaml.safe_load(prompt_file.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        msg = f"prompt '{name}': YAML parse error -- {e}"
        print(f"[Prompt] ERROR: {msg}")
        import swarm_runner as _sr
        if msg not in _sr._prompt_warnings:
            _sr._prompt_warnings.append(msg)
        raise RuntimeError(msg) from e

    env = Environment(
        loader=FileSystemLoader(str(prompts_dir)),
        variable_start_string="<<",
        variable_end_string=">>",
        block_start_string="<%",
        block_end_string="%>",
        undefined=_WarnUndefined,
        keep_trailing_newline=True,
    )
    system = env.from_string(data["system"]).render(**vars).strip()
    user   = env.from_string(data["user"]).render(**vars).strip()
    return system, user


# ---------------------------------------------------------------------------
# generate_task_script -- imported by swarm.api and swarm.orchestrator
# ---------------------------------------------------------------------------

def generate_task_script(task: dict) -> str:
    """Generate a thin wrapper script that imports swarm.agent_runtime and sets config."""
    # Re-fetch the task from DB so any description update that arrived after the
    # task was selected (race condition) is picked up before the script is baked.
    try:
        from swarm import db as _db
        fresh = _db.task_get(task.get("id", ""))
        if fresh:
            # Keep the worktree spawn_agent just created, even if it has not
            # reached the DB row yet -- without it the agent edits the shared tree.
            _wt_meta = {k: v for k, v in (task.get("metadata") or {}).items()
                        if k in ("worktree_path", "worktree_branch") and v}
            if _wt_meta:
                fresh = dict(fresh)
                fresh["metadata"] = {**(fresh.get("metadata") or {}), **_wt_meta}
            task = fresh
    except Exception:
        pass

    project     = task["project"]
    task_type   = task["type"]
    description = task.get("description", "")
    # The stored task text, before the context blocks below are prepended.
    task_objective = description
    task_id     = task.get("id", "unknown")

    # Use worktree path if the orchestrator created one (parallel agent isolation)
    metadata = task.get("metadata", {}) or {}
    worktree_path_str = metadata.get("worktree_path")
    worktree_branch_str = metadata.get("worktree_branch", "")
    project_path = Path(worktree_path_str) if worktree_path_str else WORKSPACE / project

    # Detect project type (check the actual project dir, not worktree, for config files)
    _base_project_path = WORKSPACE / project
    from swarm import project_kind as _project_kind
    is_python = _project_kind.is_python(_base_project_path)
    is_typescript = _project_kind.is_typescript(_base_project_path)
    is_unreal = _project_kind.is_unreal(_base_project_path)

    # Tiered retry context: richer context on each successive attempt.
    # Research feeder results always take precedence (they contain a targeted diagnosis).
    #
    # Attempt 1: description only (no prefix)
    # Attempt 2: description + last_failure excerpt
    # Attempt 3+: description + last_failure + git diff stat + "try a fundamentally different approach"
    # Post-research: description + research_context diagnosis (overrides all of the above)
    retry_prefix = ""
    attempt_number = metadata.get("failure_attempt", 0)

    if metadata.get("research_context"):
        # Post-research tier: targeted diagnosis from a research feeder
        retry_prefix = (
            "\n```\n// RESEARCH DIAGNOSIS (read before anything else)\n"
            "A dedicated research agent investigated why previous attempts failed.\n"
            "Apply this diagnosis -- do not repeat the same approaches that failed.\n\n"
            + metadata["research_context"][:2000]
            + "\n```\n\n"
        )
    elif attempt_number >= 3 and metadata.get("last_failure"):
        # Attempt 3+: last failure + git diff of what attempt 2 changed + directive
        git_log_lines = []
        git_diff_stat = ""
        try:
            import subprocess as _sp
            _r = _sp.run(["git", "log", "--oneline", "-5"],
                         capture_output=True, text=True, cwd=str(project_path), timeout=5)
            if _r.returncode == 0:
                git_log_lines = _r.stdout.strip().splitlines()
            _d = _sp.run(["git", "diff", "HEAD~1", "--stat"],
                         capture_output=True, text=True, cwd=str(project_path), timeout=5)
            if _d.returncode == 0 and _d.stdout.strip():
                git_diff_stat = _d.stdout.strip()
        except Exception:
            pass
        retry_context = {
            "attempt": attempt_number,
            "max_attempts": task.get("max_attempts", 3),
            "previous_error": metadata["last_failure"],
            "what_changed_last_attempt": git_diff_stat or "(no committed changes)",
            "recent_commits": git_log_lines,
            "directive": "Previous approaches have not worked. Try a fundamentally different approach.",
        }
        retry_prefix = (
            "\n```json\n// RETRY CONTEXT (attempt %d -- try a different approach)\n" % attempt_number
            + json.dumps(retry_context, indent=2)
            + "\n```\n\n"
        )
    elif attempt_number >= 1 and metadata.get("last_failure"):
        # Attempt 2: last failure excerpt only
        retry_context = {
            "attempt": attempt_number,
            "max_attempts": task.get("max_attempts", 3),
            "previous_error": metadata["last_failure"],
        }
        retry_prefix = (
            "\n```json\n// RETRY CONTEXT\n"
            + json.dumps(retry_context, indent=2)
            + "\n```\n\n"
        )

    attempt_notes = metadata.get("attempt_notes") or []
    if attempt_notes:
        # Handoff notes distilled from earlier attempts (record_attempt_notes):
        # what they established and what not to repeat.
        notes_text = "\n\n".join(
            f"Attempt {n.get('attempt', '?')}:\n{n.get('notes', '')}" for n in attempt_notes[-2:]
        )
        retry_prefix = (
            "\n```\n// WHAT EARLIER ATTEMPTS LEARNED (read before exploring)\n"
            "Earlier attempts at this task ended without completing. Build on what they established;\n"
            "do not repeat what they tried and ruled out.\n\n" + notes_text[:3000] + "\n```\n\n"
            + retry_prefix
        )
    merge_conflict = metadata.get("merge_conflict") or {}
    if merge_conflict:
        # The previous run finished its work, but merging its branch into the
        # project collided with changes that landed meanwhile. Resolve that
        # first, in this (kept) worktree -- the work itself is already there.
        files = merge_conflict.get("files") or []
        binary = merge_conflict.get("binary_files") or []
        text_files = [f for f in files if f not in binary]
        steps = ["1. run_command(\"git merge " + (merge_conflict.get("main_head") or "main")[:12]
                 + "\") in your worktree (merging the project's current head)."]
        if text_files:
            steps.append("2. Resolve the conflict markers in: " + ", ".join(text_files)
                         + " -- keep BOTH sides' intent (e.g. both module names in a Build.cs list), then git add them.")
        if binary:
            steps.append("3. Binary files cannot be merged: " + ", ".join(binary)
                         + ". Take the project's version (git checkout --theirs <file>; git add <file>), then RE-APPLY your change by"
                         " re-running your committed generator script (Scripts/...) through the asset tool. Never hand-edit them.")
        steps.append("4. Finish the merge commit, rebuild/validate until it passes, commit, and complete the task.")
        retry_prefix = (
            "\n```\n// MERGE CONFLICT -- resolve this first (round "
            + str(merge_conflict.get("rounds", 1)) + ")\n"
            "Your previous run completed the task, but its branch could not be merged: main changed the same files meanwhile.\n"
            "Do NOT redo the task. In your worktree:\n" + "\n".join(steps)
            + "\n```\n\n" + retry_prefix
        )
    # A run that ended with report_blocked, then released by the operator:
    # the report and the operator's reply come before everything else.
    from swarm import blocked as _blocked
    # What other tasks and agents already did about the same problem: the bug
    # QA re-filed, the task this one continues, notes the operator sent.
    from swarm import db as _history_db, task_history as _task_history
    retry_prefix = (
        _blocked.prompt_block(metadata)
        + _task_history.prompt_block(_history_db, task)
        + _task_history.rerun_block(_history_db, task)
        + retry_prefix
    )
    description = retry_prefix + description

    try:
        context_packet = _project_context_packet(task, project_path)
        if context_packet:
            description = context_packet + description
    except Exception:
        pass

    # Project notes: inject context set by the user (E)
    try:
        from swarm import db as _db
        _notes = _db.project_get_notes(project)
        if _notes and _notes.strip():
            description = f"PROJECT CONTEXT:\n{_notes.strip()}\n\n{description}"
    except Exception:
        pass

    # Recent git commits: prepend for all tasks
    try:
        import subprocess as _subp
        _git = _subp.run(["git", "log", "--oneline", "-5"],
                         capture_output=True, text=True, cwd=str(project_path), timeout=5)
        if _git.returncode == 0 and _git.stdout.strip():
            description = f"RECENT COMMITS:\n{_git.stdout.strip()}\n\n{description}"
    except Exception:
        pass

    # Learnings: inject observations from previous runs of same (project, task_type)
    # Keep bug/recovery prompts much tighter; stale broad notes cause more harm than help there.
    try:
        from swarm.learnings import get_learnings
        _learnings_text = get_learnings(project, task_type, str(DATA_DIR))
        _learnings_text = _sanitize_learnings_text(_learnings_text)
        _learnings_text = _filter_learnings_text(_learnings_text, description)
        if task_type in ("bug", "qa", "hybrid_qa", "harness_qa"):
            _learnings_text = ""
        if _learnings_text:
            description = f"NOTES FROM PREVIOUS RUNS:\n{_learnings_text}\n\n{description}"
    except Exception:
        pass

    # Agent Knowledge: prepend any persistent structural facts from AGENT_KNOWLEDGE.md
    try:
        from swarm.agent_runtime import read_agent_knowledge
        _knowledge_text = read_agent_knowledge(str(project_path))
        if _knowledge_text:
            description = f"PROJECT KNOWLEDGE:\n{_knowledge_text}\n\n{description}"
    except Exception:
        pass

    # Validation State: inject current validation status from VALIDATION_STATE.md
    # This is a separate overwrite-only file so it never grows unboundedly.
    try:
        from swarm.tools.knowledge import read_validation_state
        _validation_state = read_validation_state(str(project_path))
        if _validation_state:
            description = f"VALIDATION STATE:\n{_validation_state}\n\n{description}"
    except Exception:
        pass

    # Broadcast log: inject recent entries from other agents working on this project
    try:
        _broadcast_path = DATA_DIR / "broadcast" / f"{project.replace('/', '_').replace(chr(92), '_')}.log"
        if _broadcast_path.exists():
            _lines = _broadcast_path.read_text().splitlines()
            if _lines:
                _tail = "\n".join(_lines[-30:])
                description = (
                    f"## Recent Project Broadcast\n"
                    f"The following observations were left by recent agents working on this project:\n"
                    f"{_tail}\n\n"
                    f"{description}"
                )
    except Exception:
        pass

    # ---- Common render vars ----
    _godot_bin = resolve_godot_binary()
    _godot_command = shell_quote_command_arg(_godot_bin)
    _godot_status = _godot_status_block(_godot_bin, _godot_command)
    _validation_with_gut = _godot_validation_block(
        str(project_path),
        godot_bin=_godot_bin,
        godot_command=_godot_command,
        godot_status=_godot_status,
        include_gut=True,
    )
    _validation_without_gut = _godot_validation_block(
        str(project_path),
        godot_bin=_godot_bin,
        godot_command=_godot_command,
        godot_status=_godot_status,
        include_gut=False,
    )
    _common = dict(
        project=project,
        description=description,
        project_path=str(project_path),
        project_path_arg=shell_quote_command_arg(str(project_path)),
        godot_bin=_godot_bin,
        godot_command=_godot_command,
        godot_status=_godot_status,
        prompt_intent_variant=PROJECT_INTENT_PROMPT_VARIANT,
        engine="unreal" if _project_kind.is_unreal(_base_project_path) else "godot",
    )

    # ---- Godot prompts ----
    feature_system, feature_user = _load_prompt(
        "feature", **_common, validation_block=_validation_with_gut,
    )
    bug_system, bug_user = _load_prompt(
        "bug", **_common, validation_block=_validation_without_gut,
    )
    polish_system, polish_user = _load_prompt(
        "polish", **_common, validation_block=_validation_without_gut,
    )
    audit_system, audit_user = _load_prompt("audit", **_common)
    audit_learnings_system, audit_learnings_user = _load_prompt(
        "audit_learnings", **_common, data_dir=str(DATA_DIR)
    )
    triage_system, triage_user = _load_prompt("triage", **_common)
    qa_cycle = int((metadata.get("qa_cycle") or 0))
    qa_max_cycles = int(_config.get("qa_max_cycles", 3))
    meta_investigation_enabled = bool(_config.get("meta_investigation", True))
    meta_investigation_provider = str(_config.get("meta_investigation_provider", ""))

    # Multi-model phase config
    scout_provider = str(_config.get("scout_provider", ""))
    # Only enable scout phase for implementation task types; read-only types stay on main model
    _scout_loops_cfg = _config.get("scout_loops", {})
    _default_scout_loops = {"bug": 15, "feature": 25, "refactor": 20, "polish": 15, "art_pass": 15}
    scout_loops = {**_default_scout_loops, **_scout_loops_cfg} if scout_provider else {}
    compaction_provider = str(_config.get("compaction_provider", ""))
    plan_provider = str(_config.get("plan_provider", ""))
    synthesize_provider = str(_config.get("synthesize_provider", ""))
    # Pipeline resolution (priority: per-task > project-level > global config)
    _pipelines_cfg = _config.get("pipelines", {})
    _project_pipelines_cfg = _config.get("project_pipelines", {})
    _project_pipeline_cfg = _project_pipelines_cfg.get(project, {})
    # Per-project provider overrides (e.g. _work_provider, _scout_provider in project_pipelines)
    work_provider = str(_project_pipeline_cfg.get("_work_provider") or _config.get("work_provider", ""))
    _pipeline_from_metadata = metadata.get("pipeline")  # set at task creation for A/B testing
    _project_pipeline_override = _project_pipeline_cfg.get(task_type) \
        or _project_pipeline_cfg.get("*")
    _project_phase_loop_limits = _project_pipeline_cfg.get("_phase_loop_limits", {})
    # Global per-task-type phase loop limit defaults (e.g. art_pass work phase = 300)
    _global_phase_loop_limits_by_type = _config.get("phase_loop_limits_by_type", {})
    _type_phase_loop_limits = _global_phase_loop_limits_by_type.get(task_type, {})
    _DEFAULT_PHASE_LOOP_LIMITS = {
        "art_pass": {"work": 300},
        # refactor: large structural splits need more loops than the 150 default;
        # probe v1 showed plan→diagnose→work failing at 150 mid-split with a parse error
        "refactor": {"work": 200},
    }
    _default_type_limits = _DEFAULT_PHASE_LOOP_LIMITS.get(task_type, {})
    phase_loop_limits = (
        metadata.get("phase_loop_limits")
        or _project_phase_loop_limits
        or _type_phase_loop_limits
        or _default_type_limits
        or {}
    )
    _project_experiment_cfg = _project_pipeline_cfg.get("_experiment", {}) if isinstance(_project_pipeline_cfg.get("_experiment", {}), dict) else {}
    _metadata_pipeline_mode = str(metadata.get("pipeline_mode") or metadata.get("experiment_pipeline_mode") or "")
    _project_pipeline_mode = str(_project_experiment_cfg.get("pipeline_mode") or _project_pipeline_cfg.get("_pipeline_mode") or "")
    _global_adaptive_flat = bool(_config.get("adaptive_flat", True))  # default on; set false in config.json to disable
    _explicit_non_flat = _metadata_pipeline_mode in ("fixed", "flat", "phase") or _project_pipeline_mode in ("fixed", "flat", "phase")
    # Global config takes precedence over task metadata -- disabling adaptive_flat in config.json
    # must override any per-task metadata flag set when the task was created under the old config.
    adaptive_flat_enabled = bool(
        _global_adaptive_flat and (
            metadata.get("adaptive_flat")
            or _metadata_pipeline_mode == "adaptive_flat"
            or _project_pipeline_mode == "adaptive_flat"
            or not _explicit_non_flat
        )
    )
    _global_loop_model_routing = _config.get("loop_model_routing", {}) if isinstance(_config.get("loop_model_routing", {}), dict) else {}
    _project_loop_model_routing = _project_pipeline_cfg.get("_loop_model_routing", {}) if isinstance(_project_pipeline_cfg.get("_loop_model_routing", {}), dict) else {}
    _metadata_loop_model_routing = metadata.get("loop_model_routing", {}) if isinstance(metadata.get("loop_model_routing", {}), dict) else {}
    loop_model_routing = {
        **_global_loop_model_routing,
        **_project_loop_model_routing,
        **_metadata_loop_model_routing,
    }
    # Roadmap #8 strategic routing policy (task_type x phase x complexity -> tier).
    # POST /api/model-policy {"enabled": false} is the rollback lever: it
    # collapses every resolve_policy() call to the legacy-fallback /
    # DEFAULT_POLICY_TABLE path (identical to pre-graduation behavior) by
    # emitting an empty model_policy config here, without touching model_routing.py.
    task_complexity = str(metadata.get("complexity") or "normal")
    _model_policy_enabled = bool(_config.get("model_policy_enabled", True))
    model_policy_cfg = (
        _config.get("model_policy", {})
        if _model_policy_enabled and isinstance(_config.get("model_policy", {}), dict)
        else {}
    )
    project_quota_caps_cfg = (
        _config.get("project_quota_caps", {})
        if _model_policy_enabled and isinstance(_config.get("project_quota_caps", {}), dict)
        else {}
    )
    # Variant F: if metadata marks flat (empty list explicitly set), skip pipeline
    _meta_pipeline_is_set = "pipeline" in metadata
    _effective_llm_provider = LLM_PROVIDER  # may be overridden for variant F
    if adaptive_flat_enabled:
        pipeline = []
        _cfg_fast = (
            loop_model_routing.get("fast_provider", "")
            or _config.get("fast_provider", "")
            or _config.get("loop_model_routing", {}).get("fast_provider", "")
        )
        _cfg_strong = (
            loop_model_routing.get("strong_provider", "")
            or _config.get("strong_provider", "")
            or _config.get("loop_model_routing", {}).get("strong_provider", "")
        )
        loop_model_routing = {
            **loop_model_routing,
            "enabled": True,
            **( {"fast_provider": _cfg_fast} if _cfg_fast else {} ),
            **( {"strong_provider": _cfg_strong} if _cfg_strong else {} ),
        }
        _flat_provider = metadata.get("flat_provider", "") or \
            _project_pipeline_cfg.get("_flat_provider", "") or \
            _project_experiment_cfg.get("flat_provider", "")
        if _flat_provider:
            _effective_llm_provider = _flat_provider
    elif _meta_pipeline_is_set and isinstance(_pipeline_from_metadata, list) and len(_pipeline_from_metadata) == 0:
        pipeline = []  # variant F -- flat loop
        # Override provider if flat_provider specified in task metadata
        _flat_provider = metadata.get("flat_provider", "") or \
            _project_pipeline_cfg.get("_flat_provider", "")
        if _flat_provider:
            _effective_llm_provider = _flat_provider
    else:
        # Default pipelines by task type -- based on pipeline probe research (batches 1-9,
        # docs/pipeline-probe-findings-2026-07.md). Key findings:
        # - feature: diagnose→work beats scout→work (4m vs 12m, no hallucination risk)
        # - bug: work-only is fastest for well-described bugs; diagnose adds latency
        # - refactor: diagnose→work predicted to win (same structure as features)
        # - polish: work-only sufficient (narrow scope, codebase context not critical)
        # - art_pass: diagnose→work wins (v3c probe: 8.5 vs 4 screenshots/run, more consistent loop usage, 9-call overhead)
        # - plan→scout→work (D-shape) hallucinated 2/2 on features -- explicitly avoided
        _DEFAULT_PIPELINES: dict = {
            # feature: diagnose→work wins (v2 probe 4/4, 58 avg calls vs 73 for full pipeline);
            # v1 hallucination test was 2 runs -- too small; v2 with 4 runs shows diagnose alone is sufficient
            "feature":  ["diagnose", "work", "validate"],
            # bug: diagnose→work is fastest safe shape for well-described bugs (109s vs 196s scout→work); plan only needed for ambiguous bugs
            "bug":      ["diagnose", "work", "validate"],
            "polish":   ["work", "validate"],
            # art_pass: diagnose primes visual verification -- more screenshots, more consistent (v3c probe 2026-08-04)
            "art_pass": ["diagnose", "work", "validate"],
            # refactor: plan→scout→work wins (v1 probe 2026-08-04: 2/2 vs 1/2 for plan→diagnose→work;
            # scout earns its place for large structural transforms where full shape matters)
            "refactor": ["plan", "scout", "work", "validate"],
        }
        pipeline = (_pipeline_from_metadata
                    or _project_pipeline_override
                    or _pipelines_cfg.get(task_type)
                    or _DEFAULT_PIPELINES.get(task_type, []))
        if pipeline == "random":
            # Project-level random pipelines are materialized onto task metadata
            # at creation time. If an old task reaches runtime without that stamp,
            # do not pass the sentinel string into agent_runtime.
            pipeline = []
    # Record the resolved pipeline in task metadata so it's queryable after the fact
    if pipeline and not metadata.get("pipeline_variant"):
        try:
            from swarm import db as _db
            _db.task_update(task_id, {"metadata": {**metadata, "pipeline_variant": pipeline}})
        except Exception:
            pass
    qa_system, qa_user = _load_prompt("qa", **_common, qa_cycle=qa_cycle, qa_max_cycles=qa_max_cycles)
    harness_available = ((project_path / "autoload" / "test_harness.gd").exists()
                         or (project_path / "Plugins" / "SwarmQA").is_dir())
    hybrid_qa_system, hybrid_qa_user = _load_prompt(
        "hybrid_qa",
        **_common,
        qa_cycle=qa_cycle,
        qa_max_cycles=qa_max_cycles,
        harness_available=harness_available,
        harness_support=("available" if harness_available else "unavailable"),
    )
    project_plan_system, project_plan_user = _load_prompt(
        "project_plan", **_common, task_id=task_id,
        player_data=_build_player_data_block(project),
    )
    _asset_library = (", ".join(str(p) for p in (_config.get("asset_library_paths") or []))
                      or "(none configured -- use generate_image / generate_3d_asset)")
    art_pass_system, art_pass_user = _load_prompt(
        "unreal/art_pass" if is_unreal else "art_pass", **_common, asset_library=_asset_library,
    )
    playthrough_bot_system, playthrough_bot_user = _load_prompt(
        "playthrough_bot", **_common,
        playthrough_kit_path=str(Path(__file__).resolve().parent / "swarm" / "tools" / "playthrough_kit.py"),
    )
    research_system, research_user = _load_prompt("research", **_common)
    gardener_system, gardener_user = _load_prompt("gardener", **_common, task_id=task_id, swarm_data_dir=str(DATA_DIR))
    librarian_system, librarian_user = _load_prompt(
        "librarian", **_common, task_id=task_id, swarm_data_dir=str(DATA_DIR),
        librarian_max_prompt_tasks=_config.get("librarian_max_prompt_tasks", 3),
        librarian_autonomous_edits=_config.get("librarian_autonomous_edits", False),
    )
    auditor_system, auditor_user = _load_prompt(
        "auditor", **_common, task_id=task_id, swarm_data_dir=str(DATA_DIR),
        meta_auditor_max_tasks=_config.get("meta_auditor_max_tasks", 20),
        managed_projects_list=", ".join(_config.get("managed_projects", [])),
        managed_projects=", ".join(_config.get("managed_projects", [])),
        template_checksums="",   # populated at runtime by the auditor task description
        previous_report="",      # populated at runtime by the auditor task description
        swarm_knowledge="",      # populated at runtime by the auditor task description
    )
    cartographer_system, cartographer_user = _load_prompt(
        "cartographer", **_common, task_id=task_id, swarm_data_dir=str(DATA_DIR),
    )
    archaeologist_system, archaeologist_user = _load_prompt(
        "archaeologist", **_common, task_id=task_id, swarm_data_dir=str(DATA_DIR),
        stall_reason="",         # populated at runtime by the archaeologist task description
        recent_failures="",      # populated at runtime by the archaeologist task description
        git_log_summary="",      # populated at runtime by the archaeologist task description
    )
    # Pre-populate pending/failed bug tasks at spawn time with git evidence
    # so the pruner only needs to make judgment calls -- no investigation required.
    try:
        import sqlite3 as _sqlite3
        import subprocess as _subprocess
        _db_path = DATA_DIR / "swarm.db"
        _pconn = _sqlite3.connect(str(_db_path))
        _pconn.row_factory = _sqlite3.Row
        _prows = _pconn.execute(
            "SELECT id, project, status, substr(description,1,400) as desc, metadata FROM tasks "
            "WHERE type='bug' AND status IN ('pending','failed') ORDER BY project, created_at"
        ).fetchall()
        _pconn.close()

        def _pruner_git_evidence(proj: str, desc: str) -> str:
            """Fetch git log + VALIDATION_STATE.md for a bug task at spawn time."""
            proj_path = WORKSPACE / proj
            evidence_parts = []
            # Git log (last 30 commits, oneline)
            try:
                _gl = _subprocess.run(
                    ["git", "-C", str(proj_path), "log", "--oneline", "-30"],
                    capture_output=True, text=True, timeout=10
                )
                if _gl.stdout.strip():
                    evidence_parts.append(f"Recent commits:\n{_gl.stdout.strip()}")
            except Exception:
                evidence_parts.append("(git log unavailable)")
            # VALIDATION_STATE.md
            _vs_path = proj_path / "VALIDATION_STATE.md"
            try:
                if _vs_path.exists():
                    _vs = _vs_path.read_text(encoding="utf-8", errors="replace")[-800:]
                    evidence_parts.append(f"VALIDATION_STATE.md (tail):\n{_vs.strip()}")
            except Exception:
                pass
            return "\n".join(evidence_parts) if evidence_parts else "(no evidence available)"

        _task_blocks = []
        for r in _prows:
            _evidence = _pruner_git_evidence(r["project"], r["desc"])
            _block = (
                f"---\n"
                f"TASK: {r['id']}\n"
                f"PROJECT: {r['project']}\n"
                f"STATUS: {r['status']}\n"
                f"DESCRIPTION: {r['desc'][:400].replace(chr(10), ' ')}\n"
                f"EVIDENCE:\n{_evidence}\n"
            )
            _task_blocks.append(_block)
        _pending_bug_tasks = "\n".join(_task_blocks) if _task_blocks else "(no pending/failed bug tasks)"
    except Exception as _pe:
        _pending_bug_tasks = f"(query failed: {_pe})"
    pruner_system, pruner_user = _load_prompt(
        "pruner", **_common, task_id=task_id, swarm_data_dir=str(DATA_DIR),
        workspace=str(WORKSPACE),
        pending_bug_tasks=_pending_bug_tasks,
    )
    scheduler_system, scheduler_user = _load_prompt(
        "scheduler", **_common, task_id=task_id, swarm_data_dir=str(DATA_DIR),
        scheduler_allow_pause=_config.get("scheduler_allow_pause", True),
        scheduler_allow_agent_ceiling_adjust=_config.get(
            "scheduler_allow_agent_ceiling_adjust", True
        ),
        scheduler_off_peak_hours=_config.get("scheduler_off_peak_hours", [0, 6]),
    )

    # ---- Python prompts ----
    python_feature_system, python_feature_user = _load_prompt("python/feature", **_common)
    python_bug_system, python_bug_user = _load_prompt("python/bug", **_common)
    python_refactor_system, python_refactor_user = _load_prompt("python/refactor", **_common)
    python_plan_system, python_plan_user = _load_prompt(
        "python/plan", **_common, task_id=task_id,
    )
    typescript_feature_system, typescript_feature_user = _load_prompt(
        "typescript/feature", **_common
    )
    typescript_bug_system, typescript_bug_user = _load_prompt(
        "typescript/bug", **_common
    )
    typescript_refactor_system, typescript_refactor_user = _load_prompt(
        "typescript/refactor", **_common
    )
    unreal_feature_system, unreal_feature_user = _load_prompt("unreal/feature", **_common)
    unreal_bug_system, unreal_bug_user = _load_prompt("unreal/bug", **_common)
    unreal_refactor_system, unreal_refactor_user = _load_prompt("unreal/refactor", **_common)
    plan_system, plan_user = _load_prompt(
        "plan", **_common, task_id=task_id,
    )

    # ---- Manager prompt ----
    managed_projects_list = ", ".join(
        _config.get("managed_projects", [project])
    ) or project
    # ---- Harness QA prompts ----
    harness_qa_system, harness_qa_user = _load_prompt(
        "harness_qa",
        project_name=project,
        project_path=str(project_path),
        task_description=description,
        engine=_common["engine"],
    )
    # ---- Scenario QA prompts ----
    scenario_qa_system, scenario_qa_user = _load_prompt(
        "scenario_qa",
        **_common,
    )

    # ---- Plugin prompt + context injection ----
    # If a plugin is registered for this task_type:
    #   1. Use the plugin's prompt (overrides all built-in prompt vars below).
    #   2. Resolve plugin context providers and prepend to description.
    # This runs before the wrapper is generated so baked prompt vars are correct.
    try:
        from swarm.plugins import get_plugin, load_plugin_prompt, resolve_context as _plugin_ctx
        _plugin = get_plugin(task_type)
        if _plugin:
            _plugin_prompts = load_plugin_prompt(_plugin, Path(__file__).parent, **_common)
            if _plugin_prompts:
                # Store in dedicated rt vars so agent_runtime can use them
                _plugin_system, _plugin_user = _plugin_prompts
                print(f"[Swarm] Plugin '{_plugin.plugin_id}' prompt loaded for task_type='{task_type}'")
            else:
                _plugin_system, _plugin_user = "", ""
            _ctx_block = _plugin_ctx(_plugin, project_path)
            if _ctx_block:
                description = _ctx_block + "\n\n" + description
        else:
            _plugin_system, _plugin_user = "", ""
    except Exception as _plugin_exc:
        print(f"[Swarm] Plugin resolution error: {_plugin_exc}")
        _plugin_system, _plugin_user = "", ""

    # ---- Vision provider config (passed to QA agent for vision model dispatch) ----
    qa_config = {
        "vision_provider": _config.get("vision_provider", "minimax-mcp"),
        "vision_provider_fast": _config.get("vision_provider_fast", ""),
        "vision_providers": _config.get("vision_providers", {}),
    }

    # ---- Per-task-type thinking budget ----
    # If this task's type is listed in thinking_task_types, enable thinking for
    # the active provider (overrides the global thinking_budget setting).
    thinking_task_types: list = _config.get("thinking_task_types", [])
    thinking_task_budget: int = _config.get("thinking_task_budget", 10000)
    effective_llm_providers = {k: dict(v) for k, v in LLM_PROVIDERS.items()}
    if task_type in thinking_task_types and thinking_task_budget > 0:
        if LLM_PROVIDER in effective_llm_providers:
            effective_llm_providers[LLM_PROVIDER]["thinking_budget"] = thinking_task_budget

    # Override with Python prompts when appropriate
    if is_python:
        if task_type == "feature":
            feature_system, feature_user = python_feature_system, python_feature_user
        elif task_type == "bug":
            bug_system, bug_user = python_bug_system, python_bug_user
        elif task_type == "refactor":
            feature_system, feature_user = python_refactor_system, python_refactor_user
    elif is_unreal:
        if task_type in ("feature", "polish"):
            feature_system, feature_user = unreal_feature_system, unreal_feature_user
        elif task_type == "bug":
            bug_system, bug_user = unreal_bug_system, unreal_bug_user
        elif task_type == "refactor":
            feature_system, feature_user = unreal_refactor_system, unreal_refactor_user
    elif is_typescript:
        if task_type == "feature":
            feature_system, feature_user = typescript_feature_system, typescript_feature_user
        elif task_type == "bug":
            bug_system, bug_user = typescript_bug_system, typescript_bug_user
        elif task_type == "refactor":
            feature_system, feature_user = typescript_refactor_system, typescript_refactor_user

    # ---- Generate thin wrapper that imports agent_runtime ----
    swarm_controller_dir = str(Path(__file__).parent)
    # Compute the venv site-packages path relative to swarm_runner.py so agents
    # can always find installed packages even if the server was launched with a
    # system/Homebrew Python instead of the venv interpreter.
    _venv_site = str(Path(__file__).parent / ".venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages")
    # Also collect any site-packages from the server's own sys.path (covers the case
    # where the server IS running in a venv or has additional packages installed).
    _extra_paths = list(dict.fromkeys(
        [_venv_site] + [p for p in sys.path if "site-packages" in p or "dist-packages" in p]
    ))
    wrapper = f'#!/usr/bin/env python3\n"""\nAgent wrapper -- {project} ({task_type})\nTask ID: {task_id}\n"""\n'
    wrapper += f"""import sys
import os
from pathlib import Path

# Add swarm-controller to path so agent_runtime can be imported
sys.path.insert(0, {repr(swarm_controller_dir)})
# Inject site-packages so dependencies (pyyaml, httpx, etc.) are always available
# regardless of which Python interpreter runs this script.
for _p in {repr(_extra_paths)}:
    if _p not in sys.path:
        sys.path.insert(1, _p)

# swarm-controller-5dnz: never start a real agent (LLM loops + git commit/push)
# from inside a pytest temp directory. The test suite fakes subprocess.Popen,
# but this is the last line of defence if a wrapper is ever launched for real.
def _swarm_refuse_test_spawn():
    if os.environ.get("SWARM_ALLOW_TEST_SPAWN") == "1":
        return
    for _candidate in ({repr(str(DATA_DIR))}, os.path.abspath(__file__)):
        _parts = Path(_candidate).parts
        if "/pytest-of-" in _candidate or any(_seg.startswith("pytest-") for _seg in _parts):
            print(f"[Swarm] REFUSING TO START: data dir/script path looks like a pytest temp path "
                  f"({{_candidate}}). Set SWARM_ALLOW_TEST_SPAWN=1 to override.", flush=True)
            sys.exit(0)
_swarm_refuse_test_spawn()

import swarm.agent_runtime as rt

# Config
rt.WORKSPACE        = Path({repr(str(WORKSPACE))})
rt.DATA_DIR         = {repr(str(DATA_DIR))}
rt.PROJECT          = {repr(project)}
rt.PROJECT_PATH_OVERRIDE = {repr(str(project_path) if worktree_path_str else "")}
rt.WORKTREE_BRANCH      = {repr(worktree_branch_str)}
rt.TASK_TYPE        = {repr(task_type)}
rt.TASK_DESC        = {repr(description)}
rt.TASK_OBJECTIVE   = {repr(task_objective)}
rt.TASK_ID          = {repr(task_id)}
rt.TASK_PRIORITY    = {repr(task.get("priority", 50))}
rt.TASK_METADATA    = {repr(metadata)}
rt.API_PORT         = {API_PORT}
rt.MAX_TOOL_LOOPS   = {500 if task_type == "playthrough_bot" else 200}
rt.MAX_LINES        = {MAX_LINES}
rt.IGNORE_DIRS      = {repr(IGNORE_DIRS)}
rt.IGNORE_EXTENSIONS = {repr(IGNORE_EXTENSIONS)}
rt.MCP_SERVERS      = {json.dumps(MCP_SERVERS)}
rt.GODOT_PATH       = {repr(_godot_bin if godot_binary_available(_godot_bin) else "")}
rt.LLM_PROVIDER     = {repr(_effective_llm_provider)}
rt.LLM_PROVIDERS    = {json.dumps(effective_llm_providers)}
rt.READONLY         = {repr(bool(metadata.get("readonly", False)))}
rt.MANAGED_PROJECTS = {json.dumps(_config.get("managed_projects", []))}
if rt.GODOT_PATH:
    os.environ.setdefault("GODOT_PATH", rt.GODOT_PATH)

# Prompts
rt.FEATURE_SYSTEM        = {repr(feature_system)}
rt.FEATURE_USER          = {repr(feature_user)}
rt.BUG_SYSTEM            = {repr(bug_system)}
rt.BUG_USER              = {repr(bug_user)}
rt.POLISH_SYSTEM         = {repr(polish_system)}
rt.POLISH_USER           = {repr(polish_user)}
rt.PYTHON_FEATURE_SYSTEM = {repr(python_feature_system)}
rt.PYTHON_FEATURE_USER   = {repr(python_feature_user)}
rt.PYTHON_BUG_SYSTEM        = {repr(python_bug_system)}
rt.PYTHON_BUG_USER          = {repr(python_bug_user)}
rt.PYTHON_REFACTOR_SYSTEM   = {repr(python_refactor_system)}
rt.PYTHON_REFACTOR_USER     = {repr(python_refactor_user)}
rt.PYTHON_PLAN_SYSTEM       = {repr(python_plan_system)}
rt.PYTHON_PLAN_USER         = {repr(python_plan_user)}
rt.PLAN_SYSTEM              = {repr(plan_system)}
rt.PLAN_USER                = {repr(plan_user)}
rt.MANAGER_SYSTEM           = ""
rt.MANAGER_USER             = ""
rt.PROJECT_CREATE_SYSTEM    = ""
rt.PROJECT_CREATE_USER      = ""
rt.QA_SYSTEM                = {repr(qa_system)}
rt.QA_USER                  = {repr(qa_user)}
rt.HYBRID_QA_SYSTEM         = {repr(hybrid_qa_system)}
rt.HYBRID_QA_USER           = {repr(hybrid_qa_user)}
rt.QA_CONFIG                = {repr(qa_config)}
rt.QA_CYCLE                 = {repr(qa_cycle)}
rt.QA_MAX_CYCLES            = {repr(qa_max_cycles)}
rt.META_INVESTIGATION_ENABLED  = {repr(meta_investigation_enabled)}
rt.META_INVESTIGATION_PROVIDER = {repr(meta_investigation_provider)}
rt.SCOUT_PROVIDER       = {repr(scout_provider)}
rt.SCOUT_LOOPS          = {json.dumps(scout_loops)}
rt.COMPACTION_PROVIDER  = {repr(compaction_provider)}
rt.PLAN_PROVIDER        = {repr(plan_provider)}
rt.WORK_PROVIDER        = {repr(work_provider)}
rt.SYNTHESIZE_PROVIDER  = {repr(synthesize_provider)}
rt.PHASE_LOOP_LIMITS    = {json.dumps(phase_loop_limits)}
rt.PIPELINE             = {json.dumps(pipeline)}
rt.ADAPTIVE_FLAT        = {repr(adaptive_flat_enabled)}
rt.LOOP_MODEL_ROUTING   = {repr(loop_model_routing)}
rt.TASK_COMPLEXITY      = {repr(task_complexity)}
rt.MODEL_POLICY         = {repr(model_policy_cfg)}
rt.PROJECT_QUOTA_CAPS   = {repr(project_quota_caps_cfg)}
rt.AUDIT_SYSTEM             = {repr(audit_system)}
rt.AUDIT_USER               = {repr(audit_user)}
rt.AUDIT_LEARNINGS_SYSTEM   = {repr(audit_learnings_system)}
rt.AUDIT_LEARNINGS_USER     = {repr(audit_learnings_user)}
rt.TRIAGE_SYSTEM            = {repr(triage_system)}
rt.TRIAGE_USER              = {repr(triage_user)}
rt.PROJECT_PLAN_SYSTEM      = {repr(project_plan_system)}
rt.PROJECT_PLAN_USER        = {repr(project_plan_user)}
rt.ART_PASS_SYSTEM          = {repr(art_pass_system)}
rt.ART_PASS_USER            = {repr(art_pass_user)}
rt.PLAYTHROUGH_BOT_SYSTEM   = {repr(playthrough_bot_system)}
rt.PLAYTHROUGH_BOT_USER     = {repr(playthrough_bot_user)}
rt.RESEARCH_SYSTEM          = {repr(research_system)}
rt.RESEARCH_USER            = {repr(research_user)}
rt.GARDENER_SYSTEM          = {repr(gardener_system)}
rt.GARDENER_USER            = {repr(gardener_user)}
rt.LIBRARIAN_SYSTEM         = {repr(librarian_system)}
rt.LIBRARIAN_USER           = {repr(librarian_user)}
rt.AUDITOR_SYSTEM           = {repr(auditor_system)}
rt.AUDITOR_USER             = {repr(auditor_user)}
rt.CARTOGRAPHER_SYSTEM      = {repr(cartographer_system)}
rt.CARTOGRAPHER_USER        = {repr(cartographer_user)}
rt.ARCHAEOLOGIST_SYSTEM     = {repr(archaeologist_system)}
rt.ARCHAEOLOGIST_USER       = {repr(archaeologist_user)}
rt.PRUNER_SYSTEM            = {repr(pruner_system)}
rt.PRUNER_USER              = {repr(pruner_user)}
rt.SCHEDULER_SYSTEM         = {repr(scheduler_system)}
rt.SCHEDULER_USER           = {repr(scheduler_user)}
rt.HARNESS_QA_SYSTEM        = {repr(harness_qa_system)}
rt.HARNESS_QA_USER          = {repr(harness_qa_user)}
rt.SCENARIO_QA_SYSTEM       = {repr(scenario_qa_system)}
rt.SCENARIO_QA_USER         = {repr(scenario_qa_user)}
rt.PLUGIN_SYSTEM            = {repr(_plugin_system)}
rt.PLUGIN_USER              = {repr(_plugin_user)}

if __name__ == "__main__":
    exit_code = rt.main()
    try:
        Path(__file__).with_suffix(".exit").write_text(str(exit_code))
    except Exception:
        pass
    sys.exit(exit_code)
"""
    return wrapper


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "api":
        port = int(sys.argv[2]) if len(sys.argv) > 2 else 5001
        from swarm.api import run_app
        run_app(port=port)
    else:
        print("Usage: python swarm_runner.py api [port]")
        sys.exit(1)
