"""Unreal QA launch path (qa_tools -> SwarmQA plugin). The game is mocked."""
import json
from unittest.mock import MagicMock, patch

import pytest

from swarm import qa_tools, unreal
from swarm import unreal_template as tpl


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "jam"
    tpl.render(root, "jam")
    engine = tmp_path / "UE_5.8"
    editor = unreal.editor_binary(engine)
    editor.parent.mkdir(parents=True)
    editor.write_text("#!/bin/sh\n")
    monkeypatch.setenv("UNREAL_ENGINE_PATH", str(engine))
    monkeypatch.setattr(qa_tools, "_register_godot_pid", lambda *a: None)
    monkeypatch.setattr(qa_tools, "_deregister_godot_pid", lambda *a: None)
    monkeypatch.setattr(qa_tools, "_reap_stale_godot_for_path", lambda *a: [])
    monkeypatch.setattr(qa_tools, "_find_free_port_pair", lambda project_key=None: (11201, 11202))
    return root


def test_template_ships_swarmqa_plugin(project):
    up = json.loads((project / "Jam.uproject").read_text())
    assert {"Name": "SwarmQA", "Enabled": True} in up["Plugins"]
    assert (project / "Plugins/SwarmQA/SwarmQA.uplugin").exists()
    src = (project / "Plugins/SwarmQA/Source/SwarmQA/Private/SwarmQASubsystem.cpp").read_text()
    assert "#if UE_BUILD_SHIPPING" in src  # never exposed in shipped builds
    for cmd in ("state", "screenshot_b64", "a11y_tree", "input", "press_button", "play_macro",
                "set_time_scale", "persistent_press", "persistent_release"):
        assert f'TEXT("{cmd}")' in src, cmd


def test_plugin_says_when_the_game_is_held_at_a_checkpoint(project):
    """Same honesty rules as the Godot autoloads (docs/game_test_harness_spec.md)."""
    src = (project / "Plugins/SwarmQA/Source/SwarmQA/Private/SwarmQASubsystem.cpp").read_text()
    # state says whether the game is paused and whether the harness holds it
    assert 'SetBoolField(TEXT("paused")' in src
    assert 'SetBoolField(TEXT("in_checkpoint"), !!CheckpointCallback)' in src
    # input / play_macro / press_button at a checkpoint carry a note
    assert src.count("SwarmQA::NoteCheckpoint(Reply, SwarmQA::CheckpointInputNote)") == 2
    assert "SwarmQA::NoteCheckpoint(Reply, SwarmQA::CheckpointPressNote)" in src
    assert "harness_step" in src.split("CheckpointInputNote = TEXT(", 1)[1].split("\n", 1)[0]
    # a hidden or disabled button is still fired, and the reply says so
    assert 'TEXT("button_")' in src and 'TEXT("hidden")' in src and 'TEXT("disabled")' in src
    assert "do not file it as a game bug" in src


def test_plugin_gives_a_client_a_second_to_send_its_command(project):
    src = (project / "Plugins/SwarmQA/Source/SwarmQA/Private/SwarmQASubsystem.cpp").read_text()
    assert "constexpr double BareConnectStateAfter = 1.0;" in src
    assert "constexpr double NavCommandWait = 1.0;" in src


def test_plugin_screenshot_at_a_checkpoint_does_not_release_it(project):
    src = (project / "Plugins/SwarmQA/Source/SwarmQA/Private/SwarmQASubsystem.cpp").read_text()
    branch = src.split('TEXT("type")) == TEXT("screenshot"))', 1)[1].split("CheckpointState.Reset();", 1)[0]
    assert "HandleNav(" in branch and "bCheckpointSent = false;" in branch and "return;" in branch
    assert "CheckpointCallback" not in branch  # the action callback is not run for a picture


def test_plugin_drag_replies_after_release_and_timers_run_in_order(project):
    root = project / "Plugins/SwarmQA/Source/SwarmQA"
    src = (root / "Private/SwarmQASubsystem.cpp").read_text()
    assert "double ReplyAt = 0.0;" in (root / "Public/SwarmQASubsystem.h").read_text()
    assert "Conn.ReplyAt = Now + " in src and "SendLine(Conn.Socket, Conn.PendingReply);" in src
    assert "Due.StableSort(" in src


def test_game_command_flags(project):
    cmd = unreal.game_command(unreal.resolve_engine_root("5.8"), unreal.find_uproject(project),
                              11201, 11202, harness=True, offscreen=True)
    assert cmd[0].endswith("UnrealEditor") and "-game" in cmd
    assert "-StatePort=11201" in cmd and "-HarnessPort=11202" in cmd
    assert "-TestHarness" in cmd and "-RenderOffScreen" in cmd


def _proc():
    p = MagicMock(pid=4242, returncode=None)
    p.poll.return_value = None
    return p


def test_launch_game_routes_unreal_and_waits_for_state_server(project):
    replies = [{"error": "connection refused"}, {"level": "Entry"}, {"image_base64": "x", "width": 1280, "height": 720}]
    with patch("subprocess.Popen", return_value=_proc()) as popen, \
         patch.object(qa_tools, "_state_server_send", side_effect=replies), \
         patch("time.sleep"):
        result = qa_tools.launch_game(str(project))
    assert result["ok"] and result["engine"] == "unreal" and result["w"] == 1280
    cmd = popen.call_args.args[0]
    assert "-game" in cmd and "-StatePort=11201" in cmd and "-TestHarness" not in cmd


def test_harness_launch_uses_test_harness_offscreen(project):
    qa_tools._harness_game_process = None
    with patch("subprocess.Popen", return_value=_proc()) as popen, \
         patch.object(qa_tools, "_state_server_send", return_value={"level": "Entry"}), \
         patch("time.sleep"):
        assert qa_tools.harness_launch_game(str(project))["ok"]
    cmd = popen.call_args.args[0]
    assert "-TestHarness" in cmd and "-RenderOffScreen" in cmd
    qa_tools._harness_game_process = None


def test_launch_reports_exit_and_missing_plugin(project, tmp_path):
    dead = _proc()
    dead.poll.return_value = 1
    with patch("subprocess.Popen", return_value=dead), \
         patch.object(qa_tools, "_state_server_send", return_value={"error": "refused"}), patch("time.sleep"):
        assert "exited" in qa_tools.launch_game(str(project))["error"]
    import shutil
    shutil.rmtree(project / "Plugins")
    assert "SwarmQA" in qa_tools.launch_game(str(project))["error"]


# --- remote GPU QA (controller-run game + port tunnel) -------------------------

from swarm import unreal_remote


def _ok(stdout=""):
    return MagicMock(returncode=0, stdout=stdout, stderr="")


def test_remote_game_script_backgrounds_only_the_game():
    script = unreal_remote.remote_game_script(
        unreal_remote._remote_path("", unreal_remote.DEFAULT_ENGINE),
        unreal_remote.qa_dir(unreal_remote._remote_path("", unreal_remote.DEFAULT_WORKSPACE), "jam"),
        "Jam.uproject", 11301, 11302, harness=True)
    # "cd X && G &" backgrounds a subshell that keeps ssh's stdout open
    assert script.startswith('cd "$HOME"/swarm-builds/jam/qa || exit 1; nohup ')
    assert "< /dev/null & echo $!" in script and "> qa-game.log 2>&1" in script
    assert "-RenderOffScreen" in script and "-TestHarness" in script and "-StatePort=11301" in script


def test_tunnel_forwards_both_ports_to_loopback():
    cmd = unreal_remote.tunnel_command("ubuild@box", 11301, 11302)
    assert "-N" in cmd and "ExitOnForwardFailure=yes" in cmd
    assert "127.0.0.1:11301:127.0.0.1:11301" in cmd and "127.0.0.1:11302:127.0.0.1:11302" in cmd


def test_remote_launch_sync_build_start_tunnel_and_stop(project):
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        return _ok("4242\n") if "nohup" in cmd[-1] else _ok()
    tunnel = MagicMock()
    result = unreal_remote.launch_game("jam", project, unreal.find_uproject(project), host="ubuild@box",
                                       state_port=11301, harness_port=11302, run=run,
                                       popen=MagicMock(return_value=tunnel), ready_check=lambda: True)
    assert result["ok"] and result["remote_pid"] == 4242 and result["state_port"] == 11301
    kinds = [("rsync" if c[0] == "rsync" else c[-1].split()[0]) for c in calls]
    # Strays from before a controller restart are killed first (they held the GPU).
    assert kinds[:3] == ["pkill", "mkdir", "rsync"] and "jam/qa/Jam.uproject -game" in calls[0][-1]
    assert "Build.sh" in calls[3][-1] and "nohup" in calls[4][-1]
    calls.clear()
    assert unreal_remote.stop_game("jam", run=run)["stopped_remote_pid"] == 4242
    assert "kill 4242" in calls[0][-1]
    tunnel.terminate.assert_called_once()
    assert unreal_remote.stop_game("jam", run=run)["note"] == "No remote game running"


def test_remote_launch_reports_build_errors(project):
    def run(cmd, **kw):
        if cmd[0] == "ssh" and "Build.sh" in cmd[-1]:
            return MagicMock(returncode=6, stdout="/x/Source/Jam/A.cpp:3:1: error: boom\n", stderr="")
        return _ok()
    r = unreal_remote.launch_game("jam", project, unreal.find_uproject(project), host="ubuild@box",
                                  state_port=1, harness_port=2, run=run, popen=MagicMock(), ready_check=lambda: True)
    assert not r["ok"] and "A.cpp:3:1: error: boom" in r["error"]


def test_qa_tools_goes_remote_only_with_agent_token(project, monkeypatch):
    monkeypatch.setenv("SWARM_UNREAL_REMOTE_QA", "1")
    monkeypatch.delenv("SWARM_AGENT_TOKEN", raising=False)
    assert qa_tools._launch_unreal_remote(str(project), harness=False) is None  # shell child: local
    monkeypatch.setenv("SWARM_AGENT_TOKEN", "tok")
    reply = {"ok": True, "engine": "unreal", "state_port": 11301, "harness_port": 11302}
    with patch("swarm.tools.core._api_request", return_value=reply) as api, \
         patch.object(qa_tools, "_state_server_send", return_value={"width": 1280, "height": 720}):
        r = qa_tools.launch_game(str(project))
    assert r["ok"] and qa_tools._state_port == 11301
    assert api.call_args.args[1].endswith("/qa-game") and api.call_args.kwargs["payload"]["action"] == "launch"
    with patch("swarm.tools.core._api_request", return_value={"ok": True}) as api:
        qa_tools.kill_game()
    assert api.call_args.kwargs["payload"] == {"action": "stop", "harness": False}


def test_qa_tools_falls_back_to_local_when_controller_says_so(project, monkeypatch):
    monkeypatch.setenv("SWARM_UNREAL_REMOTE_QA", "1")
    monkeypatch.setenv("SWARM_AGENT_TOKEN", "tok")
    with patch("swarm.tools.core._api_request", return_value={"ok": False, "fallback_local": True, "error": "unreachable"}):
        assert qa_tools._launch_unreal_remote(str(project), harness=False) is None


def test_agent_token_may_launch_own_project_qa_game_only():
    from swarm import api_authz
    assert "/qa-game" in api_authz._AGENT_PROJECT_POST_SUBPATHS


def _remote_game_runner(pid):
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        return _ok(f"{pid}\n") if "nohup" in cmd[-1] else _ok()
    return run, calls


def _launch_as(project, owner, run, *, alive=lambda _t: True, wait=0.0):
    return unreal_remote.launch_game("jam", project, unreal.find_uproject(project), host="ubuild@box",
                                     state_port=1, harness_port=2, run=run, popen=MagicMock(),
                                     ready_check=lambda: True, owner=owner, owner_alive=alive,
                                     slot_wait=wait)


def test_a_second_agent_cannot_kill_the_first_agents_remote_game(project):
    run_a, _ = _remote_game_runner(111)
    assert _launch_as(project, "task-a", run_a)["ok"]
    run_b, calls_b = _remote_game_runner(222)
    busy = _launch_as(project, "task-b", run_b)
    assert not busy["ok"] and busy["busy"] and "task-a" in busy["error"]
    assert calls_b == []  # no pkill, no sync into the shared qa dir
    note = unreal_remote.stop_game("jam", run=run_b, owner="task-b")["note"]
    assert "another agent" in note and calls_b == []
    # Once A stops its game, B gets the slot.
    assert unreal_remote.stop_game("jam", run=run_a, owner="task-a")["stopped_remote_pid"] == 111
    assert _launch_as(project, "task-b", run_b)["remote_pid"] == 222
    unreal_remote.stop_game("jam", run=run_b, owner="task-b")


def test_a_dead_agents_remote_game_slot_is_reclaimed(project):
    run_a, _ = _remote_game_runner(111)
    assert _launch_as(project, "task-a", run_a)["ok"]
    run_b, calls_b = _remote_game_runner(222)
    got = _launch_as(project, "task-b", run_b, alive=lambda t: t != "task-a")
    assert got["remote_pid"] == 222 and any("kill 111" in c[-1] for c in calls_b if c[0] == "ssh")
    unreal_remote.stop_game("jam", run=run_b, owner="task-b")


def test_a_failed_remote_launch_frees_the_slot(project):
    def broken(cmd, **kw):
        if cmd[0] == "ssh" and "Build.sh" in cmd[-1]:
            return MagicMock(returncode=6, stdout="A.cpp:1:1: error: x\n", stderr="")
        return _ok()
    assert not _launch_as(project, "task-a", broken)["ok"]
    run_b, _ = _remote_game_runner(222)
    assert _launch_as(project, "task-b", run_b)["ok"]
    unreal_remote.stop_game("jam", run=run_b, owner="task-b")
