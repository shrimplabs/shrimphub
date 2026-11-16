"""Auto-integration cadence and engine-aware wording (swarm-controller-naj.17)."""

import pytest

from swarm import agent_auto_tasks as aat


class _FakeDB:
    def __init__(self, tasks):
        self.tasks = tasks
        self.upserted = []

    def task_get_by_project(self, project):
        return list(self.tasks)

    def task_upsert(self, task):
        self.upserted.append(task)


def _done(i, kind="feature"):
    return {"id": f"t{i}", "type": kind, "status": "completed", "metadata": {},
            "created": "2026-11-03T10:00:00", "completed": f"2026-11-03T11:0{i}:00"}


@pytest.fixture
def game(tmp_path, monkeypatch):
    def make(engine="unreal", tasks=(), every=3):
        proj = tmp_path / "g"
        proj.mkdir(exist_ok=True)
        (proj / ("G.uproject" if engine == "unreal" else "project.godot")).write_text("{}")
        db = _FakeDB(list(tasks))
        monkeypatch.setattr(aat, "_db", lambda: db)
        monkeypatch.setattr(aat, "_integration_every", lambda: every)
        monkeypatch.setattr(aat, "stamp_experiment_metadata", lambda p, m, **k: m)
        return db
    return make


def _finish(tmp_path, task_id="now", diff="Source/A.cpp | 3 +++"):
    aat.auto_spawn_integration_task(
        project="g", task_id=task_id, task_type_finished="feature",
        task_for_val={"id": task_id, "description": "d", "metadata": {}},
        diff_stat=diff, workspace=tmp_path, validation_failed=False,
    )


def test_waits_until_a_batch_of_completions(game, tmp_path):
    db = game(tasks=[_done(1)])
    _finish(tmp_path)          # 2 since last integration, need 3
    assert db.upserted == []
    db.tasks.append(_done(2))
    _finish(tmp_path)          # 3
    assert len(db.upserted) == 1


def test_counts_only_completions_after_the_last_integration(game, tmp_path):
    integ = {"id": "integration-old", "type": "bug", "status": "completed",
             "metadata": {"is_integration_task": True}, "created": "2026-11-03T11:05:00"}
    db = game(tasks=[_done(1), _done(2), _done(3), integ, _done(6)])
    _finish(tmp_path)          # t6 + now = 2 since the 11:05 integration
    assert db.upserted == []


def test_empty_diff_never_spawns(game, tmp_path):
    db = game(tasks=[_done(1), _done(2)])
    _finish(tmp_path, diff="")
    assert db.upserted == []


def test_unreal_projects_get_unreal_wiring(game, tmp_path):
    db = game(engine="unreal", every=1)
    _finish(tmp_path)
    desc = db.upserted[0]["description"]
    assert "GameMode" in desc and "unreal_edit_assets" in desc
    assert "SignalBus" not in desc


def test_godot_projects_keep_godot_wiring(game, tmp_path):
    db = game(engine="godot", every=1)
    _finish(tmp_path)
    desc = db.upserted[0]["description"]
    assert "SignalBus" in desc and "unreal_edit_assets" not in desc


def test_integration_every_reads_config(monkeypatch):
    class _AL:
        _CONFIG = {"integration_every": 5}
    monkeypatch.setattr(aat, "_al", lambda: _AL)
    assert aat._integration_every() == 5
    _AL._CONFIG = {}
    assert aat._integration_every() == aat.INTEGRATION_EVERY_DEFAULT
