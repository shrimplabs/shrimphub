"""Remote Unreal build worker: compile on another machine over SSH.

The controller and agents stay on this machine; only the build moves. For each
build the project's working tree (uncommitted changes included, minus .git and
build outputs) is rsynced into a per-slot directory on the worker, and
UnrealBuildTool runs there. Each slot keeps its own Intermediate/ and
Binaries/, so successive builds in a slot are incremental. Slots are the same
flock()ed files as local builds (swarm.unreal.build_slot), held on THIS
machine, since the controller is the only dispatcher to the worker.

When the worker is unreachable (laptop asleep, off the LAN) the caller falls
back to a local build.

Configuration (config.json):
  unreal_build_host         ssh target, e.g. "ubuild@build-worker". Empty
                            = remote builds off. Uses the operator's ssh keys
                            and known_hosts (connect once by hand first).
  unreal_remote_workspace   build root on the worker (default "swarm-builds",
                            relative to the remote user's home)
  unreal_remote_engine_path engine root on the worker (default "UnrealEngine/UE_5.8")
  unreal_remote_max_builds  concurrent builds on the worker (default 2)
"""
from __future__ import annotations

import re
import shlex
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Optional

from swarm import unreal, unreal_timing

DEFAULT_WORKSPACE = "swarm-builds"
DEFAULT_ENGINE = "UnrealEngine/UE_5.8"
HEALTH_TTL = 60.0

_SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=30"]
# Never shipped to the worker: VCS data and every build output, including the
# ones inside Plugins/*/ (the worker keeps its own).
# qa-game*.log is written on the worker; excluded so --delete keeps it and a
# failed launch can still report its tail.
_RSYNC_EXCLUDES = [".git/", ".wt-*/", "qa-game*.log"] + [f"{d}/" for d in unreal.GENERATED_DIRS]

# Agent-visible text never names the worker: agents copy what tools tell them
# into project notes (AGENT_KNOWLEDGE.md), and project repos can be public.
WORKER = "the remote build worker"


_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def _scrub(text: str, host: str) -> str:
    """*text* with the ssh target, its hostname and the hostname's first label
    (ssh prints whichever form resolved) replaced by WORKER, and IPv4 addresses
    masked. One pass, whole names only: a short name must not match inside words."""
    hostname = host.rsplit("@", 1)[-1]
    label = hostname.split(".", 1)[0]
    names = sorted({n for n in (host, hostname, label) if len(n) >= 3}, key=len, reverse=True)
    if names:
        pattern = r"(?<![\w.-])(?:" + "|".join(map(re.escape, names)) + r")(?![\w-])"
        text = re.sub(pattern, WORKER, text)
    return _IPV4.sub("<ip>", text)


class RemoteUnavailable(RuntimeError):
    """The worker could not be prepared or synced; build locally instead."""


_health_lock = threading.Lock()
_health: dict[str, tuple[float, bool]] = {}


def _remote_path(raw: str, default: str) -> PurePosixPath:
    """Worker-side path. "~/x" and "x" are both relative to the remote home:
    commands run from there, and a quoted "~" would not be expanded."""
    value = (raw or default).strip()
    if value.startswith("~/"):
        value = value[2:]
    return PurePosixPath(value)


def is_available(host: str, run=subprocess.run) -> bool:
    """True if *host* answers over SSH; cached for HEALTH_TTL seconds so an
    asleep laptop costs one 5 s timeout per minute, not one per build."""
    if not host:
        return False
    now = time.monotonic()
    with _health_lock:
        cached = _health.get(host)
        if cached and now - cached[0] < HEALTH_TTL:
            return cached[1]
    try:
        ok = run(["ssh", *_SSH_OPTS, host, "true"], capture_output=True, timeout=15).returncode == 0
    except Exception:
        ok = False
    with _health_lock:
        _health[host] = (now, ok)
    return ok


def slot_dir(workspace: PurePosixPath, project: str, slot: int) -> PurePosixPath:
    return workspace / project / f"slot-{slot}"


def sync_command(project_path: Path, host: str, remote_dir: PurePosixPath) -> list[str]:
    # Not -a: preserving source mtimes made a tree switch (main -> an older
    # agent worktree) look older than the worker's UHT output, so generated
    # code was never refreshed and the build failed. Checksums pick the
    # changed files; they land with a fresh mtime, so UBT rebuilds just those.
    cmd = ["rsync", "-rlpD", "--checksum", "--delete", "-e", "ssh " + " ".join(_SSH_OPTS)]
    for pattern in _RSYNC_EXCLUDES:
        cmd += ["--exclude", pattern]
    return cmd + [f"{project_path}/", f"{host}:{remote_dir}/"]


def remote_build_command(host: str, engine: PurePosixPath, remote_dir: PurePosixPath,
                         project_path: Path, uproject: Path, jobs: int = 0) -> list[str]:
    ubt = unreal.build_command(engine, project_path, remote_dir / uproject.name, jobs, key="linux")
    # Relative worker paths are relative to the remote home; anchor them to
    # "$HOME" (left unquoted so the remote shell expands it), since Build.sh
    # changes directory before UnrealBuildTool resolves -Project.
    def _anchored(path: PurePosixPath) -> str:
        return shlex.quote(str(path)) if path.is_absolute() else f'"$HOME"/{shlex.quote(str(path))}'
    args = [_anchored(PurePosixPath(ubt[0]))]
    for arg in ubt[1:]:
        flag = next((f for f in ("-Project=", "-Log=") if arg.startswith(f)), None)
        if flag:
            args.append(flag + _anchored(PurePosixPath(arg[len(flag):])))
        else:
            args.append(shlex.quote(arg))
    return ["ssh", *_SSH_OPTS, host, " ".join(args)]


def build(project: str, project_path: Path, uproject: Path, *, host: str, lock_dir: Path,
          workspace: str = "", engine: str = "", max_builds: int = 2, jobs: int = 0,
          timeout: int = unreal.DEFAULT_BUILD_TIMEOUT,
          run=subprocess.run) -> subprocess.CompletedProcess:
    """Sync *project_path* to the worker and build its editor target there.

    Raises RemoteUnavailable if the worker cannot be prepared or synced,
    unreal.BuildSlotTimeout if no remote slot frees up within *timeout*,
    subprocess.TimeoutExpired if the build itself overruns."""
    ws = _remote_path(workspace, DEFAULT_WORKSPACE)
    engine_root = _remote_path(engine, DEFAULT_ENGINE)
    with unreal.build_slot(Path(lock_dir) / "remote", max_builds, wait=timeout) as slot:
        remote_dir = slot_dir(ws, project, slot)
        for step, cmd, limit in (
            ("prepare", ["ssh", *_SSH_OPTS, host, f"mkdir -p {shlex.quote(str(remote_dir))}"], 60),
            ("sync", sync_command(project_path, host, remote_dir), 600),
        ):
            try:
                with unreal_timing.timed(step, where="remote", purpose="build") as t:
                    done = run(cmd, capture_output=True, text=True, timeout=limit)
                    t["ok"] = done.returncode == 0
            except (OSError, subprocess.TimeoutExpired) as e:
                raise RemoteUnavailable(_scrub(f"remote {step} failed on {WORKER}: {e}", host)) from e
            if done.returncode != 0:
                with _health_lock:
                    _health.pop(host, None)
                raise RemoteUnavailable(
                    _scrub(f"remote {step} failed on {WORKER}: {(done.stderr or done.stdout or '').strip()[-500:]}", host))
        with unreal_timing.timed("compile", where="remote", purpose="build") as t:
            done = run(remote_build_command(host, engine_root, remote_dir, project_path, uproject, jobs),
                       capture_output=True, text=True, timeout=timeout)
            t["ok"] = done.returncode == 0
        return done


# ---------------------------------------------------------------------------
# Remote QA games
#
# QA agents are sandboxed (no ~/.ssh), so the CONTROLLER runs QA games on the
# worker: it syncs the project into a per-project "qa" directory, builds the
# editor target there, starts the game off-screen on the worker's GPU, and
# forwards the StateServer/TestHarness ports to this machine over ssh. The
# game binds 127.0.0.1 on the worker; only the tunnel reaches it.
# ---------------------------------------------------------------------------

DEFAULT_READY_TIMEOUT = 420  # first launch compiles shaders (~3 min on an RTX 3070)

DEFAULT_SLOT_WAIT = 600     # how long a launch waits for another agent's game

_games_lock = threading.Lock()
_games: dict[tuple[str, bool], dict] = {}
# One QA game per project: they share the worker's qa directory and its 8 GB
# GPU. The slot belongs to the task that launched it until that task stops
# its game or its agent exits; another agent's launch waits instead of
# killing the game under it (two agents on one project kept doing that).
_slot_free = threading.Condition(_games_lock)
_owners: dict[str, str] = {}


def _claim_slot(project: str, owner: Optional[str], owner_alive, wait: float) -> Optional[str]:
    """Take the project's QA game slot for *owner*. Returns None once held,
    else the task still holding it after *wait* seconds. An operator launch
    (owner None) takes the slot unconditionally, as before."""
    with _slot_free:
        if owner is None:
            _owners.pop(project, None)
            return None
        deadline = time.monotonic() + wait
        while True:
            holder = _owners.get(project)
            if holder is None or holder == owner or not owner_alive(holder):
                _owners[project] = owner
                return None
            left = deadline - time.monotonic()
            if left <= 0:
                return holder
            _slot_free.wait(min(left, 15))


def _release_slot(project: str, owner: Optional[str]) -> None:
    with _slot_free:
        if owner is not None and _owners.get(project) == owner \
                and not any(p == project for p, _ in _games):
            del _owners[project]
            _slot_free.notify_all()


def qa_dir(workspace: PurePosixPath, project: str) -> PurePosixPath:
    return workspace / project / "qa"


def _ssh(host: str, script: str) -> list[str]:
    return ["ssh", *_SSH_OPTS, host, script]


def _home(path: PurePosixPath) -> str:
    return shlex.quote(str(path)) if path.is_absolute() else f'"$HOME"/{shlex.quote(str(path))}'


def remote_game_script(engine: PurePosixPath, remote_dir: PurePosixPath, uproject_name: str,
                       state_port: int, harness_port: int, harness: bool) -> str:
    """Shell script (run over ssh) that starts the game detached and prints its pid."""
    editor = engine / "Engine/Binaries/Linux/UnrealEditor"
    args = ["-game", "-RenderOffScreen", "-ResX=1280", "-ResY=720",
            f"-StatePort={state_port}", f"-HarnessPort={harness_port}",
            "-nosound", "-unattended", "-nosplash", "-NoLoadingScreen", "-log",
            *(shlex.quote(a) for a in unreal.NO_CRASH_REPORTER_ARGS)]
    if harness:
        args.append("-TestHarness")
    # "cd X; nohup G &" (not "cd X && nohup G &"): with && the whole list is
    # backgrounded in a subshell that holds ssh's stdout open (ssh never
    # returns) and $! is the subshell, not the game.
    return (f"cd {_home(remote_dir)} || exit 1; "
            f"nohup {_home(editor)} {_home(remote_dir / uproject_name)} {' '.join(args)} "
            f"> qa-game.log 2>&1 < /dev/null & echo $!")


def tunnel_command(host: str, state_port: int, harness_port: int) -> list[str]:
    return ["ssh", *_SSH_OPTS, "-N", "-o", "ExitOnForwardFailure=yes",
            "-L", f"127.0.0.1:{state_port}:127.0.0.1:{state_port}",
            "-L", f"127.0.0.1:{harness_port}:127.0.0.1:{harness_port}", host]


def kill_stray_games(host: str, remote_dir: PurePosixPath, uproject_name: str,
                     run=subprocess.run) -> None:
    """Kill every game on the worker running this project's QA build.

    ``_games`` is in memory, so after a controller restart it no longer knows
    the games started before it; those kept their GPU memory and the next
    launch failed to create a Vulkan device (8 GB laptop GPU, two strays).
    """
    pattern = shlex.quote(f"{remote_dir}/{uproject_name} -game")
    script = f"pkill -f {pattern} 2>/dev/null; sleep 2; pkill -9 -f {pattern} 2>/dev/null; true"
    try:
        run(_ssh(host, script), capture_output=True, text=True, timeout=60)
    except Exception:
        pass


def stop_game(project: str, harness: bool = False, run=subprocess.run,
              owner: Optional[str] = None) -> dict:
    """Stop a remote QA game and its tunnel, and give up the project's slot.
    Safe to call when none runs. An agent (*owner*) cannot stop a game
    another agent's task holds."""
    with _games_lock:
        holder = _owners.get(project)
    if owner is not None and holder not in (None, owner):
        return {"ok": True, "note": f"The remote game belongs to another agent's task "
                                    f"({holder}); left it running"}
    result = _stop(project, harness, run)
    _release_slot(project, owner)
    return result


def _stop(project: str, harness: bool, run) -> dict:
    with _games_lock:
        game = _games.pop((project, harness), None)
    if not game:
        return {"ok": True, "note": "No remote game running"}
    try:
        run(_ssh(game["host"], f"kill {int(game['remote_pid'])} 2>/dev/null; true"),
            capture_output=True, text=True, timeout=30)
    except Exception:
        pass
    tunnel = game.get("tunnel")
    if tunnel is not None:
        try:
            tunnel.terminate()
            tunnel.wait(timeout=10)
        except Exception:
            pass
    return {"ok": True, "stopped_remote_pid": game["remote_pid"]}


def fetch_game_log(project: str, *, host: str, workspace: str = "", lines: int = 20000,
                   run=subprocess.run) -> dict:
    """The end of the project's last QA game log on the worker (it outlives the game)."""
    remote_log = qa_dir(_remote_path(workspace, DEFAULT_WORKSPACE), project) / "qa-game.log"
    got = run(_ssh(host, f"tail -n {int(lines)} {_home(remote_log)}"),
              capture_output=True, text=True, timeout=60)
    if got.returncode != 0:
        return {"ok": False, "error": _scrub(f"no QA game log on {WORKER} for {project} "
                                             f"({(got.stderr or '').strip()[-200:]})", host)}
    return {"ok": True, "text": got.stdout or "", "source": f"{WORKER}:{remote_log}"}


def launch_game(project: str, project_path: Path, uproject: Path, *, host: str,
                state_port: int, harness_port: int, harness: bool = False,
                workspace: str = "", engine: str = "", jobs: int = 0,
                build_timeout: int = unreal.DEFAULT_BUILD_TIMEOUT,
                ready_timeout: float = DEFAULT_READY_TIMEOUT,
                ready_check=None, run=subprocess.run, popen=subprocess.Popen,
                owner: Optional[str] = None, owner_alive=lambda _task: True,
                slot_wait: float = DEFAULT_SLOT_WAIT) -> dict:
    """Sync, build and start *project* as a QA game on the worker; ports are
    forwarded to 127.0.0.1 here. Raises RemoteUnavailable when the worker
    cannot be prepared (caller falls back to a local game).

    *owner* is the launching agent's task: while another live task holds the
    project's game this waits up to *slot_wait* seconds, then reports busy."""
    holder = _claim_slot(project, owner, owner_alive, slot_wait)
    if holder is not None:
        return {"ok": False, "busy": True, "error": (
            f"Another agent (task {holder}) is using {project}'s remote QA game; waited "
            f"{slot_wait:.0f}s. This is not a game crash. Work without the game "
            f"(read code, unreal_build) and call launch_game again later.")}
    result = None
    try:
        result = _launch_claimed(project, project_path, uproject, host=host, state_port=state_port,
                                 harness_port=harness_port, harness=harness, workspace=workspace,
                                 engine=engine, jobs=jobs, build_timeout=build_timeout,
                                 ready_timeout=ready_timeout, ready_check=ready_check,
                                 run=run, popen=popen)
        return result
    finally:
        if not (result or {}).get("ok"):
            _release_slot(project, owner)


def _launch_claimed(project, project_path, uproject, *, host, state_port, harness_port, harness,
                    workspace, engine, jobs, build_timeout, ready_timeout, ready_check, run, popen) -> dict:
    _stop(project, harness, run)
    ws = _remote_path(workspace, DEFAULT_WORKSPACE)
    engine_root = _remote_path(engine, DEFAULT_ENGINE)
    remote_dir = qa_dir(ws, project)
    kill_stray_games(host, remote_dir, uproject.name, run=run)

    for step, cmd, limit in (
        ("prepare", _ssh(host, f"mkdir -p {_home(remote_dir)}"), 60),
        ("sync", sync_command(project_path, host, remote_dir), 600),
    ):
        try:
            with unreal_timing.timed(step, where="remote", purpose="qa_game") as t:
                done = run(cmd, capture_output=True, text=True, timeout=limit)
                t["ok"] = done.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RemoteUnavailable(_scrub(f"remote {step} failed on {WORKER}: {e}", host)) from e
        if done.returncode != 0:
            raise RemoteUnavailable(_scrub(f"remote {step} failed on {WORKER}: {(done.stderr or done.stdout or '').strip()[-500:]}", host))

    with unreal_timing.timed("compile", where="remote", purpose="qa_game") as t:
        built = run(remote_build_command(host, engine_root, remote_dir, project_path, uproject, jobs),
                    capture_output=True, text=True, timeout=build_timeout)
        t["ok"] = built.returncode == 0
    if built.returncode != 0:
        out = (built.stdout or "") + (built.stderr or "")
        errors = unreal.error_lines(out)
        return {"ok": False, "error": _scrub(f"game build failed on {WORKER}:\n" + "\n".join(errors[:30] or [out[-3000:]]), host)}

    started = run(_ssh(host, remote_game_script(engine_root, remote_dir, uproject.name,
                                                state_port, harness_port, harness)),
                  capture_output=True, text=True, timeout=60)
    pid_text = (started.stdout or "").strip().splitlines()[-1:] or [""]
    if started.returncode != 0 or not pid_text[0].isdigit():
        return {"ok": False, "error": _scrub(f"could not start the game on {WORKER}: {(started.stderr or '').strip()[-500:]}", host)}
    remote_pid = int(pid_text[0])
    tunnel = popen(tunnel_command(host, state_port, harness_port),
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    game = {"host": host, "remote_pid": remote_pid, "tunnel": tunnel,
            "remote_log": str(remote_dir / "qa-game.log")}
    with _games_lock:
        _games[(project, harness)] = game

    if ready_check is None:
        from swarm.tools.scenario_qa import StateServerClient
        ready_check = lambda: StateServerClient(port=state_port).ping(timeout=2.0)
    launched = time.monotonic()
    deadline = launched + ready_timeout
    while time.monotonic() < deadline:
        if ready_check():
            unreal_timing.record("game_ready", time.monotonic() - launched, where="remote")
            return {"ok": True, "engine": "unreal", "host": WORKER, "remote_pid": remote_pid,
                    "state_port": state_port, "harness_port": harness_port,
                    "remote_log": game["remote_log"]}
        alive = run(_ssh(host, f"kill -0 {remote_pid} 2>/dev/null && echo up"),
                    capture_output=True, text=True, timeout=30)
        if "up" not in (alive.stdout or ""):
            tail = run(_ssh(host, f"tail -40 {_home(remote_dir / 'qa-game.log')}"),
                       capture_output=True, text=True, timeout=30).stdout
            _stop(project, harness, run)
            return {"ok": False, "error": _scrub(f"game exited on {WORKER}; log tail:\n{(tail or '')[-2500:]}", host)}
        time.sleep(3)
    _stop(project, harness, run)
    unreal_timing.record("game_ready", time.monotonic() - launched, where="remote", ok=False)
    return {"ok": False, "error": f"StateServer not ready on {WORKER} after {ready_timeout:.0f}s"}
