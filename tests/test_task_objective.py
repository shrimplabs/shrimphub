"""Continuations and the meta-investigator see the task, not the context blocks.

Regression (2026-11-05, lantern-keeper stationary-creatures bug): the prompt text
starts with project broadcasts, recent commits and notes. A continuation copied
its first 500 chars as "Original task", which was all broadcast chatter, and
the meta-investigator told the agent to stop running the navigation test that
was the whole point of the task.
"""
import io
import json
import re

import swarm_runner as sr
from swarm import agent_loop_helpers as h


def _script_value(source, name):
    m = re.search(rf"^rt\.{name}\s*=\s*(.+)$", source, re.M)
    return eval(m.group(1))  # repr() of a str


def test_objective_is_the_stored_task_without_broadcasts(tmp_path, monkeypatch):
    (tmp_path / "broadcast").mkdir()
    (tmp_path / "broadcast" / "my-game.log").write_text("[00:49 | other] resolving a Build.cs conflict\n" * 30)
    monkeypatch.setattr(sr, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sr, "WORKSPACE", tmp_path)
    objective = "Creatures never navigate to the lighthouse; fix the runtime navmesh."
    source = sr.generate_task_script({"id": "t1", "project": "my-game", "type": "bug",
                                      "description": objective, "metadata": {}})
    assert "Recent Project Broadcast" in _script_value(source, "TASK_DESC")
    assert _script_value(source, "TASK_OBJECTIVE") == objective


def test_continuation_carries_the_objective(monkeypatch):
    sent = {}

    def fake_urlopen(req, timeout=0):
        sent.update(json.loads(req.data))
        return io.BytesIO(json.dumps({"task": {"id": "cont-1"}}).encode())

    monkeypatch.setattr(h._ur, "urlopen", fake_urlopen)
    objective = "Creatures never navigate to the lighthouse. " + "Detail. " * 100
    new_id = h.spawn_continuation_task(
        task_id="t1", task_type="bug", task_desc=objective, project="my-game", priority=80,
        managed_projects=["my-game"], conversation=[], log_fn=lambda _m: None)
    assert new_id == "cont-1"
    assert "Original task: Creatures never navigate to the lighthouse." in sent["description"]
    assert objective[:1000] in sent["description"]

