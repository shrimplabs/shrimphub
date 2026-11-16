"""The blocked exit: report_blocked (swarm-controller-csm).

An agent that cannot finish its task says so and stops. The task is held --
not completed, not failed -- until an operator releases it, and the next run
is told what was reported and what the operator answered.
"""
import json
import threading
from unittest.mock import patch

import pytest

from swarm import blocked, controller_issues, db
from swarm.pipeline import PHASE_REGISTRY, Phase, TaskState, register_phase, run_pipeline
from swarm.phases.work import WorkPhase
from swarm.tools import blocked as blocked_tool

REPORT = {"done": "regenerated the notes", "not_done": "registering the release",
          "why": "there is no publish_release tool"}


@pytest.fixture
def store(tmp_path):
    db._db_path = None
    db._initialized = False
    db._local = threading.local()
    db.init(tmp_path / "data" / "swarm.db")
    db.task_upsert({"id": "t1", "project": "p", "type": "feature", "description": "d", "priority": 50,
                    "status": "in_progress", "metadata": {"worktree_path": "/w"}, "dependencies": [],
                    "attempts": 1, "max_attempts": 3})
    yield tmp_path / "data"
    conn = getattr(db._local, "conn", None)
    if conn:
        conn.close()
        db._local.conn = None


# --- the hold -------------------------------------------------------------------

def test_a_report_holds_the_task_and_reaches_the_inbox(store):
    result = blocked.record(db, store, project="p", task_id="t1", agent_id="a1", **REPORT)
    assert result == {"ok": True, "blocked": True, "message": blocked.RECORDED_MESSAGE}
    task = db.task_get("t1")
    assert blocked.is_blocked(task)
    assert task["metadata"]["worktree_path"] == "/w"  # the rest of the metadata is kept
    report = blocked.report_by(task, "a1")
    assert (report["done"], report["not_done"], report["why"]) == tuple(REPORT.values())
    assert blocked.report_by(task, "someone-else") is None and blocked.report_by(task, "") is None
    row = controller_issues.read(store)[-1]
    assert (row["kind"], row["task_id"], row["agent_id"]) == ("blocked", "t1", "a1")
    assert row["summary"] == REPORT["why"] and "Not done: registering the release" in row["details"]


def test_a_report_needs_the_missing_part_and_the_reason(store):
    for missing in ("not_done", "why"):
        result = blocked.record(db, store, project="p", task_id="t1", **{**REPORT, missing: "  "})
        assert not result["ok"] and "call it again" in result["error"]
    assert not blocked.record(db, store, project="other", task_id="t1", **REPORT)["ok"]
    assert not blocked.record(db, store, project="p", task_id="missing", **REPORT)["ok"]
    db.task_update("t1", {"status": "completed"})
    assert "already completed" in blocked.record(db, store, project="p", task_id="t1", **REPORT)["error"]
    assert not blocked.is_blocked(db.task_get("t1")) and controller_issues.read(store) == []


def test_a_second_report_keeps_the_first(store):
    blocked.record(db, store, project="p", task_id="t1", agent_id="a1", **REPORT)
    again = blocked.record(db, store, project="p", task_id="t1", agent_id="a2", done="", not_done="x", why="y")
    assert again["ok"] and again["blocked"]
    assert db.task_get("t1")["metadata"][blocked.HOLD_KEY]["agent_id"] == "a1"
    assert len(controller_issues.read(store)) == 1


def test_release_keeps_the_report_and_the_reply_for_the_next_run(store):
    assert blocked.prompt_block(db.task_get("t1")["metadata"]) == ""
    blocked.record(db, store, project="p", task_id="t1", agent_id="a1", **REPORT)
    assert blocked.prompt_block(db.task_get("t1")["metadata"]) == ""  # nothing to say while it is held
    meta = blocked.release(db, store, "t1", reply="The tool is called register_release.")
    assert blocked.HOLD_KEY not in meta and not blocked.is_blocked(db.task_get("t1"))
    entry = meta[blocked.HISTORY_KEY][-1]
    assert entry["why"] == REPORT["why"] and entry["reply"] == "The tool is called register_release."
    assert controller_issues.read(store)[-1]["kind"] == "unblocked"
    block = blocked.prompt_block(meta)
    assert "THIS TASK WAS REPORTED BLOCKED" in block
    assert "Not done: registering the release" in block and "register_release" in block
    assert "do not build a stand-in" in block
    assert blocked.release(db, store, "missing") is None


def test_a_release_without_a_note_says_so_and_history_is_capped(store):
    for n in range(blocked.HISTORY_MAX + 2):
        blocked.record(db, store, project="p", task_id="t1", agent_id="a1", done="", not_done=f"part {n}", why="w")
        meta = blocked.release(db, store, "t1")
    assert len(meta[blocked.HISTORY_KEY]) == blocked.HISTORY_MAX
    block = blocked.prompt_block(meta)
    assert f"part {blocked.HISTORY_MAX + 1}" in block and "without a note" in block and "(nothing)" in block
    # Releasing a task that is not held changes nothing.
    assert blocked.release(db, store, "t1") == meta


def test_blocked_rows_do_not_count_against_the_controller_report_cap(store):
    for n in range(5):
        controller_issues.append(store, kind="blocked", project="p", task_id="t1", summary=f"b{n}")
    for n in range(controller_issues.MAX_PER_TASK):
        result = controller_issues.record(store, project="p", task_id="t1", summary=f"bug {n}")
        assert result == {"ok": True, "message": controller_issues.REPORTED_MESSAGE}
    assert not controller_issues.record(store, project="p", task_id="t1", summary="one more")["ok"]
    assert "report_blocked" in controller_issues.REPORTED_MESSAGE
    # A row written before kinds existed is a controller report.
    assert controller_issues.kind_of({"summary": "old"}) == "controller"


# --- the tool -------------------------------------------------------------------

def test_tool_posts_to_the_agents_own_project(monkeypatch):
    import swarm.tools.core as core
    calls = []
    monkeypatch.setattr(core, "_api_request", lambda method, path, payload=None, timeout=30:
                        calls.append((method, path, payload)) or {"ok": True, "blocked": True})
    monkeypatch.setattr(core, "PROJECT", "test-proj")
    monkeypatch.setattr(core, "TASK_ID", "t9")
    result = blocked_tool.report_blocked(**REPORT)
    assert blocked_tool.ended_run("report_blocked", result)
    assert calls == [("POST", "/api/projects/test-proj/blocked", {**REPORT, "task_id": "t9"})]
    # Nothing is posted, and the run goes on, when the report is incomplete.
    incomplete = blocked_tool.report_blocked(done="x", not_done="", why="y")
    assert not incomplete["ok"] and len(calls) == 1
    assert not blocked_tool.ended_run("report_blocked", incomplete)

    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(core, "_api_request", boom)
    failed = blocked_tool.report_blocked(**REPORT)
    assert not failed["ok"] and "once more" in failed["error"]
    assert not blocked_tool.ended_run("report_blocked", failed)


def test_only_an_accepted_report_ends_the_run():
    assert not blocked_tool.ended_run("run_command", {"ok": True, "blocked": True})
    assert not blocked_tool.ended_run("report_blocked", {"ok": True})
    assert not blocked_tool.ended_run("report_blocked", "ok")


def test_every_task_type_has_the_tool(monkeypatch):
    from swarm import tool_dispatch
    import swarm.agent_runtime as rt
    spec = tool_dispatch._registry_by_name()["report_blocked"]
    assert spec.required_args == ["not_done", "why"] and not spec.task_types
    for task_type in ("feature", "bug", "qa", "art_pass"):
        monkeypatch.setattr(rt, "TASK_TYPE", task_type)
        assert tool_dispatch._tool_authority_denial("report_blocked", dict(REPORT)) is None


def test_work_prompt_offers_the_honest_ending():
    from swarm.phases import work
    assert "- report_blocked(done, not_done, why)" in work._WORK_SYSTEM
    assert "do not build a stand-in for the missing piece" in " ".join(work._WORK_SYSTEM.split())


# --- the run ends ---------------------------------------------------------------

_CALL = '[TOOL_CALL]{"tool": "report_blocked", "args": ' + json.dumps(REPORT) + '}[/TOOL_CALL]'


def _state(tmp_path):
    return TaskState(task_id="t-b", task_type="feature", project="game", description="x",
                     project_path=str(tmp_path), workspace=str(tmp_path))


def test_work_phase_stops_at_an_accepted_report(tmp_path):
    with patch("swarm.phases.work.call_llm", return_value=(_CALL, {}, [])) as llm, \
         patch("swarm.phases.work.execute_tool", return_value={"ok": True, "blocked": True, "message": "m"}), \
         patch("swarm.phases.work.spawn_continuation_task") as spawn:
        state = WorkPhase(config={"phase_loop_limits": {"work": 5}}).run(_state(tmp_path))
    assert state.blocked and not state.failed
    assert llm.call_count == 1 and not spawn.called
    assert state.work_report["blocked"] == REPORT


def test_work_phase_carries_on_when_the_report_was_not_accepted(tmp_path):
    with patch("swarm.phases.work.call_llm", return_value=(_CALL, {}, [])) as llm, \
         patch("swarm.phases.work.execute_tool", return_value={"ok": False, "error": "could not be filed"}), \
         patch("swarm.phases.work.spawn_continuation_task"):
        state = WorkPhase(config={"phase_loop_limits": {"work": 3}}).run(_state(tmp_path))
    assert not state.blocked and llm.call_count == 3


def test_pipeline_stops_after_a_blocked_phase(tmp_path):
    ran = []

    @register_phase
    class _BlockedWork(Phase):
        name = "_blk_work"

        def run(self, state):
            ran.append("work")
            state.blocked = True
            return state

    @register_phase
    class _After(Phase):
        name = "_blk_validate"

        def run(self, state):
            ran.append("validate")
            return state

    logs = []
    try:
        state = run_pipeline(["_blk_work", "_blk_validate"], _state(tmp_path), log_fn=logs.append)
    finally:
        PHASE_REGISTRY.pop("_blk_work", None)
        PHASE_REGISTRY.pop("_blk_validate", None)
    assert ran == ["work"] and state.blocked and not state.failed
    assert "[Pipeline] Done. BLOCKED" in logs


# --- what the controller does with a blocked run ------------------------------------

@pytest.fixture
def finishing(store, tmp_path):
    import swarm.agent_finish as af
    import swarm.agent_lifecycle as lifecycle
    lifecycle.DATA_DIR = store
    lifecycle._configured = True
    lifecycle.WORKSPACE = tmp_path / "ws"
    lifecycle.LOCK_PROJECT = False
    lifecycle._project_registry = None
    db.project_upsert({"name": "p", "status": "active"})
    db.task_upsert({"id": "t2", "project": "p", "type": "feature", "description": "after", "priority": 50,
                    "status": "pending", "metadata": {}, "dependencies": ["t1"]})
    db.agent_upsert({"id": "a1", "project": "p", "task_type": "feature", "status": "active",
                     "spawned_at": "2026-01-01T00:00:00", "pid": 99999, "log_path": "", "script_path": "",
                     "task_id": "t1"})
    log = tmp_path / "agent.log"
    # The log claims completion; the hold on the task is what decides.
    log.write_text("[Agent] Task complete!\nTASK_COMPLETE\n")
    yield af, str(log)
    lifecycle._configured = False
    lifecycle._validation = None
    lifecycle._learnings = None


def _finish(af, log, worktree_result=None):
    with patch("swarm.agent_finish._finish_worktree_phase",
               return_value=worktree_result or af._WorktreeFinishResult(success=False)) as wt, \
         patch("swarm.agent_finish._capture_project_diff_stat", return_value=""), \
         patch("swarm.agent_finish._read_agent_token_usage", return_value=(0, 0, 0, 0, 0, "", "")), \
         patch("swarm.agent_finish._phase_complete_task") as complete, \
         patch("swarm.agent_finish._phase_post_completion_pipeline") as post, \
         patch("swarm.agent_recovery._handle_task_failure") as fail:
        af._finish_agent(agent_id="a1", exit_code=0, project="p", task_id="t1", script_path=None, log_path=log)
    return wt, complete, post, fail


def test_a_blocked_run_is_neither_completed_nor_failed(finishing, store):
    af, log = finishing
    blocked.record(db, store, project="p", task_id="t1", agent_id="a1", **REPORT)
    wt, complete, post, fail = _finish(af, log)
    assert not complete.called and not post.called and not fail.called
    # Nothing is merged and the worktree stays for the run after the release.
    assert wt.call_args.args[1] is False and wt.call_args.kwargs["keep_for_continuation"] is True
    task = db.task_get("t1")
    assert task["status"] == "pending" and task["attempts"] == 1
    assert blocked.is_blocked(task) and task["metadata"]["worktree_path"] == "/w"
    assert db.agent_get("a1")["status"] == "blocked"
    # Dependents keep waiting and nothing was spawned in its place.
    assert db.task_get("t2")["status"] == "pending" and db.task_get("t2")["dependencies"] == ["t1"]
    assert {t["id"] for t in db.task_get_all()} == {"t1", "t2"}


def test_another_runs_old_report_does_not_block_this_run(finishing, store):
    """Held by an earlier agent and (wrongly) run again: this run's own outcome
    stands, but the hold is still there for the operator."""
    af, log = finishing
    blocked.record(db, store, project="p", task_id="t1", agent_id="an-earlier-agent", **REPORT)
    wt, complete, post, fail = _finish(af, log, af._WorktreeFinishResult(success=True))
    assert complete.called and wt.call_args.kwargs["keep_for_continuation"] is False
    assert db.agent_get("a1")["status"] == "completed"


def test_a_blocked_task_is_never_spawned(finishing, store):
    import swarm.agent_lifecycle as lifecycle
    db.task_update("t1", {"status": "pending"})
    blocked.record(db, store, project="p", task_id="t1", agent_id="a1", **REPORT)
    db.agent_update_status("a1", "blocked")
    assert lifecycle.spawn_agent(db.task_get("t1"), lambda task: pytest.fail("script generated")) is None
    assert db.task_get("t1")["status"] == "pending"


# --- routes: the agent reports, only the operator releases ---------------------------

@pytest.fixture
def app(tmp_path):
    from tests.test_api_authz import _make_app, _seed, _teardown
    flask_app, saved = _make_app(tmp_path)
    _seed()
    yield flask_app
    _teardown(saved)


@pytest.fixture
def http(app):
    return app.test_client()


def _own():
    from swarm.agent_token import AGENT_TOKEN_HEADER
    return {AGENT_TOKEN_HEADER: "tok-own"}


def test_agent_reports_its_own_task_only(http, tmp_path):
    from tests.test_api_authz import AGENT_ID, OTHER, OWN
    r = http.post(f"/api/projects/{OWN}/blocked", headers=_own(), json={**REPORT, "task_id": "task-own-2"})
    assert r.status_code == 200 and r.get_json()["blocked"]
    # The token decides which task: a task_id in the body is ignored.
    assert blocked.report_by(db.task_get("task-own-1"), AGENT_ID)
    assert not blocked.is_blocked(db.task_get("task-own-2"))
    assert http.post(f"/api/projects/{OTHER}/blocked", headers=_own(), json=REPORT).status_code == 403
    assert not blocked.is_blocked(db.task_get("task-other-1"))
    incomplete = http.post(f"/api/projects/{OWN}/blocked", headers=_own(), json={"done": "x"})
    assert incomplete.status_code == 200 and not incomplete.get_json()["ok"]


def test_agent_cannot_lift_or_read_the_hold(http):
    from tests.test_api_authz import OWN
    http.post(f"/api/projects/{OWN}/blocked", headers=_own(), json=REPORT)
    assert http.post("/api/tasks/task-own-1/unblock", headers=_own(), json={}).status_code == 403
    assert http.patch("/api/tasks/task-own-1", headers=_own(), json={"metadata": {}}).status_code == 403
    assert http.get("/api/blocked-tasks", headers=_own()).status_code == 403
    assert http.post("/api/tasks/task-own-1/reset", headers=_own(), json={}).status_code == 200
    assert blocked.is_blocked(db.task_get("task-own-1"))
    # Other metadata can still be written as long as the report is carried over.
    meta = {**db.task_get("task-own-1")["metadata"], "note": "n"}
    assert http.patch("/api/tasks/task-own-1", headers=_own(), json={"metadata": meta}).status_code == 200


def test_operator_reads_the_report_and_releases_with_a_reply(http):
    from tests.test_api_authz import OTHER, OWN
    http.post(f"/api/projects/{OWN}/blocked", headers=_own(), json=REPORT)
    listing = http.get("/api/blocked-tasks").get_json()
    assert listing["count"] == 1 and listing["tasks"][0]["id"] == "task-own-1"
    assert listing["tasks"][0]["report"]["why"] == REPORT["why"]
    assert http.get(f"/api/blocked-tasks?project={OTHER}").get_json()["count"] == 0
    assert http.get("/api/controller-issues?kind=blocked").get_json()["count"] == 1
    assert http.get("/api/controller-issues?kind=controller").get_json()["count"] == 0

    r = http.post("/api/tasks/task-own-1/unblock", json={"reply": "Use register_release instead."})
    assert r.status_code == 200 and r.get_json()["success"]
    task = db.task_get("task-own-1")
    assert not blocked.is_blocked(task)
    assert task["metadata"][blocked.HISTORY_KEY][-1]["reply"] == "Use register_release instead."
    assert http.get("/api/blocked-tasks").get_json()["count"] == 0
    assert http.get("/api/controller-issues?kind=unblocked").get_json()["count"] == 1
    assert http.post("/api/tasks/task-own-1/unblock", json={}).status_code == 409
    assert http.post("/api/tasks/no-such-task/unblock", json={}).status_code == 404


def test_scheduler_and_manual_spawn_pass_over_a_blocked_task(app, http):
    import swarm.orchestrator as orc
    from tests.test_api_authz import OWN
    http.post(f"/api/projects/{OWN}/blocked", headers=_own(), json=REPORT)
    db.task_update("task-own-2", {"status": "completed"})
    db.task_update("task-other-1", {"status": "completed"})
    assert orc._get_next_task() is None
    r = http.post("/api/spawn", json={"task_id": "task-own-1", "force": True})
    assert r.status_code == 409 and "reported blocked" in r.get_json()["error"]
    http.post("/api/tasks/task-own-1/unblock", json={})
    assert orc._get_next_task()["id"] == "task-own-1"


# --- the run after the release ---------------------------------------------------

def test_the_next_runs_prompt_opens_with_the_report_and_the_reply(tmp_path):
    from tests.test_script_generation import _gen, _make_task
    history = [{**REPORT, "agent_id": "a1", "released_at": "2026-11-16T00:00:00+00:00",
                "reply": "Use register_release instead."}]
    source = _gen(_make_task(metadata={blocked.HISTORY_KEY: history}), workspace=tmp_path)
    assert "THIS TASK WAS REPORTED BLOCKED" in source
    assert "there is no publish_release tool" in source and "Use register_release instead." in source
    assert "THIS TASK WAS REPORTED BLOCKED" not in _gen(_make_task(), workspace=tmp_path)
