from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional
from zipfile import BadZipFile

from .protect import remove_path
from .blocked_report import build_blocked_report
from .conflicts import build_conflict_packages
from .remote import Remote, download_snapshot
from .stage import StageError
from .sync_apply import execute_sync_apply
from .sync_plan import build_sync_plan
from .sync_state import build_sync_status
from .tombstones import build_tombstones


class SyncCycleError(RuntimeError):
    pass


DELETE_PLAN_ACTIONS = {"delete_local", "deprecate_remote"}


def run_sync_cycle(
    local_root: Path,
    remote: Remote,
    remote_prefix: str,
    cache_dir: Path,
    work_dir: Path,
    last_applied_record: Optional[Path] = None,
    allow_new: bool = False,
    allow_delete: bool = False,
    writer_policy: str = "push-pull",
    dry_run: bool = True,
    target: str = "cc-switch-global",
    backup_root: Optional[Path] = None,
) -> Dict[str, object]:
    snapshot_index = download_snapshot(remote, cache_dir, remote_prefix)
    status = build_sync_status(local_root, cache_dir, last_applied_record)
    plan = build_sync_plan(status, allow_new=allow_new, allow_delete=allow_delete, writer_policy=writer_policy)
    independent = (os.environ.get("SKILL_SYNC_OPENCLAW_PULL") == "1"
                   and target == "mixed-scope-root" and writer_policy == "pull-only")
    report_errors = {}

    def report(name, build):
        try:
            return build(status, local_root, cache_dir, work_dir, last_applied_record)
        except (StageError, BadZipFile, ValueError, OSError) as exc:
            if not independent:
                raise
            report_errors[name] = str(exc)
            return None

    conflicts = report("conflicts", _build_conflicts_if_needed)
    tombstones = report("tombstones", _build_tombstones_if_needed)
    blocked_report = _write_blocked_report(
        plan,
        local_root,
        cache_dir,
        work_dir,
        last_applied_record,
        allow_new,
        allow_delete,
        writer_policy,
    )
    delete_actions = _count_delete_plan_actions(plan)

    apply_result = None
    cycle_status = "dry_run" if dry_run else "blocked"
    if independent:
        from .openclaw_pull import pull_openclaw
        apply_result = pull_openclaw(local_root, cache_dir, snapshot_index, plan,
                                     remote_prefix, backup_root, dry_run)
        apply_result["report_errors"] = report_errors
        if not dry_run and not (plan["blocked"] or report_errors or delete_actions or apply_result["failed"]):
            cycle_status = "complete"
    elif not dry_run and plan["blocked"] == 0 and delete_actions == 0 and not conflicts:
        apply_result = execute_sync_apply(
            local_root,
            cache_dir,
            last_applied_record=last_applied_record,
            allow_new=allow_new,
            allow_delete=allow_delete,
            writer_policy=writer_policy,
            remote=remote,
            remote_prefix=remote_prefix,
            target=target,
            backup_root=backup_root,
        )
        cycle_status = "complete"

    return {
        "status": cycle_status,
        "dry_run": dry_run,
        "local_root": str(local_root.resolve()),
        "remote_prefix": remote_prefix,
        "cache_dir": str(cache_dir.resolve()),
        "work_dir": str(work_dir.resolve()),
        "snapshot_id": snapshot_index.get("snapshot_id"),
        "snapshot_total": snapshot_index.get("total"),
        "sync_status": status,
        "sync_plan": plan,
        "conflicts": conflicts,
        "tombstones": tombstones,
        "blocked_report": blocked_report,
        "delete_actions": delete_actions,
        "apply_result": apply_result,
        "reason": ("OpenClaw review report incomplete" if report_errors else
                   "some OpenClaw pulls failed verification or installation"
                   if apply_result and apply_result.get("failed")
                   else _reason(dry_run, plan, conflicts, tombstones, delete_actions)),
    }


def _build_conflicts_if_needed(
    status: Dict[str, object],
    local_root: Path,
    cache_dir: Path,
    work_dir: Path,
    last_applied_record: Optional[Path],
) -> Optional[Dict[str, object]]:
    if not status.get("has_conflicts"):
        _reset_generated_report_dir(work_dir / "conflicts")
        return None
    _reset_generated_report_dir(work_dir / "conflicts")
    return build_conflict_packages(local_root, cache_dir, work_dir / "conflicts", last_applied_record)


def _build_tombstones_if_needed(
    status: Dict[str, object],
    local_root: Path,
    cache_dir: Path,
    work_dir: Path,
    last_applied_record: Optional[Path],
) -> Optional[Dict[str, object]]:
    # Refresh even an empty index, while preserving historical rollback material.
    result = build_tombstones(local_root, cache_dir, work_dir / "tombstones", last_applied_record)
    return result if result["total_tombstones"] else None


def _reset_generated_report_dir(path: Path) -> None:
    # 冲突包、删除记录里有从只读正本复制来的目录，删除要先解除只读
    remove_path(path)


def _write_blocked_report(
    plan: Dict[str, object],
    local_root: Path,
    cache_dir: Path,
    work_dir: Path,
    last_applied_record: Optional[Path],
    allow_new: bool,
    allow_delete: bool,
    writer_policy: str,
) -> Optional[Dict[str, object]]:
    return build_blocked_report(
        local_root,
        cache_dir,
        work_dir / "blocked-report",
        last_applied_record,
        allow_new=allow_new,
        allow_delete=allow_delete,
        writer_policy=writer_policy,
    )


def _count_delete_plan_actions(plan: Dict[str, object]) -> int:
    return sum(1 for item in plan.get("items", []) if item.get("plan_action") in DELETE_PLAN_ACTIONS and item.get("allowed"))


def _reason(
    dry_run: bool,
    plan: Dict[str, object],
    conflicts: Optional[Dict[str, object]],
    tombstones: Optional[Dict[str, object]],
    delete_actions: int,
) -> str:
    if dry_run:
        return "dry-run only; no files changed"
    if conflicts and conflicts.get("total_conflicts", 0):
        return "conflicts were materialized for manual review"
    if delete_actions:
        return "delete/deprecate review is staged as tombstones and not executed automatically"
    if plan.get("blocked"):
        return "sync plan has blocked items"
    if tombstones and tombstones.get("total_tombstones", 0):
        return "delete tombstones were materialized for manual review"
    return "sync actions applied"


__all__ = ["SyncCycleError", "run_sync_cycle"]
