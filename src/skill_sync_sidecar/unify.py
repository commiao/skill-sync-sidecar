"""Consolidate a reviewed Mac installation, after verifying the live repository."""
import hashlib
import json
import os
import re
import shutil
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from .central_lifecycle import _skill_lifecycle_state
from .config import configured_base_record, configured_local_root, sidecar_state_dir
from .fanout import configured_tools, tool_lock
from .local_skill import LocalSkillError, _publication_manifest, publication_content_hash, publish_local_skill
from .protect import make_readonly, move_path
from .release_versions import release_version
from .remote import join_remote_path
from .scanner import scan_skill
from .stage import stage_skill
from .tool_registry import managed_tool_roots


def _read(path, name):
    if path.is_symlink() or not (path / "SKILL.md").is_file() or any(
        f.is_symlink() or (f.name == "SKILL.md" and f.parent != path) for f in path.rglob("*")
    ):
        raise LocalSkillError(f"只支持独立的全局 Skill 实体目录：{path}")
    record = scan_skill("local", path, path / "SKILL.md")
    if record.skill_id != name or record.scope != "global" or record.risk_level == "error":
        raise LocalSkillError(f"请先核实来源、范围和风险：{path}")
    return record


def _inventory(canonical, tools, name):
    entries = {}
    for key, path in [("sidecar", canonical)] + [(tool.tool_id, tool.root / name) for tool in tools]:
        if not os.path.lexists(path):
            continue
        if key != "sidecar" and path.is_symlink():
            continue  # Never claim links owned by other package managers.
        if path.parent.resolve() != path.parent:
            raise LocalSkillError(f"目录已重定向：{path.parent}")
        entries[key] = _read(path, name)
    return entries


def _revision(entries):
    hashes = {key: (str(record.path), record.content_hash) for key, record in entries.items()}
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def _package(record, destination, digest):
    # Stage only the publishable payload, never ignored tool files or symlinks.
    destination.mkdir()
    for file in record.files:
        if file.path == "manifest.json":
            continue
        source = record.path / file.path
        target = destination / file.path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    (destination / "manifest.json").write_text(
        json.dumps(_publication_manifest(record), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if _read(destination, record.skill_id).content_hash != digest:
        raise LocalSkillError("发布包已变化，请刷新重试")


def _replace(entries, staged, canonical, replace_canonical, *, new_links=None):
    root = sidecar_state_dir() / "desktop-link-migrations"
    root.mkdir(parents=True, exist_ok=True)
    backup = Path(mkdtemp(prefix="unify-", dir=root))
    paths = {key: item.path for key, item in entries.items() if key != "sidecar"}
    paths.update(new_links or {})
    if replace_canonical:
        paths = {"sidecar": canonical, **paths}
    (backup / "plan.json").write_text(json.dumps({k: str(v) for k, v in paths.items()}))
    moved, installed = [], []
    try:
        for key, path in paths.items():
            if key in entries:
                if _read(path, canonical.name).content_hash != entries[key].content_hash:
                    raise LocalSkillError(f"确认后目录内容已变化：{path}")
                old = backup / key / path.name
                move_path(path, old)
                moved.append((old, path))
            if key == "sidecar":
                if os.path.lexists(path):
                    raise LocalSkillError("本机正本已变化")
                staged.rename(path)
                installed.append(path)
                make_readonly(path)
            else:
                path.symlink_to(canonical, target_is_directory=True)
                installed.append(path)
                if not path.samefile(canonical):
                    raise LocalSkillError(f"软链验证失败：{path}")
    except Exception:
        for path in reversed(installed):
            if path == canonical:
                move_path(path, backup / "failed-package")
            elif path.is_symlink() and os.readlink(path) == str(canonical):
                path.unlink()
        for old, path in reversed(moved):
            if not os.path.lexists(path):
                move_path(old, path)
        raise
    return str(backup)


def distribute_first_publish(merged, name, digest, *, adopted=None):
    """Adopt only the selected global package after a successful dashboard upload."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
        raise LocalSkillError("无效 Skill 名称")
    entry, = [s for s in merged["snapshot_index"]["skills"] if s["skill_id"] == name]
    if (entry["scope"] != "global" or entry["content_hash"] != digest
            or entry["archive"] not in merged["approved_archive_paths"]):
        raise LocalSkillError("发布包与本次上传不一致")
    canonical = configured_local_root().expanduser().resolve() / name
    enabled = {key for key, *_ in managed_tool_roots()} | {"cc-switch"}
    tools = sorted((t for t in configured_tools() if t.tool_id in enabled and t.mode == "link"
                    and t.aliases.intersection(entry["targets"]) and t.root.is_dir()
                    and t.root.resolve() != canonical.parent), key=lambda t: t.tool_id)
    state = sidecar_state_dir()
    state.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=state, prefix=".first-publish-") as tmp, ExitStack() as locks:
        staged = Path(stage_skill(merged["snapshot_dir"], Path(tmp), entry).output_path)
        if _read(staged, name).content_hash != digest:
            raise LocalSkillError("本机正本校验失败")
        for tool in tools:
            locks.enter_context(tool_lock(tool.tool_id))
        entries = {}
        if os.path.lexists(canonical):
            current = _read(canonical, name)
            if publication_content_hash(current) != digest:
                raise LocalSkillError("同名本机正本内容不同，已保留")
            entries["sidecar"] = current
        # An explicitly adopted store package may already have several tool aliases.
        # Move only the exact Sidecar-owned source into the rollback backup. Replacing
        # it with a link keeps all existing aliases valid without claiming vendor paths.
        local_only = state / "local-only" / name
        if adopted == local_only and local_only.resolve() == local_only:
            original = _read(local_only, name)
            if publication_content_hash(original) != digest:
                raise LocalSkillError("市场安装内容已变化，保留原目录")
            entries["local-only"] = original
        new_links, conflicts, linked = {}, [], []
        for tool in tools:
            path = tool.root / name
            key = tool.tool_id
            if tool.root.resolve() != tool.root:
                conflicts.append(key)
                continue
            if path.is_symlink():
                if path.resolve() == local_only and "local-only" in entries:
                    linked.append(key)
                    continue
                if os.path.realpath(path) != str(canonical):
                    conflicts.append(key)
                    continue
            elif os.path.lexists(path):
                try:
                    record = _read(path, name)
                    if publication_content_hash(record) != digest:
                        conflicts.append(key)
                        continue
                except (OSError, LocalSkillError):
                    conflicts.append(key)
                    continue
                entries[key] = record
            else:
                new_links[key] = path
            linked.append(key)
        canonical.parent.mkdir(parents=True, exist_ok=True)
        update = "sidecar" not in entries or entries["sidecar"].content_hash != digest
        backup = _replace(entries, staged, canonical, update, new_links=new_links)
        if not update:
            make_readonly(canonical)
        return dict(ok=not conflicts, linked=linked, conflicts=conflicts, backup_path=backup)


def unify_local_skill(payload, remote, prefix, *, yes=False, allow_publish=False):
    name = payload.get("skill_id")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
        raise LocalSkillError("无效 Skill 名称")
    canonical = configured_local_root().expanduser() / name
    enabled = {key for key, *_ in managed_tool_roots()}
    tools = sorted((t for t in configured_tools() if t.tool_id in enabled and t.mode == "link"),
                   key=lambda t: t.tool_id)
    with ExitStack() as stack:
        if yes:
            for tool in tools:
                stack.enter_context(tool_lock(tool.tool_id))
        entries = _inventory(canonical, tools, name)
        revision = _revision(entries)
        record = next((r for r in entries.values() if str(r.path) == payload.get("path")), None)
        if not record or (yes and revision != payload.get("revision")):
            raise LocalSkillError("来源或副本已变化，请重新检查")
        digest = publication_content_hash(record)
        ref = release_version(record, digest, Path.home() / ".local/share")
        if (not digest or digest != payload.get("digest") or not ref or ref["content_hash"] != digest
                or ref.get("copy_state") != "current"):
            raise LocalSkillError("本机来源未经正式发布版本核实，不能覆盖仓库")
        for item in entries.values():
            provenance = item.management.get("provenance")
            repo = provenance.get("repository") if isinstance(provenance, dict) else None
            if repo and repo != ref["repository"]:
                raise LocalSkillError("同名 Skill 的来源仓库不同，请手工核实")
        index_path = join_remote_path(prefix, "index.json")
        index = remote.get_bytes(index_path)

        def remote_digest(data):
            matches = [r for r in json.loads(data)["skills"] if r.get("skill_id") == name]
            if (len(matches) != 1 or _skill_lifecycle_state(matches[0]) != "published"
                    or matches[0].get("scope") != "global"
                    or (matches[0].get("provenance") or {}).get("repository") != ref["repository"]):
                raise LocalSkillError("远程仓库来源或范围未核实")
            return matches[0].get("content_hash")

        before = remote_digest(index)
        if not before or payload.get("remote_hash") != before:
            raise LocalSkillError("仓库清单已变化，请刷新重试")
        upload = before != digest
        if upload and yes and not allow_publish:
            raise LocalSkillError("未开启发布权限")
        update = "sidecar" not in entries or entries["sidecar"].content_hash != digest
        result = dict(ok=True, revision=revision, upload=upload, update_local=update,
                      copies=[k for k in entries if k != "sidecar"], dry_run=not yes)
        with TemporaryDirectory(dir=sidecar_state_dir() if yes else None, prefix=".skill-unify-") as tmp:
            staged = Path(tmp).resolve() / name
            _package(record, staged, digest)
            if upload:
                snapshot = Path(tmp) / ".snapshot"
                snapshot.mkdir()
                (snapshot / "index.json").write_bytes(index)
                receipt = publish_local_skill(
                    staged.parent, snapshot, name, remote, remote_prefix=prefix,
                    last_applied_record=configured_base_record(), record_base=False, yes=yes,
                )
                result["snapshot_id"] = receipt.get("snapshot_id")
            if not yes:
                return result
            # Some WebDAV servers briefly serve the old index after a successful PUT.
            confirmed = remote_digest(remote.get_bytes(index_path))
            for delay in (1, 2, 4, 8):
                if not upload or confirmed != before:
                    break
                time.sleep(delay)
                confirmed = remote_digest(remote.get_bytes(index_path))
            if confirmed != digest:
                raise LocalSkillError("远程尚未确认，本地未改动。请刷新后再统一本机副本")
            if _revision(_inventory(canonical, tools, name)) != revision:
                raise LocalSkillError("远程已确认，本机目录已变化，请刷新后重新检查")
            result["backup_path"] = _replace(entries, staged, canonical, update)
            return result
