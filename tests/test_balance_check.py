import json
import threading

import pytest

from swarm import balance_check, db
import swarm.agent_lifecycle as lifecycle
from swarm.agent_auto_tasks import auto_spawn_playthrough_task


@pytest.fixture(autouse=True)
def isolated_db(tmp_path):
    db._db_path = None
    db._initialized = False
    db._local = threading.local()
    db_path = tmp_path / "data" / "swarm.db"
    db_path.parent.mkdir(parents=True)
    db.init(db_path)
    lifecycle.DATA_DIR = tmp_path / "data"
    lifecycle.WORKSPACE = tmp_path / "ws"
    lifecycle.WORKSPACE.mkdir()
    lifecycle._configured = True
    yield tmp_path
    conn = getattr(db._local, "conn", None)
    if conn:
        conn.close()
        db._local.conn = None
    lifecycle._configured = False


ROOT = "playthrough-auto-proj-1793879415"
BOT_DESC = (
    "CONTINUATION of task bug-recovery-1 (hit loop limit mid-task).\n\n"
    f"ORIGINAL TASK OBJECTIVE ({ROOT}):\nAuto playthrough bot: ..."
)


def _task(task_id, task_type="bug", status="pending", description=BOT_DESC, metadata=None, deps=None):
    db.project_upsert({"name": "proj", "status": "active"})
    db.task_upsert({
        "id": task_id, "project": "proj", "type": task_type, "description": description,
        "priority": 80, "status": status, "dependencies": deps or [], "metadata": metadata or {},
        "attempts": 0, "max_attempts": 3,
    })
    return db.task_get(task_id)


def _log(*scores):
    lines = ["[Agent] Loop 1"]
    for s in scores:
        lines.append("[Agent] " + balance_check.RUN_MARKER + json.dumps(
            {"status": "failure", "outcome": "defeat", "score": s, "reason": f"wave {s}"}))
    return "\n".join(lines)


def test_root_follows_the_chain_through_recovery_and_continuations():
    assert balance_check.playthrough_root({"id": "x", "type": "bug", "description": BOT_DESC}) == ROOT
    assert balance_check.playthrough_root({"id": ROOT, "type": "playthrough_bot", "description": "Auto playthrough bot"}) == ROOT
    assert balance_check.playthrough_root({"id": "y", "type": "bug", "description": "fix the HUD"}) is None
    # The check mentions the bot in its description but is not part of the chain.
    check = {"id": "c", "type": "bug", "description": f"bot {ROOT}", "metadata": {"balance_check_for": ROOT}}
    assert balance_check.playthrough_root(check) is None


def test_progress_score_uses_milestones_then_the_games_counter():
    assert balance_check.progress_score({"progress": {"agency_evidence": {"waves_cleared": 3}}}) == 3
    assert balance_check.progress_score({"milestones_fired": ["menu", "play"], "progress": {"level": 4}}) == 2004
    assert balance_check.progress_score({"status": "success", "outcome": "complete"}) == float("inf")
    assert balance_check.progress_score({"progress": {"completed": True}}) == 0


def test_plateau_needs_three_agents_without_a_new_high_water_mark():
    def rows(*scores):
        return [{"event": "agent", "best_score": s} for s in scores]
    assert not balance_check.plateau(rows(1, 2, 3))
    assert not balance_check.plateau(rows(3, 3, 3))           # first sets the mark: only 2 stale
    assert balance_check.plateau(rows(1, 3, 3, 2, None))      # never ran the bot = no progress
    assert not balance_check.plateau(rows(1, 3, 3, 2, 4))
    # A balance check starts the count again.
    assert not balance_check.plateau(rows(3, 1, 1, 1) + [{"event": "balance_check"}] + rows(1, 1))


def test_plateau_inserts_one_check_before_the_bots_next_node(isolated_db):
    data = isolated_db / "data"
    bot = _task("bot-1")
    for i, score in enumerate([1, 3, 2, 3, 1]):
        spawned = balance_check.after_bot_agent(db, data, bot, f"agent-{i}", _log(score, score - 1))
    assert spawned and spawned.startswith("balance-check-")
    check = db.task_get(spawned)
    assert check["metadata"] == {"balance_check_for": "bot-1", "balance_check_root": ROOT}
    assert "BALANCE CHECK" in check["description"] and "Verdict: game" in check["description"]
    assert "best defeat score=3.0" in check["description"]
    assert spawned in db.task_get("bot-1")["dependencies"]
    assert db.task_get("bot-1")["metadata"]["playthrough_root"] == ROOT

    # The next plateau needs three fresh agents; a live check is never duplicated.
    assert balance_check.after_bot_agent(db, data, bot, "agent-5", _log(1)) is None
    results = [balance_check.after_bot_agent(db, data, bot, f"agent-{i}", _log(0)) for i in range(6, 9)]
    assert results == [None, None, spawned]


def test_checks_are_capped_per_chain(isolated_db):
    data = isolated_db / "data"
    bot = _task("bot-1")
    spawned = []
    for round_ in range(4):
        for i in range(4):
            got = balance_check.after_bot_agent(db, data, bot, f"a{round_}{i}", _log(1))
            if got:
                spawned.append(got)
                db.task_update_status(got, "completed")
    assert len(set(spawned)) == balance_check.MAX_CHECKS_PER_CHAIN


def test_a_finished_or_unrelated_task_spawns_nothing(isolated_db):
    data = isolated_db / "data"
    done = _task("bot-done", status="completed")
    other = _task("hud", description="fix the HUD")
    for i in range(5):
        assert balance_check.after_bot_agent(db, data, done, f"a{i}", _log(1)) is None
        assert balance_check.after_bot_agent(db, data, other, f"b{i}", _log(1)) is None
    assert not (data / balance_check.LEDGER_NAME).read_text().count('"root": null')


def test_continuation_gets_the_check_when_the_agent_handed_off(isolated_db):
    data = isolated_db / "data"
    bot = _task("bot-1", status="completed")
    _task("bot-2")
    out = _log(1) + "\n[Agent] Continuation task created: bot-2 (inheriting worktree /x)"
    for i in range(4):
        spawned = balance_check.after_bot_agent(db, data, bot, f"a{i}", out)
    assert spawned in db.task_get("bot-2")["dependencies"]


def test_finished_check_hands_its_report_to_the_bot(isolated_db):
    bot = _task("bot-1", deps=["balance-check-1"])
    check = _task("balance-check-1", description="BALANCE CHECK",
                  metadata={"balance_check_for": "bot-1", "balance_check_root": ROOT})
    proj = lifecycle.WORKSPACE / "proj"
    proj.mkdir()
    (proj / "BALANCE_REPORT.md").write_text("Verdict: game\n\nBurn radius 450 -> 550.\n")
    assert balance_check.after_check_completed(db, lifecycle.WORKSPACE, check)
    meta = db.task_get("bot-1")["metadata"]
    assert meta["balance_report"].startswith("Verdict: game")
    assert "Verdict: game" in meta["research_context"] and "550" in meta["research_context"]
    assert bot["status"] == "pending"


def test_auto_spawned_bot_waits_for_a_balance_check(isolated_db):
    proj = lifecycle.WORKSPACE / "proj"
    proj.mkdir()
    (proj / "project.godot").write_text("[application]\n")
    _task("qa-done", task_type="harness_qa", status="completed", description="done")
    kwargs = dict(project="proj", task_id="qa-done", task_type_finished="harness_qa",
                  workspace=lifecycle.WORKSPACE, validation_failed=False,
                  spawned_continuation=False, is_recovery_task=False, enabled=True)
    auto_spawn_playthrough_task(**kwargs)
    tasks = db.task_get_by_project("proj")
    bot = next(t for t in tasks if t["type"] == "playthrough_bot")
    check = next(t for t in tasks if (t["metadata"] or {}).get("balance_check_for"))
    assert check["id"] in bot["dependencies"]
    assert "qa-done" in check["dependencies"] and bot["id"] not in check["dependencies"]


def test_no_planned_check_once_the_project_has_a_report(isolated_db):
    proj = lifecycle.WORKSPACE / "proj"
    proj.mkdir()
    (proj / "project.godot").write_text("[application]\n")
    (proj / "BALANCE_REPORT.md").write_text("Verdict: bot\n")
    _task("qa-done", task_type="harness_qa", status="completed", description="done")
    auto_spawn_playthrough_task(project="proj", task_id="qa-done", task_type_finished="harness_qa",
                                workspace=lifecycle.WORKSPACE, validation_failed=False,
                                spawned_continuation=False, is_recovery_task=False, enabled=True)
    assert not [t for t in db.task_get_by_project("proj") if (t["metadata"] or {}).get("balance_check_for")]


def test_truncated_command_output_keeps_the_bot_receipt(tmp_path):
    from swarm.tools import shell
    receipt = "PLAYTHROUGH_RESULT: " + json.dumps({"status": "success", "outcome": "complete"})
    script = tmp_path / "noisy.py"
    script.write_text(f"print('x' * 30000)\nprint({receipt!r})\n")
    result = shell.run_command(f"python3 {script}", timeout=30)
    assert "stdout truncated" in result["stdout"]
    assert result["stdout"].rstrip().endswith(receipt)


def test_run_log_line_only_for_bot_commands_with_a_receipt():
    receipt = {"status": "failure", "outcome": "defeat", "progress": {"agency_evidence": {"waves_cleared": 4}}}
    result = {"ok": False, "stdout": "noise\nPLAYTHROUGH_RESULT: " + json.dumps(receipt) + "\n", "stderr": ""}
    cmd = {"command": "cd /wt && python3 tests/playthrough_bot.py --no-launch --port 11047"}
    line = balance_check.run_log_line("run_command", cmd, result)
    assert line.startswith(balance_check.RUN_MARKER)
    assert balance_check.runs_in_log("[Pipeline:work] " + line)[0]["score"] == 4
    assert balance_check.run_log_line("run_command", {"command": "cat tests/playthrough_bot.py.bak"}, result) is None
    assert balance_check.run_log_line("run_command", cmd, {"ok": True, "stdout": "no receipt"}) is None
    assert balance_check.run_log_line("read_file", cmd, result) is None


def test_both_tool_loops_log_bot_runs():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / "swarm"
    assert "_balance.run_log_line(" in (root / "phases" / "work.py").read_text()
    assert "_balance.run_log_line(" in (root / "agent_runtime.py").read_text()


def test_plateau_check_shares_the_bots_upstream(isolated_db):
    data = isolated_db / "data"
    _task("up-1", status="completed", description="upstream")
    bot = _task("bot-1", deps=["up-1"])
    for i, score in enumerate([1, 3, 2, 3, 1]):
        spawned = balance_check.after_bot_agent(db, data, bot, f"agent-{i}", _log(score))
    assert db.task_get(spawned)["dependencies"] == ["up-1"]


def test_recovery_of_a_task_with_completed_upstream_stays_on_the_graph(isolated_db):
    from swarm.agent_recovery import _replacement_task_dependencies
    _task("up-1", status="completed", description="upstream")
    db.task_update_status("up-1", "completed")
    db.task_record_completed("up-1", "proj")
    failed = _task("bot-1", status="failed", deps=["up-1"])
    assert _replacement_task_dependencies(failed, new_task_id="recovery-x") == ["up-1"]
