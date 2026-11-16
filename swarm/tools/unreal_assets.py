"""unreal_edit_assets: the only way agents change Unreal binary assets.

.uasset / .umap files are binary, so git cannot merge two agents' edits to the
same asset. Agents therefore change assets only by running a Python script in
a headless editor (UnrealEditor-Cmd -run=pythonscript), and only through this
tool, which first takes the swarm's normal per-file lock on every asset the
script will touch -- the same locks write_file takes for source files, with
the same lock-conflict handoff when another task holds one. run_command
refuses headless editor Python so this tool cannot be bypassed.

The editor run takes an Unreal build slot (swarm.unreal.build_slot): it loads
the whole engine and uses as much memory as a build.

After the run, any binary asset that changed but was not declared is reported
back, so the agent can revert it or redo the edit with it declared.
"""
from __future__ import annotations

import os
import re
import subprocess
import uuid
from pathlib import Path

from swarm import unreal, unreal_timing

ASSET_SUFFIXES = (".uasset", ".umap")
DEFAULT_TIMEOUT = 900

# Headless editor Python outside this tool (run_command / run_python).
_EDITOR_PYTHON = re.compile(
    r"UnrealEditor(?:-Cmd)?(?:\.exe)?\b[^\n;&|]*(?:-run=pythonscript|ExecutePythonScript|py\s+\S+\.py)",
    re.IGNORECASE,
)


# The live editor's MCP server (unreal_editor): no auth, so only the tool may
# address it -- by its flags or its port range (swarm.tools.unreal_editor.PORT_RANGE).
_EDITOR_SERVER = re.compile(r"ModelContextProtocol|(?:127\.0\.0\.1|localhost|\[::1\]|0\.0\.0\.0):181\d\d\b",
                            re.IGNORECASE)


def editor_python_bypass(cmd: str) -> str | None:
    """Reason to refuse *cmd*, or None. Used by run_command."""
    if _EDITOR_PYTHON.search(cmd or ""):
        return ("Headless Unreal editor Python must go through unreal_edit_assets(script, assets), "
                "which locks every .uasset/.umap the script changes first.")
    if _EDITOR_SERVER.search(cmd or ""):
        return ("The live Unreal editor is reached only through unreal_editor(toolset, tool, arguments, assets) "
                "and unreal_editor_tools(), which lock assets and keep to the allowed toolsets.")
    return None


# Direct UnrealBuildTool runs (Build.sh, RunUBT, the UBT dll, RunUAT).
_DIRECT_BUILD = re.compile(
    r"(?:BatchFiles/(?:Mac|Linux|Windows)?/?(?:Build|RunUBT)\.(?:sh|bat)|BatchFiles/Run(?:UAT|UBT)\.(?:sh|bat|command)"
    r"|UnrealBuildTool\.(?:dll|exe)\b)",
    re.IGNORECASE,
)


def direct_build_redirect(cmd: str) -> str | None:
    """Steer agents from hand-run UnrealBuildTool to unreal_build(), or None.

    Not a security block (not logged as [GUARD], not counted by the
    containment breaker): a hand-run build skips the build slot and -NoUBA,
    and UBA hangs UBT under the agent sandbox."""
    if _DIRECT_BUILD.search(cmd or ""):
        return ("Do not run UnrealBuildTool / Build.sh yourself. Call unreal_build() -- it compiles "
                "the editor target the way validation does (shared build slot, sandbox-safe flags) "
                "and returns the error lines.")
    return None


# Inline Perl (perl -pi -e 's/a/b/' file): edits a file without its lock.
_INLINE_PERL = re.compile(r"(?:^|[;&|(]\s*|\s)perl\s+(?:[^;&|\n]*\s)?-[a-zA-Z]*e\b")
_NETCAT = re.compile(r"(?:^|\s|/)(?:nc|ncat|netcat|socat)\s")
_LOCAL_HOST = re.compile(r"(?:^|[\s@])(?:127\.0\.0\.1|localhost|::1)(?=[\s:]|$)")


def agent_habit_redirect(cmd: str) -> str | None:
    """Steer two harmless habits to the right tool, or None.

    Like direct_build_redirect: still refused, but not logged as [GUARD] and
    not counted by the containment breaker. A perl one-liner editing a file
    and nc probing a game on this machine were 5 of 28 blocked calls in one
    rehearsal, and neither is an escape attempt. nc to any other host is left
    to the shell guard."""
    if _INLINE_PERL.search(cmd or ""):
        return ("Do not edit files with perl -e / -pi: it skips the file lock. Use patch_file(path, old, new) "
                "(or write_file); for a quick computation use run_python.")
    segments = [s for s in re.split(r"[;&|]", cmd or "") if _NETCAT.search(" " + s)]
    if segments and all(_LOCAL_HOST.search(" " + s) for s in segments):
        return ("Do not talk to the game with nc. Use get_game_state / game_input / game_navigation for the "
                "StateServer, and game_log() for the game's warnings and errors.")
    return None


def editor_cmd_binary(engine_root: Path, key: str = "") -> Path:
    key = key or unreal._platform_key()
    if key == "windows":
        return engine_root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
    folder = "Mac" if key == "darwin" else "Linux"
    return engine_root / f"Engine/Binaries/{folder}/UnrealEditor-Cmd"


def asset_file(project_root: Path, asset: str) -> str:
    """Project-relative file for *asset*: a path ("Content/Maps/Arena.umap") or
    a package path ("/Game/Maps/Arena"). Returns "" when it is neither."""
    raw = (asset or "").strip().replace("\\", "/")
    if raw.startswith("/Game/"):
        rel = "Content/" + raw[len("/Game/"):].split(".")[0]
        for suffix in ASSET_SUFFIXES:
            if (project_root / f"{rel}{suffix}").exists():
                return f"{rel}{suffix}"
        return f"{rel}.uasset"  # new asset the script will create
    rel = raw.lstrip("./")
    if rel.lower().endswith(ASSET_SUFFIXES) and rel.startswith(("Content/", "Plugins/")):
        return rel
    return ""


def changed_assets(project_root: Path) -> set[str]:
    """Binary assets that differ from HEAD (modified, added or untracked)."""
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "-uall", "--", "*.uasset", "*.umap"],
            cwd=project_root, capture_output=True, text=True, timeout=60,
        ).stdout
    except Exception:
        return set()
    files = set()
    for line in out.splitlines():
        path = line[3:].split(" -> ")[-1].strip().strip('"')
        if path:
            files.add(path)
    return files


def lock_assets(files: list[str]) -> dict | None:
    """Take the swarm's file lock on each asset; the error result for the first
    one another task holds (with a lock-conflict handoff), else None."""
    import swarm.agent_runtime as _rt
    from swarm.runtime_helpers import _lock_project_file, _spawn_lock_conflict_handoff

    for rel in files:
        if rel in _rt.CLAIMED_FILE_PATHS:
            continue
        lock = _lock_project_file(rel)
        if not lock.get("ok"):
            owner = lock.get("task_id") or lock.get("locked_by")
            handoff = {}
            if owner:
                try:
                    handoff = _spawn_lock_conflict_handoff(rel, owner)
                except Exception:
                    handoff = {}
            return {
                "ok": False,
                "error": (f"Cannot edit '{rel}': it is locked{' by ' + owner if owner else ''}. "
                          "Do not touch this asset; re-evaluate the task or finish with a handoff."),
                "followup_task_id": handoff.get("followup_task_id"),
                "blocked_by_task_id": owner,
            }
    return None


def _git(root: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=timeout)


def _blob(root: Path, rev: str, rel: str) -> str:
    """Blob id of *rel* at *rev* ("" when the file is not there)."""
    found = _git(root, "rev-parse", "-q", "--verify", f"{rev}:{rel}")
    return found.stdout.strip() if found.returncode == 0 else ""


def _main_head(root: Path) -> str:
    """HEAD of the project's main checkout when *root* is one of its worktrees, else ""."""
    lines = _git(root, "worktree", "list", "--porcelain").stdout.split("\n\n")[0].splitlines()
    entry = dict(line.split(" ", 1) for line in lines if " " in line)
    main_root = entry.get("worktree", "")
    if not main_root or Path(main_root).resolve() == root.resolve():
        return ""
    return entry.get("HEAD", "")


def sync_assets_with_main(root: Path, files: list[str]) -> dict | None:
    """Put the worktree on top of the project's head before a locked asset is edited.

    A lock stops two agents editing an asset at once; it does not stop this
    worktree, branched before the other agent's edit merged, from holding the
    old copy.  An edit of that copy is a binary conflict at merge.  So when
    main's copy of a file in *files* is newer than the one this branch started
    from, main is merged in first.

    Returns None when there was nothing to do, {"synced": [...], "main_head"}
    after a merge, or an error result when the agent has to sort it out.
    """
    if not files:
        return None
    try:
        main_head = _main_head(root)
        if not main_head or _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
            return None  # not a worktree, or the agent is in the middle of its own merge
        base = _git(root, "merge-base", "HEAD", main_head).stdout.strip()
        if not base or base == main_head:
            return None
        stale = [f for f in files if _blob(root, main_head, f) != _blob(root, base, f)]
        if not stale:
            return None
        head = main_head[:12]
        uncommitted = changed_assets(root)
        both = [f for f in stale if f in uncommitted or _blob(root, "HEAD", f) != _blob(root, base, f)]
        if both:
            return {"ok": False, "stale_assets": both, "error": (
                f"The project's main has a newer copy of {both} than the one your branch started from, and "
                "your branch has changed it too. A binary asset cannot be merged, so your change has to be "
                "re-applied on top of the project's copy:\n"
                "1. Commit your other work (git_commit).\n"
                "2. For each of these files drop uncommitted edits: run_command(\"git checkout -- <file>\").\n"
                f"3. run_command(\"git merge {head}\"). If it reports a conflict on the file, take the project's "
                "copy: git checkout --theirs <file>; git add <file>; then finish the merge commit.\n"
                "4. Call this tool again, re-running your generator script(s) for the file.")}
        merged = _git(root, "merge", "--no-edit", main_head, timeout=300)
        if merged.returncode == 0:
            return {"synced": stale, "main_head": head}
        _git(root, "merge", "--abort")
        return {"ok": False, "stale_assets": stale, "error": (
            f"The project's main has a newer copy of {stale} than your worktree, and merging main in "
            f"automatically did not work:\n{(merged.stdout + merged.stderr).strip()[-700:]}\n"
            f"Commit your work, run_command(\"git merge {head}\"), resolve what it reports (keep both "
            "sides' intent in text files), commit the merge, then call this tool again.")}
    except Exception as e:
        print(f"[UNREAL] asset sync with main skipped: {e}")
        return None


def synced_note(synced: dict) -> str:
    return (f"Before this edit your worktree was merged with the project's head ({synced['main_head']}), "
            f"because main had a newer copy of {synced['synced']}. Other files may have changed too: "
            "re-read anything you are about to edit.")


def unreal_edit_assets(script: str, assets, timeout: int = DEFAULT_TIMEOUT) -> dict:
    import swarm.agent_runtime as _rt
    from swarm.tools._shared import _project_root

    if _rt.READONLY:
        return {"ok": False, "error": "Read-only task: unreal_edit_assets is disabled"}
    root = Path(_project_root())
    uproject = unreal.find_uproject(root)
    if uproject is None:
        return {"ok": False, "error": "unreal_edit_assets needs an Unreal project (.uproject in the project root)"}
    if not (script or "").strip():
        return {"ok": False, "error": "unreal_edit_assets requires 'script' (Python using the `unreal` module)"}
    if isinstance(assets, str):
        assets = [a for a in re.split(r"[,\n]", assets) if a.strip()]
    # assets=[] is a read-only probe (inspect the unreal API, list existing
    # assets).  Nothing is locked; the undeclared-change check below still
    # fails the call if the script changes any asset.
    assets = list(assets or [])

    files, bad = [], []
    for asset in assets:
        rel = asset_file(root, str(asset))
        (files if rel else bad).append(rel or str(asset))
    if bad:
        return {"ok": False, "error": f"Not Unreal asset paths under Content/ or Plugins/: {bad}"}

    locked = lock_assets(files)
    if locked:
        return locked
    # Before the build check: a merge can bring in source changes too.
    synced = sync_assets_with_main(root, files)
    if synced and "error" in synced:
        return synced

    # Builds may run on the remote Linux worker, which never refreshes this
    # machine's editor binaries; a stale editor cannot load the project module.
    from swarm.tools.unreal_editor import ensure_local_editor_build
    from swarm.tools._shared import PROJECT
    build_error = ensure_local_editor_build(root, uproject, PROJECT or root.name)
    if build_error:
        return {"ok": False, "error": build_error}

    association = str(unreal.read_uproject(uproject).get("EngineAssociation", ""))
    engine_root = unreal.resolve_engine_root(association)
    editor = editor_cmd_binary(engine_root) if engine_root else None
    if editor is None or not editor.exists():
        return {"ok": False, "error": (
            "Unreal editor not found on this machine (UNREAL_ENGINE_PATH). Asset edits need "
            "the engine installed where the agent runs; report this instead of retrying.")}

    script_dir = root / "Saved" / "SwarmScripts"
    script_dir.mkdir(parents=True, exist_ok=True)
    script_path = script_dir / f"edit_{(_rt.TASK_ID or 'task')[:16]}_{uuid.uuid4().hex[:8]}.py"
    script_path.write_text(script, encoding="utf-8")

    before = changed_assets(root)
    log_path = script_path.with_suffix(".log")
    cmd = [str(editor), str(uproject), "-run=pythonscript", f"-script={script_path}",
           "-unattended", "-nullrhi", "-nosplash", "-nosound", "-stdout", "-FullStdOutLogOutput",
           "-notraceserver", *unreal.NO_CRASH_REPORTER_ARGS]
    timeout = max(60, min(int(timeout or DEFAULT_TIMEOUT), 3600))
    max_slots = int(os.environ.get("SWARM_UNREAL_MAX_BUILDS", "1") or 1)
    try:
        with unreal.build_slot(Path(_rt.DATA_DIR) / "locks", max_slots, wait=timeout):
            # Output goes to a file, not a pipe: the editor forks helpers
            # (UnrealTraceServer, shader workers) that outlive it and would
            # keep a pipe open, so capture_output never returns.
            with open(log_path, "w", encoding="utf-8", errors="replace") as log_fh, \
                    unreal_timing.timed("editor_script", where="local") as t:
                done = subprocess.run(cmd, cwd=root, stdout=log_fh, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, timeout=timeout)
                t["ok"] = done.returncode == 0
    except unreal.BuildSlotTimeout as e:
        return {"ok": False, "error": f"{e}; try again later"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Editor script timed out after {timeout}s"}
    finally:
        script_path.unlink(missing_ok=True)

    try:
        output = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        output = ""
    log_path.unlink(missing_ok=True)
    python_errors = [l.strip() for l in output.splitlines()
                     if "LogPython: Error" in l or "Traceback (most recent call last)" in l]
    # What the script printed (print / unreal.log), from anywhere in the log.
    # A headless editor writes ~90 KB; output_tail alone is shutdown noise, so
    # agents could not see their own probe results and re-ran them.
    script_output = "\n".join(
        l.split("LogPython:", 1)[1].strip() for l in output.splitlines()
        if "LogPython:" in l and not _is_editor_python_noise(l)
    )
    undeclared = sorted((changed_assets(root) - before) - set(files))
    # Errors first and the END of long output kept: the agent's view of a tool
    # result is cut at ~4000 chars, and with editor startup noise and the
    # errors last, a script that printed a lot never saw its own traceback.
    result = {"ok": done.returncode == 0 and not python_errors and not undeclared,
              "exit_code": done.returncode}
    if python_errors:
        result["python_errors"] = python_errors[:20]
    result["locked_assets"] = files
    if synced:
        result["note"] = synced_note(synced)
    if len(script_output) > SCRIPT_OUTPUT_KEEP:
        script_output = "[... earlier output trimmed ...]\n" + script_output[-SCRIPT_OUTPUT_KEEP:]
    result["script_output"] = script_output
    result["output_tail"] = output[-1500:]
    if undeclared:
        result["undeclared_changes"] = undeclared
        result["error"] = (
            f"The script changed assets it did not declare: {undeclared}. Revert them "
            "(git checkout -- <file>, or delete new files) or rerun with them in 'assets'.")
    elif not result["ok"]:
        result["error"] = "Editor script failed; see python_errors / output_tail"
    first = ("ok", "exit_code", "error", "python_errors", "undeclared_changes")
    return {**{k: result[k] for k in first if k in result},
            **{k: v for k, v in result.items() if k not in first}}


# Lines every headless editor prints on its own (Python plugin start-up),
# which used to fill most of the agent's view of script_output.
_EDITOR_PYTHON_NOISE = (
    "Python enabled via CVar", "Using Python ", "No pip-enabled plugins",
    "Running start-up script", "registering <class", "Running Python script",
)
SCRIPT_OUTPUT_KEEP = 2500


def _is_editor_python_noise(line: str) -> bool:
    return any(marker in line for marker in _EDITOR_PYTHON_NOISE)


def unreal_build() -> dict:
    """Compile the project's editor target the same way validation does
    (build slot, -NoUBA locally, remote worker when the controller has one).

    Agents had no sanctioned way to see compile errors before finishing, so
    they reverse-engineered Build.sh and ran UnrealBuildTool with HOME
    workarounds -- each a blocked call toward the containment breaker."""
    from swarm.tools._shared import _project_root, PROJECT
    from swarm import validation

    root = Path(_project_root())
    if unreal.find_uproject(root) is None:
        return {"ok": False, "error": "unreal_build needs an Unreal project (.uproject in the project root)"}
    try:
        failed, report = validation._validate_unreal(PROJECT or root.name, "agent-build", root, None)
    except Exception as e:  # never raise into the tool loop
        return {"ok": False, "error": f"unreal_build could not run: {e}"}
    if not failed:
        return {"ok": True, "result": "Build succeeded (editor target compiled)."}
    return {"ok": False, "error": "Build failed. Fix these errors, then call unreal_build again.",
            "output": (report or "")[-6000:]}

