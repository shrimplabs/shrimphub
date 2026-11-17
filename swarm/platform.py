"""Platform-aware runtime helpers used by validation, QA, and docs-facing flows."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def popen_session_kwargs() -> dict:
    """Return subprocess kwargs that create an isolated process group/session."""
    if is_windows():
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    setsid = getattr(os, "setsid", None)
    return {"preexec_fn": setsid} if setsid else {}


def kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a subprocess and its child tree in a platform-aware way."""
    if proc.poll() is not None:
        return
    if is_windows():
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return
        except Exception:
            proc.kill()
            return

    import signal

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        proc.kill()


def kill_pid_tree(pid: int) -> None:
    """Terminate a process tree by PID in a platform-aware way."""
    if is_windows():
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return
        except Exception:
            os.kill(pid, 9)
            return

    import signal

    # Kill every descendant, not just the agent: run_command starts each shell
    # command in its own session (so a timeout kills only that command), which
    # puts children such as a headless UnrealEditor outside the agent's
    # process group. Left alive they keep writing into a removed worktree.
    for child in reversed(_descendant_pids(pid)):  # leaves first, so nothing respawns
        try:
            # Only a process that leads its own group (setsid) has its group
            # killed -- never the group of whoever started it.
            if os.getpgid(child) == child:
                os.killpg(child, signal.SIGKILL)
            else:
                os.kill(child, signal.SIGKILL)
        except Exception:
            continue
    # The agent itself last; ProcessLookupError still reaches the caller
    # (the kill endpoint reports "already exited" from it).
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        os.kill(pid, signal.SIGKILL)


def _descendant_pids(pid: int) -> list:
    """All descendants of ``pid`` (POSIX, via ps), parents before children."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:
        return []
    children: dict = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, queue = [], list(children.get(pid, []))
    while queue:
        child = queue.pop(0)
        if child in found or child == pid:
            continue
        found.append(child)
        queue.extend(children.get(child, []))
    return found


def _candidate_godot_paths() -> list[Path]:
    candidates: list[Path] = []
    for env_var in ("GODOT_PATH",):
        value = os.environ.get(env_var)
        if value:
            candidates.append(Path(value).expanduser())

    for name in ("godot", "godot4", "Godot"):
        resolved = shutil.which(name)
        if resolved:
            candidates.append(Path(resolved))

    for raw in (
        "/opt/homebrew/bin/godot",
        "/usr/local/bin/godot",
        "/usr/bin/godot",
    ):
        candidates.append(Path(raw))

    windows_roots = [
        os.environ.get("PROGRAMFILES"),
        os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    for root in filter(None, windows_roots):
        base = Path(root)
        candidates.extend(
            [
                base / "Godot" / "Godot.exe",
                base / "Godot" / "godot.exe",
                base / "Programs" / "Godot" / "Godot.exe",
            ]
        )
        candidates.extend(base.glob("Godot*/*.exe"))

    return candidates


def _expanded_godot_candidates(candidate: Path) -> list[Path]:
    """Return executable candidates represented by a configured Godot path."""
    expanded = candidate.expanduser()
    candidates = [expanded]
    try:
        if not expanded.is_dir():
            return candidates
    except OSError:
        return candidates

    if is_windows():
        windows_exes = sorted(set(expanded.glob("Godot*.exe")) | set(expanded.glob("godot*.exe")))
        candidates.extend([path for path in windows_exes if path.name.lower().endswith("_console.exe")])
        candidates.extend([path for path in windows_exes if not path.name.lower().endswith("_console.exe")])
    elif is_macos():
        candidates.extend(sorted(expanded.glob("*.app/Contents/MacOS/Godot*")))
        candidates.extend(sorted(expanded.glob("Godot*.app/Contents/MacOS/Godot*")))
    else:
        candidates.extend(
            [
                expanded / "godot",
                expanded / "godot4",
                expanded / "Godot",
            ]
        )
    return candidates


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and (is_windows() or os.access(path, os.X_OK))
    except OSError:
        return False


def resolve_godot_binary(project: str | None = None) -> str:
    """Return the best available Godot executable path or a generic command name.

    If ``project`` is listed in config ``xogot_projects`` and ``xogot_path``
    is set, returns the Xogot binary instead of standard Godot.
    """
    if project:
        try:
            import json as _json
            from pathlib import Path as _Path
            _cfg_file = _Path(__file__).parent.parent / "config.json"
            _cfg = _json.loads(_cfg_file.read_text()) if _cfg_file.exists() else {}
            if project in _cfg.get("xogot_projects", []):
                xogot = _cfg.get("xogot_path", "")
                if xogot and _is_executable_file(_Path(xogot)):
                    return xogot
        except Exception:
            pass

    for candidate in _candidate_godot_paths():
        for expanded in _expanded_godot_candidates(candidate):
            if _is_executable_file(expanded):
                return str(expanded)
    return "godot"


def godot_binary_available(command: str | None = None) -> bool:
    candidate = command or resolve_godot_binary()
    if not candidate:
        return False
    path = Path(candidate).expanduser()
    if _is_executable_file(path):
        return True
    return shutil.which(candidate) is not None


def process_parents() -> dict[int, int]:
    """Return {pid: parent pid} for every process (POSIX, via ps); {} on error."""
    if is_windows():
        return {}
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:
        return {}
    parents: dict[int, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parents[int(parts[0])] = int(parts[1])
    return parents


def orphaned_game_pids(games: dict[int, str], agent_pids, agent_paths,
                       parents: dict[int, int]) -> set[int]:
    """Return the pids in ``games`` ({pid: command line}) that no live agent owns.

    A game is owned when a live agent is one of its ancestors at any depth, or
    when its command line names a live agent's worktree.  With no process
    table (``parents`` empty) ownership cannot be told, so nothing is an orphan.
    """
    if not parents:
        return set()
    agent_pids = set(agent_pids)
    paths = [str(p).rstrip("/") for p in agent_paths if p]
    orphans = set()
    for pid, command in games.items():
        owned, seen, cur = False, set(), pid
        while cur in parents and cur not in seen:
            seen.add(cur)
            cur = parents[cur]
            if cur in agent_pids:
                owned = True
                break
        if not owned and any(path in (command or "") for path in paths):
            owned = True
        if not owned:
            orphans.add(pid)
    return orphans


def godot_processes() -> dict[int, str]:
    """Return {pid: full command line} for running Godot processes.

    A process counts as Godot when its executable name contains "godot" (the
    same test the old ``ps -o comm=`` checks made), not merely an argument.

    Uses pgrep, not ps: /bin/ps is setuid on macOS and the agent seatbelt
    profile refuses to exec setuid binaries, so a ps call from inside a
    sandboxed agent fails with EPERM.  Returns {} on Windows or on error.
    """
    if is_windows():
        return {}
    flags = "-lf" if is_macos() else "-af"
    try:
        result = subprocess.run(
            ["pgrep", flags, "-i", "godot"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return {}
    procs: dict[int, str] = {}
    for line in result.stdout.splitlines():
        pid_str, _, command = line.strip().partition(" ")
        exe = os.path.basename(command.split(" ", 1)[0]).lower()
        if pid_str.isdigit() and "godot" in exe:
            procs[int(pid_str)] = command
    return procs


def unreal_game_processes() -> dict[int, str]:
    """Return {pid: command line} for Unreal processes running a project as a
    game (UnrealEditor ... -game), as launched for QA by qa_tools."""
    if is_windows():
        return {}
    flags = "-lf" if is_macos() else "-af"
    try:
        result = subprocess.run(["pgrep", flags, "UnrealEditor"], capture_output=True, text=True, timeout=5)
    except Exception:
        return {}
    procs: dict[int, str] = {}
    for line in result.stdout.splitlines():
        pid_str, _, command = line.strip().partition(" ")
        if pid_str.isdigit() and " -game" in command and "-StatePort=" in command:
            procs[int(pid_str)] = command
    return procs


_CRASH_CLIENT_RE = re.compile(r"(?:^|/)CrashReportClient(?:-[\w-]+)?(?=\s|$)")


def crash_reporter_processes() -> dict[int, str]:
    """Return {pid: command line} for running Unreal CrashReportClient processes."""
    if is_windows():
        return {}
    flags = "-lf" if is_macos() else "-af"
    try:
        result = subprocess.run(["pgrep", flags, "CrashReportClient"], capture_output=True, text=True, timeout=5)
    except Exception:
        return {}
    procs: dict[int, str] = {}
    for line in result.stdout.splitlines():
        pid_str, _, command = line.strip().partition(" ")
        # The engine path may hold spaces ("Epic Games"), so match the binary anywhere.
        if pid_str.isdigit() and _CRASH_CLIENT_RE.search(command):
            procs[int(pid_str)] = command
    return procs


def process_age_seconds(pid: int) -> float | None:
    """Seconds since *pid* started, or None when it is gone or ps fails.

    Controller only: sandboxed agents cannot run ps (see godot_processes).
    """
    try:
        etime = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)],
                               capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return None
    m = re.fullmatch(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)", etime)  # [[dd-]hh:]mm:ss
    if not m:
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
    return float(((days * 24 + hours) * 60 + minutes) * 60 + seconds)


def kill_godot_children(parent_pid: int) -> None:
    """Kill any Godot processes that are children of parent_pid.

    Called when an agent process is killed so its spawned game windows don't
    linger as orphans.  Uses pgrep -P on Unix; falls back to a full pkill only
    if pgrep is unavailable.
    """
    if is_windows():
        # On Windows just let kill_process_tree handle it via TASKKILL /T
        return
    try:
        result = subprocess.run(
            ["pgrep", "-P", str(parent_pid)],
            capture_output=True, text=True, timeout=5,
        )
        child_pids = [int(p) for p in result.stdout.split() if p.strip().isdigit()]
        godot_pids = godot_processes()
        for child_pid in child_pids:
            # Only kill if the child is actually Godot
            if child_pid in godot_pids:
                try:
                    os.kill(child_pid, 9)
                except ProcessLookupError:
                    pass
    except Exception:
        pass


def kill_existing_godot() -> None:
    """Kill any running Godot processes before launching a new QA game instance.

    Needed so stale processes don't hold port 11009 (StateServer) and block the
    new game from binding it.
    """
    if is_windows():
        # taskkill /F /IM <name> /T — force-kill the process tree by image name.
        # Godot executables on Windows are named Godot_v*.exe; match both the
        # versioned name and a plain "godot.exe" fallback.
        for name in ("Godot_v*.exe", "godot.exe"):
            subprocess.run(
                ["taskkill", "/F", "/FI", f"IMAGENAME eq {name}", "/T"],
                capture_output=True,
            )
    else:
        # pkill matches any process whose command line contains "godot" (case-insensitive on Linux).
        subprocess.run(["pkill", "-9", "-f", "godot"], capture_output=True)


def shell_quote_command_arg(value: str | Path) -> str:
    """Quote a command argument for the host shell."""
    raw = str(value)
    if is_windows():
        escaped = raw.replace('"', r'\"')
        return f'"{escaped}"' if any(ch.isspace() for ch in raw) else escaped
    return shlex.quote(raw)


def project_venv_executable(project_root: str | Path, executable: str) -> Path:
    """Return the canonical project-local virtualenv executable path for this OS."""
    root = Path(project_root)
    if is_windows():
        suffixes = [".exe", ".bat", ".cmd", ""]
        for suffix in suffixes:
            candidate = root / ".venv" / "Scripts" / f"{executable}{suffix}"
            if candidate.exists():
                return candidate
        return root / ".venv" / "Scripts" / f"{executable}.exe"
    return root / ".venv" / "bin" / executable


def macos_gui_automation_available() -> bool:
    return is_macos() and shutil.which("osascript") is not None


def macos_gui_automation_error(feature: str) -> str:
    return (
        f"{feature} requires macOS GUI automation support "
        "(osascript/System Events or equivalent tooling)."
    )
