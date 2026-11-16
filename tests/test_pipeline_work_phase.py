import json
import subprocess
import pytest
from unittest.mock import patch
from swarm.pipeline import TaskState, run_pipeline, register_phase, Phase, PHASE_REGISTRY
from swarm.phases.work import WorkPhase, _build_work_prompt


def test_visual_tasks_get_pipeline_vision_guidance():
    state = TaskState(
        task_id="art-1",
        task_type="art_pass",
        project="game",
        description="Improve sprites",
        project_path="/tmp/game",
    )

    prompt = _build_work_prompt(state)

    assert "TASK-TYPE WORK PROFILE" in prompt
    assert "YOU ARE AN ASSET-INTEGRATION AGENT" in prompt
    assert "vision_query" in prompt
    assert "3-screenshot budget" in prompt
    assert "WORK_COMPLETE" in prompt
    assert "TASK_COMPLETE" not in prompt
    assert "<< project >>" not in prompt
    assert "<< project_path >>" not in prompt
    assert "/tmp/game" in prompt


def test_non_visual_tasks_do_not_get_pipeline_vision_requirement():
    state = TaskState(
        task_id="feature-1",
        task_type="feature",
        project="game",
        description="Add scoring",
        project_path="/tmp/game",
    )

    prompt = _build_work_prompt(state)

    # "feature" is not a visual task type, so it must never get the
    # art_pass/polish visual-verification fallback text.
    assert "VISUAL VERIFICATION REQUIRED" not in prompt
    # _WORK_PROFILE_TASK_TYPES was deliberately expanded to include
    # feature/bug/refactor (commit 17412e8d) so every task type gets its own
    # contract from prompts/<type>.yaml -- feature.yaml exists, so a
    # TASK-TYPE WORK PROFILE section is expected here now.
    assert "TASK-TYPE WORK PROFILE" in prompt


def test_polish_task_gets_pipeline_ux_profile():
    state = TaskState(
        task_id="polish-1",
        task_type="polish",
        project="game",
        description="Improve menu feedback",
        project_path="/tmp/game",
    )

    prompt = _build_work_prompt(state)

    assert "TASK-TYPE WORK PROFILE" in prompt
    assert "UI/UX integrity" in prompt
    assert "screen transitions, button feedback, menu flow" in prompt
    assert "VISUAL VERIFICATION WORKFLOW" in prompt
    assert "WORK_COMPLETE" in prompt
    assert "TASK_COMPLETE" not in prompt
    assert "<< description >>" not in prompt
    assert "Improve menu feedback" in prompt


def test_work_loop_limit_can_be_overridden(tmp_path):
    state = TaskState(
        task_id="art-override",
        task_type="art_pass",
        project="game",
        description="Improve sprites",
        project_path=str(tmp_path),
        workspace=str(tmp_path),
    )

    with patch("swarm.phases.work.call_llm", return_value=("continue", {}, [])) as call_llm:
        phase = WorkPhase(config={"phase_loop_limits": {"work": 3}})
        result = phase.run(state)

    assert result.failed is True
    assert result.phase_loops["work"] == 3
    assert result.work_report["loops_used"] == 3
    assert call_llm.call_count == 3


# ===========================================================================
# Roadmap #8 (M4) — work-phase adaptive routing opt-in
# ===========================================================================

def test_work_phase_default_config_uses_fixed_provider_for_every_loop(tmp_path):
    """No model_policy entry -> zero behavior change: one fixed provider for
    the whole loop, even when tool calls are read-only."""
    state = TaskState(
        task_id="feature-fixed",
        task_type="feature",
        project="unconfigured-project",
        description="Add scoring",
        project_path=str(tmp_path),
        workspace=str(tmp_path),
    )
    responses = [
        ('[TOOL_CALL]{"tool": "read_file", "args": {"path": "a.txt"}}[/TOOL_CALL]', {}, []),
        ('[TOOL_CALL]{"tool": "read_file", "args": {"path": "b.txt"}}[/TOOL_CALL]', {}, []),
        ("WORK_COMPLETE", {}, []),
    ]

    with patch("swarm.phases.work.call_llm", side_effect=responses) as call_llm:
        phase = WorkPhase(config={
            "work_provider": "minimax",
            "loop_model_routing": {"enabled": True, "fast_provider": "athena", "strong_provider": "minimax"},
        })
        phase.run(state)

    providers_used = [c.kwargs["provider"] for c in call_llm.call_args_list]
    assert providers_used == ["minimax", "minimax", "minimax"]


def test_work_phase_adaptive_opt_in_switches_provider_per_loop(tmp_path):
    """Explicit model_policy opt-in enables per-loop tool-lookahead routing
    inside the work phase's internal loop -- the new M4 capability."""
    state = TaskState(
        task_id="feature-adaptive",
        task_type="feature",
        project="adaptive-project",
        description="Add scoring",
        project_path=str(tmp_path),
        workspace=str(tmp_path),
    )
    responses = [
        ('[TOOL_CALL]{"tool": "read_file", "args": {"path": "a.txt"}}[/TOOL_CALL]', {}, []),
        ('[TOOL_CALL]{"tool": "read_file", "args": {"path": "b.txt"}}[/TOOL_CALL]', {}, []),
        ("WORK_COMPLETE", {}, []),
    ]

    config = {
        "work_provider": "minimax",
        "loop_model_routing": {"enabled": True, "fast_provider": "athena", "strong_provider": "minimax"},
        "model_policy": {
            "projects": {
                "adaptive-project": {
                    "feature": {"work": {"normal": {"tier": "either", "adaptive": True}}}
                }
            }
        },
    }

    with patch("swarm.phases.work.call_llm", side_effect=responses) as call_llm:
        phase = WorkPhase(config=config)
        result = phase.run(state)

    providers_used = [c.kwargs["provider"] for c in call_llm.call_args_list]
    # loop 1: no prior signal, first-loop intent-setting -> strong.
    # loop 2 & 3: prior loop's tool was a pure read -> dip to fast.
    assert providers_used == ["minimax", "athena", "athena"]
    assert result.work_report["tier_stats"] == {"cheap_loops": 2, "strong_loops": 1, "default_loops": 0}


def test_work_phase_adaptive_opt_in_still_forces_strong_on_write(tmp_path):
    """SAFETY: even with adaptive routing opted in, a write/commit tool call
    must still force the strong provider -- this is the same tool-lookahead
    safety net proven in test_model_routing.py, exercised end-to-end here.

    Uses task_type="feature" (not in legacy STRONG_TASK_TYPES) so the strong
    routing on loop 3 is demonstrably driven by the write_file tool signal,
    not by task-type membership.

    This exercises the REAL, unmocked tool-dispatch path (only call_llm is
    mocked) -- git_commit() genuinely runs `git add -A && git commit` via
    swarm.tools.shell.run(). tmp_path must therefore be a real, isolated git
    repo, or that call resolves its cwd via swarm.tools._shared and can hit
    whatever the test process's actual cwd is. See tests/conftest.py's
    `_isolate_tools_shared_cwd` fixture for the safety-net default; this
    still needs its own real (but isolated) repo for the commit to succeed.
    """
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=tmp_path, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, capture_output=True)
    (tmp_path / "README.md").write_text("placeholder\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=tmp_path, capture_output=True)

    state = TaskState(
        task_id="feature-adaptive-write",
        task_type="feature",
        project="adaptive-project",
        description="Add scoring",
        project_path=str(tmp_path),
        workspace=str(tmp_path),
    )
    responses = [
        ('[TOOL_CALL]{"tool": "read_file", "args": {"path": "a.txt"}}[/TOOL_CALL]', {}, []),
        ('[TOOL_CALL]{"tool": "write_file", "args": {"path": "a.txt", "content": "x"}}[/TOOL_CALL]', {}, []),
        ('[TOOL_CALL]{"tool": "git_commit", "args": {"message": "add scoring"}}[/TOOL_CALL]', {}, []),
        ("WORK_COMPLETE", {}, []),
    ]

    config = {
        "work_provider": "minimax",
        "loop_model_routing": {"enabled": True, "fast_provider": "athena", "strong_provider": "minimax"},
        "model_policy": {
            "projects": {
                "adaptive-project": {
                    "feature": {"work": {"normal": {"tier": "either", "adaptive": True}}}
                }
            }
        },
    }

    with patch("swarm.phases.work.call_llm", side_effect=responses) as call_llm:
        phase = WorkPhase(config=config)
        phase.run(state)

    providers_used = [c.kwargs["provider"] for c in call_llm.call_args_list]
    # loop 1: first-loop intent-setting -> strong.
    # loop 2: prior tool (read_file) was read-only -> dip to fast.
    # loop 3: prior tool (write_file) is a STRONG_TOOL -> force strong,
    #         regardless of the "either" tier ceiling and non-strong task type.
    assert providers_used == ["minimax", "athena", "minimax", "minimax"]


# ===========================================================================
# WS1 — Validation repair loop
# ===========================================================================

def _make_state(tmp_path, **kwargs):
    return TaskState(
        task_id="task-ws1",
        task_type="feature",
        project="proj",
        description="Add feature X",
        project_path=str(tmp_path),
        workspace=str(tmp_path),
        **kwargs,
    )


class TestValidationRepairPrompt:
    """Work prompt includes validation failure context on repair attempts."""

    def test_no_repair_context_on_first_attempt(self, tmp_path):
        state = _make_state(tmp_path)
        prompt = _build_work_prompt(state)
        assert "VALIDATION REPAIR" not in prompt

    def test_repair_context_injected_on_repair_attempt(self, tmp_path):
        state = _make_state(tmp_path)
        state.repair_attempts = 1
        state.validation = {"passed": False, "errors": ["script.gd:10 - Parse error: Expected 'end of file'"]}
        prompt = _build_work_prompt(state)
        assert "VALIDATION REPAIR" in prompt
        assert "attempt 1" in prompt
        assert "Parse error" in prompt

    def test_repair_context_not_injected_when_validation_passed(self, tmp_path):
        state = _make_state(tmp_path)
        state.repair_attempts = 1
        state.validation = {"passed": True, "errors": []}
        prompt = _build_work_prompt(state)
        assert "VALIDATION REPAIR" not in prompt

    def test_repair_error_text_is_truncated(self, tmp_path):
        state = _make_state(tmp_path)
        state.repair_attempts = 1
        state.validation = {"passed": False, "errors": ["x" * 5000]}
        prompt = _build_work_prompt(state)
        # error text is capped at 2000 chars
        assert "x" * 2001 not in prompt
        assert "VALIDATION REPAIR" in prompt


class TestValidationRepairLoop:
    """run_pipeline retries work+validate on validation failure before giving up."""

    def _register_phases(self, work_calls, validate_results):
        """Register mock work + validate phases. work_calls tracks invocations.
        validate_results is a list of (passed: bool) in call order."""
        validate_iter = iter(validate_results)

        @register_phase
        class _MockWork(Phase):
            name = "_ws1_work"
            def run(self, state):
                work_calls.append(state.repair_attempts)
                state.work_report = {"loops_used": 5}
                return state

        @register_phase
        class _MockValidate(Phase):
            name = "_ws1_validate"
            def run(self, state):
                passed = next(validate_iter, False)
                if not passed:
                    state.validation = {"passed": False, "errors": ["script error"]}
                    state.errors.append("validate: validation failed")
                    state.failed = True
                else:
                    state.validation = {"passed": True, "errors": []}
                return state

        return _MockWork, _MockValidate

    def teardown_method(self):
        PHASE_REGISTRY.pop("_ws1_work", None)
        PHASE_REGISTRY.pop("_ws1_validate", None)

    def test_repair_not_triggered_on_success(self, tmp_path):
        calls = []
        self._register_phases(calls, [True])
        state = _make_state(tmp_path)
        final = run_pipeline(
            ["_ws1_work", "_ws1_validate"],
            state,
            config={"data_dir": tmp_path, "max_repair_attempts": 1},
            log_fn=lambda _: None,
        )
        assert final.failed is False
        assert final.repair_attempts == 0
        assert len(calls) == 1  # work ran once

    def test_repair_triggered_on_first_validation_failure(self, tmp_path):
        calls = []
        # first validate fails, repair validate passes
        self._register_phases(calls, [False, True])
        state = _make_state(tmp_path)
        final = run_pipeline(
            ["_ws1_work", "_ws1_validate"],
            state,
            config={"data_dir": tmp_path, "max_repair_attempts": 1},
            log_fn=lambda _: None,
        )
        assert final.failed is False
        assert final.repair_attempts == 1
        assert len(calls) == 2  # work ran twice (original + repair)

    def test_repair_exhausted_sets_failed(self, tmp_path):
        calls = []
        # all validates fail
        self._register_phases(calls, [False, False])
        state = _make_state(tmp_path)
        final = run_pipeline(
            ["_ws1_work", "_ws1_validate"],
            state,
            config={"data_dir": tmp_path, "max_repair_attempts": 1},
            log_fn=lambda _: None,
        )
        assert final.failed is True
        assert final.repair_attempts == 1
        assert len(calls) == 2

    def test_repair_attempts_zero_skips_repair(self, tmp_path):
        calls = []
        self._register_phases(calls, [False])
        state = _make_state(tmp_path)
        final = run_pipeline(
            ["_ws1_work", "_ws1_validate"],
            state,
            config={"data_dir": tmp_path, "max_repair_attempts": 0},
            log_fn=lambda _: None,
        )
        assert final.failed is True
        assert final.repair_attempts == 0
        assert len(calls) == 1  # work ran only once, no repair

    def test_repair_count_in_artifact(self, tmp_path):
        calls = []
        self._register_phases(calls, [False, True])
        state = _make_state(tmp_path)
        state.task_id = "task-repair-artifact"
        run_pipeline(
            ["_ws1_work", "_ws1_validate"],
            state,
            config={"data_dir": tmp_path, "max_repair_attempts": 1},
            log_fn=lambda _: None,
        )
        # Check artifact written during repair contains repair count
        artifacts = list(tmp_path.glob("agent_task-repair-artifact_repair_*.json"))
        assert artifacts, "No repair artifacts written"
        data = json.loads(artifacts[0].read_text())
        assert data["repair_attempts"] == 1


# ===========================================================================
# naj.15 -- operator hints reach pipeline agents
# ===========================================================================

def test_work_phase_injects_operator_hint_once(tmp_path, monkeypatch):
    import swarm.agent_runtime as rt
    monkeypatch.setattr(rt, "DATA_DIR", tmp_path)
    monkeypatch.setattr(rt, "TASK_ID", "hinted-task")
    hint_file = tmp_path / "agent_hinted-task.hint"
    hint_file.write_text("stop probing navmesh; commit the map")
    state = TaskState(task_id="hinted-task", task_type="feature", project="game",
                      description="x", project_path=str(tmp_path), workspace=str(tmp_path))

    seen = []
    def fake_llm(*args, **kwargs):
        msgs = kwargs.get("messages") or next(a for a in args if isinstance(a, list))
        seen.append([m["content"] for m in msgs if "[OPERATOR HINT]" in str(m.get("content"))])
        return ("continue", {}, [])

    with patch("swarm.phases.work.call_llm", side_effect=fake_llm):
        WorkPhase(config={"phase_loop_limits": {"work": 2}}).run(state)

    assert not hint_file.exists()
    assert len(seen[0]) == 1 and "stop probing navmesh" in seen[0][0]
    assert len(seen[1]) == 1  # kept in history, not injected twice


def test_loop_limit_continuation_inherits_worktree_and_priority(tmp_path, monkeypatch):
    """work.py read these from swarm.runtime_config, which has none of them, so
    every pipeline continuation got a fresh worktree (losing its predecessor's
    uncommitted work) and default priority (lantern-keeper t64, 2026-11-04)."""
    import swarm.agent_runtime as rt
    monkeypatch.setattr(rt, "PROJECT_PATH_OVERRIDE", str(tmp_path / ".wt-game-abcd1234"), raising=False)
    monkeypatch.setattr(rt, "WORKTREE_BRANCH", "agent/abcd1234", raising=False)
    monkeypatch.setattr(rt, "TASK_PRIORITY", 80, raising=False)
    state = TaskState(task_id="t64", task_type="feature", project="game", description="x",
                      project_path=str(tmp_path), workspace=str(tmp_path))
    with patch("swarm.phases.work.call_llm", return_value=("continue", {}, [])), \
         patch("swarm.phases.work.spawn_continuation_task") as spawn:
        WorkPhase(config={"phase_loop_limits": {"work": 2}}).run(state)
    kw = spawn.call_args.kwargs
    assert kw["project_path_override"] == str(tmp_path / ".wt-game-abcd1234")
    assert kw["worktree_branch"] == "agent/abcd1234"
    assert kw["priority"] == 80


def test_continuation_check_uses_the_live_managed_list():
    """A project added after the agent spawned is missing from its baked
    MANAGED_PROJECTS; the controller's current config is what counts."""
    import json as _json
    from swarm import agent_loop_helpers as h

    class _Resp:
        def __init__(self, body): self.b = _json.dumps(body).encode()
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    with patch("urllib.request.urlopen", return_value=_Resp({"managed_projects": ["lantern-keeper", "ue-graph-lab"]})):
        assert h.project_is_unmanaged("ue-graph-lab", ["lantern-keeper"]) is False
    with patch("urllib.request.urlopen", return_value=_Resp({"managed_projects": ["lantern-keeper"]})):
        assert h.project_is_unmanaged("ue-graph-lab", ["lantern-keeper", "ue-graph-lab"]) is True
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        assert h.project_is_unmanaged("ue-graph-lab", ["lantern-keeper"]) is True  # fall back to the copy
        assert h.project_is_unmanaged("x", []) is False


def test_work_phase_injects_progress_check_when_rereading(tmp_path):
    state = TaskState(task_id="t-pc", task_type="feature", project="game", description="x",
                      project_path=str(tmp_path), workspace=str(tmp_path))
    n = {"i": 0}
    seen_prompts = []

    def fake_llm(*args, **kwargs):
        msgs = kwargs.get("messages") or next(a for a in args if isinstance(a, list))
        seen_prompts.extend(m["content"] for m in msgs if "[PROGRESS CHECK]" in str(m.get("content")))
        n["i"] += 1
        path = "a.cpp" if n["i"] % 2 else "b.cpp"
        return (f'[TOOL_CALL]{{"tool": "read_file", "args": {{"path": "{path}"}}}}[/TOOL_CALL]', {}, [])

    logs = []
    with patch("swarm.phases.work.call_llm", side_effect=fake_llm), \
         patch("swarm.phases.work.execute_tool", return_value={"ok": True, "content": "same"}):
        phase = WorkPhase(config={"phase_loop_limits": {"work": 40}})
        phase.log = logs.append
        phase.run(state)
    assert seen_prompts, "progress check never reached the model"
    assert any("[Mechanism] progress_check fired" in l for l in logs)
    assert any(l.startswith("[MechanismSummary]") for l in logs)


def test_attempt_notes_are_recorded_on_the_task():
    from swarm import agent_loop_helpers as h
    conv = [{"role": "user", "content": "TASK"}, {"role": "assistant", "content": "tried A, it failed"}]
    patched = {}
    with patch.object(h, "call_llm", return_value=("- ESTABLISHED: A fails because X", {}, None)), \
         patch("swarm.runtime_helpers._api_get_json", return_value={"task": {"attempts": 1, "metadata": {"k": 1}}}), \
         patch("swarm.runtime_helpers._api_patch_json", side_effect=lambda path, body: patched.update(body) or {}):
        notes = h.record_attempt_notes(conv, "t1", log_fn=lambda _m: None)
    assert "A fails because X" in notes
    assert patched["metadata"]["k"] == 1
    assert patched["metadata"]["attempt_notes"] == [{"attempt": 2, "notes": "- ESTABLISHED: A fails because X"}]


# --- tool results in the prompt (format_tool_result) ---------------------------

from swarm.pipeline import TOOL_RESULT_LIMIT, format_tool_result


def test_short_tool_results_reach_the_prompt_unchanged():
    result = {"stdout": "hello", "ok": True, "error": ""}
    assert format_tool_result(result) == json.dumps(result)
    assert format_tool_result("plain text") == "plain text"


def test_an_error_after_a_long_output_field_is_not_cut_off():
    result = {"ok": False, "stdout": "compiling...\n" * 2000,
              "stderr": "Game.cpp(41): error C2065: 'Hp': undeclared identifier"}
    assert "C2065" not in json.dumps(result)[:TOOL_RESULT_LIMIT]  # the old prefix cut
    text = format_tool_result(result)
    assert len(text) <= TOOL_RESULT_LIMIT
    assert "C2065" in text and '"ok": false' in text
    assert text.index("C2065") < text.index("compiling")  # status fields first
    assert "chars omitted" in text


def test_the_end_of_a_long_output_survives_as_well_as_the_start():
    log = "start of build\n" + "noise line\n" * 3000 + "FAILED: 3 errors, see above"
    for result in ({"ok": True, "output": log}, log):
        text = format_tool_result(result)
        assert len(text) <= TOOL_RESULT_LIMIT
        assert "start of build" in text and "FAILED: 3 errors" in text


def test_long_non_text_fields_still_fit_the_limit():
    text = format_tool_result({"files": [f"Source/File{i}.cpp" for i in range(2000)], "error": "too many"})
    assert len(text) <= TOOL_RESULT_LIMIT and text.startswith('{"error": "too many"')


@pytest.mark.parametrize("phase", ["diagnose", "plan", "scout", "work"])
def test_every_tool_running_phase_uses_the_formatter(phase):
    import importlib
    import inspect
    source = inspect.getsource(importlib.import_module(f"swarm.phases.{phase}"))
    assert "format_tool_result(result)" in source and "[:4000]" not in source
