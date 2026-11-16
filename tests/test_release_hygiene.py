import pytest
import subprocess
import json
from pathlib import Path




def test_required_godot_template_files_exist():
    repo = Path(__file__).resolve().parents[1]
    required = [
        "templates/godot/autoload/state_server.gd",
        "templates/godot/autoload/test_harness.gd",
        "templates/godot/check_scripts.gd",
        "templates/godot/icon.svg",
        "templates/godot/test/unit/test_placeholder.gd",
        "swarm/godot_bootstrap.py",
    ]

    missing = [path for path in required if not (repo / path).exists()]
    assert missing == []


def _tracked_files(repo: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.splitlines()


def test_no_runtime_or_session_artifacts_are_tracked():
    repo = Path(__file__).resolve().parents[1]
    forbidden_exact = {
        ".env",
        "config.json",
        "SKILL.md",
        "SKILLS.md",
        "RAG_PLAN.md",
        "RAG_IMPLEMENTATION.md",
        "memory/MEMORY.md",
    }
    forbidden_prefixes = (
        ".claude/",
        ".pytest_cache/",
        ".ruff_cache/",
        ".venv/",
        "workspace/",
    )
    forbidden_suffixes = (
        ".db",
        ".sqlite",
        ".swp",
        ".log",
    )

    # Cartographer survey outputs and scheduler diagnostics are intentionally versioned
    allowed_in_data = {"data/PROJECT_MAP.md", "data/SWARM_SUMMARY.json", "data/scheduler_check.py", "data/SCHEDULER_LOG.md"}
    offenders = []
    for path in _tracked_files(repo):
        if path in forbidden_exact:
            offenders.append(path)
        if path.startswith(forbidden_prefixes):
            offenders.append(path)
        if path.startswith("data/") and path != "data/.gitkeep" and path not in allowed_in_data:
            offenders.append(path)
        if path.endswith(forbidden_suffixes):
            offenders.append(path)

    assert sorted(set(offenders)) == []


def test_public_sample_config_is_safe_by_default():
    repo = Path(__file__).resolve().parents[1]
    config = json.loads((repo / "config.example.json").read_text())

    assert config.get("managed_projects") == []
    assert config.get("paused_projects") == []
    assert config.get("disable_remote_repo") is True
    assert "gitea_user" not in config
    assert "gitea_pass" not in config


def test_agent_ops_docs_are_not_at_repo_root():
    repo = Path(__file__).resolve().parents[1]

    assert not (repo / "SKILL.md").exists()
    assert not (repo / "SKILLS.md").exists()
    assert not (repo / "skills").exists()
    assert (repo / "docs" / "agent-ops" / "SKILLS.md").exists()


def test_public_gitleaks_config_names_no_private_term():
    """.gitleaks.toml is published; the private terms live in .gitleaks-private.toml
    (never published). A private rule matching the public config means a term
    was added to the wrong file. Reads the rules at runtime so this test names
    none of them."""
    import re
    import tomllib
    root = Path(__file__).resolve().parents[1]
    private = root / ".gitleaks-private.toml"
    if not private.exists():
        pytest.skip("no private ruleset (public checkout)")
    public_text = (root / ".gitleaks.toml").read_text()
    for rule in tomllib.loads(private.read_text())["rules"]:
        hit = re.search(rule["regex"], public_text)
        assert hit is None, f".gitleaks.toml matches private rule {rule['id']}"


def test_private_only_files_are_left_out_of_public_pushes():
    root = Path(__file__).resolve().parents[1]
    ignored = (root / ".publicignore").read_text()
    assert ".gitleaks-private.toml" in ignored and ".publicignore" in ignored
