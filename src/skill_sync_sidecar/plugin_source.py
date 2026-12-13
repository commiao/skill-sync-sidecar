"""Distinguish skills shipped inside a plugin from standalone integration packages."""
import json
import re
from pathlib import Path
from typing import Optional


_MANIFESTS = (
    (".claude-plugin/plugin.json", "Claude Code", "name"),
    (".codex-plugin/plugin.json", "Codex", "name"),
    (".cursor-plugin/plugin.json", "Cursor", "name"),
    ("openclaw.plugin.json", "OpenClaw", "id"),
)


def cached_plugin(path: object) -> Optional[dict]:
    # Older peer reports include resolved paths but no plugin metadata.
    match = re.search(
        r"/\.(?:claude|codex|cursor)/plugins/cache/[^/]+/([^/]+)/[^/]+/skills/[^/]+(?:/[^/]+)*$",
        str(path or "").replace("\\", "/").rstrip("/"),
    )
    if match and match[1] not in {".", ".."}:
        return {"kind": "managed", "id": match[1]}
    return None


def _manifest(root: Path, kind: str) -> Optional[dict]:
    for relative, host, field in _MANIFESTS:
        path = root / relative
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        name = data.get(field) if isinstance(data, dict) else None
        if isinstance(name, str) and name.strip():
            return {"kind": kind, "id": name.strip(), "host": host}
    return None


def plugin_source(directory: Path) -> Optional[dict]:
    resolved = directory.resolve()
    # A link into a plugin's skills folder is managed even outside the default cache.
    for parent in resolved.parents:
        if parent.name == "skills":
            plugin = _manifest(parent.parent, "managed")
            if plugin:
                return plugin
    return cached_plugin(resolved) or _manifest(resolved, "integration")
