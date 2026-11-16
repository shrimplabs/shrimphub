#!/usr/bin/env python3
"""Package an Unreal project for macOS and prove the package starts.

    .venv/bin/python tools/package_unreal.py ~/workspace/<project> --out /tmp/pkg [--name Team_Game]

Steps: local editor build if its binaries are stale, BuildCookRun (build,
cook, stage, pak, package, archive) under the swarm's Unreal build slot, zip,
the jam's 1 GB size check, then a smoke test: launch the packaged app and wait
for its SwarmQA StateServer. Exit code 0 only when all of it passed.

Lessons from the Lantern Keeper rehearsal (2026-11-07):
  - "-package" is required on Mac: without it the archived .app has no
    Contents/UE (no content) and quits looking for a .uproject.
  - Cook SF_METAL_SM5 as well as SM6: UE 5.8 runs SM6 only on Apple M2+, so
    M1/Intel Macs quit with "SF_METAL_SM5 was not cooked".
  - The SM5 cook needs the Metal Toolchain in the Xcode UE uses:
    DEVELOPER_DIR=<Xcode> xcodebuild -downloadComponent MetalToolchain
  - A packaged game can crash where the editor never does (cooked-only code
    paths, e.g. Niagara stateless emitters), hence the smoke test.
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm import game_log, unreal  # noqa: E402
from swarm.tools.unreal_editor import stale_editor_binaries  # noqa: E402

ZIP_LIMIT = 1 << 30
SMOKE_PORT = 11891


def _run(name: str, cmd: list, out: Path, env: dict, cwd: Path, steps: dict, timeout: int = 7200) -> None:
    started = time.time()
    with open(out / f"{name}.log", "w") as fh:
        done = subprocess.run(cmd, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT, timeout=timeout)
    steps[name] = round(time.time() - started)
    print(f"{name}: rc={done.returncode} {steps[name]}s", flush=True)
    if done.returncode != 0:
        text = (out / f"{name}.log").read_text(errors="replace")
        errors = unreal.error_lines(text)
        print("\n".join(errors[:30]) or text[-4000:])
        raise SystemExit(1)


def _metal_toolchain_ok(env: dict) -> bool:
    done = subprocess.run(["xcrun", "metal", "--version"], env=env, capture_output=True, text=True)
    return done.returncode == 0


def _state_server_up(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            s.sendall(b'{"command": "state"}\n')
            return bool(s.recv(64))
    except OSError:
        return False


def smoke_test(app: Path, log_path: Path, timeout: float = 180.0) -> dict:
    """Launch the packaged app off-screen; ok once its StateServer answers.
    Console output goes to *log_path*: a crash is printed there, but the
    game's own log file is cut off before it."""
    exe = next((app / "Contents" / "MacOS").iterdir())
    log_fh = open(log_path, "w")
    proc = subprocess.Popen([str(exe), "-windowed", "-ResX=1280", "-ResY=720", f"-StatePort={SMOKE_PORT}",
                             f"-HarnessPort={SMOKE_PORT + 1}", "-nosound", "-unattended", "-nosplash",
                             "-RenderOffScreen", "-log"],
                            stdout=log_fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    started = time.time()
    try:
        while time.time() - started < timeout:
            if proc.poll() is not None:
                return {"ok": False, "error": f"exited with code {proc.returncode} after {time.time() - started:.0f}s"}
            if _state_server_up(SMOKE_PORT):
                return {"ok": True, "ready_s": round(time.time() - started)}
            time.sleep(2)
        return {"ok": False, "error": f"StateServer not up after {timeout:.0f}s"}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fh.close()


def _packaged_log(app: Path) -> str:
    """A sandboxed Mac app logs into its container."""
    import plistlib
    bundle_id = plistlib.loads((app / "Contents" / "Info.plist").read_bytes()).get("CFBundleIdentifier", "")
    exe = next((app / "Contents" / "MacOS").iterdir()).name
    for path in (Path.home() / "Library/Containers" / bundle_id / "Data/Library/Logs" / exe / f"{exe}.log",
                 Path.home() / "Library/Logs" / exe / f"{exe}.log"):
        if path.exists():
            return path.read_text(errors="replace")
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("project", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--name", default="", help="zip name, e.g. TeamName_GameName")
    ap.add_argument("--config", default="Development", choices=["Development", "Shipping"],
                    help="Shipping has no SwarmQA StateServer, so the smoke test only checks the app stays up")
    args = ap.parse_args()

    cfg = json.loads((ROOT / "config.json").read_text()) if (ROOT / "config.json").exists() else {}
    project = args.project.expanduser().resolve()
    uproject = unreal.find_uproject(project)
    if uproject is None:
        print(f"No .uproject in {project}")
        return 1
    engine = unreal.resolve_engine_root(str(unreal.read_uproject(uproject).get("EngineAssociation", "")),
                                        cfg.get("unreal_engine_path", ""))
    env = unreal.build_env(xcode_path=cfg.get("unreal_xcode_path", ""))
    if not _metal_toolchain_ok(env):
        print("The Metal Toolchain is missing for this Xcode (needed to cook SM5). Run:\n"
              f"  DEVELOPER_DIR={env.get('DEVELOPER_DIR', '<Xcode>/Contents/Developer')} "
              "xcodebuild -downloadComponent MetalToolchain")
        return 1
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    steps: dict = {}
    t0 = time.time()
    with unreal.build_slot(ROOT / "data" / "locks", int(cfg.get("unreal_max_builds", 1) or 1), wait=3600):
        if stale_editor_binaries(project, uproject):
            _run("editor_build", unreal.build_command(engine, project, uproject, int(cfg.get("unreal_build_jobs", 0) or 0)),
                 out, env, project, steps)
        _run("buildcookrun", [str(engine / "Engine/Build/BatchFiles/RunUAT.sh"), "BuildCookRun",
                              f"-project={uproject}", "-platform=Mac", f"-clientconfig={args.config}",
                              "-build", "-cook", "-stage", "-pak", "-package", "-archive",
                              f"-archivedirectory={out / 'archive'}", "-noP4", "-utf8output", "-unattended", "-NoUBA"],
             out, env, project, steps)
    app = next((out / "archive").rglob("*.app"))
    if not (app / "Contents" / "UE").is_dir():
        print(f"{app} has no Contents/UE -- the package step did not embed the content")
        return 1
    zip_path = out / f"{args.name or uproject.stem}_Mac.zip"
    zip_path.unlink(missing_ok=True)
    started = time.time()
    subprocess.run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(zip_path)], check=True)
    steps["zip"] = round(time.time() - started)

    smoke = smoke_test(app, out / "smoke.log") if args.config == "Development" else {"ok": True, "note": "Shipping: not smoke-tested"}
    report = {
        "ok": smoke["ok"] and zip_path.stat().st_size < ZIP_LIMIT,
        "zip": str(zip_path), "zip_mb": round(zip_path.stat().st_size / 2**20),
        "under_1gb": zip_path.stat().st_size < ZIP_LIMIT, "smoke": smoke,
        "steps_s": steps, "total_s": round(time.time() - t0),
    }
    if not smoke["ok"]:
        summary = game_log.summarize((out / "smoke.log").read_text(errors="replace") or _packaged_log(app))
        report["log_problems"] = summary["problems"][-3000:]
        report["log_tail"] = summary["tail"][-2000:]
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
