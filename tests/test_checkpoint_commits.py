"""Work-phase checkpoint commits keep in-progress work on the worktree branch.

Regression (2026-11-04, lantern-keeper gate): agents carried hundreds of
uncommitted lines for hours; a kill or crash left a branch with no commits,
so the worktree was discarded and the work lost.
"""
import subprocess

from swarm import agent_runtime as rt
from swarm.phases import work


def _repo(tmp_path):
    subprocess.run("git init -q && git -c user.email=a@b -c user.name=a commit -q --allow-empty -m init",
                   shell=True, cwd=tmp_path, check=True)
    return tmp_path


def _patch_run(monkeypatch, root):
    def run(cmd, cwd=None, timeout=60, env=None):
        p = subprocess.run(cmd, shell=True, cwd=root, capture_output=True, text=True,
                           env={"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b",
                                "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b", "PATH": "/usr/bin:/bin:/opt/homebrew/bin"})
        return p.returncode, p.stdout, p.stderr
    monkeypatch.setattr("swarm.tools.shell.run", run)


def _log(root):
    return subprocess.run("git log --format=%s", shell=True, cwd=root, capture_output=True, text=True).stdout


def test_dirty_worktree_is_checkpointed(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _patch_run(monkeypatch, root)
    monkeypatch.setattr(rt, "PROJECT_PATH_OVERRIDE", str(root))
    (root / "bot.py").write_text("print('wip')\n")
    lines = []
    assert work._checkpoint_commit(25, lines.append)
    assert "WIP checkpoint (auto, loop 25)" in _log(root)
    assert any("[Checkpoint]" in m for m in lines)


def test_clean_tree_and_main_checkout_are_left_alone(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _patch_run(monkeypatch, root)
    monkeypatch.setattr(rt, "PROJECT_PATH_OVERRIDE", str(root))
    assert not work._checkpoint_commit(25, lambda _m: None)
    (root / "bot.py").write_text("x\n")
    monkeypatch.setattr(rt, "PROJECT_PATH_OVERRIDE", "")
    assert not work._checkpoint_commit(50, lambda _m: None)
    assert "WIP" not in _log(root)


def test_conflicted_merge_is_never_checkpointed(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _patch_run(monkeypatch, root)
    monkeypatch.setattr(rt, "PROJECT_PATH_OVERRIDE", str(root))
    sh = lambda c: subprocess.run(c, shell=True, cwd=root, capture_output=True, text=True,
                                  env={"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b", "GIT_COMMITTER_NAME": "a",
                                       "GIT_COMMITTER_EMAIL": "a@b", "PATH": "/usr/bin:/bin:/opt/homebrew/bin"})
    sh("echo a > f && git add f && git commit -qm a && git checkout -qb side && echo b > f && git commit -qam b "
       "&& git checkout -q - && echo c > f && git commit -qam c && git merge side")
    assert "UU f" in sh("git status --porcelain").stdout
    assert not work._checkpoint_commit(25, lambda _m: None)


def test_swarm_runtime_files_are_not_checkpointed(tmp_path, monkeypatch):
    # 2026-11-05 lantern-keeper: checkpoints committed data/godot_pids.json
    # and a build-slot lock file into the project.
    root = _repo(tmp_path)
    _patch_run(monkeypatch, root)
    monkeypatch.setattr(rt, "PROJECT_PATH_OVERRIDE", str(root))
    (root / "bot.py").write_text("print('wip')\n")
    (root / "data" / "locks").mkdir(parents=True)
    (root / "data" / "locks" / "unreal-build-slot-0.lock").write_text("")
    (root / "data" / "godot_pids.json").write_text("{}")
    (root / "data" / "level1.json").write_text("{}")
    assert work._checkpoint_commit(25, lambda _m: None)
    files = subprocess.run("git show --name-only --format= HEAD", shell=True, cwd=root,
                           capture_output=True, text=True).stdout.split()
    assert sorted(files) == ["bot.py", "data/level1.json"]
