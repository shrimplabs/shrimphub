"""Unreal Engine project support: engine discovery, build command, error parsing.

Kept separate from validation.py so the Unreal-specific pieces (``.uproject``
parsing, engine/Xcode resolution, UnrealBuildTool output) are testable without
a real engine install.  Only C++ projects are built: a Blueprint-only project
(no ``Source/``) has nothing an agent can compile, so validation skips it.

Configuration (config.json, mirrored into env by api.create_app):
  unreal_engine_path    engine root, e.g. "/Users/Shared/Epic Games/UE_5.8"
                        (env UNREAL_ENGINE_PATH). Default: the launcher install
                        matching the project's EngineAssociation, else newest.
  unreal_xcode_path     Xcode.app to build with, exported as DEVELOPER_DIR
                        (env UNREAL_XCODE_PATH). UE 5.8 rejects Xcode 26.4, so
                        a second, older Xcode is normal on a build Mac.
  unreal_build_timeout  seconds for one editor-target build (default 1800).
  unreal_max_builds     builds allowed at once across ALL Unreal projects and
                        agents (default 1). Agents themselves run concurrently;
                        each build takes 8-16 GB, so builds queue for a slot.
  unreal_build_jobs     compile actions per build (UBT -MaxParallelActions);
                        0 = UBT decides. Lower it to fit two builds in RAM.
"""
from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import time
from pathlib import Path
from typing import Iterator, Optional

DEFAULT_BUILD_TIMEOUT = 1800

# Launcher install roots, newest-first search happens inside each.
_ENGINE_ROOTS = {
    "darwin": [Path("/Users/Shared/Epic Games")],
    "windows": [Path("C:/Program Files/Epic Games")],
    "linux": [Path.home() / "UnrealEngine", Path("/opt/UnrealEngine")],
}

# Build outputs that must never be committed or treated as project sources.
GENERATED_DIRS = ("Binaries", "Intermediate", "Saved", "DerivedDataCache")


def find_uproject(path) -> Optional[Path]:
    """The project's .uproject file (root only), or None."""
    try:
        matches = sorted(Path(path).glob("*.uproject"))
    except OSError:
        return None
    return matches[0] if matches else None


def read_uproject(uproject: Path) -> dict:
    try:
        return json.loads(uproject.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def has_cpp_source(project_path) -> bool:
    """True when the project has C++ modules (a Source/ dir with .Build.cs)."""
    source = Path(project_path) / "Source"
    try:
        return source.is_dir() and any(source.rglob("*.Build.cs"))
    except OSError:
        return False


def editor_target(project_path, uproject: Path) -> str:
    """Name of the editor build target.

    Prefer an explicit Source/<X>Editor.Target.cs; fall back to the UE
    convention <ProjectName>Editor.
    """
    source = Path(project_path) / "Source"
    try:
        targets = sorted(source.glob("*Editor.Target.cs"))
    except OSError:
        targets = []
    if targets:
        return targets[0].name[: -len(".Target.cs")]
    return f"{uproject.stem}Editor"


def _platform_key() -> str:
    system = platform.system().lower()
    return "darwin" if system == "darwin" else "windows" if system == "windows" else "linux"


def _version_key(path: Path) -> tuple:
    nums = re.findall(r"\d+", path.name)
    return tuple(int(n) for n in nums)


def resolve_engine_root(engine_association: str = "", configured: str = "") -> Optional[Path]:
    """Engine root directory, or None when no engine can be found.

    Order: explicit config/env, the launcher install matching the project's
    EngineAssociation ("5.8" -> UE_5.8), then the newest UE_* install.
    """
    explicit = configured or os.environ.get("UNREAL_ENGINE_PATH", "")
    if explicit:
        root = Path(explicit).expanduser()
        return root if root.is_dir() else None
    for base in _ENGINE_ROOTS[_platform_key()]:
        if not base.is_dir():
            continue
        if engine_association:
            exact = base / f"UE_{engine_association}"
            if exact.is_dir():
                return exact
        try:
            installs = sorted((p for p in base.glob("UE_*") if p.is_dir()), key=_version_key, reverse=True)
        except OSError:
            installs = []
        if installs:
            return installs[0]
    return None


def build_script(engine_root: Path, key: str = "") -> Path:
    key = key or _platform_key()
    if key == "windows":
        return engine_root / "Engine/Build/BatchFiles/Build.bat"
    folder = "Mac" if key == "darwin" else "Linux"
    return engine_root / f"Engine/Build/BatchFiles/{folder}/Build.sh"


def platform_name(key: str = "") -> str:
    return {"darwin": "Mac", "windows": "Win64", "linux": "Linux"}[key or _platform_key()]


def build_command(engine_root: Path, project_path, uproject: Path, jobs: int = 0,
                  key: str = "") -> list[str]:
    """UnrealBuildTool invocation that compiles the project's editor target.

    *key* ("darwin" / "linux" / "windows") targets another machine's platform;
    the remote build worker passes "linux" with PurePosixPath engine/project paths.
    """
    cmd = [
        str(build_script(engine_root, key)),
        editor_target(project_path, uproject),
        platform_name(key),
        "Development",
        f"-Project={uproject}",
        # UBT's mutex is one per engine install, so with it every build slot
        # queued behind one UBT (minutes of waiting for ~30s builds). Slots
        # already keep builds apart: each has its own tree and outputs.
        "-NoMutex",
        # Concurrent UBTs would also share one Log.txt and rotate it under
        # each other, so each tree gets its own.
        f"-Log={uproject.parent / 'Saved' / 'UnrealBuildTool' / 'UBT.log'}",
        "-NoHotReloadFromIDE",
        # Local builds run inside the agent sandbox, where Unreal Build
        # Accelerator's shared memory/socket session hangs UBT after linking;
        # on the worker, concurrent UBA sessions would contend for its port.
        "-NoUBA",
    ]
    if jobs > 0:
        cmd.append(f"-MaxParallelActions={jobs}")
    return cmd


class BuildSlotTimeout(TimeoutError):
    pass


@contextlib.contextmanager
def build_slot(lock_dir: Path, max_builds: int = 1, wait: float = 3600,
               poll: float = 2.0) -> Iterator[int]:
    """Hold one of *max_builds* machine-wide build slots while the block runs.

    Slots are flock()ed files, so they are shared by the controller and every
    agent process and are released automatically if a holder dies. Waits up to
    *wait* seconds for a free slot, then raises BuildSlotTimeout.
    """
    import fcntl

    lock_dir = Path(lock_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    from swarm import unreal_timing

    slots = max(1, max_builds)
    pool = "remote" if lock_dir.name == "remote" else "local"
    started = time.monotonic()
    deadline = started + wait
    while True:
        for i in range(slots):
            fh = open(lock_dir / f"unreal-build-slot-{i}.lock", "a+")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                continue
            unreal_timing.record("slot_wait", time.monotonic() - started, where=pool, slots=slots)
            try:
                yield i
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
            return
        if time.monotonic() >= deadline:
            unreal_timing.record("slot_wait", time.monotonic() - started, where=pool, ok=False, slots=slots)
            raise BuildSlotTimeout(f"no Unreal build slot free after {wait:.0f}s ({slots} slot(s))")
        time.sleep(poll)


def build_env(base_env: Optional[dict] = None, xcode_path: str = "") -> dict:
    """Environment for a build: points DEVELOPER_DIR at the configured Xcode."""
    env = dict(os.environ if base_env is None else base_env)
    xcode = xcode_path or env.get("UNREAL_XCODE_PATH", "")
    if xcode and _platform_key() == "darwin":
        app = Path(xcode).expanduser()
        developer = app if app.name == "Developer" else app / "Contents/Developer"
        env["DEVELOPER_DIR"] = str(developer)
    return env


# clang / MSVC / UnrealBuildTool error shapes:
#   /p/Source/Game/Foo.cpp:12:5: error: use of undeclared identifier 'x'
#   D:\p\Source\Game\Foo.cpp(12): error C2065: 'x': undeclared identifier
#   ERROR: Could not find definition for module 'Game'
_ERROR_RE = re.compile(
    r"(?:^|\s)(?:fatal\s+)?error(?:\s+[A-Z]+\d+)?\s*:|^ERROR:|LogCompile:\s*Error:",
    re.IGNORECASE,
)
_WARNING_RE = re.compile(r"(?::|\)\s*:)\s*warning\b", re.IGNORECASE)
_LOCATION_RE = re.compile(r"^(?P<file>.*?)(?::(?P<line>\d+)(?::\d+)?|\((?P<mline>\d+)(?:,\d+)?\))\s*:")


def error_lines(output: str) -> list[str]:
    """Raw compiler / UBT error lines from build output, in order, deduplicated."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or _WARNING_RE.search(line):
            continue
        if _ERROR_RE.search(line) and line not in seen:
            seen.add(line)
            result.append(line)
    return result


def error_signature(line: str) -> str:
    """Stable signature for baseline diffing: file name + message, no line numbers
    or absolute paths (worktree and main checkouts live at different paths)."""
    m = _LOCATION_RE.match(line)
    if m:
        name = re.split(r"[\\/]", m.group("file"))[-1]
        message = line[m.end():].strip()
        return f"{name}: {message}"
    return re.sub(r"\s+", " ", line)


def editor_binary(engine_root: Path, key: str = "") -> Path:
    """The UnrealEditor executable (runs a project as a game with -game)."""
    key = key or _platform_key()
    if key == "darwin":
        return engine_root / "Engine/Binaries/Mac/UnrealEditor.app/Contents/MacOS/UnrealEditor"
    if key == "windows":
        return engine_root / "Engine/Binaries/Win64/UnrealEditor.exe"
    return engine_root / "Engine/Binaries/Linux/UnrealEditor"


# Unattended editor/game runs never start CrashReportClient: on Mac a crashed
# headless editor left one behind per crash, each spinning a core at 100% for
# hours (9 overnight, load average 43). The engine skips the client in
# unattended mode when this editor setting is off (MacPlatformMisc.cpp).
NO_CRASH_REPORTER_ARGS = [
    "-ini:EditorSettings:[/Script/UnrealEd.CrashReportsPrivacySettings]:bSendUnattendedBugReports=False",
]


# The crash folder a client is started with names the crashed project:
# .../CrashReport-UE-<ProjectName>-pid-<pid>-<run uuid>/ (MacPlatformMisc.cpp).
_CRASH_FOLDER_RE = re.compile(r"(?:Crash|Ensure)Report-UE-(.+?)-pid-\d+-")


def reap_crash_reporters(project_names, min_age_seconds: float, *, processes=None, age=None,
                         kill=os.kill) -> list[int]:
    """Kill CrashReportClient processes left by crashed runs of swarm projects.

    The flags above cover runs the swarm starts. An agent that starts the editor
    itself without -unattended still gets a crash dialog nobody will answer; it
    stays on screen for hours. Only a client for one of *project_names* (the
    .uproject names of swarm projects) that is at least *min_age_seconds* old is
    killed. The crash report itself stays on disk.
    """
    from swarm import platform as _platform
    names = {n.lower() for n in project_names if n}
    if not names or min_age_seconds <= 0:
        return []
    reaped: list[int] = []
    for pid, command in (processes or _platform.crash_reporter_processes)().items():
        m = _CRASH_FOLDER_RE.search(command)
        if not m or m.group(1).lower() not in names:
            continue
        seconds = (age or _platform.process_age_seconds)(pid)
        if seconds is None or seconds < min_age_seconds:
            continue
        try:
            kill(pid, 9)
            reaped.append(pid)
        except OSError:
            pass
    return reaped


def reap_project_crash_reporters(workspace, projects, minutes: float, *, processes=None, **kwargs) -> list[int]:
    """Monitor entry point: reap for the Unreal projects among *projects* in *workspace*."""
    from swarm import platform as _platform
    if not minutes or minutes <= 0:
        return []
    clients = (processes or _platform.crash_reporter_processes)()
    if not clients:  # the usual case: skip the project scan
        return []
    names = set()
    for name in projects:
        uproject = find_uproject(Path(workspace) / name)
        if uproject is not None:
            names.add(uproject.stem)
    return reap_crash_reporters(names, float(minutes) * 60, processes=lambda: clients, **kwargs)


def game_command(engine_root: Path, uproject: Path, state_port: int, harness_port: int, *,
                 harness: bool = False, offscreen: bool = False,
                 resolution: tuple[int, int] = (1280, 720)) -> list[str]:
    """Run *uproject* as a game with the SwarmQA servers on the given ports.

    The project's default map and GameMode are used. ``offscreen`` renders
    without a window (-RenderOffScreen): screenshots still work, unlike
    -nullrhi, and no window steals focus.
    """
    cmd = [str(editor_binary(engine_root)), str(uproject), "-game", "-windowed",
           f"-ResX={resolution[0]}", f"-ResY={resolution[1]}",
           f"-StatePort={state_port}", f"-HarnessPort={harness_port}",
           "-nosound", "-unattended", "-nosplash", "-NoLoadingScreen", "-log", *NO_CRASH_REPORTER_ARGS]
    if harness:
        cmd.append("-TestHarness")
    if offscreen:
        cmd.append("-RenderOffScreen")
    return cmd
