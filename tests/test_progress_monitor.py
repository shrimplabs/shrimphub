"""ProgressMonitor: graded no-progress nudges for write-capable work loops.

Calibrated on 108 pipeline runs (2026-11-04): successful runs make their first
change at loop 19 (median) / 61 (p95), so a "no writes" nudge must be late;
the earlier signal is *no new information* (same call, same result).
"""
from swarm.agent_loop_helpers import ProgressMonitor


def _read(pm, loop, path="a.cpp", result="same"):
    pm.observe("read_file", {"path": path}, result, False, loop)


def test_read_only_task_types_never_nudged():
    pm = ProgressMonitor(task_type="research")
    for loop in range(1, 200):
        _read(pm, loop)
        assert pm.check(loop) is None


def test_exploring_with_new_information_is_left_alone_until_the_budget():
    pm = ProgressMonitor(task_type="feature")
    for loop in range(1, 60):
        _read(pm, loop, path=f"f{loop}.cpp", result=f"content {loop}")
        assert pm.check(loop) is None
    msg = pm.check(60)
    assert msg and "what you have established" in msg  # reflection first, not a command


def test_repeating_the_same_results_triggers_reflection_early():
    pm = ProgressMonitor(task_type="feature")
    fired = None
    for loop in range(1, 40):
        _read(pm, loop, path=["a.cpp", "b.cpp"][loop % 2])  # re-reading the same two files
        if pm.check(loop):
            fired = loop
            break
    assert fired is not None and 15 <= fired < 60


def test_same_call_with_a_new_result_is_progress():
    pm = ProgressMonitor(task_type="feature")
    for loop in range(1, 40):
        pm.observe("unreal_build", {}, f"error at line {loop}", False, loop)  # errors keep changing
        assert pm.check(loop) is None


def test_directive_only_if_the_stall_persists_and_a_change_resets():
    pm = ProgressMonitor(task_type="feature", soft_loops=10, hard_gap=5)
    for loop in range(1, 11):
        _read(pm, loop, path=f"f{loop}", result=str(loop))
    assert "what you have established" in pm.check(10)
    for loop in range(11, 15):
        assert pm.check(loop) is None
    assert "smallest concrete change" in pm.check(15)
    pm.observe("write_file", {"path": "x"}, "ok", True, 16)
    for loop in range(17, 25):
        assert pm.check(loop) is None
    assert pm.fires == {"progress_check_reflect": 1, "progress_check_directive": 1}


def test_can_be_disabled():
    pm = ProgressMonitor(task_type="feature", enabled=False)
    for loop in range(1, 120):
        _read(pm, loop)
        assert pm.check(loop) is None
