"""unreal_editor: a live Unreal editor per agent, driven through Unreal MCP.

UE 5.8's Experimental ModelContextProtocol plugin runs an MCP server inside
the editor; the AllToolsets plugin exposes ~55 toolsets (scene, actors,
objects, assets, Blueprints, UMG, automation tests...). One call takes
10-100 ms against a running editor, where unreal_edit_assets starts a fresh
editor per script (~1.5 min).

The editor is a child of the agent process, so it inherits the agent's
sandbox: it can only write inside the agent's own worktree. Its server has no
authentication; run_command refuses commands that address it, so agents reach
it only through this tool, which:
  - starts it on first use (local editor build first if the binaries are
    stale -- remote Linux builds never refresh them), on a free port, holding
    one of SWARM_UNREAL_MAX_EDITORS machine-wide editor slots for its life;
  - allows only the toolsets in _BLOCKED_TOOLSETS' complement (no console,
    plugins, config, skills or script orchestration);
  - treats every tool that is not a read as an edit: its assets must be
    declared and are locked like unreal_edit_assets, and a call that saves an
    undeclared .uasset/.umap fails with the list to revert;
  - records its pid so the controller kills it when the agent finishes;
  - stops it after IDLE_SECONDS without a call (no call in flight, no
    automation tests running) so its slot and ~3 GB follow actual use; the
    next call starts a fresh one and says that unsaved state was discarded.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

from swarm import unreal, unreal_timing

# Must match the localhost:181xx outbound rules in sandbox/agent.sb (seatbelt has no ranges).
PORT_RANGE = range(18100, 18116)
START_TIMEOUT = 300
CALL_TIMEOUT = 600
PIDS_DIRNAME = "unreal_editors"
ENABLE_PLUGINS = "ModelContextProtocol,AllToolsets"

# Toolsets that reach past the project: console variables / PIE / commands,
# plugin creation, ini edits, agent skills, and the script orchestrator (which
# can call any registered tool, including the blocked ones).
_BLOCKED_TOOLSETS = (
    "EditorToolset.EditorAppToolset",
    "PluginToolset.",
    "ConfigSettingsToolset.",
    "ToolsetRegistry.AgentSkillToolset",
    "editor_toolset.toolsets.programmatic.",
    "MCPClientToolset.",
)
# Tools that only read. Everything else may change an asset.
_READ_TOOL = re.compile(
    r"^(get|list|find|search|describe|inspect|query|is|can|has|trace|discover|load_level|run_?tests|stop_?tests|"
    r"GetTest|ListTests|RunTests|StopTests|DiscoverTests|Search|FindSimilar|Get|List|Find|Describe|Inspect|Query)",
)

IDLE_SECONDS = int(os.environ.get("SWARM_UNREAL_EDITOR_IDLE", "600") or 600)
IDLE_CHECK_SECONDS = 30.0

_session: dict = {}
# Survive an idle restart: assets this agent declared (and locked) stay its own.
_declared: set = set()
# Held for every call; the idle watcher only stops an editor it can take it from.
_call_lock = threading.Lock()
_idle_stopped = {"at": 0.0}


def _data_dir() -> Path:
    import swarm.agent_runtime as _rt
    return Path(_rt.DATA_DIR)


def _ext(key: str) -> tuple[str, str]:
    if key == "darwin":
        return "Mac", ".dylib"
    if key == "windows":
        return "Win64", ".dll"
    return "Linux", ".so"


def stale_editor_binaries(root: Path, uproject: Path, key: str = "") -> list[str]:
    """Project editor modules whose local binary is missing or older than the source."""
    folder, suffix = _ext(key or unreal._platform_key())
    sources = [p for d in (root / "Source", root / "Plugins") if d.exists()
               for p in d.rglob("*") if p.suffix in (".h", ".cpp", ".cs") and "Intermediate" not in p.parts]
    newest = max((p.stat().st_mtime for p in sources), default=0.0)
    modules = [(root, m["Name"]) for m in unreal.read_uproject(uproject).get("Modules", [])]
    for plugin in (root / "Plugins").glob("*/*.uplugin") if (root / "Plugins").exists() else []:
        try:
            data = json.loads(plugin.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        modules += [(plugin.parent, m["Name"]) for m in data.get("Modules", [])]
    stale = []
    for base, name in modules:
        if key == "windows" or (key == "" and unreal._platform_key() == "windows"):
            binary = base / "Binaries" / folder / f"UnrealEditor-{name}{suffix}"
        else:
            binary = base / "Binaries" / folder / f"libUnrealEditor-{name}{suffix}"
        if not binary.exists() or binary.stat().st_mtime < newest:
            stale.append(name)
    return stale


def ensure_local_editor_build(root: Path, uproject: Path, project: str) -> Optional[str]:
    """Build the editor target on THIS machine if its binaries are stale.

    Returns an error string, or None when the binaries are usable. Builds may
    go to the remote Linux worker, which never refreshes this machine's editor
    binaries, so a local editor would refuse to load the project module."""
    if not unreal.has_cpp_source(root):
        return None
    stale = stale_editor_binaries(root, uproject)
    if not stale:
        return None
    from swarm import validation
    result = validation._build_unreal_local(project, root, None, uproject, unreal_timeout())
    if isinstance(result, tuple):
        failed, output = result
        return f"Local editor build failed: {str(output)[-1500:]}" if failed or output else None
    if result.returncode != 0:
        errors = unreal.error_lines((result.stdout or "") + (result.stderr or ""))
        return "Local editor build failed:\n" + "\n".join(errors[:20])
    return None


def unreal_timeout() -> int:
    return int(os.environ.get("SWARM_UNREAL_BUILD_TIMEOUT", "1800") or 1800)


def _free_port() -> Optional[int]:
    for port in PORT_RANGE:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return None


def _editor_slot():
    """Hold one machine-wide editor slot until the agent exits (flock dies with us)."""
    import fcntl
    lock_dir = _data_dir() / "locks" / "editors"
    lock_dir.mkdir(parents=True, exist_ok=True)
    slots = max(1, int(os.environ.get("SWARM_UNREAL_MAX_EDITORS", "2") or 2))
    deadline = time.monotonic() + START_TIMEOUT
    while True:
        for i in range(slots):
            fh = open(lock_dir / f"unreal-editor-slot-{i}.lock", "a+")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fh
            except OSError:
                fh.close()
        if time.monotonic() >= deadline:
            return None
        time.sleep(2)


def _rpc(method: str, params: Optional[dict] = None, *, notify: bool = False,
         timeout: float = CALL_TIMEOUT) -> dict:
    body: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        body["params"] = params
    if not notify:
        _session["next_id"] = _session.get("next_id", 0) + 1
        body["id"] = _session["next_id"]
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if _session.get("sid"):
        headers["Mcp-Session-Id"] = _session["sid"]
    req = urllib.request.Request(f"http://127.0.0.1:{_session['port']}/mcp",
                                 json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        _session["sid"] = resp.headers.get("Mcp-Session-Id") or _session.get("sid")
        raw = resp.read().decode("utf-8", errors="replace")
    if notify or not raw.strip():
        return {}
    if raw.lstrip().startswith("{"):
        return json.loads(raw)
    data = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
    return json.loads(data[-1]) if data else {}


def _text(reply: dict) -> tuple[bool, str]:
    if "error" in reply:
        return False, json.dumps(reply["error"])[:4000]
    result = reply.get("result") or {}
    text = "\n".join(c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text")
    return not result.get("isError"), text


def _alive() -> bool:
    proc = _session.get("proc")
    return bool(proc) and proc.poll() is None


def _start(root: Path, uproject: Path, project: str) -> Optional[str]:
    """Start this agent's editor; returns an error string or None."""
    import swarm.agent_runtime as _rt
    if _alive():
        return None
    # An editor that died (crash, or the agent killed it) still holds its slot
    # through this process; waiting for a new one would wait on ourselves.
    if _session.get("proc"):
        stop()
    err = ensure_local_editor_build(root, uproject, project)
    if err:
        return err
    engine_root = unreal.resolve_engine_root(str(unreal.read_uproject(uproject).get("EngineAssociation", "")))
    # UnrealEditor-Cmd, not the UnrealEditor GUI app: under the agent sandbox the
    # GUI binary hangs at start-up (no window server), the console one serves MCP.
    from swarm.tools.unreal_assets import editor_cmd_binary
    editor = editor_cmd_binary(engine_root) if engine_root else None
    if editor is None or not editor.exists():
        return "Unreal editor not found on this machine (UNREAL_ENGINE_PATH); report this instead of retrying."
    slot = _editor_slot()
    if slot is None:
        return f"No Unreal editor slot free after {START_TIMEOUT}s; try again later or use unreal_edit_assets."
    port = _free_port()
    if port is None:
        slot.close()
        return "No free port for the editor's MCP server."
    log_path = root / "Saved" / "Logs" / "swarm_mcp_editor.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ue_log = root / "Saved" / "Logs" / "swarm_mcp_editor_ue.log"
    ue_log.unlink(missing_ok=True)
    cmd = [str(editor), str(uproject), f"-EnablePlugins={ENABLE_PLUGINS}", f"-abslog={ue_log}",
           "-ModelContextProtocolStartServer", f"-ModelContextProtocolPort={port}",
           "-nullrhi", "-unattended", "-nosplash", "-nosound", "-NoLoadingScreen",
           "-notraceserver", "-log", *unreal.NO_CRASH_REPORTER_ARGS]
    started = time.monotonic()
    log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(cmd, cwd=root, stdout=log_fh, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    _session.clear()
    _session.update(proc=proc, port=port, slot=slot, log=log_fh, root=str(root),
                    last_used=time.monotonic())
    pid_file = _data_dir() / PIDS_DIRNAME / f"{_rt.TASK_ID or 'task'}.json"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(json.dumps({"pid": proc.pid, "port": port, "agent_id": os.environ.get("SWARM_AGENT_ID", "")}))
    _session["pid_file"] = str(pid_file)
    atexit.register(stop)

    while time.monotonic() - started < START_TIMEOUT:
        if proc.poll() is not None:
            break
        # The MCP server listens ~15 s before the editor finishes loading, and
        # an HTTP request in that window deadlocks the editor before its first
        # frame (17/17 agent starts hung at the timeout). Ask nothing until
        # the editor's own log says start-up is complete.
        if not _startup_complete(ue_log):
            time.sleep(2)
            continue
        try:
            _rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "swarm", "version": "1"}}, timeout=10)
            _rpc("notifications/initialized", notify=True, timeout=10)
            unreal_timing.record("editor_start", time.monotonic() - started, where="local", port=port)
            _session["last_used"] = time.monotonic()
            threading.Thread(target=_idle_watch, args=(proc,), daemon=True,
                             name="unreal-editor-idle").start()
            return None
        except OSError:
            time.sleep(2)
    unreal_timing.record("editor_start", time.monotonic() - started, where="local", ok=False)
    tail = ""
    for path in (ue_log, log_path):
        try:
            tail = path.read_text(encoding="utf-8", errors="replace")[-1500:]
            break
        except OSError:
            continue
    stop()
    return f"The editor did not start its MCP server within {START_TIMEOUT}s. Log tail:\n{tail}"


def _tests_running() -> bool:
    try:
        reply = _rpc("tools/call", {"name": "call_tool", "arguments": {
            "toolset_name": "AutomationTestToolset.AutomationTestToolset",
            "tool_name": "GetTestStatus", "arguments": {}}}, timeout=15)
    except OSError:
        return False
    return "running" in _text(reply)[1].lower()


def _idle_watch(proc) -> None:
    """Stop *proc* once it has gone IDLE_SECONDS without a call."""
    while True:
        time.sleep(IDLE_CHECK_SECONDS)
        if _session.get("proc") is not proc or proc.poll() is not None:
            return  # stopped or replaced
        if time.monotonic() - _session.get("last_used", 0.0) < IDLE_SECONDS:
            continue
        if not _call_lock.acquire(blocking=False):
            continue  # a call is in flight
        try:
            if _session.get("proc") is not proc:
                return
            if _tests_running():
                _session["last_used"] = time.monotonic()
                continue
            idle = time.monotonic() - _session.get("last_used", 0.0)
            stop()
            _idle_stopped["at"] = time.time()
            unreal_timing.record("editor_idle_stop", idle, where="local")
            print(f"[Agent] Stopped the live Unreal editor after {idle / 60:.0f} idle minutes", flush=True)
            return
        finally:
            _call_lock.release()


STARTUP_MARKER = "Total Editor Startup Time"


def _startup_complete(ue_log: Path) -> bool:
    try:
        with open(ue_log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 262144))
            return STARTUP_MARKER.encode() in fh.read()
    except OSError:
        return False


def stop() -> None:
    """Shut this agent's editor down (also called at exit)."""
    proc = _session.get("proc")
    if proc and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=20)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
    for key in ("log", "slot"):
        try:
            _session[key].close()
        except Exception:
            pass
    if _session.get("pid_file"):
        Path(_session["pid_file"]).unlink(missing_ok=True)
    _session.clear()


def kill_recorded_editor(data_dir: Path, task_id: str) -> bool:
    """Controller side: kill the editor an agent left behind (agent SIGKILLed)."""
    pid_file = Path(data_dir) / PIDS_DIRNAME / f"{task_id}.json"
    try:
        pid = int(json.loads(pid_file.read_text()).get("pid"))
    except (OSError, ValueError, TypeError):
        return False
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    pid_file.unlink(missing_ok=True)
    return True


def toolset_allowed(toolset: str) -> bool:
    return bool(toolset) and not any(toolset == b.rstrip(".") or toolset.startswith(b) for b in _BLOCKED_TOOLSETS)


def is_read_tool(tool: str) -> bool:
    return bool(_READ_TOOL.match(tool or ""))


def _ready() -> tuple[Optional[dict], Optional[Path], Optional[str]]:
    """(error result, project root, project) -- starts the editor if needed."""
    from swarm.tools._shared import _project_root, PROJECT
    root = Path(_project_root())
    uproject = unreal.find_uproject(root)
    if uproject is None:
        return {"ok": False, "error": "unreal_editor needs an Unreal project (.uproject in the project root)"}, None, None
    err = _start(root, uproject, PROJECT or root.name)
    if err:
        return {"ok": False, "error": err}, None, None
    return None, root, PROJECT or root.name


def _with_editor(fn):
    """Run one tool call under the call lock and keep the idle clock current."""
    def call(*args, **kwargs) -> dict:
        with _call_lock:
            was_idle_stopped = bool(_idle_stopped["at"]) and not _alive()
            try:
                result = fn(*args, **kwargs)
            finally:
                if _session:
                    _session["last_used"] = time.monotonic()
            if was_idle_stopped and _alive():
                _idle_stopped["at"] = 0.0
                result["editor_restarted"] = (
                    f"Your editor was stopped after {max(1, round(IDLE_SECONDS / 60))} idle minute(s) and has been restarted: "
                    "anything you had not saved was discarded, and levels must be loaded again.")
            return result
    call.__name__ = fn.__name__
    call.__doc__ = fn.__doc__
    return call


@_with_editor
def unreal_editor_tools(toolset: str = "") -> dict:
    """List the allowed toolsets, or describe one (its tools and input schemas)."""
    failed, _root, _project = _ready()
    if failed:
        return failed
    if toolset:
        if not toolset_allowed(toolset):
            return {"ok": False, "error": f"Toolset '{toolset}' is not available to agents."}
        ok, text = _text(_rpc("tools/call", {"name": "describe_toolset", "arguments": {"toolset_name": toolset}}))
        return {"ok": ok, "toolset": toolset, "description": text[:12000]}
    ok, text = _text(_rpc("tools/call", {"name": "list_toolsets", "arguments": {}}))
    entries = re.split(r"\n(?=- )", text)
    kept = [e for e in entries if toolset_allowed((re.match(r"- ([\w.]+):", e) or [None, ""])[1])]
    return {"ok": ok, "toolsets": "\n".join(kept)[:12000],
            "note": "Call unreal_editor_tools(toolset) for tool names and input schemas. "
                    "Pass every parameter in the schema, even ones described as optional ('' or [] when unused)."}


@_with_editor
def unreal_editor(toolset: str, tool: str, arguments=None, assets=None) -> dict:
    """Call one tool on this agent's live editor."""
    import swarm.agent_runtime as _rt
    from swarm.tools.unreal_assets import (asset_file, changed_assets, lock_assets,
                                           sync_assets_with_main, synced_note)

    if not toolset_allowed(toolset):
        return {"ok": False, "error": f"Toolset '{toolset}' is not available to agents. "
                                      "Call unreal_editor_tools() to list the allowed ones."}
    if not tool:
        return {"ok": False, "error": "unreal_editor requires 'tool' (see unreal_editor_tools(toolset))"}
    reading = is_read_tool(tool)
    if not reading and _rt.READONLY:
        return {"ok": False, "error": f"Read-only task: '{tool}' may change assets"}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except ValueError:
            return {"ok": False, "error": "'arguments' must be a JSON object"}
    if isinstance(assets, str):
        assets = [a for a in re.split(r"[,\n]", assets) if a.strip()]

    failed, root, _project = _ready()
    if failed:
        return failed
    declared = _declared
    sync_note = ""
    if assets:
        files, bad = [], []
        for asset in assets:
            rel = asset_file(root, str(asset))
            (files if rel else bad).append(rel or str(asset))
        if bad:
            return {"ok": False, "error": f"Not Unreal asset paths under Content/ or Plugins/: {bad}"}
        locked = lock_assets(files)
        if locked:
            return locked
        declared.update(files)
        synced = sync_assets_with_main(root, files)
        if synced and "error" in synced:
            return synced
        if synced:
            # The running editor has the old copies (and old binaries) loaded.
            stop()
            failed, root, _project = _ready()
            if failed:
                return failed
            sync_note = synced_note(synced) + (" Your editor was restarted to load them: anything you had "
                                               "not saved was discarded, and levels must be loaded again.")

    before = changed_assets(root)
    started = time.monotonic()
    try:
        reply = _rpc("tools/call", {"name": "call_tool", "arguments": {
            "toolset_name": toolset, "tool_name": tool, "arguments": arguments or {}}})
    except OSError as e:
        unreal_timing.record("editor_call", time.monotonic() - started, where="local", ok=False, tool=tool)
        if not _alive():
            stop()
            return {"ok": False, "error": f"The editor exited ({e}); the next call starts a fresh one."}
        return {"ok": False, "error": f"Editor call failed: {e}"}
    ok, text = _text(reply)
    unreal_timing.record("editor_call", time.monotonic() - started, where="local", ok=ok, tool=tool)
    undeclared = sorted((changed_assets(root) - before) - declared)
    result: dict = {"ok": ok and not undeclared}
    if undeclared:
        result["undeclared_changes"] = undeclared
        result["error"] = (f"This call saved assets that were not declared: {undeclared}. Revert them "
                           "(git checkout -- <file>, or delete new files) or redo the edit with them in 'assets'.")
    elif not ok:
        result["error"] = text[:3000] or "Tool call failed"
    if not reading and not assets and not undeclared and ok:
        result["note"] = ("This tool can change assets. Declare every asset it touches in 'assets' "
                          "before saving, or the save will fail.")
    if sync_note:
        result["note"] = sync_note
    result["result"] = text[-8000:] if len(text) > 8000 else text
    return result
