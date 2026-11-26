import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

from swarm import db
from swarm.branch_intent import branch_intent_metadata, format_branch_intent
from swarm.experiment_metadata import stamp_experiment_metadata

# Per-project merge lock: prevents two finish daemons from racing on git merge
# for the same project (would cause index.lock collisions → spurious bug tasks).
_merge_locks: dict[str, threading.Lock] = {}
_merge_locks_mu = threading.Lock()


def _get_merge_lock(project: str) -> threading.Lock:
    with _merge_locks_mu:
        if project not in _merge_locks:
            _merge_locks[project] = threading.Lock()
        return _merge_locks[project]

MAX_WORKTREE_AGE_SECONDS: int = 21600  # 6 hours


def _is_git_repo(project_path: Path) -> bool:
    """Return True if the directory is tracked by git."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(project_path), capture_output=True, timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


def _branch_has_unmerged_commits(project_path: Path, branch: str) -> bool:
    """True if ``branch`` has commits that the project's HEAD does not."""
    try:
        r = subprocess.run(["git", "rev-list", "--count", f"HEAD..{branch}"],
                           cwd=str(project_path), capture_output=True, text=True, timeout=10)
        return r.returncode == 0 and int(r.stdout.strip() or 0) > 0
    except Exception:
        return False


def _retire_branch(project_path: Path, branch: str) -> None:
    """Delete a swept worktree's branch, or keep its unmerged work as ``recover/<name>``."""
    if not _branch_has_unmerged_commits(project_path, branch):
        subprocess.run(["git", "branch", "-D", branch],
                       cwd=str(project_path), capture_output=True, timeout=10)
        return
    base = "recover/" + branch.split("/", 1)[-1]
    target, n = base, 1
    while subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{target}"],
                         cwd=str(project_path), capture_output=True, timeout=10).returncode == 0:
        n += 1
        target = f"{base}-{n}"
    subprocess.run(["git", "branch", "-m", branch, target],
                   cwd=str(project_path), capture_output=True, timeout=10)
    print(f"[Swarm] Kept unmerged commits of {branch} as {target}")


def _is_live_worktree(project_path: Path, worktree_path: Path) -> bool:
    """True if ``worktree_path`` is a registered worktree of ``project_path``."""
    try:
        out = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(project_path), capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception:
        return False
    want = str(Path(worktree_path).resolve())
    return any(line == f"worktree {want}" or line == f"worktree {worktree_path}"
               for line in out.splitlines())


def _discard_stale_worktree_dir(workspace: Path, path: Path) -> None:
    """Remove a leftover .wt-* directory that is no longer a git worktree."""
    import shutil
    path = Path(path)
    if not path.name.startswith(".wt-") or path.parent.resolve() != Path(workspace).resolve():
        return
    project_name = path.name[len(".wt-"):].rsplit("-", 1)[0]
    _archive_worktree_media(Path(workspace) / project_name, path)
    shutil.rmtree(path, ignore_errors=True)
    print(f"[Swarm] Removed stale worktree dir {path.name} (no longer a git worktree)")


def _create_worktree(project_path: Path, agent_id: str) -> Optional[Tuple[Path, str]]:
    """
    Create an isolated git worktree for an agent.
    Returns (worktree_path, branch_name) on success, None on failure.
    """
    branch = f"agent/{agent_id[:8]}"
    worktree_path = project_path.parent / f".wt-{project_path.name}-{agent_id[:8]}"
    try:
        result = subprocess.run(
            ["git", "worktree", "add", str(worktree_path), "-b", branch],
            cwd=str(project_path), capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            print(f"[Swarm] Created worktree {worktree_path.name} on branch {branch}")
            src_cache = project_path / ".godot"
            dst_cache = worktree_path / ".godot"
            if src_cache.exists() and not dst_cache.exists():
                try:
                    import shutil as _shutil
                    _shutil.copytree(str(src_cache), str(dst_cache))
                    print(f"[Swarm] Seeded .godot cache into {worktree_path.name}")
                except Exception as _ce:
                    print(f"[Swarm] WARNING: could not seed .godot cache: {_ce}")
            from swarm import project_kind, validation
            if project_kind.is_unreal(project_path):
                # The headless editor needs the built project module, and the
                # first build should be incremental -- seed both up front.
                validation._seed_unreal_build_cache(project_path, worktree_path)
            return worktree_path, branch
        print(f"[Swarm] Worktree creation failed: {result.stderr.strip()}")
    except Exception as e:
        print(f"[Swarm] Worktree creation error: {e}")
    return None


# Notes files every agent appends to or rewrites. Parallel branches always
# touch them, so a normal merge conflicts on them nearly every time.
AGENT_NOTES_FILES = ("AGENT_KNOWLEDGE.md", "VALIDATION_STATE.md", "_swarm_progress.md")


def _ensure_union_merge_for_agent_notes(project_path: Path) -> None:
    """Union-merge the shared agent notes files via .git/info/attributes.

    Repo-local (never committed), so it covers every project without
    touching its tree.
    """
    try:
        git_dir = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(project_path),
                                 capture_output=True, text=True, timeout=10).stdout.strip()
        if not git_dir:
            return
        attrs = (Path(project_path) / git_dir).resolve() / "info" / "attributes"
        existing = attrs.read_text(encoding="utf-8") if attrs.exists() else ""
        missing = [f for f in AGENT_NOTES_FILES if f"{f} merge=union" not in existing]
        if not missing:
            return
        attrs.parent.mkdir(parents=True, exist_ok=True)
        with attrs.open("a", encoding="utf-8") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write("".join(f"{f} merge=union\n" for f in missing))
    except Exception as e:
        print(f"[Swarm] WARNING: could not set union merge for agent notes: {e}")


MAX_MERGE_CONFLICT_ROUNDS = 3
_BINARY_SUFFIXES = (".uasset", ".umap", ".png", ".wav", ".fbx", ".glb", ".ogg", ".jpg")


def _record_merge_conflict(task_id: str, files: list, conflict_info: str, main_head: str) -> bool:
    """Flag *task_id* so its retry resolves the conflict itself.

    Returns False once the task has already had MAX_MERGE_CONFLICT_ROUNDS
    tries, so the caller falls back to a separate resolution task.
    """
    task = db.task_get(task_id)
    if not task:
        return False
    meta = dict(task.get("metadata") or {})
    rounds = int((meta.get("merge_conflict") or {}).get("rounds", 0)) + 1
    if rounds > MAX_MERGE_CONFLICT_ROUNDS:
        return False
    meta["merge_conflict"] = {
        "rounds": rounds,
        "files": files,
        "binary_files": [f for f in files if f.lower().endswith(_BINARY_SUFFIXES)],
        "main_head": main_head,
        "details": conflict_info[-1500:],
    }
    db.task_update(task_id, {"metadata": meta})
    return True


def clear_merge_conflict(task_id: Optional[str]) -> None:
    if not task_id:
        return
    task = db.task_get(task_id)
    meta = dict((task or {}).get("metadata") or {})
    if meta.pop("merge_conflict", None) is not None:
        db.task_update(task_id, {"metadata": meta})


def _clear_untracked_merge_blockers(project_path: Path, branch: str) -> list:
    """Make room for files *branch* adds that sit untracked in the main checkout.

    git refuses a merge that would overwrite an untracked file ("untracked
    working tree files would be overwritten by merge"), and the task's retry
    cannot fix that from its worktree, so it used to loop through MERGE
    CONFLICT runs (sky-stack, 2026-11-26: a Godot run in the main checkout had
    generated the same icon.svg.import the agent committed). A copy identical
    to the branch's is removed; any other is moved into a git stash, so
    nothing is lost. Returns what was done, one line per file."""
    def _git(*args, input_=None):
        return subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=str(project_path),
                              capture_output=True, timeout=30, input=input_)

    base = _git("merge-base", "HEAD", branch).stdout.decode().strip()
    if not base:
        return []
    added = set(_git("diff", "--name-only", "--diff-filter=A", "-z", base, branch).stdout.decode().split("\0")) - {""}
    untracked = set(_git("ls-files", "--others", "--exclude-standard", "-z").stdout.decode().split("\0")) - {""}
    blockers = sorted(added & untracked)
    if not blockers:
        return []
    done, differing = [], []
    for rel in blockers:
        theirs = _git("show", f"{branch}:{rel}").stdout
        path = project_path / rel
        try:
            same = path.is_file() and path.read_bytes() == theirs
        except OSError:
            same = False
        if same:
            path.unlink()
            done.append(f"{rel}: identical to the branch's copy, removed")
        else:
            differing.append(rel)
    if differing:
        r = _git("stash", "push", "--include-untracked", "-m",
                 f"swarm: untracked files in the way of merging {branch}", "--", *differing)
        for rel in differing:
            done.append(f"{rel}: differs from the branch's copy, moved to a git stash"
                        if r.returncode == 0 else f"{rel}: could not be stashed ({r.stderr.decode().strip()[:120]})")
    return done


def _merge_worktree_branch(project_path: Path, branch: str, agent_id: str,
                           task_id: Optional[str],
                           worktree_path: Optional[Path] = None) -> bool:
    """
    Merge agent branch into current HEAD of the main project.
    Returns True on success, False on conflict (spawns a bug-merge-* task).
    Serialized per-project to prevent index.lock collisions from concurrent finishes.
    """
    with _get_merge_lock(project_path.name):
        _ensure_union_merge_for_agent_notes(project_path)
        return _merge_worktree_branch_locked(
            project_path, branch, agent_id, task_id, worktree_path
        )


def _merge_worktree_branch_locked(project_path: Path, branch: str, agent_id: str,
                                   task_id: Optional[str],
                                   worktree_path: Optional[Path] = None) -> bool:
    try:
        for line in _clear_untracked_merge_blockers(project_path, branch):
            print(f"[Swarm] Before merging {branch}: {line}")
        result = subprocess.run(
            ["git", "merge", "--ff-only", branch],
            cwd=str(project_path), capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            print(f"[Swarm] Fast-forward merged {branch} into {project_path.name}")
            return True

        result = subprocess.run(
            ["git", "merge", "--no-edit", branch],
            cwd=str(project_path), capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            print(f"[Swarm] Merged {branch} into {project_path.name}")
            return True

        conflicted = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=str(project_path), capture_output=True, text=True, timeout=10,
        ).stdout.split()
        subprocess.run(["git", "merge", "--abort"], cwd=str(project_path),
                       capture_output=True, timeout=10)
        conflict_info = result.stdout + result.stderr
        print(f"[Swarm] Merge conflict for agent {agent_id[:8]}: {conflict_info[:200]}")

        # Try rebase-then-merge before giving up: many "conflicts" are just main
        # having moved forward. Rebase onto the project's actual HEAD -- the old
        # "origin/main" target never existed for local-only projects, so this
        # step always failed.
        main_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(project_path),
                                   capture_output=True, text=True, timeout=10).stdout.strip()
        if worktree_path and worktree_path.exists() and main_head:
            rebase_result = subprocess.run(
                ["git", "rebase", main_head],
                cwd=str(worktree_path), capture_output=True, text=True, timeout=60,
            )
            if rebase_result.returncode == 0:
                retry = subprocess.run(
                    ["git", "merge", "--ff-only", branch],
                    cwd=str(project_path), capture_output=True, text=True, timeout=30,
                )
                if retry.returncode == 0:
                    print(f"[Swarm] Resolved conflict via rebase for agent {agent_id[:8]}")
                    return True
            else:
                subprocess.run(["git", "rebase", "--abort"], cwd=str(worktree_path),
                               capture_output=True, timeout=10)

        if task_id and worktree_path and _record_merge_conflict(task_id, conflicted, conflict_info, main_head):
            # The task's own retry resolves it in this kept worktree (see
            # agent_finish + the MERGE CONFLICT prompt block); no bug-merge task,
            # which only ever waited on this task and then ghost-completed.
            return False

        if task_id and worktree_path:
            project_name = project_path.name
            branch_short = branch.replace("agent/", "")[:12]
            conflict_task_id = f"bug-merge-{branch_short}"
            original_task = db.task_get(task_id) or {}
            description = (
                f"[WORKTREE MODE — read this carefully before doing anything]\n\n"
                f"You are resolving a merge conflict. Your branch has commits that "
                f"conflict with changes that landed on main while you were working. "
                f"Your job is to rebase your branch onto the current main so the "
                f"orchestrator can merge it cleanly.\n\n"
                f"{format_branch_intent(original_task)}\n\n"
                f"--- THE CONFLICT ---\n{conflict_info[:1000]}\n\n"
                f"--- YOUR WORKING DIRECTORY ---\n"
                f"Your worktree is already checked out at: {worktree_path}\n"
                f"Branch: {branch}\nOriginal task: {task_id}\n\n"
                f"--- YOUR STEPS ---\n"
                f"1. run_command('git -C {worktree_path} rebase main')\n"
                f"2. Resolve any conflict markers, then git add + rebase --continue.\n"
                f"3. Validate: run_command('godot --headless --path {worktree_path} "
                f"--script res://check_scripts.gd --quit 2>&1')\n"
                f"4. Say TASK_COMPLETE.\n\n"
                f"Do NOT call git_push(). The orchestrator will re-attempt the merge."
            )
            existing = db.task_get(conflict_task_id)
            if existing:
                db.task_update(conflict_task_id, {"description": description})
                print(f"[Swarm] Updated existing merge conflict task {conflict_task_id}")
            else:
                all_merge = [
                    t for t in db.task_get_all()
                    if t.get("project") == project_name
                    and t.get("id", "").startswith("bug-merge-")
                    and t.get("status") in ("pending", "in_progress")
                ]
                merge_ids = {t["id"] for t in all_merge}
                depended_on = {d for t in all_merge for d in t.get("dependencies", []) if d in merge_ids}
                tail = [t["id"] for t in all_merge if t["id"] not in depended_on]
                merge_deps = tail or ([task_id] if task_id else [])
                conflict_task = {
                    "id": conflict_task_id,
                    "project": project_name,
                    "type": "bug",
                    "priority": 200,
                    "description": description,
                    "status": "pending",
                    "dependencies": merge_deps,
                    "metadata": stamp_experiment_metadata(project_name, {
                        "branch": branch,
                        "agent_id": agent_id,
                        "parent_task": task_id,
                        "worktree_path": str(worktree_path),
                        "worktree_branch": branch,
                        "worktree_inherited": True,
                        "conflict_resolution": True,
                        **branch_intent_metadata(original_task),
                    }),
                }
                db.task_upsert(conflict_task)
                print(f"[Swarm] Created merge conflict task {conflict_task_id} (deps: {tail})")
        elif task_id:
            project_name = project_path.name
            conflict_task = {
                "id": f"bug-merge-{agent_id[:8]}",
                "project": project_name,
                "type": "bug",
                "priority": 100,
                "description": (
                    f"Merge conflict: branch {branch} could not be merged into main.\n"
                    f"Conflict details:\n{conflict_info[:1000]}\n\n"
                    f"Resolve manually in the project directory, validate, and commit."
                ),
                "status": "pending",
                "dependencies": [task_id],
                "metadata": stamp_experiment_metadata(project_name, {"branch": branch, "agent_id": agent_id, "parent_task": task_id}),
            }
            db.task_upsert(conflict_task)
            print(f"[Swarm] Created merge conflict task bug-merge-{agent_id[:8]} (no worktree)")
        return False
    except Exception as e:
        print(f"[Swarm] Merge error: {e}")
        return False


_MEDIA_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov", ".webm"}
MEDIA_ARCHIVE_MAX_FILES = 200


def _archive_worktree_media(project_path: Path, worktree_path: Path) -> int:
    """Copy the agent's screenshots/recordings out before the worktree goes.

    take_screenshot and screenshot_burst write to <worktree>/qa_screenshots
    (gitignored), so removing the worktree threw away every image agents
    took (lantern-keeper rehearsal: none survived the night).
    """
    src = worktree_path / "qa_screenshots"
    if not src.is_dir():
        return 0
    try:
        from swarm import agent_lifecycle as _al
        dest = Path(_al.DATA_DIR) / "screenshots" / project_path.name / worktree_path.name
        files = sorted((f for f in src.rglob("*") if f.is_file() and f.suffix.lower() in _MEDIA_SUFFIXES),
                       key=lambda f: f.stat().st_mtime)[-MEDIA_ARCHIVE_MAX_FILES:]
        for f in files:
            target = dest / f.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)
        if files:
            print(f"[Swarm] Archived {len(files)} screenshot(s) from {worktree_path.name} to {dest}")
        return len(files)
    except Exception as e:
        print(f"[Swarm] Screenshot archive failed for {worktree_path.name}: {e}")
        return 0


def _cleanup_worktree(project_path: Path, worktree_path: Path, branch: str):
    """Remove a git worktree and its associated branch."""
    _archive_worktree_media(project_path, worktree_path)
    try:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree_path)],
            cwd=str(project_path), capture_output=True, timeout=30,
        )
        subprocess.run(
            ["git", "branch", "-D", branch],
            cwd=str(project_path), capture_output=True, timeout=10,
        )
        print(f"[Swarm] Cleaned up worktree {worktree_path.name} and branch {branch}")
    except Exception as e:
        print(f"[Swarm] Worktree cleanup error: {e}")


def _live_agent_shorts() -> Optional[set]:
    """8-char ids of agents still running, or None if they cannot be read.

    A live agent's worktree is never removed, whatever the task metadata says.
    """
    try:
        return {str(a.get("id", ""))[:8] for a in db.agent_get_active()}
    except Exception as e:
        print(f"[Swarm] Worktree cleanup skipped -- cannot read active agents: {e}")
        return None


def _referenced_by_running_task(wt_dir: Path) -> bool:
    """A continuation reuses its predecessor's worktree, so the dir name is not its own id."""
    try:
        return any((t.get("metadata") or {}).get("worktree_path") == str(wt_dir)
                   for t in db.task_get_by_status("in_progress"))
    except Exception:
        return True


def cleanup_orphaned_worktrees(workspace: Optional[Path] = None):
    """Remove .wt-* worktree dirs left by agents killed mid-run.

    Also cleans worktrees that are older than MAX_WORKTREE_AGE_SECONDS (6 hours)
    even if they were intentionally preserved for chained bug agents.
    """
    from swarm import orchestrator
    ws = workspace or orchestrator.WORKSPACE
    if not ws or not ws.exists():
        return

    now = time.time()
    cleaned = 0
    live = _live_agent_shorts()
    for wt_dir in ws.glob(".wt-*"):
        name_no_prefix = wt_dir.name[4:]
        last_dash = name_no_prefix.rfind("-")
        if last_dash < 0:
            continue
        project_name = name_no_prefix[:last_dash]
        agent_short = name_no_prefix[last_dash + 1:]
        if live is None or agent_short in live or _referenced_by_running_task(wt_dir):
            continue
        project_path = ws / project_name
        if not project_path.exists():
            continue

        try:
            age = now - wt_dir.stat().st_mtime
        except Exception:
            age = 0
        if age <= MAX_WORKTREE_AGE_SECONDS:
            continue

        branch = f"agent/{agent_short}"
        try:
            _archive_worktree_media(project_path, wt_dir)
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(project_path), capture_output=True, timeout=15,
            )
            _retire_branch(project_path, branch)
            if wt_dir.exists():
                # Not a registered worktree any more (git refused): plain leftover dir.
                _discard_stale_worktree_dir(ws, wt_dir)
            if wt_dir.exists():
                print(f"[Swarm] Could not remove worktree dir {wt_dir.name}")
                continue
            cleaned += 1
            print(f"[Swarm] Cleaned aged worktree ({age/3600:.1f}h old): {wt_dir.name}")

            wt_path_str = str(wt_dir)
            for task in db.task_get_by_status("pending"):
                meta = task.get("metadata") or {}
                if meta.get("worktree_path") == wt_path_str:
                    meta = dict(meta)
                    meta.pop("worktree_path", None)
                    meta.pop("worktree_branch", None)
                    meta.pop("worktree_inherited", None)
                    db.task_update(task["id"], {"metadata": meta})
                    print(f"[Swarm] Cleared stale worktree ref from task {task['id']}")
        except Exception as ce:
            print(f"[Swarm] Could not clean worktree {wt_dir.name}: {ce}")

    # Sweep all worktrees for truly orphaned ones (no active agent, no pending task)
    for wt_dir in ws.glob(".wt-*"):
        name_no_prefix = wt_dir.name[4:]
        last_dash = name_no_prefix.rfind("-")
        if last_dash < 0:
            continue
        project_name = name_no_prefix[:last_dash]
        if live is None or name_no_prefix[last_dash + 1:] in live:
            continue
        project_path = ws / project_name
        if not project_path.exists():
            continue

        try:
            wt_path_str = str(wt_dir)
            active_tasks = (
                db.task_get_by_status("pending") + db.task_get_by_status("in_progress")
            )
            referenced = any(
                (t.get("metadata") or {}).get("worktree_path") == wt_path_str
                for t in active_tasks
            )
            if referenced:
                continue
        except Exception:
            continue

        agent_short = name_no_prefix[last_dash + 1:]
        branch = f"agent/{agent_short}"
        try:
            _archive_worktree_media(project_path, wt_dir)
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(project_path), capture_output=True, timeout=15,
            )
            _retire_branch(project_path, branch)
            if wt_dir.exists():
                # Not a registered worktree any more (git refused): plain leftover dir.
                _discard_stale_worktree_dir(ws, wt_dir)
            if wt_dir.exists():
                print(f"[Swarm] Could not remove worktree dir {wt_dir.name}")
                continue
            cleaned += 1
            print(f"[Swarm] Cleaned orphaned worktree: {wt_dir.name}")
        except Exception as ce:
            print(f"[Swarm] Could not clean worktree {wt_dir.name}: {ce}")

    if cleaned:
        print(f"[Swarm] Cleaned {cleaned} worktree(s)")


def check_ghost_merge_tasks():
    """Complete any pending bug-merge-* tasks whose worktree no longer exists."""
    all_tasks = db.task_get_by_id_prefix("bug-merge-", statuses=("pending", "in_progress"))
    for t in all_tasks:
        if True:
            wt_path = (t.get("metadata") or {}).get("worktree_path")
            if wt_path and not Path(wt_path).exists():
                print(f"[Swarm] Ghost merge task {t['id']}: worktree {wt_path} gone — auto-completing")
                db.task_update_status(t["id"], "completed")
