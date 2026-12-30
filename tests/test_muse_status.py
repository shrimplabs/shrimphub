import json
import sqlite3

from tools import muse_status as bridge


def test_held_checks_and_ineligible_implementation_do_not_starve_reviews():
    held = {"blocked_report": {"disposition": "needs_review"}}
    assert not bridge.occupies_lane("pending", "research", held)
    assert not bridge.occupies_lane("pending", "bug", {})
    assert bridge.occupies_lane("pending", "research", {})
    assert bridge.occupies_lane("in_progress", "bug", held)


def test_held_and_failed_checks_surface_separately_without_retries():
    def row(status, phase, n, **extra):
        meta = {"muse_verification": True, "muse_phase": phase, "github_issue": n}
        meta.update(extra)
        return ("research", status, json.dumps(meta))

    rows = [
        row("pending", "verify", 5, blocked_report={"disposition": "needs_review"}),
        row("failed", "scope", "7"),
        row("completed", "verify", 9),
        row("pending", "verify", 11),
        ("bug", "failed", json.dumps({"github_issue": 13})),
    ]
    assert bridge.held_checks(rows) == [
        {"issue": 5, "phase": "verify", "status": "pending"},
        {"issue": 7, "phase": "scope", "status": "failed"},
    ]
    seen = bridge.seen_checks(rows)
    assert seen == {("verify", 5), ("scope", 7), ("verify", 9), ("verify", 11)}


def test_stale_and_recovery(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bridge, "ROOT", tmp_path)
    status = tmp_path / "verification.json"
    status.write_text(json.dumps({"observed_at": "old"}))
    assert bridge.refresh(tmp_path) == 1
    snapshot = json.loads(status.read_text())
    assert snapshot["stale"] and snapshot["observed_at"] == "old"
    assert str(tmp_path) not in status.read_text() + capsys.readouterr().err
    (tmp_path / "data").mkdir()
    with sqlite3.connect(tmp_path / "data/swarm.db") as db:
        db.execute("CREATE TABLE tasks(project, type, status, metadata)")
        db.execute("CREATE TABLE agents(project, status)")
        db.execute("INSERT INTO agents VALUES ('shrimp-muse', 'completed')")
        db.execute("INSERT INTO tasks VALUES ('shrimp-muse','research','failed',?)",
                   (json.dumps({"muse_verification": True, "github_issue": 42}),))
    assert bridge.refresh(tmp_path) == 0
    fresh = json.loads(status.read_text())
    assert "stale" not in fresh and fresh["lane"] == "idle"
    assert fresh["held_checks"][0]["issue"] == 42
    assert fresh["attempted_checks"] == [["verify", 42]]
