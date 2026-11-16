"""Controller-side git network operations (fetch / push) for agent projects.

Sandboxed agents cannot push to GitHub themselves: seatbelt can only open
outbound ports, not hosts, so allowing 443 for github.com would open 443 to
the whole internet; and the operator's git credentials (osxkeychain, ~/.ssh)
are deliberately unreadable inside the sandbox.  The controller runs
unsandboxed with the operator's credentials, so pushes happen here instead:

* after an agent's worktree branch is merged into the project
  (agent_finish), and
* when an agent working directly in the project calls git_push / git_commit
  (POST /api/projects/<name>/push, own-project agent token only).

Fetch is the other half: POST /api/projects/<name>/fetch runs ``git fetch
origin`` in the project repo.  Worktrees share the project's refs, so the
agent then sees ``origin/<branch>`` and merges or rebases LOCALLY in its
worktree, resolving any conflicts itself -- reconciliation stays with the
agent, exactly as before the sandbox; only the network hop moved here.

Only the project's current branch is pushed to ``origin``, never with
--force, and never prompting for credentials.

Before a push, the commits not yet on origin are scanned with gitleaks (the
controller's private ruleset when present). Secrets and private names block
the push; FLAG_ONLY_RULES findings (home paths, which agents write constantly)
let it through and are reported back for cleanup. Without gitleaks installed
the scan is skipped with a note.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

PUSH_TIMEOUT = 120
# Fetches can pull large packs (art assets); a 4.5k-object pack took >2 min.
FETCH_TIMEOUT = 900
LEAK_SCAN_TIMEOUT = 300

# Findings that are reported but do not block a push; every other rule blocks.
FLAG_ONLY_RULES = frozenset({"private-username-path"})
_CONTROLLER_ROOT = Path(__file__).resolve().parents[1]


def _leak_config() -> Path:
    private = _CONTROLLER_ROOT / ".gitleaks-private.toml"
    return private if private.exists() else _CONTROLLER_ROOT / ".gitleaks.toml"


def leak_scan(project_path: os.PathLike | str, timeout: int = LEAK_SCAN_TIMEOUT) -> dict:
    """Scan the commits HEAD has that origin does not.

    Returns {"ran", "blocking", "flagged"[, "note"]}; findings carry rule, file,
    line and commit only, never the matched text. A scan that runs but fails
    returns a blocking pseudo-finding: an unscanned push is not a clean one."""
    if not shutil.which("gitleaks"):
        return {"ran": False, "blocking": [], "flagged": [], "note": "gitleaks not installed; push not scanned"}
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "leaks.json"
        cmd = ["gitleaks", "git", "--no-banner", "--redact", "--exit-code", "0",
               "-c", str(_leak_config()), "--log-opts", "HEAD --not --remotes=origin",
               "-f", "json", "-r", str(report), str(Path(project_path).resolve())]
        try:
            # cwd: gitleaks resolves the config's [extend] path from it
            done = subprocess.run(cmd, cwd=str(_CONTROLLER_ROOT), capture_output=True, text=True,
                                  timeout=timeout)
            found = json.loads(report.read_text() or "[]") if report.exists() else None
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            done, found = None, None
            err = str(exc)
        if found is None:
            err = err if done is None else (done.stderr or done.stdout or "no report").strip()[-300:]
            return {"ran": True, "flagged": [],
                    "blocking": [{"rule": "scan-failed", "file": "", "line": 0, "commit": "", "detail": err}]}
    blocking, flagged = [], []
    for f in found:
        item = {"rule": f.get("RuleID", ""), "file": f.get("File", ""), "line": f.get("StartLine", 0),
                "commit": (f.get("Commit") or "")[:10]}
        (flagged if item["rule"] in FLAG_ONLY_RULES else blocking).append(item)
    return {"ran": True, "blocking": blocking, "flagged": flagged}


def describe_findings(findings: list, limit: int = 15) -> str:
    lines = [f"  {f['rule']}: {f['file']}:{f['line']}" + (f" ({f['commit']})" if f.get("commit") else "")
             + (f" -- {f['detail']}" if f.get("detail") else "") for f in findings[:limit]]
    if len(findings) > limit:
        lines.append(f"  ... and {len(findings) - limit} more")
    return "\n".join(lines)


def push_project(project_path: os.PathLike | str, timeout: int = PUSH_TIMEOUT,
                 scan: bool = True) -> dict:
    """Push the current branch of ``project_path`` to origin.  Never raises.

    With *scan*, blocking leak findings stop the push (``leak_blocked``);
    flag-only findings are returned as ``leak_flags`` alongside the push."""
    path = Path(project_path)
    if not (path / ".git").exists():
        return {"ok": False, "skipped": True, "error": f"{path} is not a git repository"}
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/usr/bin/false"}

    def _git(*args, t=30):
        return subprocess.run(["git", *args], cwd=str(path), capture_output=True,
                              text=True, timeout=t, env=env)

    try:
        if "origin" not in _git("remote").stdout.split():
            return {"ok": False, "skipped": True, "error": "no origin remote"}
        branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if not branch or branch == "HEAD":
            return {"ok": False, "error": "detached HEAD; nothing to push"}
        extra: dict = {}
        if scan:
            found = leak_scan(path)
            if found.get("note"):
                extra["leak_scan"] = found["note"]
            if found["blocking"]:
                return {"ok": False, "branch": branch, "leak_blocked": True,
                        "findings": found["blocking"], "leak_flags": found["flagged"],
                        "error": "Push blocked: the commits not yet on origin contain secrets or private "
                                 "names (project repos may be public). Remove them from the files; the "
                                 "operator must also rewrite the unpushed commits before the push can go "
                                 "through.\n" + describe_findings(found["blocking"])}
            if found["flagged"]:
                extra["leak_flags"] = found["flagged"]
        r = _git("push", "origin", f"HEAD:refs/heads/{branch}", t=timeout)
        out = (r.stdout + r.stderr).strip()
        if r.returncode != 0:
            return {"ok": False, "branch": branch, "error": out[-2000:] or f"git push exited {r.returncode}", **extra}
        return {"ok": True, "branch": branch, "output": out[-2000:], **extra}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"git push timed out after {timeout}s"}
    except Exception as exc:
        return {"ok": False, "error": f"git push failed: {exc}"}


def _git_env() -> dict:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/usr/bin/false"}


def fetch_project(project_path: os.PathLike | str, timeout: int = FETCH_TIMEOUT) -> dict:
    """``git fetch origin --prune`` in the project repo.  Never raises.

    Returns the default remote branch and, for the project's current branch,
    how far it is ahead of / behind that branch, so callers can decide
    whether a merge is needed."""
    path = Path(project_path)
    if not (path / ".git").exists():
        return {"ok": False, "skipped": True, "error": f"{path} is not a git repository"}
    env = _git_env()

    def _git(*args, t=30):
        return subprocess.run(["git", *args], cwd=str(path), capture_output=True,
                              text=True, timeout=t, env=env)

    try:
        if "origin" not in _git("remote").stdout.split():
            return {"ok": False, "skipped": True, "error": "no origin remote"}
        r = _git("fetch", "--prune", "origin", t=timeout)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stdout + r.stderr).strip()[-2000:] or "git fetch failed"}
        head = _git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
        default = head.split("/", 1)[1] if head.startswith("origin/") else ""
        if not default:
            for cand in ("main", "master"):
                if _git("rev-parse", "--verify", "-q", f"refs/remotes/origin/{cand}").returncode == 0:
                    default = cand
                    break
        out = {"ok": True, "default_branch": default or "main"}
        if default:
            counts = _git("rev-list", "--left-right", "--count", f"HEAD...origin/{default}").stdout.split()
            if len(counts) == 2:
                out["ahead"], out["behind"] = int(counts[0]), int(counts[1])
        return out
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"git fetch timed out after {timeout}s"}
    except Exception as exc:
        return {"ok": False, "error": f"git fetch failed: {exc}"}


def is_rejected_push(result: dict) -> bool:
    """True when a push failed because origin has commits we don't."""
    err = (result or {}).get("error", "") or ""
    return any(k in err for k in ("[rejected]", "non-fast-forward", "fetch first", "Updates were rejected"))
