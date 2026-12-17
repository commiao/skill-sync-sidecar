"""按项目汇总可用 Skill（项目专属 + 继承全局）及 4 工具挂载矩阵。

同时服务于 `project-skills` CLI 与 Dashboard「按项目看可用 Skill」只读视图。
绝不修改任何项目目录或工具目录。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .config import ConfigError, configured_local_only_root, configured_local_root
from .fanout import FanoutTool, _within, configured_tools
from .local_only import list_local_only_skills
from .project_links import list_registered_projects
from .project_tools import PROJECT_TOOL_DIRS
from .scanner import parse_skill_metadata

PROJECT_TOOLS_ORDER: Tuple[str, ...] = ("claude-code", "codex", "cursor", "qoder")


def _read_description_and_meta(skill_dir: Path) -> Tuple[str, Optional[str], Optional[str]]:
    """读取 skill 目录的 description、manifest.project_id、manifest.scope。"""
    description = ""
    project_tag: Optional[str] = None
    scope: Optional[str] = None
    manifest_path = skill_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                if isinstance(manifest.get("description"), str) and manifest["description"].strip():
                    description = manifest["description"].strip()
                if isinstance(manifest.get("scope"), str):
                    scope = manifest["scope"].strip()
                proj = manifest.get("project")
                if isinstance(proj, dict) and isinstance(proj.get("id"), str) and proj["id"].strip():
                    project_tag = proj["id"].strip()
                elif isinstance(proj, str) and proj.strip():
                    project_tag = proj.strip()
                elif isinstance(manifest.get("project_id"), str) and manifest["project_id"].strip():
                    project_tag = manifest["project_id"].strip()
        except (OSError, ValueError):
            pass
    skill_md = skill_dir / "SKILL.md"
    if not description and skill_md.is_file():
        try:
            fm = parse_skill_metadata(skill_md)
            if isinstance(fm.get("description"), str) and fm["description"].strip():
                description = fm["description"].strip()
        except OSError:
            pass
    return description, project_tag, scope


def _git_tracked_paths(root: Path, rel_folders: Sequence[str]) -> set[str]:
    """查询指定相对目录集合下哪些文件被 Git 跟踪；非 Git 目录返回空集合。"""
    if not rel_folders or not (root / ".git").exists():
        return set()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", *sorted(set(rel_folders))],
            env=env,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()
    return {p for p in os.fsdecode(proc.stdout).split("\0") if p}


def _classify_origin(
    entry: Path,
    *,
    canonical_resolved: Path,
    local_only_resolved: Optional[Path],
    project_root: Optional[Path] = None,
    tracked_paths: Optional[set[str]] = None,
    is_git: bool = False,
) -> Tuple[str, Optional[str]]:
    """判定一个工具目录/项目目录下的 skill 来源。"""
    if entry.is_symlink():
        try:
            resolved = Path(os.path.realpath(entry))
        except OSError:
            resolved = None
        if resolved is not None:
            if _within(resolved, canonical_resolved):
                return "sidecar-canonical", str(resolved)
            if local_only_resolved is not None and _within(resolved, local_only_resolved):
                return "sidecar-local-only", str(resolved)
            return "foreign-link", str(resolved)
        raw = os.readlink(entry)
        return "foreign-link", raw

    try:
        resolved_str = str(entry.resolve())
    except OSError:
        resolved_str = str(entry)

    if project_root is not None:
        if is_git and tracked_paths is not None:
            try:
                rel = entry.relative_to(project_root).as_posix()
            except ValueError:
                rel = ""
            if rel and any(p == rel or p.startswith(rel + "/") for p in tracked_paths):
                return "repo-tracked", resolved_str
            return "repo-untracked", resolved_str
        return "dir-local", resolved_str
    return "tool-local", resolved_str


def _inspect_global_skills(
    *,
    canonical_resolved: Path,
    local_only_resolved: Optional[Path],
    tools_map: Dict[str, FanoutTool],
    tool_order: Sequence[str],
    project_id: str,
    project_skill_names: set[str],
) -> List[Dict[str, object]]:
    by_name: Dict[str, Dict[str, object]] = {}
    for tool_id in tool_order:
        tool = tools_map.get(tool_id)
        if tool is None:
            continue
        root = tool.root.expanduser()
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            is_link = entry.is_symlink()
            if not is_link and not entry.is_dir():
                continue
            name = entry.name
            has_skill_md = False
            broken = False
            if is_link and not entry.exists():
                broken = True
            else:
                has_skill_md = (entry / "SKILL.md").is_file()
                if not has_skill_md:
                    # 忽略全局目录下非 skill 的普通子目录（除非是坏软链）
                    if not is_link:
                        continue
                    broken = True

            origin, source_path = _classify_origin(
                entry,
                canonical_resolved=canonical_resolved,
                local_only_resolved=local_only_resolved,
            )
            desc, project_tag, scope = ("", None, None)
            if not broken:
                desc, project_tag, scope = _read_description_and_meta(entry)
            item = by_name.setdefault(
                name,
                {
                    "name": name,
                    "description": desc,
                    "origin": origin,
                    "origins": [],
                    "source_path": source_path,
                    "project_tag": project_tag,
                    "scope": scope or "global",
                    "tool_status": {t: "missing" for t in tool_order},
                },
            )
            if desc and not item["description"]:
                item["description"] = desc
            if project_tag and not item["project_tag"]:
                item["project_tag"] = project_tag
            if origin not in item["origins"]:
                item["origins"].append(origin)
            # 优先保留更具信息量的正本来源标签
            if item["origin"] not in {"sidecar-canonical", "sidecar-local-only"} and origin in {
                "sidecar-canonical",
                "sidecar-local-only",
            }:
                item["origin"] = origin
                item["source_path"] = source_path
            item["tool_status"][tool_id] = "broken" if broken else "mounted"

    result: List[Dict[str, object]] = []
    pid_lower = project_id.lower()
    desc_pattern = (
        re.compile(r"(?<![a-z0-9])" + re.escape(pid_lower) + r"(?![a-z0-9])", re.IGNORECASE)
        if pid_lower and len(pid_lower) >= 3
        else None
    )
    for name in sorted(by_name):
        item = by_name[name]
        status_map: Dict[str, str] = item["tool_status"]
        mounted = [t for t in tool_order if status_map.get(t) == "mounted"]
        missing = [t for t in tool_order if status_map.get(t) != "mounted"]
        proj_tag = item.get("project_tag")
        desc_text = str(item.get("description") or "")
        relevant = bool(
            (proj_tag and proj_tag.lower() == pid_lower)
            or (pid_lower and len(pid_lower) >= 3 and pid_lower in name.lower())
            or (desc_pattern is not None and bool(desc_pattern.search(desc_text)))
        )
        result.append(
            {
                "name": name,
                "description": item["description"],
                "origin": item["origin"],
                "origins": item["origins"],
                "source_path": item["source_path"],
                "project_tag": proj_tag,
                "scope": item["scope"],
                "tool_status": status_map,
                "mounted_tools": mounted,
                "missing_tools": missing,
                "relevant_to_project": relevant,
                "overridden_by_project": name in project_skill_names,
            }
        )
    return result


def inspect_project_skills(
    project_id: Optional[str] = None,
    *,
    project_root: Optional[Path] = None,
    canonical_root: Optional[Path] = None,
    local_only_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    extra_dirs: Sequence[str] = (),
    tools: Optional[Sequence[FanoutTool]] = None,
) -> Dict[str, object]:
    """检查单个项目的完整可用 Skill 视图（本项目专属 + 继承全局 + 4 工具矩阵）。"""
    registered = {p["project_id"]: p for p in list_registered_projects(state=state_dir)}
    reg: Optional[Dict[str, object]] = None
    if project_id and project_id in registered:
        reg = registered[project_id]
    elif project_root is not None:
        resolved_input = Path(project_root).expanduser().resolve()
        for item in registered.values():
            try:
                if Path(item["root"]).expanduser().resolve() == resolved_input:
                    reg = item
                    break
            except OSError:
                continue

    if reg is None and project_root is None:
        raise ConfigError(f"unknown project_id {project_id!r}; pass --project-root or enroll it with project-links")

    resolved_id = str(project_id or (reg["project_id"] if reg else Path(project_root).expanduser().resolve().name))
    root_path = Path(project_root if project_root is not None else reg["root"]).expanduser()
    exists = root_path.is_dir()
    resolved_root = root_path.resolve() if exists else root_path
    is_git = bool(exists and (resolved_root / ".git").exists())
    mode = str(reg["mode"]) if reg else "ad-hoc"
    discover = bool(reg.get("discover")) if reg else False

    merged_extra: List[str] = []
    for raw in list(reg.get("extra_dirs", []) if reg else []) + list(extra_dirs or ()):
        clean = str(raw).strip().strip("/")
        if clean and clean not in merged_extra:
            merged_extra.append(clean)

    canonical = (canonical_root or configured_local_root()).expanduser()
    canonical_resolved = canonical.resolve() if canonical.exists() else canonical
    lo = (local_only_root if local_only_root is not None else configured_local_only_root(state_dir=state_dir)).expanduser()
    lo_resolved = lo.resolve() if lo.is_dir() else None

    tool_list = list(tools if tools is not None else configured_tools())
    tools_map = {t.tool_id: t for t in tool_list}
    tool_order = list(PROJECT_TOOLS_ORDER)

    # 收集需要判断 Git 跟踪状态的相对目录
    scan_rel_dirs: List[str] = []
    if exists:
        for rel in PROJECT_TOOL_DIRS.values():
            if (resolved_root / rel).is_dir():
                scan_rel_dirs.append(rel)
        for rel in merged_extra:
            if (resolved_root / rel).is_dir():
                scan_rel_dirs.append(rel)
    tracked_paths = _git_tracked_paths(resolved_root, scan_rel_dirs) if is_git else set()

    project_map: Dict[str, Dict[str, object]] = {}

    def _record_project_entry(name: str, entry: Path, rel_location: str, tool_id: Optional[str]) -> None:
        is_link = entry.is_symlink()
        broken = is_link and not entry.exists()
        if not broken and not (entry / "SKILL.md").is_file():
            if not is_link:
                return
            broken = True
        origin, source_path = _classify_origin(
            entry,
            canonical_resolved=canonical_resolved,
            local_only_resolved=lo_resolved,
            project_root=resolved_root,
            tracked_paths=tracked_paths,
            is_git=is_git,
        )
        desc, project_tag, scope = ("", None, None)
        if not broken:
            desc, project_tag, scope = _read_description_and_meta(entry)
        item = project_map.setdefault(
            name,
            {
                "name": name,
                "description": desc,
                "origin": origin,
                "origins": [],
                "source_path": source_path,
                "project_tag": project_tag,
                "scope": scope or "project",
                "locations": [],
                "extra_locations": [],
                "tool_status": {t: "missing" for t in tool_order},
            },
        )
        if desc and not item["description"]:
            item["description"] = desc
        if origin not in item["origins"]:
            item["origins"].append(origin)
        if item["origin"] not in {"sidecar-canonical", "sidecar-local-only"} and origin in {
            "sidecar-canonical",
            "sidecar-local-only",
        }:
            item["origin"] = origin
            item["source_path"] = source_path
        if rel_location not in item["locations"]:
            item["locations"].append(rel_location)
        if tool_id is not None:
            item["tool_status"][tool_id] = "broken" if broken else "mounted"
        elif rel_location not in item["extra_locations"]:
            item["extra_locations"].append(rel_location)

    if exists:
        for tool_id in tool_order:
            rel_dir = PROJECT_TOOL_DIRS[tool_id]
            folder = resolved_root / rel_dir
            if not folder.is_dir():
                continue
            try:
                children = sorted(folder.iterdir())
            except OSError:
                continue
            for entry in children:
                if entry.name.startswith("."):
                    continue
                if not entry.is_symlink() and not entry.is_dir():
                    continue
                _record_project_entry(entry.name, entry, f"{rel_dir}/{entry.name}", tool_id)

        for rel_dir in merged_extra:
            folder = resolved_root / rel_dir
            if not folder.is_dir():
                continue
            try:
                children = sorted(folder.iterdir())
            except OSError:
                continue
            for entry in children:
                if entry.name.startswith("."):
                    continue
                if not entry.is_symlink() and not entry.is_dir():
                    continue
                _record_project_entry(entry.name, entry, f"{rel_dir}/{entry.name}", None)

    project_skills: List[Dict[str, object]] = []
    partial_mount_names: List[str] = []
    for name in sorted(project_map):
        item = project_map[name]
        status_map: Dict[str, str] = item["tool_status"]
        mounted = [t for t in tool_order if status_map.get(t) == "mounted"]
        missing = [t for t in tool_order if status_map.get(t) != "mounted"]
        only_extra = len(mounted) == 0 and bool(item["extra_locations"])
        if 0 < len(mounted) < len(tool_order):
            partial_mount_names.append(name)
        project_skills.append(
            {
                "name": name,
                "description": item["description"],
                "origin": item["origin"],
                "origins": item["origins"],
                "source_path": item["source_path"],
                "locations": sorted(item["locations"]),
                "extra_locations": sorted(item["extra_locations"]),
                "tool_status": status_map,
                "mounted_tools": mounted,
                "missing_tools": missing,
                "only_in_extra_dir": only_extra,
            }
        )

    project_skill_names = {s["name"] for s in project_skills}
    global_skills = _inspect_global_skills(
        canonical_resolved=canonical_resolved,
        local_only_resolved=lo_resolved,
        tools_map=tools_map,
        tool_order=tool_order,
        project_id=resolved_id,
        project_skill_names=project_skill_names,
    )

    per_tool_counts: Dict[str, Dict[str, int]] = {}
    for tool_id in tool_order:
        proj_set = {s["name"] for s in project_skills if s["tool_status"].get(tool_id) == "mounted"}
        glob_set = {s["name"] for s in global_skills if s["tool_status"].get(tool_id) == "mounted"}
        per_tool_counts[tool_id] = {
            "project": len(proj_set),
            "global": len(glob_set),
            "total": len(proj_set | glob_set),
        }

    effective_names = project_skill_names | {s["name"] for s in global_skills}
    local_only_count = sum(
        1 for s in project_skills if s["origin"] == "sidecar-local-only"
    ) + sum(
        1 for s in global_skills if s["origin"] == "sidecar-local-only" and not s["overridden_by_project"]
    )

    return {
        "project_id": resolved_id,
        "root": str(resolved_root),
        "exists": exists,
        "is_git": is_git,
        "mode": mode,
        "discover": discover,
        "registered": reg is not None,
        "tools": tool_order,
        "extra_dirs": merged_extra,
        "project_skills": project_skills,
        "global_skills": global_skills,
        "summary": {
            "project_skill_count": len(project_skills),
            "global_skill_count": len(global_skills),
            "relevant_global_count": sum(1 for s in global_skills if s["relevant_to_project"]),
            "effective_total": len(effective_names),
            "partial_mount_project_skills": partial_mount_names,
            "extra_only_project_skills": [s["name"] for s in project_skills if s["only_in_extra_dir"]],
            "local_only_count": local_only_count,
            "per_tool_counts": per_tool_counts,
        },
    }


def build_projects_visibility(
    *,
    canonical_root: Optional[Path] = None,
    local_only_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    tools: Optional[Sequence[FanoutTool]] = None,
) -> Dict[str, object]:
    """构建全量已登记项目的可见性总览 + local-only 第二正本清单。"""
    registered = list_registered_projects(state=state_dir)
    lo_root = (local_only_root if local_only_root is not None else configured_local_only_root(state_dir=state_dir)).expanduser()
    canonical = (canonical_root or configured_local_root()).expanduser()
    projects: List[Dict[str, object]] = []
    for item in registered:
        try:
            projects.append(
                inspect_project_skills(
                    item["project_id"],
                    canonical_root=canonical,
                    local_only_root=lo_root,
                    state_dir=state_dir,
                    tools=tools,
                )
            )
        except Exception as exc:
            projects.append(
                {
                    "project_id": item["project_id"],
                    "root": item["root"],
                    "exists": Path(item["root"]).expanduser().is_dir(),
                    "mode": item["mode"],
                    "registered": True,
                    "error": str(exc),
                    "project_skills": [],
                    "global_skills": [],
                    "summary": {
                        "project_skill_count": 0,
                        "global_skill_count": 0,
                        "relevant_global_count": 0,
                        "effective_total": 0,
                        "partial_mount_project_skills": [],
                        "extra_only_project_skills": [],
                        "local_only_count": 0,
                        "per_tool_counts": {},
                    },
                }
            )
    local_only_items = list_local_only_skills(lo_root, canonical_root=canonical, state_dir=state_dir)
    return {
        "tools": list(PROJECT_TOOLS_ORDER),
        "local_only_root": str(lo_root),
        "local_only_skills": local_only_items,
        "project_count": len(projects),
        "managed_count": sum(1 for p in projects if p.get("mode") == "managed"),
        "observed_count": sum(1 for p in projects if p.get("mode") == "observe"),
        "projects": projects,
    }
