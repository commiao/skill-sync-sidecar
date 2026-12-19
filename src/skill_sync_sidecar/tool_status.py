from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Iterable, Mapping, Optional

from .config import configured_local_root, sidecar_skills_root
from .local_skill import publication_content_hash
from .model import SkillRecord
from .plugin_source import plugin_source
from .publication_policy import publication_policy
from .tool_source import tool_owner
from .release_versions import release_version
from .scanner import scan_roots
from .project_tools import observed_project_roots


ToolRoot = tuple[str, str, tuple[Path, ...], str]


DEFAULT_TOOL_ROOTS: tuple[ToolRoot, ...] = (
    ("sidecar", "Sidecar 本机正本", (sidecar_skills_root(),), "本机正本（daemon 同步它）"),
    ("cc-switch", "cc-switch", (Path.home() / ".cc-switch" / "skills",), "过渡期分发目标（fanout 软链）"),
    ("skillshub", "skillshub", (Path.home() / ".skillshub",), "已退役，不再写入"),
    ("codex", "Codex", (Path.home() / ".codex" / "skills", Path.home() / ".agents" / "skills",
                         Path.home() / ".codex/skills/.system"), "Codex 可发现目录"),
    ("cursor", "Cursor", (Path.home() / ".cursor" / "skills",
                          Path.home() / ".cursor" / "skills-cursor"), "Cursor 技能目录"),
    ("claude-code", "Claude Code", (Path.home() / ".claude" / "skills",), "Claude Code 技能目录"),
    ("qoder", "Qoder", (Path.home() / ".qoder" / "skills",), "Qoder 技能目录"),
    ("doubao", "豆包", (Path.home() / "Doubao" / "skills",), "豆包 技能目录"),
    ("workbuddy", "WorkBuddy", (Path.home() / ".workbuddy" / "skills",), "WorkBuddy 技能目录"),
    ("deepseek-harness", "DeepSeek Harness", (Path.home() / ".dsh" / "skills",), "DeepSeek Harness 技能目录"),
)


def default_device_tool_roots() -> tuple[ToolRoot, ...]:
    projects = observed_project_roots(sidecar_skills_root())
    return tuple(
        (tool, name, tuple(dict.fromkeys((*roots, *projects.get(tool, ())))), role)
        for tool, name, roots, role in DEFAULT_TOOL_ROOTS
    )


def select_device_tool_roots(root_overrides: Mapping[str, Iterable[Path]]) -> tuple[ToolRoot, ...]:
    """Build a restricted tool list for an Agent that owns only selected roots."""
    defaults = {tool_id for tool_id, _name, _roots, _role in DEFAULT_TOOL_ROOTS}
    unknown = sorted(set(root_overrides) - defaults)
    if unknown:
        raise ValueError(f"unknown tool id(s): {', '.join(unknown)}")

    selected: list[ToolRoot] = []
    for tool_id, name, _default_roots, role in DEFAULT_TOOL_ROOTS:
        if tool_id not in root_overrides:
            continue
        roots = tuple(Path(root).expanduser() for root in root_overrides[tool_id])
        if not roots:
            raise ValueError(f"tool root list cannot be empty: {tool_id}")
        selected.append((tool_id, name, roots, role))
    return tuple(selected)


def build_device_tool_status(
    tool_roots: Optional[Iterable[tuple[str, str, Iterable[Path], str]]] = None,
    *,
    plugin_manifests: Optional[Mapping[str, Path]] = None,
    measured_at: Optional[str] = None,
) -> list[dict]:
    measured = measured_at or datetime.now(timezone.utc).isoformat()
    tools = []
    for tool_id, name, roots, role in (default_device_tool_roots() if tool_roots is None else tool_roots):
        root_paths = [Path(root).expanduser() for root in roots]
        installed_paths = [path for path in root_paths if path.exists()]
        plugins = _tool_plugin_inventory((plugin_manifests or {}).get(tool_id))
        installed = bool(installed_paths) or bool(plugins and plugins.get("state") == "detected")
        skill_items: list[dict] = []
        if installed:
            try:
                for index, path in enumerate(installed_paths):
                    scan = scan_roots([f"{tool_id}-{index}={path}"], follow_symlinks=True)
                    skill_items.extend(_tool_skill_items(scan.skills, observed_root=path))
            except Exception as exc:  # pragma: no cover - dashboard telemetry should stay best-effort
                tools.append(
                    {
                        "id": tool_id,
                        "name": name,
                        "roots": [str(path) for path in root_paths],
                        "path": ", ".join(str(path) for path in root_paths),
                        "role": role,
                        "installed": True,
                        "state": "error",
                        "skills": 0,
                        "skill_items": [],
                        "risk": {},
                        "plugins": plugins,
                        "measured_at": measured,
                        "note": str(exc),
                    }
                )
                continue
        # Multiple discovery roots can point at the same Skill. Keep the first
        # actual tool path and report alternatives without duplicating counts.
        unique = {}
        for skill in skill_items:
            key = (skill.get("skill_id"), str(Path(skill["path"]).resolve()))
            if key in unique:
                paths = unique[key].setdefault("discovered_paths", [unique[key]["path"]])
                if skill["path"] not in paths:
                    paths.append(skill["path"])
            else:
                unique[key] = skill
        skill_items = list(unique.values())
        count = len(skill_items)
        risk = {level: sum(item.get("risk_level") == level for item in skill_items) for level in ("ok", "warning", "error")}
        tools.append(
            {
                "id": tool_id,
                "name": name,
                "roots": [str(path) for path in root_paths],
                "path": ", ".join(str(path) for path in root_paths),
                "role": role,
                "installed": installed,
                "state": "detected" if installed else "not_found",
                "skills": count,
                "skill_items": sorted(skill_items, key=lambda item: str(item.get("skill_id") or "")),
                "risk": risk,
                "plugins": plugins,
                "measured_at": measured,
                "note": _tool_status_note(installed_paths, plugins),
            }
        )
    return tools


def build_device_status(peer_id: str, *, name: Optional[str] = None, measured_at: Optional[str] = None) -> dict:
    return {
        "id": peer_id,
        "name": name or _device_name(peer_id),
        "kind": "agent",
        "measured_at": measured_at or datetime.now(timezone.utc).isoformat(),
    }


def build_peer_capabilities(*, sync_status: bool = True, blocked_report: bool = True) -> dict:
    return {
        "tool_status": True,
        "sync_status": sync_status,
        "blocked_report": blocked_report,
    }


def _device_name(peer_id: str) -> str:
    if peer_id == "mac":
        return "Mac 本机"
    if peer_id in {"oc-vps", "openclaw"}:
        return "oc-vps / OpenClaw"
    if peer_id == "win":
        return "Windows"
    return peer_id


def _tool_skill_items(records: Iterable[SkillRecord], *, observed_root: Optional[Path] = None) -> list[dict]:
    items: list[dict] = []
    from .local_skill import DEFAULT_LOCAL_TOOL_TARGETS

    canonical = configured_local_root().expanduser().resolve()
    managed = {tool.root for tool in DEFAULT_LOCAL_TOOL_TARGETS}
    for record in records:
        skill = record.to_dict()
        publish_hash = publication_content_hash(record)
        release = release_version(record, publish_hash, Path.home() / ".local/share")
        observed = Path(skill.get("skill_md") or (str(skill.get("path")) + "/SKILL.md")).expanduser().absolute().parent
        storage = None
        if observed_root and observed_root.resolve() == canonical:
            storage = "canonical"
        elif observed_root == Path.home() / ".cursor" / "skills-cursor":
            storage = "cursor_builtin"
        elif (record.scope == "project" and observed.is_symlink()
              and observed.resolve() == canonical / record.skill_id):
            storage = "canonical_link"
        elif observed_root in managed and record.scope == "global":
            if observed != observed.resolve():
                storage = "canonical_link" if canonical in observed.resolve().parents else "external_link"
            elif observed.parent == observed_root and observed.name == record.skill_id:
                storage = "tool_copy"
        items.append(
            {
                "storage": storage,
                "plugin": plugin_source(record.path),
                "managed_by": tool_owner(record.path),
                "publication_policy": publication_policy(record),
                "skill_id": skill.get("skill_id"),
                "name": skill.get("name"),
                "description": skill.get("description"),
                "scope": skill.get("scope"),
                **{key: skill[key] for key in ("ownership", "provenance", "project", "projects", "project_id", "project_name") if key in skill},
                "path": str(observed),
                "source_path": skill.get("path"),
                "is_symlink": observed.is_symlink() or bool(observed_root and observed_root.is_symlink()),
                "project_path": skill.get("project_path"),
                "content_hash": record.content_hash,
                "publish_content_hash": publish_hash,
                **({"release_version": release} if release else {}),
                "risk_level": skill.get("risk_level"),
                "targets": skill.get("targets") or [],
            }
        )
    return items


def _tool_plugin_inventory(manifest_path: Optional[Path]) -> Optional[dict]:
    if manifest_path is None:
        return None
    path = Path(manifest_path).expanduser()
    payload = {"path": str(path), "state": "not_found", "count": 0, "items": [], "note": "未检测到插件清单"}
    if not path.is_file():
        return payload
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        dependencies = data.get("dependencies") if isinstance(data, dict) else None
        if not isinstance(dependencies, dict):
            raise ValueError("dependencies is not an object")
        items = [
            {"name": str(name), "version": str(version)}
            for name, version in dependencies.items()
            if isinstance(name, str) and isinstance(version, (str, int, float))
        ]
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        payload.update({"state": "error", "note": f"无法读取插件清单：{exc}"})
        return payload
    payload.update({"state": "detected", "count": len(items), "items": sorted(items, key=lambda item: item["name"]), "note": "已读取插件清单"})
    return payload


def _tool_status_note(installed_paths: list[Path], plugins: Optional[dict]) -> str:
    plugin_count = plugins.get("count") if isinstance(plugins, dict) else None
    plugin_detected = isinstance(plugin_count, int) and plugins.get("state") == "detected"
    if installed_paths and plugin_detected:
        return f"已检测到技能目录和 {plugin_count} 个插件"
    if installed_paths:
        return "已检测到目录"
    if plugin_detected:
        return f"已检测到 {plugin_count} 个插件；未检测到技能目录"
    return "未检测到目录"
