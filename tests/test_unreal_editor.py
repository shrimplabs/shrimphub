"""unreal_editor: live-editor lifecycle, toolset allowlist, asset locks, cleanup.
The "editor" is a small Python MCP server started the way the real one is."""
import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

import swarm.agent_runtime as rt
from swarm import unreal
from swarm.tools import unreal_editor as ue
from swarm.tools.shell import run_command

FAKE_EDITOR = r'''#!PYTHON
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
port = int(next(a.split("=", 1)[1] for a in sys.argv if a.startswith("-ModelContextProtocolPort=")))
abslog = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("-abslog=")), "")
import os, threading, time
STARTED = threading.Event()
def _finish_loading():
    time.sleep(1.0)  # the server listens before the editor has finished loading
    if os.path.exists("no_startup_marker"):
        return
    open(abslog, "w").write("LogUnrealEdMisc: Total Editor Startup Time, took 1.0\n")
    STARTED.set()
threading.Thread(target=_finish_loading, daemon=True).start()
TOOLSETS = ("- EditorToolset.EditorAppToolset: console and PIE\n"
            "- editor_toolset.toolsets.scene.SceneTools: level tools\n"
            "- PluginToolset.PluginToolset: plugins\n"
            "- AutomationTestToolset.AutomationTestToolset: tests")
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not STARTED.is_set():
            open("early_request", "w").write(req.get("method", ""))  # would deadlock a real editor
        if "id" not in req:
            self.send_response(202); self.end_headers(); return
        p = req.get("params") or {}
        if req["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        else:
            name, args = p.get("name"), p.get("arguments") or {}
            if name == "list_toolsets":
                text = TOOLSETS
            elif name == "describe_toolset":
                text = json.dumps({"name": args["toolset_name"], "tools": []})
            else:
                tool = args["tool_name"]
                if tool == "GetTestStatus":
                    import os.path
                    state = "Running" if os.path.exists("tests_running") else "Ready"
                    text = json.dumps({"returnValue": json.dumps({"state": state})})
                    result = {"content": [{"type": "text", "text": text}]}
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()
                    self.send_response(200); self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
                    return
                if tool == "save_actor":
                    open("Content/Hero.uasset", "wb").write(b"\x01saved")
                text = json.dumps({"returnValue": {"tool": tool, "pid": __import__("os").getpid()}})
            result = {"content": [{"type": "text", "text": text}]}
        body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Mcp-Session-Id", "s1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
HTTPServer(("127.0.0.1", port), H).serve_forever()
'''


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "jam"
    (root / "Content").mkdir(parents=True)
    (root / "Jam.uproject").write_text(json.dumps({"EngineAssociation": "5.8"}))
    (root / "Content" / "Hero.uasset").write_bytes(b"\x00hero")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
                   cwd=root, check=True)
    editor = tmp_path / "UnrealEditor"
    editor.write_text(FAKE_EDITOR.replace("PYTHON", sys.executable))
    editor.chmod(0o755)
    monkeypatch.setattr(unreal, "resolve_engine_root", lambda *a, **k: tmp_path)
    monkeypatch.setattr("swarm.tools.unreal_assets.editor_cmd_binary", lambda *a, **k: editor)
    monkeypatch.setattr("swarm.tools._shared._project_root", lambda: str(root))
    monkeypatch.setattr(rt, "READONLY", False)
    monkeypatch.setattr(rt, "TASK_ID", "task-a")
    monkeypatch.setattr(rt, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(rt, "CLAIMED_FILE_PATHS", set())
    monkeypatch.setenv("SWARM_UNREAL_MAX_EDITORS", "1")
    # Each fake editor leaves its port in TIME_WAIT for up to a minute; the
    # 16-port production range (sized for the sandbox rules) runs out across
    # this file's quick restarts. These tests are not sandboxed.
    monkeypatch.setattr(ue, "PORT_RANGE", range(18300, 18400))
    yield root
    ue.stop()
    ue._declared.clear()
    ue._idle_stopped["at"] = 0.0


def test_first_call_starts_the_editor_and_later_calls_reuse_it(project, tmp_path):
    first = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "get_current_level", {})
    assert first["ok"], first
    pid = json.loads(first["result"])["returnValue"]["pid"]
    pid_file = tmp_path / "data" / ue.PIDS_DIRNAME / "task-a.json"
    assert json.loads(pid_file.read_text())["pid"] == ue._session["proc"].pid
    again = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "find_actors", {"name": ""})
    assert json.loads(again["result"])["returnValue"]["pid"] == pid
    cmd = " ".join(ue._session["proc"].args)
    assert "-EnablePlugins=ModelContextProtocol,AllToolsets" in cmd and "-nullrhi" in cmd


def test_blocked_toolsets_are_refused_and_hidden(project):
    refused = ue.unreal_editor("EditorToolset.EditorAppToolset", "execute_console_command", {"command": "quit"})
    assert not refused["ok"] and "not available" in refused["error"]
    assert "proc" not in ue._session  # refused before starting anything
    listing = ue.unreal_editor_tools()
    assert "SceneTools" in listing["toolsets"] and "AutomationTestToolset" in listing["toolsets"]
    assert "EditorAppToolset" not in listing["toolsets"] and "PluginToolset" not in listing["toolsets"]
    assert not ue.unreal_editor_tools("PluginToolset.PluginToolset")["ok"]


def test_a_save_of_an_undeclared_asset_fails(project):
    result = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "save_actor", {"actor": {}})
    assert not result["ok"]
    assert result["undeclared_changes"] == ["Content/Hero.uasset"]


def test_declared_assets_are_locked_before_the_edit(project):
    with patch("swarm.runtime_helpers._lock_project_file", return_value={"ok": True}) as lock:
        result = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "save_actor",
                                  {"actor": {}}, assets=["/Game/Hero"])
    assert result["ok"], result
    lock.assert_called_once_with("Content/Hero.uasset")


def test_lock_conflict_stops_the_edit(project):
    with patch("swarm.runtime_helpers._lock_project_file", return_value={"ok": False, "task_id": "other"}), \
         patch("swarm.runtime_helpers._spawn_lock_conflict_handoff", return_value={"followup_task_id": "f1"}):
        result = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "save_actor",
                                  {"actor": {}}, assets=["/Game/Hero"])
    assert not result["ok"] and result["blocked_by_task_id"] == "other"
    assert (project / "Content" / "Hero.uasset").read_bytes() == b"\x00hero"


def test_read_only_tasks_may_only_read(project, monkeypatch):
    monkeypatch.setattr(rt, "READONLY", True)
    assert not ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "save_actor", {})["ok"]
    assert ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "get_current_level", {})["ok"]


def test_stop_and_controller_cleanup_kill_the_editor(project, tmp_path):
    assert ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "get_current_level", {})["ok"]
    proc = ue._session["proc"]
    # The agent was SIGKILLed: its session is gone but the editor is not.
    ue._session.clear()
    assert ue.kill_recorded_editor(tmp_path / "data", "task-a")
    proc.wait(timeout=10)
    assert not (tmp_path / "data" / ue.PIDS_DIRNAME / "task-a.json").exists()
    assert not ue.kill_recorded_editor(tmp_path / "data", "task-a")


def test_stale_editor_binaries(tmp_path):
    root = tmp_path / "p"
    (root / "Source" / "Jam").mkdir(parents=True)
    uproject = root / "Jam.uproject"
    uproject.write_text(json.dumps({"Modules": [{"Name": "Jam"}, {"Name": "JamEditor"}]}))
    src = root / "Source" / "Jam" / "Jam.cpp"
    src.write_text("// code")
    binaries = root / "Binaries" / "Mac"
    binaries.mkdir(parents=True)
    (binaries / "libUnrealEditor-Jam.dylib").write_text("old")
    os.utime(binaries / "libUnrealEditor-Jam.dylib", (time.time() - 100, time.time() - 100))
    assert ue.stale_editor_binaries(root, uproject, "darwin") == ["Jam", "JamEditor"]
    for name in ("Jam", "JamEditor"):
        (binaries / f"libUnrealEditor-{name}.dylib").write_text("new")
    assert ue.stale_editor_binaries(root, uproject, "darwin") == []


def test_tool_classification():
    for read in ("get_current_level", "find_actors", "ListTests", "RunTestsByFilter", "GetTestResults",
                 "list_properties", "trace_world", "Search", "describe_toolset", "load_level"):
        assert ue.is_read_tool(read), read
    for write in ("set_properties", "save_actor", "add_to_scene_from_class", "remove_from_scene", "merge_actors"):
        assert not ue.is_read_tool(write), write


def test_a_dead_editor_releases_its_slot_for_the_restart(project, monkeypatch):
    monkeypatch.setattr(ue, "START_TIMEOUT", 6)
    first = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "get_current_level", {})
    pid = json.loads(first["result"])["returnValue"]["pid"]
    proc = ue._session["proc"]
    proc.kill()  # crashed, or killed by the agent; the only slot is still ours
    proc.wait(timeout=5)
    again = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "get_current_level", {})
    assert again["ok"], again
    assert json.loads(again["result"])["returnValue"]["pid"] != pid


@pytest.mark.parametrize("cmd", [
    "curl -s -X POST http://127.0.0.1:18123/mcp -d '{}'",
    "python3 -c \"import urllib.request; urllib.request.urlopen('http://localhost:18100/mcp')\"",
    "UnrealEditor Jam.uproject -ModelContextProtocolStartServer",
])
def test_run_command_cannot_reach_the_editor_server(cmd):
    result = run_command(cmd)
    assert not result["ok"] and "unreal_editor" in (result.get("error") or result.get("stderr") or "")


def _wait(cond, seconds=8.0):
    deadline = time.time() + seconds
    while time.time() < deadline and not cond():
        time.sleep(0.1)
    return cond()


@pytest.fixture
def fast_idle(monkeypatch):
    monkeypatch.setattr(ue, "IDLE_SECONDS", 1)
    monkeypatch.setattr(ue, "IDLE_CHECK_SECONDS", 0.2)


SCENE = "editor_toolset.toolsets.scene.SceneTools"


def test_an_idle_editor_is_stopped_and_restarts_on_the_next_call(project, tmp_path, fast_idle):
    first = ue.unreal_editor(SCENE, "get_current_level", {})
    pid = json.loads(first["result"])["returnValue"]["pid"]
    assert "editor_restarted" not in first
    pid_file = tmp_path / "data" / ue.PIDS_DIRNAME / "task-a.json"
    assert _wait(lambda: not ue._alive() and not pid_file.exists())
    slot = ue._editor_slot()  # the only slot (SWARM_UNREAL_MAX_EDITORS=1) is free again
    assert slot is not None
    slot.close()
    again = ue.unreal_editor(SCENE, "get_current_level", {})
    assert again["ok"] and "not saved" in again["editor_restarted"]
    assert json.loads(again["result"])["returnValue"]["pid"] != pid
    assert "editor_restarted" not in ue.unreal_editor(SCENE, "get_current_level", {})


def test_running_tests_keep_the_editor_alive(project, fast_idle):
    (project / "tests_running").write_text("")
    assert ue.unreal_editor(SCENE, "get_current_level", {})["ok"]
    time.sleep(2.5)
    assert ue._alive()
    (project / "tests_running").unlink()
    assert _wait(lambda: not ue._alive())


def test_a_call_in_flight_is_never_cut_off(project, fast_idle):
    assert ue.unreal_editor(SCENE, "get_current_level", {})["ok"]
    with ue._call_lock:  # an agent call is running
        time.sleep(2.0)
        assert ue._alive()
    assert _wait(lambda: not ue._alive())


def test_declared_assets_stay_declared_across_an_idle_restart(project, fast_idle):
    with patch("swarm.runtime_helpers._lock_project_file", return_value={"ok": True}):
        assert ue.unreal_editor(SCENE, "get_current_level", {}, assets=["/Game/Hero"])["ok"]
    assert _wait(lambda: not ue._alive())
    saved = ue.unreal_editor(SCENE, "save_actor", {"actor": {}})
    assert saved["ok"], saved


def test_no_request_reaches_the_editor_before_it_has_finished_loading(project):
    assert ue.unreal_editor(SCENE, "get_current_level", {})["ok"]
    assert not (project / "early_request").exists()
    assert "-abslog=" in " ".join(ue._session["proc"].args)


def test_an_editor_that_never_finishes_loading_fails_the_start(project, monkeypatch):
    monkeypatch.setattr(ue, "START_TIMEOUT", 4)
    (project / "no_startup_marker").write_text("")
    result = ue.unreal_editor(SCENE, "get_current_level", {})
    assert not result["ok"] and "did not start its MCP server" in result["error"]
    assert not (project / "early_request").exists()


def test_a_stale_asset_is_merged_in_and_the_editor_restarted_before_the_edit(project, tmp_path, monkeypatch):
    """The live editor has the worktree's old copy loaded; saving it over a
    newer copy from main would be a binary conflict at merge."""
    def git(cwd, *args):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                       capture_output=True)
    wt = tmp_path / ".wt-jam-agent1"
    git(project, "worktree", "add", "-q", str(wt), "-b", "agent/agent1")
    (project / "Content" / "Hero.uasset").write_bytes(b"\x00hero+armour")
    git(project, "commit", "-qam", "armour")
    monkeypatch.setattr("swarm.tools._shared._project_root", lambda: str(wt))
    first = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "get_current_level", {})
    pid = json.loads(first["result"])["returnValue"]["pid"]

    with patch("swarm.runtime_helpers._lock_project_file", return_value={"ok": True}):
        result = ue.unreal_editor("editor_toolset.toolsets.scene.SceneTools", "find_actors",
                                  {"name": ""}, assets=["/Game/Hero"])

    assert result["ok"], result
    assert (wt / "Content" / "Hero.uasset").read_bytes() == b"\x00hero+armour"
    assert json.loads(result["result"])["returnValue"]["pid"] != pid
    assert "restarted" in result["note"] and "Content/Hero.uasset" in result["note"]
