"""Render templates/unreal into a new project directory.

The template is generic (no game content) so it can be declared as pre-jam
tooling. ``__PROJECT__`` becomes the project name and ``__MODULE__`` a C++-safe
module name derived from it; ``gitignore``/``gitattributes`` become dotfiles.
"""
from __future__ import annotations

import re
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates" / "unreal"
_DOTFILES = {"gitignore": ".gitignore", "gitattributes": ".gitattributes"}
_SKIP = {"README.md"}


def module_name(project_name: str) -> str:
    """"jam-game 2" -> "JamGame2"; always a valid C++/UE identifier."""
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", project_name or "") if p]
    name = "".join(p[:1].upper() + p[1:] for p in parts) or "Game"
    if name[0].isdigit():
        name = "Game" + name
    return name[:60]


def render(project_path: Path, project_name: str, template_dir: Path = TEMPLATE_DIR) -> list[str]:
    """Write the template into *project_path*; returns project-relative paths written."""
    module = module_name(project_name)
    written: list[str] = []
    for src in sorted(template_dir.rglob("*")):
        if not src.is_file() or src.name in _SKIP:
            continue
        rel = src.relative_to(template_dir).as_posix()
        rel = _DOTFILES.get(rel, rel).replace("__MODULE__", module)
        text = src.read_text(encoding="utf-8")
        text = text.replace("__MODULE__", module).replace("__PROJECT__", project_name)
        dst = project_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")
        written.append(rel)
    return written
