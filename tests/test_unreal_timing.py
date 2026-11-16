"""Unreal timing log: where an Unreal task's time goes (slot waits, syncs, compiles, ...)."""
import json
from unittest.mock import MagicMock

import pytest

from swarm import unreal, unreal_remote, unreal_timing


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "unreal_timings.jsonl"
    unreal_timing.configure(path, project="jam", task_id="t-1")
    yield path
    unreal_timing.configure(None)


def _rows(path):
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def _uproject(path):
    path.mkdir(parents=True)
    (path / "Jam.uproject").write_text(json.dumps({"EngineAssociation": "5.8"}))
    (path / "Source").mkdir()
    return path


def _ok(out=""):
    return MagicMock(returncode=0, stdout=out, stderr="")


def test_nothing_is_written_until_configured(tmp_path):
    unreal_timing.configure(None)
    unreal_timing.record("compile", 3.0)
    with unreal_timing.timed("sync"):
        pass
    assert list(tmp_path.iterdir()) == []


def test_record_tags_defaults_and_thread_context(log):
    unreal_timing.record("compile", 12.345, where="remote")
    with unreal_timing.context(task_id="t-2", caller="validation"):
        unreal_timing.record("sync", 1)
    unreal_timing.record("sync", 2)
    a, b, c = _rows(log)
    assert a["step"] == "compile" and a["where"] == "remote" and a["seconds"] == 12.35
    assert a["project"] == "jam" and a["task_id"] == "t-1"
    assert b["task_id"] == "t-2" and b["caller"] == "validation"
    assert c["task_id"] == "t-1" and "caller" not in c


def test_timed_marks_failures(log):
    with unreal_timing.timed("compile") as t:
        t["ok"] = False
    with pytest.raises(RuntimeError):
        with unreal_timing.timed("sync"):
            raise RuntimeError("boom")
    assert [r["ok"] for r in _rows(log)] == [False, False]


def test_slot_wait_is_recorded_per_pool(log, tmp_path):
    with unreal.build_slot(tmp_path / "locks", 1):
        pass
    with unreal.build_slot(tmp_path / "locks" / "remote", 2):
        pass
    rows = _rows(log)
    assert [(r["step"], r["where"], r["slots"]) for r in rows] == [
        ("slot_wait", "local", 1), ("slot_wait", "remote", 2)]


def test_slot_timeout_records_a_failed_wait(log, tmp_path):
    with unreal.build_slot(tmp_path / "locks", 1):
        with pytest.raises(unreal.BuildSlotTimeout):
            with unreal.build_slot(tmp_path / "locks", 1, wait=0, poll=0):
                pass
    failed = [r for r in _rows(log) if not r["ok"]]
    assert len(failed) == 1 and failed[0]["step"] == "slot_wait"


def test_remote_build_records_sync_and_compile(log, tmp_path):
    proj = _uproject(tmp_path / "jam")
    run = MagicMock(side_effect=[_ok(), _ok(), MagicMock(returncode=6, stdout="error", stderr="")])
    unreal_remote.build("jam", proj, unreal.find_uproject(proj), host="ubuild@box",
                        lock_dir=tmp_path / "locks" / "remote", run=run)
    steps = [(r["step"], r["where"], r["ok"]) for r in _rows(log)]
    assert steps == [("slot_wait", "remote", True), ("prepare", "remote", True),
                     ("sync", "remote", True), ("compile", "remote", False)]


def test_summary_ranks_steps_and_tasks(log):
    for step, secs, task in (("compile", 300, "a"), ("compile", 100, "b"), ("slot_wait", 50, "a"),
                             ("editor_script", 90, "b")):
        unreal_timing.record(step, secs, task_id=task)
    s = unreal_timing.summarize(unreal_timing.load(log))
    assert list(s["steps"]) == ["compile/local", "editor_script/local", "slot_wait/local"]
    assert s["steps"]["compile/local"] == {"count": 2, "failed": 0, "total_s": 400.0, "median_s": 200.0,
                                           "p90_s": 300.0, "max_s": 300.0}
    assert [t["task_id"] for t in s["tasks"]] == ["a", "b"] and s["tasks"][0]["total_s"] == 350.0
    assert s["total_s"] == 540.0


def test_load_filters_by_project_and_time(log):
    unreal_timing.record("compile", 1)
    unreal_timing.record("compile", 1, project="other")
    assert len(unreal_timing.load(log, project="jam")) == 1
    assert unreal_timing.load(log, since=9e12) == []


def test_endpoint_summarizes_the_controller_log(tmp_path):
    from swarm.api import create_app
    app = create_app(config={"workspace": str(tmp_path / "ws")}, data_dir=tmp_path / "data",
                     config_file=tmp_path / "config.json")
    try:
        unreal_timing.record("compile", 42, project="jam", task_id="t-9")
        body = app.test_client().get("/api/unreal-timings?project=jam&hours=0").get_json()
    finally:
        unreal_timing.configure(None)
    assert body["rows"] == 1 and body["steps"]["compile/local"]["total_s"] == 42.0
    assert body["tasks"][0]["task_id"] == "t-9"
