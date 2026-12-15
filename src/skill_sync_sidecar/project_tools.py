"""Resolve declared project Skills without discovering arbitrary filesystem trees."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

PROJECT_TOOL_DIRS = {
    "codex": ".agents/skills",
    "claude-code": ".claude/skills",
    "cursor": ".cursor/skills",
    "qoder": ".qoder/skills",
}


def declared_project(manifest: dict) -> Optional[Path]:
    if manifest.get("scope") != "project":
        return None
    project = manifest.get("project")
    value = manifest.get("project_path") or (project.get("path") if isinstance(project, dict) else None)
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value).expanduser()
    if not path.is_absolute() or not path.is_dir():
        return None
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        return None
    if path == Path.home().resolve() or path == Path(path.anchor):
        return None
    if not (path / ".git").exists() and not (path / "AGENTS.md").is_file():
        return None
    return path


def project_tool_root(manifest: dict, tool_id: str) -> Optional[Path]:
    project = declared_project(manifest)
    relative = PROJECT_TOOL_DIRS.get(tool_id)
    if project is None or relative is None:
        return None
    root = project / relative
    try:
        root.resolve().relative_to(project)
    except (ValueError, OSError, RuntimeError):
        return None
    return root


def observed_project_roots(canonical: Path) -> dict[str, tuple[Path, ...]]:
    found: dict[str, list[Path]] = {tool: [] for tool in PROJECT_TOOL_DIRS}
    if not canonical.is_dir():
        return {}
    for entry in sorted(canonical.iterdir()):
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        try:
            manifest_path = entry / "manifest.json"
            if manifest_path.stat().st_size > 65536:
                continue
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                continue
        except (OSError, ValueError, UnicodeError):
            continue
        for tool in found:
            path = project_tool_root(manifest, tool)
            if path is not None and path.is_dir() and path not in found[tool]:
                found[tool].append(path)
    from .project_links import bound_roots
    for tool, folder in bound_roots(canonical):
        if folder not in found[tool]:
            found[tool].append(folder)
    return {tool: tuple(paths) for tool, paths in found.items() if paths}
