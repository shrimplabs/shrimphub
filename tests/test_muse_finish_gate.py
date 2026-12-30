"""A muse verification may only merge its assigned findings report.

Verification runs are read-only apart from ``research/<task_id>.md``, and the
runtime blocks task creation and repairs for them. Nothing inspected the branch
before the merge, though, so a run that edited sources still landed on main.
The finish phase now refuses such a branch and leaves the worktree intact.
"""

import subprocess
import threading

import pytest

from swarm import agent_finish, db, orchestrator, worktree
import swarm.agent_lifecycle as lifecycle

TASK_ID = "t-muse"


def _task(task_id=TASK_ID, task_type="research", metadata=None):
    db.task_upsert({
        "id": task_id, "project": "game", "type": task_type, "description": "x",
        "priority": 50, "status": "in_progress", "dependencies": [],
        "metadata": metadata if metadata is not None else {"muse_verification": True},
        "attempts": 0, "max_attempts": 3,
    })
    return task_id


@pytest.fixture(autouse=True)
def isolated(tmp_path):
    db._db_path = None
    db._initialized = False
    db._local = threading.local()
    db.init(tmp_path / "swarm_test.db")
    orig_ws, orig_al_ws = orchestrator.WORKSPACE, lifecycle.WORKSPACE
    orig_cfg = lifecycle._CONFIG
    orchestrator.WORKSPACE = tmp_path / "workspace"
    orchestrator.WORKSPACE.mkdir()
    lifecycle.WORKSPACE = orchestrator.WORKSPACE
    # No origin exists in these temp repos and a push is irrelevant here.
    lifecycle._CONFIG = {"push_after_merge": False, "hygiene_check": True}
    _task()
    yield tmp_path
    orchestrator.WORKSPACE, lifecycle.WORKSPACE = orig_ws, orig_al_ws
    lifecycle._CONFIG = orig_cfg
    conn = getattr(db._local, "conn", None)
    if conn:
        conn.close()
        db._local.conn = None


def _git(root, *args):
    result = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result


def _project():
    path = orchestrator.WORKSPACE / "game"
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "game.gd").write_text("extends Node\n")
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    return path


def _commit(wt, message="report"):
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", message)


def _report(wt, text, task_id=TASK_ID):
    (wt / "research").mkdir(exist_ok=True)
    (wt / "research" / f"{task_id}.md").write_text(text)


def _recording_merge(monkeypatch):
    calls = []
    monkeypatch.setattr(worktree, "_merge_worktree_branch",
                        lambda *a, **k: calls.append(a) or True)
    return calls


def _finish(wt, branch, task_id=TASK_ID, **kwargs):
    return agent_finish._finish_worktree_phase(
        "agent-muse", True, "game", task_id, str(wt), branch, **kwargs)


def test_assigned_report_merges(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "aaaa1111-muse")
    _report(wt, "# Verification\n\nVerified issue 12 against the base commit.\n")
    _commit(wt)
    calls = _recording_merge(monkeypatch)

    res = _finish(wt, branch)

    assert calls, "the checked branch should merge"
    assert res.success


def test_source_changes_are_refused_and_the_work_is_kept(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "bbbb2222-muse")
    _report(wt, "# Verification\n\nfindings\n")
    (wt / "game.gd").write_text("extends Node\n# repaired elsewhere\n")
    _commit(wt)
    calls = _recording_merge(monkeypatch)

    res = _finish(wt, branch)

    assert not calls
    assert not res.success
    assert (wt / "game.gd").read_text().endswith("repaired elsewhere\n")


def test_absent_report_is_refused(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "cccc3333-muse")
    calls = _recording_merge(monkeypatch)

    res = _finish(wt, branch)

    assert not calls
    assert not res.success
    assert wt.exists()


def test_unassigned_research_file_is_refused(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "dddd4444-muse")
    _report(wt, "# Verification\n\nfindings\n", task_id="some-other-task")
    _commit(wt)
    calls = _recording_merge(monkeypatch)

    res = _finish(wt, branch)

    assert not calls
    assert not res.success


def test_empty_report_is_refused(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "eeee5555-muse")
    _report(wt, "   \n\n")
    _commit(wt)
    calls = _recording_merge(monkeypatch)

    res = _finish(wt, branch)

    assert not calls
    assert not res.success


def test_symlinked_report_is_refused(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "ffff6666-muse")
    (wt / "research").mkdir()
    (wt / "research" / f"{TASK_ID}.md").symlink_to("../game.gd")
    _commit(wt)
    calls = _recording_merge(monkeypatch)

    res = _finish(wt, branch)

    assert not calls
    assert not res.success


def test_held_verification_keeps_its_worktree_unmerged(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "abcd7777-muse")
    (wt / "game.gd").write_text("extends Node\n# half-finished\n")
    # An operator hold (report_blocked) finishes with keep_for_continuation.
    calls = _recording_merge(monkeypatch)

    _finish(wt, branch, keep_for_continuation=True)

    assert not calls
    assert (wt / "game.gd").read_text().endswith("half-finished\n")


def test_research_without_muse_flag_still_merges(monkeypatch):
    proj = _project()
    wt, branch = worktree._create_worktree(proj, "beef8888-plain")
    (wt / "game.gd").write_text("extends Node\n# ordinary research edit\n")
    _commit(wt)
    _task(metadata={})
    calls = _recording_merge(monkeypatch)

    res = _finish(wt, branch)

    assert calls
    assert res.success


def test_unknown_branch_or_assignment_is_refused():
    proj = _project()

    assert agent_finish._muse_verification_problem(proj, "no-such-branch", TASK_ID)
    assert agent_finish._muse_verification_problem(proj, "main", None)
