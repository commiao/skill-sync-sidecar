"""Apply independent pulls for the OpenClaw service without advancing skipped bases."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from .apply import ApplyError, execute_apply_plan, rollback_apply_record
from .publication_policy import declared_policy, publication_policy
from .scanner import normalize_skill_id, parse_skill_manifest, scan_roots, scan_skill
from .stage import StageError, stage_skill
from .sync_apply import PULL_ACTIONS, _build_pull_apply_plan, _write_sync_base_record


def _eligible(entry):
    targets = entry.get("targets")
    return (entry.get("scope") == "global" and isinstance(targets, list)
            and any(str(t).strip().lower() == "openclaw" for t in targets)
            and not declared_policy(entry) and entry.get("risk_level") != "error")


def _read(path):
    if not (path / "SKILL.md").is_file():
        raise ValueError("missing SKILL.md")
    return scan_skill("openclaw", path, path / "SKILL.md")


def _protected(record):
    return publication_policy(record) or declared_policy(parse_skill_manifest(record.path / "manifest.json"))


def _body(record):
    return {f.path: f.sha256 for f in record.files if f.path != "manifest.json"}


def _prepare_existing(record, staged):
    # Ignored files (local configuration, caches, etc.) are not part of the
    # digest. Carry them through a directory replacement, never overwrite one.
    managed = {f.path for f in record.files}
    for old in record.path.rglob("*"):
        rel = old.relative_to(record.path)
        new = staged / rel
        if old.is_symlink() or (old.name == "SKILL.md" and old.parent != record.path):
            raise ValueError("linked or nested installation requires review")
        if old.is_dir():
            new.mkdir(parents=True, exist_ok=True)
        elif not old.is_file():
            raise ValueError("special local file requires review")
        elif rel.as_posix() not in managed:
            if new.exists():
                raise ValueError("local-only file collides with incoming file")
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old, new)
        elif new.is_file():
            shutil.copymode(old, new)


def _pull_one(root, cache, snapshot, entry, item, local, backups, dry_run):
    name = item["skill_id"]
    if name != normalize_skill_id(name) or not item["remote_hash"]:
        raise ValueError("invalid identity or hash")
    dest = local.path if local else root / name
    if dest.parent != root or dest.is_symlink():
        raise ValueError("unsafe installation path")
    if local:
        if not item["local_hash"] or local.content_hash != item["local_hash"]:
            raise ValueError("local version changed since planning")
        # OpenClaw keeps its global skills under a Git workspace. The generic
        # scanner infers project scope there even for legacy, manifestless
        # copies. Only a matching prior base and a verified global package can
        # migrate that case. Never disregard an explicit local manifest.
        legacy = (local.scope == "project" and not os.path.lexists(dest / "manifest.json")
                  and item["base_hash"] == local.content_hash)
        if (local.scope != "global" and not legacy) or _protected(local):
            raise ValueError("protected local installation")
    elif item["local_hash"] or os.path.lexists(dest):
        raise ValueError("missing or occupied destination")
    archive = (cache / entry["archive"]).resolve()
    archive.relative_to(cache.resolve())
    with TemporaryDirectory(prefix="openclaw-pull-") as tmp:
        staged = stage_skill(cache, Path(tmp).resolve(), entry)
        source = Path(staged.output_path)
        package = _read(source)
        if (package.skill_id != name or package.content_hash != item["remote_hash"]
                or package.risk_level == "error" or _protected(package)
                or package.scope != "global" or not any(str(t).strip().lower() == "openclaw" for t in package.targets)):
            raise ValueError("staged identity, hash or scope mismatch")
        files = {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()}
        if files != {f.path for f in package.files}:
            raise ValueError("unmanaged files in incoming package")
        manifest_only = local and "manifest.json" in files and _body(local) == _body(package)
        if manifest_only:
            # A metadata update must not replace a running tool's private files.
            manifest = dest / "manifest.json"
            if manifest.is_symlink() or (manifest.exists() and not any(
                    f.path == "manifest.json" for f in local.files)):
                raise ValueError("unmanaged manifest")
            if manifest.exists():
                shutil.copymode(manifest, source / manifest.name)
        elif local:
            _prepare_existing(local, source)
            if _read(source).content_hash != item["remote_hash"]:
                raise ValueError("local files would alter installed content")
        plan = _build_pull_apply_plan(
            root, cache, {"snapshot_id": snapshot, "skills": [vars(staged)]},
            {name: vars(staged)}, {"items": [item]}, "mixed-scope-root", backups)
        plan["items"][0]["target_path"] = str(dest)
        if manifest_only:
            change = plan["items"][0]
            change.update(action="replace_manifest", source_path=str(source / manifest.name),
                          target_path=str(manifest), backup_path=str(Path(change["backup_path"]) / manifest.name))
        if dry_run:
            return None
        if dest.is_symlink() or (not local and os.path.lexists(dest)):
            raise ValueError("destination changed during staging")
        if local and _read(dest).content_hash != item["local_hash"]:
            raise ValueError("local version changed during staging")
        receipt = execute_apply_plan(plan)
        path = receipt["record_path"]
        try:
            if _read(dest).content_hash != item["remote_hash"]:
                raise ValueError("installed content verification failed")
        except Exception:
            rollback_apply_record(Path(path))
            raise
        return path


def pull_openclaw(root, cache, index, plan, prefix, backups, dry_run):
    """Keep the original plan for conflict reporting and persist only verified progress."""
    root = root.resolve()
    remote = {v["skill_id"]: v for v in index["skills"]}
    local = {r.skill_id: r for r in scan_roots([f"openclaw={root}"]).skills}
    bases = {i["skill_id"]: i["base_hash"] for i in plan["items"] if i["base_hash"]}
    receipts, failures, skipped = {}, {}, []
    for item in plan["items"]:
        name = item["skill_id"]
        if not item["allowed"]:
            continue
        entry = remote.get(name, {})
        if item["plan_action"] not in PULL_ACTIONS:
            if item["status_action"] in {"same_without_base", "already_converged"} and _eligible(entry):
                bases[name] = item["remote_hash"]
            continue
        if not _eligible(entry):
            skipped.append(name)
            continue
        try:
            path = _pull_one(root, cache, index["snapshot_id"], entry, item,
                             local.get(name), backups, dry_run)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, BadZipFile, StageError, ApplyError) as exc:
            failures[name] = str(exc)
            continue
        if path:
            receipts[name] = path
            bases[name] = item["remote_hash"]

    record = None
    if not dry_run and (receipts or any(bases.get(i["skill_id"]) != i["base_hash"] for i in plan["items"])):
        merged = {"snapshot_id": index["snapshot_id"], "skills": [
            {"skill_id": name, "content_hash": digest} for name, digest in bases.items()
        ]}
        record = _write_sync_base_record(root, merged, prefix)
    return {"mode": "openclaw-pull", "applied": len(receipts), "uploaded": 0,
            "base_record_path": record, "receipts": receipts,
            "out_of_scope": skipped, "failed": failures}
