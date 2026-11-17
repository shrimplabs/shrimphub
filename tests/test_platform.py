import json
from pathlib import Path
from unittest.mock import patch

import swarm.platform as platform_mod
import swarm.qa_tools as qa_tools


def test_project_venv_executable_prefers_windows_scripts(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_mod, "is_windows", lambda: True)
    exe = tmp_path / ".venv" / "Scripts" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")

    result = platform_mod.project_venv_executable(tmp_path, "python")

    assert result == exe


def test_project_venv_executable_prefers_unix_bin(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_mod, "is_windows", lambda: False)
    exe = tmp_path / ".venv" / "bin" / "pytest"
    exe.parent.mkdir(parents=True)
    exe.write_text("")

    result = platform_mod.project_venv_executable(tmp_path, "pytest")

    assert result == exe


def test_popen_session_kwargs_isolates_windows_process_group(monkeypatch):
    monkeypatch.setattr(platform_mod, "is_windows", lambda: True)
    monkeypatch.setattr(platform_mod.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)

    assert platform_mod.popen_session_kwargs() == {"creationflags": 512}


def test_popen_session_kwargs_isolates_unix_session(monkeypatch):
    monkeypatch.setattr(platform_mod, "is_windows", lambda: False)
    monkeypatch.setattr(platform_mod.os, "setsid", lambda: None, raising=False)

    result = platform_mod.popen_session_kwargs()

    assert result["preexec_fn"] is platform_mod.os.setsid


def test_godot_binary_available_accepts_path_lookup(monkeypatch):
    monkeypatch.setattr(platform_mod.shutil, "which", lambda name: "/usr/bin/godot" if name == "godot" else None)

    assert platform_mod.godot_binary_available("godot") is True


def test_godot_binary_available_rejects_directory(tmp_path):
    godot_dir = tmp_path / "Godot_v4.6.2-stable_win64"
    godot_dir.mkdir()

    assert platform_mod.godot_binary_available(str(godot_dir)) is False


def test_resolve_godot_binary_expands_windows_godot_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_mod, "is_windows", lambda: True)
    monkeypatch.setattr(platform_mod, "is_macos", lambda: False)
    monkeypatch.setattr(platform_mod.shutil, "which", lambda name: None)
    godot_dir = tmp_path / "Godot_v4.6.2-stable_win64"
    godot_dir.mkdir()
    godot_exe = godot_dir / "Godot_v4.6.2-stable_win64.exe"
    godot_exe.write_text("")
    monkeypatch.setenv("GODOT_PATH", str(godot_dir))

    assert platform_mod.resolve_godot_binary() == str(godot_exe)


def test_resolve_godot_binary_prefers_windows_console_exe(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_mod, "is_windows", lambda: True)
    monkeypatch.setattr(platform_mod, "is_macos", lambda: False)
    monkeypatch.setattr(platform_mod.shutil, "which", lambda name: None)
    godot_dir = tmp_path / "Godot_v4.6.2-stable_win64"
    godot_dir.mkdir()
    gui_exe = godot_dir / "Godot_v4.6.2-stable_win64.exe"
    console_exe = godot_dir / "Godot_v4.6.2-stable_win64_console.exe"
    gui_exe.write_text("")
    console_exe.write_text("")
    monkeypatch.setenv("GODOT_PATH", str(godot_dir))

    assert platform_mod.resolve_godot_binary() == str(console_exe)


def test_shell_quote_command_arg_quotes_windows_spaces(monkeypatch):
    monkeypatch.setattr(platform_mod, "is_windows", lambda: True)

    assert platform_mod.shell_quote_command_arg(r"C:\Program Files\Godot\Godot.exe") == r'"C:\Program Files\Godot\Godot.exe"'


def test_qa_focus_game_returns_clear_error_without_macos_automation(monkeypatch):
    monkeypatch.setattr(qa_tools, "macos_gui_automation_available", lambda: False)

    result = qa_tools.qa_focus_game()

    assert result["ok"] is False
    assert "macOS GUI automation support" in result["error"]


def test_take_screenshot_fallback_reports_platform_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(qa_tools, "is_macos", lambda: False)
    monkeypatch.setattr(qa_tools, "_project_root", lambda: str(tmp_path))
    monkeypatch.setattr(qa_tools, "_state_server_send", lambda *args, **kwargs: {"error": "not available"})

    result = qa_tools.take_screenshot("shot")

    assert result["ok"] is False
    assert "macOS screencapture" in result["error"]


def _pgrep_result(stdout):
    return type("R", (), {"stdout": stdout, "returncode": 0})()


def test_godot_processes_uses_pgrep_not_setuid_ps(monkeypatch):
    # /bin/ps is setuid; the agent seatbelt profile refuses to exec it.
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _pgrep_result(
            "101 /opt/homebrew/bin/godot --path /w/proj --resolution 1280x720\n"
            "102 /usr/bin/python3 tool.py --path /w/godot-proj\n"
            "103 /Applications/Godot.app/Contents/MacOS/Godot --headless\n"
        )

    monkeypatch.setattr(platform_mod, "is_windows", lambda: False)
    monkeypatch.setattr(platform_mod.subprocess, "run", fake_run)
    procs = platform_mod.godot_processes()
    assert [c[0] for c in calls] == ["pgrep"]
    # Only the executable name counts -- a "godot" argument is not Godot.
    assert sorted(procs) == [101, 103]
    assert procs[101].endswith("--resolution 1280x720")


def test_reap_stale_godot_only_kills_matching_project(monkeypatch, tmp_path):
    proj = tmp_path / "proj"
    other = tmp_path / "proj-other"
    link = tmp_path / "link"
    proj.mkdir()
    link.symlink_to(proj)
    monkeypatch.setattr(qa_tools, "godot_processes", lambda: {
        201: f"/opt/homebrew/bin/godot --path {proj} --resolution 1280x720",
        202: f"/opt/homebrew/bin/godot --headless {proj}",
        203: f"/opt/homebrew/bin/godot --path {other}",
        204: f"/opt/homebrew/bin/godot --path {link}/ --headless",
    })
    killed = []
    monkeypatch.setattr(qa_tools.os, "kill", lambda pid, sig: killed.append(pid))
    assert qa_tools._reap_stale_godot_for_path(str(proj)) == [201, 204]
    assert killed == [201, 204]


# --- games left behind by a finished agent ------------------------------------

def _game_registry(tmp_path, entries):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "godot_pids.json").write_text(json.dumps(entries))
    return data


def _record_kills(monkeypatch, group_leaders=()):
    """Replace every kill call qa_tools can make; no real signal is ever sent."""
    killed = []
    monkeypatch.setattr(qa_tools.os, "kill", lambda pid, sig: killed.append(("pid", pid)))
    monkeypatch.setattr(qa_tools.os, "killpg", lambda pid, sig: killed.append(("group", pid)))
    monkeypatch.setattr(qa_tools.os, "getpgid", lambda pid: pid if pid in group_leaders else 1)
    return killed


def test_registered_game_records_the_task_that_launched_it(monkeypatch, tmp_path):
    monkeypatch.setattr(qa_tools, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(qa_tools, "TASK_ID", "bug-1")
    qa_tools._register_godot_pid(301, "/w/proj", 11009)
    assert json.loads((tmp_path / "godot_pids.json").read_text())["301"]["task_id"] == "bug-1"


def test_tool_context_gives_qa_tools_the_task_id(monkeypatch, tmp_path):
    from swarm.tools._shared import ToolContext, sync_tool_context
    monkeypatch.setattr(qa_tools, "TASK_ID", "unknown")
    try:
        sync_tool_context(ToolContext(workspace=tmp_path, data_dir=str(tmp_path), task_id="qa-7"))
        assert qa_tools.TASK_ID == "qa-7"
    finally:
        sync_tool_context(ToolContext())


def test_finished_agents_games_are_killed_and_others_left_alone(monkeypatch, tmp_path):
    worktree = tmp_path / "ws" / ".wt-proj-abc"
    (worktree / "game").mkdir(parents=True)
    data = _game_registry(tmp_path, {
        "401": {"project": "/w/proj", "state_port": 11009, "task_id": "qa-1"},           # by task, own session
        "402": {"project": str(worktree / "game"), "state_port": 11011, "task_id": ""},  # bot game in the worktree
        "403": {"project": "/w/proj", "state_port": 11013, "task_id": "qa-2"},           # another agent's
        "404": {"project": str(worktree) + "-other", "state_port": 11015},               # sibling worktree
        "405": {"project": "/w/proj", "state_port": 11017, "task_id": "qa-1"},           # exited; PID reused
    })
    monkeypatch.setattr(qa_tools, "godot_processes", lambda: {402: "godot", 403: "godot", 404: "godot"})
    monkeypatch.setattr(qa_tools, "unreal_game_processes", lambda: {401: "UnrealEditor x.uproject -game -StatePort=11009"})
    killed = _record_kills(monkeypatch, group_leaders={401})

    assert qa_tools.kill_agent_games(data, "qa-1", str(worktree)) == [401, 402]
    assert killed == [("group", 401), ("pid", 402)]
    assert sorted(json.loads((data / "godot_pids.json").read_text())) == ["403", "404"]


def test_game_cleanup_without_a_worktree_never_matches_by_path(monkeypatch, tmp_path):
    data = _game_registry(tmp_path, {"501": {"project": "/w/proj", "state_port": 11009, "task_id": "qa-2"}})
    monkeypatch.setattr(qa_tools, "godot_processes", lambda: {501: "godot"})
    monkeypatch.setattr(qa_tools, "unreal_game_processes", lambda: {})
    killed = _record_kills(monkeypatch)
    assert qa_tools.kill_agent_games(data, "qa-1", "") == []
    assert qa_tools.kill_agent_games(data, "", "") == []
    assert killed == [] and "501" in json.loads((data / "godot_pids.json").read_text())
    assert qa_tools.kill_agent_games(tmp_path / "missing", "qa-1", "") == []


# --- crash reporter processes --------------------------------------------------

def test_crash_reporter_processes_match_the_binary_not_its_arguments(monkeypatch):
    client = "/Users/Shared/Epic Games/UE_5.8/Engine/Binaries/Mac/CrashReportClient.app/Contents/MacOS/CrashReportClient"
    out = (
        f"601 {client} /p/Saved/Crashes/CrashReport-UE-Jam-pid-77-ABCD/ -Unattended\n"
        "602 tail -f /p/Saved/Logs/CrashReportClient.log\n"
        "603 CrashReportClient-Mac-Shipping /p/Saved/Crashes/EnsureReport-UE-Jam-pid-78-EF01/\n"
    )
    monkeypatch.setattr(platform_mod, "is_windows", lambda: False)
    monkeypatch.setattr(platform_mod.subprocess, "run",
                        lambda cmd, **kw: type("R", (), {"stdout": out})())
    assert sorted(platform_mod.crash_reporter_processes()) == [601, 603]


def test_process_age_reads_every_ps_etime_shape(monkeypatch):
    for etime, seconds in (("00:42", 42), ("12:05", 725), ("01:02:03", 3723), ("2-01:00:00", 176400)):
        monkeypatch.setattr(platform_mod.subprocess, "run",
                            lambda cmd, _e=etime, **kw: type("R", (), {"stdout": f"  {_e}\n"})())
        assert platform_mod.process_age_seconds(1) == seconds
    monkeypatch.setattr(platform_mod.subprocess, "run", lambda cmd, **kw: type("R", (), {"stdout": ""})())
    assert platform_mod.process_age_seconds(1) is None


# -- orphaned game sweep: who owns a running game ---------------------------

def test_game_started_by_a_bot_script_belongs_to_its_agent():
    # agent 100 -> shell 110 -> python bot 120 -> godot 130
    parents = {100: 1, 110: 100, 120: 110, 130: 120}
    assert platform_mod.orphaned_game_pids({130: "godot --path /w/.wt-a"}, {100}, set(), parents) == set()


def test_game_whose_agent_is_gone_is_an_orphan():
    parents = {130: 1, 200: 1}
    assert platform_mod.orphaned_game_pids({130: "godot --path /w/.wt-a"}, {200}, set(), parents) == {130}


def test_backgrounded_game_in_a_live_agents_worktree_is_kept():
    # reparented to launchd, but its --path is a live agent's worktree
    parents = {130: 1, 200: 1}
    games = {130: "godot --path /w/.wt-a -- --state-port 11020", 140: "godot --path /w/.wt-gone"}
    parents[140] = 1
    assert platform_mod.orphaned_game_pids(games, {200}, {"/w/.wt-a/"}, parents) == {140}


def test_no_process_table_means_nothing_is_swept():
    assert platform_mod.orphaned_game_pids({130: "godot"}, {100}, set(), {}) == set()


def test_parent_loop_in_the_process_table_ends():
    parents = {130: 131, 131: 130}
    assert platform_mod.orphaned_game_pids({130: "godot"}, {100}, set(), parents) == {130}


def test_process_parents_parses_ps(monkeypatch):
    class _Out:
        stdout = "    1     0\n  100     1\n  130   100\nbad line here\n"
    monkeypatch.setattr(platform_mod.subprocess, "run", lambda *a, **k: _Out())
    assert platform_mod.process_parents() == {1: 0, 100: 1, 130: 100}
