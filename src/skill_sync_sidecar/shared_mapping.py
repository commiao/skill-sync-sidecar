"""Explicit, device-local shared skill selections. Never publish source packages."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Optional

from .config import ConfigError, _read_config, default_config_path
from .scanner import scan_roots


def _names(value, label):
    if not isinstance(value, list) or not value or any(
        not isinstance(name, str) or not name or name in {".", ".."}
        or "/" in name or "\\" in name or name.startswith(".") for name in value
    ) or len(set(value)) != len(value):
        raise ConfigError(f"{label} must be a nonempty list of unique names")
    return value


def _path(value, label):
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{label} must be an absolute or home-relative path")
    try:
        path = Path(value).expanduser()
    except RuntimeError as exc:
        raise ConfigError(f"cannot expand {label}") from exc
    if not path.is_absolute():
        raise ConfigError(f"{label} must be an absolute or home-relative path")
    return path


def configured_shared_groups(tool_ids, config_path: Optional[Path] = None):
    fanout = _read_config(config_path or default_config_path()).get("fanout", {})
    if not isinstance(fanout, dict):
        raise ConfigError("sidecar config fanout must be an object")
    groups = fanout.get("shared_groups", {})
    if not isinstance(groups, dict):
        raise ConfigError("fanout.shared_groups must be an object")
    claimed = set()
    for group_id, group in groups.items():
        if not isinstance(group_id, str) or not group_id or not isinstance(group, dict):
            raise ConfigError("shared group must have a name and object settings")
        if set(group) - {"tools", "skills", "sources", "extend_targets"}:
            raise ConfigError(f"unknown settings in shared group {group_id}")
        tools = _names(group.get("tools"), f"shared group {group_id}.tools")
        if set(tools) - set(tool_ids):
            raise ConfigError(f"unknown tools in shared group {group_id}")
        names = _names(group.get("skills"), f"shared group {group_id}.skills")
        if not isinstance(group.get("extend_targets", False), bool):
            raise ConfigError("shared group extend_targets must be boolean")
        sources = group.get("sources", [{"kind": "canonical"}])
        if not isinstance(sources, list) or not sources:
            raise ConfigError("shared group sources must be a nonempty list")
        for source in sources:
            if not isinstance(source, dict):
                raise ConfigError("shared source must be an object")
            kind = source.get("kind")
            if not isinstance(kind, str):
                raise ConfigError("shared source kind must be a string")
            fields = {"canonical": {"kind"}, "user": {"kind", "root"},
                      "plugin": {"kind", "registry", "plugin"}}.get(kind)
            if fields is None or set(source) != fields:
                raise ConfigError("invalid shared source; use canonical, user or plugin")
            if kind == "user":
                _path(source["root"], "shared user root")
            if kind == "plugin":
                _path(source["registry"], "plugin registry")
                if not isinstance(source["plugin"], str) or not source["plugin"]:
                    raise ConfigError("shared plugin source requires a plugin id")
        for tool in tools:
            for name in names:
                if (tool, name) in claimed:
                    raise ConfigError(f"overlapping shared groups for {tool}/{name}")
                claimed.add((tool, name))
    return groups


class SourceUnavailable(ValueError):
    pass


def _source_root(source, canonical, registries):
    kind = source["kind"]
    if kind == "canonical":
        return canonical
    if kind == "user":
        return _path(source["root"], "shared user root")
    registry = _path(source["registry"], "plugin registry")
    if registry not in registries:
        try:
            data = json.loads(registry.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("plugins"), dict):
                raise ValueError("expected plugins object")
            registries[registry] = data["plugins"]
        except (OSError, ValueError) as exc:
            raise SourceUnavailable(f"cannot read plugin registry {registry}: {exc}") from exc
    entries = registries[registry].get(source["plugin"], [])
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise SourceUnavailable("invalid installed plugin entries")
    # Project-scoped plugin installs must never become global skill sources.
    active = [item for item in entries if item.get("scope") == "user"]
    if len(active) != 1 or not isinstance(active[0].get("installPath"), str):
        raise SourceUnavailable(f"plugin {source['plugin']} needs exactly one user installation")
    return _path(active[0]["installPath"], "plugin installPath") / "skills"


def resolve_shared_groups(canonical: Path, groups):
    """Sources are ordered explicitly; the first existing SKILL.md wins."""
    resolved, registries = [], {}
    for group_id, group in groups.items():
        for name in group["skills"]:
            item = {"name": name, "shared_group": group_id, "tools": group["tools"],
                    "extend_targets": group.get("extend_targets", False)}
            try:
                for source in group.get("sources", [{"kind": "canonical"}]):
                    root = _source_root(source, canonical, registries)
                    candidate = root / name
                    if not (candidate / "SKILL.md").is_file():
                        continue
                    path = candidate.resolve()
                    # Resolve aliases before scanning scope and package risks.
                    records = scan_roots([f"shared={path}"]).skills
                    package = next(record for record in records if record.path == path)
                    pairs = sorted((str(record.path.relative_to(path)), record.content_hash) for record in records)
                    item.update(source_ref=source, source_path=str(path), skill=package,
                                content_hash=hashlib.sha256(json.dumps(pairs).encode()).hexdigest(),
                                package_error=any(record.risk_level == "error" for record in records))
                    break
                if "skill" not in item:
                    item["source_error"] = "selected skill is missing from configured sources"
            except (OSError, ValueError, TypeError, RuntimeError, StopIteration) as exc:
                item["source_error"] = str(exc) or exc.__class__.__name__
            resolved.append(item)
    return resolved


def shared_verification(tools, selected):
    """Include missing, disabled or uninspected destinations; never imply app loading."""
    by_tool = {tool["tool_id"]: {item["name"]: item for item in tool.get("items", [])} for tool in tools}
    groups = {}
    for selection in selected:
        group = groups.setdefault(selection["shared_group"],
                                  {"aligned": True, "tools": {}, "client_load": "unverified"})
        for tool_id in selection["tools"]:
            item = by_tool.get(tool_id, {}).get(selection["name"], {})
            aligned = item.get("action") in {"ok", "adopt"} and not item.get("source_error")
            group["aligned"] = group["aligned"] and aligned
            counts = group["tools"].setdefault(tool_id, {"selected": 0, "aligned": 0})
            counts["selected"] += 1
            counts["aligned"] += int(aligned)
    return groups
