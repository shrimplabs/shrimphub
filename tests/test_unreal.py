"""Unreal Engine support: detection, engine discovery, build command, error
parsing, validation and the scheduling cap.  No engine install needed -- the
build itself is a mocked subprocess."""
import json
import threading
from unittest.mock import MagicMock, patch

import pytest
from pathlib import Path, PurePosixPath

from swarm import db, orchestrator, unreal, unreal_remote, validation
from swarm import project_kind as pk


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    db._db_path = None
    db._initialized = False
    db._local = threading.local()
    db.init(tmp_path / "swarm_test.db")
    orchestrator.WORKSPACE = tmp_path / "workspace"
    orchestrator.WORKSPACE.mkdir()
    monkeypatch.setattr(orchestrator, "UNREAL_ENGINE_PATH", "")
    monkeypatch.setattr(orchestrator, "UNREAL_XCODE_PATH", "")
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_TIMEOUT", 1800)
    monkeypatch.setattr(orchestrator, "UNREAL_MAX_BUILDS", 1)
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_JOBS", 0)
    orchestrator.DATA_DIR = tmp_path / "data"
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_HOST", "")
    monkeypatch.setattr(orchestrator, "UNREAL_REMOTE_WORKSPACE", "")
    monkeypatch.setattr(orchestrator, "UNREAL_REMOTE_ENGINE_PATH", "")
    monkeypatch.setattr(orchestrator, "UNREAL_REMOTE_MAX_BUILDS", 2)
    unreal_remote._health.clear()
    monkeypatch.delenv("UNREAL_ENGINE_PATH", raising=False)
    monkeypatch.delenv("UNREAL_XCODE_PATH", raising=False)
    yield
    conn = getattr(db._local, "conn", None)
    if conn:
        conn.close()
        db._local.conn = None


def _uproject(path, name="Jam", engine="5.8", cpp=True):
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.uproject").write_text(json.dumps({"FileVersion": 3, "EngineAssociation": engine}))
    if cpp:
        mod = path / "Source" / name
        mod.mkdir(parents=True)
        (mod / f"{name}.Build.cs").write_text("// module\n")
        (path / "Source" / f"{name}Editor.Target.cs").write_text("// target\n")
    return path


def _engine(root):
    script = unreal.build_script(root)
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    return root


def _task(task_id, project):
    db.task_upsert({
        "id": task_id, "project": project, "type": "feature", "description": "x",
        "priority": 50, "status": "completed", "dependencies": [], "metadata": {},
        "attempts": 0, "max_attempts": 3,
    })


# --- detection ---------------------------------------------------------------

def test_uproject_is_unreal_and_never_python(tmp_path):
    proj = _uproject(tmp_path / "p")
    (proj / "requirements.txt").write_text("x\n")
    assert pk.is_unreal(proj)
    assert not pk.is_python(proj)


def test_unreal_detected_before_swift(tmp_path):
    """UE generates '<Name> (Mac).xcworkspace' in the root; it is still Unreal."""
    proj = _uproject(orchestrator.WORKSPACE / "jam")
    (proj / "Jam (Mac).xcworkspace").mkdir()
    _task("t1", "jam")
    with patch("swarm.validation._validate_unreal", return_value=(False, "")) as v:
        validation._post_task_validation_in_worktree("jam", "t1")
    v.assert_called_once()


# --- engine / build command -----------------------------------------------------

def test_engine_root_explicit_config_wins(tmp_path):
    root = tmp_path / "UE_custom"
    root.mkdir()
    assert unreal.resolve_engine_root("5.8", str(root)) == root


def test_engine_root_missing_explicit_path_is_none(tmp_path):
    assert unreal.resolve_engine_root("5.8", str(tmp_path / "nope")) is None


def test_engine_root_matches_association_then_newest(tmp_path, monkeypatch):
    base = tmp_path / "Epic Games"
    for v in ("UE_5.6", "UE_5.8", "UE_5.10"):
        (base / v).mkdir(parents=True)
    monkeypatch.setitem(unreal._ENGINE_ROOTS, unreal._platform_key(), [base])
    assert unreal.resolve_engine_root("5.8").name == "UE_5.8"
    assert unreal.resolve_engine_root("4.27").name == "UE_5.10"


def test_build_command_uses_editor_target(tmp_path):
    proj = _uproject(tmp_path / "p", name="Jam")
    cmd = unreal.build_command(tmp_path / "UE", proj, unreal.find_uproject(proj))
    assert cmd[1] == "JamEditor"
    assert cmd[3] == "Development"
    assert f"-Project={proj / 'Jam.uproject'}" in cmd


def test_build_env_points_developer_dir_at_xcode(monkeypatch):
    monkeypatch.setattr(unreal, "_platform_key", lambda: "darwin")
    env = unreal.build_env({}, "/Applications/Xcode-26.1.1.app")
    assert env["DEVELOPER_DIR"] == "/Applications/Xcode-26.1.1.app/Contents/Developer"
    assert "DEVELOPER_DIR" not in unreal.build_env({}, "")


# --- error parsing -------------------------------------------------------------

BUILD_LOG = """\
Running UnrealBuildTool: dotnet UnrealBuildTool.dll JamEditor Mac Development
[1/4] Compile Module.Jam.cpp
/w/.wt-abc/Source/Jam/JamCharacter.cpp:42:10: error: use of undeclared identifier 'Speed'
/w/.wt-abc/Source/Jam/JamCharacter.cpp:50:3: warning: unused variable 'x' [-Wunused-variable]
D:\\w\\Source\\Jam\\Hud.cpp(12): error C2065: 'Score': undeclared identifier
ERROR: Could not find definition for module 'JamUI'
Result: Failed (OtherCompilationError)
"""


def test_error_lines_skip_warnings_and_noise():
    lines = unreal.error_lines(BUILD_LOG)
    assert len(lines) == 3
    assert not any("warning" in l for l in lines)


def test_signatures_ignore_paths_and_line_numbers():
    moved = BUILD_LOG.replace("/w/.wt-abc/", "/elsewhere/").replace(":42:10:", ":44:2:")
    a = validation._extract_error_signatures(BUILD_LOG, "unreal")
    b = validation._extract_error_signatures(moved, "unreal")
    assert a == b
    assert "JamCharacter.cpp: error: use of undeclared identifier 'Speed'" in a


# --- validation ----------------------------------------------------------------

def test_blueprint_only_project_skips_build():
    _uproject(orchestrator.WORKSPACE / "bp", name="Bp", cpp=False)
    _task("t1", "bp")
    with patch("subprocess.run") as run:
        assert validation._post_task_validation_in_worktree("bp", "t1") == (False, "")
    run.assert_not_called()


def test_missing_engine_is_a_controller_config_blocker():
    _uproject(orchestrator.WORKSPACE / "jam")
    _task("t1", "jam")
    with patch.object(unreal, "resolve_engine_root", return_value=None):
        failed, err = validation._post_task_validation_in_worktree("jam", "t1")
    assert failed is True
    assert validation.is_controller_config_blocker(err)


def test_build_failure_reports_error_lines_first(tmp_path, monkeypatch):
    _uproject(orchestrator.WORKSPACE / "jam")
    monkeypatch.setattr(orchestrator, "UNREAL_ENGINE_PATH", str(_engine(tmp_path / "UE_5.8")))
    _task("t1", "jam")
    with patch("subprocess.run", return_value=MagicMock(returncode=6, stdout=BUILD_LOG, stderr="")) as run:
        failed, err = validation._post_task_validation_in_worktree("jam", "t1")
    assert failed is True
    assert err.startswith("/w/.wt-abc/Source/Jam/JamCharacter.cpp:42:10: error")
    assert "build log tail" in err
    assert run.call_args.kwargs["timeout"] == 1800


def test_build_success_passes(tmp_path, monkeypatch):
    _uproject(orchestrator.WORKSPACE / "jam")
    monkeypatch.setattr(orchestrator, "UNREAL_ENGINE_PATH", str(_engine(tmp_path / "UE_5.8")))
    _task("t1", "jam")
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="Result: Succeeded", stderr="")):
        assert validation._post_task_validation_in_worktree("jam", "t1") == (False, "")


def test_worktree_gets_build_cache_seeded(tmp_path, monkeypatch):
    main = _uproject(orchestrator.WORKSPACE / "jam")
    (main / "Intermediate" / "Build").mkdir(parents=True)
    (main / "Intermediate" / "Build" / "x.o").write_text("obj")
    wt = _uproject(tmp_path / ".wt-1")
    monkeypatch.setattr(orchestrator, "UNREAL_ENGINE_PATH", str(_engine(tmp_path / "UE_5.8")))
    _task("t1", "jam")
    validation._seed_unreal_build_cache(main, wt)
    assert (wt / "Intermediate" / "Build" / "x.o").read_text() == "obj"


# --- build slots (agents run concurrently; builds queue) ------------------------

def test_build_slots_are_exclusive_and_released(tmp_path):
    with unreal.build_slot(tmp_path, 1) as slot:
        assert slot == 0
        with pytest.raises(unreal.BuildSlotTimeout):
            with unreal.build_slot(tmp_path, 1, wait=0, poll=0):
                pass
    with unreal.build_slot(tmp_path, 1, wait=0) as slot:
        assert slot == 0


def test_two_slots_allow_two_builds(tmp_path):
    with unreal.build_slot(tmp_path, 2) as a, unreal.build_slot(tmp_path, 2, wait=0) as b:
        assert {a, b} == {0, 1}


def test_build_waits_for_slot_and_reports_when_none_frees(tmp_path, monkeypatch):
    _uproject(orchestrator.WORKSPACE / "jam")
    monkeypatch.setattr(orchestrator, "UNREAL_ENGINE_PATH", str(_engine(tmp_path / "UE_5.8")))
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_TIMEOUT", 0)
    monkeypatch.setattr(unreal, "DEFAULT_BUILD_TIMEOUT", 0)
    _task("t1", "jam")
    with unreal.build_slot(orchestrator.DATA_DIR / "locks", 1), patch("subprocess.run") as run:
        failed, err = validation._post_task_validation_in_worktree("jam", "t1")
    run.assert_not_called()
    assert failed and validation.is_controller_config_blocker(err)


def test_build_jobs_passed_to_ubt(tmp_path):
    proj = _uproject(tmp_path / "p")
    cmd = unreal.build_command(tmp_path / "UE", proj, unreal.find_uproject(proj), jobs=4)
    assert "-MaxParallelActions=4" in cmd
    assert not any(c.startswith("-MaxParallelActions") for c in
                   unreal.build_command(tmp_path / "UE", proj, unreal.find_uproject(proj)))


# --- remote build worker -------------------------------------------------------

def _ok(stdout=""):
    return MagicMock(returncode=0, stdout=stdout, stderr="")


def test_health_check_is_cached():
    run = MagicMock(return_value=_ok())
    assert unreal_remote.is_available("ubuild@box", run=run)
    assert unreal_remote.is_available("ubuild@box", run=run)
    assert run.call_count == 1
    assert run.call_args.args[0][:2] == ["ssh", "-o"]


def test_unreachable_host_is_unavailable():
    run = MagicMock(return_value=MagicMock(returncode=255))
    assert not unreal_remote.is_available("ubuild@box", run=run)
    assert not unreal_remote.is_available("", run=run)


def test_sync_excludes_git_and_build_outputs(tmp_path):
    cmd = unreal_remote.sync_command(tmp_path / "jam", "ubuild@box", unreal_remote.slot_dir(
        unreal_remote._remote_path("~/swarm-builds", ""), "jam", 1))
    excluded = [cmd[i + 1] for i, c in enumerate(cmd) if c == "--exclude"]
    for pattern in (".git/", "Binaries/", "Intermediate/", "Saved/", "DerivedDataCache/", "qa-game*.log"):
        assert pattern in excluded
    assert cmd[-2] == f"{tmp_path / 'jam'}/"
    assert cmd[-1] == "ubuild@box:swarm-builds/jam/slot-1/"


def test_sync_does_not_preserve_mtimes():
    """Preserved source mtimes made a switch to an older tree look stale-free to
    UHT, so the worker kept generated code from the newer tree and failed to build."""
    cmd = unreal_remote.sync_command(Path("/w/jam"), "ubuild@box", PurePosixPath("swarm-builds/jam/qa"))
    flags = [c for c in cmd if c.startswith("-") and not c.startswith("--")]
    assert "-a" not in cmd and not any("t" in f for f in flags)
    assert "--checksum" in cmd and "--delete" in cmd


def test_remote_build_targets_linux_in_slot_dir(tmp_path):
    proj = _uproject(tmp_path / "jam", name="Jam")
    remote_dir = unreal_remote.slot_dir(unreal_remote._remote_path("", unreal_remote.DEFAULT_WORKSPACE), "jam", 0)
    cmd = unreal_remote.remote_build_command(
        "ubuild@box", unreal_remote._remote_path("", unreal_remote.DEFAULT_ENGINE), remote_dir,
        proj, unreal.find_uproject(proj), jobs=6)
    script = cmd[-1]
    assert cmd[0] == "ssh" and cmd[-2] == "ubuild@box"
    assert script.startswith('"$HOME"/UnrealEngine/UE_5.8/Engine/Build/BatchFiles/Linux/Build.sh JamEditor Linux Development')
    assert '-Project="$HOME"/swarm-builds/jam/slot-0/Jam.uproject' in script
    assert '-Log="$HOME"/swarm-builds/jam/slot-0/Saved/UnrealBuildTool/UBT.log' in script
    assert "-MaxParallelActions=6" in script


def test_remote_build_keeps_absolute_paths(tmp_path):
    proj = _uproject(tmp_path / "jam", name="Jam")
    cmd = unreal_remote.remote_build_command(
        "ubuild@box", unreal_remote._remote_path("/opt/UE_5.8", ""),
        unreal_remote._remote_path("/srv/builds/jam/slot-0", ""), proj, unreal.find_uproject(proj))
    assert cmd[-1].startswith("/opt/UE_5.8/Engine/Build/BatchFiles/Linux/Build.sh ")
    assert "-Project=/srv/builds/jam/slot-0/Jam.uproject" in cmd[-1]
    assert "-Log=/srv/builds/jam/slot-0/Saved/UnrealBuildTool/UBT.log" in cmd[-1]


def test_remote_build_prepares_syncs_then_builds(tmp_path):
    proj = _uproject(tmp_path / "jam")
    run = MagicMock(return_value=_ok("Result: Succeeded"))
    result = unreal_remote.build("jam", proj, unreal.find_uproject(proj), host="ubuild@box",
                                 lock_dir=tmp_path / "locks", run=run)
    assert result.returncode == 0
    steps = [c.args[0] for c in run.call_args_list]
    assert steps[0][0] == "ssh" and "mkdir -p" in steps[0][-1]
    assert steps[1][0] == "rsync"
    assert steps[2][0] == "ssh" and "Build.sh" in steps[2][-1]


def test_failed_sync_raises_remote_unavailable(tmp_path):
    proj = _uproject(tmp_path / "jam")
    run = MagicMock(side_effect=[_ok(), MagicMock(returncode=12, stdout="", stderr="connection reset")])
    with pytest.raises(unreal_remote.RemoteUnavailable, match="connection reset"):
        unreal_remote.build("jam", proj, unreal.find_uproject(proj), host="ubuild@box",
                            lock_dir=tmp_path / "locks", run=run)


def test_validation_uses_remote_worker_when_reachable(monkeypatch):
    _uproject(orchestrator.WORKSPACE / "jam")
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_HOST", "ubuild@box")
    _task("t1", "jam")
    remote_log = BUILD_LOG.replace("/w/.wt-abc/", "/home/ubuild/swarm-builds/jam/slot-0/")
    with patch.object(unreal_remote, "is_available", return_value=True), \
         patch.object(unreal_remote, "build", return_value=MagicMock(returncode=6, stdout=remote_log, stderr="")) as build, \
         patch.object(unreal, "resolve_engine_root") as local_engine:
        failed, err = validation._post_task_validation_in_worktree("jam", "t1")
    build.assert_called_once()
    local_engine.assert_not_called()
    assert failed and "JamCharacter.cpp:42:10: error" in err
    # Same signatures as a local build: baselines work across machines.
    assert validation._extract_error_signatures(remote_log, "unreal") == \
        validation._extract_error_signatures(BUILD_LOG, "unreal")


def test_validation_falls_back_to_local_when_worker_unreachable(tmp_path, monkeypatch):
    _uproject(orchestrator.WORKSPACE / "jam")
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_HOST", "ubuild@box")
    monkeypatch.setattr(orchestrator, "UNREAL_ENGINE_PATH", str(_engine(tmp_path / "UE_5.8")))
    _task("t1", "jam")
    with patch.object(unreal_remote, "is_available", return_value=False), \
         patch("subprocess.run", return_value=_ok("Result: Succeeded")) as run:
        assert validation._post_task_validation_in_worktree("jam", "t1") == (False, "")
    assert "Build.sh" in run.call_args.args[0][0]


def test_validation_falls_back_to_local_when_sync_fails(tmp_path, monkeypatch):
    _uproject(orchestrator.WORKSPACE / "jam")
    monkeypatch.setattr(orchestrator, "UNREAL_BUILD_HOST", "ubuild@box")
    monkeypatch.setattr(orchestrator, "UNREAL_ENGINE_PATH", str(_engine(tmp_path / "UE_5.8")))
    _task("t1", "jam")
    with patch.object(unreal_remote, "is_available", return_value=True), \
         patch.object(unreal_remote, "build", side_effect=unreal_remote.RemoteUnavailable("rsync died")), \
         patch("subprocess.run", return_value=_ok("Result: Succeeded")):
        assert validation._post_task_validation_in_worktree("jam", "t1") == (False, "")


@pytest.mark.parametrize("key", ["", "linux"])
def test_builds_run_side_by_side(tmp_path, key):
    proj = _uproject(tmp_path / "p")
    uproject = unreal.find_uproject(proj)
    cmd = unreal.build_command(tmp_path / "UE", proj, uproject, key=key)
    assert "-NoMutex" in cmd and "-WaitMutex" not in cmd
    assert "-NoUBA" in cmd
    assert f"-Log={proj / 'Saved' / 'UnrealBuildTool' / 'UBT.log'}" in cmd


# --- leftover crash reporter windows -------------------------------------------

def _crash_client(kind, project, pid):
    return f"/UE Root/CrashReportClient.app/Contents/MacOS/CrashReportClient /Saved/Crashes/{kind}Report-UE-{project}-pid-{pid}-AB12CD/"


def test_old_crash_reporters_of_swarm_projects_are_reaped():
    clients = {
        701: _crash_client("Crash", "LanternKeeper", 11),   # ours, old
        702: _crash_client("Ensure", "lanternkeeper", 12),  # ours, old (ensure, other case)
        703: _crash_client("Crash", "LanternKeeper", 13),   # ours, still fresh
        704: _crash_client("Crash", "SomeoneElsesGame", 14),  # the operator's own project
        705: "/UE Root/CrashReportClient.app/Contents/MacOS/CrashReportClient -Unattended",  # no folder
        706: _crash_client("Crash", "LanternKeeper", 15),   # gone before we looked
    }
    ages = {701: 3600.0, 702: 601.0, 703: 30.0, 704: 9999.0, 705: 9999.0, 706: None}
    killed = []
    reaped = unreal.reap_crash_reporters({"LanternKeeper"}, 600, processes=lambda: clients,
                                         age=ages.get, kill=lambda pid, sig: killed.append(pid))
    assert reaped == killed == [701, 702]


def test_crash_reporter_reaping_is_off_without_projects_or_a_threshold():
    clients = {701: _crash_client("Crash", "LanternKeeper", 11)}
    def kill(pid, sig):
        raise AssertionError("nothing may be killed")
    assert unreal.reap_crash_reporters(set(), 600, processes=lambda: clients, age=lambda p: 9e9, kill=kill) == []
    assert unreal.reap_crash_reporters({"LanternKeeper"}, 0, processes=lambda: clients, age=lambda p: 9e9, kill=kill) == []


def test_monitor_reaps_only_for_unreal_projects_in_the_workspace(tmp_path):
    (tmp_path / "lantern").mkdir()
    (tmp_path / "lantern" / "LanternKeeper.uproject").write_text("{}")
    (tmp_path / "godot-game").mkdir()
    clients = {701: _crash_client("Crash", "LanternKeeper", 11), 702: _crash_client("Crash", "godot-game", 12)}
    killed = []
    kw = dict(processes=lambda: clients, age=lambda pid: 3600.0, kill=lambda pid, sig: killed.append(pid))
    assert unreal.reap_project_crash_reporters(tmp_path, ["lantern", "godot-game", "missing"], 10, **kw) == [701]
    assert unreal.reap_project_crash_reporters(tmp_path, ["lantern"], 0, **kw) == []
    assert unreal.reap_project_crash_reporters(tmp_path, ["lantern"], 61, **kw) == []
    assert killed == [701]
