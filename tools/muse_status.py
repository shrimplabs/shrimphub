"""Read-only Muse verification status for controllers without a GitHub scheduler.

Run python tools/muse_status.py --data <private status directory>. The directory
must exist. The observer reads the controller DB and writes verification.json.
It never dispatches tasks. Failed reads retain the previous snapshot marked stale.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]


def seen_checks(rows):
    """Each phase runs once per issue, including held and failed attempts."""
    seen = set()
    for _, _, raw in rows:
        meta = json.loads(raw or "{}")
        if meta.get("muse_verification"):
            seen.add((meta.get("muse_phase", "verify"), int(meta["github_issue"])))
    return seen


def held_checks(rows):
    """Surface held or failed Muse checks for operator review. They remain in
    `seen` so they are never requeued, and their task type is unchanged."""
    result = []
    for _, status, raw in rows:
        meta = json.loads(raw or "{}")
        if meta.get("muse_verification") and (
            status == "failed" or meta.get("blocked_report")
        ):
            result.append(
                dict(
                    issue=int(meta["github_issue"]),
                    phase=meta.get("muse_phase", "verify"),
                    status=status,
                )
            )
    return sorted(result, key=lambda x: (x["issue"] or 0, x["phase"]))


def occupies_lane(status, kind, metadata):
    # Held reports need operator attention. They have no worker and cannot run.
    return status == "in_progress" or (
        status == "pending"
        and kind == "research"
        and not metadata.get("blocked_report")
    )


def observe():
    with sqlite3.connect(
        (ROOT / "data/swarm.db").as_uri() + "?mode=ro", uri=True
    ) as db:
        rows = db.execute(
            "SELECT type,status,metadata FROM tasks WHERE project=?", ("shrimp-muse",)
        ).fetchall()
        busy = any(
            occupies_lane(status, kind, json.loads(raw or "{}"))
            for kind, status, raw in rows
        ) or bool(db.execute(
            "SELECT 1 FROM agents WHERE project=? AND status='active'", ("shrimp-muse",)
        ).fetchone())
    return {
        "held_checks": held_checks(rows),
        "attempted_checks": sorted(seen_checks(rows)),
        "lane": "busy" if busy else "idle",
    }


def stale_status(data, kind):
    """Record a sanitized stale status that preserves the last good snapshot.

    Only the exception class name is recorded. Raw error text can contain
    local paths, URLs or credentials and must never reach verification.json.
    """
    path = data / "verification.json"
    try:
        snapshot = json.loads(path.read_text())
        if not isinstance(snapshot, dict):
            snapshot = {}
    except (OSError, ValueError):
        snapshot = {}
    snapshot["stale"] = True
    snapshot["error"] = kind
    tmp = data / "verification.tmp"
    tmp.write_text(json.dumps(snapshot, indent=2))
    tmp.replace(path)


def refresh(data):
    import datetime

    with (data / "verification.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            report = observe()
            report["observed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        except Exception as exc:
            stale_status(data, type(exc).__name__)
            print(f"muse_status: {type(exc).__name__}", file=sys.stderr)
            return 1
        tmp = data / "verification.tmp"
        tmp.write_text(json.dumps(report, indent=2))
        tmp.replace(data / "verification.json")
        return 0


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    sys.exit(refresh(parser.parse_args().data))
