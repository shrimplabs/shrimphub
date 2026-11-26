"""Agents must actually run in the worktree spawn_agent creates for them.

Regression (naj.24): generate_task_script re-read the task from the DB, which
never had worktree_path, so every agent edited the shared project tree and the
orphan sweep then deleted the unused worktree -- live agents' included.
"""
import json
import subprocess
import threading
from datetime import datetime

import pytest

from swarm import db, orchestrator, worktree


@pytest.fixture(autouse=True)
def isolated(tmp_path):
    db._db_path = None
    db._initialized = False
    db._local = threading.local()
    db.init(tmp_path / "swarm_test.db")
    from swarm import agent_lifecycle
    orig_ws, orig_al_ws = orchestrator.WORKSPACE, agent_lifecycle.WORKSPACE
    orchestrator.WORKSPACE = tmp_path / "workspace"
    orchestrator.WORKSPACE.mkdir()
    agent_lifecycle.WORKSPACE = orchestrator.WORKSPACE  # _finish_worktree_phase reads this one
    yield
    orchestrator.WORKSPACE, agent_lifecycle.WORKSPACE = orig_ws, orig_al_ws
    conn = getattr(db._local, "conn", None)
    if conn:
        conn.close()
        db._local.conn = None


def _git_project(path):
    path.mkdir(parents=True)
    for cmd in (["git", "init", "-q", "-b", "main"],
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(cmd, cwd=path, check=True)
    return path


def _task(task_id, project, status="in_progress", metadata=None):
    db.task_upsert({
        "id": task_id, "project": project, "type": "feature", "description": "x",
        "priority": 50, "status": status, "dependencies": [], "metadata": metadata or {},
        "attempts": 0, "max_attempts": 3,
    })


def _agent(agent_id, task_id, project):
    db.agent_upsert({
        "id": agent_id, "project": project, "task_type": "feature", "status": "active",
        "spawned_at": datetime.now().isoformat(), "pid": 1, "log_path": "", "script_path": "",
        "task_id": task_id,
    })


def test_script_keeps_worktree_missing_from_db_row(tmp_path):
    import swarm_runner as sr
    _task("t1", "game")
    wt = str(orchestrator.WORKSPACE / ".wt-game-abcd1234")
    task = {"id": "t1", "project": "game", "type": "feature", "description": "x",
            "metadata": {"worktree_path": wt, "worktree_branch": "agent/abcd1234"}}
    orig = sr.WORKSPACE
    sr.WORKSPACE = orchestrator.WORKSPACE
    try:
        source = sr.generate_task_script(task)
    finally:
        sr.WORKSPACE = orig
    assert f"rt.PROJECT_PATH_OVERRIDE = {wt!r}" in source
    assert "rt.WORKTREE_BRANCH      = 'agent/abcd1234'" in source


def test_sweep_keeps_live_agents_worktree_even_without_task_reference():
    proj = _git_project(orchestrator.WORKSPACE / "game")
    live = worktree._create_worktree(proj, "aaaa1111-live")
    dead = worktree._create_worktree(proj, "bbbb2222-dead")
    _task("t1", "game")  # metadata has no worktree_path
    _agent("aaaa1111-live", "t1", "game")

    worktree.cleanup_orphaned_worktrees(orchestrator.WORKSPACE)

    assert live[0].exists()
    assert not dead[0].exists()


def test_sweep_does_nothing_when_active_agents_cannot_be_read(monkeypatch):
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt = worktree._create_worktree(proj, "cccc3333-x")
    monkeypatch.setattr(db, "agent_get_active", lambda: (_ for _ in ()).throw(RuntimeError("db locked")))

    worktree.cleanup_orphaned_worktrees(orchestrator.WORKSPACE)

    assert wt[0].exists()


def test_unreal_worktree_seeded_with_project_and_plugin_build_outputs():
    proj = _git_project(orchestrator.WORKSPACE / "jam")
    (proj / "Jam.uproject").write_text(json.dumps({"FileVersion": 3, "EngineAssociation": "5.8"}))
    (proj / "Binaries" / "Mac").mkdir(parents=True)
    (proj / "Binaries" / "Mac" / "libUnrealEditor-Jam.dylib").write_text("module")
    (proj / "Plugins" / "SwarmQA" / "Binaries").mkdir(parents=True)
    (proj / "Plugins" / "SwarmQA" / "Binaries" / "qa.dylib").write_text("plugin")

    wt, _branch = worktree._create_worktree(proj, "dddd4444-unreal")

    assert (wt / "Binaries" / "Mac" / "libUnrealEditor-Jam.dylib").read_text() == "module"
    assert (wt / "Plugins" / "SwarmQA" / "Binaries" / "qa.dylib").read_text() == "plugin"


def test_continuation_handoff_keeps_worktree_unmerged(monkeypatch):
    from swarm import agent_finish
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt, branch = worktree._create_worktree(proj, "eeee5555-loop")
    (wt / "half_done.txt").write_text("uncommitted work")
    merged = []
    monkeypatch.setattr(worktree, "_merge_worktree_branch", lambda *a, **k: merged.append(a) or True)

    res = agent_finish._finish_worktree_phase(
        "eeee5555-loop", True, "game", "t1", str(wt), branch, keep_for_continuation=True)

    assert res.success and not merged
    assert (wt / "half_done.txt").read_text() == "uncommitted work"


def test_aged_sweep_spares_worktree_a_running_continuation_reuses():
    import os
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt, _ = worktree._create_worktree(proj, "ffff6666-old")
    old = os.path.getmtime(wt) - worktree.MAX_WORKTREE_AGE_SECONDS - 60
    os.utime(wt, (old, old))
    _task("cont-1", "game", metadata={"worktree_path": str(wt)})  # in_progress
    _agent("99999999-cont", "cont-1", "game")

    worktree.cleanup_orphaned_worktrees(orchestrator.WORKSPACE)

    assert wt.exists()


def test_stale_dir_is_not_mistaken_for_a_live_worktree():
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt, branch = worktree._create_worktree(proj, "abab1212-dead")
    assert worktree._is_live_worktree(proj, wt)
    worktree._cleanup_worktree(proj, wt, branch)
    (wt / "Saved" / "Logs").mkdir(parents=True)  # a surviving child process recreates files

    assert not worktree._is_live_worktree(proj, wt)
    worktree._discard_stale_worktree_dir(orchestrator.WORKSPACE, wt)
    assert not wt.exists()


def test_discard_never_touches_dirs_outside_the_workspace_wt_pattern(tmp_path):
    keep = orchestrator.WORKSPACE / "game"
    keep.mkdir()
    worktree._discard_stale_worktree_dir(orchestrator.WORKSPACE, keep)
    other = tmp_path / ".wt-elsewhere"
    other.mkdir()
    worktree._discard_stale_worktree_dir(orchestrator.WORKSPACE, other)
    assert keep.exists() and other.exists()


def test_kill_pid_tree_kills_the_agents_children():
    import os, time
    from swarm import platform as plat
    child_pid_file = orchestrator.WORKSPACE / "child.pid"
    proc = subprocess.Popen(["/bin/sh", "-c", f"sleep 60 & echo $! > '{child_pid_file}'; wait"],
                            start_new_session=True)
    # time.sleep may be patched to a no-op suite-wide; wait on a real clock.
    deadline = time.monotonic() + 5
    while not (child_pid_file.exists() and child_pid_file.read_text().strip()):
        assert time.monotonic() < deadline, "child never started"
    child = int(child_pid_file.read_text())

    plat.kill_pid_tree(proc.pid)
    proc.wait(timeout=5)
    deadline = time.monotonic() + 5
    while True:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        if time.monotonic() > deadline:
            os.kill(child, 9)
            pytest.fail("child of the killed agent survived")


def test_kill_pid_tree_reaches_children_in_their_own_session():
    """run_command starts each command with setsid -- outside the agent's group."""
    import os, time
    from swarm import platform as plat
    child_pid_file = orchestrator.WORKSPACE / "child2.pid"
    inner = f"sleep 60 & echo $! > '{child_pid_file}'; wait"
    import sys
    agent = f"import subprocess; subprocess.Popen(['/bin/sh', '-c', {inner!r}], start_new_session=True).wait()"
    proc = subprocess.Popen([sys.executable, "-c", agent], start_new_session=True)
    deadline = time.monotonic() + 5
    while not (child_pid_file.exists() and child_pid_file.read_text().strip()):
        assert time.monotonic() < deadline, "child never started"
    child = int(child_pid_file.read_text())
    assert os.getpgid(child) != proc.pid  # really in another group

    plat.kill_pid_tree(proc.pid)
    proc.wait(timeout=5)
    deadline = time.monotonic() + 5
    while True:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        if time.monotonic() > deadline:
            os.kill(child, 9)
            pytest.fail("grandchild in its own session survived the kill")


def test_failed_agent_keeps_worktree_with_unmerged_commits():
    from swarm import agent_finish
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt, branch = worktree._create_worktree(proj, "cdcd3434-fail")
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                    "--allow-empty", "-m", "real work"], cwd=wt, check=True)

    res = agent_finish._finish_worktree_phase("cdcd3434-fail", False, "game", "t1", str(wt), branch)

    assert res.success is False
    assert worktree._is_live_worktree(proj, wt)


def test_failed_agent_without_commits_still_cleans_up():
    from swarm import agent_finish
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt, branch = worktree._create_worktree(proj, "efef5656-idle")

    agent_finish._finish_worktree_phase("efef5656-idle", False, "game", "t1", str(wt), branch)

    assert not wt.exists()


def test_sweep_removes_leftover_dir_that_is_no_longer_a_worktree():
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt, branch = worktree._create_worktree(proj, "1a2b3c4d-gone")
    worktree._cleanup_worktree(proj, wt, branch)
    (wt / "Intermediate").mkdir(parents=True)  # recreated by a surviving child

    worktree.cleanup_orphaned_worktrees(orchestrator.WORKSPACE)

    assert not wt.exists()


def test_parallel_edits_to_agent_notes_merge_without_conflict():
    proj = _git_project(orchestrator.WORKSPACE / "game")
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    (proj / "AGENT_KNOWLEDGE.md").write_text("# Notes\n")
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(git + ["commit", "-qm", "notes"], cwd=proj, check=True)
    wt, branch = worktree._create_worktree(proj, "77aa88bb-notes")
    (wt / "AGENT_KNOWLEDGE.md").write_text("# Notes\nagent B learned X\n")
    subprocess.run(git + ["commit", "-qam", "B"], cwd=wt, check=True)
    (proj / "AGENT_KNOWLEDGE.md").write_text("# Notes\nagent A learned Y\n")
    subprocess.run(git + ["commit", "-qam", "A"], cwd=proj, check=True)

    assert worktree._merge_worktree_branch(proj, branch, "77aa88bb-notes", None, worktree_path=wt)
    text = (proj / "AGENT_KNOWLEDGE.md").read_text()
    assert "agent A learned Y" in text and "agent B learned X" in text and "<<<<<<<" not in text


def test_repeat_conflict_updates_existing_merge_task_without_crashing():
    """A retry reuses its predecessor's branch, so the conflict task id already
    exists; updating it called task_update(id, description=...) -> TypeError and
    no resolution task was filed (lantern-keeper t35)."""
    proj = _git_project(orchestrator.WORKSPACE / "game")
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    (proj / "Turret.cpp").write_text("base\n")
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(git + ["commit", "-qm", "base"], cwd=proj, check=True)
    wt, branch = worktree._create_worktree(proj, "c0ffee11-retry")
    (wt / "Turret.cpp").write_text("agent change\n")
    subprocess.run(git + ["commit", "-qam", "agent"], cwd=wt, check=True)
    (proj / "Turret.cpp").write_text("main change\n")
    subprocess.run(git + ["commit", "-qam", "main"], cwd=proj, check=True)
    # Past the self-resolution rounds, the separate conflict task is used (and updated).
    _task("t35", "game", metadata={"merge_conflict": {"rounds": worktree.MAX_MERGE_CONFLICT_ROUNDS}})
    _task("bug-merge-c0ffee11", "game", status="pending", metadata={})

    assert worktree._merge_worktree_branch(proj, branch, "c0ffee11-retry", "t35", worktree_path=wt) is False
    assert "Turret.cpp" in db.task_get("bug-merge-c0ffee11")["description"]


def _conflicting_branches(name):
    proj = _git_project(orchestrator.WORKSPACE / "game")
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    (proj / "Game.Build.cs").write_text('deps = { "Core" };\n')
    (proj / "Map.umap").write_bytes(b"\x00map-v1")
    (proj / ".gitattributes").write_text("*.umap binary\n")
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(git + ["commit", "-qm", "base"], cwd=proj, check=True)
    wt, branch = worktree._create_worktree(proj, name)
    (wt / "Game.Build.cs").write_text('deps = { "Core", "Niagara" };\n')
    (wt / "Map.umap").write_bytes(b"\x00map-agent")
    subprocess.run(git + ["commit", "-qam", "agent"], cwd=wt, check=True)
    (proj / "Game.Build.cs").write_text('deps = { "Core", "NavigationSystem" };\n')
    (proj / "Map.umap").write_bytes(b"\x00map-main")
    subprocess.run(git + ["commit", "-qam", "main"], cwd=proj, check=True)
    return proj, wt, branch


def test_conflict_is_handed_to_the_tasks_own_retry():
    """No bug-merge task (it waited on this task, then ghost-completed): the
    task is flagged with the conflicting files so its retry resolves them."""
    proj, wt, branch = _conflicting_branches("d00dfeed-vfx")
    _task("t41", "game")

    assert worktree._merge_worktree_branch(proj, branch, "d00dfeed-vfx", "t41", worktree_path=wt) is False
    mc = db.task_get("t41")["metadata"]["merge_conflict"]
    assert set(mc["files"]) == {"Game.Build.cs", "Map.umap"}
    assert mc["binary_files"] == ["Map.umap"] and mc["rounds"] == 1 and mc["main_head"]
    assert db.task_get("bug-merge-d00dfeed") is None
    assert subprocess.run(["git", "status", "--porcelain"], cwd=proj, capture_output=True, text=True).stdout == ""

    worktree.clear_merge_conflict("t41")
    assert "merge_conflict" not in db.task_get("t41")["metadata"]


def test_retry_prompt_carries_the_conflict_steps():
    import swarm_runner as sr
    _task("t41", "game", metadata={"merge_conflict": {
        "rounds": 1, "files": ["Game.Build.cs", "Map.umap"], "binary_files": ["Map.umap"], "main_head": "abc123def456"}})
    orig = sr.WORKSPACE
    sr.WORKSPACE = orchestrator.WORKSPACE
    try:
        src = sr.generate_task_script(db.task_get("t41"))
    finally:
        sr.WORKSPACE = orig
    assert "MERGE CONFLICT" in src and "Do NOT redo the task" in src
    assert "git merge abc123def456" in src and "Game.Build.cs" in src
    assert "Map.umap" in src and "generator script" in src


def test_retry_prompt_carries_earlier_attempts_notes():
    import swarm_runner as sr
    _task("t-gate", "game", metadata={"attempt_notes": [
        {"attempt": 1, "notes": "- ESTABLISHED: west spawn has no turret coverage"},
        {"attempt": 2, "notes": "- TRIED AND FAILED: fixed turret schedule leaks in wave 5"}]})
    orig = sr.WORKSPACE
    sr.WORKSPACE = orchestrator.WORKSPACE
    try:
        src = sr.generate_task_script(db.task_get("t-gate"))
    finally:
        sr.WORKSPACE = orig
    assert "WHAT EARLIER ATTEMPTS LEARNED" in src
    assert "west spawn has no turret coverage" in src and "leaks in wave 5" in src


def test_worktree_screenshots_are_archived_before_cleanup(tmp_path, monkeypatch):
    """Regression (2026-11-05): screenshots lived only in the gitignored
    qa_screenshots/ of a worktree and vanished when it was removed."""
    from swarm import agent_lifecycle as _al
    from swarm import worktree as _wt
    monkeypatch.setattr(_al, "DATA_DIR", tmp_path / "data")
    wt = tmp_path / ".wt-game-abc12345"
    (wt / "qa_screenshots" / "burst").mkdir(parents=True)
    (wt / "qa_screenshots" / "menu.png").write_bytes(b"png")
    (wt / "qa_screenshots" / "burst" / "f1.jpg").write_bytes(b"jpg")
    (wt / "qa_screenshots" / "notes.txt").write_text("x")
    _wt._discard_stale_worktree_dir(tmp_path, wt)
    dest = tmp_path / "data" / "screenshots" / "game" / ".wt-game-abc12345"
    assert (dest / "menu.png").read_bytes() == b"png"
    assert (dest / "burst" / "f1.jpg").exists()
    assert not (dest / "notes.txt").exists()
    assert not wt.exists()


def test_sweep_keeps_unmerged_commits_on_a_recover_branch():
    proj = _git_project(orchestrator.WORKSPACE / "game")
    wt, branch = worktree._create_worktree(proj, "abab7777-dead")
    (wt / "bot.py").write_text("hours of work")
    for cmd in (["git", "add", "bot.py"],
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "wip"]):
        subprocess.run(cmd, cwd=wt, check=True)
    merged_only, _ = worktree._create_worktree(proj, "cdcd8888-dead")

    worktree.cleanup_orphaned_worktrees(orchestrator.WORKSPACE)

    assert not wt.exists() and not merged_only.exists()
    branches = subprocess.run(["git", "branch", "--format=%(refname:short)"], cwd=proj,
                              capture_output=True, text=True).stdout.split()
    assert "recover/abab7777" in branches
    assert branch not in branches and "agent/cdcd8888" not in branches
    assert subprocess.run(["git", "show", "recover/abab7777:bot.py"], cwd=proj,
                          capture_output=True, text=True).stdout == "hours of work"


def _branch_adding(name, files):
    proj = _git_project(orchestrator.WORKSPACE / "game")
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    wt, branch = worktree._create_worktree(proj, name)
    for rel, data in files.items():
        (wt / rel).write_bytes(data)
    subprocess.run(["git", "add", "-A"], cwd=wt, check=True)
    subprocess.run(git + ["commit", "-qm", "agent"], cwd=wt, check=True)
    return proj, wt, branch, git


def test_an_identical_untracked_file_in_the_main_checkout_does_not_block_the_merge():
    """sky-stack 2026-11-26: a Godot run in the main checkout generated the same
    icon.svg.import the agent committed; the merge refused and the task looped
    through MERGE CONFLICT retries it could not resolve."""
    proj, wt, branch, git = _branch_adding("5eed0001-icon", {"icon.svg.import": b"[remap]\nuid=1\n"})
    (proj / "icon.svg.import").write_bytes(b"[remap]\nuid=1\n")
    (proj / "README.md").write_text("main moved on\n")  # not a fast-forward any more
    subprocess.run(["git", "add", "README.md"], cwd=proj, check=True)
    subprocess.run(git + ["commit", "-qm", "main"], cwd=proj, check=True)
    _task("t50", "game")

    assert worktree._merge_worktree_branch(proj, branch, "5eed0001-icon", "t50", worktree_path=wt) is True
    tracked = subprocess.run(["git", "ls-files"], cwd=proj, capture_output=True, text=True).stdout.split()
    assert "icon.svg.import" in tracked
    assert "merge_conflict" not in (db.task_get("t50")["metadata"] or {})
    assert subprocess.run(["git", "stash", "list"], cwd=proj, capture_output=True, text=True).stdout == ""


def test_a_different_untracked_file_is_stashed_not_lost():
    proj, wt, branch, _ = _branch_adding("5eed0002-cfg", {"settings.cfg": b"agent version\n"})
    (proj / "settings.cfg").write_bytes(b"someone's local edit\n")
    _task("t51", "game")

    assert worktree._merge_worktree_branch(proj, branch, "5eed0002-cfg", "t51", worktree_path=wt) is True
    assert (proj / "settings.cfg").read_bytes() == b"agent version\n"
    stash = subprocess.run(["git", "stash", "list"], cwd=proj, capture_output=True, text=True).stdout
    assert "untracked files in the way of merging" in stash
    shown = subprocess.run(["git", "show", "stash@{0}^3:settings.cfg"], cwd=proj, capture_output=True).stdout
    assert shown == b"someone's local edit\n"
