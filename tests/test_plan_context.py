"""Pipeline agents see the remaining plan (runtime_helpers._load_plan_context).

The pipeline built its own prompts and never got the legacy loop's activity
context, so integration passes built systems later tasks owned."""
import json
import sqlite3

import pytest

import swarm.agent_runtime as rt
from swarm.pipeline import TaskState
from swarm.phases import diagnose, work
from swarm.runtime_helpers import _load_plan_context


@pytest.fixture
def plan_db(tmp_path):
    db = sqlite3.connect(tmp_path / "swarm.db")
    db.execute("create table tasks (id text, project text, type text, status text, dependencies text,"
               " description text, priority int, created text)")
    rows = [
        ("t1", "done", "completed", [], "Rules header"),
        ("t2", "feature", "in_progress", ["t1"], "Implement ALanternTurret"),
        ("t3", "feature", "pending", ["me"], "Implement turret coordinator"),
        ("t14", "feature", "pending", ["t2"], "Implement `ALanternGameMode` wiring pawn and waves"),
        ("x1", "feature", "pending", [], "Other project task"),
    ]
    for i, (tid, typ, st, deps, desc) in enumerate(rows):
        db.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                   (tid, "other" if tid == "x1" else "game", typ, st, json.dumps(deps), desc, 50, f"2026-11-03T00:0{i}"))
    db.commit()
    db.close()
    rt.PROJECT, rt.DATA_DIR, rt.TASK_ID = "game", str(tmp_path), "me"
    rt.TASK_DESC, rt.TASK_METADATA = "Implement the light actor", {}
    return tmp_path


def test_lists_siblings_dependents_and_pending(plan_db):
    ctx = _load_plan_context()
    assert "In progress now" in ctx and "t2 (feature): Implement ALanternTurret" in ctx
    assert "Tasks that build on yours" in ctx and "t3: Implement turret coordinator" in ctx
    assert "t14: Implement `ALanternGameMode`" in ctx
    assert "Rules header" not in ctx          # completed
    assert "Other project task" not in ctx    # other project
    assert "INTEGRATION RULES" not in ctx


@pytest.mark.parametrize("task_id,desc,meta", [
    ("integration-game-1", "Integration: wire up recently completed features", {}),
    ("bug-1", "CONTINUATION of task integration-game-1 (hit loop limit mid-task).", {}),
    ("bug-2", "anything", {"is_integration_task": True}),
])
def test_integration_passes_get_integration_rules(plan_db, task_id, desc, meta):
    rt.TASK_ID, rt.TASK_DESC, rt.TASK_METADATA = task_id, desc, meta
    ctx = _load_plan_context()
    assert "INTEGRATION RULES" in ctx and "Never build a system that a pending task" in ctx


def test_no_db_means_no_context(tmp_path):
    rt.PROJECT, rt.DATA_DIR, rt.TASK_ID = "game", str(tmp_path), "me"
    assert _load_plan_context() == ""


def test_diagnose_and_work_prompts_render_the_plan():
    state = TaskState(task_id="me", task_type="feature", project="game", description="d",
                      project_path="/p", project_context="## Project Plan (remaining work)\n- t14: GameMode")
    assert "- t14: GameMode" in diagnose._build_diagnose_prompt(state)
    assert "- t14: GameMode" in work._build_work_prompt(state)
    assert "- t14: GameMode" in work._build_work_prompt_slim(state)
    bare = TaskState(task_id="me", task_type="feature", project="game", description="d", project_path="/p")
    assert "Project Plan" not in work._build_work_prompt(bare)


def test_a_raising_tool_returns_an_error_instead_of_killing_the_agent(monkeypatch):
    from swarm import tool_dispatch
    spec = tool_dispatch._registry_by_name()["annotate_downstream_tasks"]
    monkeypatch.setattr(spec, "handler", lambda a, ws, p: (_ for _ in ()).throw(AttributeError("boom")))
    r = tool_dispatch.execute_tool({"tool": "annotate_downstream_tasks", "args": {"findings": "x"}})
    assert r["ok"] is False and "AttributeError: boom" in r["error"]


def test_annotate_downstream_accepts_a_list_of_findings(monkeypatch):
    from swarm.tools import tasks
    seen = {}
    monkeypatch.setattr(tasks, "_fetch_all_project_tasks", lambda proj: (seen.setdefault("called", True) and [], None))
    r = tasks.annotate_downstream_tasks(["API is X", "beware Y"])
    assert seen.get("called") and r.get("error") != "findings must not be empty"


def test_continuation_of_an_integration_pass_is_still_an_integration_pass(monkeypatch):
    """Otherwise auto-integration's one-at-a-time check misses it and spawns
    a second integration pass alongside it (lantern-keeper, 2026-11-03)."""
    import swarm.agent_loop_helpers as alh
    sent = {}

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"id": "bug-1"}'

    def fake_urlopen(req, *a, **k):
        sent.update(json.loads(req.data))
        return _Resp()

    monkeypatch.setattr(alh._ur, "urlopen", fake_urlopen)
    monkeypatch.setattr(rt, "TASK_METADATA", {"is_integration_task": True})
    alh.spawn_continuation_task("integration-game-1", "bug", "Integration: wire up", "game", 85,
                                ["game"], [{"role": "assistant", "content": "x"}])
    assert sent["metadata"]["is_integration_task"] is True
    assert sent["metadata"]["continuation_of"] == "integration-game-1"
