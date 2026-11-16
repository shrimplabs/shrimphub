"""max_agents_per_project: a project at its cap gets no new spawns, so the
first game of a multi-game night cannot hold every slot (2026-11-12: 9 agents
on wide-game, 1 on small-game, 0 on tangled-game)."""

import pytest

from swarm import db
from tests.test_api_authz import OTHER, OWN, _make_app, _seed, _teardown


@pytest.fixture()
def app(tmp_path):
    flask_app, saved = _make_app(tmp_path)
    _seed()
    yield flask_app
    _teardown(saved)


def _ready_projects(orc):
    picked, seen = [], set()
    while (task := orc._get_next_task(exclude_ids=seen)) is not None:
        seen.add(task["id"])
        picked.append(task["project"])
    return picked


def test_project_at_cap_is_skipped(app, monkeypatch):
    import swarm.orchestrator as orc
    db.task_update("task-own-1", {"status": "in_progress"})
    monkeypatch.setattr(orc, "MAX_AGENTS_PER_PROJECT", 1)
    assert _ready_projects(orc) == [OTHER]


def test_no_cap_by_default(app, monkeypatch):
    import swarm.orchestrator as orc
    db.task_update("task-own-1", {"status": "in_progress"})
    monkeypatch.setattr(orc, "MAX_AGENTS_PER_PROJECT", 0)
    assert sorted(_ready_projects(orc)) == sorted([OWN, OTHER])


def test_config_key_reaches_the_scheduler(tmp_path, monkeypatch):
    import swarm.orchestrator as orc
    monkeypatch.setattr(orc, "MAX_AGENTS_PER_PROJECT", 0)  # restored after the test
    _, saved = _make_app(tmp_path, {"max_agents_per_project": 4})
    try:
        assert orc.MAX_AGENTS_PER_PROJECT == 4
    finally:
        _teardown(saved)


def test_override_replaces_the_cap_for_one_project(app, monkeypatch):
    """2026-11-12: tangled-game collided on shared files at 6 agents while
    wide-game had 21 ready tasks; caps differ per project."""
    import swarm.orchestrator as orc
    db.task_update("task-own-1", {"status": "in_progress"})
    monkeypatch.setattr(orc, "MAX_AGENTS_PER_PROJECT", 1)
    monkeypatch.setattr(orc, "MAX_AGENTS_PER_PROJECT_OVERRIDES", {OWN: 2})
    assert sorted(_ready_projects(orc)) == sorted([OWN, OTHER])
    monkeypatch.setattr(orc, "MAX_AGENTS_PER_PROJECT_OVERRIDES", {OTHER: 0, OWN: 1})
    assert _ready_projects(orc) == [OTHER]  # 0 = no cap for OTHER


def test_overrides_reach_the_scheduler(tmp_path, monkeypatch):
    import swarm.orchestrator as orc
    monkeypatch.setattr(orc, "MAX_AGENTS_PER_PROJECT_OVERRIDES", {})
    _, saved = _make_app(tmp_path, {"max_agents_per_project_overrides": {"wide-game": 8}})
    try:
        assert orc.MAX_AGENTS_PER_PROJECT_OVERRIDES == {"wide-game": 8}
    finally:
        _teardown(saved)
