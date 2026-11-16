"""Agent notes are committed, and project repos can be public: the note tools
write machine paths relative to the project, the workspace or ~."""
from pathlib import Path

from swarm.tools import knowledge


def _point_at(monkeypatch, workspace: Path):
    (workspace / "jam").mkdir(parents=True)
    monkeypatch.setattr(knowledge, "WORKSPACE", workspace)
    monkeypatch.setattr(knowledge, "PROJECT", "jam")
    monkeypatch.setattr(knowledge, "PROJECT_PATH_OVERRIDE", "")
    monkeypatch.setattr(knowledge, "READONLY", False)
    monkeypatch.setattr(knowledge, "_KNOWLEDGE_COMPACT_THRESHOLD", 10**9)


def test_notes_lose_machine_paths(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    _point_at(monkeypatch, ws)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    knowledge.update_knowledge(f"Build log: {ws}/jam/Saved/Logs/x.log; engine at {tmp_path}/UE_5.8; "
                               f"sibling at {ws}/other/README.md")
    text = (ws / "jam" / "AGENT_KNOWLEDGE.md").read_text()
    assert str(tmp_path) not in text
    assert "Saved/Logs/x.log" in text and "~/UE_5.8" in text and "<workspace>/other/README.md" in text

    knowledge.update_validation_state(f"Run {ws}/jam/tools/check.sh")
    assert (ws / "jam" / "VALIDATION_STATE.md").read_text().strip() == "Run tools/check.sh"
