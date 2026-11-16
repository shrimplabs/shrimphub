"""Unreal project template + wizard scaffolding."""
import json
import subprocess

import pytest

from swarm import project_kind, unreal
from swarm import unreal_template as tpl
from swarm.api_wizard import _normalize_project_type, _project_file_extensions, _scaffold_project_repo


@pytest.mark.parametrize("name,module", [
    ("jam-game", "JamGame"), ("my game 2", "MyGame2"), ("2fast", "Game2fast"),
    ("___", "Game"), ("neonDrift", "NeonDrift"),
])
def test_module_name_is_cpp_safe(name, module):
    assert tpl.module_name(name) == module


def test_render_produces_buildable_layout(tmp_path):
    written = tpl.render(tmp_path, "jam-game")
    assert "JamGame.uproject" in written and ".gitignore" in written and ".gitattributes" in written
    up = json.loads((tmp_path / "JamGame.uproject").read_text())
    assert up["EngineAssociation"] == "5.8" and up["Modules"][0]["Name"] == "JamGame"
    assert any(p["Name"] == "PythonScriptPlugin" and p["Enabled"] for p in up["Plugins"])
    assert unreal.has_cpp_source(tmp_path)
    assert unreal.editor_target(tmp_path, unreal.find_uproject(tmp_path)) == "JamGameEditor"
    assert project_kind.is_unreal(tmp_path)
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert "__MODULE__" not in f.read_text() and "__MODULE__" not in f.name
    assert "ProjectName=jam-game" in (tmp_path / "Config/DefaultGame.ini").read_text()


def test_template_ignores_build_outputs_and_preseeds_afs(tmp_path):
    tpl.render(tmp_path, "jam")
    ignore = (tmp_path / ".gitignore").read_text()
    for d in ("Binaries/", "Build/", "DerivedDataCache/", "Intermediate/", "Saved/"):
        assert d in ignore
    # The Android File Server plugin writes a random per-machine token into
    # DefaultEngine.ini on every editor run; desktop jam builds disable it.
    up = json.loads((tmp_path / "Jam.uproject").read_text())
    assert {"Name": "AndroidFileServer", "Enabled": False} in up["Plugins"]
    assert "SecurityToken" not in (tmp_path / "Config/DefaultEngine.ini").read_text()
    assert "*.uasset filter=lfs" in (tmp_path / ".gitattributes").read_text()


def test_wizard_type_and_extensions():
    for raw in ("unreal", "UE5", "unreal-engine"):
        assert _normalize_project_type(raw) == "unreal"
    assert ".cpp" in _project_file_extensions("unreal")


def test_scaffold_commits_template(tmp_path):
    proj = tmp_path / "jam-game"
    _scaffold_project_repo("jam-game", proj, "unreal", "# Jam Game\n\nA test.", {"disable_remote_repo": True})
    tracked = subprocess.run(["git", "ls-files"], cwd=proj, capture_output=True, text=True).stdout.split()
    for f in ("JamGame.uproject", "Source/JamGame/JamGame.Build.cs", "Source/JamGameEditor.Target.cs",
              ".gitignore", ".gitattributes", "Config/DefaultEngine.ini", "GAME_DESIGN.md"):
        assert f in tracked, f


def test_unreal_projects_count_as_games_for_auto_qa(tmp_path):
    tpl.render(tmp_path / "jam", "jam")
    (tmp_path / "py").mkdir()
    (tmp_path / "py" / "pyproject.toml").write_text("[project]\n")
    assert project_kind.is_game(tmp_path / "jam")
    assert not project_kind.is_game(tmp_path / "py")


def test_wizard_llm_call_caps_thinking_for_adaptive_models():
    """MiniMax-M3.1-Flash can spend all of max_tokens thinking and return no
    text; the wizard/chat call must send the provider's thinking budget."""
    from unittest.mock import MagicMock, patch
    from swarm import api_wizard
    cfg = {"llm_provider": "minimax", "project_chat_max_tokens": 65536, "llm_providers": {"minimax": {
        "base_url": "http://127.0.0.1:9/v1", "model": "MiniMax-M3.1-Flash", "format": "anthropic",
        "max_tokens": 65536, "thinking_budget": 32000, "api_key_env": "X"}}}
    sent = {}
    def fake_post(url, json=None, **kw):
        sent.update(json)
        raise RuntimeError("stop")
    import swarm_runner
    # _chat_call_llm reads providers from swarm_runner's globals, which other
    # tests mutate; pin them to this test's config.
    with patch.dict("os.environ", {"X": "k"}), patch("requests.post", side_effect=fake_post), \
            patch.object(swarm_runner, "LLM_PROVIDER", "minimax"), \
            patch.object(swarm_runner, "LLM_PROVIDERS", cfg["llm_providers"]):
        try:
            api_wizard._chat_call_llm("s", [{"role": "user", "content": "x"}], cfg)
        except Exception:
            pass
    assert sent.get("thinking") == {"type": "enabled", "budget_tokens": 32000}


def test_pipeline_work_phase_tells_unreal_agents_about_asset_tool(tmp_path):
    from swarm.pipeline import TaskState
    from swarm.phases import work

    (tmp_path / "Game.uproject").write_text("{}")
    state = TaskState(task_type="feature", project="g", project_path=str(tmp_path), description="d")
    assert work._is_unreal_state(state)
    assert "unreal_edit_assets" in work._UNREAL_WORK_ADDENDUM
    assert "game_navigation" in work._UNREAL_WORK_ADDENDUM
    section = work._build_work_profile_section(state)
    assert "Unreal Engine C++ developer" in section
    assert "unreal_edit_assets" in section

    godot = tmp_path / "godot"
    godot.mkdir()
    (godot / "project.godot").write_text("")
    gstate = TaskState(task_type="feature", project="g", project_path=str(godot), description="d")
    assert not work._is_unreal_state(gstate)
    assert "Unreal Engine C++ developer" not in work._build_work_profile_section(gstate)


@pytest.mark.parametrize("head,tracked,expected", [
    ("new", "", True),                 # committed, only untracked leftovers
    ("start", "", False),              # nothing committed this phase
    ("new", " M Source/A.cpp\n", False),  # committed, but tracked edits left
])
def test_work_complete_accepts_commit_with_untracked_leftovers(monkeypatch, head, tracked, expected):
    """lantern-keeper-t2 committed via run_command, but AGENT_KNOWLEDGE.md /
    VALIDATION_STATE.md (written by swarm tools) kept the tree 'dirty' and
    WORK_COMPLETE was refused for ~180 loops."""
    from swarm.phases import work
    out = {"git rev-parse HEAD": head + "\n", "git status --porcelain --untracked-files=no": tracked}
    monkeypatch.setattr(work, "_git_out", lambda cmd: out[cmd])
    assert work._committed_since("start") is expected
    assert work._committed_since(None) is False
