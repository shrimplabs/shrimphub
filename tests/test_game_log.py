"""game_log: the filter, the remote fetch, the agent tool's source order, and
the blocked-call redirects that point agents at it."""
import subprocess
from types import SimpleNamespace

import pytest

from swarm import game_log, qa_tools, unreal_remote
from swarm.tools.shell import run_command

LOG = """\
[2026.11.06-22.19.10:731][  0]LogConfig: Warning: Section [Foo] missing
[2026.11.06-22.19.12:680][  0]LogShaderCompilers: Warning: Failed to delete old shader autogen file
[2026.11.06-22.19.21:562][  0]LogInit: Display: Starting game
Unable to find required SDK version 'MainVersion' for platform Win64. Check your SDK.json files
[2026.11.06-22.19.21:600][  0]LogEditorDataStorageUI: Warning: Unable to register widget factory 'X' as purpose '0' isn't registered.
[2026.11.06-22.19.21:700][  0]LogTemp: Error test: UE::UnifiedErrorTest::Empty: [Empty error]
[2026.11.06-22.19.22:001][ 10]LogCrowdFollowing: Warning: Unable to find RecastNavMesh instance while trying to create UCrowdManager instance
[2026.11.06-22.19.22:101][ 11]LogCrowdFollowing: Warning: Unable to find RecastNavMesh instance while trying to create UCrowdManager instance
[2026.11.06-22.19.23:001][ 40]LogScript: Warning: Accessed None trying to read property Lantern
[2026.11.06-22.19.24:001][ 50]LogLanternKeeper: Error: Wave 2 spawned 0 creatures
[2026.11.06-22.19.25:001][ 60]LogTemp: Display: all good
"""


def test_summarize_keeps_game_problems_drops_engine_noise():
    s = game_log.summarize(LOG)
    lines = s["problems"].splitlines()
    assert lines == [
        "LogCrowdFollowing: Warning: Unable to find RecastNavMesh instance while trying to create UCrowdManager instance  (x2)",
        "LogScript: Warning: Accessed None trying to read property Lantern",
        "LogLanternKeeper: Error: Wave 2 spawned 0 creatures",
    ]
    assert s["distinct_problems"] == 3 and s["log_lines"] == 11
    assert s["tail"].endswith("LogTemp: Display: all good")


def test_summarize_caps_long_logs():
    text = "\n".join(f"LogGame: Error: problem {i}" for i in range(500))
    s = game_log.summarize(text, max_lines=20)
    assert "more distinct lines" in s["problems"] and len(s["problems"].splitlines()) == 21


def test_fetch_game_log_tails_the_projects_qa_log():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=LOG, stderr="")
    got = unreal_remote.fetch_game_log("lantern-keeper", host="ubuild@worker", run=run)
    assert got["ok"] and got["text"] == LOG
    assert calls[0][0] == "ssh" and "ubuild@worker" in calls[0]
    assert "swarm-builds/lantern-keeper/qa/qa-game.log" in calls[0][-1]
    missing = unreal_remote.fetch_game_log(
        "x", host="h", run=lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="No such file"))
    assert not missing["ok"] and "No such file" in missing["error"]


@pytest.fixture
def agent(tmp_path, monkeypatch):
    root = tmp_path / "LanternKeeper"
    root.mkdir()
    monkeypatch.setattr(qa_tools, "_project_root", lambda: str(root))
    monkeypatch.setattr(qa_tools, "PROJECT", "lantern-keeper")
    qa_tools._last_game.clear()
    yield root
    qa_tools._last_game.clear()


def test_tool_reads_the_agents_own_local_game_first(agent, tmp_path, monkeypatch):
    log = tmp_path / "own.log"
    log.write_text(LOG)
    qa_tools._last_game.update(kind="local", log=str(log))
    monkeypatch.setenv("SWARM_UNREAL_REMOTE_QA", "1")
    monkeypatch.setattr("swarm.tools.core._api_request", lambda *a, **k: pytest.fail("no remote call"))
    got = qa_tools.game_log()
    assert got["ok"] and got["source"] == str(log) and "Wave 2 spawned 0" in got["problems"]


def test_tool_falls_back_to_the_projects_remote_qa_log(agent, monkeypatch):
    from swarm.agent_token import AGENT_TOKEN_ENV
    monkeypatch.setenv("SWARM_UNREAL_REMOTE_QA", "1")
    monkeypatch.setenv(AGENT_TOKEN_ENV, "tok")
    sent = {}

    def api(method, path, payload=None, timeout=0):
        sent.update(method=method, path=path, payload=payload)
        return {"ok": True, "source": "worker:qa-game.log", "problems": "LogX: Error: y"}
    monkeypatch.setattr("swarm.tools.core._api_request", api)
    got = qa_tools.game_log()
    assert got["problems"] == "LogX: Error: y"
    assert sent == {"method": "POST", "path": "/api/projects/lantern-keeper/qa-game", "payload": {"action": "log"}}


def test_tool_reads_saved_logs_without_a_remote_worker(agent, monkeypatch):
    monkeypatch.delenv("SWARM_UNREAL_REMOTE_QA", raising=False)
    (agent / "Saved" / "Logs").mkdir(parents=True)
    (agent / "Saved" / "Logs" / "LanternKeeper.log").write_text(LOG)
    monkeypatch.setattr(qa_tools.os.path, "basename", lambda p: "no-such-game")
    got = qa_tools.game_log()
    assert got["ok"] and got["source"].endswith("Saved/Logs/LanternKeeper.log")


@pytest.mark.parametrize("cmd,hint", [
    ("cd /wt && perl -0pi -e 's/A = 1/A = 2/' tests/playthrough_bot.py", "patch_file"),
    ("printf '{\"command\":\"state\"}\\n' | nc -w 3 127.0.0.1 11167", "game_log"),
])
def test_habit_redirects_are_refused_but_not_counted(cmd, hint, monkeypatch):
    logged = []
    monkeypatch.setattr("swarm.tools.shell.log_blocked", lambda *a, **k: logged.append(a))
    result = run_command(cmd)
    assert not result["ok"] and hint in result["error"]
    assert logged == []


def test_nc_to_another_host_is_still_a_counted_block(monkeypatch):
    logged = []
    monkeypatch.setattr("swarm.tools.shell.log_blocked", lambda *a, **k: logged.append(a))
    result = run_command("nc -vz -w 2 127.0.0.1 11045; nc -vz -w 2 ubuild@build-worker.example 11045")
    assert not result["ok"] and logged


def test_engine_config_is_readable_for_unreal_projects(tmp_path, monkeypatch):
    from swarm.tools import path_guard
    proj = tmp_path / "jam"
    proj.mkdir()
    (proj / "Jam.uproject").write_text("{}")
    engine = tmp_path / "UE_5.8"
    (engine / "Engine" / "Config").mkdir(parents=True)
    ini = engine / "Engine" / "Config" / "BaseEngine.ini"
    ini.write_text("[Core.Log]\n")
    monkeypatch.setattr(path_guard, "_project_root", lambda: str(proj))
    monkeypatch.setattr("swarm.unreal.resolve_engine_root", lambda *a, **k: engine)
    assert path_guard._is_engine_source_path(ini.resolve())
    assert not path_guard._is_engine_source_path((engine / "Engine" / "Binaries").resolve())


def test_crashes_survive_the_noise_filter():
    text = ("LogMac: Warning: some platform chatter\n"
            "LogMac: Error: appError called: Assertion failed: (Index >= 0) & (Index < ArrayNum)\n"
            "Array index out of bounds: 1 from an array of size 0\n")
    problems = game_log.summarize(text)["problems"]
    assert "appError called: Assertion failed" in problems and "Array index out of bounds" in problems
    assert "platform chatter" not in problems
