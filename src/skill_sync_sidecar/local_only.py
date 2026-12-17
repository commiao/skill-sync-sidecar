"""本机第二正本（local-only/）的跨工具软链扇出与盘点。

local-only/ 绝不参与 WebDAV 同步或中央快照索引，但复用 sidecar 的工具锁与软链
扇出机制，让暂不上云的私有/公司业务 skill 同样能在多个本机工具间保持单份正本、
即时生效，并在 Dashboard / CLI 中统一可见。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from .config import ConfigError, configured_local_only_root, configured_local_root
from .fanout import FanoutError, FanoutTool, _swap_symlink, _within, configured_tools, tool_lock
from .scanner import scan_skill

_NOOP_ACTIONS = {"ok", "conflict", "foreign_link"}
_VALID_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _active_manifest(manifest: dict) -> bool:
    lifecycle = manifest.get("lifecycle")
    if lifecycle is not None and not isinstance(lifecycle, dict):
        return False
    state = (lifecycle or {}).get("state") or manifest.get("state") or "published"
    return (
        state == "published"
        and manifest.get("enabled", True) is True
        and manifest.get("disabled", False) is False
    )


def _valid_skill_dir(source: Path) -> bool:
    if not _VALID_ID.fullmatch(source.name):
        return False
    if source.is_symlink() or not source.is_dir():
        return False
    if not (source / "SKILL.md").is_file() or not (source / "manifest.json").is_file():
        return False
    try:
        if any(p.is_symlink() for p in source.rglob("*")):
            return False
    except OSError:
        return False
    return True


def _load_manifest(source: Path) -> Optional[dict]:
    try:
        raw = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _project_id_from_manifest(manifest: dict) -> Optional[str]:
    project = manifest.get("project")
    if isinstance(project, dict) and isinstance(project.get("id"), str) and project["id"].strip():
        return project["id"].strip()
    if isinstance(project, str) and project.strip():
        return project.strip()
    if isinstance(manifest.get("project_id"), str) and manifest["project_id"].strip():
        return manifest["project_id"].strip()
    return None


def local_only_fingerprint(local_only_root: Path) -> str:
    """local-only 目录的内容 + manifest 指纹；目录不存在时返回空串。"""
    root = local_only_root.expanduser()
    if not root.is_dir():
        return ""
    resolved = root.resolve()
    pairs = []
    for entry in sorted(resolved.iterdir()):
        if entry.name.startswith(".") or not _valid_skill_dir(entry):
            continue
        try:
            skill = scan_skill("local-only", entry, entry / "SKILL.md")
            manifest_hash = hashlib.sha256((entry / "manifest.json").read_bytes()).hexdigest()
        except OSError:
            continue
        pairs.append((entry.name, skill.content_hash, manifest_hash))
    if not pairs:
        return ""
    return hashlib.sha256(json.dumps(pairs).encode("utf-8")).hexdigest()


def list_local_only_skills(
    local_only_root: Optional[Path] = None,
    *,
    canonical_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
) -> List[Dict[str, object]]:
    """列出 local-only 第二正本中的所有 skill 及其元数据与冲突状态。"""
    root = (local_only_root or configured_local_only_root(state_dir=state_dir)).expanduser()
    canonical = (canonical_root or configured_local_root()).expanduser()
    if not root.is_dir():
        return []
    resolved = root.resolve()
    canonical_resolved = canonical.resolve() if canonical.exists() else canonical
    items: List[Dict[str, object]] = []
    for entry in sorted(resolved.iterdir()):
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        manifest = _load_manifest(entry) or {}
        targets = manifest.get("targets") if isinstance(manifest.get("targets"), list) else []
        scope = str(manifest.get("scope") or "personal")
        project_id = _project_id_from_manifest(manifest)
        try:
            scanned = scan_skill("local-only", entry, skill_md)
            content_hash = scanned.content_hash
            risk_level = scanned.risk_level
            description = scanned.description or str(manifest.get("description") or "")
        except OSError:
            content_hash = None
            risk_level = "error"
            description = str(manifest.get("description") or "")
        items.append(
            {
                "skill_id": str(manifest.get("skill_id") or entry.name),
                "dir_name": entry.name,
                "path": str(entry),
                "scope": scope,
                "project_id": project_id,
                "targets": [str(t) for t in targets],
                "active": _active_manifest(manifest) if manifest else False,
                "has_manifest": (entry / "manifest.json").is_file(),
                "risk_level": risk_level,
                "content_hash": content_hash,
                "description": description,
                "canonical_conflict": os.path.lexists(canonical_resolved / entry.name),
                "origin": "sidecar-local-only",
            }
        )
    return items


def _plan_tool_removals(tool: FanoutTool, local_only: Path, wanted: Iterable[str]) -> List[Dict[str, object]]:
    wanted_set = set(wanted)
    items: List[Dict[str, object]] = []
    if not tool.root.exists():
        return items
    lo_resolved = local_only.resolve()
    for entry in sorted(tool.root.iterdir()):
        if entry.name.startswith(".") or entry.name in wanted_set:
            continue
        if not entry.is_symlink():
            continue
        raw = Path(os.readlink(entry))
        target = raw if raw.is_absolute() else (entry.parent / raw)
        normalized = Path(os.path.normpath(target))
        if _within(normalized, local_only) or _within(normalized, lo_resolved):
            action = "retire_link" if entry.exists() else "remove_dangling_link"
            items.append({"name": entry.name, "action": action, "link_target": str(raw)})
    return items


def build_local_only_fanout_plan(
    local_only_root: Optional[Path] = None,
    *,
    canonical_root: Optional[Path] = None,
    tools: Optional[Sequence[FanoutTool]] = None,
    tool_ids: Optional[Sequence[str]] = None,
    state_dir: Optional[Path] = None,
) -> Dict[str, object]:
    """为 local-only 第二正本生成跨工具软链扇出计划（不修改任何文件）。"""
    root = (local_only_root or configured_local_only_root(state_dir=state_dir)).expanduser()
    canonical = (canonical_root or configured_local_root()).expanduser()
    resolved_tools = list(tools if tools is not None else configured_tools())
    if tool_ids:
        unknown = set(tool_ids) - {t.tool_id for t in resolved_tools}
        if unknown:
            raise ConfigError(f"unknown or disabled fanout tool: {', '.join(sorted(unknown))}")
        resolved_tools = [t for t in resolved_tools if t.tool_id in set(tool_ids)]

    candidates: List[Dict[str, object]] = []
    canonical_conflicts: List[str] = []
    skipped_skills: Dict[str, str] = {}
    if root.is_dir():
        lo_resolved = root.resolve()
        canon_resolved = canonical.resolve() if canonical.exists() else canonical
        for entry in sorted(lo_resolved.iterdir()):
            if entry.name.startswith("."):
                continue
            if not _valid_skill_dir(entry):
                skipped_skills[entry.name] = "invalid_package"
                continue
            manifest = _load_manifest(entry)
            if manifest is None:
                skipped_skills[entry.name] = "invalid_manifest"
                continue
            if manifest.get("skill_id") and manifest.get("skill_id") != entry.name:
                skipped_skills[entry.name] = "skill_id_mismatch"
                continue
            if not _active_manifest(manifest):
                skipped_skills[entry.name] = "inactive"
                continue
            if str(manifest.get("scope") or "personal") == "project":
                skipped_skills[entry.name] = "project_scope"
                continue
            if os.path.lexists(canon_resolved / entry.name):
                canonical_conflicts.append(entry.name)
                skipped_skills[entry.name] = "canonical_conflict"
                continue
            scanned = scan_skill("local-only", entry, entry / "SKILL.md")
            if scanned.risk_level == "error":
                skipped_skills[entry.name] = "risk_error"
                continue
            raw_targets = manifest.get("targets")
            if not isinstance(raw_targets, list) or not raw_targets:
                skipped_skills[entry.name] = "no_targets"
                continue
            candidates.append(
                {
                    "name": entry.name,
                    "source": entry,
                    "targets": {str(t) for t in raw_targets},
                    "content_hash": scanned.content_hash,
                    "risk_level": scanned.risk_level,
                }
            )

    result_tools = []
    lo_resolved = root.resolve() if root.exists() else root
    for tool in resolved_tools:
        tool_root = tool.root.expanduser()
        report: Dict[str, object] = {"tool_id": tool.tool_id, "root": str(tool_root), "mode": tool.mode}
        if tool.mode != "link":
            report["skipped"] = "local-only fanout only supports link mode"
            result_tools.append(report)
            continue
        if not tool_root.exists():
            report["skipped"] = "tool root not found on this device"
            result_tools.append(report)
            continue
        if root.exists() and tool_root.resolve() == lo_resolved:
            report["skipped"] = "tool root is the local-only root"
            result_tools.append(report)
            continue

        items: List[Dict[str, object]] = []
        not_placed: Dict[str, int] = {}
        wanted = set()
        for cand in candidates:
            if not (tool.aliases & cand["targets"]):
                not_placed["not_targeted"] = not_placed.get("not_targeted", 0) + 1
                continue
            name = str(cand["name"])
            source: Path = cand["source"]
            entry = tool_root / name
            wanted.add(name)
            item: Dict[str, object] = {
                "name": name,
                "skill_id": name,
                "content_hash": cand["content_hash"],
                "risk_level": cand["risk_level"],
                "source_path": str(source),
            }
            if not entry.exists() and not entry.is_symlink():
                item["action"] = "link"
            elif entry.is_symlink():
                raw_link = os.readlink(entry)
                item["link_target"] = raw_link
                real = Path(os.path.realpath(entry))
                if raw_link == str(source) and real == source:
                    item["action"] = "ok"
                elif real == source or _within(real, lo_resolved):
                    # 含二级中转链（如 ~/.claude/skills/x -> ~/.codex/skills/x -> local-only/x），升级为直链
                    item["action"] = "relink"
                else:
                    item["action"] = "foreign_link"
            else:
                item["action"] = "conflict"
                item["reason"] = "existing non-symlink entry is in the way"
            items.append(item)

        items.extend(_plan_tool_removals(tool, root, wanted))
        summary: Dict[str, int] = {}
        for it in items:
            act = str(it["action"])
            summary[act] = summary.get(act, 0) + 1
        report.update(
            summary=dict(sorted(summary.items())),
            not_placed=dict(sorted(not_placed.items())),
            items=items,
        )
        result_tools.append(report)

    return {
        "local_only_root": str(root),
        "canonical_root": str(canonical),
        "skills": len(candidates),
        "canonical_conflicts": sorted(canonical_conflicts),
        "skipped_skills": dict(sorted(skipped_skills.items())),
        "dry_run": True,
        "tools": result_tools,
    }


def run_local_only_fanout(
    local_only_root: Optional[Path] = None,
    *,
    canonical_root: Optional[Path] = None,
    tools: Optional[Sequence[FanoutTool]] = None,
    tool_ids: Optional[Sequence[str]] = None,
    yes: bool = False,
    state_dir: Optional[Path] = None,
) -> Dict[str, object]:
    """执行 local-only 本机跨工具软链扇出（绝不修改 WebDAV 或云端正本）。"""
    if not yes:
        return build_local_only_fanout_plan(
            local_only_root,
            canonical_root=canonical_root,
            tools=tools,
            tool_ids=tool_ids,
            state_dir=state_dir,
        )
    root = (local_only_root or configured_local_only_root(state_dir=state_dir)).expanduser()
    canonical = (canonical_root or configured_local_root()).expanduser()
    resolved_tools = list(tools if tools is not None else configured_tools())
    if tool_ids:
        unknown = set(tool_ids) - {t.tool_id for t in resolved_tools}
        if unknown:
            raise ConfigError(f"unknown or disabled fanout tool: {', '.join(sorted(unknown))}")
        resolved_tools = [t for t in resolved_tools if t.tool_id in set(tool_ids)]

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    record: Dict[str, object] = {
        "record_type": "skill-sync-local-only-fanout-run",
        "run_id": run_id,
        "local_only_root": str(root),
        "canonical_root": str(canonical),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": False,
        "tools": [],
        "canonical_conflicts": [],
    }
    conflicts_seen = set()
    for tool in resolved_tools:
        with tool_lock(tool.tool_id, state_dir):
            full_plan = build_local_only_fanout_plan(
                root,
                canonical_root=canonical,
                tools=[tool],
                state_dir=state_dir,
            )
            conflicts_seen.update(full_plan.get("canonical_conflicts", []))
            plan = full_plan["tools"][0]
            report: Dict[str, object] = {
                "tool_id": tool.tool_id,
                "mode": tool.mode,
                "root": plan["root"],
            }
            if plan.get("skipped"):
                report["skipped"] = plan["skipped"]
                record["tools"].append(report)
                continue
            executed, failed = [], []
            for item in plan["items"]:
                action = str(item["action"])
                if action in _NOOP_ACTIONS:
                    continue
                entry = tool.root.expanduser() / str(item["name"])
                try:
                    if action == "link":
                        if entry.exists() or entry.is_symlink():
                            raise FanoutError(f"{entry} appeared since planning")
                        _swap_symlink(entry, str(item["source_path"]), run_id)
                        executed.append({"name": item["name"], "action": action})
                    elif action == "relink":
                        old = os.readlink(entry)
                        _swap_symlink(entry, str(item["source_path"]), run_id)
                        executed.append({"name": item["name"], "action": action, "old_link_target": old})
                    elif action in {"retire_link", "remove_dangling_link"}:
                        if not entry.is_symlink():
                            raise FanoutError(f"{entry} is no longer a symlink")
                        old = os.readlink(entry)
                        entry.unlink()
                        executed.append({"name": item["name"], "action": action, "old_link_target": old})
                    else:
                        raise FanoutError(f"unknown local-only fanout action: {action}")
                except (OSError, FanoutError) as exc:
                    failed.append({"name": item["name"], "action": action, "error": str(exc)})
            report["executed"] = executed
            report["failed"] = failed
            report["summary"] = plan["summary"]
            report["conflicts"] = sorted(str(i["name"]) for i in plan["items"] if i["action"] == "conflict")
            record["tools"].append(report)
    record["canonical_conflicts"] = sorted(conflicts_seen)
    record["finished_at"] = datetime.now(timezone.utc).isoformat()
    return record
