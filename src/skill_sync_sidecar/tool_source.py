"""Identify tool-owned skills by reserved roots or an official installation manifest."""
import json
from pathlib import Path, PurePosixPath
from typing import Optional


# Paths relative to the owning user's home. User skill roots are deliberately absent.
BUILTIN_ROOTS = {
    ".cursor/skills-cursor": "Cursor",
    ".codex/skills/.system": "Codex",
}


def tool_owner(directory: Path) -> Optional[str]:
    home = Path.home().resolve()
    resolved = directory.expanduser().resolve()
    for relative, owner in BUILTIN_ROOTS.items():
        if home / relative in resolved.parents:
            return owner
    # Lark CLI installs alongside unrelated user skills. Check the actual directory,
    # not a tool alias or the name of an already adopted Sidecar copy.
    if resolved.parent == home / ".agents/skills":
        try:
            state = json.loads((home / ".lark-cli/skills-state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        official = state.get("official_skills") if isinstance(state, dict) else None
        if isinstance(official, list) and resolved.name in official:
            return "飞书 / Lark"
    return None


def reported_owner(skill: dict, tool_name: str) -> Optional[str]:
    """Do not consult the gateway's filesystem for another device's installation."""
    owner = skill.get("managed_by")
    if isinstance(owner, str) and owner.strip():
        return owner.strip()
    storage = skill.get("storage")
    if storage == "cursor_builtin":
        return "Cursor"
    if storage in ("builtin", "tool_builtin") or str(storage).endswith("_builtin"):
        return tool_name
    path = PurePosixPath(str(skill.get("source_path") or skill.get("path") or "").replace("\\", "/"))
    for relative, name in BUILTIN_ROOTS.items():
        if path.parent.match(relative):
            return name
    return None
