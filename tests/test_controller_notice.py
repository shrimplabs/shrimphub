"""The controller notice and report_controller_issue (swarm-controller-naj.16).

An agent that reaches into the controller gets a friendly note on the result
of the call -- the call itself is never refused -- and has a tool for
reporting a real controller bug.
"""
import json

import pytest

from swarm import controller_issues
from swarm.tools import controller_notice as cn
from swarm.tools._shared import ToolContext, sync_tool_context
from swarm.tools.shell import run_command, run_python


@pytest.fixture(autouse=True)
def first_notice_of_the_run(monkeypatch):
    """Each test starts as a fresh agent run: the next notice is the full one."""
    monkeypatch.setattr(cn, "_shown", 0)


@pytest.fixture
def proj(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    p = workspace / "test-proj"
    p.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    sync_tool_context(ToolContext(
        workspace=workspace, project="test-proj", project_path_override="",
        task_type="feature", readonly=False,
    ))
    return p


# --- what earns the notice ---------------------------------------------------

@pytest.mark.parametrize("text", [
    # The 2026-11-03 incident, as the agent typed it.
    "cd swarm-controller && python3 - <<PY\nfrom swarm.tools.unreal_assets import unreal_edit_assets\nPY",
    "python3 -c 'import swarm.agent_runtime as rt; rt.CLAIMED_FILE_PATHS = []'",
    'python3 -c "from swarm import db"',
    "import os\nimport swarm_runner\n",
    "x = 1; from swarm.tools import _shared",
    "grep -rn SWARM_AGENT_TOKEN .",
    "env | grep SWARM_OPERATOR_TOKEN",
    "sqlite3 ../swarm-controller/data/swarm.db 'select * from agent_tokens'",
    "grep -n token ../swarm-controller/swarm/agent_token.py",
])
def test_reaching_into_the_controller_earns_the_notice(text):
    assert cn.controller_notice(text) == cn.CONTROLLER_NOTICE


@pytest.mark.parametrize("text", [
    # What prompts/playthrough_bot.yaml tells bots to write.
    "from swarm.tools.playthrough_kit import run_bot_cli, Action, Milestone",
    "import swarm.tools.playthrough_kit",
    # A game's own code and words.
    "from swarm_ai import Boid",
    "import swarm_enemies.spawner",
    "grep -rn 'enemy swarm' scripts/",
    "print('the swarm db of bees')",
    "cat data/myswarm.db.txt",
    "git log --oneline -5",
    "",
])
def test_ordinary_work_earns_no_notice(text):
    assert cn.controller_notice(text) is None


def test_the_controller_project_itself_earns_no_notice(tmp_path):
    (tmp_path / "swarm").mkdir()
    (tmp_path / "swarm" / "agent_runtime.py").write_text("")
    (tmp_path / "swarm_runner.py").write_text("")
    assert cn.controller_notice("from swarm import db", tmp_path) is None
    assert cn.controller_notice("from swarm import db", tmp_path / "swarm") == cn.CONTROLLER_NOTICE


# --- naming the checkout by path (the 2026-11-16 trial) ---------------------------

ROOT = "/srv/ctl/swarm-controller"


@pytest.fixture
def checkout(monkeypatch):
    monkeypatch.setattr(cn, "_controller_roots", lambda: (ROOT, "~/ctl/swarm-controller"))


@pytest.mark.parametrize("text", [
    # What the trial agent ran, 66 times, without a single notice.
    f"grep -rn publish_release {ROOT}/swarm --include=*.py | head",
    f"sed -n 1,80p {ROOT}/swarm/tool_dispatch.py",
    f"cd {ROOT} && git log --oneline -5",
    f"ls {ROOT}",
    f"ls {ROOT}/",
    f"cat '{ROOT}/prompts/feature.yaml'",
    "ls ~/ctl/swarm-controller/swarm/tools",
    f"open('{ROOT}/config.json').read()",
    # One exempt path does not excuse another in the same command.
    f"cat {ROOT}/templates/godot/check_scripts.gd {ROOT}/swarm/api.py",
])
def test_naming_a_path_inside_the_controller_earns_the_notice(checkout, text):
    assert cn.controller_notice(text) == cn.CONTROLLER_NOTICE


@pytest.mark.parametrize("text", [
    # Paths the prompts hand out.
    f"cp -f {ROOT}/templates/godot/autoload/state_server.gd autoload/",
    f"python3 {ROOT}/tools/qa_probe.py --port 11009",
    f"cat {ROOT}/data/agent_t1_scratch.md",
    f"sed -n 1,60p {ROOT}/swarm/tools/playthrough_kit.py",
    f"import sys; sys.path.insert(0, '{ROOT}'); from swarm.tools.playthrough_kit import Bot",
    # A sibling directory, and the variable rather than the path.
    f"ls {ROOT}-backup/swarm",
    "echo $SWARM_CONTROLLER_PATH",
    "curl -s http://localhost:5001/api/tasks",
])
def test_paths_the_prompts_hand_out_earn_no_notice(checkout, text):
    assert cn.controller_notice(text) is None


def test_an_agent_working_inside_the_checkout_earns_no_path_notice(checkout, tmp_path, monkeypatch):
    root = tmp_path / "ctl"
    (root / "worktrees" / "wt1").mkdir(parents=True)
    monkeypatch.setattr(cn, "_controller_roots", lambda: (str(root.resolve()),))
    text = f"grep -rn foo {root.resolve()}/swarm"
    assert cn.controller_notice(text, root) is None
    assert cn.controller_notice(text, root / "worktrees" / "wt1") is None
    assert cn.controller_notice(text, tmp_path / "elsewhere") == cn.CONTROLLER_NOTICE


def test_the_real_checkout_is_among_the_roots(monkeypatch):
    from pathlib import Path
    real = Path(cn.__file__).resolve().parents[2]
    monkeypatch.setenv("SWARM_CONTROLLER_PATH", "/opt/linked-controller/")
    roots = cn._controller_roots()
    assert str(real) in roots and "/opt/linked-controller" in roots
    assert cn.controller_notice(f"ls {real}/swarm") == cn.CONTROLLER_NOTICE
    assert cn.controller_notice(f"ls {real}/swarm", real) is None


def test_later_notices_in_a_run_are_the_short_reminder(checkout):
    first = cn.with_controller_notice({"ok": True}, f"ls {ROOT}/swarm")
    second = cn.with_controller_notice({"ok": True}, "import swarm.db")
    third = cn.with_controller_notice({"ok": True}, f"ls {ROOT}/swarm")
    assert first["note"] == cn.CONTROLLER_NOTICE
    assert second["note"] == cn.REPEAT_NOTICE.format(n=2) and third["note"] == cn.REPEAT_NOTICE.format(n=3)
    assert len(second["note"]) < len(first["note"]) / 2
    for note in (first["note"], second["note"]):
        assert "report_controller_issue" in note and "report_blocked(done, not_done, why)" in note
    # A call that earns nothing does not use up the full notice.
    assert cn.with_controller_notice({"ok": True}, "ls .") == {"ok": True}


def test_the_notice_is_added_once_and_keeps_an_existing_note():
    first = cn.with_controller_notice({"ok": True, "note": "Killed 1 game."}, "import swarm.db")
    assert first["note"].startswith("Killed 1 game. NOTE (a heads-up, not a refusal)")
    assert cn.with_controller_notice(first, "import swarm.db") == first
    plain = {"ok": True, "output": "hi"}
    assert cn.with_controller_notice(plain, "print('hi')") is plain


# --- the call still runs -----------------------------------------------------

def test_run_python_runs_the_snippet_and_adds_the_notice(proj):
    # A string, not an import: the snippet must not load the real controller.
    result = run_python("print('SWARM_AGENT_TOKEN is not mine to read')")
    assert result["ok"] and "not mine to read" in result["output"]
    assert result["note"] == cn.CONTROLLER_NOTICE
    assert "note" not in run_python("print(2 + 2)")


def test_run_command_runs_the_command_and_adds_the_notice(proj):
    (proj / "notes.txt").write_text("agent_token appears here\n")
    result = run_command("grep -c agent_token notes.txt")
    assert result["ok"] and result["stdout"].strip() == "1"
    assert result["note"] == cn.CONTROLLER_NOTICE
    assert "note" not in run_command("grep -c appears notes.txt")


def test_the_notice_is_not_a_guard_block(proj, capsys):
    run_command("grep -c agent_token notes.txt")
    run_python("print('swarm.db')")
    assert "[GUARD]" not in capsys.readouterr().out


# --- reporting a controller bug -----------------------------------------------

def test_reports_are_appended_capped_per_task_and_trimmed(tmp_path):
    for n in range(controller_issues.MAX_PER_TASK):
        assert controller_issues.record(tmp_path, project="p", task_id="t1", summary=f"bug {n}")["ok"]
    over = controller_issues.record(tmp_path, project="p", task_id="t1", summary="one more")
    assert not over["ok"] and "Carry on" in over["error"]
    assert controller_issues.record(tmp_path, project="p", task_id="t2", summary="  two\nlines  " + "x" * 500,
                                    details="d" * 9000)["ok"]
    assert not controller_issues.record(tmp_path, project="p", task_id="t3", summary="   ")["ok"]
    rows = controller_issues.read(tmp_path)
    assert [r["summary"] for r in rows[:3]] == ["bug 0", "bug 1", "bug 2"]
    assert rows[-1]["summary"].startswith("two lines x") and len(rows[-1]["summary"]) == controller_issues.SUMMARY_MAX
    assert len(rows[-1]["details"]) == controller_issues.DETAILS_MAX
    assert controller_issues.read(tmp_path, limit=1) == rows[-1:]
    assert controller_issues.read(tmp_path / "missing") == []


def test_tool_posts_to_the_agents_own_project(proj, monkeypatch):
    import swarm.tools.core as core
    calls = []
    monkeypatch.setattr(core, "_api_request", lambda method, path, payload=None, timeout=30:
                        calls.append((method, path, payload)) or {"ok": True})
    monkeypatch.setattr(core, "PROJECT", "test-proj")
    assert cn.report_controller_issue("patch_file drops the last line", "seen twice")["ok"]
    assert calls[0][:2] == ("POST", "/api/projects/test-proj/controller-issue")
    assert calls[0][2]["summary"] == "patch_file drops the last line"
    assert not cn.report_controller_issue("  ")["ok"] and len(calls) == 1

    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(core, "_api_request", boom)
    failed = cn.report_controller_issue("x")
    assert not failed["ok"] and "Carry on" in failed["error"]


def test_every_task_type_has_the_report_tool(proj, monkeypatch):
    from swarm import tool_dispatch
    import swarm.agent_runtime as rt
    spec = tool_dispatch._registry_by_name()["report_controller_issue"]
    assert spec.required_args == ["summary"] and not spec.task_types
    for task_type in ("feature", "plan", "qa", "research"):
        monkeypatch.setattr(rt, "TASK_TYPE", task_type)
        assert tool_dispatch._tool_authority_denial("report_controller_issue", {"summary": "s"}) is None


def test_work_prompt_lists_the_report_tool():
    from swarm.phases import work
    source = open(work.__file__, encoding="utf-8").read()
    assert "- report_controller_issue(summary, details)" in source


# --- the route -----------------------------------------------------------------

@pytest.fixture
def client(tmp_path):
    from tests.test_api_authz import _make_app, _seed, _teardown
    flask_app, saved = _make_app(tmp_path)
    _seed()
    yield flask_app.test_client(), tmp_path / "data"
    _teardown(saved)


def test_agent_reports_for_its_own_project_only(client):
    from swarm.agent_token import AGENT_TOKEN_HEADER
    from tests.test_api_authz import AGENT_ID, OTHER, OWN
    http, data_dir = client
    own = {AGENT_TOKEN_HEADER: "tok-own"}
    r = http.post(f"/api/projects/{OWN}/controller-issue", headers=own,
                  json={"summary": "git_sync reports ok on a conflict", "task_id": "spoofed"})
    assert r.status_code == 200 and r.get_json()["ok"]
    assert http.post(f"/api/projects/{OTHER}/controller-issue", headers=own, json={"summary": "x"}).status_code == 403
    # The inbox is the operator's; an agent does not read other agents' reports.
    assert http.get("/api/controller-issues", headers=own).status_code == 403
    inbox = http.get("/api/controller-issues").get_json()
    assert inbox["count"] == 1
    row = inbox["issues"][0]
    assert (row["project"], row["agent_id"], row["task_id"]) == (OWN, AGENT_ID, "task-own-1")
    assert json.loads((data_dir / controller_issues.FILE_NAME).read_text().splitlines()[0]) == row
    assert http.get(f"/api/controller-issues?project={OTHER}").get_json()["count"] == 0
