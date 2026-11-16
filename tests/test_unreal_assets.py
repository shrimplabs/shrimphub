"""unreal_edit_assets: asset locking, bypass blocking, undeclared-change check.
The editor itself is a mocked subprocess; git is real (tmp repo)."""
import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

import swarm.agent_runtime as rt
from swarm import unreal
from swarm.tools import unreal_assets as ua
from swarm.tools.shell import run_command


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "jam"
    (root / "Content" / "Maps").mkdir(parents=True)
    (root / "Jam.uproject").write_text(json.dumps({"EngineAssociation": "5.8"}))
    (root / "Content" / "Maps" / "Arena.umap").write_bytes(b"\x00map")
    (root / "Content" / "Hero.uasset").write_bytes(b"\x00hero")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
                   cwd=root, check=True)
    engine = tmp_path / "UE_5.8"
    editor = ua.editor_cmd_binary(engine)
    editor.parent.mkdir(parents=True)
    editor.write_text("#!/bin/sh\n")
    monkeypatch.setenv("UNREAL_ENGINE_PATH", str(engine))
    monkeypatch.setattr("swarm.tools._shared._project_root", lambda: str(root))
    monkeypatch.setattr(rt, "READONLY", False)
    monkeypatch.setattr(rt, "TASK_ID", "task-a")
    monkeypatch.setattr(rt, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(rt, "CLAIMED_FILE_PATHS", set())
    return root


def _editor(root, touch=()):
    """Fake editor run that modifies *touch* files."""
    real_run = subprocess.run

    def fake(cmd, *a, **k):
        if cmd and str(cmd[0]).endswith("UnrealEditor-Cmd"):
            for rel in touch:
                f = root / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"\x01changed")
            if k.get("stdout") not in (None, subprocess.PIPE):
                k["stdout"].write("LogPython: done\n")
            return MagicMock(returncode=0, stdout=None, stderr=None)
        return real_run(cmd, *a, **k)
    return fake


def test_asset_paths_and_package_paths(project):
    assert ua.asset_file(project, "/Game/Maps/Arena") == "Content/Maps/Arena.umap"
    assert ua.asset_file(project, "/Game/Hero.Hero") == "Content/Hero.uasset"
    assert ua.asset_file(project, "/Game/New/Thing") == "Content/New/Thing.uasset"
    assert ua.asset_file(project, "Content/Maps/Arena.umap") == "Content/Maps/Arena.umap"
    assert ua.asset_file(project, "Source/Jam/Jam.cpp") == ""


def test_locks_every_asset_then_runs_editor(project):
    locks = []
    with patch("swarm.runtime_helpers._lock_project_file",
               side_effect=lambda p: locks.append(p) or {"ok": True}), \
         patch("subprocess.run", side_effect=_editor(project, ["Content/Maps/Arena.umap"])) as run:
        result = ua.unreal_edit_assets("import unreal", ["/Game/Maps/Arena", "Content/Hero.uasset"])
    assert result["ok"], result
    assert locks == ["Content/Maps/Arena.umap", "Content/Hero.uasset"]
    editor_call = [c for c in run.call_args_list if str(c.args[0][0]).endswith("UnrealEditor-Cmd")][0]
    assert "-run=pythonscript" in editor_call.args[0] and "-nullrhi" in editor_call.args[0]
    assert not list((project / "Saved" / "SwarmScripts").glob("*.py"))  # script cleaned up


def test_locked_asset_refuses_without_running_editor(project):
    with patch("swarm.runtime_helpers._lock_project_file",
               return_value={"ok": False, "task_id": "task-b"}), \
         patch("swarm.runtime_helpers._spawn_lock_conflict_handoff",
               return_value={"ok": True, "followup_task_id": "f1"}), \
         patch("subprocess.run") as run:
        result = ua.unreal_edit_assets("import unreal", ["/Game/Maps/Arena"])
    assert not result["ok"]
    assert "locked by task-b" in result["error"]
    assert result["followup_task_id"] == "f1"
    run.assert_not_called()


def test_undeclared_asset_change_is_reported(project):
    with patch("swarm.runtime_helpers._lock_project_file", return_value={"ok": True}), \
         patch("subprocess.run", side_effect=_editor(project, ["Content/Maps/Arena.umap", "Content/Hero.uasset"])):
        result = ua.unreal_edit_assets("import unreal", ["/Game/Maps/Arena"])
    assert not result["ok"]
    assert result["undeclared_changes"] == ["Content/Hero.uasset"]


def test_rejects_non_asset_paths(project):
    assert "Not Unreal asset paths" in ua.unreal_edit_assets("import unreal", ["Source/x.cpp"])["error"]


def test_empty_assets_is_a_read_only_probe(project):
    """lantern-keeper-t3 needed to list unreal API names first; assets=[] was refused."""
    with patch("subprocess.run", side_effect=_editor(project)):
        r = ua.unreal_edit_assets("import unreal\nprint(dir(unreal))", [])
    assert r["ok"] is True and r["locked_assets"] == []


def test_probe_that_changes_an_asset_still_fails(project):
    with patch("subprocess.run", side_effect=_editor(project, touch=["Content/Hero.uasset"])):
        r = ua.unreal_edit_assets("import unreal", [])
    assert r["ok"] is False and r["undeclared_changes"] == ["Content/Hero.uasset"]


def test_script_output_survives_a_long_editor_log(project):
    """The editor writes ~90 KB; the script's prints are mid-log, not in the tail."""
    real_run = subprocess.run

    def fake(cmd, *a, **k):
        if cmd and str(cmd[0]).endswith("UnrealEditor-Cmd"):
            out = k["stdout"]
            out.write("LogInit: noise\n" * 2000)
            out.write("[2026.11.04-03.52.55:296][  0]LogPython: InputAction\n")
            out.write("[2026.11.04-03.52.55:296][  0]LogPython: InputMappingContext\n")
            out.write("LogExit: shutdown noise\n" * 2000)
            return MagicMock(returncode=0, stdout=None, stderr=None)
        return real_run(cmd, *a, **k)

    with patch("subprocess.run", side_effect=fake):
        r = ua.unreal_edit_assets("import unreal\nprint('x')", [])
    assert r["script_output"].splitlines() == ["InputAction", "InputMappingContext"]
    assert "InputAction" not in r["output_tail"]


def test_agent_sees_its_error_even_after_a_long_script_output(project):
    """Agents see a tool result cut at ~4000 chars. Startup noise came first and
    python_errors last, so a probe that printed a lot lost its own traceback."""
    import json as _json
    real_run = subprocess.run

    def fake(cmd, *a, **k):
        if cmd and str(cmd[0]).endswith("UnrealEditor-Cmd"):
            out = k["stdout"]
            for line in ("Python enabled via CVar 'Engine.Python.IsEnabledByDefault'", "Using Python 3.11.8"):
                out.write(f"[0]LogPython: {line}\n")
            for i in range(40):
                out.write(f"[0]LogPython: Display: Running start-up script /Engine/Plugins/P{i}/init_unreal.py... took 3 ms\n")
            for i in range(400):
                out.write(f"[0]LogPython: probe line {i} " + "x" * 30 + "\n")
            out.write("[0]LogPython: Error: Traceback (most recent call last):\n")
            out.write("[0]LogPython: Error: Exception: Property 'WidgetTree' is protected and cannot be read\n")
            return MagicMock(returncode=255, stdout=None, stderr=None)
        return real_run(cmd, *a, **k)

    with patch("subprocess.run", side_effect=fake):
        r = ua.unreal_edit_assets("import unreal", [])
    seen = _json.dumps(r)[:4000]  # what the work phase hands the model
    assert "is protected" in seen and '"python_errors"' in seen
    assert "Running start-up script" not in r["script_output"]
    assert "probe line 399" in r["script_output"]  # the end of the output is kept
    assert list(r)[:3] == ["ok", "exit_code", "error"]


def test_editor_runs_take_a_build_slot(project):
    with unreal.build_slot(project.parent / "data" / "locks", 1), \
         patch("swarm.runtime_helpers._lock_project_file", return_value={"ok": True}), \
         patch.object(ua, "DEFAULT_TIMEOUT", 0), \
         patch("swarm.tools.unreal_assets.unreal.build_slot",
               side_effect=unreal.BuildSlotTimeout("no Unreal build slot free")):
        result = ua.unreal_edit_assets("import unreal", ["/Game/Hero"], timeout=60)
    assert not result["ok"] and "build slot" in result["error"]


def test_agent_local_builds_use_every_configured_slot(cpp_project, monkeypatch):
    from swarm import orchestrator, validation
    monkeypatch.setattr(orchestrator, "UNREAL_MAX_BUILDS", 1)  # agents never get config synced
    monkeypatch.setenv("SWARM_UNREAL_MAX_BUILDS", "4")
    monkeypatch.setattr(unreal, "resolve_engine_root", lambda *a: cpp_project)
    monkeypatch.setattr(unreal, "build_script", lambda *a: cpp_project / "Jam.uproject")
    seen = []

    def slot(lock_dir, max_builds=1, wait=3600, poll=2.0):
        seen.append(max_builds)
        raise unreal.BuildSlotTimeout("stop here")
    monkeypatch.setattr(unreal, "build_slot", slot)
    validation._build_unreal_local("jam", cpp_project, None, cpp_project / "Jam.uproject", 60)
    assert seen == [4]


@pytest.mark.parametrize("cmd", [
    '"/Users/Shared/Epic Games/UE_5.8/Engine/Binaries/Mac/UnrealEditor-Cmd" Jam.uproject -run=pythonscript -script=x.py',
    "UnrealEditor-Cmd Jam.uproject -ExecutePythonScript=x.py",
    'UnrealEditor Jam.uproject -ExecCmds="py edit.py"',
])
def test_run_command_refuses_editor_python(cmd):
    result = run_command(cmd)
    assert not result["ok"] and "unreal_edit_assets" in result["error"]


def test_bypass_check_ignores_normal_builds():
    assert ua.editor_python_bypass("Build.sh JamEditor Mac Development -Project=Jam.uproject") is None
    assert ua.editor_python_bypass("UnrealEditor-Cmd Jam.uproject -ExecCmds=\"Automation RunTests Jam; Quit\"") is None


@pytest.mark.parametrize("cmd", [
    '"/Users/Shared/Epic Games/UE_5.8/Engine/Build/BatchFiles/Mac/Build.sh" JamEditor Mac Development -Project=x',
    'HOME="$PWD/.h" "$UNREAL_ENGINE_PATH/Engine/Build/BatchFiles/Mac/Build.sh" JamEditor Mac Development',
    "dotnet Engine/Binaries/DotNET/UnrealBuildTool/UnrealBuildTool.dll JamEditor Mac Development",
    "$UNREAL_ENGINE_PATH/Engine/Build/BatchFiles/RunUAT.sh BuildCookRun",
])
def test_hand_run_builds_are_redirected_to_unreal_build(project, cmd, capsys):
    """A redirect, not a security block: no [GUARD] line, so the containment
    breaker does not count it."""
    r = run_command(cmd)
    assert r["ok"] is False and "unreal_build()" in r["error"]
    assert "[GUARD]" not in capsys.readouterr().out


@pytest.mark.parametrize("cmd", [
    'sed -n 1,40p "$UNREAL_ENGINE_PATH/Engine/Source/Programs/UnrealBuildTool/UnrealBuildTool.cs"',
    "grep -rn UnrealBuildTool Source/",
    "cat Source/Jam/Jam.Build.cs",
])
def test_reading_build_files_is_not_redirected(cmd):
    assert ua.direct_build_redirect(cmd) is None


def test_unreal_build_reports_success_and_errors(project, monkeypatch):
    from swarm import validation
    monkeypatch.setattr(validation, "_validate_unreal", lambda *a: (False, ""))
    assert ua.unreal_build() == {"ok": True, "result": "Build succeeded (editor target compiled)."}
    monkeypatch.setattr(validation, "_validate_unreal",
                        lambda *a: (True, "Jam.cpp(3): error: use of undeclared identifier 'X'"))
    r = ua.unreal_build()
    assert r["ok"] is False and "undeclared identifier" in r["output"]


@pytest.fixture()
def cpp_project(tmp_path, monkeypatch):
    from swarm import orchestrator
    from swarm.agent_token import AGENT_TOKEN_ENV
    (tmp_path / "Jam.uproject").write_text("{}")
    (tmp_path / "Source").mkdir()
    (tmp_path / "Source" / "Jam.Build.cs").write_text("")
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_HOST", "")  # agents never have one
    monkeypatch.setenv(AGENT_TOKEN_ENV, "tok")
    return tmp_path


@pytest.mark.parametrize("task_id", ["agent-build", "feature-1"])  # unreal_build, validate phase
def test_in_agent_builds_compile_on_the_remote_worker_via_the_controller(cpp_project, monkeypatch, task_id):
    """Agents cannot ssh; the controller builds their worktree on the worker
    so they stop queuing for the 3 local slots (2026-11-12)."""
    from swarm import validation
    monkeypatch.setattr(validation, "_build_unreal_local", lambda *a: pytest.fail("built locally"))
    sent = {}

    def api(method, path, payload=None, timeout=0):
        sent.update(method=method, path=path)
        return {"ok": True, "failed": True, "report": "Jam.cpp(3): error: no member named 'X'"}
    monkeypatch.setattr("swarm.tools.core._api_request", api)
    failed, report = validation._validate_unreal("jam", task_id, cpp_project, None)
    assert failed and "no member named" in report
    assert sent == {"method": "POST", "path": "/api/projects/jam/build"}


@pytest.mark.parametrize("answer", [{"ok": False, "fallback_local": True}, OSError("refused")])
def test_in_agent_builds_fall_back_to_a_local_build(cpp_project, monkeypatch, answer):
    from swarm import validation

    def api(*a, **k):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr("swarm.tools.core._api_request", api)
    local = []
    monkeypatch.setattr(validation, "_build_unreal_local",
                        lambda *a: local.append(1) or (True, "local build ran"))
    assert validation._validate_unreal("jam", "agent-build", cpp_project, None) == (True, "local build ran")
    assert local == [1]


def test_unreal_build_is_an_unreal_only_tool():
    from swarm import tool_dispatch
    spec = tool_dispatch._registry_by_name()["unreal_build"]
    assert spec.unreal_only


def test_game_navigation_is_an_unreal_only_tool_that_queries_the_game(monkeypatch):
    # 2026-11-05 lantern-keeper: creatures stood still because the -game
    # navmesh was empty; agents had no way to see the game's nav state.
    from swarm import qa_tools, tool_dispatch
    spec = tool_dispatch._registry_by_name()["game_navigation"]
    assert spec.unreal_only
    sent = {}
    monkeypatch.setattr(qa_tools, "_state_server_send",
                        lambda cmd, port=None, timeout=5.0: sent.update(cmd) or {"ok": True, "problems": []})
    out = spec.handler({"path": {"from": [0, 0, 0], "to": "Lantern"}}, None, "p")
    assert out["ok"] and sent == {"command": "navigation", "path": {"from": [0, 0, 0], "to": "Lantern"}}


def test_navigation_command_is_in_the_swarmqa_template():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "templates/unreal/Plugins/SwarmQA/Source/SwarmQA"
    src = (root / "Private/SwarmQASubsystem.cpp").read_text()
    assert 'Command == TEXT("navigation")' in src and "GetNumActiveTiles" in src
    assert '"NavigationSystem", "AIModule"' in (root / "SwarmQA.Build.cs").read_text()
