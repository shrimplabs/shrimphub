"""What was already tried on the same problem reaches the agent that comes next.

Covers swarm/task_history.py and its wiring: operator hints kept on the task,
the closing summary of a finished run, the link from a re-filed QA bug to the
earlier report, the prompt text built from them, and the research task that
runs first when a failure keeps coming back.
"""

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from swarm import db, task_history
from swarm.api_authz import AGENT_TOKEN_HEADER
from tests.test_api_authz import AGENT_ID, OWN, OTHER, _make_app, _seed, _teardown

P = "game"


@pytest.fixture()
def store(tmp_path):
    db._db_path = None
    db._initialized = False
    db._local = threading.local()
    (tmp_path / "data").mkdir()
    db.init(tmp_path / "data" / "swarm.db")
    yield db
    conn = getattr(db._local, "conn", None)
    if conn:
        conn.close()
        db._local.conn = None


@pytest.fixture()
def app(tmp_path):
    flask_app, saved = _make_app(tmp_path)
    _seed()
    yield flask_app
    _teardown(saved)


def _task(task_id, type="bug", status="completed", description="d", deps=(), project=P, created="", **meta):
    db.task_upsert({"id": task_id, "project": project, "type": type, "description": description,
                    "priority": 80, "status": status, "attempts": 0, "max_attempts": 3,
                    "dependencies": list(deps), "metadata": meta,
                    "created": created or f"2026-11-17T00:00:{len(db.task_get_by_project(project) or []):02d}"})
    return db.task_get(task_id)


def _new(task_id="new-bug", description="d", type="bug", project=P, **meta):
    return {"id": task_id, "project": project, "type": type, "description": description, "metadata": meta}


# --- operator hints ---------------------------------------------------------------

def test_an_operator_hint_is_kept_on_the_task(store):
    _task("t1", status="in_progress", keep="me")
    assert task_history.record_operator_hint(db, "t1", "  the harness is headless  ", "agent-1")
    for i in range(7):
        task_history.record_operator_hint(db, "t1", f"note {i} " + "x" * 3000)
    meta = db.task_get("t1")["metadata"]
    assert meta["keep"] == "me"
    assert len(meta["operator_hints"]) == task_history.OPERATOR_HINTS_KEEP
    assert meta["operator_hints"][-1]["message"].startswith("note 6")
    assert len(meta["operator_hints"][-1]["message"]) == task_history.HINT_CHARS
    assert not task_history.record_operator_hint(db, "no-such-task", "x")
    assert not task_history.record_operator_hint(db, "t1", "   ")


def test_hint_endpoint_keeps_an_operators_note_but_not_an_agents(app):
    http = app.test_client()
    assert http.post(f"/api/agents/{AGENT_ID}/hint", json={"message": "look at the harness log"}).json["success"]
    hints = db.task_get("task-own-1")["metadata"]["operator_hints"]
    assert [h["message"] for h in hints] == ["look at the harness log"]
    assert hints[0]["agent_id"] == AGENT_ID

    assert http.post(f"/api/agents/{AGENT_ID}/hint", json={"message": "from an agent"},
                     headers={AGENT_TOKEN_HEADER: "tok-own"}).status_code in (200, 403)
    assert [h["message"] for h in db.task_get("task-own-1")["metadata"]["operator_hints"]] == ["look at the harness log"]


# --- lineage ----------------------------------------------------------------------

def test_lineage_follows_continuations_and_lock_followups(store):
    _task("report")
    _task("cont-1", continuation_of="report")
    _task("cont-2", lock_conflict_followup_for="cont-1")
    _task("unrelated")
    assert [t["id"] for t in task_history.work_parents(db, db.task_get("cont-2"))] == ["cont-1", "report"]
    assert task_history.root_report(db, db.task_get("cont-2"))["id"] == "report"
    assert task_history.root_report(db, db.task_get("unrelated"))["id"] == "unrelated"
    assert [t["id"] for t in task_history._family(db, db.task_get("report"))] == ["report", "cont-1", "cont-2"]
    # A loop in the links ends the walk instead of spinning.
    _task("a", continuation_of="b")
    _task("b", continuation_of="a")
    assert [t["id"] for t in task_history.work_parents(db, db.task_get("a"))] == ["b"]


# --- is this a failure that was reported before? ------------------------------------

def test_a_claimed_link_is_checked_not_trusted(store):
    _task("old-bug")
    _task("old-cont", continuation_of="old-bug")
    _task("busy-bug")
    _task("busy-cont", status="pending", continuation_of="busy-bug")
    _task("a-feature", type="feature")
    _task("elsewhere", project="other-game")

    meta = task_history.stamp_refile(db, _new(refiled_from="old-cont", refile_count=40, possible_refile_of="x", keep=1))
    assert meta == {"refiled_from": "old-bug", "refile_count": 1, "keep": 1}

    for claim in ("busy-bug", "a-feature", "elsewhere", "no-such-task", "new-bug"):
        assert task_history.stamp_refile(db, _new(refiled_from=claim, refile_count=9)) == {}, claim
    # Only a bug can be a re-filed bug; the keys never survive on anything else.
    assert task_history.stamp_refile(db, _new(type="feature", refiled_from="old-bug", refile_count=3)) == {}


def test_the_count_grows_along_the_chain(store):
    _task("r1")
    _task("r2", refiled_from="r1", refile_count=1)
    assert task_history.stamp_refile(db, _new(refiled_from="r2"))["refile_count"] == 2


def _switchyard():
    data = json.loads((Path(__file__).parent / "fixtures" / "switchyard_refiled_bugs.json").read_text())
    return data["tasks"]


_FILED_BY = {
    "qa-bug-switchyard-8a5d28a4eb23": "switchyard-qa-d23a",
    "qa-bug-switchyard-e85b2a2143b9": "switchyard-qa-d23a",
    "qa-bug-switchyard-30daff9a92fa": "qa-switchyard-rerun-4258be4aae91",
    "qa-bug-switchyard-298d52bdef8d": "qa-switchyard-rerun-4258be4aae91",
    "qa-bug-switchyard-a078515f128c": "qa-switchyard-rerun-4258be4aae91",
    "qa-bug-switchyard-7c8790c55e12": "qa-switchyard-rerun-ce7d2f7706ba",
}


def test_the_switchyard_reports_are_linked_as_they_really_were(store):
    """Six QA reports from a real run, none filed with same_as. Two were an
    earlier failure coming back; the other four were new."""
    links = {}
    for t in _switchyard():
        if t["id"] in _FILED_BY:
            meta = task_history.stamp_refile(db, {**t, "metadata": {"filed_by_task": _FILED_BY[t["id"]]}})
            links[t["id"]] = (meta.get("possible_refile_of"), meta.get("refile_count"))
            assert "refiled_from" not in meta  # a guess is never recorded as a statement
            t = {**t, "metadata": {**t["metadata"], **meta}}
        db.task_upsert({**t, "attempts": 0, "max_attempts": 3})
    assert links == {
        "qa-bug-switchyard-8a5d28a4eb23": (None, None),
        "qa-bug-switchyard-e85b2a2143b9": (None, None),
        "qa-bug-switchyard-30daff9a92fa": ("qa-bug-switchyard-e85b2a2143b9", 1),
        "qa-bug-switchyard-298d52bdef8d": ("qa-bug-switchyard-8a5d28a4eb23", 1),
        "qa-bug-switchyard-a078515f128c": (None, None),
        "qa-bug-switchyard-7c8790c55e12": (None, None),
    }
    # The continuation of a re-filed bug is shown the earlier report too.
    block = task_history.prompt_block(db, db.task_get("bug-920597800-127888"))
    assert "THIS MAY BE A FAILURE THAT WAS WORKED ON BEFORE" in block
    assert "Earlier report qa-bug-switchyard-e85b2a2143b9" in block
    rerun = task_history.rerun_block(db, db.task_get("qa-switchyard-rerun-ce7d2f7706ba"))
    assert "qa-bug-switchyard-a078515f128c" in rerun and "qa-bug-switchyard-30daff9a92fa" in rerun
    assert "qa-bug-switchyard-298d52bdef8d" in rerun  # reached through its lock follow-up
    assert 'same_as="<that task id>"' in rerun


def test_no_guess_without_a_qa_run_that_followed_the_earlier_bug(store):
    text = "Pressing the retry key after a defeat leaves the level on the defeat screen"
    _task("old-bug", description=text)
    _task("qa-1", type="harness_qa", deps=["old-bug"])
    _task("qa-2", type="harness_qa")
    _task("feature-1", type="feature", deps=["old-bug"])
    assert task_history.stamp_refile(db, _new(description=text, filed_by_task="qa-1"))["possible_refile_of"] == "old-bug"
    for filer in ("qa-2", "feature-1", "no-such-task", ""):
        meta = task_history.stamp_refile(db, _new(description=text, filed_by_task=filer))
        assert "possible_refile_of" not in meta and "refile_count" not in meta, filer
    unlike = task_history.stamp_refile(db, _new(description="Score label overlaps the minimap", filed_by_task="qa-1"))
    assert "possible_refile_of" not in unlike


def test_no_guess_when_two_earlier_bugs_fit_about_equally(store):
    _task("old-a", description="Pressing the retry key after a defeat on level seven leaves the defeat screen up")
    _task("old-b", description="Pressing the retry key after a defeat on level eight leaves the defeat screen up")
    _task("qa-1", type="harness_qa", deps=["old-a", "old-b"])
    meta = task_history.stamp_refile(db, _new(description="Pressing the retry key after a defeat leaves the defeat screen up",
                                              filed_by_task="qa-1"))
    assert "possible_refile_of" not in meta and "refile_count" not in meta


# --- prompt text ----------------------------------------------------------------------

def test_a_refiled_bug_is_told_what_was_tried(store):
    _task("old-bug", description="Screenshot is blank after level 2",
          completion_evidence={"diff_stat": " scripts/hud.gd | 12 ++++\n 1 file changed", "commit_hash": "abcdef1234567"},
          closing_summary="Forced a redraw before capture.",
          operator_hints=[{"message": "the harness game runs headless"}])
    _task("old-cont", continuation_of="old-bug", attempt_notes=[{"attempt": 1, "notes": "viewport texture is empty"}])
    new = _task("new-bug", status="pending", refiled_from="old-bug", refile_count=1)
    block = task_history.prompt_block(db, new)
    assert block.startswith("\n```\n") and block.endswith("\n```\n\n")
    for expected in (
        "THIS FAILURE WAS REPORTED AND WORKED ON BEFORE",
        "This is report number 2.",
        "Earlier report old-bug (completed)",
        "Changed (commit abcdef1234):",
        "scripts/hud.gd | 12 ++++",
        "Its agent said when it finished: Forced a redraw before capture.",
        'The operator told its agent: "the harness game runs headless"',
        "Carried on by old-cont (completed):",
        "viewport texture is empty",
        "Work out whether this project's code can cause the failure at all",
        "End with report_blocked(done, not_done, why)",
    ):
        assert expected in block, expected
    # A guess is worded as one.
    guess = _task("guess-bug", status="pending", possible_refile_of="old-bug", refile_count=1)
    soft = task_history.prompt_block(db, guess)
    assert "THIS MAY BE A FAILURE THAT WAS WORKED ON BEFORE" in soft and "QA did not say they are the same failure" in soft
    assert "If it is the same failure: Before you change anything" in soft


def test_a_continuation_is_told_what_the_agent_before_it_left(store):
    _task("first", attempt_notes=[{"attempt": 1, "notes": "the signal is emitted twice"}],
          operator_hints=[{"message": "do not touch the autoloads"}])
    cont = _task("cont", status="pending", continuation_of="first",
                 operator_hints=[{"message": "the bot must stay deterministic"}])
    block = task_history.prompt_block(db, cont)
    assert "WHAT THE AGENT BEFORE YOU LEFT" in block and "From first (completed):" in block
    assert "the signal is emitted twice" in block and "do not touch the autoloads" in block
    assert "THE OPERATOR SENT THIS DURING AN EARLIER RUN OF THIS TASK" in block
    assert "the bot must stay deterministic" in block


def test_a_task_without_history_gets_no_block(store):
    plain = _task("plain", status="pending")
    assert task_history.prompt_block(db, plain) == ""
    assert task_history.rerun_block(db, plain) == ""
    assert task_history.rerun_block(db, _task("qa-first", type="qa", status="pending", deps=["plain-feature"])) == ""
    long = _task("long", status="pending", operator_hints=[{"message": "y" * 900}] * 2,
                 continuation_of="plain")
    db.task_update("plain", {"metadata": {"closing_summary": "z" * 5000, "attempt_notes": [{"notes": "n" * 5000}],
                                         "operator_hints": [{"message": "h" * 5000}] * 5}})
    assert len(task_history.prompt_block(db, long)) < task_history.BLOCK_CHARS + 100


def test_history_never_stops_a_spawn():
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("swarm.db.init() must be called before use")
    task = _new(refiled_from="x", continuation_of="y")
    assert task_history.prompt_block(Broken(), task) == ""
    assert task_history.rerun_block(Broken(), {**task, "type": "qa", "dependencies": ["z"]}) == ""


def test_generated_prompt_carries_the_history(store, tmp_path):
    from tests.test_script_generation import _gen, _make_task
    _task("old-bug", project="my-game", description="Clicks on the retry button do nothing",
          closing_summary="Connected the pressed signal.")
    _task("new-bug", project="my-game", status="pending", refiled_from="old-bug", refile_count=1)
    source = _gen(_make_task(task_type="bug", task_id="new-bug",
                             metadata={"refiled_from": "old-bug", "refile_count": 1}), workspace=tmp_path)
    compile(source, "<bug>", "exec")
    assert "THIS FAILURE WAS REPORTED AND WORKED ON BEFORE" in source
    assert "Connected the pressed signal." in source
    plain = _gen(_make_task(task_type="bug", task_id="task-plain"), workspace=tmp_path)
    assert "WORKED ON BEFORE" not in plain and "BUGS THIS QA RUN FOLLOWS" not in plain


def test_coding_agents_are_told_a_report_can_be_the_deliverable(tmp_path):
    from tests.test_script_generation import _gen, _make_task
    source = " ".join(_gen(_make_task(task_type="bug"), workspace=tmp_path).split())
    assert "One exception: a problem this project" in source and "code cannot fix." in source
    assert "report_blocked(done, not_done, why)" in source


# --- research before the next attempt ---------------------------------------------------

def _twice_refiled(deps=()):
    _task("r1", description="Screenshot is blank", closing_summary="Forced a redraw.")
    _task("r2", description="Screenshot is still blank", refiled_from="r1", refile_count=1,
          closing_summary="Waited two frames.")
    return _task("r3", status="pending", description="Screenshot blank again", deps=deps,
                 refiled_from="r2", refile_count=2)


def test_the_second_time_a_failure_comes_back_research_runs_first(store):
    _task("qa-run", type="harness_qa", status="in_progress")
    _twice_refiled(deps=["qa-run"])
    research_id = task_history.maybe_research_first(db, "r3")
    research = db.task_get(research_id)
    assert research_id.startswith("research-feeder-") and research["type"] == "research"
    assert research["status"] == "pending" and research["dependencies"] == ["qa-run"]
    assert research["metadata"]["feeds_into_task_id"] == "r3" and research["metadata"]["is_research_feeder"]
    assert research["metadata"]["refile_question"] and research["metadata"]["refile_count"] == 2
    for expected in ("the same failure 3 times", "Can this be fixed inside this project at all?",
                     "FIXABLE IN PROJECT: yes or no", "Forced a redraw.", "Waited two frames.", "Screenshot blank again"):
        assert expected in research["description"], expected
    bug = db.task_get("r3")
    assert bug["dependencies"] == ["qa-run", research_id]
    assert bug["metadata"]["awaiting_research_feeder"] == research_id
    # One research task per bug.
    assert task_history.maybe_research_first(db, "r3") is None


def test_research_first_respects_the_threshold(store):
    _task("r1")
    _task("r2", status="pending", refiled_from="r1", refile_count=1)
    assert task_history.maybe_research_first(db, "r2") is None
    assert task_history.maybe_research_first(db, "r2", threshold=0) is None
    assert task_history.maybe_research_first(db, "no-such-task") is None
    research_id = task_history.maybe_research_first(db, "r2", threshold=1)
    assert research_id and db.task_get(research_id)["metadata"]["refile_count"] == 1
    plain = _task("plain", status="pending")
    assert task_history.maybe_research_first(db, plain["id"], threshold=1) is None


def test_research_never_waits_for_the_bug_it_feeds(store):
    db.project_upsert({"name": P, "head_task_id": "r3"})
    _twice_refiled()
    research_id = task_history.maybe_research_first(db, "r3")
    assert "r3" not in db.task_get(research_id)["dependencies"]
    assert db.task_get("r3")["dependencies"] == [research_id]


def test_the_research_answer_reaches_the_bug(store):
    from swarm import agent_recovery
    _twice_refiled()
    research_id = task_history.maybe_research_first(db, "r3")
    db.task_update(research_id, {"status": "completed"})
    agent_recovery._apply_research_feeder_result(research_id, "FIXABLE IN PROJECT: no. The harness starts the game headless.")
    bug = db.task_get("r3")
    assert research_id not in bug["dependencies"]
    assert "FIXABLE IN PROJECT: no" in bug["metadata"]["research_context"]
    assert "awaiting_research_feeder" not in bug["metadata"]
    assert bug["metadata"]["refiled_from"] == "r2"
    # With an answer on the task, a second research task is not queued.
    assert task_history.maybe_research_first(db, "r3") is None


# --- task creation ------------------------------------------------------------------------

def _bug(http, task_id, same_as=None, headers=None, **meta):
    metadata = dict(meta)
    if same_as:
        metadata["refiled_from"] = same_as
    return http.post("/api/tasks", json={"id": task_id, "project": OWN, "type": "bug",
                                         "description": f"bug {task_id}", "metadata": metadata}, headers=headers or {})


def test_creating_a_refiled_bug_links_it_and_queues_research(app):
    http = app.test_client()
    first = _bug(http, "bug-1", refile_count=7).json
    assert "refile_count" not in first["task"]["metadata"] and "research_first" not in first
    db.task_update("bug-1", {"status": "completed"})

    second = _bug(http, "bug-2", same_as="bug-1", headers={AGENT_TOKEN_HEADER: "tok-own"}).json
    assert second["task"]["metadata"]["refiled_from"] == "bug-1"
    assert second["task"]["metadata"]["refile_count"] == 1 and "research_first" not in second
    db.task_update("bug-2", {"status": "completed"})

    third = _bug(http, "bug-3", same_as="bug-2").json
    research_id = third["research_first"]
    assert third["task"]["metadata"]["refile_count"] == 2
    assert research_id in third["task"]["dependencies"]
    assert db.task_get(research_id)["metadata"]["feeds_into_task_id"] == "bug-3"

    # A link to another project's task, or to a bug still being worked on, is dropped.
    assert "refiled_from" not in _bug(http, "bug-4", same_as="task-other-1").json["task"]["metadata"]
    assert "refiled_from" not in _bug(http, "bug-5", same_as="bug-3").json["task"]["metadata"]


def test_research_first_can_be_turned_off(tmp_path):
    flask_app, saved = _make_app(tmp_path, {"refile_research_threshold": 0})
    try:
        _seed()
        http = flask_app.test_client()
        _bug(http, "bug-1"); db.task_update("bug-1", {"status": "completed"})
        _bug(http, "bug-2", same_as="bug-1"); db.task_update("bug-2", {"status": "completed"})
        third = _bug(http, "bug-3", same_as="bug-2").json
        assert third["task"]["metadata"]["refile_count"] == 2 and "research_first" not in third
    finally:
        _teardown(saved)


def test_batch_creation_links_refiled_bugs_too(app):
    http = app.test_client()
    for i in (1, 2):
        _bug(http, f"bug-{i}", same_as=f"bug-{i - 1}" if i > 1 else None)
        db.task_update(f"bug-{i}", {"status": "completed"})
    resp = http.post("/api/tasks/batch", json={"project": OWN, "tasks": [
        {"type": "bug", "description": "back again", "metadata": {"refiled_from": "bug-2", "refile_count": 99}},
        {"type": "bug", "description": "something new", "metadata": {"refile_count": 99}},
    ]}).json
    again, new = (db.task_get(resp["id_map"][i]) for i in ("0", "1"))
    assert again["metadata"]["refiled_from"] == "bug-2" and again["metadata"]["refile_count"] == 2
    assert resp["research_first"] == {again["id"]: again["metadata"]["awaiting_research_feeder"]}
    assert "refile_count" not in new["metadata"]


# --- the QA tool ----------------------------------------------------------------------------

class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _file_bug(monkeypatch, reply_metadata, **kwargs):
    from swarm import qa_tools
    sent = []

    def fake_urlopen(req, timeout=10):
        body = json.loads(req.data)
        sent.append(body)
        return _Resp({"task": {**body, "metadata": {**body["metadata"], **reply_metadata(body)}}})

    monkeypatch.setattr(qa_tools, "PROJECT", "game")
    monkeypatch.setattr(qa_tools, "TASK_ID", "qa-run-7")
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return qa_tools.qa_create_bug_task("Retry does nothing", **kwargs), sent[0]


def test_qa_says_which_earlier_bug_came_back(monkeypatch):
    result, body = _file_bug(monkeypatch, lambda b: {}, same_as=" old-bug ")
    assert body["metadata"] == {"created_by": "qa_agent", "filed_by_task": "qa-run-7", "refiled_from": "old-bug"}
    assert result["ok"] and result["same_as"] == "old-bug" and "note" not in result

    # The controller did not accept the link: the bug is filed, and QA is told.
    result, body = _file_bug(monkeypatch, lambda b: {"refiled_from": None}, same_as="not-a-task")
    assert result["ok"] and "same_as was not recorded" in result["note"] and "same_as" not in result

    result, body = _file_bug(monkeypatch, lambda b: {})
    assert body["metadata"] == {"created_by": "qa_agent", "filed_by_task": "qa-run-7"}
    assert "note" not in result and "same_as" not in result


def test_the_tool_call_passes_same_as_through():
    import swarm.agent_runtime as rt
    for task_type in ("qa", "harness_qa"):
        rt.TASK_TYPE = task_type
        target = "swarm.tool_dispatch.qa_create_bug_task"
        with patch(target, return_value={"ok": True}) as create:
            rt.execute_tool({"tool": "create_bug_task", "args": {"description": "d", "same_as": "old-bug"}})
        assert create.call_args[0][-1] == "old-bug", task_type


def test_qa_prompts_describe_same_as():
    import swarm_runner as sr
    for name in ("qa", "hybrid_qa", "harness_qa"):
        text = (Path(sr.__file__).parent / "prompts" / f"{name}.yaml").read_text()
        assert "create_bug_task(description, evidence_path, priority, dependencies, same_as)" in text, name


# --- what a finished run leaves behind -------------------------------------------------------

def test_closing_summary_is_the_agents_last_words():
    from swarm.agent_loop_helpers import CLOSING_SUMMARY_CHARS, closing_summary_text
    said = "The retry key was swallowed by the focused button. hud.gd now handles it in _input and I committed."
    convo = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"},
             {"role": "assistant", "content": said + '\n[TOOL_CALL]{"tool": "git_commit", "args": {}}[/TOOL_CALL]'},
             {"role": "user", "content": "[TOOL_RESULT] ok"},
             {"role": "assistant", "content": "WORK_COMPLETE"}]
    assert closing_summary_text(convo) == said
    assert closing_summary_text(convo[:2]) == "" and closing_summary_text([]) == ""
    convo[-1]["content"] = "Done. " + "x" * 5000 + " WORK_COMPLETE"
    assert len(closing_summary_text(convo)) == CLOSING_SUMMARY_CHARS


def test_closing_summary_is_added_without_losing_other_metadata():
    from swarm.agent_loop_helpers import record_closing_summary
    patched = {}
    said = "Fixed the off-by-one in the wave counter and added a regression test for wave ten."
    with patch("swarm.runtime_helpers._api_get_json",
               return_value={"task": {"metadata": {"operator_hints": [{"message": "h"}], "refile_count": 1}}}), \
         patch("swarm.runtime_helpers._api_patch_json", side_effect=lambda path, body: patched.update(body) or {}):
        assert record_closing_summary([{"role": "assistant", "content": said + " WORK_COMPLETE"}], "t1",
                                      log_fn=lambda m: None) == said
    assert patched["metadata"] == {"operator_hints": [{"message": "h"}], "refile_count": 1, "closing_summary": said}

    with patch("swarm.runtime_helpers._api_get_json", side_effect=OSError("down")):
        assert record_closing_summary([{"role": "assistant", "content": said}], "t1", log_fn=lambda m: None) is None
    with patch("swarm.runtime_helpers._api_get_json") as get:
        assert record_closing_summary([{"role": "assistant", "content": "WORK_COMPLETE"}], "t1") is None
        assert not get.called


def test_work_phase_keeps_the_closing_summary(tmp_path):
    from swarm.phases.work import WorkPhase
    from swarm.pipeline import TaskState
    said = "Nothing needed changing: the acceptance test already passes on this branch. WORK_COMPLETE"
    state = TaskState(task_id="t-done", task_type="feature", project="game", description="x",
                      project_path=str(tmp_path), workspace=str(tmp_path))
    with patch("swarm.phases.work.call_llm", return_value=(said, {}, [])), \
         patch("swarm.phases.work.record_closing_summary") as keep:
        WorkPhase(config={"phase_loop_limits": {"work": 3}}).run(state)
    assert keep.call_count == 1 and keep.call_args[0][1] == "t-done"
    assert keep.call_args[0][0][-1]["content"] == said


def test_work_phase_leaves_notes_even_when_a_continuation_takes_over(tmp_path):
    from swarm.phases.work import WorkPhase
    from swarm.pipeline import TaskState
    state = TaskState(task_id="t-long", task_type="feature", project="game", description="x",
                      project_path=str(tmp_path), workspace=str(tmp_path))
    step = 'Reading on.\n[TOOL_CALL]{"tool": "read_file", "args": {"path": "a.gd"}}[/TOOL_CALL]'
    with patch("swarm.phases.work.call_llm", return_value=(step, {}, [])), \
         patch("swarm.phases.work.execute_tool", return_value={"ok": True, "content": "x"}), \
         patch("swarm.phases.work.spawn_continuation_task", return_value="cont-1"), \
         patch("swarm.phases.work.record_attempt_notes") as notes:
        WorkPhase(config={"phase_loop_limits": {"work": 3}}).run(state)
    assert notes.call_count == 1 and notes.call_args[0][1] == "t-long"
