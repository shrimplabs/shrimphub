"""Agents adopted across a controller restart are finished exactly once, with
their real exit code.

Regression (2026-11-04, lantern-keeper t59): reconcile finished a just-exited
adopted agent with exit 1 before its .exit file appeared -- the failure path
deleted its worktree and branch -- and the next monitor cycle finished it again
with exit 0 and tried to merge the deleted branch.
"""
import os
import threading
import time
from types import SimpleNamespace

from swarm.maintenance import agents as maint


class _FakeDB:
    def __init__(self, agent, task):
        self.agent, self.task = agent, task

    def agent_get_active(self):
        return [self.agent] if self.agent["status"] == "active" else []

    def agent_get(self, _aid):
        return self.agent

    def task_get(self, _tid):
        return self.task

    def task_get_by_status(self, _status):
        return []

    def agent_update_status(self, *_a, **_k):
        pass


def _setup(tmp_path, exit_file=None, log_age=0):
    script = tmp_path / "agent_abc.py"
    log = tmp_path / "agent_abc.log"
    log.write_text("work\n")
    if log_age:
        old = time.time() - log_age
        os.utime(log, (old, old))
    if exit_file is not None:
        script.with_suffix(".exit").write_text(str(exit_file))
    agent = {"id": "abc12345-x", "task_id": "t1", "project": "game", "status": "active",
             "pid": 999999, "script_path": str(script), "log_path": str(log)}
    task = {"id": "t1", "status": "in_progress"}
    return _FakeDB(agent, task)


def _reconcile(db, finish_agent, claimed):
    def claim(aid):
        if aid in claimed:
            return False
        claimed.add(aid)
        return True

    result = maint.reconcile_agent_runtime_state(
        db=db, active_handles={}, finish_agent=finish_agent,
        is_pid_running=lambda _pid: False,
        active_agent_matches_task=lambda _a, _t: True,
        task_mutations=SimpleNamespace(reset_task_to_pending=lambda *a, **k: None),
        prune_history=lambda: None, logger=lambda _m: None, prune=False,
        claim_finish=claim, release_finish=claimed.discard,
    )
    for t in result.get("_finish_threads", []):
        t.join(timeout=5)
    return result


def test_waits_for_exit_file_of_a_recently_active_agent(tmp_path):
    db = _setup(tmp_path, exit_file=None)
    calls = []
    _reconcile(db, lambda *a: calls.append(a), set())
    assert calls == []


def test_finishes_once_while_the_first_finish_is_still_running(tmp_path):
    db = _setup(tmp_path, exit_file=0)
    gate = threading.Event()
    calls = []

    def slow_finish(*a):
        calls.append(a)
        gate.wait(5)

    claimed = set()
    first = threading.Thread(target=_reconcile, args=(db, slow_finish, claimed))
    first.start()
    deadline = time.monotonic() + 5
    while not calls:
        assert time.monotonic() < deadline
    _reconcile(db, slow_finish, claimed)  # next monitor cycle, agent row still 'active'
    gate.set()
    first.join(timeout=5)

    assert len(calls) == 1


def test_long_dead_agent_without_exit_file_is_still_finished(tmp_path):
    db = _setup(tmp_path, exit_file=None, log_age=maint.EXIT_FILE_GRACE_SECONDS + 60)
    calls = []
    _reconcile(db, lambda *a: calls.append(a), set())
    assert len(calls) == 1
