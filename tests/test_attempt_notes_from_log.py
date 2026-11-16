"""Agents killed from outside (watchdog, restart, operator) still leave notes
for their retry, rebuilt from the log.

Regression (2026-11-04, lantern-keeper t42): killed at controller restart past
its 4 h limit; its retry saw no record of what the attempt had done.
"""
from swarm import agent_finish as af

LOG = """\
[Agent] [AUDIT] tool=read_file args={"path": "/w/Source/A.cpp"}
[Pipeline:work] [Result] read_file ok=True chars=497 h=aef9142f
[Agent] [AUDIT] tool=write_file args={"path": "/w/Source/B.cpp", "content": "x"}
[Pipeline:work] [Result] write_file ok=True chars=40 h=1
[Agent] [AUDIT] tool=run_command args={"command": "Build.sh LanternKeeperEditor"}
[Pipeline:work] [Result] run_command ok=False chars=440 h=baf1a503 error='Do not run UnrealBuildTool yourself'
[Agent] [AUDIT] tool=run_command args={"command": "Build.sh LanternKeeperEditor"}
[Pipeline:work] [Result] run_command ok=False chars=440 h=baf1a503 error='Do not run UnrealBuildTool yourself'
[Pipeline:work] [Checkpoint] Committed in-progress work at loop 25
"""


def test_notes_name_changes_failures_and_last_calls():
    notes = af._attempt_notes_from_log(LOG, -9)
    assert "stopped from outside" in notes and "exit code -9" in notes
    assert "FILES CHANGED: /w/Source/B.cpp" in notes
    assert "Do not run UnrealBuildTool yourself" in notes and "(x2)" in notes
    assert "[Checkpoint] Committed" in notes
    assert "- run_command: Build.sh LanternKeeperEditor" in notes


def test_empty_log_gives_no_notes():
    assert af._attempt_notes_from_log("nothing here\n", 1) == ""


def test_notes_are_appended_to_the_task(monkeypatch):
    class DB:
        def __init__(self):
            self.task = {"id": "t1", "attempts": 1, "metadata": {"attempt_notes": [{"attempt": 1, "notes": "a"}]}}
        def task_get(self, _tid):
            return self.task
        def task_update(self, _tid, fields):
            self.task = {**self.task, **fields}
    db = DB()
    monkeypatch.setattr(af, "_al", lambda: type("AL", (), {"db": db}))
    af._record_attempt_notes_from_log("t1", LOG, -1)
    notes = db.task["metadata"]["attempt_notes"]
    assert [n["attempt"] for n in notes] == [1, 2] and notes[-1]["source"] == "log"


def test_agent_written_notes_are_not_duplicated(monkeypatch):
    called = []
    monkeypatch.setattr(af, "_al", lambda: called.append(1))
    af._record_attempt_notes_from_log("t1", LOG + "[AttemptNotes] Recorded 400 chars\n", 1)
    assert called == []
