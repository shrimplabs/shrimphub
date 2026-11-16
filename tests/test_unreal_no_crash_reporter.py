"""Unattended Unreal runs never start CrashReportClient.

Regression (2026-11-05): each crashed headless editor left a CrashReportClient
spinning a core at 100% for hours; 9 of them pushed the load average to 43.
"""
import shlex
from pathlib import Path, PurePosixPath

from swarm import unreal, unreal_remote

FLAG = "-ini:EditorSettings:[/Script/UnrealEd.CrashReportsPrivacySettings]:bSendUnattendedBugReports=False"


def test_local_game_command_disables_crash_reporter():
    cmd = unreal.game_command(Path("/eng"), Path("/p/Game.uproject"), 1, 2)
    assert FLAG in cmd and "-unattended" in cmd


def test_remote_game_script_quotes_the_flag():
    script = unreal_remote.remote_game_script(PurePosixPath("eng"), PurePosixPath("b/game"), "Game.uproject", 1, 2, False)
    assert shlex.quote(FLAG) in script


def test_asset_editor_command_disables_crash_reporter():
    src = (Path(unreal.__file__).parent / "tools" / "unreal_assets.py").read_text()
    assert "unreal.NO_CRASH_REPORTER_ARGS" in src
