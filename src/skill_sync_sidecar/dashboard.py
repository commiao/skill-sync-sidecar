from __future__ import annotations

import copy
import gzip
import json
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse

from .hub_import import build_hub_import_diagnosis, build_hub_import_preview_package, execute_hub_import_apply
from .ops_status import build_ops_status
from .plugin_source import cached_plugin
from .project_visibility import build_projects_visibility, inspect_project_skills
from .tool_source import reported_owner
from .publication_policy import declared_policy
from .projection import ProjectionError, build_tool_projection
from .remote import Remote, RemoteError, download_snapshot
from .tool_status import build_device_tool_status


@dataclass(frozen=True)
class DashboardConfig:
    local_root: Path
    remote_snapshot: Path
    base_record: Optional[Path] = None
    state_file: Optional[Path] = None
    blocked_report: Optional[Path] = None
    openclaw_reconcile_report: Optional[Path] = None
    openclaw_reconcile_root: Optional[Path] = None
    allow_new: bool = False
    allow_delete: bool = False
    writer_policy: str = "push-pull"
    peer_status_files: Optional[Dict[str, Path]] = None
    hub_import_work_dir: Optional[Path] = None
    legacy_skillshub_report_file: Optional[Path] = None


@dataclass(frozen=True)
class GatewayConfig:
    remote: Remote
    remote_prefix: str
    cache_dir: Path
    refresh_interval_seconds: float = 60.0
    peer_status_files: Optional[Dict[str, Path]] = None
    remote_peer_status_paths: Optional[Dict[str, str]] = None
    hub_import_work_dir: Optional[Path] = None


class RemoteSnapshotCache:
    def __init__(self, remote: Remote, prefix: str, cache_dir: Path, refresh_interval_seconds: float):
        self.remote = remote
        self.prefix = prefix
        self.cache_dir = cache_dir.expanduser()
        self.refresh_interval_seconds = max(0.0, refresh_interval_seconds)
        self._last_refresh = 0.0

    def snapshot_dir(self) -> Path:
        return self._snapshot_dir(force=False)

    def force_refresh(self) -> Path:
        return self._snapshot_dir(force=True)

    def _snapshot_dir(self, *, force: bool) -> Path:
        index_path = self.cache_dir / "index.json"
        now = time.monotonic()
        stale = now - self._last_refresh >= self.refresh_interval_seconds
        if force or stale or not index_path.exists():
            download_snapshot(self.remote, self.cache_dir, self.prefix)
            self._last_refresh = now
        return self.cache_dir


class DashboardSummaryCache:
    """Fast, stale-safe cache for the browser summary endpoint."""

    def __init__(
        self,
        status_provider: Callable[[], dict],
        *,
        timeout_seconds: float = 2.0,
        stale_after_seconds: float = 120.0,
    ):
        self.status_provider = status_provider
        self.timeout_seconds = max(0.05, timeout_seconds)
        self.stale_after_seconds = max(0.0, stale_after_seconds)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skill-sync-summary")
        self._lock = threading.Lock()
        self._payload: Optional[dict] = None
        self._updated_monotonic: Optional[float] = None
        self._updated_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_attempt_at: Optional[str] = None
        self._inflight: Optional[Future] = None

    def get_summary(self, *, force: bool = False) -> tuple[int, dict]:
        if force:
            with self._lock:
                self._last_attempt_at = datetime.now(timezone.utc).isoformat()
            try:
                payload = self._refresh()
            except Exception as exc:  # pragma: no cover - defensive cache boundary
                with self._lock:
                    self._last_error = str(exc)
                    if self._inflight is not None and self._inflight.done():
                        self._inflight = None
                return 500, self._miss_payload(str(exc))
            with self._lock:
                self._store_locked(payload)
                if self._inflight is not None and self._inflight.done():
                    self._inflight = None
                return 200, self._payload_with_metadata("fresh", 0.0)

        now = time.monotonic()
        with self._lock:
            self._consume_finished_locked()
            if self._payload is not None:
                age = self._age_seconds(now)
                state = "fresh" if age is not None and age < self.stale_after_seconds else "stale"
                if state == "stale":
                    self._ensure_refresh_locked()
                return 200, self._payload_with_metadata(state, age)
            future = self._ensure_refresh_locked()

        try:
            payload = future.result(timeout=self.timeout_seconds)
        except TimeoutError:
            with self._lock:
                self._last_error = f"summary refresh timed out after {self.timeout_seconds:g}s"
            return 503, self._miss_payload("summary refresh timed out")
        except Exception as exc:  # pragma: no cover - defensive cache boundary
            with self._lock:
                self._last_error = str(exc)
                if self._inflight is future:
                    self._inflight = None
            return 500, self._miss_payload(str(exc))

        with self._lock:
            self._store_locked(payload)
            if self._inflight is future:
                self._inflight = None
            return 200, self._payload_with_metadata("fresh", 0.0)

    def healthz(self) -> dict:
        now = time.monotonic()
        with self._lock:
            self._consume_finished_locked()
            age = self._age_seconds(now)
            state = "empty" if self._payload is None else "fresh" if age is not None and age < self.stale_after_seconds else "stale"
            return {
                "state": state,
                "generated_at": self._updated_at,
                "age_seconds": age,
                "stale_after_seconds": self.stale_after_seconds,
                "timeout_seconds": self.timeout_seconds,
                "refresh_in_flight": self._inflight is not None,
                "last_attempt_at": self._last_attempt_at,
                "last_error": self._last_error,
            }

    def _refresh(self) -> dict:
        return build_dashboard_summary(self.status_provider())

    def _ensure_refresh_locked(self) -> Future:
        if self._inflight is None or self._inflight.done():
            self._last_attempt_at = datetime.now(timezone.utc).isoformat()
            self._inflight = self._executor.submit(self._refresh)
        return self._inflight

    def _consume_finished_locked(self) -> None:
        if self._inflight is None or not self._inflight.done():
            return
        future = self._inflight
        self._inflight = None
        try:
            self._store_locked(future.result())
        except Exception as exc:  # pragma: no cover - defensive cache boundary
            self._last_error = str(exc)

    def _store_locked(self, payload: dict) -> None:
        self._payload = copy.deepcopy(payload)
        self._updated_monotonic = time.monotonic()
        self._updated_at = datetime.now(timezone.utc).isoformat()
        self._last_error = None

    def _age_seconds(self, now: float) -> Optional[float]:
        if self._updated_monotonic is None:
            return None
        return round(max(0.0, now - self._updated_monotonic), 3)

    def _payload_with_metadata(self, state: str, age_seconds: Optional[float]) -> dict:
        payload = copy.deepcopy(self._payload or {})
        metadata = {
            "state": state,
            "generated_at": self._updated_at,
            "age_seconds": age_seconds,
            "stale_after_seconds": self.stale_after_seconds,
            "timeout_seconds": self.timeout_seconds,
            "refresh_in_flight": self._inflight is not None,
            "last_attempt_at": self._last_attempt_at,
            "last_error": self._last_error,
        }
        payload["summary_cache"] = metadata
        dashboard = payload.get("dashboard")
        if isinstance(dashboard, dict):
            dashboard["summary_cache"] = metadata
        return payload

    def _miss_payload(self, error: str) -> dict:
        metadata = self.healthz()
        metadata["state"] = "miss"
        metadata["last_error"] = error
        return {
            "ok": False,
            "health": "red",
            "error": error,
            "summary_cache": metadata,
            "dashboard": {
                "health": "red",
                "blocked": 0,
                "operator": {
                    "headline": "状态聚合超时",
                    "next_action": "检查共享库、设备上报或 gateway 日志；没有可用缓存时 summary 会返回 503。",
                    "sync_path": "Gateway summary cache",
                    "snapshot_id": None,
                    "devices": {},
                    "blocked_count": 0,
                },
                "blocked_items": [],
                "devices": [],
                "tools": [],
                "device_tools": [],
                "summary_cache": metadata,
            },
        }


def _safe_project_visibility(local_root: Path) -> dict:
    try:
        return build_projects_visibility(canonical_root=local_root)
    except Exception as exc:  # pragma: no cover - defensive dashboard boundary
        return {
            "tools": ["claude-code", "codex", "cursor", "qoder"],
            "local_only_root": "",
            "local_only_skills": [],
            "project_count": 0,
            "managed_count": 0,
            "observed_count": 0,
            "projects": [],
            "error": str(exc),
        }


def _compact_project_visibility(pv: object) -> dict:
    if not isinstance(pv, dict):
        return {
            "tools": ["claude-code", "codex", "cursor", "qoder"],
            "local_only_root": "",
            "local_only_skills": [],
            "project_count": 0,
            "managed_count": 0,
            "observed_count": 0,
            "projects": [],
        }
    compact_projects = []
    for proj in pv.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        if isinstance(proj.get("global_skills"), list):
            relevant_globals = [g for g in proj["global_skills"] if isinstance(g, dict) and g.get("relevant_to_project")]
        elif isinstance(proj.get("relevant_global_skills"), list):
            relevant_globals = proj["relevant_global_skills"]
        else:
            relevant_globals = []
        compact_projects.append({
            "project_id": proj.get("project_id"),
            "root": proj.get("root"),
            "exists": proj.get("exists"),
            "is_git": proj.get("is_git"),
            "mode": proj.get("mode"),
            "discover": proj.get("discover"),
            "registered": proj.get("registered"),
            "tools": proj.get("tools", ["claude-code", "codex", "cursor", "qoder"]),
            "extra_dirs": proj.get("extra_dirs", []),
            "project_skills": proj.get("project_skills", []),
            "relevant_global_skills": relevant_globals,
            "summary": proj.get("summary", {}),
            "error": proj.get("error"),
        })
    return {
        "tools": pv.get("tools", ["claude-code", "codex", "cursor", "qoder"]),
        "local_only_root": pv.get("local_only_root", ""),
        "local_only_skills": pv.get("local_only_skills", []),
        "project_count": pv.get("project_count", len(compact_projects)),
        "managed_count": pv.get("managed_count", 0),
        "observed_count": pv.get("observed_count", 0),
        "projects": compact_projects,
    }


def build_dashboard_status(config: DashboardConfig) -> dict:
    status = build_ops_status(
        config.local_root,
        config.remote_snapshot,
        base_record=config.base_record,
        state_file=config.state_file,
        blocked_report=config.blocked_report,
        openclaw_reconcile_report=config.openclaw_reconcile_report,
        openclaw_reconcile_root=config.openclaw_reconcile_root,
        allow_new=config.allow_new,
        allow_delete=config.allow_delete,
        writer_policy=config.writer_policy,
    )
    peers = _load_peer_status_files(config.peer_status_files or {})
    devices = _device_overview(status, peers)
    blocked_items = _blocked_items(status, peers)
    operator = _operator_summary(status, devices, blocked_items)
    projection = _safe_tool_projection(config.remote_snapshot)
    hub_import = _safe_hub_import_diagnosis()
    legacy_skillshub = _legacy_skillshub_dashboard_model(_load_legacy_skillshub_report(config.legacy_skillshub_report_file))
    local_tools = build_device_tool_status()
    planned_devices = [
        device
        for device in _planned_device_overview()
        if device.get("id") not in {item.get("id") for item in devices}
    ]
    device_tools = _device_tool_overview(devices, {"mac": {"tools": local_tools, "published_at": _status_last_seen_at(status)}, **peers})
    tool_projection = _merge_tool_projection(local_tools, projection)
    dashboard_health = _aggregate_health([status.get("health")] + [device.get("health") for device in devices])
    status["service_health"] = status.get("health")
    status["health"] = dashboard_health
    status["dashboard"] = {
        "health": dashboard_health,
        "blocked": len(blocked_items),
        "operator": operator,
        "blocked_items": blocked_items,
        "devices": devices,
        "planned_devices": planned_devices,
        "tools": tool_projection,
        "device_tools": device_tools,
        "tool_projection": projection,
        "hub_import": hub_import,
        "legacy_skillshub": legacy_skillshub,
        "local_workspace": _local_workspace_model(devices, device_tools, blocked_items),
        "central_repository": _central_repository_model(status, snapshot=status.get("remote_snapshot"), tools=tool_projection, blocked_items=blocked_items),
        "device_map": _device_map_model(devices, planned_devices, device_tools, blocked_items),
        "project_visibility": _compact_project_visibility(_safe_project_visibility(config.local_root)),
        "skill_inventory": _skill_inventory_model(
            device_tools,
            central_skills=_central_snapshot_skill_items(config.remote_snapshot),
            blocked_items=blocked_items,
            ownership_catalog=_load_skill_ownership_catalog(
                config.local_root.expanduser().parent / "skill-ownership.json"
            ),
        ),
    }
    return status


def build_gateway_status(
    cache: RemoteSnapshotCache,
    peer_status_files: Optional[Dict[str, Path]] = None,
    remote_peer_status: Optional[Dict[str, dict]] = None,
) -> dict:
    snapshot_dir = cache.snapshot_dir()
    index_path = snapshot_dir / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    snapshot = {
        "ok": True,
        "path": str(snapshot_dir),
        "snapshot_id": index.get("snapshot_id"),
        "created_at": index.get("created_at"),
        "total": index.get("total", len(index.get("skills", []))),
        "protocol_version": index.get("protocol_version"),
        "skills": _central_snapshot_skill_items(snapshot_dir, index=index),
    }
    peers = dict(remote_peer_status or {})
    peers.update(_load_peer_status_files(peer_status_files or {}))
    status = {
        "ok": True,
        "health": "green",
        "mode": "gateway",
        "local_root": None,
        "remote_snapshot": snapshot,
        "base_record": None,
        "daemon_state": {
            "ok": True,
            "status": "gateway",
            "daemon_status": "running",
            "target": "webdav-observer",
            "writer_policy": "read-only",
            "interval_seconds": cache.refresh_interval_seconds,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        "blocked_report": None,
        "sync_plan": {
            "ok": True,
            "writer_policy": "read-only",
            "total": snapshot["total"],
            "summary": {"observed": snapshot["total"]},
            "allowed": 0,
            "blocked": 0,
            "safe_to_apply": False,
            "status_summary": {"observed": snapshot["total"]},
            "local_overrides": {"total": 0, "skills": []},
            "has_conflicts": False,
        },
        "openclaw_reconcile": None,
        "openclaw_gate": {"ok": True, "available": False, "reason": "gateway mode does not run OpenClaw reconcile"},
        "allow_new": False,
        "allow_delete": False,
        "writer_policy": "read-only",
        "error_count": 0,
    }
    devices = _gateway_device_overview(snapshot, peers)
    blocked_items = _blocked_items(status, peers)
    operator = _operator_summary(status, devices, blocked_items)
    projection = _safe_tool_projection(snapshot_dir)
    hub_import = _safe_hub_import_diagnosis()
    mac_peer = peers.get("mac") if isinstance(peers.get("mac"), dict) else {}
    legacy_skillshub = _legacy_skillshub_dashboard_model(mac_peer.get("legacy_skillshub"))
    planned_devices = [
        device
        for device in _planned_device_overview()
        if device.get("id") not in {item.get("id") for item in devices}
    ]
    tools = _gateway_tool_overview(projection)
    device_tools = _device_tool_overview(devices, peers)
    dashboard_health = _aggregate_health([status.get("health")] + [device.get("health") for device in devices])
    status["service_health"] = status.get("health")
    status["health"] = dashboard_health
    status["dashboard"] = {
        "health": dashboard_health,
        "blocked": len(blocked_items),
        "operator": operator,
        "blocked_items": blocked_items,
        "devices": devices,
        "planned_devices": planned_devices,
        "tools": tools,
        "device_tools": device_tools,
        "tool_projection": projection,
        "hub_import": hub_import,
        "legacy_skillshub": legacy_skillshub,
        "local_workspace": _local_workspace_model(devices, device_tools, blocked_items),
        "central_repository": _central_repository_model(status, snapshot=snapshot, tools=tools, blocked_items=blocked_items),
        "device_map": _device_map_model(devices, planned_devices, device_tools, blocked_items),
        "skill_inventory": _skill_inventory_model(
            device_tools, central_skills=snapshot.get("skills"), blocked_items=blocked_items,
            ownership_catalog=_load_skill_ownership_catalog(cache.cache_dir.parent / "skill-ownership.json"),
        ),
    }
    return status


def _compact_tool_summary(tool: object) -> object:
    if not isinstance(tool, dict):
        return tool
    return {key: value for key, value in tool.items() if key != "skill_items"}


def _compact_tools_summary(tools: object) -> list:
    if not isinstance(tools, list):
        return []
    return [_compact_tool_summary(tool) for tool in tools]


def _compact_device_tools_summary(device_tools: object) -> list:
    if not isinstance(device_tools, list):
        return []
    groups = []
    for group in device_tools:
        if not isinstance(group, dict):
            groups.append(group)
            continue
        item = dict(group)
        if isinstance(group.get("tools"), list):
            item["tools"] = _compact_tools_summary(group["tools"])
        groups.append(item)
    return groups


def _compact_local_workspace_summary(workspace: object) -> dict:
    if not isinstance(workspace, dict):
        return {}
    compact = dict(workspace)
    if isinstance(workspace.get("tools"), list):
        compact["tools"] = _compact_tools_summary(workspace["tools"])
    return compact


def build_dashboard_summary(status: dict) -> dict:
    """Return the compact status shape used by the browser dashboard."""
    dashboard = status.get("dashboard") if isinstance(status.get("dashboard"), dict) else {}
    sync_plan = status.get("sync_plan") if isinstance(status.get("sync_plan"), dict) else {}
    remote_snapshot = status.get("remote_snapshot") if isinstance(status.get("remote_snapshot"), dict) else {}
    daemon_state = status.get("daemon_state") if isinstance(status.get("daemon_state"), dict) else {}
    blocked_report = status.get("blocked_report") if isinstance(status.get("blocked_report"), dict) else {}
    base_record = status.get("base_record") if isinstance(status.get("base_record"), dict) else {}
    return {
        "ok": status.get("ok"),
        "health": dashboard.get("health") or status.get("health"),
        "service_health": status.get("service_health"),
        "mode": status.get("mode"),
        "local_root": status.get("local_root"),
        "writer_policy": status.get("writer_policy"),
        "allow_new": status.get("allow_new"),
        "allow_delete": status.get("allow_delete"),
        "error_count": status.get("error_count"),
        "error": status.get("error"),
        "remote_snapshot": {
            "ok": remote_snapshot.get("ok"),
            "path": remote_snapshot.get("path"),
            "snapshot_id": remote_snapshot.get("snapshot_id"),
            "created_at": remote_snapshot.get("created_at"),
            "total": remote_snapshot.get("total"),
            "protocol_version": remote_snapshot.get("protocol_version"),
        },
        "base_record": {
            "ok": base_record.get("ok"),
            "path": base_record.get("path"),
            "snapshot_id": base_record.get("snapshot_id"),
            "applied_count": base_record.get("applied_count"),
        } if base_record else None,
        "daemon_state": {
            "ok": daemon_state.get("ok"),
            "status": daemon_state.get("status"),
            "daemon_status": daemon_state.get("daemon_status"),
            "target": daemon_state.get("target"),
            "writer_policy": daemon_state.get("writer_policy"),
            "interval_seconds": daemon_state.get("interval_seconds"),
            "stop_on_blocked": daemon_state.get("stop_on_blocked"),
            "updated_at": daemon_state.get("updated_at"),
            "cycles_run": daemon_state.get("cycles_run"),
            "last_cycle": daemon_state.get("last_cycle"),
            "path": daemon_state.get("path"),
        },
        "blocked_report": {
            "ok": blocked_report.get("ok"),
            "path": blocked_report.get("path"),
            "total": blocked_report.get("total"),
            "summary": blocked_report.get("summary"),
        } if blocked_report else None,
        "sync_plan": {
            "ok": sync_plan.get("ok"),
            "writer_policy": sync_plan.get("writer_policy"),
            "total": sync_plan.get("total"),
            "summary": sync_plan.get("summary"),
            "allowed": sync_plan.get("allowed"),
            "blocked": sync_plan.get("blocked"),
            "blocked_items": sync_plan.get("blocked_items", []),
            "safe_to_apply": sync_plan.get("safe_to_apply"),
            "status_summary": sync_plan.get("status_summary"),
            "local_overrides": sync_plan.get("local_overrides"),
            "has_conflicts": sync_plan.get("has_conflicts"),
        },
        "dashboard": {
            "health": dashboard.get("health"),
            "blocked": dashboard.get("blocked"),
            "operator": dashboard.get("operator"),
            "blocked_items": dashboard.get("blocked_items", []),
            "devices": dashboard.get("devices", []),
            "planned_devices": dashboard.get("planned_devices", []),
            "tools": _compact_tools_summary(dashboard.get("tools", [])),
            "device_tools": _compact_device_tools_summary(dashboard.get("device_tools", [])),
            "local_workspace": _compact_local_workspace_summary(dashboard.get("local_workspace", {})),
            "central_repository": dashboard.get("central_repository", {}),
            "device_map": dashboard.get("device_map", {}),
            "project_visibility": _compact_project_visibility(dashboard.get("project_visibility")),
            "skill_inventory": dashboard.get("skill_inventory", {}),
            "hub_import": _compact_hub_import(dashboard.get("hub_import")),
            "legacy_skillshub": dashboard.get("legacy_skillshub", {}),
        },
    }


def build_dashboard_overview(summary: dict) -> dict:
    """Return a small operator overview without per-skill inventories."""
    dashboard = summary.get("dashboard") if isinstance(summary.get("dashboard"), dict) else {}
    remote_snapshot = summary.get("remote_snapshot") if isinstance(summary.get("remote_snapshot"), dict) else {}
    sync_plan = summary.get("sync_plan") if isinstance(summary.get("sync_plan"), dict) else {}
    daemon_state = summary.get("daemon_state") if isinstance(summary.get("daemon_state"), dict) else {}
    inventory = dashboard.get("skill_inventory") if isinstance(dashboard.get("skill_inventory"), dict) else {}
    return {
        "ok": summary.get("ok"),
        "health": summary.get("health"),
        "service_health": summary.get("service_health"),
        "mode": summary.get("mode"),
        "writer_policy": summary.get("writer_policy"),
        "remote_snapshot": {
            "snapshot_id": remote_snapshot.get("snapshot_id"),
            "created_at": remote_snapshot.get("created_at"),
            "total": remote_snapshot.get("total"),
        },
        "daemon_state": {
            "status": daemon_state.get("status"),
            "daemon_status": daemon_state.get("daemon_status"),
            "target": daemon_state.get("target"),
            "writer_policy": daemon_state.get("writer_policy"),
            "updated_at": daemon_state.get("updated_at"),
        },
        "sync_plan": {
            "summary": sync_plan.get("summary"),
            "allowed": sync_plan.get("allowed"),
            "blocked": sync_plan.get("blocked"),
            "safe_to_apply": sync_plan.get("safe_to_apply"),
            "has_conflicts": sync_plan.get("has_conflicts"),
        },
        "dashboard": {
            "health": dashboard.get("health"),
            "blocked": dashboard.get("blocked"),
            "operator": dashboard.get("operator"),
            "blocked_items": dashboard.get("blocked_items", []),
            "devices": dashboard.get("devices", []),
            "planned_devices": dashboard.get("planned_devices", []),
            "tools": _compact_tools_summary(dashboard.get("tools", [])),
            "device_tools": _compact_device_tools_overview(dashboard.get("device_tools")),
            "skill_inventory": {
                "total": inventory.get("total"),
                "published": inventory.get("published"),
                "unpublished": inventory.get("unpublished"),
                "personal": inventory.get("personal", 0),
                "marketplace": inventory.get("marketplace", 0),
                "tool_managed": inventory.get("tool_managed", 0),
                "plugin_managed": inventory.get("plugin_managed", 0),
                "project": inventory.get("project"),
                "deprecated": inventory.get("deprecated"),
                "pending": inventory.get("pending"),
                "summary": _compact_skill_inventory_summary(inventory),
            },
            "hub_import": _compact_hub_import(dashboard.get("hub_import")),
            "legacy_skillshub": _compact_legacy_skillshub(dashboard.get("legacy_skillshub")),
        },
        "summary_cache": summary.get("summary_cache"),
    }


def _compact_skill_inventory_summary(inventory: object) -> dict:
    if not isinstance(inventory, dict):
        return {}
    items = inventory.get("items") if isinstance(inventory.get("items"), list) else []
    pending_ordinary = 0
    pending_blocking = 0
    installed = 0
    publishable = 0
    installed_by_tool: dict[str, int] = {}
    installed_by_device: dict[str, int] = {}
    installed_by_device_tool: dict[str, dict[str, int]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        pending = int(item.get("pending") or 0)
        if pending > 0:
            if item.get("sync_state") == "source_changed":
                pending_ordinary += 1
            else:
                pending_blocking += 1
        installations = item.get("installations") if isinstance(item.get("installations"), list) else []
        if installations:
            installed += 1
        item_tool_ids: set[str] = set()
        item_device_ids: set[str] = set()
        item_device_tool_ids: set[tuple[str, str]] = set()
        for inst in installations:
            if not isinstance(inst, dict):
                continue
            tool_id = str(inst.get("tool_id") or "").strip()
            device_id = str(inst.get("device_id") or "").strip()
            if tool_id:
                item_tool_ids.add(tool_id)
            if device_id:
                item_device_ids.add(device_id)
            if device_id and tool_id:
                item_device_tool_ids.add((device_id, tool_id))
        for tool_id in item_tool_ids:
            installed_by_tool[tool_id] = installed_by_tool.get(tool_id, 0) + 1
        for device_id in item_device_ids:
            installed_by_device[device_id] = installed_by_device.get(device_id, 0) + 1
        for device_id, tool_id in item_device_tool_ids:
            tools = installed_by_device_tool.setdefault(device_id, {})
            tools[tool_id] = tools.get(tool_id, 0) + 1
        central = item.get("central") if isinstance(item.get("central"), dict) else {}
        if central.get("state") == "unpublished" and item.get("scope") != "project" and any(
            inst.get("path") and not inst.get("managed_by") and not declared_policy(inst)
            and not (isinstance(inst.get("plugin"), dict) and inst["plugin"].get("kind") == "managed")
            for inst in installations if isinstance(inst, dict)
        ):
            publishable += 1
    return {
        "installed": installed,
        "publishable": publishable,
        "pending_ordinary": pending_ordinary,
        "pending_blocking": pending_blocking,
        "installed_by_tool": dict(sorted(installed_by_tool.items())),
        "installed_by_device": dict(sorted(installed_by_device.items())),
        "installed_by_device_tool": {
            device_id: dict(sorted(tools.items()))
            for device_id, tools in sorted(installed_by_device_tool.items())
        },
    }


def _compact_device_tools_overview(device_tools: object) -> list[dict]:
    if not isinstance(device_tools, list):
        return []
    groups: list[dict] = []
    for group in device_tools:
        if not isinstance(group, dict):
            continue
        tools = group.get("tools") if isinstance(group.get("tools"), list) else []
        groups.append(
            {
                "device_id": group.get("device_id"),
                "device_name": group.get("device_name"),
                "health": group.get("health"),
                "reported": group.get("reported"),
                "peer_status_version": group.get("peer_status_version"),
                "last_seen_at": group.get("last_seen_at"),
                "freshness": group.get("freshness"),
                "note": group.get("note"),
                "tools": [
                    {
                        "id": tool.get("id"),
                        "name": tool.get("name"),
                        "state": tool.get("state"),
                        "skills": tool.get("skills"),
                        "installed": tool.get("installed"),
                        "risk": tool.get("risk"),
                        "plugins": _compact_tool_plugins(tool.get("plugins")),
                        "note": tool.get("note"),
                    }
                    for tool in tools
                    if isinstance(tool, dict)
                ],
            }
        )
    return groups


def _compact_tool_plugins(value: object) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    return {
        "state": value.get("state"),
        "count": value.get("count"),
        "note": value.get("note"),
    }


def _compact_hub_import(hub_import: object) -> dict:
    if not isinstance(hub_import, dict):
        return {}
    action_plan = hub_import.get("action_plan") if isinstance(hub_import.get("action_plan"), dict) else {}
    return {
        "ok": hub_import.get("ok"),
        "error": hub_import.get("error"),
        "hub_total": hub_import.get("hub_total"),
        "source_total": hub_import.get("source_total"),
        "summary": hub_import.get("summary", {}),
        "action_plan": {
            "mode": action_plan.get("mode"),
            "safe_to_apply_automatically": action_plan.get("safe_to_apply_automatically"),
            "summary": action_plan.get("summary", {}),
            "review_required": action_plan.get("review_required"),
        },
        "items": _compact_hub_import_items(hub_import.get("items")),
    }


def _compact_legacy_skillshub(report: object) -> dict:
    if not isinstance(report, dict):
        return {}
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    return {
        "available": report.get("available"),
        "source": report.get("source"),
        "measured_at": report.get("measured_at"),
        "freshness": report.get("freshness"),
        "snapshot_id": report.get("snapshot_id"),
        "note": report.get("note"),
        "summary": {
            "legacy_skills": summary.get("legacy_skills"),
            "linked_skills": summary.get("linked_skills"),
            "linked_entries": summary.get("linked_entries"),
            "central_missing": summary.get("central_missing"),
            "central_changed": summary.get("central_changed"),
            "detachable_links": summary.get("detachable_links"),
        },
    }


def _compact_hub_import_items(items: object, *, per_status_limit: int = 12) -> list[dict]:
    if not isinstance(items, list):
        return []
    statuses = ["importable", "update_available", "already_in_hub", "not_compatible"]
    selected: list[dict] = []
    seen: set[int] = set()
    for status in statuses:
        count = 0
        for index, item in enumerate(items):
            if count >= per_status_limit:
                break
            if index in seen or not isinstance(item, dict) or item.get("status") != status:
                continue
            selected.append(item)
            seen.add(index)
            count += 1
    if not selected:
        selected = [item for item in items[:per_status_limit] if isinstance(item, dict)]
    return selected


def build_hub_import_preview_response(
    work_dir: Optional[Path] = None,
    *,
    hub_root: Optional[Path] = None,
    source_roots: Optional[Sequence[Tuple[str, Path]]] = None,
) -> dict:
    root = Path(work_dir or _default_hub_import_work_dir()).expanduser()
    preview_dir = root / _timestamp_id()
    package = build_hub_import_preview_package(hub_root or Path.home() / ".skillshub", source_roots=source_roots, out_dir=preview_dir)
    apply_plan = execute_hub_import_apply(Path(str(package["preview_json"])))
    return {
        "ok": True,
        "record_type": "skill-sync-dashboard-hub-import-preview",
        "mode": "dry_run",
        "writes_files": False,
        "preview": {
            "out_dir": package.get("out_dir"),
            "preview_json": package.get("preview_json"),
            "preview_md": package.get("preview_md"),
            "action_summary": package.get("action_summary"),
            "review_required": package.get("review_required"),
            "actions": len(package.get("actions", [])) if isinstance(package.get("actions"), list) else 0,
        },
        "apply_plan": {
            "dry_run": apply_plan.get("dry_run"),
            "allowed": apply_plan.get("allowed"),
            "blocked": apply_plan.get("blocked"),
            "total": apply_plan.get("total"),
            "items": apply_plan.get("items", [])[:40],
        },
    }


def _load_peer_status_files(peer_status_files: Dict[str, Path]) -> Dict[str, dict]:
    peers = {}
    for peer_id, path in peer_status_files.items():
        try:
            data = json.loads(path.expanduser().read_text(encoding="utf-8"))
        except Exception as exc:
            peers[peer_id] = {
                "id": peer_id,
                "health": "red",
                "error": str(exc),
            }
            continue
        if isinstance(data, dict):
            peers[peer_id] = data
    return peers


def _load_remote_peer_status(remote: Remote, remote_peer_status_paths: Dict[str, str]) -> Dict[str, dict]:
    peers = {}
    for peer_id, path in remote_peer_status_paths.items():
        try:
            data = json.loads(remote.get_bytes(path).decode("utf-8"))
        except Exception as exc:
            peers[peer_id] = {
                "id": peer_id,
                "peer_id": peer_id,
                "health": "red",
                "error": str(exc),
                "status_source": "webdav",
                "status_path": path,
            }
            continue
        if isinstance(data, dict):
            copied = dict(data)
            copied.setdefault("id", peer_id)
            copied.setdefault("peer_id", peer_id)
            copied["status_source"] = "webdav"
            copied["status_path"] = path
            peers[peer_id] = copied
    return peers


def _safe_tool_projection(snapshot_dir: Path) -> dict:
    try:
        return build_tool_projection(snapshot_dir)
    except ProjectionError as exc:
        return {"ok": False, "error": str(exc), "tools": []}


def _safe_hub_import_diagnosis() -> dict:
    try:
        data = build_hub_import_diagnosis()
        data["ok"] = True
        return data
    except Exception as exc:  # pragma: no cover - diagnosis should not break dashboard
        return {"ok": False, "error": str(exc), "summary": {}, "items": []}


def _load_legacy_skillshub_report(report_file: Optional[Path]) -> Optional[dict]:
    if report_file is None:
        return None
    try:
        data = json.loads(report_file.expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _legacy_skillshub_dashboard_model(report: object) -> dict:
    if not isinstance(report, dict):
        return {
            "available": False,
            "source": "Mac Agent",
            "measured_at": None,
            "freshness": _freshness_info(None),
            "snapshot_id": None,
            "summary": {},
            "items": [],
            "note": "Mac Agent 尚未上报旧 Skillshub 目录依赖报告。",
        }
    available = bool(report.get("available"))
    measured_at = report.get("measured_at")
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    raw_items = report.get("items") if isinstance(report.get("items"), list) else []
    items = []
    for item in raw_items:
        if not isinstance(item, dict) or not item.get("skill_id"):
            continue
        items.append(
            {
                "skill_id": str(item["skill_id"]),
                "name": item.get("name") or item["skill_id"],
                "central_state": item.get("central_state"),
                "central_reason": item.get("central_reason"),
                "tools": [str(tool) for tool in item.get("tools", []) if tool],
                "link_count": int(item.get("link_count") or 0),
                "detachable_link_count": int(item.get("detachable_link_count") or 0),
                "action": item.get("action"),
                "action_detail": item.get("action_detail"),
            }
        )
    return {
        "available": available,
        "source": "Mac Agent",
        "measured_at": measured_at,
        "freshness": _freshness_info(measured_at),
        "snapshot_id": report.get("snapshot_id"),
        "summary": summary,
        "items": items,
        "note": "由 Mac Agent 扫描旧目录并与当前共享库快照比对；NAS 只读展示这一份结果。" if available else str(report.get("reason") or "Mac Agent 无法读取旧 Skillshub 目录。"),
    }


def _default_hub_import_work_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "skill-sync-sidecar" / "work" / "hub-import-preview"


def _timestamp_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def _freshness_info(last_seen_at: Optional[str]) -> dict:
    if not last_seen_at:
        return {"state": "unknown", "label": "未知", "age_seconds": None}
    parsed = _parse_datetime(last_seen_at)
    if not parsed:
        return {"state": "unknown", "label": "时间不可解析", "age_seconds": None}
    age_seconds = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
    if age_seconds < 10 * 60:
        state = "fresh"
    elif age_seconds < 30 * 60:
        state = "aging"
    else:
        state = "stale"
    return {"state": state, "label": _age_label(age_seconds), "age_seconds": age_seconds}


def _parse_datetime(value: str) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _age_label(age_seconds: int) -> str:
    if age_seconds < 60:
        return "刚刚"
    if age_seconds < 3600:
        return f"{age_seconds // 60} 分钟前"
    if age_seconds < 86400:
        return f"{age_seconds // 3600} 小时前"
    return f"{age_seconds // 86400} 天前"


def _status_last_seen_at(status: dict) -> Optional[str]:
    daemon = status.get("daemon_state") if isinstance(status.get("daemon_state"), dict) else {}
    snapshot = status.get("remote_snapshot") if isinstance(status.get("remote_snapshot"), dict) else {}
    for value in (
        status.get("published_at"),
        daemon.get("updated_at"),
        snapshot.get("created_at"),
        status.get("updated_at"),
    ):
        if value:
            return str(value)
    return None


def _merge_tool_projection(tools: list[dict], projection: dict) -> list[dict]:
    projection_by_id = {
        str(tool.get("id")): tool
        for tool in projection.get("tools", [])
        if isinstance(tool, dict)
    }
    merged = []
    for tool in tools:
        copied = dict(tool)
        projected = projection_by_id.get(str(tool.get("id")))
        if projected:
            summary = projected.get("summary", {}) if isinstance(projected.get("summary"), dict) else {}
            copied["projection"] = {
                "canonical_targeted": projected.get("canonical_targeted"),
                "missing": summary.get("missing", 0),
                "drift": summary.get("drift", 0),
                "unsupported_scope": summary.get("unsupported_scope", 0),
                "not_targeted": summary.get("not_targeted", 0),
                "blocked_error": summary.get("blocked_error", 0),
                "extra_local": len(projected.get("extra_local", [])) if isinstance(projected.get("extra_local"), list) else 0,
            }
        merged.append(copied)
    return merged


def _gateway_tool_overview(projection: dict) -> list[dict]:
    tools = []
    for projected in projection.get("tools", []):
        if not isinstance(projected, dict):
            continue
        summary = projected.get("summary", {}) if isinstance(projected.get("summary"), dict) else {}
        tools.append(
            {
                "id": projected.get("id"),
                "name": projected.get("name") or projected.get("id"),
                "path": ", ".join(str(root) for root in projected.get("roots", []) if root),
                "role": "远端投影",
                "installed": None,
                "state": "observer",
                "skills": projected.get("canonical_targeted"),
                "risk": {},
                "note": "Gateway 只观察共享库快照；不扫描 NAS 容器内的工具目录。",
                "projection": {
                    "canonical_targeted": projected.get("canonical_targeted"),
                    "missing": None,
                    "drift": None,
                    "unsupported_scope": summary.get("unsupported_scope", 0),
                    "not_targeted": summary.get("not_targeted", 0),
                    "blocked_error": summary.get("blocked_error", 0),
                    "extra_local": None,
                },
            }
        )
    return tools


def _device_overview(status: dict, peers: Optional[Dict[str, dict]] = None) -> list[dict]:
    peers = peers or {}
    sync_plan = status.get("sync_plan") if isinstance(status.get("sync_plan"), dict) else {}
    daemon = status.get("daemon_state") if isinstance(status.get("daemon_state"), dict) else {}
    blocked = sync_plan.get("blocked")
    local_overrides = sync_plan.get("local_overrides") if isinstance(sync_plan.get("local_overrides"), dict) else {}
    current_note = "同步已完成" if status.get("health") == "green" else "需要查看确认清单"
    last_seen_at = _status_last_seen_at(status)
    openclaw = peers.get("oc-vps") or peers.get("openclaw")
    openclaw_device = _peer_device(
        "oc-vps",
        "oc-vps / OpenClaw",
        "已接入设备",
        openclaw,
        fallback_policy="pull-only + local-only",
        fallback_note="OpenClaw 已部署 sidecar；本机 dashboard 尚未读取到 peer status 文件",
        fallback_local_policy=["disk-cleanup", "lark-cli-adapter"],
    )
    return [
        {
            "id": "mac",
            "name": "Mac 本机",
            "kind": "当前设备",
            "health": status.get("health", "unknown"),
            "skills": status.get("remote_snapshot", {}).get("total"),
            "snapshot_id": status.get("remote_snapshot", {}).get("snapshot_id"),
            "blocked": blocked,
            "policy": _policy_label(status.get("writer_policy"), daemon.get("writer_policy")),
            "note": current_note,
            "local_policy": local_overrides.get("skills", []),
            "last_seen_at": last_seen_at,
            "freshness": _freshness_info(last_seen_at),
        },
        openclaw_device,
    ]


def _gateway_device_overview(snapshot: dict, peers: Dict[str, dict]) -> list[dict]:
    mac = peers.get("mac")
    openclaw = peers.get("oc-vps") or peers.get("openclaw")
    gateway_last_seen_at = datetime.now(timezone.utc).isoformat()
    devices = [
        {
            "id": "gateway",
            "name": "Gateway / NAS",
            "kind": "观察台",
            "health": "green",
            "skills": snapshot.get("total"),
            "snapshot_id": snapshot.get("snapshot_id"),
            "blocked": 0,
            "policy": "read-only",
            "note": "直接读取共享库快照，不依赖 Mac 静态导出",
            "local_policy": [],
            "last_seen_at": gateway_last_seen_at,
            "freshness": _freshness_info(gateway_last_seen_at),
        },
        _peer_device(
            "mac",
            "Mac 本机",
            "已接入设备",
            mac,
            fallback_policy="push-pull",
            fallback_note="gateway 尚未读取到 Mac peer status；canonical snapshot 仍可观察",
            fallback_local_policy=[],
        ),
        _peer_device(
            "oc-vps",
            "oc-vps / OpenClaw",
            "已接入设备",
            openclaw,
            fallback_policy="pull-only + local-only",
            fallback_note="gateway 尚未读取到 OpenClaw peer status；canonical snapshot 仍可观察",
            fallback_local_policy=["disk-cleanup", "lark-cli-adapter"],
        ),
    ]
    known_peer_ids = {"mac", "oc-vps", "openclaw"}
    for peer_id in sorted(str(key) for key in peers.keys() if str(key) not in known_peer_ids):
        peer = peers.get(peer_id)
        devices.append(
            _peer_device(
                peer_id,
                _peer_display_name(peer_id, peer),
                "已接入设备",
                peer,
                fallback_policy="peer-reported",
                fallback_note="gateway 尚未读取到该设备 peer status；等待 Agent 上报",
                fallback_local_policy=[],
            )
        )
    return devices


def _peer_display_name(peer_id: str, peer: Optional[dict]) -> str:
    device = peer.get("device") if isinstance(peer, dict) and isinstance(peer.get("device"), dict) else {}
    for value in (device.get("name"), peer.get("device_name") if isinstance(peer, dict) else None):
        if value:
            return str(value)
    if peer_id in {"win", "windows"}:
        return "Windows"
    return peer_id


def _planned_device_overview() -> list[dict]:
    return [
        {
            "id": "win",
            "name": "Windows",
            "kind": "后续接入",
            "health": "not_configured",
            "skills": None,
            "snapshot_id": None,
            "blocked": None,
            "policy": "本阶段跳过",
            "note": "已从当前验收范围移出；后续需要三端同步时再安装 Agent。",
            "local_policy": [],
            "last_seen_at": None,
            "freshness": _freshness_info(None),
        },
    ]


def _peer_device(
    peer_id: str,
    name: str,
    kind: str,
    status: Optional[dict],
    fallback_policy: str,
    fallback_note: str,
    fallback_local_policy: list[str],
) -> dict:
    if not status:
        return {
            "id": peer_id,
            "name": name,
            "kind": kind,
            "health": "not_connected",
            "skills": None,
            "snapshot_id": None,
            "blocked": None,
            "policy": fallback_policy,
            "note": fallback_note,
            "local_policy": fallback_local_policy,
            "last_seen_at": None,
            "freshness": _freshness_info(None),
        }
    sync_plan = status.get("sync_plan") if isinstance(status.get("sync_plan"), dict) else {}
    remote_snapshot = status.get("remote_snapshot") if isinstance(status.get("remote_snapshot"), dict) else {}
    local_overrides = sync_plan.get("local_overrides") if isinstance(sync_plan.get("local_overrides"), dict) else {}
    health = status.get("health", "unknown")
    blocked = sync_plan.get("blocked")
    last_seen_at = _status_last_seen_at(status)
    peer_blocked_items = _blocked_report_items(peer_id, name, status)
    if status.get("error"):
        note = f"读取 peer status 失败：{status.get('error')}"
    elif health == "green":
        note = "设备 Agent 已上报只读实测状态" if status.get("mode") == "peer-observer" else "远端同步已完成"
    elif health == "yellow":
        if peer_blocked_items and all(item.get("operator_state") == "source_changed" for item in peer_blocked_items):
            note = "普通待审：OpenClaw 有新修改"
        else:
            note = "远端有需要确认的同步项"
    elif health == "red":
        note = "远端状态异常，需要检查 sidecar"
    else:
        note = "远端状态未知"
    return {
        "id": peer_id,
        "name": name,
        "kind": kind,
        "health": health,
        "skills": remote_snapshot.get("total"),
        "snapshot_id": remote_snapshot.get("snapshot_id"),
        "blocked": blocked,
        "policy": sync_plan.get("writer_policy") or status.get("writer_policy") or fallback_policy,
        "note": note,
        "local_policy": local_overrides.get("skills", []),
        "last_seen_at": last_seen_at,
        "freshness": _freshness_info(last_seen_at),
    }


def _policy_label(preflight_policy: Optional[str], daemon_policy: Optional[str]) -> str:
    if daemon_policy and preflight_policy and daemon_policy != preflight_policy:
        return f"preflight {preflight_policy} / daemon {daemon_policy}"
    return daemon_policy or preflight_policy or "-"


def _aggregate_health(values: list[Optional[str]]) -> str:
    ranked = {"red": 3, "yellow": 2, "green": 1}
    worst = "green"
    for value in values:
        if value in {"not_configured", "not_connected", None}:
            continue
        if ranked.get(str(value), 0) > ranked.get(worst, 0):
            worst = str(value)
    return worst


def _operator_summary(status: dict, devices: list[dict], blocked_items: list[dict]) -> dict:
    health = _aggregate_health([status.get("health")] + [device.get("health") for device in devices])
    daemon = status.get("daemon_state") if isinstance(status.get("daemon_state"), dict) else {}
    snapshot = status.get("remote_snapshot") if isinstance(status.get("remote_snapshot"), dict) else {}
    mac = _find_device(devices, "mac")
    openclaw = _find_device(devices, "oc-vps")
    top_issue = _operator_top_issue(blocked_items)
    action_guide = _operator_action_guide(health, blocked_items)
    if health == "green":
        next_action = "同步链路正常；继续观察 Mac / OpenClaw 自动周期。"
    elif health == "yellow" and top_issue:
        next_action = _operator_next_action_from_guide(action_guide, top_issue)
    elif health == "yellow":
        next_action = "先处理待确认队列；OpenClaw 本地改动需要你确认后再保存。"
    elif health == "red":
        next_action = "先修复共享库快照、设备上报或 sidecar 进程异常。"
    else:
        next_action = "状态未知；先刷新 dashboard 或查看 sidecar 日志。"
    return {
        "headline": _operator_headline_from_guide(health, action_guide),
        "next_action": next_action,
        "sync_path": "Mac / OpenClaw <-> 共享库 -> 各工具目录",
        "snapshot_id": snapshot.get("snapshot_id"),
        "daemon": {
            "status": daemon.get("daemon_status") or daemon.get("status"),
            "target": daemon.get("target"),
            "writer_policy": daemon.get("writer_policy"),
            "interval_seconds": daemon.get("interval_seconds"),
            "last_updated_at": daemon.get("updated_at"),
            "cycles_run": daemon.get("cycles_run"),
        },
        "devices": {
            "mac": _operator_device_line(mac),
            "openclaw": _operator_device_line(openclaw),
        },
        "deferred_devices": {"windows": "本阶段跳过，后续需要三端同步时再接入。"},
        "blocked_count": len(blocked_items),
        "top_issue": top_issue,
        "action_guide": action_guide,
    }


def _operator_headline_from_guide(health: str, action_guide: dict) -> str:
    title = action_guide.get("title") if isinstance(action_guide, dict) else None
    if health == "yellow" and title == "OpenClaw 修改可稍后处理":
        return "服务正常，OpenClaw 可稍后处理"
    if health == "yellow" and title == "OpenClaw 更新需要确认":
        return "OpenClaw 更新待确认"
    return _headline_for_health(health)


def _operator_next_action_from_guide(action_guide: dict, top_issue: dict) -> str:
    title = action_guide.get("title") if isinstance(action_guide, dict) else None
    if title == "OpenClaw 修改可稍后处理":
        return "可以继续管理本机 skill；OpenClaw 改完后再检查。"
    if title == "OpenClaw 更新需要确认":
        skill_id = top_issue.get("skill_id") or "这个 skill"
        return f"{skill_id} 已停止自动上传；先检查确认，安全后再保存到共享库。"
    return action_guide.get("summary") or top_issue["action"]


def _operator_top_issue(blocked_items: list[dict]) -> Optional[dict]:
    if not blocked_items:
        return None
    item = blocked_items[0]
    peer_id = item.get("peer_id")
    peer_name = item.get("peer_name")
    skill_id = item.get("skill_id")
    status_action = item.get("status_action")
    category = item.get("category")
    return {
        "peer_id": peer_id,
        "peer_name": peer_name,
        "skill_id": skill_id,
        "status_action": status_action,
        "category": category,
        "source": item.get("source"),
        "reason": item.get("reason"),
        "recommendation": item.get("recommendation"),
        "action": item.get("operator_action")
        or _operator_issue_action(peer_id, peer_name, skill_id, status_action, category),
        "command": item.get("operator_command"),
    }


def _operator_issue_action(
    peer_id: Optional[str],
    peer_name: Optional[str],
    skill_id: Optional[str],
    status_action: Optional[str],
    category: Optional[str],
) -> str:
    target = _operator_issue_target(peer_id, peer_name, skill_id)
    if category == "conflict":
        return f"先处理 {target} 版本差异；生成只读差异报告后选择保留版本。"
    if category in {"delete", "delete_review"} or status_action == "local_deleted":
        return f"先处理 {target} 缺失项；建议先从共享库找回，确认废弃时在共享库标记下架。"
    if status_action == "remote_deleted":
        return f"先处理 {target} 删除差异；确认是否保留本机版本；物理删除只走中央仓库专门入口。"
    if category == "writer_policy" and status_action in {"push", "push_new"}:
        return f"先处理 {target}；确认后保存。"
    return f"先处理 {target}；查看确认清单。"


def _operator_issue_target(peer_id: Optional[str], peer_name: Optional[str], skill_id: Optional[str]) -> str:
    peer = peer_name or peer_id or "unknown-peer"
    return f"{peer} / {skill_id or 'unknown-skill'}"


def _operator_action_guide(health: str, blocked_items: list[dict]) -> dict:
    openclaw_push_items = [item for item in blocked_items if _is_openclaw_writer_policy_push(item)]
    conflict_items = [
        item for item in blocked_items
        if item.get("category") == "conflict" or item.get("status_action") == "conflict"
    ]
    delete_items = [
        item for item in blocked_items
        if item.get("category") in {"delete", "delete_review"} or item.get("status_action") in {"local_deleted", "remote_deleted"}
    ]
    if health == "green":
        return {
            "state": "green",
            "title": "同步已完成",
            "summary": "Mac、OpenClaw、共享库当前已对齐。需要新增、安装或同步 skill 时，展开“可选：新增或同步 skill”。",
            "steps": [
                {
                    "title": "继续观察",
                    "detail": "保持面板打开即可；需要手动复查时刷新页面或运行状态检查。",
                    "command": "scripts/operator-status.sh",
                    "kind": "verify",
                }
            ],
            "note": "绿色表示没有需要你马上决断的同步工作。",
        }
    if health == "yellow" and conflict_items:
        skill_ids = _operator_skill_ids(conflict_items)
        skill_hint = "、".join(skill_ids[:3]) if skill_ids else "unknown-skill"
        if len(skill_ids) > 3:
            skill_hint += f" 等 {len(skill_ids)} 个"
        command = "skill-sync conflict-package --skill-id " + (skill_ids[0] if skill_ids else "unknown-skill")
        return {
            "state": "yellow",
            "title": "只剩版本差异需要确认",
            "summary": f"当前不能一键保存；只剩 {len(conflict_items)} 个版本差异：{skill_hint}。先生成只读差异报告，报告会告诉你该恢复共享库版、保存 OpenClaw 版，还是手动处理。",
            "steps": [
                {
                    "title": "生成只读差异报告",
                    "detail": "只把两边版本整理出来给你查看，不写共享库，也不改 OpenClaw。",
                    "command": command,
                    "kind": "review",
                },
                {
                    "title": "选择保留哪边",
                    "detail": "报告会给出推荐动作：恢复共享库版、保存 OpenClaw 版，或手动整理最终版本。",
                    "kind": "publish",
                },
                {
                    "title": "刷新状态",
                    "detail": "处理完成后刷新本页，确认项数字下降才算闭环。",
                    "command": "scripts/operator-status.sh",
                    "kind": "verify",
                },
            ],
            "skills": skill_ids,
            "note": "黄色在这里表示安全暂停，不表示服务坏了。",
        }
    if health == "yellow" and delete_items:
        skill_ids = _operator_skill_ids(delete_items)
        skill_hint = "、".join(skill_ids[:3]) if skill_ids else "unknown-skill"
        if len(skill_ids) > 3:
            skill_hint += f" 等 {len(skill_ids)} 个"
        return {
            "state": "yellow",
            "title": "先处理缺失/删除确认",
            "summary": f"当前有 {len(delete_items)} 个缺失/删除确认：{skill_hint}。默认安全动作是保留共享库，不会静默删除；如果是误删，先从共享库恢复到缺失设备。",
            "steps": [
                {
                    "title": "先保留共享库",
                    "detail": "删除确认不会通过保存按钮自动处理，也不会一键删除共享库版本。",
                    "kind": "review",
                },
                {
                    "title": "误删就恢复",
                    "detail": "如果这个 skill 还要用，点页面里的恢复按钮，从共享库恢复到缺失设备。",
                    "kind": "publish",
                },
                {
                    "title": "确实废弃就下架",
                    "detail": "只有确认 skill 已废弃时，才在共享库标记下架/软删除；物理删除只走中央仓库专门入口。",
                    "kind": "verify",
                },
            ],
            "skills": skill_ids,
            "note": "红色邮件提醒来自这类高风险删除确认；它需要你决定保留并恢复，还是在共享库标记下架。",
        }
    if health == "yellow" and openclaw_push_items:
        skill_ids = _operator_skill_ids(openclaw_push_items)
        skill_hint = f"（{'、'.join(skill_ids)}）" if len(skill_ids) <= 2 else "（见下方列表）"
        dry_run = _approved_push_batch_command(skill_ids)
        publish = _approved_push_batch_command(skill_ids, yes=True)
        source_changed_count = sum(1 for item in openclaw_push_items if item.get("operator_state") == "source_changed")
        if source_changed_count:
            title = "OpenClaw 修改可稍后处理"
            summary = f"服务正常；OpenClaw 有 {source_changed_count} 个 skill 又产生新版本{skill_hint}。这只是普通待审，可以稍后处理；不影响管理当前设备的 skill。"
            first_step = "改完后检查最新版本"
            first_detail = "检查只读，不写共享库；如果检查期间 skill 又变化，系统会自动拒绝写入。"
            second_detail = "点同步会先检查，预览确认后才写入共享库。"
            note = "黄色在这里表示普通待审、可稍后处理，不是服务故障。反复出现同一个 skill 时，通常表示源端还在写文件；这只会保护该 skill，不应阻塞其他独立更新。"
        else:
            title = "OpenClaw 更新需要确认"
            summary = f"OpenClaw 有 {len(skill_ids)} 个本地 skill 变更{skill_hint}，sidecar 已暂停自动同步；先检查确认，安全后再保存到共享库。刚保存过同一项又出现，表示 OpenClaw 又产生了新修改，不是按钮失效。"
            first_step = "先检查，不上传"
            first_detail = "只看这次会改什么，不写共享库。"
            second_detail = "只有检查结果显示可以保存，且这些 skill 不再继续编辑时，才保存到共享库。"
            note = "如果 OpenClaw 上这些 skill 仍在被优化，可以先放着继续做；改完后重新检查并保存到共享库。反复出现同一个 skill 时，只保护该 skill，不应阻塞其他独立更新。"
        return {
            "state": "yellow",
            "title": title,
            "summary": summary,
            "steps": [
                {
                    "title": first_step,
                    "detail": first_detail,
                    "command": dry_run,
                    "kind": "dry_run",
                },
                {
                    "title": "确认安全后再保存",
                    "detail": second_detail,
                    "command": publish,
                    "kind": "publish",
                },
                {
                    "title": "刷新状态",
                    "detail": "保存后等 1-2 分钟，刷新本页或运行状态检查，确认 OpenClaw 从 yellow 恢复。",
                    "command": "scripts/operator-status.sh",
                    "kind": "verify",
                },
            ],
            "skills": skill_ids,
            "note": note,
        }
    if health == "yellow":
        return {
            "state": "yellow",
            "title": "有同步事项需要确认",
            "summary": f"当前有 {len(blocked_items)} 个需要确认的同步事项，系统已暂停自动写入以避免误同步。",
            "steps": [
                {
                    "title": "先看确认清单",
                    "detail": "查看下面的确认清单，确认每个 skill 的来源设备、原因和建议命令。",
                    "kind": "review",
                },
                {
                    "title": "处理后刷新状态",
                    "detail": "处理完成后刷新本页，确认数量下降。",
                    "command": "scripts/operator-status.sh",
                    "kind": "verify",
                },
            ],
            "note": "黄色通常表示安全门禁正在保护你的远端快照，不等于服务故障。",
        }
    if health == "red":
        return {
            "state": "red",
            "title": "同步链路异常",
            "summary": "当前不是审批问题，而是共享库、设备上报或后台服务可能异常。",
            "steps": [
                {
                    "title": "先检查状态",
                    "detail": "运行状态检查，看错误集中在共享库、缓存还是设备上报。",
                    "command": "scripts/operator-status.sh",
                    "kind": "diagnose",
                },
                {
                    "title": "再看服务日志",
                    "detail": "如果状态检查仍为 red，再查看 Gateway / sidecar 容器日志。",
                    "kind": "logs",
                },
            ],
            "note": "红色时先不要保存，先恢复状态可读性。",
        }
    return {
        "state": "unknown",
        "title": "状态未知",
        "summary": "面板还没有拿到足够信息判断下一步。",
        "steps": [
            {
                "title": "刷新状态",
                "detail": "先刷新页面；如果仍未知，再运行状态检查。",
                "command": "scripts/operator-status.sh",
                "kind": "verify",
            }
        ],
        "note": "未知状态下先不要保存或删除任何 skill。",
    }


def _operator_skill_ids(items: Sequence[dict]) -> list[str]:
    skill_ids: list[str] = []
    seen: set[str] = set()
    for item in items:
        skill_id = item.get("skill_id")
        if not skill_id:
            continue
        skill = str(skill_id)
        if skill not in seen:
            skill_ids.append(skill)
            seen.add(skill)
    return skill_ids


def _approved_push_batch_command(skill_ids: Sequence[str], *, yes: bool = False) -> str:
    args = ["scripts/openclaw-approved-push-batch.sh"]
    if yes:
        args.append("--yes")
    args.extend(str(skill_id) for skill_id in skill_ids)
    return " ".join(args)


def _is_openclaw_writer_policy_push(item: dict) -> bool:
    if item.get("peer_id") not in {"oc-vps", "openclaw"}:
        return False
    if item.get("category") != "writer_policy":
        return False
    status_action = item.get("status_action")
    if status_action in {"push", "push_new", "local_new"}:
        return True
    reason = str(item.get("reason") or "")
    return "push" in reason


def _is_openclaw_source_changed(item: dict) -> bool:
    if not _is_openclaw_writer_policy_push(item):
        return False
    status_action = item.get("status_action")
    if status_action not in {"push", "push_new", "local_new"}:
        return False
    local_hash = item.get("local_hash")
    if not local_hash:
        return False
    remote_hash = item.get("remote_hash")
    if status_action in {"push_new", "local_new"}:
        return remote_hash in {None, "", "null"}
    base_hash = item.get("base_hash")
    return bool(base_hash and remote_hash and base_hash == remote_hash and local_hash != remote_hash)


def _local_workspace_model(devices: list[dict], device_tools: list[dict], blocked_items: list[dict]) -> dict:
    mac = _find_device(devices, "mac")
    mac_tools = _find_device_tool_group(device_tools, "mac")
    tools = mac_tools.get("tools") if isinstance(mac_tools.get("tools"), list) else []
    mac_blocked = [item for item in blocked_items if item.get("peer_id") == "mac"]
    remote_blocked = [item for item in blocked_items if item.get("peer_id") != "mac"]
    reported = bool(mac_tools.get("reported"))
    return {
        "title": "本机 Skill 管理",
        "scope": "local",
        "device_id": "mac",
        "device_name": mac.get("name") or "Mac 本机",
        "health": mac.get("health") or "unknown",
        "reported": reported,
        "freshness": mac_tools.get("freshness") or mac.get("freshness") or _freshness_info(None),
        "tools": tools,
        "total_skills": sum(int(tool.get("skills") or 0) for tool in tools if isinstance(tool, dict)),
        "blocked": len(mac_blocked),
        "remote_blocked": len(remote_blocked),
        "operations": {
            "scan_local": True,
            "dry_run": True,
            "publish_to_central": len(mac_blocked) > 0,
            "operate_other_devices": False,
        },
        "primary_action": "本机助手在线后，可扫描本机 skill，并在保存前做安全检查。",
        "boundary": "这里默认只操作浏览器所在 Mac；其他设备只读展示，除非该设备自己的 Agent 暴露受控操作。",
        "remote_blocked_note": f"当前另有 {len(remote_blocked)} 个非本机确认项，放在设备地图里处理。",
    }


def _central_repository_model(status: dict, *, snapshot: Optional[dict], tools: list[dict], blocked_items: list[dict]) -> dict:
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    projection_total = sum(int((tool.get("projection") or {}).get("canonical_targeted") or 0) for tool in tools if isinstance(tool, dict))
    skills = snapshot.get("skills") if isinstance(snapshot.get("skills"), list) else []
    deprecated_total = sum(1 for skill in skills if isinstance(skill, dict) and _central_skill_state(skill) == "deprecated")
    return {
        "title": "共享库",
        "scope": "central",
        "role": "共享版本快照",
        "health": "green" if snapshot.get("snapshot_id") else "unknown",
        "snapshot_id": snapshot.get("snapshot_id"),
        "created_at": snapshot.get("created_at"),
        "total_skills": snapshot.get("total"),
        "deprecated_skills": deprecated_total,
        "protocol_version": snapshot.get("protocol_version"),
        "targeted_projection_total": projection_total,
        "blocked": len(blocked_items),
        "operations": {
            "read_snapshot": True,
            "accept_approved_push": True,
            "direct_edit": False,
            "operate_devices": False,
        },
        "boundary": "共享库保存各设备共同使用的版本；只有你明确确认后才会写入。",
    }


def _skill_management_metadata(skill: dict) -> dict:
    """Carry declared management metadata without guessing authorship or writing it."""
    keys = ("ownership", "provenance", "project", "projects", "project_id", "project_name", "project_path")
    metadata = skill.get("metadata") if isinstance(skill.get("metadata"), dict) else {}
    return {key: skill.get(key, metadata.get(key)) for key in keys if skill.get(key, metadata.get(key)) is not None}


def _central_snapshot_skill_items(snapshot_dir: Path, *, index: Optional[dict] = None) -> list[dict]:
    try:
        snapshot_index = index if isinstance(index, dict) else json.loads((snapshot_dir / "index.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = []
    for skill in snapshot_index.get("skills", []):
        if not isinstance(skill, dict):
            continue
        skill_id = str(skill.get("skill_id") or "").strip()
        if not skill_id:
            continue
        items.append(
            {
                "skill_id": skill_id,
                "name": skill.get("name"),
                "description": skill.get("description"),
                "scope": skill.get("scope") or "global",
                "content_hash": skill.get("content_hash"),
                "targets": skill.get("targets") or [],
                "state": _central_skill_state(skill),
                "lifecycle": skill.get("lifecycle") if isinstance(skill.get("lifecycle"), dict) else {},
                **_skill_management_metadata(skill),
            }
        )
    items.sort(key=lambda item: str(item.get("skill_id") or ""))
    return items


def _load_skill_ownership_catalog(path: Path) -> dict:
    """Read an optional private, version-bound display catalog; never edit Skills."""
    if not path.exists():
        return {"state": "missing", "entries": []}
    try:
        if path.stat().st_size > 2_000_000:
            raise ValueError("catalog too large")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("entries"), list):
            raise ValueError("unsupported catalog")
        entries = []
        for entry in data["entries"]:
            if not isinstance(entry, dict):
                raise ValueError("invalid entry")
            skill_id, digest = entry.get("skill_id"), entry.get("content_hash")
            owner, source = entry.get("ownership"), entry.get("source")
            if (not isinstance(skill_id, str) or not skill_id.strip()
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)
                    or owner not in {"self", "third-party"}
                    or not isinstance(source, str) or not source.strip()):
                raise ValueError("incomplete evidence")
            entries.append({
                "skill_id": skill_id, "content_hash": digest, "ownership": owner,
                "source": source[:120], "basis": str(entry.get("basis") or "已核对来源记录")[:500],
                "customized": entry.get("customized") is True,
            })
        modules = data.get("modules", [])
        if not isinstance(modules, list):
            raise ValueError("invalid module evidence")
        reviewed_modules = []
        for record in modules:
            if not isinstance(record, dict):
                raise ValueError("invalid module record")
            skill_id, digest = record.get("skill_id"), record.get("content_hash")
            key, label = record.get("module_key"), record.get("label")
            if (not isinstance(skill_id, str) or not skill_id.strip()
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)
                    or not isinstance(key, str) or not key.strip() or len(key) > 300
                    or any(ord(c) < 32 or ord(c) == 127 for c in key)
                    or not isinstance(label, str) or not label.strip() or len(label) > 120):
                raise ValueError("incomplete module evidence")
            reviewed_modules.append({
                "skill_id": skill_id, "content_hash": digest, "module_key": key,
                "label": label, "basis": str(record.get("basis") or "已核对模块关系")[:500],
            })
        return {"state": "loaded", "entries": entries, "modules": reviewed_modules}
    except (OSError, ValueError, TypeError):
        return {"state": "invalid", "entries": [], "message": "来源核验记录不可用，未据此分类"}


def _skill_inventory_model(device_tools: list[dict], *, central_skills: object, blocked_items: list[dict], ownership_catalog: Optional[dict] = None) -> dict:
    central_items = central_skills if isinstance(central_skills, list) else []
    by_skill: dict[str, dict] = {}
    central_ids = set()
    for skill in central_items:
        if not isinstance(skill, dict):
            continue
        skill_id = str(skill.get("skill_id") or "").strip()
        if not skill_id:
            continue
        central_ids.add(skill_id)
        entry = by_skill.setdefault(skill_id, _empty_skill_inventory_item(skill_id))
        entry["name"] = skill.get("name") or entry.get("name") or skill_id
        entry["description"] = skill.get("description") or entry.get("description")
        entry["scope"] = skill.get("scope") or entry.get("scope") or "global"
        entry["central"] = {
            "state": _central_skill_state(skill),
            "scope": skill.get("scope") or "global",
            "content_hash": skill.get("content_hash"),
            "targets": skill.get("targets") or [],
            "lifecycle": skill.get("lifecycle") if isinstance(skill.get("lifecycle"), dict) else {},
            **_skill_management_metadata(skill),
        }

    for group in device_tools:
        if not isinstance(group, dict):
            continue
        device_id = str(group.get("device_id") or "unknown")
        device_name = group.get("device_name") or device_id
        tools = group.get("tools") if isinstance(group.get("tools"), list) else []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            tool_id = str(tool.get("id") or "unknown")
            tool_name = tool.get("name") or tool_id
            for skill in tool.get("skill_items") or []:
                if not isinstance(skill, dict):
                    continue
                skill_id = str(skill.get("skill_id") or "").strip()
                if not skill_id:
                    continue
                entry = by_skill.setdefault(skill_id, _empty_skill_inventory_item(skill_id))
                entry["name"] = entry.get("name") or skill.get("name") or skill_id
                entry["description"] = entry.get("description") or skill.get("description")
                central = entry.get("central") if isinstance(entry.get("central"), dict) else {}
                central_state = central.get("state")
                central_scope = central.get("scope")
                if central_state in {"published", "deprecated"} and central_scope:
                    entry["scope"] = str(central_scope)
                else:
                    entry["scope"] = _merge_skill_scope(entry.get("scope"), skill.get("scope"))
                entry["installations"].append(
                    {
                        "device_id": device_id,
                        "device_name": device_name,
                        "tool_id": tool_id,
                        "tool_name": tool_name,
                        "state": "installed",
                        "path": skill.get("path"),
                        "content_hash": skill.get("content_hash"),
                        "publish_content_hash": skill.get("publish_content_hash"),
                        "storage": skill.get("storage"),
                        "release_version": skill.get("release_version"),
                        "risk_level": skill.get("risk_level"),
                        "is_symlink": skill.get("is_symlink", False),
                        "source_path": skill.get("source_path"),
                        "managed_by": reported_owner(skill, tool_name),
                        "publication_policy": declared_policy(skill),
                        "plugin": skill.get("plugin") or cached_plugin(skill.get("source_path")),
                        **_skill_management_metadata(skill),
                    }
                )
                if skill_id not in central_ids:
                    entry["central"]["state"] = "unpublished"

    blocked_by_skill: dict[str, list[dict]] = {}
    for item in blocked_items:
        if not isinstance(item, dict):
            continue
        skill_id = str(item.get("skill_id") or "").strip()
        if skill_id:
            blocked_by_skill.setdefault(skill_id, []).append(item)
    for skill_id, items in blocked_by_skill.items():
        entry = by_skill.setdefault(skill_id, _empty_skill_inventory_item(skill_id))
        entry["sync_state"] = _inventory_sync_state(items)
        entry["pending"] = len(items)

    evidence_by_skill: dict[str, list[dict]] = {}
    for evidence in (ownership_catalog or {}).get("entries", []):
        evidence_by_skill.setdefault(evidence["skill_id"], []).append(evidence)
    modules_by_skill: dict[str, list[dict]] = {}
    for evidence in (ownership_catalog or {}).get("modules", []):
        modules_by_skill.setdefault(evidence["skill_id"], []).append(evidence)
    items = []
    for entry in by_skill.values():
        module_evidence = modules_by_skill.get(entry["skill_id"], [])
        if module_evidence:
            hashes = {record.get("content_hash") for record in [entry["central"], *entry["installations"]]}
            entry["module_evidence"] = [dict(record) for record in module_evidence if record["content_hash"] in hashes]
        evidence = evidence_by_skill.get(entry["skill_id"], [])
        if evidence:
            hashes = {record.get("content_hash") for record in [entry["central"], *entry["installations"]]}
            entry["ownership_evidence"] = [dict(record) for record in evidence if record["content_hash"] in hashes]
        installs = entry.get("installations") if isinstance(entry.get("installations"), list) else []
        devices = sorted({str(item.get("device_id")) for item in installs if item.get("device_id")})
        tools = sorted({str(item.get("tool_id")) for item in installs if item.get("tool_id")})
        device_tools = sorted(
            {
                (str(item.get("device_id")), str(item.get("tool_id")))
                for item in installs
                if item.get("device_id") and item.get("tool_id")
            }
        )
        entry["installed_devices"] = devices
        entry["installed_tools"] = tools
        entry["installed_device_tools"] = [
            {
                "device_id": device_id,
                "tool_id": tool_id,
                "key": f"{device_id}/{tool_id}",
            }
            for device_id, tool_id in device_tools
        ]
        entry["tool_count"] = len(tools)
        entry["device_count"] = len(devices)
        entry["device_tool_count"] = len(device_tools)
        # Keep central truth separate from the current device's publication policy.
        entry["plugin_managed"] = bool(installs) and all(
            isinstance(i.get("plugin"), dict) and i["plugin"].get("kind") == "managed" for i in installs
        )
        entry["tool_managed"] = bool(installs) and all(i.get("managed_by") for i in installs)
        policies = {i["publication_policy"] for i in installs if not i.get("managed_by")
                    and not (isinstance(i.get("plugin"), dict) and i["plugin"].get("kind") == "managed")}
        entry["publication_policy"] = None
        if policies and None not in policies:
            if "personal" in policies:
                entry["publication_policy"] = "personal"
            elif entry["central"]["state"] == "unpublished":
                entry["publication_policy"] = "marketplace"
        entry["action"] = _inventory_action(entry)
        items.append(entry)
    items.sort(key=lambda item: (0 if item.get("pending") else 1, str(item.get("skill_id") or "")))
    return {
        "title": "Skill 清单",
        "ownership_catalog": {"state": (ownership_catalog or {}).get("state", "missing"),
                              "message": (ownership_catalog or {}).get("message", ""),
                              "matched_items": sum(bool(item.get("ownership_evidence")) for item in items),
                              "module_matched_items": sum(bool(item.get("module_evidence")) for item in items)},
        "scope": "current-client",
        "summary": "按 skill 查看共享库和各工具安装状态；首页只显示下一步，完整列表放在这里。",
        "total": len(items),
        "published": sum(1 for item in items if (item.get("central") or {}).get("state") == "published"),
        "unpublished": sum(1 for item in items if not item["plugin_managed"] and not item["tool_managed"] and not item["publication_policy"] and item["central"]["state"] == "unpublished"),
        "personal": sum(item["publication_policy"] == "personal" for item in items),
        "marketplace": sum(item["publication_policy"] == "marketplace" for item in items),
        "tool_managed": sum(item["tool_managed"] for item in items),
        "plugin_managed": sum(item["plugin_managed"] for item in items),
        "deprecated": sum(1 for item in items if (item.get("central") or {}).get("state") == "deprecated"),
        "project": sum(1 for item in items if item.get("scope") == "project"),
        "global": sum(1 for item in items if item.get("scope") == "global"),
        "pending": sum(1 for item in items if int(item.get("pending") or 0) > 0),
        "visible_limit": len(items),
        "items": items,
    }


def _central_skill_state(skill: dict) -> str:
    lifecycle = skill.get("lifecycle")
    if isinstance(lifecycle, dict) and lifecycle.get("state"):
        return str(lifecycle["state"])
    if skill.get("state"):
        return str(skill["state"])
    return "published"


def _empty_skill_inventory_item(skill_id: str) -> dict:
    return {
        "skill_id": skill_id,
        "name": skill_id,
        "description": None,
        "scope": "global",
        "central": {"state": "unpublished"},
        "sync_state": "ok",
        "pending": 0,
        "installations": [],
    }


def _merge_skill_scope(existing: object, incoming: object) -> str:
    if existing == "personal" or incoming == "personal":
        return "personal"
    if existing == "project" or incoming == "project":
        return "project"
    if existing == "device-private" or incoming == "device-private":
        return "device-private"
    return str(existing or incoming or "global")


def _inventory_sync_state(items: list[dict]) -> str:
    states = {str(item.get("operator_state") or item.get("category") or item.get("status_action") or "") for item in items}
    if "conflict" in states:
        return "conflict"
    if "delete_review" in states or "delete" in states:
        return "delete_review"
    if "source_changed" in states:
        return "source_changed"
    return "pending_publish"


def _inventory_action(entry: dict) -> str:
    if entry.get("publication_policy") == "personal":
        return "个人私有，仅在本机使用。"
    if entry.get("publication_policy") == "marketplace":
        return "市场安装，可按需纳入仓库。"
    if entry.get("tool_managed"):
        return "工具托管，请通过所属工具更新。"
    if entry.get("plugin_managed"):
        return "插件托管，请通过所属插件更新。"
    central_state = (entry.get("central") or {}).get("state")
    sync_state = entry.get("sync_state")
    if sync_state == "source_changed":
        return "改完后检查最新版本。"
    if sync_state == "conflict":
        return "先看只读差异报告。"
    if sync_state == "delete_review":
        return "先决定恢复还是废弃。"
    if sync_state == "pending_publish":
        return "检查通过后可保存共享库。"
    if central_state == "unpublished":
        return "可选择保存到共享库。"
    return "可选择安装到本机工具。"


def _device_map_model(devices: list[dict], planned_devices: list[dict], device_tools: list[dict], blocked_items: list[dict]) -> dict:
    device_tool_by_id = {str(group.get("device_id")): group for group in device_tools if isinstance(group, dict)}
    items = []
    for device in devices + planned_devices:
        device_id = str(device.get("id") or "")
        if not device_id:
            continue
        group = device_tool_by_id.get(device_id, {})
        blocked = [item for item in blocked_items if item.get("peer_id") == device_id or (device_id == "oc-vps" and item.get("peer_id") == "openclaw")]
        if device_id == "mac":
            capability = "本机可操作"
            operation_scope = "local"
        elif device_id == "gateway":
            capability = "只读聚合"
            operation_scope = "read_only"
        elif device_id in {"oc-vps", "openclaw"}:
            capability = "远端只读观察"
            operation_scope = "remote_read_only"
        elif device_id == "win":
            capability = "未接入"
            operation_scope = "planned"
        else:
            capability = "只读观察"
            operation_scope = "remote_read_only"
        items.append(
            {
                "id": device_id,
                "name": device.get("name") or device_id,
                "kind": device.get("kind"),
                "health": device.get("health"),
                "skills": device.get("skills"),
                "blocked": len(blocked) if blocked else device.get("blocked"),
                "policy": device.get("policy"),
                "freshness": group.get("freshness") or device.get("freshness") or _freshness_info(None),
                "reported": group.get("reported", False),
                "tool_count": len(group.get("tools") or []) if isinstance(group.get("tools"), list) else 0,
                "capability": capability,
                "operation_scope": operation_scope,
                "note": device.get("note"),
            }
        )
    return {
        "title": "设备地图",
        "scope": "devices",
        "items": items,
        "boundary": "设备地图用于观察其他设备真实状态；默认不跨设备执行写操作。",
    }


def _find_device_tool_group(device_tools: list[dict], device_id: str) -> dict:
    for group in device_tools:
        if group.get("device_id") == device_id:
            return group
    return {}


def _find_device(devices: list[dict], device_id: str) -> dict:
    for device in devices:
        if device.get("id") == device_id:
            return device
    return {}


def _headline_for_health(health: str) -> str:
    if health == "green":
        return "同步已完成"
    if health == "yellow":
        return "存在需要确认的同步项"
    if health == "red":
        return "同步链路异常"
    return "同步状态未知"


def _operator_device_line(device: dict) -> str:
    if not device:
        return "未读取到状态"
    skills = device.get("skills")
    blocked = device.get("blocked")
    policy = device.get("policy")
    health = device.get("health")
    freshness = device.get("freshness") if isinstance(device.get("freshness"), dict) else {}
    freshness_label = freshness.get("label") or "-"
    return f"{health}; skills={skills if skills is not None else '-'}; blocked={blocked if blocked is not None else '-'}; policy={policy or '-'}; freshness={freshness_label}"


def _blocked_items(status: dict, peers: Dict[str, dict]) -> list[dict]:
    items: list[dict] = []
    items.extend(_blocked_report_items("mac", "Mac 本机", status))
    for peer_id, peer_status in peers.items():
        peer_name = "oc-vps / OpenClaw" if peer_id in {"oc-vps", "openclaw"} else peer_id
        items.extend(_blocked_report_items(peer_id, peer_name, peer_status))
    return sorted(items, key=_blocked_item_sort_key)


def _blocked_item_sort_key(item: dict) -> tuple[int, str, str]:
    state = item.get("operator_state") or _blocked_item_operator_state(item)
    if state == "conflict":
        priority = 0
    elif state == "delete_review":
        priority = 1
    elif state == "source_changed":
        priority = 2
    elif state == "explicit_publish":
        priority = 3
    else:
        priority = 4
    return (
        priority,
        str(item.get("peer_id") or item.get("peer_name") or ""),
        str(item.get("skill_id") or ""),
    )


def _blocked_report_items(peer_id: str, peer_name: str, status: dict) -> list[dict]:
    report = status.get("blocked_report") if isinstance(status.get("blocked_report"), dict) else {}
    raw_items = report.get("items") if isinstance(report.get("items"), list) else []
    sync_plan = status.get("sync_plan") if isinstance(status.get("sync_plan"), dict) else {}
    plan_items = sync_plan.get("blocked_items") if isinstance(sync_plan.get("blocked_items"), list) else []
    expected_total = sync_plan.get("blocked")
    if plan_items and len(raw_items) != expected_total:
        raw_items = plan_items
    items = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        copied = dict(item)
        copied["peer_id"] = peer_id
        copied["peer_name"] = peer_name
        copied.setdefault("source", "live_sync_plan" if raw_items is plan_items else "blocked_report")
        copied["recommendation"] = _normalize_blocked_recommendation(str(copied.get("recommendation") or ""))
        copied.setdefault("operator_state", _blocked_item_operator_state(copied))
        copied.setdefault("status_description", _blocked_item_status_description(copied))
        copied.setdefault("operator_action", _blocked_item_operator_action(copied))
        command = _blocked_item_operator_command(copied)
        if command:
            copied.setdefault("operator_command", command)
        items.append(copied)
    return items


def _normalize_blocked_recommendation(recommendation: str) -> str:
    if not recommendation:
        return recommendation
    replacements = {
        "Review the local change. If it should publish upstream, run an explicit approved push path instead of changing the unattended OpenClaw policy.": "Review the local change. If it should be saved to the shared library, run an explicit approved-push path instead of changing the unattended OpenClaw policy.",
        "Review the local new skill before publishing it upstream with --allow-new.": "Review the local new skill before saving it to the shared library with --allow-new.",
    }
    return replacements.get(recommendation, recommendation)


def _blocked_item_operator_state(item: dict) -> str:
    if _is_openclaw_source_changed(item):
        return "source_changed"
    if item.get("category") == "conflict" or item.get("status_action") == "conflict":
        return "conflict"
    if item.get("status_action") in {"local_deleted", "remote_deleted"} or item.get("category") in {"delete", "delete_review"}:
        return "delete_review"
    if _is_openclaw_writer_policy_push(item):
        return "explicit_publish"
    return "review_required"


def _blocked_item_status_description(item: dict) -> str:
    if item.get("operator_state") == "source_changed" or _is_openclaw_source_changed(item):
        return "OpenClaw 当前版本又不同于共享库；这表示源端有新修改，不是上次保存失败。"
    if _is_openclaw_writer_policy_push(item):
        return "OpenClaw 本地版本需要你显式确认后才会写入共享库。"
    if item.get("category") == "conflict" or item.get("status_action") == "conflict":
        return "两端都改过，不能自动覆盖；先看只读差异报告。"
    if item.get("status_action") in {"local_deleted", "remote_deleted"} or item.get("category") in {"delete", "delete_review"}:
        return "这是删除/缺失决策，当前按钮不会静默删除共享库。"
    return "需要人工确认后再继续。"


def _blocked_item_operator_action(item: dict) -> str:
    peer_id = item.get("peer_id")
    peer_name = item.get("peer_name")
    skill_id = item.get("skill_id")
    status_action = item.get("status_action")
    category = item.get("category")
    if item.get("operator_state") == "source_changed" or _is_openclaw_source_changed(item):
        return f"OpenClaw 又产生了 {skill_id or 'unknown-skill'} 的新修改；改完后检查最新版本，再保存到共享库。"
    if category == "conflict":
        return _operator_issue_action(peer_id, peer_name, skill_id, status_action, category)
    if _is_openclaw_writer_policy_push(item):
        if peer_id in {"oc-vps", "openclaw"}:
            return f"先在 Mac 检查 OpenClaw 更新 {skill_id or 'unknown-skill'}，确认后再保存。"
        return _operator_issue_action(peer_id, peer_name, skill_id, status_action, category)
    if category == "delete":
        return f"先人工确认 {skill_id or 'unknown-skill'} 是否应删除；未确认前不要自动 apply。"
    return _operator_issue_action(peer_id, peer_name, skill_id, status_action, category)


def _blocked_item_operator_command(item: dict) -> Optional[str]:
    skill_id = item.get("skill_id")
    if not skill_id:
        return None
    if item.get("category") == "writer_policy" and item.get("status_action") in {"push", "push_new", "local_new"}:
        if item.get("peer_id") in {"oc-vps", "openclaw"}:
            return f"scripts/openclaw-approved-push-batch.sh {skill_id}"
        return f"skill-sync approved-push --skill-id {skill_id} --dry-run"
    if item.get("category") == "conflict":
        return "skill-sync conflict-package --skill-id " + str(skill_id)
    return None


def _device_tool_overview(devices: list[dict], peers: Dict[str, dict]) -> list[dict]:
    groups = []
    for device in devices:
        device_id = str(device.get("id") or "")
        if device_id == "gateway":
            continue
        peer = peers.get(device_id)
        if not peer and device_id == "oc-vps":
            peer = peers.get("openclaw")
        tools = peer.get("tools") if isinstance(peer, dict) and isinstance(peer.get("tools"), list) else None
        reported = tools is not None
        last_seen_at = _status_last_seen_at(peer) if isinstance(peer, dict) else device.get("last_seen_at")
        groups.append(
            {
                "device_id": device_id,
                "device_name": device.get("name") or device_id,
                "health": device.get("health"),
                "reported": reported,
                "peer_status_version": peer.get("peer_status_version") if isinstance(peer, dict) else None,
                "last_seen_at": last_seen_at,
                "freshness": _freshness_info(last_seen_at),
                "note": "设备 Agent 已上报工具实测状态" if reported else _missing_tool_status_note(device, peer),
                "tools": tools if reported else [_unknown_tool_status(device, peer)],
            }
        )
    return groups


def _missing_tool_status_note(device: dict, peer: Optional[dict]) -> str:
    if not peer:
        return "尚未读取到该设备的 peer status。"
    if device.get("health") in {"not_configured", "not_connected"}:
        return "设备尚未接入 sidecar Agent。"
    return "该设备的 peer status 仍是旧格式，尚未上报 tools[]。"


def _unknown_tool_status(device: dict, peer: Optional[dict]) -> dict:
    state = "unsupported" if device.get("health") in {"not_configured", "not_connected"} else "unknown"
    return {
        "id": "tool-status",
        "name": "工具实测",
        "roots": [],
        "path": "",
        "role": "设备实测",
        "installed": None,
        "state": state,
        "skills": None,
        "risk": {},
        "measured_at": _status_last_seen_at(peer) if isinstance(peer, dict) else None,
        "note": _missing_tool_status_note(device, peer),
    }


def serve_dashboard(host: str, port: int, config: DashboardConfig) -> None:
    status_provider = lambda: build_dashboard_status(config)
    preview_provider = lambda: build_hub_import_preview_response(config.hub_import_work_dir)
    project_skills_provider = lambda project_id, project_root, extra_dirs: (
        inspect_project_skills(
            project_id,
            project_root=Path(project_root) if project_root else None,
            canonical_root=config.local_root,
            extra_dirs=extra_dirs,
        )
        if (project_id or project_root)
        else build_projects_visibility(canonical_root=config.local_root)
    )
    handler = _handler_factory(status_provider, preview_provider, project_skills_provider=project_skills_provider)
    server = ThreadingHTTPServer((host, port), handler)
    print(f"skill-sync dashboard: http://{host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def serve_gateway(host: str, port: int, config: GatewayConfig) -> None:
    cache = RemoteSnapshotCache(config.remote, config.remote_prefix, config.cache_dir, config.refresh_interval_seconds)

    def status_provider() -> dict:
        try:
            remote_peers = _load_remote_peer_status(config.remote, config.remote_peer_status_paths or {})
            return build_gateway_status(cache, config.peer_status_files, remote_peers)
        except (RemoteError, OSError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "health": "red",
                "mode": "gateway",
                "error": str(exc),
                "dashboard": {
                    "health": "red",
                    "blocked": 0,
                    "operator": {
                        "headline": "同步链路异常",
                        "next_action": "先检查共享库连接、认证或 gateway 缓存目录。",
                        "sync_path": "共享库 -> Gateway",
                        "snapshot_id": None,
                        "devices": {},
                        "blocked_count": 0,
                    },
                    "blocked_items": [],
                    "devices": [],
                    "tools": [],
                    "device_tools": [],
                },
            }

    preview_provider = lambda: build_hub_import_preview_response(config.hub_import_work_dir)
    handler = _handler_factory(status_provider, preview_provider, cache.force_refresh)
    server = ThreadingHTTPServer((host, port), handler)
    print(f"skill-sync gateway: http://{host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _query_has_force_refresh(path: str) -> bool:
    query = path.split("?", 1)[1] if "?" in path else ""
    return any(part in {"refresh=1", "refresh=true", "force=1", "force=true"} for part in query.split("&"))


_GZIP_MIN_BYTES = 1024
_DASHBOARD_HTML_CACHE: Tuple[Optional[str], bytes, bytes] = (None, b"", b"")


def _accepts_gzip(header: Optional[str]) -> bool:
    if not header:
        return False
    for part in header.split(","):
        token = part.strip().lower()
        if not token:
            continue
        encoding, *params = [seg.strip() for seg in token.split(";")]
        if encoding not in {"gzip", "x-gzip"}:
            continue
        q = 1.0
        for param in params:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        if q > 0.0:
            return True
    return False


def _dashboard_html_payloads() -> Tuple[bytes, bytes]:
    global _DASHBOARD_HTML_CACHE
    cached_text, raw_bytes, gz_bytes = _DASHBOARD_HTML_CACHE
    if cached_text is DASHBOARD_HTML:
        return raw_bytes, gz_bytes
    raw_bytes = DASHBOARD_HTML.encode("utf-8")
    gz_bytes = gzip.compress(raw_bytes, compresslevel=6)
    _DASHBOARD_HTML_CACHE = (DASHBOARD_HTML, raw_bytes, gz_bytes)
    return raw_bytes, gz_bytes


def _handler_factory(
    status_provider: Callable[[], dict],
    hub_import_preview_provider: Optional[Callable[[], dict]] = None,
    force_refresh_provider: Optional[Callable[[], None]] = None,
    project_skills_provider: Optional[Callable[[Optional[str], Optional[str], Sequence[str]], dict]] = None,
):
    summary_cache = DashboardSummaryCache(
        status_provider,
        timeout_seconds=_float_env("SKILL_SYNC_SUMMARY_TIMEOUT_SECONDS", 2.0),
        stale_after_seconds=_float_env("SKILL_SYNC_SUMMARY_STALE_AFTER_SECONDS", 120.0),
    )

    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "SkillSyncDashboard/0"

        def do_GET(self) -> None:  # noqa: N802 - stdlib hook name
            parsed = urlparse(self.path)
            path = parsed.path
            if path in {"", "/"}:
                html_raw, html_gz = _dashboard_html_payloads()
                self._send(200, "text/html; charset=utf-8", html_raw, precompressed_gzip=html_gz)
                return
            if path == "/api/project-skills":
                try:
                    params = parse_qs(parsed.query)
                    project_id = (params.get("project_id") or [None])[0] or None
                    project_root = (params.get("project_root") or [None])[0] or None
                    extra_dirs = [d for d in params.get("extra_dir", []) if d]
                    if project_skills_provider is not None:
                        payload = project_skills_provider(project_id, project_root, extra_dirs)
                    elif project_id or project_root:
                        payload = inspect_project_skills(
                            project_id,
                            project_root=Path(project_root) if project_root else None,
                            extra_dirs=extra_dirs,
                        )
                    else:
                        payload = build_projects_visibility()
                    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
                    self._send(200, "application/json; charset=utf-8", body)
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                    self._send(400, "application/json; charset=utf-8", body)
                return
            if path == "/api/status":
                try:
                    if _query_has_force_refresh(self.path) and force_refresh_provider is not None:
                        force_refresh_provider()
                    payload = status_provider()
                    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
                    self._send(200, "application/json; charset=utf-8", body)
                except Exception as exc:  # pragma: no cover - defensive server boundary
                    body = json.dumps({"ok": False, "health": "red", "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                    self._send(500, "application/json; charset=utf-8", body)
                return
            if path == "/api/summary":
                force = _query_has_force_refresh(self.path)
                if force and force_refresh_provider is not None:
                    force_refresh_provider()
                status_code, payload = summary_cache.get_summary(force=force)
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self._send(status_code, "application/json; charset=utf-8", body)
                return
            if path == "/api/overview":
                force = _query_has_force_refresh(self.path)
                if force and force_refresh_provider is not None:
                    force_refresh_provider()
                status_code, payload = summary_cache.get_summary(force=force)
                body = json.dumps(build_dashboard_overview(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self._send(status_code, "application/json; charset=utf-8", body)
                return
            if path == "/healthz":
                payload = {
                    "ok": True,
                    "service": "skill-sync-dashboard",
                    "version": "0",
                    "time": datetime.now(timezone.utc).isoformat(),
                    "summary_cache": summary_cache.healthz(),
                }
                self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                return
            if path == "/favicon.ico":
                self._send(204, "image/x-icon", b"")
                return
            self._send(404, "text/plain; charset=utf-8", b"not found\n")

        def do_POST(self) -> None:  # noqa: N802 - stdlib hook name
            path = self.path.split("?", 1)[0]
            self._drain_request_body()
            if path == "/api/hub-import-preview":
                if hub_import_preview_provider is None:
                    self._send(404, "application/json; charset=utf-8", b'{"ok":false,"error":"hub import preview is unavailable"}\n')
                    return
                try:
                    payload = hub_import_preview_provider()
                    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
                    self._send(200, "application/json; charset=utf-8", body)
                except Exception as exc:  # pragma: no cover - defensive server boundary
                    body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                    self._send(500, "application/json; charset=utf-8", body)
                return
            self._send(404, "application/json; charset=utf-8", b'{"ok":false,"error":"not found"}\n')

        def do_HEAD(self) -> None:  # noqa: N802 - stdlib hook name
            path = self.path.split("?", 1)[0]
            if path in {"", "/"}:
                self._send(200, "text/html; charset=utf-8", b"")
                return
            if path in {"/api/status", "/api/summary", "/api/overview", "/api/project-skills"}:
                self._send(200, "application/json; charset=utf-8", b"")
                return
            if path == "/healthz":
                self._send(200, "application/json; charset=utf-8", b"")
                return
            if path == "/favicon.ico":
                self._send(204, "image/x-icon", b"")
                return
            self._send(404, "text/plain; charset=utf-8", b"")

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib hook signature
            return

        def _send(
            self,
            status: int,
            content_type: str,
            body: bytes,
            *,
            precompressed_gzip: Optional[bytes] = None,
        ) -> None:
            compressible = (
                len(body) >= _GZIP_MIN_BYTES
                and (content_type.startswith("text/") or content_type.startswith("application/json"))
            )
            encoded = body
            use_gzip = False
            if compressible and _accepts_gzip(self.headers.get("Accept-Encoding")):
                candidate = precompressed_gzip if precompressed_gzip is not None else gzip.compress(body, compresslevel=6)
                if len(candidate) < len(body):
                    encoded = candidate
                    use_gzip = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)

        def _drain_request_body(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                length = 0
            if length > 0:
                self.rfile.read(length)

    return DashboardHandler


DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Skill Sync Sidecar</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f7f9fc;
      --panel: #ffffff;
      --ink: #172033;
      --muted: #667085;
      --line: #dde4ee;
      --green: #147d50;
      --yellow: #9a6700;
      --red: #c63232;
      --blue: #2557a7;
      --soft: #eef2f7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--ink);
      font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    .portal-link {
      display: inline-block;
      margin: 10px 24px 0 max(24px, calc((100vw - 1120px) / 2 + 24px));
      font-size: 13px;
      color: var(--muted);
      text-decoration: none;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 14px max(24px, calc((100vw - 1120px) / 2 + 24px));
      border-bottom: 1px solid var(--line);
      background: #fff;
    }
    h1 {
      margin: 0;
      font-size: 18px;
      font-weight: 650;
      letter-spacing: 0;
    }
    .brand {
      display: grid;
      gap: 2px;
    }
    .brand-subtitle {
      color: var(--muted);
      font-size: 12px;
    }
    main {
      max-width: 1120px;
      margin: 0 auto;
      padding: 16px 24px 32px;
    }
    .toolbar {
      display: flex;
      align-items: center;
      gap: 12px;
      color: var(--muted);
      min-width: 0;
    }
    button {
      border: 1px solid var(--line);
      background: #fff;
      color: var(--ink);
      border-radius: 6px;
      padding: 7px 12px;
      font: inherit;
      font-weight: 650;
      cursor: pointer;
    }
    button:disabled {
      cursor: default;
      color: var(--muted);
      background: #f3f5f8;
    }
    button:hover { border-color: #aeb7c6; }
    .status-strip {
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 8px;
      margin: 8px 0 12px;
      align-items: stretch;
    }
    .status-chip {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 10px 12px;
      background: #fff;
      min-width: 0;
    }
    .focus-main {
      border-left: 0;
      padding: 9px 12px;
      background: #fbfcfe;
      display: grid;
      grid-template-columns: auto minmax(0, 1fr);
      gap: 10px;
      align-items: center;
    }
    .focus-title {
      display: flex;
      flex-wrap: wrap;
      align-items: baseline;
      gap: 6px;
      color: var(--ink);
      font-size: 14px;
      font-weight: 850;
      line-height: 1.15;
      margin-top: 0;
    }
    .focus-title strong {
      font-size: 18px;
      line-height: 1;
    }
    .focus-note {
      color: var(--muted);
      margin-top: 0;
      overflow-wrap: anywhere;
      font-size: 12px;
    }
    .focus-side {
      display: none;
      gap: 8px;
      align-content: center;
      background: #fbfcfe;
    }
    .focus-side button {
      width: 100%;
    }
    .focus-side-actions {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 7px;
    }
    .focus-side-note {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .focus-metrics {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 6px;
    }
    .focus-metric {
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 5px 7px;
      background: #fff;
      min-width: 0;
    }
    .status-chip-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      margin-bottom: 3px;
    }
    .status-chip-value {
      color: var(--ink);
      font-size: 18px;
      font-weight: 820;
      line-height: 1.15;
      overflow-wrap: anywhere;
    }
    .focus-metric .status-chip-value {
      font-size: 15px;
    }
    .operator-band {
      display: grid;
      grid-template-columns: minmax(320px, 1.35fr) minmax(240px, .65fr);
      gap: 12px;
      margin-bottom: 12px;
    }
    .scope-switchboard {
      display: grid;
      grid-template-columns: minmax(420px, 1.55fr) minmax(260px, .75fr);
      gap: 12px;
      margin-bottom: 12px;
      align-items: stretch;
    }
    .secondary-context {
      margin: 12px 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
    }
    .secondary-context > summary {
      cursor: pointer;
      list-style: none;
      padding: 13px 16px;
      font-weight: 720;
      color: var(--ink);
      background: #fafbfd;
    }
    .secondary-context > summary::-webkit-details-marker {
      display: none;
    }
    .secondary-context > summary::after {
      content: "展开";
      float: right;
      color: var(--muted);
      font-weight: 650;
      font-size: 12px;
    }
    .secondary-context[open] > summary {
      border-bottom: 1px solid var(--line);
    }
    .secondary-context[open] > summary::after {
      content: "收起";
    }
    .secondary-context-body {
      display: grid;
      gap: 12px;
      padding: 14px 16px 16px;
    }
    .secondary-context .scope-switchboard,
    .secondary-context .decision-console {
      margin-bottom: 0;
    }
    .scope-readonly-rail {
      display: grid;
      gap: 12px;
      min-width: 0;
    }
    .scope-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 14px 16px;
      min-width: 0;
    }
    .scope-card.local {
      border-left: 4px solid var(--blue);
      background: #fafdff;
      padding: 18px;
    }
    .scope-card.readonly {
      background: #fbfcfe;
    }
    .scope-card h2 {
      margin: 0;
      font-size: 16px;
      line-height: 1.25;
    }
    .scope-card-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 8px;
    }
    .scope-card-count {
      color: var(--ink);
      font-size: 18px;
      font-weight: 820;
      line-height: 1.2;
      margin-bottom: 4px;
    }
    .scope-card.local .scope-card-count {
      font-size: 24px;
      margin-bottom: 8px;
    }
    .scope-card-note {
      color: var(--muted);
      min-height: 38px;
      overflow-wrap: anywhere;
    }
    .scope-card-focus {
      color: var(--ink);
      font-weight: 720;
      line-height: 1.45;
      margin: 10px 0 2px;
    }
    .scope-card-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 12px;
    }
    .decision-console {
      display: grid;
      grid-template-columns: minmax(280px, .75fr) minmax(420px, 1.25fr);
      gap: 12px;
      margin-bottom: 12px;
    }
    .decision-status {
      border-left: 4px solid var(--muted);
      display: flex;
      flex-direction: column;
      justify-content: flex-start;
    }
    .decision-status.green { border-left-color: var(--green); background: #fbfffd; }
    .decision-status.yellow { border-left-color: #d8a300; background: #fff; }
    .decision-status.red { border-left-color: var(--red); background: #fffafa; }
    .decision-next {
      margin-bottom: 0;
    }
    .operator-title-row {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 8px;
    }
    .operator-title-row .operator-title {
      margin-bottom: 0;
    }
    .technical-summary {
      margin-top: 10px;
      border-top: 1px solid var(--line);
      padding-top: 8px;
    }
    .technical-summary > summary {
      cursor: pointer;
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
    }
    .decision-boundary {
      grid-column: 1 / -1;
      padding: 0;
      background: #fff;
    }
    .decision-boundary > summary {
      cursor: pointer;
      list-style: none;
      display: grid;
      grid-template-columns: 86px minmax(0, 1fr) auto;
      gap: 12px;
      align-items: center;
      padding: 10px 14px;
    }
    .decision-boundary > summary::-webkit-details-marker {
      display: none;
    }
    .decision-boundary > summary::after {
      content: "展开";
      justify-self: end;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      grid-column: 3;
    }
    .decision-boundary[open] > summary {
      border-bottom: 1px solid var(--line);
    }
    .decision-boundary[open] > summary::after {
      content: "收起";
    }
    .boundary-title {
      font-weight: 800;
      color: var(--ink);
    }
    .boundary-body {
      padding: 10px 14px 12px;
    }
    .section-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
      margin-bottom: 6px;
    }
    .operator-title {
      font-size: 24px;
      font-weight: 720;
      margin-bottom: 8px;
    }
    .operator-verdict {
      display: inline-flex;
      align-items: center;
      min-height: 24px;
      border-radius: 999px;
      padding: 2px 9px;
      margin-bottom: 8px;
      border: 1px solid var(--line);
      background: #fafbfc;
      color: var(--ink);
      font-size: 12px;
      font-weight: 750;
      letter-spacing: 0;
      max-width: 100%;
      overflow-wrap: anywhere;
    }
    .operator-verdict.green { border-color: #b8d8c8; color: var(--green); background: #f1faf5; }
    .operator-verdict.yellow { border-color: #e8d29c; color: var(--yellow); background: #fff8e6; }
    .operator-verdict.red { border-color: #efb8b8; color: var(--red); background: #fff1f1; }
    .operator-text {
      color: var(--muted);
      overflow-wrap: anywhere;
    }
    #operator-path {
      font-family: inherit;
      font-size: 13px;
      color: var(--ink);
    }
    #operator-snapshot {
      margin-top: 8px;
      color: var(--muted);
    }
    .operator-brief {
      display: none;
      gap: 6px;
      margin: 10px 0;
      color: var(--muted);
      font-size: 12px;
    }
    .brief-line {
      display: grid;
      grid-template-columns: 76px minmax(0, 1fr);
      gap: 10px;
    }
    .brief-label {
      color: var(--muted);
      font-weight: 650;
    }
    .brief-value {
      color: var(--ink);
      overflow-wrap: anywhere;
    }
    .device-lines {
      display: grid;
      gap: 8px;
    }
    .device-line {
      display: grid;
      grid-template-columns: 86px minmax(0, 1fr);
      gap: 10px;
    }
    .status-band {
      display: grid;
      grid-template-columns: minmax(220px, 1.2fr) repeat(4, minmax(120px, 1fr));
      gap: 12px;
      margin-bottom: 18px;
    }
    .panel, .metric {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px;
      min-width: 0;
    }
    .scope-list {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      margin-top: 10px;
    }
    .scope-line {
      display: grid;
      grid-template-columns: 44px minmax(0, 1fr);
      gap: 10px;
      align-items: start;
      color: var(--muted);
      font-size: 13px;
    }
    .scope-line strong {
      color: var(--ink);
      font-size: 12px;
    }
    .metric-label {
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 6px;
    }
    .metric-value {
      font-size: 22px;
      font-weight: 680;
      letter-spacing: 0;
      overflow-wrap: anywhere;
    }
    .health {
      display: flex;
      align-items: center;
      gap: 10px;
      min-height: 62px;
    }
    .dot {
      width: 14px;
      height: 14px;
      border-radius: 50%;
      background: var(--muted);
      flex: 0 0 auto;
    }
    .green .dot { background: var(--green); }
    .yellow .dot { background: var(--yellow); }
    .red .dot { background: var(--red); }
    .health-title {
      font-size: 24px;
      font-weight: 720;
      text-transform: capitalize;
    }
    .health-subtitle {
      color: var(--muted);
      overflow-wrap: anywhere;
    }
    .grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(320px, .8fr);
      gap: 16px;
    }
    .section-title {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
      margin: 18px 0 10px;
    }
    .section-title h2 { margin: 0; }
    .section-help {
      color: var(--muted);
      font-size: 12px;
    }
    .cards {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }
    .device-card, .tool-card {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px;
      min-width: 0;
    }
    .planned-card {
      border-style: dashed;
      background: #fbfcfe;
    }
    .device-tool-group {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px;
      margin-bottom: 12px;
      min-width: 0;
    }
    .device-tool-head {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      align-items: flex-start;
      margin-bottom: 12px;
    }
    .device-tool-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
    }
    .card-head {
      display: flex;
      justify-content: space-between;
      gap: 10px;
      align-items: flex-start;
      margin-bottom: 10px;
    }
    .card-name {
      font-size: 16px;
      font-weight: 700;
      overflow-wrap: anywhere;
    }
    .card-kind {
      color: var(--muted);
      font-size: 12px;
      margin-top: 2px;
    }
    .card-note {
      color: var(--muted);
      min-height: 38px;
      overflow-wrap: anywhere;
    }
    .card-stats {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      margin-top: 12px;
    }
    .mini-stat {
      border-top: 1px solid var(--line);
      padding-top: 8px;
    }
    .mini-label {
      color: var(--muted);
      font-size: 12px;
    }
    .mini-value {
      font-weight: 700;
      overflow-wrap: anywhere;
    }
    .mini-value.subtle {
      color: var(--muted);
      font-weight: 600;
      font-size: 12px;
    }
    .freshness {
      display: inline-flex;
      align-items: center;
      max-width: 100%;
      border-radius: 999px;
      padding: 2px 7px;
      border: 1px solid var(--line);
      font-size: 12px;
      font-weight: 700;
      color: var(--muted);
      background: #f6f8fb;
      overflow-wrap: anywhere;
    }
    .freshness.fresh {
      color: #247a4a;
      background: #e8f6ee;
      border-color: #bfe5cc;
    }
    .freshness.aging {
      color: #8a5b00;
      background: #fff7dd;
      border-color: #f1d58a;
    }
    .freshness.stale {
      color: #9b2c2c;
      background: #fdecec;
      border-color: #f5c2c2;
    }
    h2 {
      font-size: 14px;
      margin: 0 0 10px;
      letter-spacing: 0;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      table-layout: fixed;
    }
    th, td {
      padding: 9px 8px;
      border-top: 1px solid var(--line);
      text-align: left;
      vertical-align: top;
      overflow-wrap: anywhere;
    }
    th {
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
    }
    .empty {
      color: var(--muted);
      padding: 12px 0 2px;
    }
    .stack {
      display: grid;
      gap: 16px;
    }
    .kv {
      display: grid;
      grid-template-columns: 132px minmax(0, 1fr);
      gap: 8px 12px;
      padding-top: 4px;
    }
    .plan-strip {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 8px;
      margin: 8px 0 12px;
    }
    .plan-cell {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 8px;
      min-width: 0;
    }
    .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 8px;
    }
    .panel-head h2 { margin: 0; }
    .key { color: var(--muted); }
    .value { overflow-wrap: anywhere; }
    .action-cell {
      display: grid;
      gap: 4px;
      min-width: 180px;
    }
    .action-primary {
      color: var(--ink);
      overflow-wrap: anywhere;
    }
    .action-command {
      color: var(--muted);
      overflow-wrap: anywhere;
    }
    .review-queue {
      margin: 12px 0;
      border-left: 4px solid #d8a300;
    }
    .review-queue > summary.review-queue-head-summary {
      cursor: pointer;
      list-style: none;
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 12px;
      align-items: start;
    }
    .review-queue > summary.review-queue-head-summary::-webkit-details-marker {
      display: none;
    }
    .review-queue > summary.review-queue-head-summary::after {
      content: "处理入口";
      color: var(--muted);
      font-size: 12px;
      font-weight: 780;
      margin-top: 4px;
      white-space: nowrap;
    }
    .review-queue[open] > summary.review-queue-head-summary::after {
      content: "收起";
    }
    .review-queue > summary.review-queue-head-summary .panel-head {
      margin-bottom: 4px;
    }
    .review-queue-summary {
      color: var(--muted);
      margin-bottom: 10px;
      overflow-wrap: anywhere;
    }
    .review-item.focused {
      border-color: #4aa3ff;
      box-shadow: 0 0 0 3px rgba(74, 163, 255, 0.18);
    }
    .review-recommendation {
      display: grid;
      gap: 8px;
      border: 1px solid #c8d7ef;
      border-radius: 8px;
      background: #f7fbff;
      padding: 10px 12px;
      margin: 10px 0;
    }
    .review-recommendation-title {
      color: var(--ink);
      font-weight: 850;
      font-size: 13px;
    }
    .review-recommendation-summary {
      color: var(--ink);
      font-weight: 720;
      overflow-wrap: anywhere;
    }
    .review-recommendation-steps {
      display: grid;
      gap: 6px;
      margin: 0;
      padding: 0;
      list-style: none;
    }
    .review-recommendation-step {
      display: grid;
      grid-template-columns: 24px minmax(0, 1fr);
      gap: 8px;
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .review-recommendation-index {
      width: 22px;
      height: 22px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: #1f4f8a;
      background: #e8f1ff;
      font-weight: 850;
      font-size: 11px;
    }
    .review-recommendation-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .review-recommendation-actions button {
      min-height: 42px;
      min-width: 148px;
      max-width: 100%;
      white-space: normal;
      overflow-wrap: anywhere;
    }
    .review-recommendation-note {
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .review-recommendation-detail {
      color: var(--muted);
      font-size: 12px;
    }
    .review-recommendation-detail summary {
      cursor: pointer;
      color: var(--ink);
      font-weight: 750;
    }
    .review-detail-drawer {
      margin-top: 8px;
      color: var(--muted);
      font-size: 13px;
      border-top: 1px solid var(--line);
      padding-top: 8px;
    }
    .review-detail-drawer summary {
      cursor: pointer;
      color: var(--ink);
      font-weight: 800;
    }
    .review-list {
      display: grid;
      gap: 6px;
      margin-top: 8px;
    }
    .review-group {
      display: grid;
      gap: 6px;
      min-width: 0;
    }
    .review-group.deferrable {
      border: 1px solid #c8d7ef;
      border-radius: 8px;
      background: #f8fbff;
      padding: 8px;
    }
    .review-group.risky {
      border: 1px solid #efcaca;
      border-radius: 8px;
      background: #fff8f8;
      padding: 8px;
    }
    .review-group-title {
      color: var(--ink);
      font-weight: 850;
      font-size: 13px;
      margin-top: 4px;
      overflow-wrap: anywhere;
    }
    .review-group-note {
      color: var(--muted);
      font-size: 12px;
      margin-top: -2px;
      overflow-wrap: anywhere;
    }
    .review-progress {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      margin: 10px 0;
    }
    .review-stage {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 8px 10px;
      min-width: 0;
    }
    .review-stage-title {
      color: var(--ink);
      font-size: 12px;
      font-weight: 800;
      margin-bottom: 2px;
      overflow-wrap: anywhere;
    }
    .review-stage-note {
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .review-feedback {
      display: grid;
      gap: 3px;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 9px 10px;
      margin: 8px 0;
      background: #fff;
      color: var(--muted);
      overflow-wrap: anywhere;
    }
    .review-feedback[hidden] {
      display: none;
    }
    .review-feedback strong {
      color: var(--ink);
    }
    .review-feedback.green {
      border-color: #b8d8c8;
      background: #f6fbf8;
    }
    .review-feedback.yellow {
      border-color: #e8d29c;
      background: #fffaf0;
    }
    .review-feedback.red {
      border-color: #efb8b8;
      background: #fff5f5;
    }
    .review-item {
      display: grid;
      grid-template-columns: minmax(180px, .9fr) minmax(0, 1fr) minmax(104px, auto);
      gap: 8px;
      align-items: start;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 8px 10px;
      background: #fbfcfe;
      min-width: 0;
    }
    .review-item.deferrable {
      background: #fbfdff;
      border-color: #c8d7ef;
    }
    .review-item.risky {
      background: #fffafa;
      border-color: #efcaca;
    }
    .review-skill {
      font-weight: 800;
      overflow-wrap: anywhere;
    }
    .review-source {
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .review-meta {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 6px;
    }
    .review-meta-item {
      border: 1px solid var(--line);
      border-radius: 999px;
      color: var(--muted);
      background: #fff;
      font-size: 11px;
      font-weight: 720;
      line-height: 1.2;
      padding: 3px 7px;
      max-width: 100%;
      overflow-wrap: anywhere;
    }
    .review-action {
      color: var(--ink);
      font-weight: 720;
      overflow-wrap: anywhere;
    }
    .review-next-step {
      color: var(--muted);
      font-size: 12px;
      margin-top: 4px;
      overflow-wrap: anywhere;
    }
    .review-decision {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      color: var(--ink);
      font-size: 12px;
      line-height: 1.45;
      margin-top: 7px;
      padding: 7px 8px;
      overflow-wrap: anywhere;
    }
    .review-decision strong {
      display: block;
      margin-bottom: 2px;
    }
    .review-result {
      margin-top: 6px;
    }
    .review-deferred-note {
      border: 1px solid #c8d7ef;
      border-radius: 8px;
      background: #f7fbff;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.4;
      margin-top: 7px;
      padding: 7px 8px;
      overflow-wrap: anywhere;
    }
    .review-deferred-note strong {
      color: var(--ink);
      display: block;
      margin-bottom: 2px;
    }
    .review-controls {
      display: grid;
      justify-items: end;
      gap: 8px;
      min-width: 0;
    }
    .review-controls button {
      width: 100%;
      white-space: nowrap;
    }
    .review-command {
      margin-top: 6px;
    }
    .review-command summary {
      cursor: pointer;
      color: var(--blue);
      font-size: 12px;
      font-weight: 700;
    }
    .action-guide {
      margin-bottom: 12px;
    }
    .action-guide.green { border-color: #b8d8c8; background: #fbfffd; }
    .action-guide.yellow { border-color: #e8d29c; background: #fff; }
    .action-guide.red { border-color: #efb8b8; background: #fffafa; }
    .guide-summary {
      color: var(--ink);
      font-weight: 700;
      font-size: 16px;
      margin-bottom: 8px;
      overflow-wrap: anywhere;
    }
    .guide-note {
      color: var(--muted);
      margin-top: 10px;
      overflow-wrap: anywhere;
    }
    .guide-skills {
      color: var(--muted);
      margin: 8px 0 12px;
      overflow-wrap: anywhere;
    }
    .skill-chip-row {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }
    .skill-chip {
      display: inline-flex;
      align-items: center;
      max-width: 100%;
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 2px 8px;
      background: #f7f9fc;
      color: var(--ink);
      font-size: 12px;
      font-weight: 700;
      overflow-wrap: anywhere;
    }
    .skill-more {
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
    }
    .guide-steps {
      list-style: none;
      padding: 0;
      margin: 12px 0 0;
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }
    .guide-details {
      margin-top: 10px;
      border-top: 1px solid var(--line);
      padding-top: 8px;
    }
    .guide-details > summary {
      cursor: pointer;
      color: var(--blue);
      font-size: 12px;
      font-weight: 750;
    }
    .guide-step {
      display: grid;
      grid-template-columns: 24px minmax(0, 1fr);
      gap: 10px;
      padding: 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfe;
    }
    .step-index {
      width: 24px;
      height: 24px;
      border-radius: 50%;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      background: #eef2f7;
      color: var(--ink);
      font-weight: 800;
      font-size: 12px;
    }
    .step-title {
      font-weight: 760;
      margin-bottom: 3px;
      overflow-wrap: anywhere;
    }
    .step-detail {
      color: var(--muted);
      overflow-wrap: anywhere;
    }
    .command-detail {
      margin-top: 8px;
    }
    .command-detail summary {
      cursor: pointer;
      color: var(--blue);
      font-size: 12px;
      font-weight: 700;
    }
    .command-row {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 8px;
      align-items: stretch;
      margin-top: 8px;
    }
    .guide-command {
      margin: 0;
      padding: 9px 10px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #f7f9fc;
      color: var(--ink);
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }
    .copy-button {
      min-width: 58px;
      white-space: nowrap;
    }
    .executor-panel {
      margin-top: 14px;
      padding-top: 12px;
      border-top: 1px solid var(--line);
      display: grid;
      gap: 10px;
    }
    .executor-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .executor-status {
      color: var(--muted);
      overflow-wrap: anywhere;
    }
    .executor-output {
      display: none;
      margin: 0;
      padding: 10px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #f7f9fc;
      color: var(--ink);
      max-height: 340px;
      overflow: auto;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }
    .support-drawer {
      margin: 10px 0 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
    }
    .support-drawer > summary {
      cursor: pointer;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 14px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 780;
      background: #fbfcfe;
    }
    .support-drawer > summary::-webkit-details-marker {
      display: none;
    }
    .support-drawer > summary::after {
      content: "打开";
      color: var(--muted);
      font-size: 12px;
      font-weight: 760;
      flex: 0 0 auto;
    }
    .support-drawer[open] > summary {
      border-bottom: 1px solid var(--line);
    }
    .support-drawer[open] > summary::after {
      content: "收起";
    }
    .support-drawer-title {
      display: grid;
      gap: 2px;
      min-width: 0;
    }
    .support-drawer-title strong {
      color: var(--ink);
      font-size: 14px;
      font-weight: 850;
    }
    .support-drawer-title span {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .support-drawer-body {
      display: grid;
      gap: 10px;
      padding: 10px;
      background: #f8fafc;
    }
    .dashboard-tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin: 12px 0;
      border-bottom: 1px solid var(--line);
      padding-bottom: 8px;
    }
    .dashboard-tab-button {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      color: var(--muted);
      font-weight: 780;
      min-height: 38px;
      padding: 8px 11px;
    }
    .dashboard-tab-button.active {
      background: var(--ink);
      border-color: var(--ink);
      color: #fff;
    }
    .dashboard-tab-button:focus-visible {
      outline: 2px solid var(--blue);
      outline-offset: 2px;
    }
    .tab-hidden {
      display: none !important;
    }
    .simple-workbench {
      margin: 12px 0;
      padding: 0;
      overflow: hidden;
      background: #fff;
    }
    .simple-workbench-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
      padding: 18px;
      background: #f8fafc;
    }
    .simple-workbench-head-copy {
      display: grid;
      gap: 3px;
      min-width: 0;
    }
    .simple-workbench-eyebrow {
      color: var(--muted);
      font-size: 12px;
      font-weight: 780;
    }
    .simple-workbench-head h2 {
      margin: 0;
      color: var(--ink);
      font-size: 20px;
      line-height: 1.2;
    }
    .simple-workbench-head p {
      margin: 0;
      color: var(--muted);
      font-size: 13px;
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .simple-workbench-primary-action {
      flex: 0 0 auto;
      min-height: 38px;
    }
    .simple-workbench-body {
      display: grid;
    }
    .simple-workbench-section {
      display: grid;
      grid-template-columns: minmax(150px, .7fr) minmax(0, 2fr) auto;
      align-items: center;
      gap: 18px;
      padding: 16px 18px;
      border-top: 1px solid var(--line);
    }
    .simple-workbench-section-copy {
      display: grid;
      gap: 3px;
      min-width: 0;
    }
    .simple-workbench-section-copy strong {
      color: var(--ink);
      font-size: 15px;
      font-weight: 840;
    }
    .simple-workbench-section-copy span {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .simple-workbench-summary {
      color: var(--ink);
      font-size: 14px;
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .simple-workbench-actions {
      display: flex;
      flex-wrap: wrap;
      justify-content: flex-end;
      gap: 8px;
    }
    .simple-workbench-actions button {
      min-height: 34px;
      white-space: nowrap;
    }
    .simple-workbench-actions .primary {
      background: var(--ink);
      border-color: var(--ink);
      color: #fff;
    }
    .simple-workbench-tool-list,
    .simple-workbench-device-list {
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
    }
    .simple-workbench-tool,
    .simple-workbench-device {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      min-height: 32px;
      padding: 6px 9px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      color: var(--ink);
      font-size: 13px;
      font-weight: 740;
    }
    .simple-workbench-tool:hover,
    .simple-workbench-device:hover {
      border-color: var(--blue);
      color: var(--blue);
    }
    .simple-workbench-tool em,
    .simple-workbench-device em {
      color: var(--muted);
      font-size: 12px;
      font-style: normal;
      font-weight: 650;
    }
    .simple-workbench-device .pill {
      padding: 2px 5px;
      font-size: 11px;
    }
    .support-drawer.tab-mode {
      border: 0;
      background: transparent;
      margin: 0;
      overflow: visible;
    }
    .support-drawer.tab-mode > summary {
      display: none;
    }
    .support-drawer.tab-mode > .support-drawer-body {
      padding: 0;
      background: transparent;
    }
    .easy-workspace {
      margin: 0;
      padding: 0;
      overflow: hidden;
      background: #fff;
    }
    .easy-workspace-head {
      cursor: pointer;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 16px 18px;
      background: #fbfcff;
    }
    .easy-workspace-head::-webkit-details-marker {
      display: none;
    }
    .easy-workspace-head::after {
      content: "展开";
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
      margin-left: 4px;
      flex: 0 0 auto;
    }
    .easy-workspace[open] .easy-workspace-head {
      border-bottom: 1px solid var(--line);
    }
    .easy-workspace[open] .easy-workspace-head::after {
      content: "收起";
    }
    .easy-workspace-title {
      display: grid;
      gap: 3px;
      min-width: 0;
    }
    .easy-workspace-title strong {
      color: var(--ink);
      font-size: 18px;
      font-weight: 880;
    }
    .easy-workspace-title span {
      color: var(--muted);
      font-size: 13px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .easy-workspace-grid {
      display: grid;
      grid-template-columns: minmax(320px, 1.05fr) minmax(280px, .95fr);
      gap: 0;
    }
    .easy-card {
      padding: 16px 18px;
      display: grid;
      gap: 12px;
      min-width: 0;
    }
    .easy-card + .easy-card {
      border-left: 1px solid var(--line);
    }
    .easy-card-label {
      color: var(--blue);
      font-size: 12px;
      font-weight: 860;
    }
    .easy-card h2 {
      margin: 0;
      color: var(--ink);
      font-size: 17px;
      line-height: 1.25;
    }
    .easy-card p {
      margin: 0;
      color: var(--muted);
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .easy-action-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .easy-action-row.pending {
      display: none;
    }
    .easy-action-row.pending.ready {
      display: flex;
    }
    .easy-action-row button.primary {
      background: var(--ink);
      color: #fff;
      border-color: var(--ink);
    }
    .easy-steps {
      display: grid;
      gap: 8px;
      margin: 0;
      padding: 0;
      list-style: none;
    }
    .easy-steps li {
      display: grid;
      grid-template-columns: 28px minmax(0, 1fr);
      gap: 8px;
      align-items: start;
      color: var(--muted);
      font-size: 13px;
      line-height: 1.4;
    }
    .easy-steps strong {
      width: 24px;
      height: 24px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      background: #e8f1ff;
      color: #1f4f8a;
      font-size: 12px;
      font-weight: 880;
    }
    .workbench-grid {
      display: grid;
      grid-template-columns: minmax(340px, 1.2fr) minmax(280px, .9fr) minmax(260px, .9fr);
      gap: 12px;
      margin: 12px 0 0;
    }
    .simple-action-panel {
      margin: 10px 0 8px;
      display: grid;
      gap: 14px;
      border-left: 0;
      background: #fbfdff;
      padding: 20px;
    }
    .simple-action-panel.green {
      border-left-color: var(--green);
      background: #f8fffb;
    }
    .simple-action-panel.green .simple-action-hero {
      grid-template-columns: minmax(0, 1fr) minmax(220px, auto);
    }
    .simple-action-panel.yellow {
      background: #fffdf7;
      border-color: #e8d29c;
    }
    .simple-action-panel.deferrable {
      background: #fbfdff;
      border-color: #c8d7ef;
    }
    .simple-action-panel.version-difference {
      background: #f8fbff;
      border-color: #b8cef0;
    }
    .simple-action-panel.red {
      border-left-color: var(--red);
      background: #fff8f8;
    }
    .simple-action-hero {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(240px, auto);
      gap: 20px;
      align-items: center;
    }
    .simple-action-plain {
      display: grid;
      gap: 8px;
    }
    .review-targets {
      display: grid;
      gap: 8px;
      padding: 11px 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
    }
    .review-targets-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 860;
    }
    .review-target-list {
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      min-width: 0;
    }
    .review-target-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      max-width: 100%;
      min-height: 28px;
      padding: 5px 9px;
      border: 1px solid #bfdbfe;
      border-radius: 999px;
      background: #eff6ff;
      color: #1e3a8a;
      font-size: 13px;
      font-weight: 820;
      overflow-wrap: anywhere;
    }
    .review-target-chip-state {
      padding: 0 6px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.75);
      font-size: 11px;
      font-weight: 860;
      white-space: nowrap;
    }
    .review-target-chip.sync-conflict,
    .review-target-chip.sync-delete { border-color: #efb8b8; background: #fff1f1; color: var(--red); }
    .review-target-chip.sync-changed { border-color: #f3c89b; background: #fff4e8; color: #9a4a00; }
    .review-target-chip.sync-ready { border-color: #b8d8c8; background: #f1faf5; color: var(--green); }
    .review-target-chip.sync-deferred { border-color: var(--line); background: var(--soft); color: var(--muted); }
    .simple-action-eyebrow {
      color: var(--muted);
      font-size: 12px;
      font-weight: 820;
      text-transform: none;
    }
    .simple-action-title {
      color: var(--ink);
      font-size: 26px;
      font-weight: 880;
      line-height: 1.2;
      overflow-wrap: anywhere;
    }
    .simple-action-summary {
      color: var(--muted);
      font-size: 15px;
      line-height: 1.5;
      max-width: 900px;
      overflow-wrap: anywhere;
    }
    .simple-action-facts {
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      margin-top: 2px;
    }
    .simple-action-fact {
      min-width: 88px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 6px 8px;
    }
    .simple-action-fact strong {
      display: block;
      color: var(--ink);
      font-size: 16px;
      line-height: 1.15;
    }
    .simple-action-fact span {
      display: block;
      color: var(--muted);
      font-size: 11px;
      line-height: 1.25;
      margin-top: 2px;
    }
    .simple-action-grid {
      display: grid;
      grid-template-columns: minmax(0, 1.1fr) minmax(260px, .9fr);
      gap: 12px;
      align-items: start;
    }
    .simple-action-steps {
      display: grid;
      gap: 8px;
      margin: 0;
      padding: 0;
      list-style: none;
    }
    .simple-action-step {
      display: grid;
      grid-template-columns: 26px minmax(0, 1fr);
      gap: 8px;
      color: var(--muted);
      overflow-wrap: anywhere;
    }
    .simple-action-index {
      width: 24px;
      height: 24px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      background: #e8f1ff;
      color: #1f4f8a;
      font-size: 12px;
      font-weight: 860;
    }
    .simple-action-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 10px;
    }
    .simple-action-actions.single-primary {
      justify-content: flex-end;
      margin-top: 0;
    }
    .simple-action-actions.single-primary button {
      min-width: 220px;
      min-height: 48px;
      font-size: 15px;
      white-space: normal;
      text-align: center;
    }
    .simple-action-secondary {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      justify-self: end;
      max-width: min(520px, 100%);
    }
    .simple-action-secondary > summary {
      cursor: pointer;
      list-style: none;
      color: var(--ink);
      font-weight: 800;
      text-align: right;
    }
    .simple-action-secondary > summary::-webkit-details-marker {
      display: none;
    }
    .simple-action-secondary > summary::after {
      content: " +";
      color: var(--muted);
      font-weight: 700;
    }
    .simple-action-secondary[open] > summary::after {
      content: " -";
    }
    .simple-action-secondary-body {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      justify-content: flex-end;
      margin-top: 8px;
    }
    .simple-action-secondary-body button {
      min-height: 34px;
      font-size: 12px;
      padding: 6px 9px;
    }
    .simple-action-actions.single-primary button span {
      display: block;
      font-size: 12px;
      font-weight: 600;
      opacity: .78;
      line-height: 1.35;
      margin-top: 2px;
    }
    .simple-action-disabled-note {
      color: var(--muted);
      font-size: 13px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .simple-action-disabled-note.ready {
      color: #166534;
      font-weight: 760;
    }
    .simple-action-disabled-note.warn {
      color: #8a5a00;
      font-weight: 760;
    }
    .simple-choice-grid {
      display: grid;
      gap: 8px;
      min-width: min(360px, 100%);
    }
    .simple-choice-grid button {
      width: 100%;
      min-width: 0;
      min-height: 54px;
      text-align: left;
      white-space: normal;
    }
    .simple-choice-grid button.primary {
      background: var(--ink);
      color: #fff;
      border-color: var(--ink);
    }
    .simple-choice-grid button span {
      display: block;
      font-size: 12px;
      font-weight: 600;
      opacity: .78;
      line-height: 1.35;
      margin-top: 2px;
    }
    .simple-choice-grid.single-choice {
      min-width: min(340px, 100%);
    }
    .simple-choice-grid.single-choice button {
      text-align: center;
    }
    .simple-action-actions .primary {
      background: var(--ink);
      color: #fff;
      border-color: var(--ink);
    }
    .simple-action-note {
      color: var(--muted);
      font-size: 12px;
      margin-top: 8px;
      overflow-wrap: anywhere;
    }
    .simple-action-feedback {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 10px 12px;
      background: #fff;
      color: var(--muted);
      display: grid;
      gap: 2px;
      font-size: 13px;
    }
    .simple-action-feedback[hidden] {
      display: none;
    }
    .simple-action-feedback strong {
      color: var(--ink);
      font-size: 14px;
    }
    .simple-action-feedback.green {
      border-color: #a8dec2;
      background: #f4fff8;
    }
    .simple-action-feedback.yellow {
      border-color: #efd59a;
      background: #fffaf0;
    }
    .simple-action-feedback.red {
      border-color: #efb1b1;
      background: #fff7f7;
    }
    .simple-action-done-line {
      border-top: 1px solid var(--line);
      padding-top: 10px;
      color: var(--muted);
      font-size: 13px;
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .simple-action-done-line strong {
      color: var(--ink);
      font-weight: 820;
    }
    .simple-task-list {
      display: grid;
      gap: 8px;
    }
    .simple-task-card {
      display: grid;
      gap: 8px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 10px;
      min-width: 0;
    }
    .simple-task-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .simple-task-title {
      color: var(--ink);
      font-weight: 840;
      overflow-wrap: anywhere;
    }
    .simple-task-detail {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .simple-task-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }
    .simple-task-actions .primary {
      background: var(--ink);
      color: #fff;
      border-color: var(--ink);
    }
    .conflict-resolution {
      display: grid;
      gap: 14px;
      border: 1px solid #e8d29c;
      border-radius: 8px;
      background: #fffdf7;
      padding: 18px;
      margin-top: 10px;
    }
    .conflict-resolution-title {
      color: var(--ink);
      font-size: 20px;
      font-weight: 860;
      overflow-wrap: anywhere;
    }
    .conflict-resolution-summary {
      color: var(--muted);
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .conflict-next-action {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(220px, auto);
      gap: 14px;
      align-items: center;
      border: 1px solid #b8cef0;
      border-radius: 8px;
      background: #f8fbff;
      padding: 14px;
    }
    .conflict-next-title {
      color: var(--ink);
      font-size: 18px;
      font-weight: 860;
      overflow-wrap: anywhere;
    }
    .conflict-next-copy {
      color: var(--muted);
      line-height: 1.45;
      margin-top: 4px;
      overflow-wrap: anywhere;
    }
    .conflict-next-action button.primary {
      background: var(--ink);
      color: #fff;
      border-color: var(--ink);
      min-height: 44px;
      width: 100%;
    }
    .conflict-alternatives {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
    }
    .conflict-alternatives > summary {
      cursor: pointer;
      list-style: none;
      padding: 11px 13px;
      color: var(--blue);
      font-weight: 820;
    }
    .conflict-alternatives > summary::-webkit-details-marker {
      display: none;
    }
    .conflict-alternatives > summary::after {
      content: "展开";
      float: right;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
    }
    .conflict-alternatives[open] > summary {
      border-bottom: 1px solid var(--line);
    }
    .conflict-alternatives[open] > summary::after {
      content: "收起";
    }
    .conflict-choice-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 10px;
      padding: 10px;
    }
    .conflict-choice {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 12px;
      min-width: 0;
      display: grid;
      gap: 6px;
    }
    .conflict-choice strong {
      color: var(--ink);
      font-size: 13px;
      overflow-wrap: anywhere;
    }
    .conflict-choice span {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.4;
      overflow-wrap: anywhere;
    }
    .conflict-choice button {
      margin-top: 2px;
      min-height: 38px;
    }
    .conflict-version-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 10px;
    }
    .conflict-version-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 12px;
      min-width: 0;
      display: grid;
      gap: 7px;
    }
    .conflict-version-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 820;
    }
    .conflict-version-title {
      color: var(--ink);
      font-weight: 860;
      overflow-wrap: anywhere;
    }
    .conflict-version-desc,
    .conflict-version-files {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.4;
      overflow-wrap: anywhere;
    }
    .conflict-version-files {
      border-top: 1px solid var(--line);
      padding-top: 7px;
    }
    .conflict-diagnostic {
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .conflict-diagnostic summary {
      cursor: pointer;
      color: var(--blue);
      font-weight: 760;
    }
    .simple-action-item {
      display: flex;
      justify-content: space-between;
      gap: 8px;
      border-top: 1px solid var(--line);
      padding-top: 7px;
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .advanced-workspace {
      margin: 12px 0;
    }
    .quick-status-details {
      margin: 10px 0 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
    }
    .quick-status-details > summary {
      cursor: pointer;
      list-style: none;
      padding: 10px 12px;
      color: var(--muted);
      font-weight: 760;
      font-size: 13px;
    }
    .quick-status-details > summary::-webkit-details-marker {
      display: none;
    }
    .quick-status-details > summary::after {
      content: "展开";
      margin-left: 8px;
      color: var(--muted);
      font-weight: 700;
      font-size: 12px;
    }
    .quick-status-details[open] > summary {
      border-bottom: 1px solid var(--line);
    }
    .quick-status-details[open] > summary::after {
      content: "收起";
    }
    .quick-status-details .status-strip {
      margin: 0;
      padding: 10px;
    }
    .advanced-workspace > summary {
      cursor: pointer;
      color: var(--blue);
      font-weight: 840;
      padding: 10px 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      list-style: none;
    }
    .advanced-workspace > summary::-webkit-details-marker {
      display: none;
    }
    .advanced-workspace > summary::after {
      content: "展开";
      margin-left: 8px;
      color: var(--muted);
      font-weight: 700;
    }
    .advanced-workspace[open] > summary::after {
      content: "收起";
    }
    .plain-detail-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 10px;
      margin: 12px 0;
    }
    .plain-detail-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 12px;
      min-width: 0;
      display: grid;
      gap: 6px;
    }
    .plain-detail-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .plain-detail-title {
      color: var(--ink);
      font-weight: 850;
      overflow-wrap: anywhere;
    }
    .plain-detail-line {
      color: var(--muted);
      font-size: 13px;
      line-height: 1.4;
      overflow-wrap: anywhere;
    }
    .plain-detail-action {
      color: var(--ink);
      font-size: 13px;
      font-weight: 720;
      overflow-wrap: anywhere;
    }
    .technical-workspace {
      margin: 12px 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
    }
    .technical-workspace > summary {
      cursor: pointer;
      list-style: none;
      padding: 11px 14px;
      color: var(--blue);
      font-weight: 820;
      background: #fbfcfe;
    }
    .technical-workspace > summary::-webkit-details-marker {
      display: none;
    }
    .technical-workspace > summary::after {
      content: "展开";
      margin-left: 8px;
      color: var(--muted);
      font-weight: 700;
    }
    .technical-workspace[open] > summary {
      border-bottom: 1px solid var(--line);
    }
    .technical-workspace[open] > summary::after {
      content: "收起";
    }
    .workspace-overview {
      margin: 12px 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
    }
    .workspace-overview-head {
      padding: 14px 16px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      border-bottom: 1px solid var(--line);
      background: #f8fafc;
    }
    .overview-title {
      display: grid;
      gap: 2px;
      min-width: 0;
    }
    .overview-title strong {
      font-size: 16px;
      font-weight: 820;
    }
    .overview-subtitle {
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
      overflow-wrap: anywhere;
    }
    .local-workspace-panel {
      border-left: 4px solid var(--blue);
      background: #fafdff;
    }
    .workspace-eyebrow {
      color: var(--blue);
      font-size: 12px;
      font-weight: 800;
      margin-bottom: 4px;
    }
    .workbench-full {
      grid-column: auto;
    }
    .workspace-title {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 8px;
    }
    .workspace-title h2 {
      margin: 0;
      font-size: 15px;
    }
    .workspace-subtitle {
      color: var(--muted);
      margin-bottom: 10px;
      overflow-wrap: anywhere;
    }
    .workspace-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin: 8px 0 10px;
    }
    .workspace-actions button.primary {
      background: var(--ink);
      color: #fff;
      border-color: var(--ink);
    }
    .local-action-note {
      color: var(--muted);
      font-size: 12px;
      margin: -4px 0 10px;
      overflow-wrap: anywhere;
    }
    .workspace-flow {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      margin: 10px 0;
    }
    .workspace-step {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 8px 9px;
      min-width: 0;
    }
    .workspace-step strong {
      display: block;
      font-size: 13px;
      margin-bottom: 2px;
    }
    .workspace-step span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .workspace-secondary {
      margin-top: 10px;
      border-top: 1px solid var(--line);
      padding-top: 9px;
    }
    .workspace-secondary > summary {
      cursor: pointer;
      color: var(--blue);
      font-size: 12px;
      font-weight: 760;
      list-style: none;
    }
    .workspace-secondary > summary::-webkit-details-marker {
      display: none;
    }
    .workspace-secondary > summary::after {
      content: "展开";
      margin-left: 6px;
      color: var(--muted);
      font-weight: 650;
    }
    .workspace-secondary[open] > summary::after {
      content: "收起";
    }
    .workspace-tool-summary {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 6px;
      margin: 10px 0;
    }
    .workspace-tool-summary-item {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 7px 8px;
      min-width: 0;
    }
    .workspace-tool-summary-value {
      color: var(--ink);
      font-size: 16px;
      font-weight: 820;
      line-height: 1.1;
      overflow-wrap: anywhere;
    }
    .workspace-tool-summary-label {
      color: var(--muted);
      font-size: 11px;
      margin-top: 2px;
      overflow-wrap: anywhere;
    }
    .local-client-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin: 8px 0 10px;
    }
    .local-client-actions button,
    .workspace-tool-manage {
      min-height: 34px;
      font-size: 12px;
    }
    .workspace-metrics {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      margin: 12px 0;
    }
    .workspace-metric {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 9px 10px;
      background: #fff;
      min-width: 0;
    }
    .workspace-metric-value {
      font-size: 20px;
      font-weight: 800;
      line-height: 1.1;
      overflow-wrap: anywhere;
    }
    .workspace-metric-label {
      color: var(--muted);
      font-size: 12px;
      margin-top: 3px;
    }
    .workspace-tools {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 6px;
      margin-top: 10px;
    }
    .workspace-tool-details {
      margin-top: 8px;
      border-top: 1px solid var(--line);
      padding-top: 8px;
    }
    .workspace-tool-details > summary {
      cursor: pointer;
      color: var(--blue);
      font-size: 12px;
      font-weight: 760;
      list-style: none;
    }
    .workspace-tool-details > summary::-webkit-details-marker {
      display: none;
    }
    .workspace-tool-details > summary::after {
      content: "展开";
      margin-left: 6px;
      color: var(--muted);
      font-weight: 650;
    }
    .workspace-tool-details[open] > summary::after {
      content: "收起";
    }
    .workspace-tool {
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 6px 8px;
      min-width: 0;
      background: #fff;
    }
    .workspace-tool-row {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto auto auto auto;
      gap: 8px;
      align-items: center;
    }
    .workspace-tool-name {
      font-weight: 700;
      overflow-wrap: anywhere;
    }
    .workspace-tool-count {
      font-weight: 800;
    }
    .skill-inventory-panel {
      margin: 12px 0;
    }
    .skill-inventory-head {
      cursor: pointer;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      list-style: none;
    }
    .skill-inventory-head::-webkit-details-marker {
      display: none;
    }
    .skill-inventory-head > span:first-child {
      display: grid;
      gap: 3px;
      min-width: 0;
    }
    #skill-inventory-summary {
      color: var(--muted);
      font-size: 13px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .skill-inventory-simple {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin: 12px 0 8px;
    }
    .skill-inventory-client {
      display: grid;
      grid-template-columns: minmax(0, 1.15fr) repeat(3, minmax(0, 1fr));
      gap: 8px;
      align-items: stretch;
      border: 1px solid #c8dcf4;
      border-radius: 8px;
      background: #f7fbff;
      padding: 10px;
      margin: 8px 0 10px;
    }
    .skill-inventory-client-main,
    .skill-inventory-client-rule {
      min-width: 0;
      border-radius: 6px;
      background: #fff;
      border: 1px solid var(--line);
      padding: 8px 10px;
    }
    .skill-inventory-client-main strong,
    .skill-inventory-client-rule strong {
      display: block;
      color: var(--ink);
      font-size: 13px;
      font-weight: 850;
      line-height: 1.3;
    }
    .skill-inventory-client-main span,
    .skill-inventory-client-rule span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      margin-top: 2px;
      overflow-wrap: anywhere;
    }
    .skill-inventory-metric {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 8px 10px;
      min-width: 0;
    }
    .skill-inventory-metric strong {
      display: block;
      font-size: 18px;
      line-height: 1.1;
      overflow-wrap: anywhere;
    }
    .skill-inventory-metric span,
    .skill-inventory-note,
    .skill-inventory-project-note {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
    }
    .skill-inventory-project-note {
      margin: 6px 0 8px;
    }
    .skill-inventory-guide {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 10px;
      align-items: center;
      border: 1px solid #b8cef0;
      background: #f7fbff;
      border-radius: 8px;
      padding: 10px 12px;
    }
    .skill-inventory-guide strong {
      display: block;
      color: var(--ink);
      font-size: 13px;
      font-weight: 860;
      line-height: 1.3;
    }
    .skill-inventory-guide span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      margin-top: 2px;
      overflow-wrap: anywhere;
    }
    .skill-inventory-guide button {
      min-width: 112px;
      height: 34px;
      border-radius: 6px;
    }
    .skill-inventory-project-note summary {
      cursor: pointer;
      color: var(--ink);
      font-weight: 700;
    }
    .skill-inventory-project-note p {
      margin: 6px 0 0;
      max-width: 920px;
    }
    .skill-inventory-filter-panel {
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      margin-top: 10px;
    }
    .skill-inventory-filter-panel > summary {
      cursor: pointer;
      list-style: none;
      padding: 10px 12px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 760;
    }
    .skill-inventory-filter-panel > summary::-webkit-details-marker {
      display: none;
    }
    .skill-inventory-filter-panel > summary::after {
      content: "+";
      float: right;
      color: var(--muted);
    }
    .skill-inventory-filter-panel[open] > summary::after {
      content: "-";
    }
    .skill-inventory-filters {
      display: grid;
      grid-template-columns: minmax(220px, 1.4fr) repeat(4, minmax(120px, .75fr)) auto;
      gap: 8px;
      margin: 0;
      padding: 0 12px 12px;
      align-items: center;
    }
    .skill-inventory-filters input,
    .skill-inventory-filters select {
      width: 100%;
      min-width: 0;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      color: var(--ink);
      padding: 7px 9px;
      font: inherit;
      font-size: 13px;
    }
    .skill-inventory-result-note {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .skill-inventory-active-view {
      border: 1px solid #d6e3f7;
      background: #fbfdff;
      border-radius: 8px;
      padding: 9px 10px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .skill-inventory-active-view strong {
      display: block;
      color: var(--ink);
      font-size: 13px;
      font-weight: 840;
      margin-bottom: 2px;
    }
    .skill-inventory-bulk-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      margin: 8px 0;
      padding: 8px 10px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
    }
    .skill-inventory-bulk-actions[hidden] {
      display: none;
    }
    .skill-inventory-bulk-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 760;
    }
    .skill-inventory-bulk-actions button {
      min-height: 34px;
      font-size: 12px;
    }
    .skill-inventory-list-panel {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfe;
      margin-top: 10px;
      padding: 0;
    }
    .skill-inventory-list-panel > summary {
      cursor: pointer;
      list-style: none;
      padding: 10px 12px;
      color: var(--ink);
      font-weight: 800;
    }
    .skill-inventory-list-panel > summary::-webkit-details-marker {
      display: none;
    }
    .skill-inventory-list-panel > summary::after {
      content: "展开";
      float: right;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
    }
    .skill-inventory-list-panel[open] > summary {
      border-bottom: 1px solid var(--line);
    }
    .skill-inventory-list-panel[open] > summary::after {
      content: "收起";
    }
    .skill-inventory-list-body {
      padding: 0 12px 12px;
    }
    .skill-inventory-tool-overview,
    .skill-inventory-device-tool-overview {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 8px;
      margin: 10px 0;
    }
    .skill-inventory-tool-overview button,
    .skill-inventory-device-tool-overview button {
      display: grid;
      gap: 3px;
      justify-items: start;
      text-align: left;
      padding: 9px 10px;
      background: #fff;
    }
    .skill-inventory-tool-overview strong,
    .skill-inventory-device-tool-overview strong {
      color: var(--ink);
      font-size: 15px;
      line-height: 1.15;
    }
    .skill-inventory-tool-overview span,
    .skill-inventory-device-tool-overview span {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.25;
    }
    .skill-inventory-tool-overview em,
    .skill-inventory-device-tool-overview em {
      color: var(--blue);
      font-size: 11px;
      font-style: normal;
      font-weight: 760;
      line-height: 1.2;
    }
    .skill-inventory-workbench {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin: 10px 0;
    }
    .skill-inventory-workbench button {
      display: grid;
      gap: 3px;
      justify-items: start;
      text-align: left;
      padding: 9px 10px;
      background: #fff;
    }
    .skill-inventory-workbench button.primary {
      background: var(--ink);
      color: #fff;
      border-color: var(--ink);
    }
    .skill-inventory-workbench strong {
      font-size: 17px;
      line-height: 1.1;
    }
    .skill-inventory-workbench span {
      font-size: 12px;
      line-height: 1.25;
      color: var(--muted);
    }
    .skill-inventory-workbench button.primary span {
      color: #dbe7f5;
    }
    .skill-inventory-triage {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin: 10px 0;
    }
    .skill-inventory-triage button {
      display: grid;
      gap: 2px;
      justify-items: start;
      text-align: left;
      padding: 8px 10px;
    }
    .skill-inventory-triage strong {
      color: var(--ink);
      font-size: 16px;
      line-height: 1.1;
    }
    .skill-inventory-triage span {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.25;
    }
    .skill-inventory-list {
      display: grid;
      gap: 7px;
      margin-top: 10px;
    }
    .skill-group {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fafbfc;
      overflow: hidden;
    }
    .skill-group > summary {
      list-style: none;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 9px 12px;
      font-weight: 600;
      user-select: none;
    }
    .skill-group > summary::-webkit-details-marker { display: none; }
    .skill-group > summary::before {
      content: "▸";
      color: var(--muted, #888);
      font-size: 11px;
      transition: transform 0.15s ease;
    }
    .skill-group[open] > summary::before { transform: rotate(90deg); }
    .skill-group-name { flex: 1; min-width: 0; }
    .skill-group-count {
      font-size: 12px;
      font-weight: 600;
      color: var(--muted, #666);
      background: #eef1f4;
      border-radius: 999px;
      padding: 1px 9px;
    }
    .skill-group-body {
      display: grid;
      gap: 7px;
      padding: 0 8px 10px 8px;
    }
    .skill-short-desc {
      margin-left: 8px;
      font-size: 12px;
      font-weight: 500;
      color: var(--muted, #667);
    }
    .skill-source-badges {
      display: inline-flex;
      flex-wrap: wrap;
      gap: 4px;
      margin-left: 8px;
      vertical-align: middle;
    }
    .skill-source-badge {
      display: inline-block;
      font-size: 11px;
      font-weight: 600;
      line-height: 1.25;
      padding: 1px 7px;
      border-radius: 999px;
      border: 1px solid var(--line);
      background: #f1f5f9;
      color: #475569;
      white-space: nowrap;
    }
    .skill-source-badge.tool-cc-switch { border-color: #cdd9f0; background: #eef3fb; color: #33507d; }
    .skill-source-badge.tool-skillshub { border-color: #d6d0ef; background: #f2effb; color: #574a86; }
    .skill-source-badge.tool-codex { border-color: #c7e4d4; background: #eefaf2; color: #2f7a52; }
    .skill-source-badge.tool-cursor { border-color: #cfe0ef; background: #eef6fb; color: #2f6389; }
    .skill-source-badge.tool-claude-code { border-color: #f0d9c4; background: #fdf3ea; color: #96552a; }
    .skill-source-badge.tool-qoder { border-color: #d8d2c0; background: #f7f4ea; color: #6f6636; }
    .skill-source-badge.tool-doubao { border-color: #c7dff5; background: #eff7ff; color: #2c65a0; }
    .skill-source-badge.tool-workbuddy { border-color: #c7e4df; background: #eefaf7; color: #287765; }
    .skill-source-badge.tool-deepseek-harness { border-color: #bfdbe1; background: #eef9fb; color: #276977; }
    .skill-source-badge.tool-openclaw { border-color: #e2cbd6; background: #fbeef4; color: #8a3d63; }
    .skill-inventory-row {
      display: grid;
      gap: 8px;
      align-items: start;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 9px 10px;
      min-width: 0;
    }
    .skill-inventory-row-select {
      display: flex;
      align-items: center;
      gap: 8px;
      color: var(--muted);
      font-size: 12px;
      font-weight: 760;
      min-height: 28px;
    }
    .skill-inventory-row-select input {
      width: 18px;
      height: 18px;
      accent-color: var(--blue);
    }
    .skill-inventory-row-main {
      display: grid;
      gap: 8px;
      align-items: start;
      grid-template-columns: minmax(170px, 1.2fr) minmax(150px, 0.8fr);
      min-width: 0;
    }
    .skill-inventory-row-main .skill-inventory-tool-summary {
      margin-top: 5px;
    }
    .skill-inventory-row-actions {
      display: grid;
      gap: 6px;
      justify-items: start;
      min-width: 0;
    }
    .skill-inventory-row-actions .inventory-publish-button {
      width: 100%;
      min-height: 38px;
    }
    .skill-inventory-row-actions .inventory-review-button {
      width: 100%;
      min-height: 34px;
    }
    .skill-inventory-name {
      color: var(--ink);
      font-weight: 820;
      overflow-wrap: anywhere;
    }
    .skill-inventory-meta,
    .skill-inventory-tool-summary,
    .skill-inventory-action {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .skill-inventory-tool-summary {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
      margin-top: 5px;
    }
    .skill-inventory-tool-summary span {
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 2px 6px;
      background: #f8fafc;
      color: var(--muted);
      font-size: 11px;
      line-height: 1.25;
      max-width: 100%;
      overflow-wrap: anywhere;
    }
    .skill-inventory-tool-summary span.ready {
      border-color: #b7e4cc;
      color: #047857;
      background: #f0fdf4;
    }
    .skill-inventory-action-row {
      display: grid;
      gap: 6px;
      justify-items: start;
      min-width: 0;
    }
    .skill-inventory-action {
      display: grid;
      gap: 2px;
    }
    .skill-inventory-action strong {
      color: var(--ink);
      font-size: 12px;
      line-height: 1.2;
    }
    .skill-inventory-action span {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .skill-inventory-row-feedback {
      grid-column: 1 / -1;
      display: grid;
      gap: 2px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #f8fafc;
      padding: 6px 8px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      min-width: 0;
    }
    .skill-inventory-row-feedback strong {
      color: var(--ink);
      font-size: 12px;
      line-height: 1.2;
    }
    .skill-inventory-row-feedback.green {
      border-color: #b7e4cc;
      background: #f0fdf4;
      color: #047857;
    }
    .skill-inventory-row-feedback.yellow {
      border-color: #f1d58a;
      background: #fff8e6;
      color: #8a5b00;
    }
    .skill-inventory-row-feedback.red {
      border-color: #f5c2c2;
      background: #fff1f1;
      color: var(--red);
    }
    .tool-setup-guide { margin: 12px 0 20px; color: var(--muted); }
    .tool-setup-guide summary { cursor: pointer; color: var(--blue); font-weight: 650; }
    .tool-setup-guide dl { margin: 12px 0 0; display: grid; gap: 12px; }
    .tool-setup-guide dl > div { display: grid; grid-template-columns: 90px minmax(0, 1fr); gap: 12px; }
    .tool-setup-guide dt { color: var(--ink); font-weight: 650; }
    .tool-setup-guide dd { margin: 0; line-height: 1.6; }
    .skill-tool-matrix {
      grid-column: 1 / -1;
      display: grid;
      grid-template-columns: 78px minmax(0, 1fr);
      gap: 8px;
      align-items: center;
      border-top: 1px solid var(--line);
      padding-top: 8px;
    }
    .skill-tool-matrix-title {
      color: var(--muted);
      font-size: 12px;
      font-weight: 760;
    }
    .skill-tool-checks {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .skill-tool-check {
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 4px 8px;
      color: var(--muted);
      font-size: 12px;
      background: var(--soft);
      white-space: nowrap;
    }
    .skill-tool-toggle-label {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 4px 8px;
      color: var(--muted);
      font-size: 12px;
      background: var(--soft);
      white-space: nowrap;
    }
    .skill-tool-toggle-label.installed {
      border-color: #b8d8c8;
      background: #ecfdf5;
      color: #047857;
    }
    .skill-tool-toggle-label.recent-installed {
      border-color: #7dd3fc;
      background: #eff6ff;
      color: #075985;
      box-shadow: 0 0 0 2px rgba(14, 165, 233, .14);
    }
    .skill-tool-toggle-label.recent-removed {
      border-color: #e8d29c;
      background: #fffbeb;
      color: #a16207;
      box-shadow: 0 0 0 2px rgba(217, 119, 6, .12);
    }
    .skill-tool-toggle-label em {
      font-style: normal;
      font-size: 11px;
      line-height: 1;
      font-weight: 760;
    }
    .skill-tool-toggle-label.disabled {
      opacity: .68;
    }
    .skill-tool-toggle {
      width: 14px;
      height: 14px;
      margin: 0;
      accent-color: var(--green);
    }
    .skill-tool-check.installed {
      border-color: #b8d8c8;
      background: #ecfdf5;
      color: #047857;
      font-weight: 760;
    }
    .skill-tool-check.pending {
      border-color: #e8d29c;
      background: #fffbeb;
      color: #a16207;
      font-weight: 760;
    }
    .inventory-publish-button,
    .central-deprecate-button,
    .central-reactivate-button,
    .tool-install-button,
    .tool-uninstall-button,
    .inventory-local-install-button,
    .codex-install-button {
      padding: 5px 9px;
      font-size: 12px;
    }
    .skill-inventory-local-install {
      display: grid;
      gap: 6px;
      border: 1px dashed var(--line);
      border-radius: 8px;
      background: #fbfdff;
      padding: 8px;
      min-width: 0;
    }
    .skill-inventory-local-install-hint {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .skill-inventory-local-install-buttons {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .local-skill-manager {
      border-top: 1px solid var(--line);
      border-bottom: 1px solid var(--line);
      padding: 10px 0;
      margin: 10px 0;
      display: grid;
      gap: 8px;
    }
    .local-skill-manager-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .local-skill-manager-title {
      font-size: 13px;
      font-weight: 820;
    }
    .local-skill-guide {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      margin: 2px 0 4px;
    }
    .local-skill-step {
      display: grid;
      grid-template-columns: 24px minmax(0, 1fr);
      gap: 7px;
      align-items: start;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 8px;
      min-width: 0;
    }
    .local-skill-step strong {
      width: 22px;
      height: 22px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      background: #e8f1ff;
      color: #1f4f8a;
      font-size: 11px;
      font-weight: 860;
    }
    .local-skill-step span {
      display: block;
      color: var(--ink);
      font-size: 12px;
      font-weight: 760;
      line-height: 1.25;
      overflow-wrap: anywhere;
    }
    .local-skill-step em {
      display: block;
      color: var(--muted);
      font-size: 11px;
      font-style: normal;
      line-height: 1.3;
      margin-top: 2px;
      overflow-wrap: anywhere;
    }
    .local-skill-step.active {
      border-color: #b8cef0;
      background: #f7fbff;
    }
    .local-skill-step.done {
      border-color: #b8d8c8;
      background: #ecfdf5;
    }
    .local-skill-step.done strong {
      background: #d1fae5;
      color: #047857;
    }
    .local-skill-input-row {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 8px;
      align-items: center;
    }
    .local-skill-input-row input {
      min-width: 0;
      height: 34px;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 0 9px;
      font: inherit;
      font-size: 12px;
      background: #fff;
    }
    .local-skill-result {
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .local-skill-next {
      color: var(--ink);
      background: #f7fbff;
      border-left: 3px solid #2557a7;
      border-radius: 6px;
      padding: 7px 9px;
      font-size: 12px;
      font-weight: 760;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .local-skill-next[hidden] {
      display: none;
    }
    .local-skill-detail {
      color: var(--muted);
      font-size: 12px;
      border-top: 1px solid var(--line);
      padding-top: 6px;
    }
    .local-skill-detail[hidden] {
      display: none;
    }
    .local-skill-detail summary {
      cursor: pointer;
      color: var(--ink);
      font-weight: 780;
    }
    .local-skill-detail-body {
      display: grid;
      gap: 3px;
      margin-top: 6px;
      overflow-wrap: anywhere;
    }
    .local-skill-followup {
      display: none;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      align-items: center;
    }
    .local-skill-followup.ready {
      display: grid;
    }
    .local-skill-followup button {
      width: 100%;
    }
    .local-skill-tools {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 6px;
    }
    .local-skill-tool {
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 6px 8px;
      background: #fff;
      min-width: 0;
    }
    .local-skill-tool strong,
    .local-skill-tool span {
      display: block;
      overflow-wrap: anywhere;
    }
    .local-skill-tool span {
      color: var(--muted);
      font-size: 11px;
      margin-top: 2px;
    }
    .device-map-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 6px;
    }
    .device-map-item {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 8px;
      background: #fff;
      min-width: 0;
    }
    .device-map-item .card-head {
      margin-bottom: 6px;
    }
    .device-map-item .card-name {
      font-size: 14px;
    }
    .device-map-item .card-kind {
      display: none;
    }
    .device-map-meta {
      display: grid;
      gap: 2px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
    }
    .readonly-kicker {
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      margin-bottom: 8px;
    }
    .boundary-note {
      color: var(--muted);
      border-top: 1px solid var(--line);
      padding-top: 9px;
      margin-top: 10px;
      overflow-wrap: anywhere;
    }
    .advanced-diagnostics {
      margin-top: 16px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
    }
    .advanced-diagnostics > summary {
      cursor: pointer;
      list-style: none;
      padding: 13px 16px;
      font-weight: 720;
      color: var(--ink);
      background: #fafbfd;
      border-bottom: 1px solid transparent;
    }
    .advanced-diagnostics[open] > summary {
      border-bottom-color: var(--line);
    }
    .advanced-diagnostics > summary::-webkit-details-marker {
      display: none;
    }
    .advanced-diagnostics > summary::after {
      content: "展开";
      float: right;
      color: var(--muted);
      font-weight: 650;
      font-size: 12px;
    }
    .advanced-diagnostics[open] > summary::after {
      content: "收起";
    }
    .advanced-body {
      padding: 16px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      min-height: 22px;
      border-radius: 999px;
      padding: 2px 8px;
      border: 1px solid var(--line);
      background: #fafbfc;
      color: var(--ink);
      font-size: 12px;
      max-width: 100%;
      overflow-wrap: anywhere;
    }
    .pill.green { border-color: #b8d8c8; color: var(--green); background: #f1faf5; }
    .pill.yellow { border-color: #e8d29c; color: var(--yellow); background: #fff8e6; }
    .pill.red { border-color: #efb8b8; color: var(--red); background: #fff1f1; }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
    }
    .error {
      color: var(--red);
      background: #fff1f1;
      border: 1px solid #efb8b8;
      border-radius: 8px;
      padding: 12px;
      margin-bottom: 16px;
      display: none;
    }
    @media (max-width: 860px) {
      header { align-items: flex-start; flex-direction: column; }
      .operator-band { grid-template-columns: 1fr; }
      .status-strip { grid-template-columns: 1fr; }
      .scope-switchboard { grid-template-columns: 1fr; }
      .scope-readonly-rail { grid-template-columns: 1fr 1fr; }
      .decision-console { grid-template-columns: 1fr; }
      .decision-boundary { grid-column: auto; }
      .scope-list { grid-template-columns: 1fr; }
      .review-item { grid-template-columns: 1fr; }
      .status-band { grid-template-columns: 1fr 1fr; }
      .status-band .panel { grid-column: 1 / -1; }
      .easy-workspace-grid { grid-template-columns: 1fr; }
      .easy-card + .easy-card {
        border-left: 0;
        border-top: 1px solid var(--line);
      }
      .workbench-grid { grid-template-columns: 1fr; }
      .plain-detail-grid { grid-template-columns: 1fr; }
      .skill-inventory-row { grid-template-columns: 1fr; }
      .skill-tool-matrix { grid-template-columns: 1fr; }
      .skill-inventory-row-main { grid-template-columns: 1fr; }
      .skill-inventory-filters { grid-template-columns: 1fr; }
      .skill-inventory-client { grid-template-columns: 1fr 1fr; }
      .skill-inventory-guide { grid-template-columns: 1fr; }
      .skill-inventory-guide button { width: 100%; }
      .skill-inventory-tool-overview,
      .skill-inventory-device-tool-overview { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .skill-inventory-workbench { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .skill-inventory-triage { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .simple-workbench-section { grid-template-columns: 1fr; gap: 10px; }
      .simple-workbench-actions { justify-content: flex-start; }
      .local-skill-input-row { grid-template-columns: 1fr; }
      .local-skill-followup.ready { grid-template-columns: 1fr; }
      .local-skill-tools { grid-template-columns: 1fr; }
      .cards { grid-template-columns: 1fr; }
      .device-tool-grid { grid-template-columns: 1fr; }
      .device-map-grid { grid-template-columns: 1fr 1fr; }
      .skill-inventory-simple { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .skill-inventory-client { grid-template-columns: 1fr; gap: 6px; }
      .guide-steps { grid-template-columns: 1fr; }
      .grid { grid-template-columns: 1fr; }
      .plan-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    @media (max-width: 560px) {
      html,
      body {
        max-width: 100%;
        overflow-x: hidden;
      }
      .portal-link { margin: 8px 14px 0; }
      header {
        flex-direction: row;
        align-items: center;
        gap: 10px;
        padding: 10px 14px;
      }
      h1 { font-size: 17px; }
      .brand-subtitle { display: none; }
      .toolbar { gap: 8px; font-size: 12px; }
      #updated { display: none; }
      .toolbar button { padding: 6px 9px; }
      main { padding: 14px; }
      .simple-workbench-head { flex-direction: column; gap: 12px; }
      .simple-workbench-primary-action { width: 100%; }
      .simple-workbench-tool-list,
      .simple-workbench-device-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .simple-workbench-tool,
      .simple-workbench-device {
        display: grid;
        grid-template-columns: minmax(0, 1fr) auto;
        width: 100%;
        min-width: 0;
        box-sizing: border-box;
        overflow: hidden;
      }
      .simple-workbench-tool span,
      .simple-workbench-device span { min-width: 0; overflow-wrap: anywhere; }
      .simple-workbench-tool em,
      .simple-workbench-device em { flex: 0 0 auto; white-space: nowrap; }
      .status-strip { grid-template-columns: 1fr; gap: 8px; }
      .focus-main { padding: 12px; }
      .focus-title { font-size: 18px; }
      .focus-title strong { font-size: 22px; }
      .focus-note { display: none; }
      .focus-side { padding: 8px; align-content: center; }
      .focus-side button { padding: 7px 8px; }
      .focus-side-actions { grid-template-columns: 1fr 1fr; }
      .focus-side-note { display: none; }
      .focus-metrics { display: none; }
      .scope-switchboard { grid-template-columns: 1fr; }
      .scope-readonly-rail { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
      .scope-card { padding: 12px; }
      .scope-switchboard { gap: 8px; }
      .scope-card-head { margin-bottom: 4px; }
      .scope-card-count { font-size: 16px; margin-bottom: 2px; }
      .scope-card.local .scope-card-count { font-size: 18px; margin-bottom: 4px; }
      .scope-card-focus { display: none; }
      .scope-card-note { font-size: 12px; line-height: 1.35; }
      .scope-card.readonly .scope-card-note { display: none; }
      .scope-card-actions { margin-top: 8px; }
      .scope-card-actions button { flex: 1 1 92px; padding: 7px 8px; }
      .scope-card-note { min-height: 0; }
      .status-chip { padding: 8px 10px; }
      .easy-workspace-head {
        align-items: flex-start;
        flex-direction: column;
        padding: 13px 14px;
      }
      .easy-card { padding: 13px 14px; }
      .easy-action-row {
        display: grid;
        grid-template-columns: 1fr;
      }
      .easy-action-row button { width: 100%; }
      .plain-detail-grid { grid-template-columns: 1fr; gap: 8px; }
      .workspace-overview-head {
        align-items: flex-start;
        flex-direction: column;
      }
      .workspace-metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }
      .workspace-metric { padding: 7px 6px; }
      .workspace-metric-value { font-size: 17px; }
      .workspace-metric-label { font-size: 11px; line-height: 1.2; }
      .workspace-tool-summary { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 5px; }
      .workspace-tool-summary-item { padding: 6px; }
      .workspace-tool-summary-value { font-size: 15px; }
      .workspace-tool-summary-label { font-size: 10px; }
      .workspace-flow { grid-template-columns: 1fr; gap: 6px; }
      .workspace-subtitle { font-size: 12px; line-height: 1.35; margin-bottom: 8px; }
      .workspace-actions { display: grid; grid-template-columns: 1fr; gap: 6px; margin: 6px 0 8px; }
      .workspace-actions button { padding: 7px 8px; }
      .simple-action-panel { gap: 9px; }
      .simple-action-title { font-size: 18px; }
      .simple-action-grid { grid-template-columns: 1fr; gap: 8px; }
      .simple-action-actions { display: grid; grid-template-columns: 1fr; }
      .simple-action-secondary {
        justify-self: stretch;
        max-width: 100%;
      }
      .simple-action-secondary > summary {
        text-align: left;
      }
      .simple-action-secondary-body {
        display: grid;
        grid-template-columns: 1fr;
        justify-content: stretch;
      }
      .simple-action-secondary-body button { width: 100%; }
      .simple-choice-grid { min-width: 0; }
      .simple-action-item { display: grid; }
      .local-skill-manager { margin: 8px 0; padding: 8px 0; }
      .local-skill-input-row { grid-template-columns: 1fr; gap: 6px; }
      .local-skill-guide { grid-template-columns: 1fr; gap: 5px; }
      .local-skill-followup.ready { grid-template-columns: 1fr; gap: 6px; }
      .local-skill-input-row input { height: 32px; }
      .local-skill-tools { grid-template-columns: 1fr; max-height: 86px; overflow: hidden; }
      .local-action-note,
      #local-workspace-boundary,
      #central-repository-boundary,
      #central-repository-kv,
      #device-map {
        display: none;
      }
      .workspace-tools {
        grid-template-columns: repeat(2, minmax(0, 1fr));
        max-height: 78px;
        overflow: hidden;
      }
      .workspace-tool { padding: 5px 6px; }
      .workspace-tool-row { grid-template-columns: minmax(0, 1fr) auto; gap: 6px; }
      .workspace-tool-row .pill { display: none; }
      .review-queue-summary {
        font-size: 12px;
        line-height: 1.4;
        margin-bottom: 6px;
      }
      .review-list {
        gap: 4px;
      }
      .review-progress {
        grid-template-columns: 1fr;
        gap: 5px;
        margin: 6px 0;
      }
      .review-stage {
        padding: 7px 9px;
      }
      .review-stage-note {
        display: none;
      }
      .review-feedback {
        font-size: 12px;
        margin: 6px 0;
      }
      .review-item {
        grid-template-columns: minmax(0, 1fr) auto;
        gap: 6px;
        padding: 7px 8px;
      }
      .review-source,
      .review-action {
        display: none;
      }
      .review-meta {
        margin-top: 4px;
      }
      .review-meta-item:not(:last-child),
      .review-command {
        display: none;
      }
      .review-controls {
        grid-column: auto;
        grid-template-columns: 1fr;
        align-items: center;
        justify-items: end;
        gap: 5px;
      }
      .review-controls .pill {
        display: none;
      }
      .review-controls button {
        width: auto;
        padding: 6px 8px;
      }
      .review-item > div:nth-child(2) {
        grid-column: 1 / -1;
      }
      .review-command {
        margin-top: 0;
      }
      .status-band { grid-template-columns: 1fr; }
      .kv { grid-template-columns: 1fr; }
      .plan-strip { grid-template-columns: 1fr; }
      .command-row { grid-template-columns: 1fr; }
      .device-map-grid { grid-template-columns: 1fr; }
      .decision-boundary > summary {
        grid-template-columns: minmax(0, 1fr) auto;
      }
      .decision-boundary > summary .boundary-title {
        grid-column: auto;
      }
      #operator-path {
        display: none;
      }
    }

    /* Skills Hub-style management shell: keep decisions close to the list and
       leave diagnostics available without making them the default experience. */
    :root {
      --hub-blue: #1477e8;
      --hub-blue-soft: #eef6ff;
      --hub-green: #07885a;
      --hub-amber: #bd7500;
      --hub-sidebar: #fbfcfe;
      --hub-hover: #f1f5fa;
    }
    body { background: #f8fafc; }
    .app-shell { display: flex; min-height: 100vh; }
    .dashboard-sidebar {
      position: sticky;
      top: 0;
      display: flex;
      flex: 0 0 252px;
      flex-direction: column;
      width: 252px;
      height: 100vh;
      padding: 24px 12px 16px;
      border-right: 1px solid #e5e9ef;
      background: var(--hub-sidebar);
    }
    .sidebar-brand {
      display: flex;
      align-items: center;
      gap: 11px;
      padding: 4px 10px 26px;
    }
    .sidebar-brand > div:last-child { display: grid; gap: 1px; }
    .sidebar-brand strong { font-size: 17px; line-height: 1.2; letter-spacing: -.02em; }
    .sidebar-brand span { color: var(--muted); font-size: 12px; }
    .sidebar-mark {
      display: grid;
      width: 34px;
      height: 34px;
      place-items: center;
      border-radius: 10px;
      background: var(--hub-blue);
      color: #fff;
      font-size: 20px;
      font-weight: 850;
    }
    .sidebar-section-label {
      margin: 0 10px 7px;
      color: #98a2b3;
      font-size: 11px;
      font-weight: 800;
      letter-spacing: .04em;
    }
    .sidebar-section-label:not(:first-of-type) { margin-top: 24px; }
    .sidebar-nav { display: grid; gap: 3px; }
    .dashboard-sidebar-link {
      display: grid;
      grid-template-columns: 20px minmax(0, 1fr) auto;
      align-items: center;
      gap: 9px;
      min-height: 42px;
      padding: 8px 10px;
      border: 0;
      border-radius: 8px;
      background: transparent;
      color: #526071;
      font-weight: 720;
      text-align: left;
    }
    .dashboard-sidebar-link:hover { border: 0; background: var(--hub-hover); color: var(--ink); }
    .dashboard-sidebar-link.active { background: #fff; box-shadow: 0 1px 3px rgb(16 24 40 / 10%); color: var(--ink); }
    .dashboard-sidebar-link:focus-visible { outline: 2px solid var(--hub-blue); outline-offset: 2px; }
    .sidebar-nav-icon { color: #718096; font-weight: 850; text-align: center; }
    .dashboard-sidebar-link.active .sidebar-nav-icon { color: var(--hub-blue); }
    .sidebar-count,
    .sidebar-status {
      display: inline-flex;
      align-items: center;
      min-height: 20px;
      padding: 1px 7px;
      border-radius: 999px;
      background: #eef1f5;
      color: #667085;
      font-size: 11px;
      font-weight: 800;
      white-space: nowrap;
    }
    .sidebar-count.alert { background: #fff0f0; color: #c43232; }
    .sidebar-status { font-weight: 700; }
    .dashboard-sidebar .portal-link {
      margin: auto 10px 0;
      color: #667085;
      font-size: 12px;
    }
    .app-page { min-width: 0; flex: 1; }
    .app-header {
      position: sticky;
      z-index: 5;
      top: 0;
      min-height: 58px;
      padding: 12px 30px;
      border-bottom: 1px solid #e8ebf0;
      background: rgb(255 255 255 / 94%);
      backdrop-filter: blur(12px);
    }
    .app-header h1 { font-size: 16px; }
    .app-header .brand-subtitle { display: none; }
    main { max-width: none; padding: 26px 30px 48px; }
    .dashboard-tabs { display: none; }
    .skills-hub-header { margin: 0 0 18px; }
    .skills-heading-row {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 18px;
      min-height: 74px;
    }
    .eyebrow { color: var(--hub-blue); font-size: 12px; font-weight: 800; }
    .skills-hub-header h2 { margin: 3px 0 3px; font-size: 24px; letter-spacing: -.025em; line-height: 1.2; }
    .skills-hub-header p { margin: 0; color: var(--muted); font-size: 13px; }
    .skills-heading-actions { display: flex; gap: 8px; }
    .skills-heading-actions .primary,
    #skills-primary-action.primary {
      border-color: var(--hub-blue);
      background: var(--hub-blue);
      color: #fff;
    }
    .skills-view-tabs {
      display: flex;
      align-items: end;
      gap: 28px;
      min-height: 42px;
      border-bottom: 1px solid #e6eaf0;
    }
    .skills-view-tab {
      min-height: 42px;
      padding: 0 1px 10px;
      border: 0;
      border-bottom: 2px solid transparent;
      border-radius: 0;
      background: transparent;
      color: #667085;
      font-weight: 720;
    }
    .skills-view-tab strong { margin-left: 4px; font-weight: 800; }
    .skills-view-tab:hover { border-color: transparent; color: var(--ink); }
    .skills-view-tab.active { border-bottom-color: var(--hub-blue); color: var(--hub-blue); }
    .skills-view-tab:focus-visible { outline: 2px solid var(--hub-blue); outline-offset: -2px; }
    .skills-sync-notice {
      display: grid;
      grid-template-columns: auto minmax(0, 1fr) auto;
      width: 100%;
      gap: 10px;
      align-items: center;
      margin-top: 16px;
      padding: 11px 13px;
      border-color: #f0c98d;
      background: #fffaf0;
      color: #9c5a00;
      text-align: left;
    }
    .skills-sync-notice:hover { border-color: #d99c40; }
    .skills-sync-notice[hidden] { display: none; }
    .support-drawer.tab-mode { margin: 0; }
    .skill-inventory-panel {
      overflow: visible;
      border: 0;
      border-radius: 0;
      background: transparent;
      padding: 0;
    }
    .skill-inventory-panel > .skill-inventory-head { display: none; }
    .skill-inventory-simple,
    .skill-inventory-client,
    .skill-inventory-note,
    .skill-inventory-guide,
    .skill-inventory-project-note,
    .skill-inventory-workbench,
    .skill-inventory-tool-overview,
    .skill-inventory-device-tool-overview,
    .skill-inventory-triage { display: none; }
    .skill-inventory-filter-panel {
      display: block;
      margin: 0 0 14px;
      padding: 0;
      border: 0;
      background: transparent;
    }
    .skills-toolbar-copy { display: none; }
    .skills-toolbar-copy strong { font-size: 13px; }
    .skills-toolbar-copy span { color: var(--muted); font-size: 12px; }
    .skill-inventory-filters {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      margin: 0;
    }
    .skill-search-field {
      display: flex;
      flex: 1 1 290px;
      align-items: center;
      gap: 8px;
      min-width: 220px;
      height: 38px;
      padding: 0 11px;
      border: 1px solid #d9e0e8;
      border-radius: 8px;
      background: #fff;
      color: #8b96a7;
    }
    .skill-search-field:focus-within { border-color: var(--hub-blue); box-shadow: 0 0 0 3px rgb(20 119 232 / 12%); }
    .skill-search-field input { width: 100%; min-width: 0; border: 0; outline: 0; background: transparent; font: inherit; }
    .skill-inventory-filters select {
      width: auto;
      max-width: 152px;
      height: 38px;
      margin: 0;
      padding: 0 28px 0 10px;
      border: 1px solid #d9e0e8;
      border-radius: 8px;
      background: #fff;
      color: #475467;
      font: inherit;
      font-size: 12px;
    }
    #skill-inventory-reset { min-width: 52px; min-height: 38px; padding: 7px 10px; color: #667085; white-space: nowrap; }
    .skill-inventory-list-panel {
      overflow: visible;
      border: 0;
      border-radius: 0;
      background: transparent;
    }
    .skill-inventory-list-panel > summary {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin: 0 0 8px;
      padding: 0;
      color: var(--ink);
      cursor: default;
      font-size: 14px;
      font-weight: 800;
      list-style: none;
    }
    .skill-inventory-list-panel > summary::-webkit-details-marker { display: none; }
    .skill-inventory-list-panel > summary span:last-child { color: var(--muted); font-size: 12px; font-weight: 500; }
    .skill-inventory-list-body { padding: 0; }
    .skill-inventory-active-view {
      display: flex;
      align-items: center;
      gap: 8px;
      margin: 0 0 9px;
      padding: 0;
      border: 0;
      background: transparent;
      color: var(--muted);
      font-size: 12px;
    }
    .skill-inventory-active-view strong { color: var(--ink); }
    .skill-inventory-result-note { margin: 0 0 10px; color: var(--muted); font-size: 12px; }
    .skill-inventory-bulk-actions {
      position: sticky;
      z-index: 3;
      bottom: 14px;
      display: flex;
      align-items: center;
      gap: 8px;
      width: fit-content;
      max-width: 100%;
      margin: 0 auto 12px;
      padding: 8px 10px;
      border: 1px solid #d8e3f3;
      border-radius: 10px;
      background: #fff;
      box-shadow: 0 8px 22px rgb(16 24 40 / 12%);
    }
    .skill-group { border: 0; }
    .skill-group > summary { display: none; }
    .skill-group-body,
    .skill-inventory-list { display: grid; gap: 8px; }
    .skill-inventory-row {
      display: grid;
      grid-template-columns: auto 36px minmax(0, 1fr) auto auto;
      align-items: center;
      gap: 12px;
      min-height: 84px;
      padding: 12px 14px;
      border: 1px solid #e0e5ec;
      border-radius: 10px;
      background: #fff;
      box-shadow: none;
    }
    .skill-inventory-row:hover { border-color: #c3d1e5; background: #fcfdff; }
    .skill-inventory-row-select {
      grid-column: 1;
      grid-row: 1;
      display: grid;
      width: 18px;
      height: 18px;
      place-items: center;
      margin: 0;
      overflow: hidden;
    }
    .skill-inventory-row-select span { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
    .skill-inventory-row-select input { width: 16px; height: 16px; margin: 0; accent-color: var(--hub-blue); }
    .skill-inventory-row-icon {
      grid-column: 2;
      grid-row: 1;
      display: grid;
      width: 36px;
      height: 36px;
      place-items: center;
      border: 1px solid #e1e6ed;
      border-radius: 9px;
      background: #f8fafc;
      color: #7a8798;
      font-size: 16px;
      font-weight: 850;
    }
    .skill-inventory-row-main { grid-column: 3; grid-row: 1; display: block; min-width: 0; }
    .skill-inventory-name { display: flex; align-items: center; gap: 7px; color: #202938; font-size: 15px; font-weight: 820; }
    .skill-inventory-name .skill-source-badges { display: none; }
    .skill-short-desc { color: #697586; font-size: 12px; font-weight: 550; }
    .skill-inventory-description {
      display: -webkit-box;
      margin-top: 2px;
      overflow: hidden;
      color: #7a8595;
      font-size: 12px;
      line-height: 1.35;
      -webkit-box-orient: vertical;
      -webkit-line-clamp: 1;
    }
    .skill-inventory-meta { display: flex; gap: 6px; margin-top: 6px; color: #667085; font-size: 11px; }
    .skill-inventory-meta span { padding: 2px 7px; border: 1px solid #dfe6ee; border-radius: 999px; background: #f8fafc; }
    .skill-inventory-meta .scope-global { border-color: #a9dfca; background: #f0fbf6; color: #087a50; }
    .skill-inventory-meta .scope-project { border-color: #d8ddea; color: #56637a; }
    .skill-inventory-meta .state-unpublished { border-color: #f2d29b; background: #fff9ed; color: #9a6400; }
    .skill-inventory-tool-summary { margin-top: 5px; }
    .skill-inventory-tool-summary span { padding: 0; border: 0; background: transparent; color: #8893a3; font-size: 11px; }
    .skill-inventory-row-actions {
      grid-column: 4;
      grid-row: 1;
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      min-width: 0;
    }
    .skill-inventory-row-actions .skill-inventory-action { display: none; }
    .skill-inventory-row-actions .skill-tool-check { min-width: 0; border-radius: 999px; white-space: nowrap; }
    .skill-inventory-row-actions button { white-space: nowrap; }
    .skill-tool-matrix {
      grid-column: 3 / -1;
      grid-row: 2;
      display: grid;
      grid-template-columns: 112px minmax(0, 1fr);
      gap: 10px;
      align-items: center;
      margin: 0;
      min-width: 0;
      border-top: 1px solid #edf0f4;
      padding-top: 9px;
    }
    .skill-tool-matrix-title {
      color: #667085;
      font-size: 12px;
      font-weight: 760;
      white-space: nowrap;
    }
    .skill-tool-checks { gap: 7px; min-width: 0; }
    .skill-tool-toggle-label {
      min-height: 28px;
      padding: 5px 8px;
      border-color: #dfe5ec;
      background: #f8fafc;
      color: #5f6b7a;
      cursor: pointer;
      transition: border-color .15s ease, background .15s ease, color .15s ease;
    }
    .skill-tool-toggle-label:hover { border-color: #9ebbe5; background: #f4f8ff; color: #1f5fbf; }
    .skill-tool-toggle-label.installed { border-color: #9adabf; background: #ecfdf5; color: #087a50; }
    .skill-tool-toggle-label.installed:hover { border-color: #52bd89; background: #e0f8ed; }
    .skill-tool-toggle-label.disabled { cursor: not-allowed; }
    .skill-tool-toggle-label.disabled:hover { border-color: #dfe5ec; background: #f8fafc; color: #5f6b7a; }
    .skill-tool-toggle-label .mapping-state { font-size: 11px; font-weight: 720; opacity: .88; }
    .skill-tool-toggle { flex: 0 0 auto; }
    .simple-workbench,
    .simple-action-panel,
    .conflict-resolution { margin-top: 0; }
    .tab-hidden { display: none !important; }
    @media (max-width: 1120px) {
      .dashboard-sidebar { flex-basis: 220px; width: 220px; }
      main { padding-right: 20px; padding-left: 20px; }
      .app-header { padding-right: 20px; padding-left: 20px; }
      .skill-inventory-filters { justify-content: flex-start; }
    }
    @media (max-width: 800px) {
      .app-shell { display: block; }
      .dashboard-sidebar {
        position: static;
        display: grid;
        grid-template-columns: auto minmax(0, 1fr);
        width: 100%;
        height: auto;
        padding: 12px 14px;
        border-right: 0;
        border-bottom: 1px solid #e5e9ef;
      }
      .sidebar-brand { padding: 0; }
      .sidebar-section-label,
      .dashboard-sidebar .portal-link { display: none; }
      .sidebar-nav { display: flex; justify-content: flex-end; gap: 4px; overflow-x: auto; }
      .sidebar-nav + .sidebar-section-label + .sidebar-nav { display: none; }
      .dashboard-sidebar-link { display: flex; min-height: 34px; padding: 6px 8px; white-space: nowrap; }
      .sidebar-nav-icon { display: none; }
      .dashboard-sidebar-link[data-dashboard-tab="manual-import"] { display: none; }
      .sidebar-status { display: none; }
      .app-header { position: static; }
      .skill-inventory-row { grid-template-columns: auto 34px minmax(0, 1fr) auto auto; }
      .skill-inventory-row-actions { grid-column: 3; grid-row: 2; justify-content: flex-start; }
      .skill-tool-matrix { grid-column: 3 / -1; grid-row: 3; }
    }
    @media (max-width: 560px) {
      .dashboard-sidebar { display: block; }
      .sidebar-brand { padding-bottom: 8px; }
      .sidebar-nav { justify-content: flex-start; }
      .sidebar-count { display: none; }
      main { padding: 18px 14px 30px; }
      .app-header { padding: 10px 14px; }
      .skills-heading-row { min-height: 0; }
      .skills-hub-header h2 { font-size: 21px; }
      .skills-hub-header p { display: none; }
      .skills-view-tabs { gap: 16px; overflow-x: auto; }
      .skills-view-tab { flex: 0 0 auto; }
      .skill-inventory-filters { flex-wrap: wrap; }
      .skill-search-field { flex-basis: 100%; }
      .skill-inventory-filters select { flex: 1 1 110px; max-width: none; }
      #skill-inventory-scope-filter { display: none; }
      .skill-inventory-row { grid-template-columns: auto 32px minmax(0, 1fr); gap: 9px; padding: 10px; }
      .skill-inventory-row-actions { flex-wrap: wrap; }
      .skill-inventory-row-actions .skill-tool-check { font-size: 11px; }
      .skill-inventory-row-icon { width: 32px; height: 32px; }
      .skill-inventory-description { -webkit-line-clamp: 2; }
      .skill-tool-matrix { grid-column: 1 / -1; grid-row: 3; grid-template-columns: 1fr; gap: 6px; }
      .skill-inventory-list-panel > summary span:last-child { display: none; }
    }

    /* Skill library: scope, location and tool are independent read-only facets. */
    .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
    .skills-hub-header { position: relative; margin-bottom: 16px; padding-bottom: 0; }
    .skills-hub-header h2 { font-size: 24px; }
    .skills-hub-header p { display: block; margin-bottom: 0; }
    .skills-heading-row { min-height: 66px; }
    .skills-heading-actions button { white-space: nowrap; min-width: 88px; }
    .skills-sync-notice { position: absolute; right: 116px; top: 9px; width: auto; max-width: 48%; margin: 0; padding: 8px 11px; font-size: 12px; font-weight: 500; }
    .skill-dimensions { background: #fff; border: 1px solid #e4e8ef; border-radius: 14px; padding: 0 16px; margin-bottom: 0; }
    .skill-dimension { display: flex; min-width: 0; gap: 20px; align-items: center; border: 0; margin: 0; padding: 10px 0; }
    .skill-dimension + .skill-dimension { border-top: 1px solid #f0f2f5; }
    .skill-dimension legend { float: left; width: 76px; flex: 0 0 76px; padding: 0; font-size: 13px; font-weight: 700; color: #667085; }
    .skill-dimension-options { display: flex; flex: 1; align-items: center; flex-wrap: wrap; gap: 8px; min-width: 0; }
    .skill-dimension-option { display: flex; align-items: center; gap: 16px; min-height: 34px; padding: 6px 10px; border: 1px solid transparent; background: #f7f8fa; color: #475467; text-align: left; border-radius: 8px; }
    .skill-dimension-option > span { display: flex; flex-direction: column; gap: 3px; }
    .skill-dimension-option strong { font-size: 13px; font-weight: 650; }
    .skill-dimension-option small { font-size: 11px; color: #7c8798; }
    .skill-dimension-option b { min-width: 18px; font-size: 12px; font-weight: 500; color: #8290a2; text-align: right; }
    .skill-dimension-option.active { border-color: #b4cff7; background: #edf4ff; color: #245eb7; }
    .skill-dimension-option.active b { color: #245eb7; }
    .skill-dimension-option:focus-visible, .skill-more-tools summary:focus-visible { outline: 2px solid #3978d7; outline-offset: 2px; }
    .skill-dimension[data-dimension="scope"] { padding: 3px 0 0; }
    .skill-dimension[data-dimension="scope"] .skill-dimension-options { align-items: stretch; gap: 6px; }
    .skill-dimension[data-dimension="scope"] .skill-dimension-option { position: relative; border-radius: 0; background: transparent; border: 0; border-bottom: 2px solid transparent; padding: 10px 13px; }
    .skill-dimension[data-dimension="scope"] .skill-dimension-option.active { color: #2469cc; border-bottom-color: #3978d7; background: #f4f8ff; }
    .skill-dimension[data-dimension="scope"] .skill-dimension-option > span { flex-direction: row; align-items: baseline; gap: 5px; }
    .skill-dimension[data-dimension="scope"] .skill-dimension-option small { font-size: 12px; }
    .skill-dimension[data-dimension="scope"] .skill-dimension-option strong { font-size: 14px; }
    .skill-dimensions-note { border-top: 1px solid #f0f2f5; margin: 0; padding: 8px 0; color: #8893a2; font-size: 11px; line-height: 1.6; }
    .skill-filter-pair { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 0 1 280px; }
    .skill-filter-pair > span { color: #667085; font-size: 12px; white-space: nowrap; }
    .skill-dimensions select:not([hidden]) { height: 36px; max-width: 100%; padding: 0 28px 0 10px; border: 1px solid #d9e0e8; border-radius: 8px; background: #fff; color: #475467; font: inherit; font-size: 12px; }
    .skill-filter-pair select { flex: 1; min-width: 0; width: 180px; }
    .skill-dimension-toolbar { flex-wrap: wrap; border-top: 1px solid #f0f2f5; padding: 12px 0; }
    .skill-more-tools summary { cursor: pointer; padding: 9px 11px; color: #667085; font-size: 12px; white-space: nowrap; }
    .skill-more-tools > div { display: flex; flex-wrap: wrap; gap: 6px; padding-top: 8px; }
    .skill-more-tools[open] { flex-basis: 100%; }
    .skill-location-badge { background: #f3f5f8; color: #667085; padding: 3px 7px; border-radius: 5px; font-size: 11px; }
    .skill-location-unreported { font-size: 11px; color: #929dad; }
    .skill-inventory-row { grid-template-columns: 18px 40px minmax(0, 1fr) 142px 320px; min-height: 98px; gap: 14px; padding: 16px; }
    .skill-inventory-row-icon { width: 40px; height: 40px; background: #f1f6ff; border-color: #dce9ff; color: #4a7aca; font-size: 17px; font-weight: 600; }
    .skill-inventory-name { font-size: 15px; font-weight: 650; }
    .skill-row-title { min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
    .skill-short-desc { display: none; }
    .skill-inventory-description { display: block; white-space: nowrap; text-overflow: ellipsis; max-width: 100%; line-height: 1.5; margin: 4px 0; }
    .skill-row-scope { grid-column: 4; grid-row: 1; justify-self: start; font-size: 11px; border-radius: 20px; padding: 5px 9px; white-space: nowrap; }
    .skill-row-scope.scope-global { background: #f0faf6; color: #248769; border: 1px solid #c5e9db; }
    .skill-row-scope.scope-project { background: #f4f1fc; color: #8060ad; border: 1px solid #e2d9f1; }
    .skill-row-scope.scope-device { background: #fff8ec; color: #a17b38; border: 1px solid #f1e3c5; }
    .skill-row-scope.scope-unknown { background: #f3f5f8; color: #8a94a2; }
    .skill-tool-coverage { grid-column: 5; grid-row: 1; border-left: 1px solid #edf0f4; padding-left: 18px; }
    .skill-tool-coverage > small { display: block; color: #8d97a5; font-size: 10px; margin-bottom: 7px; }
    .skill-tool-coverage > div { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
    .skill-tool-presence { display: inline-flex; align-items: center; gap: 4px; font-size: 10px; border-radius: 5px; padding: 3px 4px; background: #f3f5f8; color: #a3acb7; }
    .skill-tool-presence i { display: grid; place-items: center; width: 19px; height: 19px; font-size: 10px; font-style: normal; border-radius: 4px; background: #e9edf2; color: #a3adba; }
    .skill-tool-presence.installed { color: #3e7868; background: #f0f8f5; }
    .skill-tool-presence.installed i { color: #239574; background: #d9f0e7; }
    .skill-tool-presence.declared { color: #526b8d; background: #f1f6fe; }
    .skill-tool-presence.declared i { color: #5584c5; background: #e0ecff; }
    .skill-tool-extra { font-size: 10px; color: #68798e; padding: 3px; }
    .skill-row-warning { padding: 0; border: 0; background: transparent; color: #cc8a2e; font-size: 16px; line-height: 1; flex: 0 0 auto; }
    .skill-inventory-active-view, .skill-inventory-list-panel > summary { display: none; }
    .skill-inventory-result-note { margin: 2px 0 12px; font-size: 12px; }
    @media (max-width: 1250px) {
      .skill-inventory-row { grid-template-columns: 18px 36px minmax(160px, 1fr) 135px; gap: 10px; }
      .skill-tool-coverage { grid-column: 3 / 5; grid-row: 2; padding: 0; border: 0; }
      .skill-tool-coverage > small { display: inline; margin-right: 10px; }
      .skill-tool-coverage > div { display: inline-flex; }
      .skills-sync-notice { position: static; width: fit-content; max-width: 100%; margin-top: 10px; }
    }
    @media (max-width: 700px) {
      .skills-heading-row { min-height: 54px; }
      .skills-hub-header { margin-bottom: 12px; }
      .skills-hub-header h2 { font-size: 21px; }
      .skills-heading-actions button { min-width: 82px; font-size: 12px; }
      .skills-sync-notice { padding: 7px 9px; font-size: 11px; }
      .skill-dimensions { padding: 0 11px; }
      .skill-dimension { display: block; padding: 9px 0; }
      .skill-dimension legend { float: none; width: auto; font-size: 11px; margin: 0 0 7px; }
      .skill-dimension-options { gap: 6px; }
      .skill-dimension-option { min-height: 32px; padding: 6px 8px; gap: 7px; flex: 0 1 auto; }
      .skill-dimension-option strong { font-size: 12px; }
      .skill-dimension-option small { display: none; }
      .skill-dimension[data-dimension="scope"] .skill-dimension-option { flex: 0 1 auto; padding: 7px; gap: 7px; }
      .skill-dimension[data-dimension="scope"] .skill-dimension-option > span { flex-direction: column; align-items: flex-start; gap: 2px; }
      .skill-dimension[data-dimension="scope"] .skill-dimension-option strong { font-size: 12px; }
      .skill-dimension[data-dimension="scope"] .skill-dimension-option small { display: none; }
      .skill-dimensions-note { font-size: 10px; line-height: 1.5; }
      .skill-filter-pair { flex-basis: 100%; }
      .skill-search-field { min-width: 0; flex-basis: 100%; }
      .skill-inventory-row { grid-template-columns: 18px 32px minmax(0, 1fr) auto; padding: 12px; gap: 8px; }
      .skill-inventory-row-main { grid-column: 3 / 5; }
      .skill-row-scope { grid-column: 3; grid-row: 2; }
      .skill-tool-coverage { grid-column: 3 / 5; grid-row: 3; }
      #skill-inventory-sort { flex: 0 1 auto; }
    }

    .skill-location-tabs { display:flex; gap:8px; border-bottom:1px solid #dde4ee; margin:8px 0 0; }
    .skill-location-tabs button { display:flex; align-items:center; gap:12px; border:0; border-bottom:3px solid transparent; border-radius:0; background:transparent; padding:13px 20px; color:#667085; font-size:15px; font-weight:650; }
    .skill-location-tabs button[aria-selected="true"] { color:#2469cc; border-bottom-color:#3978d7; background:#f0f6ff; }
    .skill-location-tabs button b { font-size:12px; font-weight:500; }
    .skill-location-context { color:#6c788a; font-size:12px; margin:12px 0 16px; }
    .skill-project-note { color:#8a94a2; font-size:11px; }
    #skill-inventory-project-filter { max-width:min(520px,100%); min-width:160px; }
    .skill-inventory-meta { flex-wrap:wrap; }
    .skill-inventory-meta .skill-owner-badge.self { color:#236cbd; background:#eff6ff; border-color:#cfe1fb; }
    .skill-inventory-meta .skill-owner-badge.third-party { color:#7456a4; background:#f7f3fc; border-color:#e3d8f2; }
    .skill-inventory-meta .skill-owner-badge.unknown { color:#8a94a2; }
    .skill-inventory-meta .skill-publication-badge.published { color:#168164; background:#effaf5; border-color:#c6e9dc; }
    .skill-inventory-meta .skill-publication-badge.unpublished, .skill-inventory-meta .skill-publication-badge.changed { color:#97651b; background:#fff9ef; border-color:#eed8ad; }
    .skill-inventory-meta .skill-project-badge { color:#795ba2; border-color:#e2d9ef; background:#f9f6ff; max-width:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    @media(max-width:700px) { .skill-location-tabs { gap:0; } .skill-location-tabs button { flex:1; justify-content:center; padding:11px 6px; gap:7px; font-size:13px; } .skill-project-note { display:block; margin-top:7px; } }

    /* Compact, complete tool strip: every registered tool gets its own action. */
    .skill-inventory-row { grid-template-columns:18px 40px minmax(0,1fr) 142px minmax(240px,360px); }
    .tool-icon-grid { display:flex; flex-wrap:wrap; align-items:center; gap:7px; }
    .tool-icon-button { position:relative; display:inline-flex; align-items:center; justify-content:center; flex:0 0 33px; width:33px; height:33px; padding:5px; border:1px solid #e3e8ef; border-radius:8px; background:#f8fafc; }
    .tool-icon-button svg { display:block; width:23px; height:23px; fill:currentColor; flex-shrink:0; }
    .tool-icon-button.installed { border-color:#a9dcc9; background:#effbf6; }
    .tool-icon-button.declared { border-color:#d5e3f7; background:#f3f7ff; }
    .tool-icon-button.available { border-style:dashed; border-color:#b6cdf0; background:#f7faff; }
    .tool-icon-button.available .tool-icon-state { background:#4487d8; }
    .skill-tool-declarations { margin-top:9px; }
    .skill-tool-declarations > small { display:block; margin-bottom:6px; color:var(--muted); font-size:10px; }
    button.tool-icon-button:hover:not(:disabled),button.tool-icon-button:focus-visible { border-color:#4e8fdf; background:#eaf3ff; box-shadow:0 0 0 2px #cfe4ff; outline:none; }
    .tool-icon-button:disabled { opacity:.48; cursor:not-allowed; }
    .tool-icon-button.unreported svg { opacity:.6; }
    .tool-icon-state { position:absolute; right:-2px; bottom:-3px; width:12px; height:12px; border-radius:50%; font-size:9px; line-height:12px; text-align:center; background:#94a3b8; color:white; border:1px solid white; padding:0 !important; }
    .tool-icon-button.installed .tool-icon-state { background:#16a375; }
    .tool-icon-button .tool-icon-state:empty { display:none; }
    .skill-tool-coverage > small b { margin-left:5px; color:#66788e; font-size:10px; font-weight:500; }
    .tool-empty-action { font-size:11px; color:#3978d7; padding:5px 8px; }
    .skill-inventory-local-install-buttons { align-items:flex-start; }
    .skill-inventory-local-install-buttons button { min-height:32px; height:auto; }
    .tool-setup-panel { padding:24px; }
    .tool-setup-header { display:flex; justify-content:space-between; align-items:flex-start; gap:16px; }
    .tool-setup-header h2 { margin:4px 0; font-size:25px; }
    .tool-setup-header p,.tool-setup-intro { color:#7a8799; font-size:13px; }
    .tool-setup-intro { margin:16px 0 22px; }
    #tool-setup-grid h3 { display:flex; gap:9px; margin:22px 0 12px; font-size:15px; }
    #tool-setup-grid h3 span { color:#8b96a5; font-size:12px; font-weight:500; }
    .tool-setup-card-list { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; }
    .tool-setup-card { display:flex; align-items:center; gap:12px; min-width:0; padding:17px; border:1px solid #e2e8f0; border-radius:11px; background:#fff; }
    .tool-setup-logo { display:grid; place-items:center; flex:0 0 40px; width:40px; height:40px; border-radius:10px; background:#f5f8fc; }
    .tool-setup-logo svg { width:28px; height:28px; fill:currentColor; }
    .tool-setup-copy { min-width:0; flex:1; }
    .tool-setup-copy strong { display:block; font-size:14px; }
    .tool-setup-copy > span { display:block; margin:4px 0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:#7e8a9b; font-size:11px; }
    .tool-setup-copy small { color:#94a0af; font-size:10px; }
    .tool-setup-actions { display:flex; flex-direction:column; align-items:flex-end; gap:6px; }
    .tool-setup-actions button { font-size:12px; min-height:31px; white-space:nowrap; }
    .tool-setup-actions .secondary { border:0; background:#f6f8fb; color:#7f8c9f; }
    .tool-setup-feedback { margin:12px 0; padding:10px 13px; background:#eff6ff; border-radius:8px; color:#426fa4; }
    .tool-setup-feedback.error { background:#fff2f2; color:#b25050; }
    .tool-setup-feedback.success { background:#effbf6; color:#268568; }
    .tool-action-dialog { width:min(520px,calc(100vw - 32px)); border:1px solid #dce5f1; border-radius:14px; padding:20px; color:#26334a; box-shadow:0 20px 75px #182a4c33; }
    .tool-action-dialog::backdrop { background:#25344b55; }
    #skill-install-confirm-detail { margin:16px 0; font-size:13px; line-height:1.6; }
    #skill-install-confirm-detail ul { padding-left:20px; margin:5px 0 12px; }
    #skill-install-confirm-word { display:block; width:100%; box-sizing:border-box; margin-top:8px; }
    .tool-install-confirm-actions { display:flex; justify-content:flex-end; gap:8px; margin-top:16px; }
    .tool-dialog-header { display:flex; align-items:center; justify-content:space-between; gap:12px; }
    .tool-dialog-header h3 { margin:0; font-size:17px; overflow-wrap:anywhere; }
    .tool-dialog-header button { border:0; color:#8a96a8; font-size:20px; padding:2px 8px; }
    #tool-action-dialog-body p { color:#7d899c; font-size:13px; }
    .tool-installed-path { margin:8px 0; padding:10px; background:#f6f8fb; border-radius:7px; font-size:12px; overflow-wrap:anywhere; }
    .tool-installed-path small { display:block; margin-top:6px; color:#8b96a5; }
    #tool-action-dialog-actions { display:flex; flex-wrap:wrap; gap:9px; margin-top:18px; }
    #tool-action-dialog-actions button { font-size:12px; }
    .tool-action-toast { position:fixed; z-index:1100; right:24px; bottom:24px; width:min(390px,calc(100vw - 32px)); padding:15px 35px 12px 16px; border:1px solid #d5e2f3; border-radius:11px; background:#fff; box-shadow:0 12px 40px #17355724; color:#445770; }
    .tool-action-toast[hidden] { display:none !important; }
    .tool-action-toast > button { position:absolute; right:6px; top:6px; border:0; background:transparent; color:#8c98a8; padding:3px 7px; }
    .tool-action-toast strong { font-size:13px; }
    .tool-action-toast p { margin:5px 0 0; font-size:12px; line-height:1.5; }
    .tool-action-toast.green { border-left:3px solid #24a57d; }
    .tool-action-toast.red { border-left:3px solid #db6262; }
    @media(max-width:1250px) { .skill-inventory-row { grid-template-columns:18px 36px minmax(160px,1fr) 135px auto; } .skill-tool-coverage { grid-column:3/5;grid-row:2; } .tool-setup-card-list { grid-template-columns:1fr; } }
    @media(max-width:700px) { .skill-inventory-row { grid-template-columns:18px 32px minmax(0,1fr) auto; } .skill-tool-coverage { grid-column:3/5;grid-row:3; } .tool-icon-grid { gap:7px; } .tool-icon-button { width:31px;height:31px;flex-basis:31px; } .tool-setup-panel { padding:16px; } .tool-setup-card { padding:12px;gap:9px; } .tool-setup-actions button { font-size:11px;padding:6px 8px; } .tool-action-toast { right:16px;bottom:16px; } }

    /* Skill rows: compact description, explicit publication state, one tool line. */
    .skill-inventory-row { grid-template-columns:18px 40px minmax(220px,1fr) 196px minmax(440px,.85fr); gap:18px; }
    .skill-inventory-description { display:-webkit-box; max-width:64ch; white-space:normal; overflow-wrap:anywhere; -webkit-box-orient:vertical; -webkit-line-clamp:2; line-height:1.5; margin:5px 0; }
    .skill-row-status { grid-column:4; grid-row:1; display:flex; flex-direction:column; align-items:flex-start; gap:8px; min-width:0; }
    .skill-row-status .skill-row-scope { grid-column:auto; grid-row:auto; padding:3px 8px; font-size:10px; }
    .skill-row-publication { display:flex; flex-wrap:wrap; align-items:center; gap:5px 7px; font-size:12px; line-height:1.4; }
    .skill-row-publication > small { flex-basis:100%; color:#8d97a5; font-size:10px; }
    .skill-publication-state { font-size:12px; font-weight:600; color:#8792a2; }
    .skill-publication-state.confirming { color:#326bc4; }
    .skill-publication-state.published { color:#168164; }
    #local-skill-followup button[hidden] { display:none; }
    .skill-publication-state.personal, .skill-publication-state.marketplace,
    .skill-publication-state.tool, .skill-publication-state.plugin { color:#6651a3; }
    .skill-publication-state.changed, .skill-publication-state.unpublished { color:#a17020; }
    .skill-publication-state.retired { color:#a66a68; }
    .skill-row-version { color:#8693a3; font-size:11px; }
    .skill-row-status .inventory-publish-button { padding:5px 9px; border-color:#c6daf8; background:#f2f7ff; color:#3677cd; font-size:11px; white-space:normal; }
    .skill-row-status .inventory-publish-button:disabled { border-color:#e2e7ee; background:#f7f9fc; color:#98a2b1; }
    .skill-row-publish-note { color:#8d97a5; font-size:11px; }
    .skill-tool-coverage { display:flex; align-items:flex-start; gap:16px; overflow-x:auto; padding-bottom:6px; min-width:0; max-width:100%; }
    .skill-tool-coverage > .skill-tool-coverage-group { display:block; flex:0 0 auto; }
    .skill-tool-coverage-group > small { display:block; margin-bottom:8px; color:#8d97a5; font-size:10px; white-space:nowrap; }
    .skill-tool-coverage-group > small b { margin-left:5px; color:#66788e; font-weight:500; }
    .skill-tool-coverage .tool-icon-grid { display:flex; flex-wrap:nowrap; gap:7px; }
    .skill-tool-coverage > .skill-tool-declarations { margin:0; padding-left:16px; border-left:1px solid #edf0f4; }
    @media(max-width:1280px) {
      .skill-inventory-row { grid-template-columns:18px 36px minmax(0,1fr) 196px; gap:12px; }
      .skill-inventory-row-main { grid-column:3; grid-row:1; }
      .skill-tool-coverage { grid-column:3 / -1; grid-row:2; border-left:0; padding-left:0; }
    }
    @media(max-width:700px) {
      .skill-inventory-row { grid-template-columns:18px 32px minmax(0,1fr); gap:10px; }
      .skill-row-status { grid-column:3; grid-row:2; flex-direction:row; flex-wrap:wrap; gap:8px 12px; align-items:center; }
      .skill-tool-coverage { grid-column:1 / -1; grid-row:3; }
      .skill-inventory-description { max-width:100%; }
    }

    /* A module is a package/family, not a rewritten ownership declaration. */
    .skill-module-toolbar { display:flex; align-items:center; justify-content:space-between; gap:12px; color:#8390a2; font-size:12px; padding:0 2px 3px; }
    .skill-module-toolbar > div { display:flex; gap:7px; }
    .skill-module-toolbar button { padding:4px 8px; font-size:11px; color:#6c7d93; background:transparent; }
    .skill-module-group { border:1px solid #dde6f2; border-radius:12px; background:#fff; }
    .skill-module-group > summary { display:flex; align-items:center; gap:13px; padding:19px 18px; list-style:none; }
    .skill-module-group > summary::before { content:'›'; font-size:24px; font-weight:400; color:#8da0b7; transition:transform .15s; }
    .skill-module-group[open] > summary::before { transform:rotate(90deg); }
    .skill-module-group > summary:focus-visible { outline:2px solid #75a7ee; outline-offset:-3px; border-radius:11px; }
    .skill-module-logo { flex:0 0 42px; width:42px; height:42px; display:grid; place-items:center; border-radius:10px; border:1px solid #dce7fa; color:#4983d7; background:#f0f6ff; font-size:19px; font-weight:700; }
    .skill-module-group[data-module-key='aliyun'] .skill-module-logo { color:#d38b40; border-color:#f5e3cc; background:#fff8ef; }
    .skill-module-group[data-module-key='gstack'] .skill-module-logo { color:#7e6ac7; border-color:#e6e0f7; background:#f6f3ff; }
    .skill-module-main { flex:1; min-width:0; }
    .skill-module-main > strong { display:flex; align-items:center; flex-wrap:wrap; gap:11px; color:#253449; font-size:16px; font-weight:700; }
    .skill-module-main b { padding:2px 8px; border-radius:6px; color:#73839a; background:#f3f6fa; font-size:11px; font-weight:500; }
    .skill-module-main > small { display:block; margin-top:5px; color:#8d9aad; font-size:11px; font-weight:400; overflow-wrap:anywhere; }
    .skill-module-status { display:flex; align-items:center; justify-content:flex-end; flex-wrap:wrap; gap:6px; max-width:45%; }
    .skill-module-status > span { border:1px solid #e8edf3; padding:3px 8px; border-radius:6px; color:#7c899b; font-size:11px; font-weight:400; }
    .skill-module-status > .module-published { background:#f0fbf7; border-color:#d9efe5; color:#408e75; }
    .skill-module-status > .module-warning { background:#fff9ee; border-color:#f7e6c8; color:#ac803e; }
    .skill-module-status > .module-selected { background:#eef5ff; border-color:#d9e8ff; color:#4782d7; }
    .skill-module-toggle { flex:0 0 auto; color:#7d8fa8; font-size:12px; font-weight:500; margin-left:8px; }
    .skill-module-group .module-hide { display:none; }
    .skill-module-group[open] > summary .module-show { display:none; }
    .skill-module-group[open] > summary .module-hide { display:inline; }
    .skill-module-group[open] > summary { border-bottom:1px solid #edf1f6; margin-bottom:12px; }
    .skill-module-group > .skill-group-body { padding:0 12px 12px; gap:8px; }
    .skill-module-group > .skill-group-body > .skill-inventory-row { box-shadow:none; border-color:#edf1f6; }
    @media(max-width:900px) { .skill-module-group > summary { flex-wrap:wrap; gap:10px; padding:14px; } .skill-module-status { max-width:none; width:100%; justify-content:flex-start; padding-left:69px; order:5; } .skill-module-toolbar { flex-wrap:wrap; } }
    @media(max-width:600px) { .skill-module-main > strong { font-size:14px; gap:6px; } .skill-module-logo { flex-basis:34px; width:34px; height:34px; font-size:16px; } .skill-module-status { padding-left:53px; } .skill-module-toggle { margin-left:0; } .skill-module-group > .skill-group-body { padding:0 6px 7px; } }
    .project-vis-panel { display: grid; gap: 14px; }
    .project-vis-panel.tab-hidden { display: none; }
    .pv-groups { display: grid; gap: 12px; }
    .pv-adhoc-fields { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; flex: 1 1 100%; padding-top: 8px; }
    .pv-adhoc-fields input { height: 36px; padding: 0 10px; border: 1px solid #d9e0e8; border-radius: 8px; background: #fff; color: var(--ink); font: inherit; font-size: 12px; }
    .pv-adhoc-fields input.pv-path { flex: 1 1 280px; min-width: 200px; }
    .pv-adhoc-fields input.pv-extra { flex: 0 1 160px; min-width: 120px; }
    .pv-skill-row { grid-template-columns: 40px minmax(200px, 1fr) 168px 206px; min-height: 82px; padding: 14px 16px; gap: 16px; }
    .pv-skill-row .skill-inventory-row-icon { grid-column: 1; grid-row: 1; }
    .pv-skill-row .skill-inventory-row-main { grid-column: 2; grid-row: 1; min-width: 0; }
    .pv-skill-row .skill-row-status { grid-column: 3; grid-row: 1; }
    .pv-skill-row .skill-tool-coverage { grid-column: 4; grid-row: 1; padding-bottom: 0; overflow: visible; }
    .pv-skill-badges { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 5px; }
    .tool-icon-button.pv-tool-broken { border-color: #f3c2c7; background: #fff2f3; }
    .tool-icon-button.pv-tool-broken .tool-icon-state { background: #cf3a49; }
    .pv-empty-note { margin: 4px 6px 8px; color: var(--muted); font-size: 12px; }
    @media (max-width: 1040px) {
      .pv-skill-row { grid-template-columns: 36px minmax(0, 1fr) 160px; gap: 12px; }
      .pv-skill-row .skill-tool-coverage { grid-column: 2 / -1; grid-row: 2; border-left: 0; padding-left: 0; }
    }
    @media (max-width: 700px) {
      .pv-skill-row { grid-template-columns: 32px minmax(0, 1fr); gap: 10px; padding: 12px; }
      .pv-skill-row .skill-row-status { grid-column: 2; grid-row: 2; flex-direction: row; flex-wrap: wrap; align-items: center; }
      .pv-skill-row .skill-tool-coverage { grid-column: 1 / -1; grid-row: 3; }
    }
  </style>
</head>
<body>
  <div class="app-shell">
    <aside class="dashboard-sidebar" aria-label="Skill 管理导航">
      <div class="sidebar-brand">
        <div class="sidebar-mark" aria-hidden="true">S</div>
        <div>
          <strong>Skill Sync</strong>
          <span>技能同步工作台</span>
        </div>
      </div>
      <div class="sidebar-section-label">工作区</div>
      <nav class="sidebar-nav">
        <button type="button" class="dashboard-sidebar-link active" data-dashboard-tab="skill-list" onclick="selectDashboardTab('skill-list')">
          <span class="sidebar-nav-icon" aria-hidden="true">▱</span><span>Skill 总览</span><strong id="sidebar-skills-count" class="sidebar-count">-</strong>
        </button>
        <button type="button" class="dashboard-sidebar-link" data-dashboard-tab="projects" onclick="selectDashboardTab('projects')">
          <span class="sidebar-nav-icon" aria-hidden="true">◫</span><span>按项目查看</span><strong id="sidebar-projects-count" class="sidebar-count">-</strong>
        </button>
        <button type="button" class="dashboard-sidebar-link" data-dashboard-tab="next" onclick="selectDashboardTab('next')">
          <span class="sidebar-nav-icon" aria-hidden="true">!</span><span>待处理</span><strong id="sidebar-pending-count" class="sidebar-count alert" hidden>0</strong>
        </button>
        <button type="button" class="dashboard-sidebar-link" data-dashboard-tab="workbench" onclick="selectDashboardTab('workbench')">
          <span class="sidebar-nav-icon" aria-hidden="true">⌘</span><span>本机工具</span><strong id="sidebar-tools-count" class="sidebar-count">-</strong>
        </button>
        <button type="button" class="dashboard-sidebar-link" data-dashboard-tab="tool-setup" onclick="selectDashboardTab('tool-setup')">
          <span class="sidebar-nav-icon" aria-hidden="true">⊕</span><span>初始化 / 引入工具</span>
        </button>
        <button type="button" class="dashboard-sidebar-link" data-dashboard-tab="manual-import" onclick="selectDashboardTab('manual-import')">
          <span class="sidebar-nav-icon" aria-hidden="true">＋</span><span>导入 Skill</span>
        </button>
      </nav>
      <div class="sidebar-section-label">管理中心</div>
      <nav class="sidebar-nav">
        <button type="button" class="dashboard-sidebar-link" data-dashboard-tab="inventory" onclick="selectDashboardTab('inventory')">
          <span class="sidebar-nav-icon" aria-hidden="true">◌</span><span>安装覆盖</span>
        </button>
        <button type="button" class="dashboard-sidebar-link" data-dashboard-tab="other" onclick="selectDashboardTab('other')">
          <span class="sidebar-nav-icon" aria-hidden="true">↻</span><span>同步与设备</span><span id="sidebar-sync-status" class="sidebar-status">读取中</span>
        </button>
      </nav>
      <a class="portal-link" href="http://100.123.208.32:17172/portal">← 报表门户</a>
    </aside>
    <div class="app-page">
      <header class="app-header">
        <div class="brand">
          <h1>Skill 管理</h1>
          <div class="brand-subtitle">在这里查找、安装和整理当前设备的 Skills。</div>
        </div>
        <div class="toolbar">
          <span id="updated">读取中</span>
          <button id="refresh" type="button" title="刷新状态">刷新</button>
        </div>
      </header>
      <main>
    <div id="error" class="error"></div>
    <section id="skills-hub-header" class="skills-hub-header" aria-labelledby="skills-page-title">
      <div class="skills-heading-row">
        <div>
          <div class="eyebrow">SKILL LIBRARY</div>
          <h2 id="skills-page-title">Skill 总览</h2>
          <p id="skills-page-summary">按适用范围、分布位置和工具，找到你需要的 Skill。</p>
        </div>
        <div class="skills-heading-actions">
          <button id="skills-primary-action" type="button" class="primary" onclick="refreshLocalWorkspace()">扫描本机</button>
        </div>
      </div>
      <button id="skills-sync-notice" class="skills-sync-notice" type="button" hidden onclick="selectDashboardTab('next')">
        <span aria-hidden="true">△</span><span id="skills-sync-notice-text">有同步事项需要确认</span><span aria-hidden="true">→</span>
      </button>
    </section>
    <nav class="dashboard-tabs" aria-label="Skill Sync 页面导航">
      <button type="button" class="dashboard-tab-button active" data-dashboard-tab="workbench" onclick="selectDashboardTab('workbench')">工作台</button>
      <button type="button" class="dashboard-tab-button" data-dashboard-tab="next" onclick="selectDashboardTab('next')">推荐下一步</button>
      <button type="button" class="dashboard-tab-button" data-dashboard-tab="skill-list" onclick="selectDashboardTab('skill-list')">查看 skill 列表和安装勾选</button>
      <button type="button" class="dashboard-tab-button" data-dashboard-tab="manual-import" onclick="selectDashboardTab('manual-import')">手动导入 skill（高级）</button>
      <button type="button" class="dashboard-tab-button" data-dashboard-tab="inventory" onclick="selectDashboardTab('inventory')">Skill 清单</button>
      <button type="button" class="dashboard-tab-button" data-dashboard-tab="other" onclick="selectDashboardTab('other')">其他</button>
    </nav>
    <section id="project-visibility-panel" class="project-vis-panel tab-hidden" aria-label="按项目查看可用 Skill">
      <div class="skills-hub-header">
        <div class="skills-heading-row">
          <div>
            <div class="eyebrow">PROJECT VISIBILITY</div>
            <h2>按项目查看</h2>
            <p id="project-vis-summary">读取中</p>
          </div>
          <div class="skills-heading-actions">
            <button id="project-vis-toggle-global" type="button">展开全部继承全局</button>
          </div>
        </div>
      </div>
      <div class="skill-dimensions">
        <fieldset class="skill-dimension">
          <legend>已登记项目</legend>
          <div id="project-vis-pills" class="skill-dimension-options" role="tablist" aria-label="已登记项目"></div>
        </fieldset>
        <fieldset class="skill-dimension">
          <legend>工具挂载</legend>
          <div id="project-vis-cards" class="skill-dimension-options"></div>
        </fieldset>
        <div class="skill-dimension skill-dimension-toolbar">
          <label class="skill-search-field">
            <span aria-hidden="true">⌕</span>
            <input id="project-vis-search" type="search" placeholder="搜索本项目可用 Skill 名称或描述…" />
          </label>
          <details class="skill-more-tools">
            <summary>查看未登记目录</summary>
            <div class="pv-adhoc-fields">
              <input id="project-vis-path" class="pv-path" type="text" placeholder="本机目录路径，如 /Users/mac/workspace/liblibai-monorepo" />
              <input id="project-vis-extra" class="pv-extra" type="text" placeholder="额外目录（如 skills）" />
              <button id="project-vis-inspect" type="button" class="primary">即时查看</button>
            </div>
          </details>
        </div>
        <p id="project-vis-meta" class="skill-dimensions-note">读取中</p>
      </div>
      <div id="project-vis-result-note" class="skill-inventory-result-note"></div>
      <div class="pv-groups">
        <details id="pv-group-project" class="skill-module-group" open>
          <summary>
            <span class="skill-module-logo" aria-hidden="true">P</span>
            <span class="skill-module-main">
              <strong>本项目专属 Skill <b id="project-vis-project-count">0 个</b></strong>
              <small>项目目录内直接发现的 Skill（含 .claude / .agents / .cursor / .qoder 及额外目录）</small>
            </span>
            <span id="project-vis-project-status" class="skill-module-status"></span>
            <span class="skill-module-toggle"><span class="module-show">展开</span><span class="module-hide">收起</span></span>
          </summary>
          <div id="project-vis-project-table" class="skill-group-body"></div>
        </details>
        <details id="pv-group-global" class="skill-module-group" open>
          <summary>
            <span class="skill-module-logo" aria-hidden="true">G</span>
            <span class="skill-module-main">
              <strong><span id="project-vis-global-title">与本项目相关的继承全局 Skill</span> <b id="project-vis-global-count">0 个</b></strong>
              <small>来自用户全局目录，进入该项目时自动继承生效的 Skill</small>
            </span>
            <span id="project-vis-global-status" class="skill-module-status"></span>
            <span class="skill-module-toggle"><span class="module-show">展开</span><span class="module-hide">收起</span></span>
          </summary>
          <div id="project-vis-global-table" class="skill-group-body"></div>
        </details>
        <details id="pv-group-local-only" class="skill-module-group" open>
          <summary>
            <span class="skill-module-logo" aria-hidden="true">L</span>
            <span class="skill-module-main">
              <strong>本机第二正本 local-only/ <b id="project-vis-local-only-count">0 个</b></strong>
              <small id="project-vis-local-only-root">暂不上云，由 sidecar 统一本机扇出到目标工具</small>
            </span>
            <span class="skill-module-status"><span>暂不上云</span></span>
            <span class="skill-module-toggle"><span class="module-show">展开</span><span class="module-hide">收起</span></span>
          </summary>
          <div id="project-vis-local-only" class="skill-group-body"></div>
        </details>
      </div>
    </section>
    <section id="simple-workbench-panel" class="simple-workbench panel" aria-label="Skill 工作台">
      <div class="simple-workbench-head">
        <div class="simple-workbench-head-copy">
          <span id="simple-workbench-eyebrow" class="simple-workbench-eyebrow">当前设备</span>
          <h2 id="simple-workbench-title">读取中</h2>
          <p id="simple-workbench-detail">正在读取本机工具、共享库和其他设备状态。</p>
        </div>
        <button id="simple-workbench-primary-action" class="simple-workbench-primary-action" type="button">查看技能库</button>
      </div>
      <div class="simple-workbench-body">
        <section class="simple-workbench-section" aria-label="技能库">
          <div class="simple-workbench-section-copy">
            <strong>技能库</strong>
            <span>只显示你当前设备能管理的技能。</span>
          </div>
          <div id="simple-workbench-library" class="simple-workbench-summary">读取中</div>
          <div class="simple-workbench-actions">
            <button type="button" onclick="openSimpleWorkbenchLibrary()">浏览 skill</button>
            <button type="button" onclick="openSimpleWorkbenchPublish()">查看可发布</button>
          </div>
        </section>
        <section class="simple-workbench-section" aria-label="本机工具">
          <div class="simple-workbench-section-copy">
            <strong>本机工具</strong>
            <span>点一个工具，只看它已安装的 skill。</span>
          </div>
          <div id="simple-workbench-tools" class="simple-workbench-tool-list">读取中</div>
          <div class="simple-workbench-actions">
            <button type="button" onclick="openSimpleWorkbenchLibrary()">管理安装</button>
          </div>
        </section>
        <section class="simple-workbench-section" aria-label="其他设备">
          <div class="simple-workbench-section-copy">
            <strong>其他设备</strong>
            <span>这里只读展示；操作由对应设备客户端完成。</span>
          </div>
          <div id="simple-workbench-devices" class="simple-workbench-device-list">读取中</div>
          <div class="simple-workbench-actions">
            <button type="button" onclick="openSimpleWorkbenchDevices()">查看设备状态</button>
          </div>
        </section>
      </div>
    </section>
    <section id="simple-action-panel" class="simple-action-panel panel" aria-label="现在建议"></section>
    <section id="conflict-resolution-panel" class="conflict-resolution" hidden aria-label="版本差异处理向导"></section>
    <section id="tool-setup-panel" class="tool-setup-panel panel tab-hidden" aria-labelledby="tool-setup-title">
      <div class="tool-setup-header"><div><span id="tool-setup-device" class="eyebrow">当前设备</span><h2 id="tool-setup-title">初始化 / 引入工具</h2><p id="tool-setup-count">等待读取本机工具</p></div><button type="button" onclick="refreshLocalToolRegistry()">刷新工具</button></div>
      <p class="tool-setup-intro">在这里统一管理当前设备的工具与 Skill 目录。</p>
      <details class="tool-setup-guide">
        <summary>使用说明</summary>
        <dl>
          <div><dt>引入工具</dt><dd>下方列出各工具的 Skill 目录。初始化只创建目录；移出列表会保留已有应用、目录和 Skill。</dd></div>
          <div><dt>安装与移除</dt><dd>在 Skill 列表点击工具图标安装；点击已安装图标可查看该工具的路径、更新或移除。写入前会检查并要求确认。</dd></div>
          <div><dt>发布与同步</dt><dd>在当前设备页发布到仓库，检查通过后确认保存；同步有待确认事项时，进入“待确认”处理。其他设备由对应客户端维护。</dd></div>
        </dl>
      </details>
      <div id="tool-setup-feedback" class="tool-setup-feedback" role="status" hidden></div>
      <div id="tool-setup-grid"></div>
    </section>
    <dialog id="tool-action-dialog" class="tool-action-dialog" aria-labelledby="tool-action-dialog-title"><div class="tool-dialog-header"><h3 id="tool-action-dialog-title"></h3><button type="button" onclick="closeToolActionDialog()" aria-label="关闭工具安装详情">×</button></div><div id="tool-action-dialog-body"></div><div id="tool-action-dialog-actions"></div></dialog>
    <dialog id="skill-install-confirm-dialog" class="tool-action-dialog" aria-labelledby="skill-install-confirm-title">
      <form id="skill-install-confirm-form">
        <div class="tool-dialog-header"><h3 id="skill-install-confirm-title"></h3></div>
        <div id="skill-install-confirm-detail"></div>
        <label id="skill-install-confirm-label" for="skill-install-confirm-word">输入 INSTALL 确认安装</label>
        <input id="skill-install-confirm-word" autocomplete="off" spellcheck="false" placeholder="INSTALL" />
        <div class="tool-install-confirm-actions"><button id="skill-install-confirm-cancel" type="button">取消</button><button id="skill-install-confirm-submit" type="submit" class="primary" disabled>确认安装</button></div>
      </form>
    </dialog>
    <div id="tool-action-toast" class="tool-action-toast" role="status" hidden><button type="button" onclick="this.parentElement.hidden=true" aria-label="关闭操作提示">×</button><strong id="tool-action-toast-title"></strong><p id="tool-action-toast-detail"></p></div>
    <details class="support-drawer tab-mode" open>
      <summary>
        <span class="support-drawer-title">
          <strong>其他操作和详情</strong>
          <span>只有要新增 skill、安装到工具、保存共享库或排查问题时再打开。</span>
        </span>
      </summary>
      <div class="support-drawer-body">
    <details id="easy-workspace" class="easy-workspace panel" aria-label="可选操作">
      <summary class="easy-workspace-head">
        <div class="easy-workspace-title">
          <strong>手动导入 skill（高级）</strong>
          <span>只有导入不在 Skill 清单里的 skill 时才用这里粘贴路径。</span>
        </div>
        <span class="pill green">只操作本机</span>
      </summary>
      <div class="easy-workspace-grid">
        <div class="easy-card">
          <div class="easy-card-label">手动导入（高级）</div>
          <h2>手动导入不在列表里的 skill</h2>
          <p>粘贴一个 skill 文件夹或 SKILL.md 路径，sidecar 会判断能安装到哪些本机工具。日常管理请优先使用 Skill 清单页签。</p>
          <div class="local-skill-manager" aria-label="导入本地 Skill">
            <div class="local-skill-manager-head">
              <div class="local-skill-manager-title">三步添加到本机</div>
              <span id="local-skill-pill" class="pill">待分析</span>
            </div>
            <div class="local-skill-guide" aria-label="新增本地 skill 流程">
              <div id="local-skill-step-pick" class="local-skill-step active"><strong>1</strong><span>粘贴路径<em>目录或 SKILL.md 都可以。</em></span></div>
              <div id="local-skill-step-install" class="local-skill-step"><strong>2</strong><span>安装本机<em>只写当前设备的工具。</em></span></div>
              <div id="local-skill-step-publish" class="local-skill-step"><strong>3</strong><span>保存共享<em>保存前会再次确认。</em></span></div>
            </div>
            <div class="local-skill-input-row">
              <input id="local-skill-path" type="text" value="" placeholder="粘贴 skill 文件夹或 SKILL.md 路径" />
              <button id="local-skill-analyze" type="button" onclick="analyzeLocalSkill()">开始</button>
            </div>
            <div id="local-skill-followup" class="local-skill-followup" hidden aria-label="分析后的下一步">
              <button id="local-skill-install" type="button" onclick="installLocalSkill()" disabled>安装到本机工具</button>
              <button id="local-skill-publish-check" type="button" onclick="publishLocalSkill(false)" disabled>检查共享</button>
              <button id="local-skill-publish" type="button" onclick="publishLocalSkill(true)" disabled>保存到共享库</button>
            </div>
            <div id="local-skill-result" class="local-skill-result">粘贴路径后点“开始”；检查只读，安装和保存都会再次确认。</div>
            <div id="local-skill-next" class="local-skill-next" hidden></div>
            <details id="local-skill-detail" class="local-skill-detail" hidden>
              <summary>查看保存明细</summary>
              <div id="local-skill-detail-body" class="local-skill-detail-body"></div>
            </details>
            <div id="local-skill-tools" class="local-skill-tools"></div>
          </div>
        </div>
      </div>
    </details>
    <details class="skill-inventory-panel panel">
      <summary class="skill-inventory-head">
        <span>
          <strong>Skill 清单</strong>
          <span id="skill-inventory-summary">读取中</span>
        </span>
        <span class="pill green">按 skill 查看</span>
      </summary>
      <div class="skill-inventory-simple">
        <div class="skill-inventory-metric"><strong id="skill-inventory-total">-</strong><span>全部 skill</span></div>
        <div class="skill-inventory-metric"><strong id="skill-inventory-published">-</strong><span>已在共享库</span></div>
        <div class="skill-inventory-metric"><strong id="skill-inventory-unpublished">-</strong><span>本机/设备独有</span></div>
        <div class="skill-inventory-metric"><strong id="skill-inventory-project">-</strong><span>项目级</span></div>
      </div>
      <div class="skill-inventory-client" aria-label="当前客户端操作边界">
        <div class="skill-inventory-client-main">
          <strong id="skill-inventory-current-client-title">当前客户端：本机客户端</strong>
          <span id="skill-inventory-current-client-detail">这里的安装、移除和扫描只通过当前设备的本机助手执行。</span>
        </div>
        <div class="skill-inventory-client-rule">
          <strong>勾选工具</strong>
          <span id="skill-inventory-current-client-tools">只安装到当前客户端的本机工具。</span>
        </div>
        <div class="skill-inventory-client-rule">
          <strong>保存共享库</strong>
          <span>先检查，再输入确认词；不会自动安装到其他设备。</span>
        </div>
        <div class="skill-inventory-client-rule">
          <strong>其他设备</strong>
          <span>OpenClaw、Windows、NAS 只在这里展示状态，由各自客户端执行本机操作。</span>
        </div>
      </div>
      <div class="skill-inventory-note">这里是当前设备的 skill 工作区。先选工作区或在列表里勾选安装/移除；查看路径和状态的实时变更也会在这里展示，路径、保存、废弃等细节放到行内高级详情里。</div>
      <div id="skill-inventory-guide" class="skill-inventory-guide" aria-label="Skill 清单推荐操作"></div>
      <details class="skill-inventory-project-note">
        <summary>项目级 skill 怎么处理</summary>
        <p>项目级 skill 随项目仓维护，不从全局清单一键安装，也不直接保存成公用 skill。需要跨设备使用时，在项目仓的 skills/ 目录和根级 AGENTS.md 里声明，由项目自己的同步策略处理。</p>
      </details>
      <div id="skill-inventory-workbench" class="skill-inventory-workbench" aria-label="本机工作区快捷操作"></div>
      <div id="skill-inventory-tool-overview" class="skill-inventory-tool-overview" aria-label="本机工具覆盖概览"></div>
      <div id="skill-inventory-device-tool-overview" class="skill-inventory-device-tool-overview" aria-label="多设备工具覆盖概览"></div>
      <div id="skill-inventory-triage" class="skill-inventory-triage" aria-label="未共享整理"></div>
      <nav id="skill-location-tabs" class="skill-location-tabs" role="tablist" aria-label="Skill 维护页签"></nav>
      <p id="skill-location-context" class="skill-location-context"></p>
      <section class="skill-inventory-filter-panel" aria-label="搜索和筛选">
        <div class="skills-toolbar-copy">
          <strong>筛选 Skills</strong>
          <span>搜索结果只影响当前列表，不会修改任何目录。</span>
        </div>
        <div id="skill-dimensions" class="skill-dimensions" aria-label="Skill 主要分类">
          <fieldset class="skill-dimension" data-dimension="scope">
            <legend>适用范围</legend>
            <div id="skill-scope-options" class="skill-dimension-options" role="group" aria-label="适用范围分类"></div>
          </fieldset>
          <fieldset class="skill-dimension" data-dimension="ownership">
            <legend>Skill 归属</legend>
            <div id="skill-ownership-options" class="skill-dimension-options" role="group" aria-label="Skill 归属分类"></div>
          </fieldset>
          <fieldset class="skill-dimension" data-dimension="central">
            <legend>发布状态</legend>
            <div id="skill-publication-options" class="skill-dimension-options" role="group" aria-label="发布状态"></div>
            <select id="skill-inventory-central-filter" aria-label="发布状态" hidden>
              <option value="all">全部状态</option>
              <option value="published">已发布</option>
              <option value="unpublished">未发布</option>
              <option value="personal">个人私有</option>
              <option value="marketplace">市场安装</option>
              <option value="tool">工具托管</option>
              <option value="plugin">插件托管</option>
              <option value="changed" selected>已发布 · 本机有差异</option>
              <option value="deprecated">已废弃</option>
              <option value="unknown">状态待确认</option>
            </select>
          </fieldset>
          <fieldset class="skill-dimension" data-dimension="project">
            <legend>所属项目</legend>
            <div id="skill-project-options" class="skill-dimension-options" role="group" aria-label="所属项目分类"></div>
            <select id="skill-inventory-project-filter" aria-label="所属项目" hidden><option value="all">全部项目</option></select>
            <span id="skill-project-note" class="skill-project-note"></span>
          </fieldset>
          <fieldset class="skill-dimension" data-dimension="tool">
            <legend>工具</legend>
            <div id="skill-tool-options" class="skill-dimension-options" role="group" aria-label="工具分类"></div>
          </fieldset>
          <fieldset class="skill-dimension" data-dimension="device-sync">
            <legend>设备与同步</legend>
            <div class="skill-dimension-options">
              <label class="skill-filter-pair"><span>设备</span>
                <select id="skill-inventory-device-filter" aria-label="设备筛选">
                  <option value="all">全部设备</option>
                  <option value="mac">本机设备</option>
                  <option value="oc-vps">OpenClaw (oc-vps)</option>
                  <option value="openclaw">OpenClaw (openclaw)</option>
                  <option value="windows">Windows 设备</option>
                  <option value="gateway">NAS Gateway</option>
                  <option value="none">当前未在任何设备安装</option>
                </select>
              </label>
              <label class="skill-filter-pair"><span>同步状态</span>
                <select id="skill-inventory-sync-filter" aria-label="同步状态">
                  <option value="all">全部同步状态</option>
                  <option value="pending">只看待处理</option>
                  <option value="clean">只看正常</option>
                </select>
              </label>
            </div>
          </fieldset>
          <div class="skill-inventory-filters skill-dimension-toolbar" aria-label="Skill 清单筛选">
            <label class="skill-search-field"><span aria-hidden="true">⌕</span><input id="skill-inventory-search" type="search" placeholder="搜索 Skills…"></label>
            <select id="skill-inventory-sort" aria-label="列表排序">
              <option value="name">名称 A–Z</option>
              <option value="pending">待处理优先</option>
            </select>
            <button id="skill-inventory-reset" type="button">重置筛选</button>
          </div>
          <p class="skill-dimensions-note">同一 Skill 可出现在多个页签 · 绿色为安装记录，蓝色为仓库适用声明 · 按明确声明或已核实来源识别归属，证据不足时待确认</p>
        </div>
        <div hidden>
          <select id="skill-inventory-location-filter" aria-label="分布位置" hidden>
            <option value="repository">仓库</option>
            <option value="local" selected>当前设备本地</option>
            <option value="other">其他设备本地</option>
          </select>
          <select id="skill-inventory-scope-filter" aria-label="Skill 范围" hidden>
            <option value="all">全部范围</option>
            <option value="global">public · 全局公共</option>
            <option value="project">private · 项目私有</option>
            <option value="personal">个人私有</option>
            <option value="device-private">设备私有</option>
          </select>
          <select id="skill-inventory-ownership-filter" aria-label="Skill 归属" hidden>
            <option value="all">全部归属</option><option value="self">自研</option><option value="third-party">三方</option><option value="unknown">归属待确认</option>
          </select>
          <select id="skill-inventory-tool-filter" aria-label="工具" hidden>
            <option value="all">全部工具</option>
            <option value="codex">Codex 已安装</option>
            <option value="claude-code">Claude 已安装</option>
            <option value="cursor">Cursor</option>
            <option value="openclaw">OpenClaw</option>
            <option value="qoder">Qoder 已安装</option>
            <option value="doubao">豆包 已安装</option>
            <option value="workbuddy">WorkBuddy 已安装</option>
            <option value="deepseek-harness">DeepSeek Harness 已安装</option>
            <option value="cc-switch">cc-switch 已安装</option>
            <option value="skillshub">skillshub 已安装</option>
            <option value="mac-none">本机未安装</option>
          </select>
        </div>
      </section>
      <details id="skill-inventory-list-panel" class="skill-inventory-list-panel" open>
        <summary><span>Skills 列表</span><span>点开一项即可查看安装状态</span></summary>
        <div class="skill-inventory-list-body">
          <div id="skill-inventory-active-view" class="skill-inventory-active-view"></div>
          <div id="skill-inventory-result-note" class="skill-inventory-result-note">等待筛选。</div>
          <div id="skill-inventory-bulk-actions" class="skill-inventory-bulk-actions" hidden aria-label="已勾选项批量操作"></div>
          <div id="skill-inventory-list" class="skill-inventory-list"></div>
        </div>
      </details>
    </details>
    <details id="legacy-skillshub-migration-panel" class="panel">
      <summary class="easy-workspace-head">
        <div class="easy-workspace-title">
          <strong>旧 Skillshub 目录迁移</strong>
          <span>由 Mac Agent 上报哪些工具仍依赖旧目录；只有中央仓库已验证一致的 skill 才能解除链接。</span>
        </div>
        <span class="pill">可回滚</span>
      </summary>
      <div class="panel-head">
        <div class="mini-label">这里默认显示 Mac 最近一次上报的结果。旧目录不会删除；在 Mac 本机点“检查”可获取即时扫描。</div>
        <button id="legacy-skillshub-check-button" type="button">检查最新版本</button>
      </div>
      <div id="legacy-skillshub-summary" class="kv"></div>
      <div id="legacy-skillshub-status" class="operator-text">先检查，确认哪些 skill 仍依赖旧目录。</div>
      <div id="legacy-skillshub-actions" class="executor-actions" hidden>
        <button id="legacy-skillshub-migrate-button" type="button" onclick="migrateSelectedLegacySkillshubLinks()" disabled>迁移已选</button>
      </div>
      <table id="legacy-skillshub-table" hidden>
        <thead><tr><th>Skill</th><th>中央仓库</th><th>依赖工具</th><th>下一步</th></tr></thead>
        <tbody id="legacy-skillshub-body"></tbody>
      </table>
      <div id="legacy-skillshub-empty" class="empty">尚未检查旧目录迁移状态。</div>
    </details>
    <details class="quick-status-details">
      <summary>二级详情：状态数字</summary>
      <section class="status-strip" aria-label="状态摘要">
        <div class="status-chip focus-main">
          <div class="status-chip-label">当前状态</div>
          <div class="focus-title"><strong id="strip-blocked">-</strong><span id="strip-health">读取中</span></div>
          <div id="strip-focus-note" class="focus-note">正在读取同步状态。</div>
        </div>
        <div class="status-chip focus-side">
          <div id="strip-action-note" class="focus-side-note">日常操作请用「推荐下一步」和「Skill 清单」；本区只展示状态。</div>
          <div class="focus-metrics" aria-label="同步范围摘要">
            <div class="focus-metric">
              <div class="status-chip-label">本机</div>
              <div id="strip-local" class="status-chip-value">-</div>
            </div>
            <div class="focus-metric">
              <div class="status-chip-label">共享库</div>
              <div id="strip-central" class="status-chip-value">-</div>
            </div>
            <div class="focus-metric">
              <div class="status-chip-label">设备</div>
              <div id="strip-devices" class="status-chip-value">-</div>
            </div>
          </div>
        </div>
      </section>
    </details>
    <details class="advanced-workspace">
      <summary>二级详情：Mac / OpenClaw / 中央库明细</summary>
    <section id="plain-detail-grid" class="plain-detail-grid" aria-label="同步对象概览"></section>
    <details class="technical-workspace">
      <summary>高级：工具目录、版本号、原始队列</summary>
    <section class="workspace-overview" aria-labelledby="workspace-overview-title">
      <div class="workspace-overview-head">
        <span class="overview-title">
          <strong id="workspace-overview-title">高级明细</strong>
          <span id="workspace-overview-summary" class="overview-subtitle">读取中</span>
        </span>
        <span class="pill green">只操作本机</span>
      </div>
      <section class="workbench-grid">
        <div class="panel local-workspace-panel">
          <div class="workspace-eyebrow">可操作 · 只影响当前设备</div>
          <div class="workspace-title">
            <h2>本机操作</h2>
            <span id="local-workspace-pill" class="pill">检查中</span>
          </div>
          <div id="local-workspace-summary" class="workspace-subtitle">正在读取本机工作区。</div>
          <div class="workspace-flow" aria-label="本机操作流程">
            <div class="workspace-step"><strong>1. 扫描</strong><span>读取当前设备上各工具的 skill。</span></div>
            <div class="workspace-step"><strong>2. 检查</strong><span>只看会改什么，不写共享库。</span></div>
            <div class="workspace-step"><strong>3. 保存</strong><span>确认无误后再写入共享库。</span></div>
          </div>
          <div id="local-workspace-action-note" class="local-action-note">扫描/检查/保存已统一到「推荐下一步」与「Skill 清单」；这里只看本机明细。下方仍可重新扫描本机。</div>
          <details class="workspace-secondary">
            <summary>查看数量和工具目录</summary>
            <div class="workspace-metrics">
              <div class="workspace-metric">
                <div id="local-workspace-total" class="workspace-metric-value">-</div>
                <div class="workspace-metric-label">本机 skill</div>
              </div>
              <div class="workspace-metric">
                <div id="local-workspace-blocked" class="workspace-metric-value">-</div>
                <div class="workspace-metric-label">需我确认</div>
              </div>
              <div class="workspace-metric">
                <div id="local-workspace-source" class="workspace-metric-value">-</div>
                <div class="workspace-metric-label">数据来源</div>
              </div>
            </div>
            <div id="local-workspace-tool-summary" class="workspace-tool-summary"></div>
            <div class="local-client-actions" aria-label="本机 skill 管理入口">
              <button type="button" class="primary" onclick="openLocalSkillInventory()">按 skill 管理安装/移除</button>
              <button type="button" onclick="refreshLocalWorkspace()">重新扫描本机</button>
            </div>
            <details class="workspace-tool-details">
              <summary>工具目录明细</summary>
              <div id="local-workspace-tools" class="workspace-tools"></div>
            </details>
          </details>
          <div id="local-workspace-boundary" class="boundary-note"></div>
        </div>
        <div class="panel">
          <div class="readonly-kicker">只读状态 · 不直接编辑</div>
          <div class="workspace-title">
            <h2>共享库状态</h2>
            <span id="central-repository-pill" class="pill">只读</span>
          </div>
          <div id="central-repository-summary" class="workspace-subtitle"></div>
          <div id="central-repository-kv" class="kv"></div>
          <div id="central-repository-boundary" class="boundary-note"></div>
        </div>
        <div class="panel workbench-full">
          <div class="readonly-kicker">其他设备 · 只读观察</div>
          <div class="workspace-title">
            <h2>其他设备状态</h2>
            <span class="pill">只读</span>
          </div>
          <div id="device-map-summary" class="workspace-subtitle"></div>
      <div id="device-map" class="device-map-grid"></div>
        </div>
      </section>
    </section>
    <details id="review-queue-panel" class="review-queue panel" hidden>
      <summary class="review-queue-head-summary">
      <div class="panel-head">
        <div>
          <div id="review-queue-label" class="section-label">需要确认</div>
          <h2 id="review-queue-title">确认清单</h2>
          <div id="review-queue-summary" class="review-queue-summary"></div>
        </div>
        <span id="review-queue-count" class="pill">0</span>
      </div>
      </summary>
      <div id="review-recommendation" class="review-recommendation"></div>
      <div id="review-feedback" class="review-feedback" hidden>
        <strong id="review-feedback-title">等待操作</strong>
        <span id="review-feedback-detail">先检查。</span>
      </div>
      <details class="review-detail-drawer">
        <summary>查看详细清单和技术状态</summary>
        <div id="review-progress" class="review-progress" aria-label="确认处理进度"></div>
        <div id="review-queue" class="review-list"></div>
      </details>
    </details>
    </details>
    </details>
    <details class="secondary-context">
      <summary>二级详情：权限边界和执行细节</summary>
      <div class="secondary-context-body">
    <section class="scope-switchboard" aria-label="Skill 同步分区">
      <div class="scope-card local">
        <div class="scope-card-head">
          <h2>本机操作</h2>
          <span class="pill green">可操作</span>
        </div>
        <div id="scope-local-count" class="scope-card-count">-</div>
        <div id="scope-local-note" class="scope-card-note">只扫描和处理当前浏览器所在设备。</div>
        <div class="scope-card-focus">授权发现本机目录是管理本地 skill 的必要权限；这里的操作只影响当前设备，保存共享也必须你明确确认。扫描/检查/保存已统一到「推荐下一步」与「Skill 清单」。</div>
      </div>
      <div class="scope-readonly-rail" aria-label="共享库和其他设备只读状态">
        <div class="scope-card readonly">
          <div class="scope-card-head">
            <h2>共享库</h2>
            <span class="pill">只读</span>
          </div>
          <div id="scope-central-count" class="scope-card-count">-</div>
          <div id="scope-central-note" class="scope-card-note">共享版本库，只接受你确认后的保存。</div>
        </div>
        <div class="scope-card readonly">
          <div class="scope-card-head">
            <h2>其他设备</h2>
            <span class="pill">只读</span>
          </div>
          <div id="scope-device-count" class="scope-card-count">-</div>
          <div id="scope-device-note" class="scope-card-note">OpenClaw / Windows 自己上报实测状态，Gateway 不远程改设备。</div>
        </div>
      </div>
    </section>
    <section class="decision-console">
      <div id="operator-panel" class="panel decision-status">
        <div class="section-label">当前要做</div>
        <div class="operator-title-row">
          <div id="operator-headline" class="operator-title">读取同步状态中</div>
          <div id="operator-verdict" class="operator-verdict">未知</div>
        </div>
        <div id="operator-next" class="operator-text">等待 sidecar 返回状态。</div>
        <details class="technical-summary">
          <summary>技术摘要</summary>
          <div id="operator-brief" class="operator-brief"></div>
        </details>
      </div>
      <section id="action-guide" class="action-guide panel decision-next" hidden>
        <div class="section-label">下一步</div>
        <div class="panel-head">
          <h2 id="action-guide-title">现在怎么做</h2>
          <span id="action-guide-state" class="pill">未知</span>
        </div>
        <div id="action-guide-summary" class="guide-summary"></div>
        <div id="action-guide-skills" class="guide-skills"></div>
        <div id="action-guide-note" class="guide-note"></div>
        <details class="guide-details">
          <summary>高级：本机助手和执行日志</summary>
          <div id="executor-panel" class="executor-panel" hidden>
            <div class="panel-head">
              <h2>本机助手</h2>
              <span id="executor-pill" class="pill">检查中</span>
            </div>
            <div id="executor-status" class="executor-status">正在检查本机助手。</div>
            <div class="executor-actions">
              <button id="executor-check" type="button" onclick="checkExecutor()">重新检查</button>
            </div>
            <pre id="executor-output" class="executor-output mono"></pre>
          </div>
          <ol id="action-guide-steps" class="guide-steps"></ol>
        </details>
      </section>
      <details class="panel decision-boundary">
        <summary>
          <span class="boundary-title">安全边界</span>
          <span id="operator-path" class="operator-text">-</span>
        </summary>
        <div class="boundary-body">
          <div id="operator-snapshot" class="operator-text mono">-</div>
          <div class="scope-list">
            <div class="scope-line"><strong>本机</strong><span>可扫描、检查、显式保存</span></div>
            <div class="scope-line"><strong>共享库</strong><span>只展示共同版本</span></div>
            <div class="scope-line"><strong>设备</strong><span>只读观察各 Agent 上报状态</span></div>
          </div>
        </div>
      </details>
    </section>
      </div>
    </details>
    <details class="advanced-diagnostics">
      <summary>高级诊断：原始状态、设备、工具、队列明细</summary>
      <div class="advanced-body">
    <section class="status-band">
      <div id="health-card" class="panel health">
        <span class="dot"></span>
        <div>
          <div id="health" class="health-title">未知</div>
          <div id="next-action" class="health-subtitle">等待状态</div>
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">需确认</div>
        <div id="blocked" class="metric-value">-</div>
      </div>
      <div class="metric">
        <div class="metric-label">允许操作</div>
        <div id="allowed" class="metric-value">-</div>
      </div>
      <div class="metric">
        <div class="metric-label">共享技能</div>
        <div id="remote-total" class="metric-value">-</div>
      </div>
      <div class="metric">
        <div class="metric-label">同步轮次</div>
        <div id="cycles" class="metric-value">-</div>
      </div>
    </section>
    <div class="section-title">
      <h2>设备</h2>
      <span class="section-help">当前接入链路：Mac、OpenClaw、Gateway</span>
    </div>
    <section id="devices" class="cards"></section>
    <div id="planned-devices-title" class="section-title">
      <h2>后续接入</h2>
      <span class="section-help">本阶段不作为验收门槛</span>
    </div>
    <section id="planned-devices" class="cards"></section>
    <div class="section-title">
      <h2>工具</h2>
      <span class="section-help">共享库对各工具的目标覆盖，不代表某台设备已安装</span>
    </div>
    <section id="tools" class="cards"></section>
    <div class="section-title">
      <h2>设备工具实测</h2>
      <span class="section-help">由每台已接入设备 Agent 上报真实工具目录</span>
    </div>
    <section id="device-tools"></section>
    <div class="panel">
      <div class="panel-head">
        <h2>skillshub 导入诊断</h2>
        <button id="hub-import-preview-button" type="button">生成预览包</button>
      </div>
      <div id="hub-import-summary" class="kv"></div>
      <div id="hub-import-plan" class="plan-strip"></div>
      <div id="hub-import-preview-status" class="operator-text"></div>
      <div id="hub-import-preview-result" class="kv"></div>
      <table id="hub-import-apply-table" hidden>
        <thead><tr><th>Skill</th><th>操作</th><th>原因</th></tr></thead>
        <tbody id="hub-import-apply-body"></tbody>
      </table>
      <table id="hub-import-table" hidden>
        <thead><tr><th>Skill</th><th>判断</th><th>建议</th><th>来源</th></tr></thead>
        <tbody id="hub-import-body"></tbody>
      </table>
      <div id="hub-import-empty" class="empty">暂无外部可导入项。</div>
    </div>
    <section class="grid">
      <div class="stack">
        <div class="panel">
          <h2>原始确认队列</h2>
          <div id="blocked-empty" class="empty">暂无需要确认项。</div>
          <table id="blocked-table" hidden>
            <thead><tr><th>Skill</th><th>状态</th><th>分类</th><th>版本指纹</th><th>建议 / 下一步</th></tr></thead>
            <tbody id="blocked-body"></tbody>
          </table>
        </div>
        <div class="panel">
          <h2>同步摘要</h2>
          <div id="summary" class="kv"></div>
        </div>
      </div>
      <div class="stack">
        <div class="panel">
          <h2>同步进程</h2>
          <div id="daemon" class="kv"></div>
        </div>
        <div class="panel">
          <h2>设备本地策略</h2>
        <div id="overrides" class="kv"></div>
      </div>
        <div class="panel">
          <h2>设备摘要</h2>
          <div id="operator-devices" class="device-lines"></div>
        </div>
        <div class="panel">
          <h2>产物路径</h2>
          <div id="artifacts" class="kv"></div>
        </div>
      </div>
    </section>
      </div>
    </details>
      </div>
    </details>
      </main>
    </div>
  </div>
  <script>
    const $ = (id) => document.getElementById(id);
    const EXECUTOR_URL = "http://127.0.0.1:18765";
    let currentGuideSkills = [];
    let executorAvailable = false;
    let executorAllowPublish = false;
    let executorAllowLocalWrites = false;
    let executorDeviceId = "mac";
    let executorDeviceName = "本机客户端";
    let lastDryRunSafe = false;
    let lastPublishReceipt = null;
    let executorBusy = false;
    let localWorkspaceFromExecutor = null;
    let localToolRegistry = null;
    let toolRegistryBusy = false;
    let toolRegistryFeedback = {kind:'',message:''};
    let activeToolIconAction = false;
    let lastLocalSkillAnalysis = null;
    let currentSkillInventoryModel = null;
    let currentSkillManagementTab = "local";
    const skillManagementTabFilters = {};
    const SKILL_TAB_FILTER_IDS = ["search", "sort", "central-filter", "scope-filter", "ownership-filter", "project-filter", "tool-filter", "device-filter", "sync-filter"];
    let currentSkillInventoryTriage = "all";
    let currentSkillInventoryQuick = "all";
    let selectedSkillInventoryIds = new Set();
    let openSkillInventoryGroups = new Set();
    let closedSkillInventoryGroups = new Set();
    let recentLocalToolChanges = [];
    let recentSkillRowFeedback = [];
    let activeSkillPublishId = "";
    const pendingSkillPublications = loadPendingSkillPublications();
    let checkingPendingPublications = false;
    let latestSummaryRequest = 0;
    let lastOperationFeedback = null;
    let currentReviewQueueItems = [];
    let legacySkillshubMigrationPreview = null;
    let selectedLegacySkillshubMigrationIds = new Set();
    let focusedReviewSkillId = "";
    let currentReviewQueueIsMobile = window.matchMedia("(max-width: 560px)").matches;
    let reviewDetailsUserOpened = false;
    let reviewTaskResults = {};
    let lastSyncChangedSkillIds = new Set();
    let currentDashboardTab = "skill-list";
    let currentSkillsHubView = "all";
    const SOURCE_CHANGE_DEFERRALS_KEY = "skill-sync-source-change-deferrals-v1";
    let sourceChangeDeferrals = loadSourceChangeDeferrals();
    const text = (value) => value === undefined || value === null || value === "" ? "-" : String(value);
    const pretty = (value) => {
      if (value === undefined || value === null) return "-";
      if (typeof value === "object") return JSON.stringify(value);
      return String(value);
    };
    const row = (key, value) => `<div class="key">${key}</div><div class="value mono">${escapeHtml(pretty(value))}</div>`;
    const pill = (label, kind) => `<span class="pill ${kind || ""}">${escapeHtml(text(label))}</span>`;
    const currentClientId = () => text(executorDeviceId || (localWorkspaceFromExecutor || {}).device_id || "mac") || "mac";
    const currentClientName = () => executorAvailable ? text(executorDeviceName || (localWorkspaceFromExecutor || {}).device_name || "本机客户端") : `${inventoryDeviceLabel(currentClientId())}（最近上报）`;
    const currentClientHelperName = () => `${currentClientName()}助手`;
    const escapeHtml = (value) => String(value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");

    function loadSourceChangeDeferrals() {
      try {
        const raw = window.localStorage.getItem(SOURCE_CHANGE_DEFERRALS_KEY);
        const parsed = raw ? JSON.parse(raw) : {};
        return parsed && typeof parsed === "object" ? parsed : {};
      } catch (err) {
        return {};
      }
    }

    function saveSourceChangeDeferrals() {
      try {
        window.localStorage.setItem(SOURCE_CHANGE_DEFERRALS_KEY, JSON.stringify(sourceChangeDeferrals));
      } catch (err) {
        // Browser storage can be unavailable in private mode; the UI still works without persistence.
      }
    }

    function sourceChangeDeferralKey(item) {
      if (!item) return "";
      return [
        text(item.peer_id || item.peer_name || "unknown-peer"),
        text(item.skill_id || "unknown-skill"),
        text(item.status_action || item.plan_action || "unknown-action"),
        reviewItemVersionToken(item),
      ].join("::");
    }

    function isDeferredSourceChange(item) {
      return reviewIsSourceChangedItem(item) && Boolean(sourceChangeDeferrals[sourceChangeDeferralKey(item)]);
    }

    function nextAction(status) {
      if (status.health === "green") return "当前没有需要审核的同步项。";
      if (status.health === "yellow") return "先处理待确认事项，再决定是否保存到共享库。";
      if (status.health === "red") return "先修复共享库、设备上报或后台服务异常。";
      return "状态暂不可读。";
    }

    function render(status) {
      $("error").style.display = "none";
      const dashboard = status.dashboard || {};
      window.lastDashboard = dashboard;
      const operator = dashboard.operator || {};
      const health = dashboard.health || status.health || "unknown";
      const plan = status.sync_plan || {};
      const snapshot = status.remote_snapshot || {};
      const daemon = status.daemon_state || {};
      const blockedReport = status.blocked_report || {};
      $("health-card").className = `panel health ${health}`;
      $("health").textContent = dashboardHealthLabel({ ...status, health }, dashboard);
      $("next-action").textContent = operator.next_action || nextAction({ ...status, health });
      $("operator-headline").textContent = operator.headline || "同步状态未知";
      $("operator-panel").className = `panel decision-status ${deviceKind(health)}`;
      $("operator-verdict").textContent = operatorVerdict(health, status);
      $("operator-verdict").className = `operator-verdict ${deviceKind(health)}`;
      renderOperatorBrief(dashboard, snapshot);
      renderActionGuide(operator.action_guide || {});
      renderStatusStrip(dashboard, health);
      renderScopeSwitchboard(dashboard);
      renderWorkbench(dashboard);
      renderSimpleWorkbench(dashboard, { ...status, health });
      renderSkillsHubChrome(dashboard);
      $("operator-next").textContent = conciseOperatorNext(dashboard, operator, { ...status, health });
      $("operator-path").textContent = "本机可操作；共享库只接收确认后的保存；其他设备只读。";
      $("operator-snapshot").textContent = `当前共享库版本：${text(operator.snapshot_id)}`;
      $("blocked").textContent = text(dashboard.blocked ?? plan.blocked ?? blockedReport.total);
      $("allowed").textContent = text(plan.allowed);
      $("remote-total").textContent = text(snapshot.total);
      $("cycles").textContent = text(daemon.cycles_run);
      $("updated").textContent = `更新于 ${new Date().toLocaleTimeString()}`;
      renderDevices(Array.isArray(dashboard.devices) ? dashboard.devices : []);
      renderPlannedDevices(Array.isArray(dashboard.planned_devices) ? dashboard.planned_devices : []);
      renderTools(Array.isArray(dashboard.tools) ? dashboard.tools : []);
      renderDeviceTools(Array.isArray(dashboard.device_tools) ? dashboard.device_tools : []);
      renderProjectVisibility(dashboard.project_visibility || {});
      renderHubImport(dashboard.hub_import || {});
      renderLegacySkillshubMigration(dashboard.legacy_skillshub || {});

      const blockedItems = Array.isArray(dashboard.blocked_items) ? dashboard.blocked_items : (Array.isArray(blockedReport.items) ? blockedReport.items : []);
      renderSimpleActionPanel(dashboard, blockedItems);
      renderReviewQueue(blockedItems);
      renderLastPublishReceipt(blockedItems);
      $("blocked-empty").hidden = blockedItems.length > 0;
      $("blocked-table").hidden = blockedItems.length === 0;
      $("blocked-body").innerHTML = blockedItems.map((item) => `
        <tr>
          <td class="mono">${escapeHtml(text(item.peer_name || item.peer_id))} / ${escapeHtml(text(item.skill_id))}</td>
          <td>${escapeHtml(text(item.status_action))}<div class="mini-label">${escapeHtml(text(item.plan_action))}</div></td>
          <td>${escapeHtml(text(item.category))}<div class="mini-label">${escapeHtml(text(item.source))}</div></td>
          <td class="mono">
            <div>base ${shortHash(item.base_hash)}</div>
            <div>local ${shortHash(item.local_hash)}</div>
            <div>remote ${shortHash(item.remote_hash)}</div>
          </td>
          <td>${blockedItemAction(item)}</td>
        </tr>
      `).join("");

      $("summary").innerHTML = [
        row("writer_policy", plan.writer_policy || status.writer_policy),
        row("safe_to_apply", plan.safe_to_apply),
        row("sync_summary", plan.summary),
        row("status_summary", plan.status_summary),
      ].join("");
      $("daemon").innerHTML = [
        row("status", daemon.daemon_status || daemon.status),
        row("target", daemon.target),
        row("daemon_writer_policy", daemon.writer_policy),
        row("stop_on_blocked", daemon.stop_on_blocked),
        row("interval_seconds", daemon.interval_seconds),
        row("updated_at", daemon.updated_at),
        row("last_cycle", daemon.last_cycle),
        row("state_file", daemon.path),
      ].join("");
      const localOverrides = plan.local_overrides || {};
      $("overrides").innerHTML = [
        row("total", localOverrides.total),
        row("skills", localOverrides.skills),
      ].join("");
      renderOperatorDevices(operator.devices || {});
      $("artifacts").innerHTML = [
        row("local_root", status.local_root),
        row("snapshot", snapshot.snapshot_id),
        row("snapshot_path", snapshot.path),
        row("base_record", (status.base_record || {}).path),
        row("blocked_report", blockedReport.path),
      ].join("");
    }

    function deviceKind(health) {
      if (health === "green") return "green";
      if (health === "yellow") return "yellow";
      if (health === "red") return "red";
      return "";
    }

    function dashboardHealthLabel(status, dashboard) {
      const health = status.health || "unknown";
      if (health === "green") return "同步正常";
      if (health === "yellow" && dashboardHasOnlyOrdinaryReview(dashboard)) return "服务正常，普通待审";
      if (health === "yellow" && status.service_health === "green") return "服务正常，有同步提醒";
      if (health === "yellow") return "有同步提醒";
      if (health === "red") return "需要处理";
      return "状态未知";
    }

    function operatorVerdict(health, status) {
      if (health === "green") return "正常";
      if (health === "yellow" && status && dashboardHasOnlyOrdinaryReview(status.dashboard || {})) return "可稍后";
      if (health === "yellow" && status && status.service_health === "green") return "服务正常";
      if (health === "yellow") return "有提醒";
      if (health === "red") return "需要处理";
      return "未知";
    }

    function dashboardHasOnlyOrdinaryReview(dashboard) {
      const items = Array.isArray((dashboard || {}).blocked_items) ? dashboard.blocked_items : [];
      const actionable = items.filter((item) => !isDeferredSourceChange(item));
      return actionable.length > 0 && actionable.every((item) => reviewIsSourceChangedItem(item));
    }

    function renderStatusStrip(dashboard, health) {
      const local = dashboard.local_workspace || {};
      const central = dashboard.central_repository || {};
      const map = dashboard.device_map || {};
      const deviceCount = otherDeviceItems(map.items).length;
      const blockedItems = Array.isArray(dashboard.blocked_items) ? dashboard.blocked_items : [];
      const deferredSourceChangedItems = blockedItems.filter((item) => isDeferredSourceChange(item));
      const actionableItems = blockedItems.filter((item) => !isDeferredSourceChange(item));
      const blocked = blockedItems.length > 0 ? actionableItems.length : Number(dashboard.blocked || 0);
      const breakdown = blockedBreakdown(actionableItems);
      const conflictOnly = blocked > 0 && breakdown.conflict === blocked;
      const sourceChangedItems = actionableItems.filter((item) => reviewIsSourceChangedItem(item));
      const sourceChangedReady = sourceChangedItems.length > 0 && sourceChangedItems.every((item) => {
        const result = reviewTaskResults[reviewItemKey(item)];
        return result && result.publishReady;
      });
      $("strip-health").textContent = blocked > 0
        ? (breakdown.sourceChanged > 0 ? "个普通待审" : (breakdown.conflict === blocked ? "个需要确认" : "个需要处理"))
        : (deferredSourceChangedItems.length > 0 ? "项已搁置" : "同步完成");
      $("strip-blocked").textContent = blocked > 0 ? text(blocked) : (deferredSourceChangedItems.length > 0 ? text(deferredSourceChangedItems.length) : "正常");
      $("strip-local").textContent = text(local.total_skills);
      $("strip-central").textContent = text(central.total_skills);
      $("strip-devices").textContent = text(deviceCount);
      const stripDryRun = $("strip-dry-run");
      if (stripDryRun) {
        stripDryRun.textContent = conflictOnly ? "先看差异" : (breakdown.sourceChanged > 0 ? "检查最新版本" : "检查同步");
        stripDryRun.onclick = conflictOnly ? runFirstConflictPackage : (() => runExecutorAction("dry_run"));
      }
      if (conflictOnly) {
        const names = compactSkillList(blockedItems.map((item) => item.skill_id));
        $("strip-focus-note").textContent = `只剩版本差异：${names}。先看报告，不会自动覆盖。`;
      } else if (breakdown.sourceChanged > 0) {
        const names = compactSkillList(sourceChangedItems.map((item) => item.skill_id));
        $("strip-focus-note").textContent = sourceChangedReady
          ? `检查通过：${names}。下一步保存到共享库。`
          : `服务正常；OpenClaw 有新修改：${names}。这是可稍后处理的普通待审，不影响管理当前设备的 skill。`;
      } else {
        $("strip-focus-note").textContent = blocked > 0
          ? `还有 ${blocked} 件事要你确认。上方会给出唯一推荐按钮。`
          : (deferredSourceChangedItems.length > 0
            ? `当前不用处理；已搁置 ${compactSkillList(deferredSourceChangedItems.map((item) => item.skill_id))} 的首页提醒，可以继续管理本机 skill。`
            : "同步正常。需要导入或更新本机 skill 时，再点扫描本机。");
      }
      const actionNote = $("strip-action-note");
      if (actionNote) {
        actionNote.textContent = conflictOnly
          ? "先看报告，再决定保留哪一版。"
          : (breakdown.sourceChanged > 0
            ? (sourceChangedReady ? "现在可以保存；保存前仍需要确认词。" : "不是故障也不是保存失败；改完后再检查最新版本。")
            : (blocked > 0
            ? "不会自动写入共享库；确认后才会保存。"
            : (deferredSourceChangedItems.length > 0
              ? "搁置不会写入任何位置；需要重新处理时再取消搁置。"
              : "只操作当前设备，本页不会跨设备乱改。")));
      }
    }

    function blockedBreakdown(items) {
      const allItems = Array.isArray(items) ? items : [];
      const sourceChanged = allItems.filter((item) => reviewIsSourceChangedItem(item)).length;
      const publish = reviewPublishItems(allItems).filter((item) => !reviewIsSourceChangedItem(item)).length;
      const conflict = allItems.filter((item) => item.category === "conflict" || item.status_action === "conflict").length;
      const deleteReview = reviewDeleteItems(allItems).length;
      const other = Math.max(allItems.length - publish - sourceChanged - conflict - deleteReview, 0);
      return { publish, sourceChanged, conflict, deleteReview, other };
    }

    function blockedBreakdownText(breakdown) {
      const parts = [];
      if (breakdown.sourceChanged) parts.push(`普通待审 ${breakdown.sourceChanged} 个`);
      if (breakdown.publish) parts.push(`可保存更新 ${breakdown.publish} 个`);
      if (breakdown.conflict) parts.push(`版本差异 ${breakdown.conflict} 个`);
      if (breakdown.deleteReview) parts.push(`删除确认 ${breakdown.deleteReview} 个`);
      if (breakdown.other) parts.push(`其他 ${breakdown.other} 个`);
      return parts.length ? parts.join("，") : "没有确认项";
    }

    function conciseOperatorNext(dashboard, operator, status) {
      const blocked = Number(dashboard.blocked || 0);
      const items = Array.isArray(dashboard.blocked_items) ? dashboard.blocked_items : [];
      const breakdown = blockedBreakdown(items);
      if ((dashboard.health || status.health) === "yellow" && blocked > 0 && breakdown.conflict === blocked) {
        const names = compactSkillList(items.map((item) => item.skill_id));
        return `只剩版本差异：${names}。先看只读差异报告，报告会给出推荐动作。`;
      }
      if ((dashboard.health || status.health) === "yellow" && blocked > 0 && breakdown.sourceChanged > 0) {
        const names = compactSkillList(items.filter((item) => reviewIsSourceChangedItem(item)).map((item) => item.skill_id));
        return `可稍后处理：OpenClaw 有新修改：${names}。不影响本机工作区；改完后点检查最新版本。`;
      }
      if ((dashboard.health || status.health) === "yellow" && blocked > 0) {
        return `先处理 ${blocked} 个待确认事项；检查只预览，确认后再保存到共享库。`;
      }
      return operator.next_action || nextAction(status);
    }

    function conciseGuideSummary(guide) {
      const skills = Array.isArray(guide.skills) ? guide.skills : [];
      if ((guide.title || "") === "OpenClaw 修改可稍后处理") {
        return guide.summary || "可稍后处理：OpenClaw 有新修改；改完后检查最新版本，变化中会自动拒绝写入。";
      }
      if ((guide.state || "") === "yellow" && skills.length > 0) {
        return `重点是 ${skills.length} 个待确认 skill。先看上方推荐动作，再检查。`;
      }
      return guide.summary || "";
    }

    function renderScopeSwitchboard(dashboard) {
      const local = dashboard.local_workspace || {};
      const central = dashboard.central_repository || {};
      const map = dashboard.device_map || {};
      const items = otherDeviceItems(map.items);
      $("scope-local-count").textContent = `${text(local.total_skills)} 个本机 skill`;
      $("scope-central-count").textContent = `${text(central.total_skills)} 个共享 skill`;
      $("scope-device-count").textContent = `${text(items.length)} 台其他设备`;
      $("scope-local-note").textContent = "授权扫描本机目录；操作只影响当前设备。";
      $("scope-central-note").textContent = `共享库保存共同版本；当前 ${text(central.blocked)} 个变更需要你确认。`;
      $("scope-device-note").textContent = "其他设备只展示各自 Agent 上报的实测状态，Gateway 不远程改设备。";
    }

    function statusLabel(value) {
      if (value === "green") return "正常";
      if (value === "yellow") return "有提醒";
      if (value === "red") return "异常";
      if (value === "not_configured") return "未接入";
      if (value === "not_connected") return "未连接";
      if (value === "unknown") return "未知";
      if (value === "local") return "本机可操作";
      if (value === "read_only") return "只读";
      if (value === "remote_read_only") return "远端只读";
      if (value === "planned") return "待接入";
      return text(value || "未知");
    }

    function scopeLabel(value) {
      if (value === "local") return "本机可操作";
      if (value === "read_only") return "只读聚合";
      if (value === "read-only") return "只读";
      if (value === "pull-only") return "只下行";
      if (value === "push-pull") return "双向同步";
      if (value === "remote_read_only") return "远端只读";
      if (value === "planned") return "待接入";
      return text(value || "未知");
    }

    function healthLabel(value) {
      if (value === "green") return "正常";
      if (value === "yellow") return "有提醒";
      if (value === "red") return "异常";
      if (value === "not_configured") return "未接入";
      if (value === "not_connected") return "未连接";
      return text(value || "未知");
    }

    function modeLabel(value) {
      if (value === "dry_run") return "检查";
      if (value === "apply") return "执行";
      if (value === "publish") return "保存";
      if (value === "update_available") return "可更新";
      if (value === "already_in_hub") return "已在 Hub";
      if (value === "importable") return "可导入";
      if (value === "not_compatible") return "暂不兼容";
      return text(value || "未知");
    }

    function statusPillLabel(value) {
      if (value === "online") return "在线";
      if (value === "checking") return "检查中";
      if (value === "analyzing") return "分析中";
      if (value === "ready") return "已就绪";
      if (value === "publishing") return "保存中";
      if (value === "published") return "已保存";
      if (value === "restoring") return "恢复中";
      if (value === "restored") return "已恢复";
      if (value === "installing") return "安装中";
      if (value === "installed") return "已安装";
      if (value === "cancelled") return "已取消";
      if (value === "failed") return "失败";
      if (value === "error") return "错误";
      if (value === "dry-run") return "检查中";
      if (value === "dry-run ok") return "检查通过";
      if (value === "publish ok") return "可保存";
      if (value === "restore check") return "检查恢复";
      if (value === "conflict publish check") return "检查保存";
      if (value === "conflict package") return "生成差异";
      if (value === "needs decision") return "需选择";
      if (value === "needs review") return "需复核";
      if (value === "no changes") return "无变更";
      return modeLabel(value);
    }

    function renderOperatorBrief(dashboard, snapshot) {
      const operator = dashboard.operator || {};
      const devices = Array.isArray(dashboard.devices) ? dashboard.devices : [];
      const planned = Array.isArray(dashboard.planned_devices) ? dashboard.planned_devices : [];
      const active = devices
        .filter((device) => ["gateway", "mac", "oc-vps", "openclaw"].includes(device.id))
        .map((device) => `${text(device.id)}=${text(device.health)}/${text(device.skills)}/${text((device.freshness || {}).label)}`);
      const deferred = planned
        .map((device) => `${text(device.id)}=${text(device.policy || device.health)}`);
      const issue = operator.top_issue || (Array.isArray(dashboard.blocked_items) ? dashboard.blocked_items[0] : null);
      const lines = [
        briefLine("snapshot", `${text(snapshot.snapshot_id)} total=${text(snapshot.total)} blocked=${text(dashboard.blocked)}`),
        briefLine("devices", active.length ? active.join("; ") : "-"),
        briefLine("deferred", deferred.length ? deferred.join("; ") : "-"),
      ];
      if (issue) {
        lines.push(briefLine("issue", topIssueText(issue)));
      }
      $("operator-brief").innerHTML = lines.join("");
    }

    function topIssueText(issue) {
      const peer = issue.peer_name || issue.peer_id || "unknown-peer";
      const skill = issue.skill_id || "unknown-skill";
      const action = issue.status_action || issue.plan_action || "-";
      const category = issue.category || "-";
      return `${peer} / ${skill} ${action} ${category}`;
    }

    function blockedItemAction(item) {
      const action = item.operator_action || item.recommendation || item.reason || "-";
      const command = item.operator_command || "";
      const reason = item.reason || item.recommendation || "";
      return `
        <div class="action-cell">
          <div class="action-primary">${escapeHtml(text(action))}</div>
          ${command ? `<div class="action-command mono">${escapeHtml(command)}</div>` : ""}
          ${reason ? `<div class="mini-label">${escapeHtml(reason)}</div>` : ""}
        </div>
      `;
    }

    function renderSimpleActionPanel(dashboard, items) {
      const panel = $("simple-action-panel");
      if (!panel) return;
      hideConflictResolutionPanel();
      const allItems = Array.isArray(items) ? items : [];
      const deferredSourceChangedItems = allItems.filter((item) => isDeferredSourceChange(item));
      const actionableItems = allItems.filter((item) => !isDeferredSourceChange(item));
      const sourceChangedItems = reviewSourceChangedItems(actionableItems);
      const publishItems = reviewPublishItems(actionableItems);
      const regularPublishItems = publishItems.filter((item) => !reviewIsSourceChangedItem(item));
      const deleteItems = reviewDeleteItems(actionableItems);
      const conflictItems = actionableItems.filter((item) => item.category === "conflict" || item.status_action === "conflict");
      const restoreItems = actionableItems.filter((item) => reviewCanRestoreFromCentral(item));
      const blocked = allItems.length > 0 ? actionableItems.length : Number(dashboard.blocked || 0);
      const breakdown = blockedBreakdown(actionableItems);
      const conflictOnly = blocked > 0 && conflictItems.length === blocked;
      const ordinaryOnly = blocked > 0 && sourceChangedItems.length === blocked;
      const kind = blocked === 0 ? "green" : (ordinaryOnly ? "deferrable" : (conflictOnly ? "version-difference" : "yellow"));
      panel.className = `simple-action-panel panel ${kind}${currentDashboardTab === "next" ? "" : " tab-hidden"}`;
      if (blocked === 0) {
        if (deferredSourceChangedItems.length > 0) {
          const deferredNames = compactSkillList(deferredSourceChangedItems.map((item) => item.skill_id));
          panel.innerHTML = `
            <div class="simple-action-hero">
              <div class="simple-action-plain">
                <div class="simple-action-eyebrow">现在状态</div>
                <div class="simple-action-title">当前不用处理</div>
                <div class="simple-action-summary">${escapeHtml(deferredNames)} 已暂时搁置；这只隐藏当前浏览器首页提醒。你可以继续管理本机 skill。</div>
                ${simpleActionFactsHtml(dashboard, allItems)}
              </div>
              <div class="simple-action-actions single-primary">
                <button type="button" class="primary" onclick="openLocalSkillWorkbench()">管理本机 skill<span>新增、安装、保存共享。</span></button>
              </div>
              ${simpleActionSecondaryHtml("搁置详情留在确认清单里；需要重新处理时再取消搁置。", [
                `<button type="button" onclick="clearSourceChangeDeferrals()">取消搁置</button>`,
                `<button type="button" onclick="openReviewDetails()">查看确认清单</button>`,
              ])}
          </div>
          ${simpleActionFeedbackHtml()}
          <div class="simple-action-done-line"><strong>完成态：</strong>当前没有需要你马上处理的同步事项；搁置不写共享库，也不会改 OpenClaw。OpenClaw 再产生新版本时会重新提醒。</div>
        `;
          setExecutorButtons(executorAvailable);
          return;
        }
        panel.innerHTML = `
          <div class="simple-action-hero">
            <div class="simple-action-plain">
              <div class="simple-action-eyebrow">现在状态</div>
              <div class="simple-action-title">现在不用做任何事</div>
              <div class="simple-action-summary">当前没有需要你处理的同步事项。要新增、安装或整理本机 skill，展开下面的本机工作区即可。</div>
              ${simpleActionFactsHtml(dashboard, allItems)}
            </div>
            <div class="simple-action-actions single-primary">
              <button type="button" class="primary" onclick="openLocalSkillWorkbench()">管理本机 skill<span>新增、安装、保存共享。</span></button>
            </div>
          </div>
          ${simpleActionFeedbackHtml()}
          <div class="simple-action-done-line"><strong>放心：</strong>没有确认前，本页不会自动改其他设备。</div>
        `;
        setExecutorButtons(executorAvailable);
        return;
      }
      const judgmentCount = conflictItems.length + deleteItems.length;
      let title = "有同步事项待处理";
      let summary = "先按右侧主按钮走；细节和原始队列放在“查看详情”里。";
      let primaryActions = `<button type="button" class="primary" onclick="openReviewDetails()">看看要处理什么<span>只打开确认清单，不会写入或删除。</span></button>`;
      let secondaryActions = simpleActionSecondaryHtml("详情留在二级页面，需要时再看。", [
        `<button type="button" onclick="openLocalSkillWorkbench()">管理本机 skill</button>`,
      ]);
      if (conflictItems.length > 0) {
        const item = conflictItems[0];
        const skill = text(item.skill_id || "unknown-skill");
        const peerId = text(item.peer_id || "");
        const reviewKey = reviewItemKey(item);
        title = conflictItems.length === 1 ? `先看版本差异：${skill}` : "先看版本差异";
        summary = "两边都改过。现在只生成只读报告，不会改任何文件。";
        primaryActions = `
          <div class="simple-choice-grid single-choice" aria-label="处理版本差异">
            <button type="button" class="primary conflict-package-button" data-skill-id="${escapeHtml(skill)}" data-peer-id="${escapeHtml(peerId)}" data-review-key="${escapeHtml(reviewKey)}" onclick="generateConflictPackage(this)">生成报告<span>只看差异，不会改文件。</span></button>
          </div>
        `;
      } else if (restoreItems.length > 0) {
        const item = restoreItems[0];
        const skill = text(item.skill_id || "unknown-skill");
        const peerId = text(item.peer_id || "");
        const reviewKey = reviewItemKey(item);
        const restoreTarget = restoreDeviceLabel(item);
        title = restoreItems.length === 1 ? `建议找回：${skill}` : "建议先找回缺失 skill";
        summary = `${restoreTarget} 上少了 skill，共享库里还在。建议先找回来，不删除共享库版本。`;
        primaryActions = `
          <button type="button" class="primary central-restore-button" data-skill-id="${escapeHtml(skill)}" data-peer-id="${escapeHtml(peerId)}" data-review-key="${escapeHtml(reviewKey)}" onclick="restoreCentralSkill(this)">找回到 ${escapeHtml(restoreTarget)}<span>会先检查，再要求确认。</span></button>
        `;
      } else if (sourceChangedItems.length > 0) {
        const sourceChangedNames = compactSkillList(sourceChangedItems.map((item) => item.skill_id));
        const readySourceChangedItems = sourceChangedItems.filter((item) => {
          const result = reviewTaskResults[reviewItemKey(item)];
          return result && result.publishReady;
        });
        const allSourceChangedReady = sourceChangedItems.length > 0 && readySourceChangedItems.length === sourceChangedItems.length;
        title = allSourceChangedReady
          ? (executorAllowPublish ? "可以保存 OpenClaw 更新" : "检查通过，但保存开关未打开")
          : "OpenClaw 修改可稍后处理";
        summary = allSourceChangedReady
          ? (executorAllowPublish
            ? `准备保存 OpenClaw 更新：${sourceChangedNames}。保存前还会要求输入确认词。`
            : `已检查通过：${sourceChangedNames}。当前本机助手只允许检查，不能写共享库。`)
          : `服务正常；OpenClaw 有新版本：${sourceChangedNames}。这是普通待审，可以稍后处理，不影响你继续管理当前设备的 skill。`;
        primaryActions = allSourceChangedReady
          ? (executorAllowPublish ? `
            <button id="simple-publish" type="button" class="primary" onclick="runExecutorAction('publish')" disabled>保存到共享库<span>检查后预览确认再写入。</span></button>
          ` : `
            <button type="button" class="primary" onclick="showPublishGateHelp()">开启保存权限<span>查看怎么开启；不会写共享库。</span></button>
          `)
          : `
            <button type="button" class="primary" onclick="openLocalSkillWorkbench()">继续管理本机 skill<span>新增、安装、保存共享。</span></button>
          `;
        if (!allSourceChangedReady) {
          secondaryActions = simpleActionSecondaryHtml(
            "普通待审可稍后处理，不会阻塞本机工作区；OpenClaw 改完后，到二级确认清单检查最新版本。",
            [
              `<button type="button" onclick="openReviewDetails()">查看待审详情</button>`,
              `<button id="simple-defer-source" type="button" title="只隐藏首页提醒" onclick="deferSourceChangedItems()">先不提醒</button>`,
            ],
          );
        }
      } else if (publishItems.length > 0) {
        const publishNames = compactSkillList(regularPublishItems.map((item) => item.skill_id));
        const readyPublishItems = regularPublishItems.filter((item) => {
          const result = reviewTaskResults[reviewItemKey(item)];
          return result && result.publishReady;
        });
        const allPublishReady = regularPublishItems.length > 0 && readyPublishItems.length === regularPublishItems.length;
        title = allPublishReady ? (executorAllowPublish ? "可以保存更新" : "检查通过，但保存开关未打开") : "先检查更新";
        summary = allPublishReady
          ? (executorAllowPublish
            ? `准备保存：${publishNames}。保存后页面会自动回查。`
            : `已检查通过：${publishNames}。当前本机助手只允许检查，不能写共享库。`)
          : `先检查这批更新：${publishNames}。这一步只看结果，不会写入。检查通过后按钮会变成“保存到共享库”。`;
        primaryActions = allPublishReady
          ? (executorAllowPublish ? `
            <button id="simple-publish" type="button" class="primary" onclick="runExecutorAction('publish')" disabled>保存到共享库<span>检查后预览确认再写入。</span></button>
          ` : `
            <button type="button" class="primary" onclick="showPublishGateHelp()">开启保存权限<span>查看怎么开启；不会写共享库。</span></button>
          `)
          : `
            <button id="simple-dry-run" type="button" class="primary" onclick="runExecutorAction('dry_run')" disabled>检查一下<span>只读，不写入。</span></button>
          `;
      } else if (deleteItems.length > 0) {
        title = "先处理缺失 skill";
        summary = "少掉不等于要删除。默认会保留共享库，先让你决定找回，还是把共享库版本标记下架。";
        primaryActions = `<button type="button" class="primary" onclick="openReviewDetails()">看看少了什么<span>只打开确认清单，不会删除。</span></button>`;
      }
      panel.innerHTML = `
        <div class="simple-action-hero">
          <div class="simple-action-plain">
            <div class="simple-action-eyebrow">推荐下一步</div>
            <div class="simple-action-title">${escapeHtml(title)}</div>
            <div class="simple-action-summary">${escapeHtml(summary)}</div>
            ${simpleActionFactsHtml(dashboard, allItems)}
          </div>
        <div class="simple-action-actions single-primary">
          ${primaryActions}
        </div>
        ${secondaryActions}
        <div id="simple-action-disabled-note" class="simple-action-disabled-note">正在确认当前按钮状态。</div>
      </div>
        ${simpleActionFeedbackHtml()}
        <div id="simple-action-note" class="simple-action-note"><strong>操作边界：</strong>本页直接操作当前设备；共享库只有确认保存才写入；OpenClaw、Windows 和其他设备只展示状态，不会被远程修改。</div>
      `;
      setExecutorButtons(executorAvailable);
    }

    function simpleActionSecondaryHtml(detail, buttons) {
      const body = [
        detail ? `<span>${escapeHtml(text(detail))}</span>` : "",
        ...(Array.isArray(buttons) ? buttons : []),
      ].filter(Boolean).join("");
      if (!body) return "";
      return `
        <details class="simple-action-secondary">
          <summary>其他选项</summary>
          <div class="simple-action-secondary-body">${body}</div>
        </details>
      `;
    }

    function simpleActionFactsHtml(dashboard, items) {
      const local = dashboard.local_workspace || {};
      const central = dashboard.central_repository || {};
      const inventory = dashboard.skill_inventory || {};
      const summary = inventory.summary || {};
      const actionable = Array.isArray(items) ? items.filter((item) => !isDeferredSourceChange(item)) : [];
      const localSkills = local.total_skills ?? summary.installed ?? inventory.total ?? "-";
      const centralSkills = central.total_skills ?? inventory.published ?? "-";
      const pending = actionable.length > 0 ? `${actionable.length} 项` : "无";
      const ordinaryOnly = actionable.length > 0 && actionable.every((item) => reviewIsSourceChangedItem(item));
      const pendingLabel = ordinaryOnly ? "普通待审" : "待办";
      return `
        <div class="simple-action-facts" aria-label="状态概览">
          <div class="simple-action-fact"><strong>${escapeHtml(text(localSkills))}</strong><span>本机 skill</span></div>
          <div class="simple-action-fact"><strong>${escapeHtml(text(centralSkills))}</strong><span>共享库</span></div>
          <div class="simple-action-fact"><strong>${escapeHtml(pending)}</strong><span>${escapeHtml(pendingLabel)}</span></div>
        </div>
      `;
    }

    function simpleActionFeedbackHtml() {
      const feedback = recentOperationFeedback();
      if (!feedback) {
        return `
          <div id="simple-action-feedback" class="simple-action-feedback" hidden>
            <strong id="simple-action-feedback-title">等待操作</strong>
            <span id="simple-action-feedback-detail">选择一个按钮后，这里会显示进度。</span>
          </div>
        `;
      }
      return `
        <div id="simple-action-feedback" class="simple-action-feedback ${escapeHtml(feedback.kind || "")}">
          <strong id="simple-action-feedback-title">${escapeHtml(feedback.title)}</strong>
          <span id="simple-action-feedback-detail">${escapeHtml(feedback.detail)}</span>
        </div>
      `;
    }

    function recentOperationFeedback() {
      if (!lastOperationFeedback) return null;
      const maxAgeMs = 30 * 60 * 1000;
      if (Date.now() - Number(lastOperationFeedback.at || 0) > maxAgeMs) {
        lastOperationFeedback = null;
        return null;
      }
      return lastOperationFeedback;
    }

    function deferSourceChangedItems() {
      const sourceChangedItems = reviewSourceChangedItems(currentReviewQueueItems);
      if (sourceChangedItems.length === 0) {
        setReviewFeedback("yellow", "没有可搁置项", "当前没有 OpenClaw 正在修改的待确认项。");
        return;
      }
      sourceChangedItems.forEach((item) => {
        const key = sourceChangeDeferralKey(item);
        if (key) sourceChangeDeferrals[key] = true;
      });
      saveSourceChangeDeferrals();
      if (window.lastDashboard) {
        renderStatusStrip(window.lastDashboard, window.lastDashboard.health || "yellow");
        renderSimpleActionPanel(window.lastDashboard, currentReviewQueueItems);
      }
      setReviewFeedback(
        "green",
        "已暂时搁置",
        `${compactSkillList(sourceChangedItems.map((item) => item.skill_id))} 暂时不再占用首页；确认清单里仍保留原始状态。`,
      );
    }

    function clearSourceChangeDeferrals() {
      sourceChangeDeferrals = {};
      saveSourceChangeDeferrals();
      if (window.lastDashboard) {
        renderStatusStrip(window.lastDashboard, window.lastDashboard.health || "yellow");
        renderSimpleActionPanel(window.lastDashboard, currentReviewQueueItems);
      }
      setReviewFeedback("yellow", "已取消搁置", "首页会重新显示 OpenClaw 待确认项。");
    }

    function clearSourceChangeDeferral(reviewKey) {
      const item = currentReviewQueueItems.find((candidate) => reviewItemKey(candidate) === reviewKey);
      if (!item) {
        clearSourceChangeDeferrals();
        return;
      }
      const key = sourceChangeDeferralKey(item);
      if (key) delete sourceChangeDeferrals[key];
      saveSourceChangeDeferrals();
      renderReviewQueue(currentReviewQueueItems);
      if (window.lastDashboard) {
        renderStatusStrip(window.lastDashboard, window.lastDashboard.health || "yellow");
        renderSimpleActionPanel(window.lastDashboard, currentReviewQueueItems);
      }
      setReviewFeedback("yellow", "已取消搁置", `${text(item.skill_id)} 会重新显示在首页任务卡。`);
    }

    function runFirstConflictPackage() {
      const button = document.querySelector(".conflict-package-button");
      if (!button) {
        setReviewFeedback("yellow", "还没有可查看的版本差异", "状态已刷新；如果仍有版本差异，上方会出现“推荐：我不确定，先看差异”。");
        refresh(true);
        return;
      }
      button.click();
    }

    function reviewCanRestoreFromCentral(item) {
      if (!item) return false;
      const peerId = text(item.peer_id || "");
      const supportedPeer = peerId === "mac" || peerId === "oc-vps" || peerId === "openclaw";
      return supportedPeer && (
        item.status_action === "local_deleted" ||
        (!item.local_hash && Boolean(item.remote_hash))
      );
    }

    function restoreDeviceLabel(item) {
      const peerId = text((item || {}).peer_id || "");
      if (peerId === "mac") return "Mac";
      if (peerId === "oc-vps" || peerId === "openclaw") return "OpenClaw";
      return text((item || {}).peer_name || "本机");
    }

    function showDecisionExplanation(skillId, detail) {
      setReviewFeedback("yellow", `${skillId} 需要人工确认`, detail);
      openAdvancedDetails();
    }

    function hideConflictResolutionPanel() {
      const panel = $("conflict-resolution-panel");
      if (!panel) return;
      panel.hidden = true;
      panel.innerHTML = "";
    }

    function renderConflictResolutionPanel(skillId, packages) {
      const panel = $("conflict-resolution-panel");
      if (!panel) return;
      const list = Array.isArray(packages) ? packages : [];
      const firstPackage = list.length > 0 ? list[0] : {};
      const packagePath = text(firstPackage.path || "");
      const localHash = shortPlainHash(firstPackage.local_hash);
      const remoteHash = shortPlainHash(firstPackage.remote_hash);
      const baseHash = shortPlainHash(firstPackage.base_hash);
      const review = firstPackage.review || {};
      const localMissing = (review.local || {}).state === "absent";
      const remoteMissing = (review.remote || {}).state === "absent";
      const summary = localMissing && !remoteMissing
        ? "OpenClaw 当前缺失这个 skill，共享库仍有完整版本。推荐先恢复共享库版到 OpenClaw；面板不会一键删除共享库。"
        : (!localMissing && remoteMissing
          ? "共享库缺失这个 skill，OpenClaw 仍有版本。确认 OpenClaw 版正确后，再保存到共享库。"
          : "先看下面三块摘要。下一步不是继续检查，而是判断保留 OpenClaw 版、保留共享库版，还是手动合并。");
      panel.hidden = false;
      panel.innerHTML = `
        <div>
          <div class="simple-action-eyebrow">只读差异报告已生成</div>
          <div class="conflict-resolution-title">${escapeHtml(skillId)} 的报告已生成</div>
          <div class="conflict-resolution-summary">${escapeHtml(summary)}</div>
        </div>
        ${renderConflictRecommendedAction(skillId, review)}
        <div class="conflict-version-grid" aria-label="版本差异摘要">
          ${renderConflictVersionCard(review.local_label || "OpenClaw 版", review.local || {}, localHash)}
          ${renderConflictVersionCard(review.remote_label || "共享库版", review.remote || {}, remoteHash)}
          ${renderConflictVersionCard(review.base_label || "共同基线", review.base || {}, baseHash)}
        </div>
        ${renderConflictChoiceGrid(skillId, review)}
        <details class="conflict-diagnostic">
          <summary>查看诊断路径和版本指纹</summary>
          <div>报告路径：${escapeHtml(packagePath || "未返回路径")}</div>
          <div>OpenClaw 版：${escapeHtml(localHash)} · 共享库版：${escapeHtml(remoteHash)} · 共同基线：${escapeHtml(baseHash)}</div>
        </details>
      `;
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function renderConflictRecommendedAction(skillId, review) {
      const localMissing = (review.local || {}).state === "absent";
      const remoteMissing = (review.remote || {}).state === "absent";
      const escapedSkill = escapeHtml(skillId);
      if (localMissing && !remoteMissing) {
        return `
          <div class="conflict-next-action">
            <div>
              <div class="simple-action-eyebrow">推荐下一步</div>
              <div class="conflict-next-title">恢复共享库版到 OpenClaw</div>
              <div class="conflict-next-copy">报告判断：OpenClaw 当前缺失，共享库仍有完整版本。这一步执行前会再次确认，并备份 OpenClaw 现状。</div>
            </div>
            <button type="button" class="primary central-conflict-restore-button" data-skill-id="${escapedSkill}" onclick="restoreCentralVersionForConflict(this)">恢复共享库版到 OpenClaw</button>
          </div>
        `;
      }
      if (!localMissing && remoteMissing) {
        return `
          <div class="conflict-next-action">
            <div>
              <div class="simple-action-eyebrow">推荐下一步</div>
              <div class="conflict-next-title">保存 OpenClaw 版到共享库</div>
              <div class="conflict-next-copy">报告判断：共享库缺失，OpenClaw 仍有版本。这一步只把这个 skill 保存到共享库，执行前会再次确认。</div>
            </div>
            <button type="button" class="primary openclaw-conflict-publish-button" data-skill-id="${escapedSkill}" onclick="publishOpenclawVersionForConflict(this)">保存 OpenClaw 版</button>
          </div>
        `;
      }
      return `
        <div class="conflict-next-action">
          <div>
            <div class="simple-action-eyebrow">推荐下一步</div>
            <div class="conflict-next-title">先比较三块摘要，再选择版本</div>
            <div class="conflict-next-copy">OpenClaw 和共享库都存在版本。sidecar 不猜哪边正确；先看摘要，再选保存、恢复或手动合并。</div>
          </div>
          <button type="button" onclick="openAdvancedDetails()">查看完整队列</button>
        </div>
      `;
    }

    function renderConflictChoiceGrid(skillId, review) {
      const localMissing = (review.local || {}).state === "absent";
      const remoteMissing = (review.remote || {}).state === "absent";
      const escapedSkill = escapeHtml(skillId);
      if (localMissing && !remoteMissing) {
        return `
          <details class="conflict-alternatives">
            <summary>其他选择和风险说明</summary>
            <div class="conflict-choice-grid">
            <div class="conflict-choice">
              <strong>我确认要下架共享库版</strong>
              <span>这是中心生命周期操作。当前面板只会引导软删除/下架，不会物理删除共享库文件。</span>
              <button type="button" onclick="showDecisionExplanation('${escapedSkill}', '请先确认这个 skill 已废弃；使用共享库标记废弃路径下架。物理删除只允许走中央仓库专门入口。')">查看下架说明</button>
            </div>
            <div class="conflict-choice">
              <strong>我手动处理</strong>
              <span>需要保留部分内容时，先看诊断路径里的只读差异报告，再整理最终版本。</span>
              <button type="button" onclick="explainConflictChoice('${escapedSkill}', 'manual')">打开手动处理说明</button>
            </div>
            </div>
          </details>
        `;
      }
      if (!localMissing && remoteMissing) {
        return `
          <details class="conflict-alternatives">
            <summary>其他选择和风险说明</summary>
            <div class="conflict-choice-grid">
            <div class="conflict-choice">
              <strong>我确认共享库缺失是正确的</strong>
              <span>这是删除/下架决策。当前面板不会自动删除 OpenClaw 本地版本。</span>
              <button type="button" onclick="showDecisionExplanation('${escapedSkill}', '共享库缺失可能代表下架；确认前不要自动删除 OpenClaw 本地版本。')">查看下架说明</button>
            </div>
            <div class="conflict-choice">
              <strong>我手动处理</strong>
              <span>需要保留部分内容时，先看诊断路径里的只读差异报告，再整理最终版本。</span>
              <button type="button" onclick="explainConflictChoice('${escapedSkill}', 'manual')">打开手动处理说明</button>
            </div>
            </div>
          </details>
        `;
      }
      return `
        <details class="conflict-alternatives" open>
          <summary>选择要保留的版本</summary>
          <div class="conflict-choice-grid">
          <div class="conflict-choice">
            <strong>保留 OpenClaw 版</strong>
            <span>OpenClaw 上的是你要的最新版。会写入共享库；执行前会再次确认。</span>
            <button type="button" class="openclaw-conflict-publish-button" data-skill-id="${escapedSkill}" onclick="publishOpenclawVersionForConflict(this)">保存 OpenClaw 版到共享库</button>
          </div>
          <div class="conflict-choice">
            <strong>保留共享库版</strong>
            <span>共享库里的是正确版本。会恢复到 OpenClaw；原 OpenClaw 版本会备份，执行前会再次确认。</span>
            <button type="button" class="central-conflict-restore-button" data-skill-id="${escapedSkill}" onclick="restoreCentralVersionForConflict(this)">恢复共享库版到 OpenClaw</button>
          </div>
          <div class="conflict-choice">
            <strong>我手动合并</strong>
            <span>两边都有内容要保留。先看诊断路径里的只读差异报告，手动合并后再保存最终版本。</span>
            <button type="button" onclick="explainConflictChoice('${escapedSkill}', 'manual')">打开手动合并说明</button>
          </div>
          </div>
        </details>
      `;
    }

    function renderConflictVersionCard(label, summary, hash) {
      const state = text(summary.state || "unknown");
      const title = state === "absent" ? "这个版本缺失" : text(summary.title || "未读取到标题");
      const description = text(summary.description || (state === "absent" ? "没有可对比的文件。" : "未读取到描述。"));
      const files = conflictFilesText(summary);
      return `
        <article class="conflict-version-card">
          <div class="conflict-version-label">${escapeHtml(label)}</div>
          <div class="conflict-version-title">${escapeHtml(title)}</div>
          <div class="conflict-version-desc">${escapeHtml(description)}</div>
          <div class="conflict-version-files">${escapeHtml(files)}<br>版本指纹：${escapeHtml(hash)}</div>
        </article>
      `;
    }

    function conflictFilesText(summary) {
      if (!summary || summary.state === "absent") return "文件：0 个";
      const count = Number(summary.file_count || 0);
      const files = Array.isArray(summary.files) ? summary.files : [];
      if (!files.length) return `文件：${count} 个`;
      const more = summary.has_more_files ? " 等" : "";
      return `文件：${count} 个；${files.slice(0, 4).join("、")}${more}`;
    }

    function shortPlainHash(value) {
      const raw = text(value || "");
      if (!raw) return "-";
      return raw.length > 12 ? raw.slice(0, 12) : raw;
    }

    function explainConflictChoice(skillId, choice) {
      if (choice === "openclaw") {
        setReviewFeedback(
          "yellow",
          `准备保留 OpenClaw 版：${skillId}`,
          "这是保存决策。为了安全，下一步需要确认该 skill 的 OpenClaw 版本；当前按钮不会直接写共享库。",
        );
        openAdvancedDetails();
        return;
      }
      if (choice === "central") {
        setReviewFeedback(
          "yellow",
          `准备保留共享库版：${skillId}`,
          "这是恢复决策。为了安全，下一步需要确认共享库版本正确，再恢复到 OpenClaw；当前按钮不会直接覆盖 OpenClaw。",
        );
        return;
      }
      setReviewFeedback(
        "yellow",
        `手动合并：${skillId}`,
        "打开诊断路径里的只读差异报告，对比 OpenClaw 版和共享库版；合并完成后，把最终版本作为一次明确变更保存。",
      );
    }

    async function confirmSkillWrite(options) {
      const dialog = $('skill-install-confirm-dialog');
      if (!dialog || typeof dialog.showModal !== 'function' || dialog.open) return false;
      const form = $('skill-install-confirm-form');
      const input = $('skill-install-confirm-word');
      const submit = $('skill-install-confirm-submit');
      const cancel = $('skill-install-confirm-cancel');
      const word = String(options.word || 'INSTALL');
      const confirmLabel = options.confirmLabel || '确认安装';
      $('skill-install-confirm-label').textContent = `输入 ${word} ${confirmLabel}`;
      input.placeholder = word;
      submit.textContent = confirmLabel;
      $('skill-install-confirm-title').textContent = options.title || '确认安装';
      const list = (items) => (Array.isArray(items) ? items : []).map((line) => `<li>${escapeHtml(String(line))}</li>`).join('');
      $('skill-install-confirm-detail').innerHTML = `<strong>将会</strong><ul>${list(options.will)}</ul><strong>不会</strong><ul>${list(options.willNot)}</ul>`;
      input.value = '';
      submit.disabled = true;
      return new Promise((resolve) => {
        let settled = false;
        const finish = (accepted) => {
          if (settled) return;
          settled = true;
          form.onsubmit = input.oninput = cancel.onclick = dialog.oncancel = dialog.onclose = null;
          dialog.close();
          resolve(accepted);
        };
        input.oninput = () => { submit.disabled = input.value !== word; };
        form.onsubmit = (event) => {
          event.preventDefault();
          if (input.value === word) finish(true);
        };
        cancel.onclick = () => finish(false);
        dialog.oncancel = (event) => { event.preventDefault(); finish(false); };
        dialog.onclose = () => finish(false);
        dialog.showModal();
        input.focus();
      });
    }

    function confirmProtectedWrite(options) {
      const word = text(options.word || "");
      const title = text(options.title || "确认写入");
      const will = Array.isArray(options.will) ? options.will : [];
      const willNot = Array.isArray(options.willNot) ? options.willNot : [];
      const message = [
        title,
        "",
        "将会：",
        ...will.map((line) => `- ${line}`),
        "",
        "不会：",
        ...willNot.map((line) => `- ${line}`),
        "",
        `确认继续请输入 ${word}`,
        "直接取消或输入其他内容，不会写入。",
      ].join("\n");
      return window.prompt(message) === word;
    }

    async function publishOpenclawVersionForConflict(button) {
      const skillId = button.dataset.skillId || "";
      if (!skillId) return;
      if (!executorAvailable || !executorAllowPublish) {
        setReviewFeedback("yellow", "保存未开启", `保存 OpenClaw 版需要${currentClientHelperName()}在线，并打开保存开关。`);
        return;
      }
      setExecutorButtons(false);
      setExecutorStatus("conflict publish check", `正在检查保存 OpenClaw 版 ${skillId}。`, "yellow");
      setReviewFeedback("yellow", `正在检查 OpenClaw 版：${skillId}`, "检查只读，不会写共享库。");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/openclaw-approved-push-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], allow_conflict_local_wins: true }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_push || Number(dryRunPayload.approved || 0) === 0) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillId}`, "下一步需要你确认写入。确认窗口会列出会发生什么、不会发生什么。");
        if (!confirmProtectedWrite({
          word: "PUBLISH",
          title: `确认保存 OpenClaw 版：${skillId}`,
          will: [
            `把 OpenClaw 上的 ${skillId} 保存为共享库版本。`,
            "只处理这一个 skill。",
            "完成后自动刷新状态，确认项是否清空。",
          ],
          willNot: [
            "不会删除共享库里的其他 skill。",
            `不会修改 ${currentClientName()} 的工具目录。`,
            "不会绕过保存权限。",
          ],
        })) {
          setExecutorStatus("cancelled", "保存 OpenClaw 版已取消。", "yellow");
          setReviewFeedback("yellow", "已取消", "没有写入共享库，版本差异仍保留。");
          return;
        }
        setExecutorStatus("publishing", `正在保存 OpenClaw 版：${skillId}。`, "yellow");
        setReviewFeedback("yellow", `正在保存 OpenClaw 版：${skillId}`, "正在写入共享库；完成后会刷新 OpenClaw 状态。");
        const publishResponse = await fetch(`${EXECUTOR_URL}/api/openclaw-approved-push-publish`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], confirm: "PUBLISH", allow_conflict_local_wins: true }),
        });
        const publishPayload = await publishResponse.json();
        showExecutorOutput(formatExecutorResult(publishPayload));
        if (!publishResponse.ok || !publishPayload.ok || Number(publishPayload.approved || 0) === 0) {
          throw new Error(executorErrorDetail(publishPayload));
        }
        const resolution = await waitForSkillResolution(skillId, "保存 OpenClaw 版");
        if (resolution.done) {
          setExecutorStatus("published", `${skillId} 已按 OpenClaw 版保存到共享库。`, "green");
          setReviewFeedback("green", `${skillId} 已保留 OpenClaw 版`, `版本差异已清空，用了 ${resolution.attempts} 次状态确认。`);
          hideConflictResolutionPanel();
        } else {
          setExecutorStatus("needs decision", `${skillId} 已写入，仍在等待状态确认。`, "yellow");
          setReviewFeedback("yellow", `${skillId} 已写入，但确认项还没清空`, resolution.detail);
        }
      } catch (err) {
        setExecutorStatus("failed", "保存 OpenClaw 版失败，请查看输出。", "red");
        setReviewFeedback("red", "保存 OpenClaw 版失败", String(err));
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function restoreCentralVersionForConflict(button) {
      const skillId = button.dataset.skillId || "";
      if (!skillId) return;
      if (!executorAvailable || !executorAllowLocalWrites) {
        setReviewFeedback("yellow", "恢复未开启", `恢复需要${currentClientHelperName()}在线，并打开本机写入开关。`);
        return;
      }
      setExecutorButtons(false);
      setExecutorStatus("restore check", `正在检查恢复共享库版 ${skillId}。`, "yellow");
      setReviewFeedback("yellow", `正在检查共享库版：${skillId}`, "检查只读，不会写共享库，也不会改 OpenClaw。");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/openclaw-central-restore-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId] }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_restore) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillId}`, "下一步需要你确认写入。确认窗口会列出会发生什么、不会发生什么。");
        if (!confirmProtectedWrite({
          word: "RESTORE",
          title: `确认恢复共享库版：${skillId}`,
          will: [
            `把共享库版本恢复到 OpenClaw 的 ${skillId}。`,
            "执行前保留 OpenClaw 当前目录备份。",
            "完成后自动刷新状态，确认项是否清空。",
          ],
          willNot: [
            "不会删除共享库版本。",
            `不会修改 ${currentClientName()} 的工具目录。`,
            "不会处理其他 skill。",
          ],
        })) {
          setExecutorStatus("cancelled", "恢复共享库版已取消。", "yellow");
          setReviewFeedback("yellow", "已取消", "没有写入 OpenClaw，也没有写入共享库。");
          return;
        }
        setExecutorStatus("restoring", `正在把共享库版恢复到 OpenClaw：${skillId}。`, "yellow");
        setReviewFeedback("yellow", `正在恢复共享库版：${skillId}`, "正在写入 OpenClaw skill 目录；原 OpenClaw 版本会进入备份目录。");
        const restoreResponse = await fetch(`${EXECUTOR_URL}/api/openclaw-central-restore`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], confirm: "RESTORE" }),
        });
        const restorePayload = await restoreResponse.json();
        showExecutorOutput(formatExecutorResult(restorePayload));
        if (!restoreResponse.ok || !restorePayload.ok) {
          throw new Error(executorErrorDetail(restorePayload));
        }
        const resolution = await waitForSkillResolution(skillId, "恢复共享库版");
        if (resolution.done) {
          setExecutorStatus("restored", `${skillId} 已恢复为共享库版本。`, "green");
          setReviewFeedback("green", `${skillId} 已恢复为共享库版`, `版本差异已清空，用了 ${resolution.attempts} 次状态确认。`);
          hideConflictResolutionPanel();
        } else {
          setExecutorStatus("needs decision", `${skillId} 已恢复，仍在等待状态确认。`, "yellow");
          setReviewFeedback("yellow", `${skillId} 已恢复，但确认项还没清空`, resolution.detail);
        }
      } catch (err) {
        setExecutorStatus("failed", "恢复共享库版失败，请查看输出。", "red");
        setReviewFeedback("red", "恢复共享库版失败", String(err));
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function waitForSkillResolution(skillId, actionLabel) {
      const maxAttempts = 4;
      for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
        setExecutorStatus("checking", `${actionLabel}已提交，正在确认状态 ${attempt}/${maxAttempts}。`, "yellow");
        setReviewFeedback("yellow", "正在确认是否完成", `第 ${attempt}/${maxAttempts} 次读取 OpenClaw 上报和 NAS 状态；这一步只读，不会再写入。`);
        await refreshOpenclawPeerStatus();
        await refresh(true);
        const remaining = reviewItemsForSkill(skillId);
        if (remaining.length === 0) {
          return { done: true, attempts: attempt, detail: "确认项已清空。" };
        }
        if (attempt < maxAttempts) {
          await wait(4000);
        }
      }
      const remaining = reviewItemsForSkill(skillId);
      return {
        done: false,
        attempts: maxAttempts,
        detail: remaining.length > 0
          ? `已完成写入请求，但面板仍看到 ${remaining.length} 个相关确认项：${blockedBreakdownText(blockedBreakdown(remaining))}。通常是 OpenClaw 上报还没收敛；稍后点刷新再看。`
          : "已完成写入请求，但状态刷新结果暂时不确定；稍后点刷新再看。",
      };
    }

    async function waitForSkillsResolution(skillIds, actionLabel) {
      const uniqueSkillIds = Array.from(new Set((skillIds || []).filter(Boolean)));
      const maxAttempts = 4;
      for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
        setExecutorStatus("checking", `${actionLabel}已提交，正在确认状态 ${attempt}/${maxAttempts}。`, "yellow");
        setReviewFeedback("yellow", "正在确认结果是否收敛", `第 ${attempt}/${maxAttempts} 次读取 OpenClaw 上报和 NAS 状态；这一步只读，不会再写入。`);
        await refreshOpenclawPeerStatus();
        await refresh(true);
        const remaining = reviewItemsForSkills(uniqueSkillIds);
        if (remaining.length === 0) {
          return { done: true, attempts: attempt, detail: "相关确认项已清空。" };
        }
        if (attempt < maxAttempts) {
          await wait(4000);
        }
      }
      const remaining = reviewItemsForSkills(uniqueSkillIds);
      const names = compactSkillList(remaining.map((item) => item.skill_id));
      return {
        done: false,
        attempts: maxAttempts,
        detail: remaining.length > 0
          ? `已完成写入请求，但面板仍看到 ${remaining.length} 个相关确认项：${names}。`
          : "已完成写入请求，但状态刷新结果暂时不确定。",
      };
    }

    function reviewItemsForSkill(skillId) {
      return currentReviewQueueItems.filter((item) => item.skill_id === skillId);
    }

    function reviewItemsForSkills(skillIds) {
      const ids = new Set((skillIds || []).filter(Boolean));
      return currentReviewQueueItems.filter((item) => ids.has(item.skill_id));
    }

    function wait(ms) {
      return new Promise((resolve) => setTimeout(resolve, ms));
    }

    function selectDashboardTab(tab) {
      currentDashboardTab = tab || "skill-list";
      document.querySelectorAll(".dashboard-tab-button, .dashboard-sidebar-link").forEach((button) => {
        const active = button.dataset.dashboardTab === currentDashboardTab;
        button.classList.toggle("active", active);
        button.setAttribute("aria-selected", active ? "true" : "false");
      });
      const skillsHeader = $("skills-hub-header");
      const showsSkills = currentDashboardTab === "skill-list" || currentDashboardTab === "inventory";
      if (skillsHeader) skillsHeader.classList.toggle("tab-hidden", !showsSkills);
      const support = document.querySelector(".support-drawer");
      if (support) {
        support.open = true;
        support.hidden = ["next", "workbench", "tool-setup", "projects"].includes(currentDashboardTab);
      }
      const projectVis = $("project-visibility-panel");
      if (projectVis) projectVis.classList.toggle("tab-hidden", currentDashboardTab !== "projects");
      const setup = $("tool-setup-panel");
      if (setup) setup.classList.toggle("tab-hidden", currentDashboardTab !== "tool-setup");
      if (currentDashboardTab === "tool-setup") { renderToolSetup(); refreshLocalToolRegistry(); }
      const workbench = $("simple-workbench-panel");
      if (workbench) workbench.classList.toggle("tab-hidden", currentDashboardTab !== "workbench");
      const simple = $("simple-action-panel");
      if (simple) simple.classList.toggle("tab-hidden", currentDashboardTab !== "next");
      const conflict = $("conflict-resolution-panel");
      if (conflict) conflict.classList.toggle("tab-hidden", currentDashboardTab !== "next");
      const easy = $("easy-workspace");
      if (easy) {
        easy.hidden = currentDashboardTab !== "manual-import";
        easy.open = currentDashboardTab === "manual-import";
      }
      const inventory = document.querySelector(".skill-inventory-panel");
      if (inventory) {
        inventory.hidden = !(currentDashboardTab === "inventory" || currentDashboardTab === "skill-list");
        inventory.open = currentDashboardTab === "inventory" || currentDashboardTab === "skill-list";
      }
      const listPanel = $("skill-inventory-list-panel");
      if (listPanel) listPanel.open = showsSkills;
      const otherVisible = currentDashboardTab === "other";
      const legacy = $("legacy-skillshub-migration-panel");
      if (legacy) legacy.hidden = !otherVisible;
      [
        ".quick-status-details",
        ".advanced-workspace",
        ".secondary-context",
        ".advanced-diagnostics",
      ].forEach((selector) => {
        document.querySelectorAll(selector).forEach((node) => {
          node.hidden = !otherVisible;
          if (otherVisible && selector !== ".advanced-diagnostics") node.open = true;
        });
      });
    }

    function selectSkillsHubView(view) {
      const selected = view || "all";
      currentSkillsHubView = selected;
      currentSkillInventoryTriage = selected === "publishable" ? "publishable" : "all";
      currentSkillInventoryQuick = selected === "pending" ? "pending" : "all";
      const central = $("skill-inventory-central-filter");
      const scope = $("skill-inventory-scope-filter");
      const location = $("skill-inventory-location-filter");
      if (location) location.value = ["repository", "local", "other"].includes(selected) ? selected : currentSkillManagementTab;
      const sync = $("skill-inventory-sync-filter");
      if (central) central.value = selected === "publishable" ? "unpublished" : "all";
      if (scope) scope.value = selected === "project" ? "project" : "all";
      if (sync) sync.value = selected === "pending" ? "pending" : "all";
      selectDashboardTab("skill-list");
      renderSkillInventoryFiltered();
      renderSkillsHubChrome(window.lastDashboard || {});
    }

    function renderSkillsHubChrome(dashboard) {
      const model = currentSkillInventoryModel || inventoryWithLiveLocal((dashboard || {}).skill_inventory || {});
      const items = Array.isArray(model.items) ? model.items : [];
      const pending = items.filter((item) => Number(item.pending || 0) > 0).length;
      const publishable = items.filter((item) => unpublishedTriageKind(item) === "publishable").length;
      const project = items.filter((item) => effectiveSkillScope(item) === "project").length;
      const tools = currentDeviceTools().length;
      const blocked = Number((dashboard || {}).blocked || 0);
      const health = (dashboard || {}).health || "unknown";
      const setValue = (id, value) => {
        const target = $(id);
        if (target) target.textContent = text(value);
      };
      setValue("sidebar-skills-count", model.total || items.length);
      renderSkillDimensions(items);
      setValue("sidebar-tools-count", tools);
      setValue("skills-view-all", model.total || items.length);
      setValue("skills-view-pending", pending);
      setValue("skills-view-publishable", publishable);
      setValue("skills-view-project", project);
      const pendingBadge = $("sidebar-pending-count");
      if (pendingBadge) {
        pendingBadge.hidden = blocked <= 0;
        pendingBadge.textContent = text(blocked);
      }
      const syncStatus = $("sidebar-sync-status");
      if (syncStatus) syncStatus.textContent = health === "green" ? "正常" : (health === "yellow" ? "有提醒" : "待检查");
      const pageSummary = $("skills-page-summary");
      if (pageSummary) {
        pageSummary.textContent = items.length > 0
          ? `${items.length} 个 Skill · 仓库与设备分别维护，按归属、项目和工具筛选。`
          : "仓库与设备分别维护，按归属、项目和工具查找 Skill。";
      }
      document.querySelectorAll(".skills-view-tab").forEach((button) => {
        const active = button.dataset.skillsView === currentSkillsHubView;
        button.classList.toggle("active", active);
        button.setAttribute("aria-selected", active ? "true" : "false");
      });
      const notice = $("skills-sync-notice");
      if (notice) {
        notice.hidden = blocked <= 0;
        const noticeText = $("skills-sync-notice-text");
        if (noticeText) noticeText.textContent = `${blocked} 个同步事项需要确认，查看待处理`;
      }
    }

    function renderSimpleWorkbench(dashboard, status) {
      const inventory = currentSkillInventoryModel || inventoryWithLiveLocal(dashboard.skill_inventory || {});
      const items = Array.isArray(inventory.items) ? inventory.items : [];
      const workspace = dashboard.local_workspace || {};
      const blockedItems = Array.isArray(dashboard.blocked_items) ? dashboard.blocked_items : [];
      const pending = blockedItems.filter((item) => !isDeferredSourceChange(item));
      const urgent = pending.filter((item) => !reviewIsSourceChangedItem(item));
      const ordinary = pending.filter((item) => reviewIsSourceChangedItem(item));
      const deviceName = text((localWorkspaceFromExecutor || {}).device_name || workspace.device_name || currentClientName());
      const published = items.filter((item) => text((item.central || {}).state) === "published").length;
      const installed = items.filter((item) => macInstalledToolIds(item).size > 0).length;
      const publishable = items.filter((item) => unpublishedTriageKind(item) === "publishable").length;

      $("simple-workbench-eyebrow").textContent = `当前客户端：${deviceName}`;
      const primary = $("simple-workbench-primary-action");
      if (urgent.length > 0) {
        $("simple-workbench-title").textContent = `有 ${urgent.length} 项需要你确认`;
        $("simple-workbench-detail").textContent = "先查看这些 skill 的差异；确认前不会写入共享库或删除本机内容。";
        primary.textContent = "处理待确认";
        primary.onclick = () => openReviewDetails();
      } else if (ordinary.length > 0) {
        $("simple-workbench-title").textContent = `有 ${ordinary.length} 个其他设备更新`;
        $("simple-workbench-detail").textContent = "这些是普通更新，不影响本机使用；需要时再检查版本差异。";
        primary.textContent = "查看更新";
        primary.onclick = () => openReviewDetails();
      } else if (publishable > 0) {
        $("simple-workbench-title").textContent = `有 ${publishable} 个本机 skill 可发布`;
        $("simple-workbench-detail").textContent = "先在列表里查看来源和范围，再明确保存到中央仓库。";
        primary.textContent = "查看可发布";
        primary.onclick = () => openSimpleWorkbenchPublish();
      } else {
        $("simple-workbench-title").textContent = "当前没有需要处理的同步事项";
        $("simple-workbench-detail").textContent = "可以直接管理本机工具安装，或按需要浏览共享技能库。";
        primary.textContent = "查看技能库";
        primary.onclick = () => openSimpleWorkbenchLibrary();
      }

      $("simple-workbench-library").textContent = `共享库收录 ${published} 个 skill；本机工具已安装 ${installed} 个。${publishable > 0 ? "需要共享本机 skill 时，可查看可发布清单。" : ""}`;
      renderSimpleWorkbenchTools(items, workspace);
      renderSimpleWorkbenchDevices(dashboard.device_map || {});
    }

    function renderSimpleWorkbenchTools(items, workspace) {
      const target = $("simple-workbench-tools");
      if (!target) return;
      const live = localWorkspaceFromExecutor || {};
      const reportedTools = Array.isArray(live.tools) ? live.tools : (Array.isArray(workspace.tools) ? workspace.tools : []);
      const reportedById = new Map(reportedTools.map((tool) => [localWorkspaceToolInventoryId(tool), tool]));
      const rows = skillInventoryLocalInstallTools().map((tool) => {
        const reported = reportedById.get(tool.id) || {};
        const count = (Array.isArray(items) ? items : []).filter((item) => macInstalledToolIds(item).has(tool.id)).length;
        const detected = reported.state === "detected" || reported.installed || Number(reported.skills || 0) > 0;
        return { tool, count, detected };
      }).filter((row) => row.detected || row.count > 0);
      if (rows.length === 0) {
        target.innerHTML = `<span class="simple-workbench-summary">等待本机助手上报可管理工具。</span>`;
        return;
      }
      target.innerHTML = rows.map(({ tool, count }) => `
        <button type="button" class="simple-workbench-tool" onclick="openLocalSkillInventory('${escapeHtml(tool.id)}')" title="查看 ${escapeHtml(tool.label)} 已安装的 skill">
          <span>${escapeHtml(tool.label)}</span><em>${escapeHtml(text(count))} 已安装</em>
        </button>
      `).join("");
    }

    function renderSimpleWorkbenchDevices(deviceMap) {
      const target = $("simple-workbench-devices");
      if (!target) return;
      const currentId = currentClientId();
      const devices = Array.isArray(deviceMap.items) ? deviceMap.items : [];
      const visible = devices.filter((device) => text(device.id) && text(device.id) !== currentId);
      if (visible.length === 0) {
        target.innerHTML = `<span class="simple-workbench-summary">暂无其他设备状态。</span>`;
        return;
      }
      target.innerHTML = visible.map((device) => {
        const freshness = device.freshness && device.freshness.label ? text(device.freshness.label) : plainHealthLabel(device.health);
        return `
          <button type="button" class="simple-workbench-device" onclick="openSimpleWorkbenchDevices()">
            <span>${escapeHtml(simpleWorkbenchDeviceLabel(device))}</span>
            ${pill(freshness, deviceKind(device.health))}
          </button>
        `;
      }).join("");
    }

    function simpleWorkbenchDeviceLabel(device) {
      const id = text((device || {}).id);
      if (id === "oc-vps" || id === "openclaw") return "OpenClaw（oc-vps）";
      if (id === "win" || id === "windows") return "Windows";
      if (id === "gateway") return "NAS";
      return text((device || {}).name || inventoryDeviceLabel(id));
    }

    function openSimpleWorkbenchLibrary() {
      resetSkillInventoryFilters();
      openSkillInventoryListPanel();
    }

    function openSimpleWorkbenchPublish() {
      if (currentSkillInventoryTriage !== "publishable") setSkillInventoryTriage("publishable");
      else openSkillInventoryListPanel();
    }

    function openSimpleWorkbenchDevices() {
      selectDashboardTab("other");
      const target = document.querySelector(".workspace-overview");
      if (target && target.scrollIntoView) target.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function simpleActionStep(index, value) {
      return `
        <li class="simple-action-step">
          <span class="simple-action-index">${escapeHtml(text(index))}</span>
          <span>${escapeHtml(text(value))}</span>
        </li>
      `;
    }

    function simpleActionItem(label, value, detail) {
      return `
        <div class="simple-action-item">
          <span>${escapeHtml(label)}：${escapeHtml(value)}</span>
          <span>${escapeHtml(text(detail))}</span>
        </div>
      `;
    }

    function simpleTaskCard(title, count, detail, actionLabel, action, kind, buttonId) {
      return `
        <div class="simple-task-card">
          <div class="simple-task-head">
            <div class="simple-task-title">${escapeHtml(title)}</div>
            ${pill(`${text(count)} 个`, kind || "")}
          </div>
          <div class="simple-task-detail">${escapeHtml(text(detail))}</div>
          <div class="simple-task-actions">
            <button ${buttonId ? `id="${escapeHtml(buttonId)}"` : ""} type="button" onclick="${escapeHtml(action)}">${escapeHtml(actionLabel)}</button>
          </div>
        </div>
      `;
    }

    function openAdvancedDetails() {
      selectDashboardTab("other");
      const target = document.querySelector(".advanced-workspace");
      if (!target) return;
      target.open = true;
      target.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function openReviewDetails() {
      reviewDetailsUserOpened = true;
      selectDashboardTab("other");
      const advanced = document.querySelector(".advanced-workspace");
      const technical = document.querySelector(".technical-workspace");
      if (advanced) advanced.open = true;
      if (technical) technical.open = true;
      const target = $("review-queue-panel");
      if (!target) return;
      target.open = true;
      target.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function openReviewDetailsForSkill(skillId) {
      focusedReviewSkillId = text(skillId || "");
      openReviewDetails();
      focusReviewSkill(focusedReviewSkillId);
    }

    function focusReviewSkill(skillId) {
      window.setTimeout(() => {
        const cleanSkillId = text(skillId || "");
        document.querySelectorAll(".review-item.focused").forEach((node) => node.classList.remove("focused"));
        const matches = Array.from(document.querySelectorAll(".review-item"))
          .filter((node) => text(node.dataset.reviewSkillId || "") === cleanSkillId);
        matches.forEach((node) => node.classList.add("focused"));
        if (matches[0] && matches[0].scrollIntoView) {
          matches[0].scrollIntoView({ behavior: "smooth", block: "center" });
        }
        if (matches.length > 0) {
          setReviewFeedback("yellow", `${cleanSkillId} 待确认`, "已定位到确认清单；按该项按钮生成报告、检查或恢复。");
        }
      }, 50);
    }

    function showPublishGateHelp(detail) {
      setReviewFeedback(
        "yellow",
        "还不能保存到共享库",
        detail || "本机助手当前只允许检查。需要开启保存权限后，首页才会出现可执行的保存按钮。",
      );
      showExecutorOutput([
        `保存到共享库需要重新安装${currentClientHelperName()}，并显式打开保存权限：`,
        "",
        "SKILL_SYNC_EXECUTOR_ALLOW_PUBLISH=1 scripts/install-operator-executor-launchd.sh",
        "",
        "开启后刷新页面。真正保存前仍会要求输入 PUBLISH。",
      ].join("\n"));
      openTechnicalWorkspace();
    }

    function showLocalSkillPublishGateHelp() {
      setLocalSkillStatus("publish locked", "保存权限未开启；当前不会写共享库。", "yellow");
      if (lastLocalSkillAnalysis) {
        setLocalSkillResult(
          `${lastLocalSkillAnalysis.skill_id}：当前可以先检查共享；保存到共享库需要先开启保存权限。`,
          "下一步：查看开启方法；开启后刷新页面，再点“保存到共享库”。",
        );
      }
      showPublishGateHelp();
    }

    function showInventoryPublishGateHelp(skillId) {
      showPublishGateHelp(`${skillId || "这个 skill"} 当前不会写共享库；开启保存权限后再点保存，仍会先检查并要求输入 PUBLISH。`);
    }

    function showCentralMutationGateHelp(skillId, actionLabel) {
      showPublishGateHelp(`${skillId || "这个 skill"} 当前不会${actionLabel || "修改共享库"}；开启保存权限后再点操作，仍会先检查并要求输入确认词。`);
    }

    function showLocalWriteGateHelp(targetLabel) {
      const target = text(targetLabel || `${currentClientName()} 的工具目录`);
      setReviewFeedback(
        "yellow",
        "还不能写入本机工具",
        `${target} 当前不会被修改；开启本机写入权限后再点操作，仍会先检查并要求确认词。`,
      );
      setExecutorStatus("write locked", "本机写入权限未开启；当前只能扫描和检查。", "yellow");
      showExecutorOutput([
        "安装、移除或恢复到本机工具目录需要本机助手显式允许本机写入：",
        "",
        "scripts/install-operator-executor-launchd.sh",
        "",
        "手动启动时使用：",
        "python3 -m skill_sync_sidecar operator-executor --repo-root /Users/mac/work-ai/skill-sync-sidecar --allow-local-writes",
        "",
        "这只允许当前设备工具目录写入，不会开启共享库保存权限。",
      ].join("\n"));
      openTechnicalWorkspace();
    }

    function openTechnicalWorkspace() {
      selectDashboardTab("other");
      const advanced = document.querySelector(".advanced-workspace");
      const technical = document.querySelector(".technical-workspace");
      if (advanced) advanced.open = true;
      if (technical) {
        technical.open = true;
        technical.scrollIntoView({ behavior: "smooth", block: "start" });
      } else if (advanced) {
        advanced.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }

    function openSupportDrawer() {
      if (currentDashboardTab === "next") selectDashboardTab("other");
      const drawer = document.querySelector(".support-drawer");
      if (drawer) drawer.open = true;
    }

    function openSkillInventoryListPanel() {
      selectDashboardTab("skill-list");
      const panel = $("skill-inventory-list-panel");
      if (panel) panel.open = true;
    }

    function openLocalSkillWorkbench() {
      selectDashboardTab("manual-import");
      const workspace = $("easy-workspace");
      if (workspace) workspace.open = true;
      const inventory = document.querySelector(".skill-inventory-panel");
      if (inventory) inventory.open = true;
      if (currentSkillInventoryQuick === "all") {
        currentSkillInventoryQuick = "local_installable";
      }
      renderSkillInventoryWorkbench((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryFiltered();
      const input = $("local-skill-path");
      const target = input || document.querySelector(".local-skill-manager") || workspace || inventory;
      if (target && target.scrollIntoView) {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      if (input) {
        window.setTimeout(() => input.focus(), 250);
      }
    }

    function openLocalSkillInventory(toolId) {
      selectDashboardTab("skill-list");
      const inventory = document.querySelector(".skill-inventory-panel");
      if (inventory) inventory.open = true;
      currentSkillInventoryQuick = toolId ? "all" : "local_installed";
      currentSkillInventoryTriage = "all";
      $("skill-inventory-search").value = "";
      $("skill-inventory-central-filter").value = "all";
      $("skill-inventory-scope-filter").value = "all";
      $("skill-inventory-sync-filter").value = "all";
      $("skill-inventory-tool-filter").value = toolId || "all";
      renderSkillInventoryWorkbench((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryTriage((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryFiltered();
      openSkillInventoryListPanel();
      const target = $("skill-inventory-list") || inventory;
      if (target && target.scrollIntoView) {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }

    function renderReviewQueue(items) {
      const panel = $("review-queue-panel");
      if (!Array.isArray(items) || items.length === 0) {
        currentReviewQueueItems = [];
        panel.hidden = true;
        return;
      }
      currentReviewQueueItems = items;
      const deleteItems = reviewDeleteItems(items);
      const sourceChangedItems = reviewSourceChangedItems(items);
      const publishItems = reviewPublishItems(items);
      const regularPublishItems = publishItems.filter((item) => !reviewIsSourceChangedItem(item));
      const conflictItems = reviewConflictItems(items);
      const conflictOnly = conflictItems.length > 0 && conflictItems.length === items.length;
      panel.hidden = false;
      if (!reviewDetailsUserOpened) panel.open = false;
      $("review-queue-count").outerHTML = pill(`${items.length} 项`, "yellow").replace("<span", "<span id=\"review-queue-count\"");
      const otherItems = items.filter((item) => !reviewIsDeleteItem(item) && !reviewIsSourceChangedItem(item) && !reviewIsPublishCandidate(item));
      const mobileReview = window.matchMedia("(max-width: 560px)").matches;
      currentReviewQueueIsMobile = mobileReview;
      const scope = reviewQueueScopeInfo(items, conflictOnly);
      $("review-queue-label").textContent = scope.label;
      $("review-queue-title").textContent = scope.title;
      $("review-progress").setAttribute("aria-label", conflictOnly ? "版本差异处理进度" : "确认处理进度");
      $("review-queue-summary").textContent = conflictOnly
        ? `${scope.peerText}：先看差异报告，再决定保留哪一版。`
        : `${scope.peerText}：按下方推荐按钮走；详情可以稍后再看。`;
      renderReviewRecommendation(items);
      renderReviewProgress(items);
      if (conflictOnly) {
        $("review-queue").innerHTML = renderReviewGroup(
          "当前版本差异",
          conflictItems,
          "点“生成只读报告”，报告会把推荐动作放在最上方。",
          "risky"
        );
      } else {
        $("review-queue").innerHTML = [
          renderReviewGroup(
            "待同步：OpenClaw 普通待审",
            sourceChangedItems,
            "这些项是普通待审，不是服务故障；点上方“同步”一次处理，检查后又改过的会自动跳过。",
            "deferrable"
          ),
          renderReviewGroup(
            "待同步：可保存更新",
            regularPublishItems,
            "点上方“同步”一次处理；也可以逐项检查。"
          ),
          renderReviewGroup(
            "需单独处理：版本差异/未知项",
            conflictItems.length ? conflictItems : otherItems,
            "版本差异或未知项先看只读报告，不进入同步。",
            conflictItems.length ? "risky" : ""
          ),
          renderReviewGroup(
            "需单独处理：缺失/删除确认",
            deleteItems,
            "这些不进入同步；当前面板不会删除共享库。",
            "risky"
          ),
        ].filter(Boolean).join("");
      }
      setExecutorButtons(executorAvailable);
    }

    function reviewQueueScopeInfo(items, conflictOnly) {
      const peerNames = [...new Set(items.map((item) => text(item.peer_name || item.peer_id)).filter(Boolean))];
      const peerIds = [...new Set(items.map((item) => text(item.peer_id || item.peer_name)).filter(Boolean))];
      const allOpenClaw = peerIds.length > 0 && peerIds.every((peer) => /openclaw|oc-vps/i.test(peer));
      const allMac = peerIds.length > 0 && peerIds.every((peer) => /^mac$|mac 本机/i.test(peer));
      const peerText = peerNames.join("、") || "其他设备";
      if (allOpenClaw) {
        return {
          label: conflictOnly ? "OpenClaw 版本差异" : "OpenClaw 待确认",
          title: conflictOnly ? "OpenClaw 版本确认" : "OpenClaw 待确认清单",
          peerText,
        };
      }
      if (allMac) {
        return {
          label: conflictOnly ? "本机版本差异" : "本机待确认",
          title: conflictOnly ? "本机版本确认" : "本机待确认清单",
          peerText,
        };
      }
      return {
        label: conflictOnly ? "多设备版本差异" : "多设备待确认",
        title: conflictOnly ? "多设备版本确认" : "多设备待确认清单",
        peerText,
      };
    }

    function renderReviewRecommendation(items) {
      const target = $("review-recommendation");
      if (!target) return;
      const deferredItems = Array.isArray(items) ? items.filter((item) => isDeferredSourceChange(item)) : [];
      const actionableItems = actionableReviewItems(items);
      const deleteItems = reviewDeleteItems(actionableItems);
      const conflictItems = reviewConflictItems(actionableItems);
      const syncSkillIds = publishCandidateSkillIds();
      const syncNames = compactSkillList(syncSkillIds);
      const conflictNames = compactSkillList(conflictItems.map((item) => item.skill_id));
      const deleteNames = compactSkillList(deleteItems.map((item) => item.skill_id));
      const summary = syncSkillIds.length > 0
        ? `待同步：${syncNames}。点“同步”会先检查，确认预览后才写入共享库；不影响本机工作区。`
        : (conflictItems.length > 0
          ? `先处理版本差异：${conflictNames}。生成只读报告后再决定保留哪一版。`
          : (deleteItems.length > 0
            ? `确认缺失项是恢复还是删除：${deleteNames}。默认保留共享库，不会自动删除。`
            : `已暂时搁置：${compactSkillList(deferredItems.map((item) => item.skill_id))}。当前不用处理；需要重新处理时再取消搁置。`));
      const syncActionLabel = !executorAvailable
        ? "等待本机助手"
        : (syncSkillIds.length === 0
          ? "没有可同步的 skill"
          : (!executorAllowPublish
            ? `检查 ${syncSkillIds.length} 个（保存权限未开启）`
            : `同步 ${syncSkillIds.length} 个 skill`));
      const syncSteps = syncSkillIds.length === 0
        ? "同步按钮只处理蓝色“待同步”项；版本冲突和缺失确认需要在下方清单单独处理。"
        : (!executorAllowPublish
          ? "保存权限未开启：点击只会检查，不会写入共享库。需要重新安装本机助手并打开保存开关。"
          : "点“同步”后：1. 自动检查（只读）；2. 弹出预览，列出要写入和跳过的 skill；3. 确认后只写入预览里的版本。");
      const skipNote = "检查后 OpenClaw 又改过的 skill 会标成橙色“仍在修改”并跳过，其余照常写入；改完后再点同步即可。";
      const exclusionNote = conflictItems.length || deleteItems.length
        ? `不进入同步：${[conflictItems.length ? `版本冲突 ${conflictNames}` : "", deleteItems.length ? `缺失确认 ${deleteNames}` : ""].filter(Boolean).join("；")}。`
        : "";
      target.innerHTML = `
        <div class="review-recommendation-title">下一步</div>
        <div class="review-recommendation-summary">
          ${escapeHtml(summary)}
        </div>
        ${reviewSyncListHtml(items)}
        <div class="review-recommendation-actions">
          <button id="review-sync-all" type="button" class="primary" onclick="runExecutorAction('sync')" disabled>${escapeHtml(syncActionLabel)}</button>
        </div>
        <details class="review-recommendation-detail">
          <summary>同步会做什么</summary>
          <div>${escapeHtml(syncSteps)}</div>
          <div>${escapeHtml(skipNote)}</div>
          ${exclusionNote ? `<div>${escapeHtml(exclusionNote)}</div>` : ""}
        </details>
      `;
    }

    function renderReviewGroup(title, groupItems, note, kind) {
      if (!Array.isArray(groupItems) || groupItems.length === 0) return "";
      const className = ["review-group", kind || ""].filter(Boolean).join(" ");
      return `
        <section class="${escapeHtml(className)}">
          <div class="review-group-title">${escapeHtml(title)} (${groupItems.length})</div>
          <div class="review-group-note">${escapeHtml(note)}</div>
          ${groupItems.map((item) => renderReviewItem(item)).join("")}
        </section>
      `;
    }

    function renderReviewItem(item) {
      const command = item.operator_command || "";
      const reviewKey = reviewItemKey(item);
      const deferred = isDeferredSourceChange(item);
      const skillId = text(item.skill_id);
      const focused = focusedReviewSkillId && skillId === focusedReviewSkillId;
      const className = ["review-item", reviewItemClass(item), focused ? "focused" : ""].filter(Boolean).join(" ");
      return `
        <div class="${escapeHtml(className)}" data-review-skill-id="${escapeHtml(skillId)}" data-review-key="${escapeHtml(reviewKey)}">
          <div>
            <div class="review-skill">${escapeHtml(skillId)}</div>
            <div class="review-source">${escapeHtml(text(item.peer_name || item.peer_id))}</div>
            <div class="review-meta">
              <span class="review-meta-item">${escapeHtml(reviewSourceText(item))}</span>
              <span class="review-meta-item">${escapeHtml(reviewCategoryText(item))}</span>
              <span class="review-meta-item">${escapeHtml(reviewRiskText(item))}</span>
              ${deferred ? `<span class="review-meta-item">首页已搁置</span>` : ""}
            </div>
          </div>
          <div>
            <div class="review-action">${escapeHtml(reviewActionText(item))}</div>
            <div class="review-next-step">${escapeHtml(reviewNextStepText(item))}</div>
            <div class="review-decision">${reviewDecisionHtml(item)}</div>
            <div class="review-result">${pill(reviewResultText(item), reviewResultKind(item))}</div>
            ${deferred ? `
              <div class="review-deferred-note">
                <strong>首页已暂时搁置</strong>
                这只影响当前浏览器首页；确认清单仍保留原始待处理项。OpenClaw 出现新版本时会重新提醒。
              </div>
            ` : ""}
            ${command ? `
              <details class="review-command">
                <summary>查看检查命令</summary>
                <div class="command-row">
                  <pre class="guide-command mono"><code>${escapeHtml(command)}</code></pre>
                  <button type="button" class="copy-button" data-command="${escapeHtml(command)}" onclick="copyCommand(this)">复制</button>
                </div>
              </details>
            ` : ""}
          </div>
          <div class="review-controls">
            ${pill(deferred ? "首页已搁置" : reviewStatusText(item), reviewStatusKind(item, deferred))}
            <button
              type="button"
              class="review-dry-run-button"
              data-skill-id="${escapeHtml(text(item.skill_id))}"
              data-review-key="${escapeHtml(reviewKey)}"
              data-review-action="${escapeHtml(reviewControlAction(item))}"
              data-deferred="${deferred ? "true" : "false"}"
              onclick="runExecutorActionForSkill(this.dataset.skillId, this.dataset.reviewKey)"
              disabled>${escapeHtml(reviewControlLabel(item))}</button>
            ${deferred ? `
              <button
                type="button"
                class="review-clear-deferral-button"
                data-review-key="${escapeHtml(reviewKey)}"
                onclick="clearSourceChangeDeferral(this.dataset.reviewKey)">取消搁置</button>
            ` : ""}
          </div>
        </div>
      `;
    }

    function renderReviewProgress(items) {
      const actionableItems = actionableReviewItems(items);
      const publishableItems = reviewPublishItems(actionableItems);
      const publishableTotal = publishableItems.length;
      const checked = publishableItems.filter((item) => reviewTaskResults[reviewItemKey(item)]).length;
      const publishReady = publishableItems.filter((item) => {
        const result = reviewTaskResults[reviewItemKey(item)];
        return result && result.publishReady;
      }).length;
      const deleteTotal = actionableItems.filter((item) => reviewIsDeleteItem(item)).length;
      const conflictTotal = reviewConflictItems(actionableItems).length;
      const executorState = executorAvailable ? "已连接" : "未连接";
      const executorKind = executorAvailable ? "green" : "yellow";
      if (conflictTotal > 0) {
        $("review-progress").innerHTML = [
          reviewStage("1", "生成只读报告", `${conflictTotal} 个版本差异`, "yellow", "只读取 OpenClaw 和共享库，不写入。"),
          reviewStage("2", "按推荐处理", "报告给出建议", "yellow", "推荐动作会显示在报告最上方。"),
        reviewStage("3", "自动确认结果", "写入后回查", executorKind, executorAvailable ? "完成后自动刷新状态，确认项是否清空。" : `需要${currentClientHelperName()}在线。`),
        ].join("");
        return;
      }
      const dryRunKind = checked > 0 ? "green" : "yellow";
      const publishKind = publishReady > 0 ? "green" : "yellow";
      const publishNote = deleteTotal > 0
        ? `${deleteTotal} 个删除项不会自动保存；需恢复缺失设备或单独确认删除。`
        : "检查后弹出预览，确认后才写入；检查后又改过的 skill 会跳过。";
      $("review-progress").innerHTML = [
        reviewStage("1", "连接本机助手", executorState, executorKind, executorAvailable ? "可以直接在面板检查。" : `先确认${currentClientHelperName()}在线。`),
        reviewStage("2", "自动检查", `${checked}/${publishableTotal} 已检查`, dryRunKind, publishableTotal > 0 ? "点同步时自动检查，只读，不会写共享库。" : "当前没有待同步项。"),
        reviewStage("3", conflictTotal > 0 ? "版本确认" : "保存共享库", conflictTotal > 0 ? `${conflictTotal} 个需选择` : `${publishReady}/${publishableTotal} 可保存`, conflictTotal > 0 ? "yellow" : publishKind, conflictTotal > 0 ? "先生成只读差异报告，再按推荐处理。" : publishNote),
      ].join("");
    }

    function allReviewPublishCandidatesReady() {
      const publishableItems = reviewPublishItems(actionableReviewItems(currentReviewQueueItems));
      if (publishableItems.length === 0) return false;
      return publishableItems.every((item) => {
        const result = reviewTaskResults[reviewItemKey(item)];
        return result && result.publishReady;
      });
    }

    function publishCandidateSkillIds() {
      const skillIds = reviewPublishItems(actionableReviewItems(currentReviewQueueItems))
        .map((item) => text(item.skill_id))
        .filter(Boolean);
      return [...new Set(skillIds)];
    }

    function currentActionSkillIds() {
      const queueSkillIds = publishCandidateSkillIds();
      if (queueSkillIds.length > 0) return queueSkillIds;
      return [...new Set((currentGuideSkills || []).map((skillId) => text(skillId)).filter(Boolean))];
    }

    function renderLastPublishReceipt(items) {
      if (!lastPublishReceipt || executorBusy) return;
      const publishedSkills = Array.isArray(lastPublishReceipt.skill_ids) ? lastPublishReceipt.skill_ids : [];
      if (publishedSkills.length === 0) return;
      const allItems = Array.isArray(items) ? items : [];
      const relatedRemaining = allItems.filter((item) => publishedSkills.includes(text(item.skill_id)));
      const unrelatedRemaining = allItems.filter((item) => !publishedSkills.includes(text(item.skill_id)));
      const publishedNames = compactSkillList(publishedSkills);
      if (relatedRemaining.length === 0 && allItems.length === 0) {
        setReviewFeedback("green", "刚刚保存完成", `已保存 ${publishedNames}；当前没有确认项。`);
      } else if (relatedRemaining.length === 0) {
        setReviewFeedback(
          "yellow",
          "保存完成，还有其他提醒",
          `已保存 ${publishedNames}；剩余 ${unrelatedRemaining.length} 个是其他或新检测到的确认项：${compactSkillList(unrelatedRemaining.map((item) => item.skill_id))}。这不是同一批保存失败。`,
        );
      } else {
        const result = publishRemainingFeedback(publishedNames, relatedRemaining);
        setReviewFeedback("yellow", result.title, result.detail);
      }
    }

    function publishRemainingFeedback(publishedNames, relatedRemaining) {
      const sourceChanged = relatedRemaining.filter((item) => reviewIsSourceChangedItem(item));
      if (sourceChanged.length > 0) {
        return {
          title: "保存完成，OpenClaw 又有新修改",
          detail: `已保存 ${publishedNames}；但 OpenClaw 又上报了新版本：${compactSkillList(sourceChanged.map((item) => item.skill_id))}。这不是保存失败；改完后点“检查最新版本”。`,
        };
      }
      return {
        title: "保存写入成功，等待设备上报",
        detail: `已保存 ${publishedNames}；仍看到 ${relatedRemaining.length} 个相关确认项：${blockedBreakdownText(blockedBreakdown(relatedRemaining))}。通常是设备上报还没刷新，稍后点刷新再看。`,
      };
    }

    function reviewDeleteItems(items) {
      return Array.isArray(items) ? items.filter((item) => reviewIsDeleteItem(item)) : [];
    }

    function actionableReviewItems(items) {
      return Array.isArray(items) ? items.filter((item) => !isDeferredSourceChange(item)) : [];
    }

    function reviewSourceChangedItems(items) {
      return Array.isArray(items) ? items.filter((item) => reviewIsSourceChangedItem(item)) : [];
    }

    function reviewPublishItems(items) {
      return Array.isArray(items) ? items.filter((item) => reviewIsPublishCandidate(item)) : [];
    }

    function reviewConflictItems(items) {
      return Array.isArray(items) ? items.filter((item) => item.category === "conflict" || item.status_action === "conflict") : [];
    }

    function compactSkillList(names) {
      const cleanNames = Array.isArray(names) ? names.map((name) => text(name)).filter(Boolean) : [];
      if (cleanNames.length === 0) return "无";
      const visible = cleanNames.slice(0, 3);
      const hidden = cleanNames.length - visible.length;
      return hidden > 0 ? `${visible.join("、")} 等 ${cleanNames.length} 个` : visible.join("、");
    }

    const REVIEW_SYNC_STATES = {
      pending: { order: 0, severity: 2, label: "待同步", title: "OpenClaw 有新版本；点同步会检查并写入共享库" },
      ready: { order: 1, severity: 1, label: "检查通过", title: "已检查通过；点同步确认后写入共享库" },
      changed: { order: 2, severity: 3, label: "仍在修改", title: "检查后 OpenClaw 又改过；上次同步已跳过，改完后再同步" },
      conflict: { order: 3, severity: 5, label: "版本冲突", title: "两边都改过；同步按钮不处理，需先看差异报告" },
      delete: { order: 4, severity: 4, label: "缺失确认", title: "需要决定恢复还是下架；同步按钮不处理" },
      deferred: { order: 5, severity: 0, label: "已搁置", title: "首页已搁置；不进入同步" },
    };
    const REVIEW_SYNC_DEFERRED_VISIBLE = 3;

    function reviewSyncState(item) {
      if (isDeferredSourceChange(item)) return "deferred";
      if (item.category === "conflict" || item.status_action === "conflict") return "conflict";
      if (reviewIsDeleteItem(item)) return "delete";
      const result = reviewTaskResults[reviewItemKey(item)];
      if (result && result.publishReady) return "ready";
      if (lastSyncChangedSkillIds.has(text(item.skill_id))) return "changed";
      return "pending";
    }

    function reviewSyncListHtml(items) {
      const bySkill = new Map();
      (Array.isArray(items) ? items : []).forEach((item) => {
        const skillId = text(item && item.skill_id);
        if (!skillId) return;
        const state = reviewSyncState(item);
        const current = bySkill.get(skillId);
        if (!current || REVIEW_SYNC_STATES[state].severity > REVIEW_SYNC_STATES[current].severity) bySkill.set(skillId, state);
      });
      if (bySkill.size === 0) return "";
      const entries = [...bySkill.entries()].sort((a, b) =>
        (REVIEW_SYNC_STATES[a[1]].order - REVIEW_SYNC_STATES[b[1]].order) || a[0].localeCompare(b[0]));
      const counts = {};
      entries.forEach(([, state]) => { counts[state] = (counts[state] || 0) + 1; });
      const countText = Object.keys(REVIEW_SYNC_STATES)
        .filter((state) => counts[state])
        .map((state) => `${REVIEW_SYNC_STATES[state].label} ${counts[state]}`)
        .join(" · ");
      const deferredEntries = entries.filter(([, state]) => state === "deferred");
      const hiddenDeferred = Math.max(deferredEntries.length - REVIEW_SYNC_DEFERRED_VISIBLE, 0);
      const visible = hiddenDeferred > 0 ? entries.slice(0, entries.length - hiddenDeferred) : entries;
      return `
        <div class="review-targets" aria-label="同步清单">
          <div class="review-targets-label">同步清单：${escapeHtml(countText)}</div>
          <div class="review-target-list">
            ${visible.map(([name, state]) => `
              <span class="review-target-chip sync-${escapeHtml(state)}" title="${escapeHtml(REVIEW_SYNC_STATES[state].title)}">
                <span class="review-target-chip-state">${escapeHtml(REVIEW_SYNC_STATES[state].label)}</span>${escapeHtml(name)}
              </span>`).join("")}
            ${hiddenDeferred > 0 ? `<span class="review-target-chip sync-deferred">另 ${escapeHtml(text(hiddenDeferred))} 个已搁置</span>` : ""}
          </div>
        </div>
      `;
    }

    function reviewStage(index, title, status, kind, note) {
      return `
        <div class="review-stage">
          <div class="review-stage-title">${escapeHtml(index)}. ${escapeHtml(title)} ${pill(status, kind)}</div>
          <div class="review-stage-note">${escapeHtml(note)}</div>
        </div>
      `;
    }

    function setReviewFeedback(kind, title, detail) {
      if (activeToolIconAction) showToolActionToast(kind, title, detail);
      if (shouldRememberOperationFeedback(kind, title)) {
        lastOperationFeedback = { kind, title, detail, at: Date.now() };
      }
      const feedback = $("review-feedback");
      if (feedback) {
        feedback.hidden = false;
        feedback.className = `review-feedback ${kind || ""}`;
        $("review-feedback-title").textContent = title;
        $("review-feedback-detail").textContent = detail;
      }
      const simpleFeedback = $("simple-action-feedback");
      if (simpleFeedback) {
        simpleFeedback.hidden = false;
        simpleFeedback.className = `simple-action-feedback ${kind || ""}`;
        $("simple-action-feedback-title").textContent = title;
        $("simple-action-feedback-detail").textContent = detail;
      }
    }

    function shouldRememberOperationFeedback(kind, title) {
      const cleanTitle = text(title);
      if (!cleanTitle || /^正在/.test(cleanTitle)) return false;
      if (kind === "green") {
        return /检查通过|保存完成|本次保存已完成|已保存|已安装|已从|已恢复|已标记|已恢复可用|状态已刷新/.test(cleanTitle);
      }
      if (kind === "yellow") {
        return /保存完成|没有写入|已拒绝|仍在修改|还有其他提醒|等待设备上报|状态刷新失败|当前没有可保存更新|保存开关未打开|还不能保存|已取消|需要复核/.test(cleanTitle);
      }
      if (kind === "red") {
        return /失败|调用失败|执行失败/.test(cleanTitle);
      }
      return false;
    }

    function setButtonLabel(button, label, subtext) {
      if (!button) return;
      button.innerHTML = `${escapeHtml(label)}${subtext ? `<span>${escapeHtml(subtext)}</span>` : ""}`;
    }

    function primaryButtonText(button, fallback) {
      if (!button) return fallback || "按钮";
      for (const node of button.childNodes) {
        if (node.nodeType === Node.TEXT_NODE) {
          const value = text(node.textContent);
          if (value) return value;
        }
      }
      return fallback || text(button.textContent || "按钮");
    }

    function updateReviewTaskResult(itemOrSkillId, result) {
      const key = typeof itemOrSkillId === "object" ? reviewItemKey(itemOrSkillId) : String(itemOrSkillId || "");
      if (!key) return;
      reviewTaskResults = { ...reviewTaskResults, [key]: result };
      renderReviewQueue(currentReviewQueueItems);
      rerenderTopActionPanel();
    }

    function rerenderTopActionPanel() {
      if (window.lastDashboard) {
        renderStatusStrip(window.lastDashboard, window.lastDashboard.health || "yellow");
        renderSimpleActionPanel(window.lastDashboard, currentReviewQueueItems);
      }
    }

    function reviewResultText(item) {
      const result = reviewTaskResults[reviewItemKey(item)];
      return result ? result.label : "等待检查";
    }

    function reviewResultKind(item) {
      const result = reviewTaskResults[reviewItemKey(item)];
      return result ? result.kind : "yellow";
    }

    function rerenderReviewQueueIfViewportModeChanged() {
      const mobileReview = window.matchMedia("(max-width: 560px)").matches;
      if (mobileReview === currentReviewQueueIsMobile) return;
      renderReviewQueue(currentReviewQueueItems);
    }

    function reviewActionText(item) {
      if (reviewIsSourceChangedItem(item)) return "OpenClaw 有新修改，可稍后处理。";
      if (reviewIsDeleteItem(item) && item.status_action === "local_deleted") return `${restoreDeviceLabel(item)} 缺失，共享库仍保留。`;
      if (reviewIsDeleteItem(item) && item.status_action === "remote_deleted") return "共享库已删除，本机仍保留。";
      if (item.category === "conflict") return "版本不一致，先看只读报告。";
      if (item.status_action === "local_new") return "远端新增，先检查。";
      if (item.status_action === "push_new") return "新 skill 待保存。";
      if (item.status_action === "push") return "已有 skill 待更新。";
      return item.operator_action || item.recommendation || item.reason || "查看高级诊断里的建议动作。";
    }

    function reviewSourceText(item) {
      const peer = item.peer_name || item.peer_id || "未知设备";
      return `来源 ${text(peer)}`;
    }

    function reviewCategoryText(item) {
      if (reviewIsSourceChangedItem(item)) return "普通待审";
      if (item.category === "writer_policy") return "需要显式保存";
      if (item.category === "conflict") return "版本差异";
      if (reviewIsDeleteItem(item)) return "删除确认";
      return text(item.category || item.status_action || "需确认");
    }

    function reviewRiskText(item) {
      if (reviewIsSourceChangedItem(item)) return "不阻塞";
      if (item.category === "conflict") return "高风险";
      if (reviewIsDeleteItem(item)) return "高风险";
      if (item.status_action === "push_new" || item.status_action === "local_new") return "中风险";
      if (item.status_action === "push") return "低风险";
      return "需确认";
    }

    function reviewNextStepText(item) {
      if (reviewIsSourceChangedItem(item)) return "下一步：可稍后处理；继续管理本机 skill，OpenClaw 改完后再检查最新版本。";
      if (item.category === "conflict") return "下一步：先生成只读差异报告，再按推荐恢复、保存或手动处理。";
      if (item.status_action === "local_deleted") return `下一步：决定是恢复到 ${restoreDeviceLabel(item)}，还是在共享库标记下架/软删除。`;
      if (item.status_action === "remote_deleted") return "下一步：决定是保留本机并重新保存，还是按中央仓库专门流程处理。";
      if (reviewIsDeleteItem(item)) return "下一步：确认恢复或下架意图；当前面板不会物理删除共享库文件。";
      if (item.status_action === "push_new" || item.status_action === "local_new") return "下一步：检查内容和目标工具，确认后再保存。";
      if (item.status_action === "push") return "下一步：检查差异，通过后再保存到共享库。";
      return "下一步：查看检查输出和高级诊断。";
    }

    function reviewStatusText(item) {
      if (reviewIsSourceChangedItem(item)) return "可稍后";
      if (item.status_action === "local_deleted") return `${restoreDeviceLabel(item)} 缺失`;
      if (item.status_action === "remote_deleted") return "共享库缺失";
      if (item.status_action === "local_new") return "新增";
      if (item.status_action === "push_new") return "新保存";
      if (item.status_action === "push") return "更新";
      if (item.category === "conflict") return "版本差异";
      return statusLabel(item.status_action || item.category || "需确认");
    }

    function reviewStatusKind(item, deferred) {
      if (deferred) return "green";
      if (reviewIsSourceChangedItem(item)) return "green";
      return "yellow";
    }

    function reviewItemClass(item) {
      if (reviewIsSourceChangedItem(item)) return "deferrable";
      if (reviewIsDeleteItem(item) || item.category === "conflict" || item.status_action === "conflict") return "risky";
      return "";
    }

    function reviewIsDeleteItem(item) {
      return item && (
        item.category === "delete" ||
        item.category === "delete_review" ||
        item.status_action === "local_deleted" ||
        item.status_action === "remote_deleted"
      );
    }

    function reviewIsSourceChangedItem(item) {
      return item && item.operator_state === "source_changed";
    }

    function reviewIsPublishCandidate(item) {
      return item && !reviewIsDeleteItem(item) && item.category !== "conflict" && item.status_action !== "conflict";
    }

    function reviewItemKey(item) {
      if (!item) return "";
      return [
        text(item.peer_id || item.peer_name || "unknown-peer"),
        text(item.skill_id || "unknown-skill"),
        text(item.category || "unknown-category"),
        text(item.status_action || item.plan_action || "unknown-action"),
        reviewItemVersionToken(item),
      ].join("::");
    }

    function reviewItemVersionToken(item) {
      if (!item) return "unknown-version";
      const parts = [
        item.local_hash,
        item.remote_hash,
        item.base_hash,
        item.source_hash,
      ].map((value) => text(value || ""));
      const known = parts.filter((value) => value && value !== "-");
      return known.length ? known.join("/") : "unknown-version";
    }

    function reviewDecisionHtml(item) {
      if (item.status_action === "local_deleted") {
        return `<strong>需要你决定</strong>如果这是误删，先从共享库/备份恢复到 ${escapeHtml(restoreDeviceLabel(item))}；如果确实废弃，在共享库标记下架/软删除。当前按钮不会物理删除共享库文件。`;
      }
      if (item.status_action === "remote_deleted") {
        return `<strong>需要你决定</strong>如果本机版本还要保留，把它作为本机变更重新保存；确需物理删除只走中央仓库专门入口。`;
      }
      if (item.category === "conflict") {
        return `<strong>需要确认版本</strong>不能一键保存；先查看只读差异报告，再按推荐恢复、保存或手动处理。`;
      }
      if (reviewIsSourceChangedItem(item)) {
        const result = reviewTaskResults[reviewItemKey(item)];
        if (result && result.publishReady) {
          return `<strong>已通过检查</strong>如果 OpenClaw 已停止修改，点上方“同步”写入共享库。`;
        }
        return `<strong>可重新检查</strong>这不是上次保存失败；OpenClaw 又产生了新版本。改完后点检查最新版本。`;
      }
      if (item.status_action === "push" || item.status_action === "push_new" || item.status_action === "local_new") {
        const result = reviewTaskResults[reviewItemKey(item)];
        if (result && result.publishReady) {
          return `<strong>已通过检查</strong>点上方“同步”，预览确认后写入共享库。`;
        }
        return `<strong>待同步</strong>点上方“同步”会先检查，预览确认后写入共享库。`;
      }
      return `<strong>待判断</strong>先查看高级诊断里的状态、原因和建议动作。`;
    }

    function reviewControlAction(item) {
      if (reviewIsDeleteItem(item)) return "delete-review";
      if (item.category === "conflict") return "conflict-review";
      return "检查";
    }

    function reviewControlLabel(item) {
      if (isDeferredSourceChange(item)) return "先取消搁置";
      if (reviewIsDeleteItem(item) && reviewCanRestoreFromCentral(item)) return `找回到 ${restoreDeviceLabel(item)}`;
      if (reviewIsDeleteItem(item)) return "看处理方式";
      if (item.category === "conflict") return "看差异";
      const result = reviewTaskResults[reviewItemKey(item)];
      if (result && result.publishReady) return "重新检查";
      return "检查";
    }

    function renderActionGuide(guide) {
      const panel = $("action-guide");
      if (!guide || !guide.title) {
        panel.hidden = true;
        return;
      }
      panel.hidden = false;
      const state = guide.state || "unknown";
      panel.className = `action-guide panel decision-next ${deviceKind(state)}`;
      $("action-guide-title").textContent = guide.title || "现在怎么做";
      $("action-guide-state").outerHTML = pill(statusLabel(state), deviceKind(state)).replace("<span", "<span id=\"action-guide-state\"");
      $("action-guide-summary").textContent = conciseGuideSummary(guide);
      const skills = Array.isArray(guide.skills) ? guide.skills : [];
      currentGuideSkills = skills;
      lastDryRunSafe = false;
      $("action-guide-skills").innerHTML = renderSkillChips(skills);
      const steps = Array.isArray(guide.steps) ? guide.steps : [];
      $("action-guide-steps").innerHTML = steps.map((step, index) => {
        const command = step.command || "";
        return `
          <li class="guide-step">
            <div class="step-index">${index + 1}</div>
            <div>
              <div class="step-title">${escapeHtml(text(step.title))}</div>
              <div class="step-detail">${escapeHtml(text(step.detail))}</div>
              ${command ? `
                <details class="command-detail">
                  <summary>查看命令</summary>
                  <div class="command-row">
                    <pre class="guide-command mono"><code>${escapeHtml(command)}</code></pre>
                    <button type="button" class="copy-button" data-command="${escapeHtml(command)}" onclick="copyCommand(this)">复制</button>
                  </div>
                </details>
              ` : ""}
            </div>
          </li>
        `;
      }).join("");
      $("action-guide-note").textContent = guide.note || "";
      renderExecutorPanel(guide);
    }

    function renderSkillChips(skills) {
      if (!Array.isArray(skills) || skills.length === 0) return "";
      const visible = skills.slice(0, 3);
      const hidden = skills.length - visible.length;
      const chips = visible
        .map((skill) => `<span class="skill-chip">${escapeHtml(text(skill))}</span>`)
        .join("");
      const more = hidden > 0 ? `<span class="skill-more">另 ${hidden} 个，见确认清单</span>` : "";
      return `<div class="skill-chip-row" aria-label="涉及 skill">${chips}${more}</div>`;
    }

    async function copyCommand(button) {
      const command = button.dataset.command || "";
      if (!command) return;
      try {
        await navigator.clipboard.writeText(command);
        button.textContent = "已复制";
        setTimeout(() => { button.textContent = "复制"; }, 1200);
      } catch (err) {
        button.textContent = "手动复制";
        setTimeout(() => { button.textContent = "复制"; }, 1600);
      }
    }

    function renderExecutorPanel(guide) {
      const panel = $("executor-panel");
      const skills = Array.isArray(guide.skills) ? guide.skills : [];
      if (!skills.length || guide.state !== "yellow") {
        panel.hidden = true;
        return;
      }
      panel.hidden = false;
      $("executor-output").style.display = "none";
      setExecutorStatus("checking", `正在检查 ${currentClientHelperName()}。`, "yellow");
      checkExecutor();
    }

    async function checkExecutor() {
      setExecutorButtons(false);
      try {
        const response = await fetch(`${EXECUTOR_URL}/healthz`, { method: "GET", cache: "no-store" });
        const payload = await response.json();
        executorAvailable = response.ok && payload.ok;
        executorAllowPublish = Boolean(payload.allow_publish);
        executorAllowLocalWrites = Boolean(payload.allow_local_writes);
        executorDeviceId = text(payload.device_id || executorDeviceId || "local");
        executorDeviceName = text(payload.device_name || executorDeviceName || "本机客户端");
        if (executorAvailable) {
          setExecutorStatus(
            "online",
            executorAllowLocalWrites
              ? `${currentClientHelperName()}在线：可以扫描、分析并安装本机 skill。`
              : `${currentClientHelperName()}在线：可以扫描和分析本机 skill；本机写入未开启。`,
            "green",
          );
          setExecutorButtons(true);
          refreshLocalWorkspace();
        } else {
          setExecutorOffline();
        }
      } catch (err) {
        setExecutorOffline();
      }
    }

    function setExecutorOffline() {
      executorAvailable = false;
      executorAllowPublish = false;
      executorAllowLocalWrites = false;
      setExecutorStatus(
        "offline",
        `${currentClientHelperName()}未启动。请先启动本机助手；技术命令在高级日志里查看。`,
        "yellow",
      );
      setExecutorButtons(false);
    }

    function setExecutorStatus(label, detail, kind) {
      $("executor-pill").outerHTML = pill(statusPillLabel(label), kind).replace("<span", "<span id=\"executor-pill\"");
      $("executor-status").textContent = detail;
      const localNote = $("local-workspace-action-note");
      if (localNote) localNote.textContent = detail;
      if (currentReviewQueueItems.length > 0) renderReviewProgress(currentReviewQueueItems);
    }

    function setExecutorButtons(available) {
      document.querySelectorAll('.tool-icon-button[data-requires-write="true"], #tool-action-dialog-actions button[data-action]').forEach((button) => { button.disabled = !available || !executorAllowLocalWrites || activeToolIconAction; });
      if (currentReviewQueueItems.length > 0) {
        renderReviewRecommendation(currentReviewQueueItems);
      }
      const actionSkills = currentActionSkillIds();
      const reviewReady = allReviewPublishCandidatesReady();
      const actionableItems = actionableReviewItems(currentReviewQueueItems);
      const sourceChangedCount = reviewSourceChangedItems(actionableItems).length;
      const canPublishApprovedPush = Boolean(available && executorAllowPublish && (lastDryRunSafe || reviewReady));
      const reviewSyncAll = $("review-sync-all");
      const simpleDryRun = $("simple-dry-run");
      const simplePublish = $("simple-publish");
      const simpleDeferSource = $("simple-defer-source");
      const simpleActionHint = $("simple-action-disabled-note");
      if (reviewSyncAll) {
        const syncCount = publishCandidateSkillIds().length;
        reviewSyncAll.disabled = !available || executorBusy || syncCount === 0;
        reviewSyncAll.title = !available
          ? "本机助手未在线"
          : (syncCount === 0
            ? "没有待同步的 skill；版本冲突和缺失确认需在清单中单独处理"
            : (!executorAllowPublish
              ? "保存开关未打开；点击只会检查，不会写入共享库"
              : "先检查，预览确认后写入共享库"));
      }
      if (simpleDryRun) simpleDryRun.disabled = !available || actionSkills.length === 0;
      if (simplePublish) {
        setButtonLabel(
          simplePublish,
          !available
            ? "等待本机助手"
            : (!executorAllowPublish ? "保存开关未打开" : (sourceChangedCount > 0 && !reviewReady && !lastDryRunSafe ? "先检查最新版本" : "保存到共享库")),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowPublish ? "当前只能检查。" : "检查后预览确认再写入。"),
        );
        simplePublish.disabled = !canPublishApprovedPush;
        simplePublish.title = !available
          ? "本机助手未在线"
          : (!executorAllowPublish
            ? "保存开关未打开"
            : (sourceChangedCount > 0 && !reviewReady && !lastDryRunSafe
              ? "改完后先检查最新版本；检查期间又变化会自动拒绝写入"
              : (!reviewReady && !lastDryRunSafe
              ? "先检查，确认结果显示可以保存"
              : "保存到共享库")));
      }
      if (simpleActionHint) {
        let hint = "";
        let hintKind = "";
        if (!available) {
          hint = `下一步：先让 ${currentClientHelperName()}在线；在线后这里会自动解锁。`;
          hintKind = "warn";
        } else if (actionSkills.length === 0) {
          hint = "当前没有可操作的同步更新。";
        } else if (simpleDeferSource) {
          hint = "下一步：可以继续管理本机 skill；OpenClaw 改完后再点“检查最新版本”。";
          hintKind = "ready";
        } else if (simpleDryRun) {
          hint = `下一步：点“${primaryButtonText(simpleDryRun, "检查一下")}”；检查只读，不会写入共享库。`;
          hintKind = "ready";
        } else if (!executorAllowPublish) {
          hint = "已检查通过，但保存开关未打开；当前只能检查，不能写共享库。";
          hintKind = "warn";
        } else if (canPublishApprovedPush) {
          hint = "下一步：点“保存到共享库”；会先检查，预览确认后才写入。";
          hintKind = "ready";
        } else {
          hint = "先完成检查；通过后这里会提示可以保存。";
          hintKind = "warn";
        }
        simpleActionHint.textContent = hint;
        simpleActionHint.className = `simple-action-disabled-note ${hintKind}`;
      }
      const localSkillAnalyze = $("local-skill-analyze");
      const localSkillInstall = $("local-skill-install");
      const localSkillPublishCheck = $("local-skill-publish-check");
      const localSkillPublish = $("local-skill-publish");
      const localSkillFollowup = $("local-skill-followup");
      const restricted = Boolean(lastLocalSkillAnalysis?.publication_policy);
      if (localSkillPublish) localSkillPublish.hidden = restricted;
      if (localSkillPublishCheck) localSkillPublishCheck.hidden = restricted;
      if (localSkillFollowup) {
        const showFollowup = Boolean(lastLocalSkillAnalysis);
        localSkillFollowup.hidden = !showFollowup;
        localSkillFollowup.classList.toggle("ready", showFollowup);
      }
      if (localSkillAnalyze) localSkillAnalyze.disabled = !available;
      if (localSkillInstall) {
        const willWrite = Number(((lastLocalSkillAnalysis || {}).summary || {}).will_write || 0);
        setButtonLabel(
          localSkillInstall,
          !available
            ? "等待本机助手"
            : (!lastLocalSkillAnalysis
              ? "安装到本机工具"
              : (!executorAllowLocalWrites ? "开启本机写入" : "安装到本机工具")),
          !available
            ? "本机助手在线后可继续。"
            : (!lastLocalSkillAnalysis
              ? ""
              : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : "会要求输入 INSTALL。")),
        );
        localSkillInstall.disabled = !available || !lastLocalSkillAnalysis || willWrite === 0;
      }
      if (localSkillPublishCheck) localSkillPublishCheck.disabled = restricted || !available || !lastLocalSkillAnalysis;
      if (localSkillPublish) {
        setButtonLabel(
          localSkillPublish,
          !available
            ? "等待本机助手"
            : (!lastLocalSkillAnalysis
            ? "保存到共享库"
            : (!executorAllowPublish ? "开启保存权限" : "保存到共享库")),
          !available
            ? "本机助手在线后可继续。"
            : (!lastLocalSkillAnalysis
              ? ""
              : (!executorAllowPublish ? "查看说明；不会写共享库。" : "会要求输入 PUBLISH。")),
        );
        localSkillPublish.disabled = restricted || !available || !lastLocalSkillAnalysis;
        localSkillPublish.title = !available
          ? "本机助手未在线"
          : (!lastLocalSkillAnalysis
            ? "请先分析一个本地 skill"
            : (!executorAllowPublish
              ? "保存权限未开启；点击查看开启方法"
              : "保存到共享库"));
      }
      document.querySelectorAll(".review-dry-run-button").forEach((button) => {
        const deferred = button.dataset.deferred === "true";
        button.disabled = deferred || !available || !button.dataset.skillId;
        button.title = deferred
          ? "已搁置；需要重新处理时再取消搁置"
          : (!available ? "本机助手未在线" : "检查只读，不写共享库");
      });
      document.querySelectorAll(".central-restore-button").forEach((button) => {
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowLocalWrites ? "开启本机写入" : "找回"),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : ""),
        );
        button.disabled = !available || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? "本机写入权限未开启；点击查看开启方法"
            : "从共享库恢复到缺失设备");
      });
      document.querySelectorAll(".conflict-package-button").forEach((button) => {
        const endpoint = conflictPackageEndpoint(button.dataset.peerId || "");
        button.disabled = !available || !endpoint || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!endpoint
            ? "这个设备还没有接入差异报告生成"
            : "生成只读差异报告，不写共享库或设备 skill 目录");
      });
      document.querySelectorAll(".central-conflict-restore-button").forEach((button) => {
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowLocalWrites ? "开启本机写入" : "恢复共享库版"),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : ""),
        );
        button.disabled = !available || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? "本机写入权限未开启；点击查看开启方法"
            : "先检查，再确认，把共享库版本恢复到 OpenClaw");
      });
      document.querySelectorAll(".tool-install-button, .codex-install-button").forEach((button) => {
        const toolLabel = button.dataset.toolLabel || "工具";
        const clientName = currentClientName();
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowLocalWrites ? "开启本机写入" : `安装到 ${toolLabel}`),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : ""),
        );
        button.disabled = !available || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? "本机写入权限未开启；点击查看开启方法"
            : `从共享库安装到 ${clientName} 的 ${toolLabel}`);
      });
      document.querySelectorAll(".tool-uninstall-button").forEach((button) => {
        const toolLabel = button.dataset.toolLabel || "工具";
        const clientName = currentClientName();
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowLocalWrites ? "开启本机写入" : "移除"),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : ""),
        );
        button.disabled = !available || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? "本机写入权限未开启；点击查看开启方法"
            : `从 ${clientName} 的 ${toolLabel} 移除，并保留备份`);
      });
      document.querySelectorAll(".skill-tool-toggle").forEach((input) => {
        const allowed = input.dataset.toggleAllowed === "true";
        input.disabled = !available || !executorAllowLocalWrites || !input.dataset.skillId || !allowed;
        const toolLabel = input.dataset.toolLabel || "工具";
        const installed = input.dataset.installed === "true";
        input.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? `${toolLabel} 安装/移除需要打开本机写入开关`
            : (allowed
              ? (installed ? `从 ${toolLabel} 移除；执行前会确认` : `安装到 ${toolLabel}；执行前会确认`)
              : `${toolLabel} 当前不能通过本机客户端操作`));
      });
      document.querySelectorAll(".central-deprecate-button").forEach((button) => {
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowPublish ? "开启保存权限" : "标记废弃"),
          "",
        );
        button.disabled = !available || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowPublish
            ? "保存权限未开启；点击查看开启方法"
            : "标记共享库已废弃；保留原文件和历史版本");
      });
      document.querySelectorAll(".inventory-publish-button").forEach((button) => {
        setButtonLabel(
          button,
          !available
            ? (button.dataset.adopt === "true" ? "纳入仓库" : "等待本机助手")
            : (!executorAllowPublish && button.dataset.localOnly !== "true" ? "开启发布权限" : (button.dataset.publishLabel || "发布到仓库")),
          "",
        );
        button.disabled = !available || !button.dataset.sourcePath || Boolean(activeSkillPublishId);
        if (button.dataset.skillId === activeSkillPublishId) setButtonLabel(button, "处理中…", "");
        button.title = !available
          ? "本机助手未在线"
          : button.dataset.localOnly === "true" ? "备份实体副本后切换软链，不上传" : (!executorAllowPublish
            ? "保存权限未开启；点击查看开启方法"
            : "先检查，再确认，把这个本机 Skill 发布到远程仓库");
      });
      document.querySelectorAll(".inventory-local-install-button").forEach((button) => {
        const toolLabel = button.dataset.toolLabel || "工具";
        const clientName = currentClientName();
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowLocalWrites ? "开启本机写入" : `安装到 ${toolLabel}`),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : ""),
        );
        button.disabled = !available || !button.dataset.skillId || !button.dataset.sourcePath;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? "本机写入权限未开启；点击查看开启方法"
            : `先检查，再确认，把本机来源安装到 ${clientName} 的 ${toolLabel}`);
      });
      document.querySelectorAll(".inventory-bulk-install-button").forEach((button) => {
        const toolLabel = button.dataset.toolLabel || "工具";
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowLocalWrites ? "开启本机写入" : `安装到 ${toolLabel} (${text(button.dataset.count || 0)})`),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : ""),
        );
        button.disabled = !available || Number(button.dataset.count || 0) <= 0;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? "本机写入权限未开启；点击查看开启方法"
            : `先检查，再确认，把已勾选项安装到 ${toolLabel}`);
      });
      document.querySelectorAll(".inventory-bulk-remove-button").forEach((button) => {
        const toolLabel = button.dataset.toolLabel || "工具";
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowLocalWrites ? "开启本机写入" : `从 ${toolLabel} 移除 (${text(button.dataset.count || 0)})`),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowLocalWrites ? "查看说明；不会写本机。" : ""),
        );
        button.disabled = !available || Number(button.dataset.count || 0) <= 0;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowLocalWrites
            ? "本机写入权限未开启；点击查看开启方法"
            : `先检查，再确认，把已勾选项从 ${toolLabel} 移除并保留备份`);
      });
      document.querySelectorAll(".inventory-bulk-publish-button").forEach((button) => {
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowPublish ? "开启保存权限" : `发布到中央仓库 (${text(button.dataset.count || 0)})`),
          !available
            ? "本机助手在线后可继续。"
            : (!executorAllowPublish ? "查看说明；不会写共享库。" : "先检查，再确认。"),
        );
        button.disabled = !available || Number(button.dataset.count || 0) <= 0;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowPublish
            ? "保存权限未开启；点击查看开启方法"
            : "先检查已勾选项，再一次确认发布到中央仓库");
      });
      document.querySelectorAll(".central-reactivate-button").forEach((button) => {
        setButtonLabel(
          button,
          !available
            ? "等待本机助手"
            : (!executorAllowPublish ? "开启保存权限" : "恢复可用"),
          "",
        );
        button.disabled = !available || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowPublish
            ? "保存权限未开启；点击查看开启方法"
            : "恢复共享库可用状态；不自动安装到设备");
      });
      document.querySelectorAll(".openclaw-conflict-publish-button").forEach((button) => {
        button.disabled = !available || !executorAllowPublish || !button.dataset.skillId;
        button.title = !available
          ? "本机助手未在线"
          : (!executorAllowPublish
            ? "保存需要打开保存开关"
            : "先检查，再确认，把 OpenClaw 版本保存到共享库");
      });
      if (currentReviewQueueItems.length > 0) renderReviewProgress(currentReviewQueueItems);
    }

    async function runApprovedPushRequest(mode, actionSkills, confirmWord, expectedLocalHashes) {
      const endpoint = mode === "publish" ? "/api/openclaw-approved-push-publish" : "/api/openclaw-approved-push-dry-run";
      const response = await fetch(`${EXECUTOR_URL}${endpoint}`, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          skill_ids: actionSkills,
          confirm: confirmWord,
          expected_local_hashes: expectedLocalHashes,
        }),
      });
      const payload = await response.json();
      return { response, payload };
    }

    function syncPreviewFromDryRun(payload, requestedSkills) {
      const result = (payload && payload.result) || {};
      const approved = Array.isArray(payload && payload.approved_skill_ids) ? payload.approved_skill_ids.map(text).filter(Boolean) : [];
      const hashes = {};
      (Array.isArray(result.items) ? result.items : []).forEach((item) => {
        const skillId = text(item && item.skill_id);
        if (skillId && approved.includes(skillId) && item.local_hash) hashes[skillId] = String(item.local_hash);
      });
      const upload = result.upload_preview || {};
      return {
        requested: requestedSkills,
        approved,
        hashes,
        changed: Array.isArray(payload && payload.changed_skipped_skill_ids) ? payload.changed_skipped_skill_ids.map(text).filter(Boolean) : [],
        stale: Array.isArray(payload && payload.stale_skipped_skill_ids) ? payload.stale_skipped_skill_ids.map(text).filter(Boolean) : [],
        files: Number(upload.files || 0),
        bytes: Number(upload.bytes || 0),
      };
    }

    function formatBytes(bytes) {
      if (!bytes) return "0 B";
      if (bytes < 1024) return `${bytes} B`;
      if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
      return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
    }

    function syncPreviewConfirmText(preview) {
      const lines = [
        `将写入共享库（${preview.approved.length} 个）：`,
        ...preview.approved.map((skillId) => `  · ${skillId}`),
      ];
      if (preview.files > 0) lines.push(`上传：${preview.files} 个文件，约 ${formatBytes(preview.bytes)}`);
      if (preview.changed.length) lines.push("", `本次跳过（OpenClaw 仍在修改）：${preview.changed.join("、")}`);
      if (preview.stale.length) lines.push("", `本次跳过（已不再是待同步项）：${preview.stale.join("、")}`);
      lines.push("", "只会写入上面检查过的版本；写入期间如果又有修改，对应 skill 会自动跳过。", "确认写入共享库？");
      return lines.join("\n");
    }

    function syncReviewTaskResultForActionSkills(actionSkills) {
      actionSkills.forEach((skillId) => {
        currentReviewQueueItems
          .filter((item) => item.skill_id === skillId && reviewIsPublishCandidate(item))
          .forEach((item) => {
            reviewTaskResults[reviewItemKey(item)] = { label: "检查通过", kind: "green", publishReady: true };
          });
      });
      renderReviewQueue(currentReviewQueueItems);
      rerenderTopActionPanel();
    }

    async function runExecutorAction(mode) {
      if (mode === "sync") mode = executorAllowPublish ? "publish" : "dry_run";
      let actionSkills = currentActionSkillIds();
      let requestedSkillsLabel = compactSkillList(actionSkills);
      if (!executorAvailable) {
        showExecutorOutput("本机助手未连接，无法执行检查或保存。按钮没有真正执行，请先确认本机助手在线。");
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线；状态已重新刷新。`);
        await refresh(true);
        checkExecutor();
        return;
      }
      if (actionSkills.length === 0) {
        showExecutorOutput("当前没有可保存更新。版本差异和删除确认不会通过这个按钮自动处理。");
        setReviewFeedback("yellow", "当前没有可保存更新", "状态已重新刷新；如果只剩版本差异，请点击上方推荐按钮先看差异。");
        await refresh(true);
        return;
      }
      const isPublish = mode === "publish";
      let expectedLocalHashes;
      let previewChanged = [];
      if (isPublish) {
        if (!executorAllowPublish) {
          showExecutorOutput("当前没有打开保存开关，所以只能检查，不能写入共享库。");
          setReviewFeedback("yellow", "保存开关未打开", "当前只能检查，不能写入共享库。打开保存开关后，按钮会变成可保存。");
          setExecutorButtons(executorAvailable);
          return;
        }
        let preview;
        executorBusy = true;
        setExecutorButtons(false);
        setReviewFeedback("yellow", `正在检查：${requestedSkillsLabel}`, "同步第 1 步：只读检查，不会写入共享库。");
        setExecutorStatus("dry-run", `正在检查 ${requestedSkillsLabel}，请稍等。`, "yellow");
        try {
          const { response: dryRunResponse, payload: dryRunPayload } = await runApprovedPushRequest("dry_run", actionSkills);
          showExecutorOutput(formatExecutorResult(dryRunPayload));
          if (!dryRunResponse.ok) {
            lastDryRunSafe = false;
            if (executorPayloadIsStaleSourceChange(dryRunPayload)) {
              await refreshOpenclawPeerStatus("正在刷新 OpenClaw 状态", "检查被拒绝；这里只重新读取 OpenClaw 最新队列。");
              await refresh(true);
              setExecutorStatus("needs review", staleSourceChangeDetail(dryRunPayload), "yellow");
              setReviewFeedback("yellow", "OpenClaw 仍在修改", staleSourceChangeDetail(dryRunPayload));
              return;
            }
            throw new Error(executorErrorDetail(dryRunPayload));
          }
          preview = syncPreviewFromDryRun(dryRunPayload, actionSkills);
        } catch (err) {
          setExecutorStatus("failed", "检查失败，请查看输出。", "red");
          setReviewFeedback("red", "检查失败", String(err));
          return;
        } finally {
          executorBusy = false;
          setExecutorButtons(executorAvailable);
        }
        lastSyncChangedSkillIds = new Set(preview.changed);
        previewChanged = preview.changed;
        syncReviewTaskResultForActionSkills(preview.approved);
        if (preview.approved.length === 0) {
          lastDryRunSafe = false;
          const skipped = [...preview.changed, ...preview.stale];
          setExecutorStatus("no changes", "检查后没有可写入的 skill。", "yellow");
          setReviewFeedback(
            "yellow",
            "没有可写入的 skill",
            skipped.length
              ? `本批 ${preview.requested.length} 个都已跳过：${compactSkillList(skipped)}。通常是已保存、已恢复、仍在修改，或变成了版本差异。`
              : "检查返回 approved=0；请看当前确认分类。",
          );
          await refresh(true);
          return;
        }
        lastDryRunSafe = true;
        if (!window.confirm(syncPreviewConfirmText(preview))) {
          showExecutorOutput("已取消同步。");
          setExecutorStatus("check ready", `${compactSkillList(preview.approved)} 检查通过，未写入。`, "green");
          setReviewFeedback("yellow", "同步已取消", "检查结果已保留；没有写入共享库。");
          return;
        }
        actionSkills = preview.approved;
        requestedSkillsLabel = compactSkillList(actionSkills);
        expectedLocalHashes = preview.hashes;
      }
      executorBusy = true;
      setExecutorButtons(false);
      setExecutorStatus(isPublish ? "saving" : "dry-run", isPublish ? `正在保存 ${requestedSkillsLabel}，请不要关闭页面。` : `正在检查 ${requestedSkillsLabel}，请稍等。`, "yellow");
      setReviewFeedback("yellow", isPublish ? `正在保存：${requestedSkillsLabel}` : `正在检查：${requestedSkillsLabel}`, isPublish ? "正在写入共享库，请等待完成。" : "检查只读，不会写入共享库。");
        try {
          const request = await runApprovedPushRequest(
            isPublish ? "publish" : "dry_run",
            actionSkills,
            isPublish ? "PUBLISH" : undefined,
            isPublish ? expectedLocalHashes : undefined,
          );
          const response = request.response;
          const payload = request.payload;
          lastDryRunSafe = !isPublish && Boolean(payload.ok && payload.safe_to_push);
          showExecutorOutput(formatExecutorResult(payload));
          if (payload.ok) {
            if (isPublish && Number(payload.approved || 0) === 0) {
              lastDryRunSafe = false;
              const publishReason = payload && typeof payload.result_reason === "string" && payload.result_reason.trim()
                ? String(payload.result_reason).trim()
                : (payload && payload.result && payload.result.reason ? String(payload.result.reason).trim() : "");
              const resultPayload = payload.result || {};
              const requested = Array.isArray(resultPayload.requested_skill_ids) ? resultPayload.requested_skill_ids : actionSkills;
              const skipped = Array.isArray(resultPayload.stale_skipped_skill_ids) ? resultPayload.stale_skipped_skill_ids : [];
              const changedSkipped = Array.isArray(payload.changed_skipped_skill_ids) ? payload.changed_skipped_skill_ids.map(text).filter(Boolean) : [];
              lastSyncChangedSkillIds = new Set([...previewChanged, ...changedSkipped]);
              const staleCount = skipped.filter(Boolean).length;
              const staleHint = (staleCount > 0
                ? ` 本批操作共 ${requested.length} 个，其中 ${staleCount} 个当前不再是可保存更新（已恢复、已保存，或已变为其他状态）：${compactSkillList(skipped)}。`
                : "") + (changedSkipped.length
                ? ` 检查后 OpenClaw 又改过，已跳过：${compactSkillList(changedSkipped)}；改完后再点同步。`
                : "");
              await refreshOpenclawPeerStatus("正在刷新 OpenClaw 状态", "保存已被拒绝；这里只重新读取 OpenClaw 最新队列。");
              await refresh(true);
              const safeNoWriteNote = publishReason
                ? `保存返回 approved=0：${publishReason}`
                : "保存返回 approved=0。通常表示检查后状态变了：该项已保存、已恢复，或变成需要确认的版本差异。请看当前确认分类。";
              setExecutorStatus("no changes", "没有保存任何 skill；队列已变化或当前项已不再是可保存更新。", "yellow");
              setReviewFeedback("yellow", "没有写入共享库", `${safeNoWriteNote}${staleHint}`);
              return;
            }
            setExecutorStatus(isPublish ? "saved" : "检查通过", isPublish ? `已写入共享库：${requestedSkillsLabel}，正在确认状态。` : `检查通过：${requestedSkillsLabel} 可以继续保存到共享库。`, "green");
            setReviewFeedback(
              "green",
              isPublish ? `保存完成：${requestedSkillsLabel}` : `检查通过：${requestedSkillsLabel}`,
              isPublish ? "共享库已更新；正在重新读取 OpenClaw 和 NAS 状态。" : "检查通过，可以继续保存到共享库。",
            );
            if (!isPublish) {
              actionSkills.forEach((skillId) => {
                currentReviewQueueItems
                  .filter((item) => item.skill_id === skillId && reviewIsPublishCandidate(item))
                  .forEach((item) => {
                    reviewTaskResults[reviewItemKey(item)] = { label: "检查通过", kind: "green", publishReady: true };
                  });
              });
              renderReviewQueue(currentReviewQueueItems);
              rerenderTopActionPanel();
              setReviewFeedback("green", `检查通过：${requestedSkillsLabel}`, "现在可以点“同步”写入共享库。");
            }
          if (isPublish) {
            const writtenSkills = Array.isArray(payload.approved_skill_ids) && payload.approved_skill_ids.length
              ? payload.approved_skill_ids.map(text).filter(Boolean)
              : actionSkills;
            const changedSkipped = Array.isArray(payload.changed_skipped_skill_ids) ? payload.changed_skipped_skill_ids.map(text).filter(Boolean) : [];
            const writtenLabel = compactSkillList(writtenSkills);
            const changedNote = changedSkipped.length
              ? ` 检查后 OpenClaw 又改过，已跳过：${compactSkillList(changedSkipped)}；改完后再点同步。`
              : "";
            lastPublishReceipt = {
              skill_ids: writtenSkills,
              approved: payload.approved,
              approved_skill_ids: payload.approved_skill_ids,
              published_at: new Date().toISOString(),
            };
            const resolution = await waitForSkillsResolution(writtenSkills, "保存到共享库");
            lastDryRunSafe = false;
            reviewTaskResults = {};
            lastSyncChangedSkillIds = new Set([...previewChanged, ...changedSkipped]);
            const remaining = currentReviewQueueItems.length;
            const relatedRemaining = reviewItemsForSkills(writtenSkills);
            const unrelatedRemaining = currentReviewQueueItems.filter((item) => !writtenSkills.includes(text(item.skill_id)));
            const unrelatedNames = compactSkillList(unrelatedRemaining.map((item) => item.skill_id));
            const publishedCleanly = resolution.done && relatedRemaining.length === 0;
            const relatedFeedback = publishRemainingFeedback(writtenLabel, relatedRemaining);
            const detail = (publishedCleanly && remaining === 0
              ? `已保存 ${writtenLabel}，当前没有确认项。`
              : (publishedCleanly
                ? `已保存 ${writtenLabel}；剩余 ${remaining} 个是其他或新检测到的确认项：${unrelatedNames}。这不是同一批保存失败。`
                : relatedFeedback.detail)) + changedNote;
            renderReviewQueue(currentReviewQueueItems);
            setReviewFeedback(
              publishedCleanly && remaining === 0 && !changedNote ? "green" : "yellow",
              publishedCleanly ? "本次保存已完成" : relatedFeedback.title,
              detail,
            );
            setExecutorStatus(
              publishedCleanly && remaining === 0 ? "done" : "saved",
              publishedCleanly
                ? (remaining === 0 ? "本次保存已完成，当前没有确认项。" : `本次保存已完成；还有 ${remaining} 个其他确认项。`)
                : relatedFeedback.title,
              publishedCleanly && remaining === 0 ? "green" : "yellow",
            );
          }
        } else {
          if (executorPayloadIsStaleSourceChange(payload)) {
            lastDryRunSafe = false;
            await refreshOpenclawPeerStatus();
            await refresh(true);
            const detail = staleSourceChangeDetail(payload);
            setExecutorStatus("needs review", detail, "yellow");
            setReviewFeedback("yellow", "OpenClaw 仍在修改，已拒绝保存", detail);
            return;
          }
          setExecutorStatus("failed", payload.error || "执行失败，请查看输出。", "red");
          setReviewFeedback("red", "执行失败", executorErrorDetail(payload));
        }
      } catch (err) {
        showExecutorOutput(String(err));
        setExecutorStatus("failed", "本机助手调用失败，请确认本机服务仍在线。", "red");
        setReviewFeedback("red", "本机助手调用失败", `请确认${currentClientHelperName()}仍在线。`);
      } finally {
        executorBusy = false;
        setExecutorButtons(executorAvailable);
      }
    }

    async function refreshOpenclawPeerStatus(
      title = "保存完成，正在刷新状态",
      detail = "正在刷新 OpenClaw 状态，让 NAS 面板看到最新队列。",
    ) {
      setReviewFeedback("yellow", title, detail);
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/openclaw-peer-status-refresh`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok) {
          setReviewFeedback("yellow", "保存已完成，状态刷新失败", executorErrorDetail(payload));
          showExecutorOutput(formatExecutorResult(payload));
          return false;
        }
        setReviewFeedback("green", "状态已刷新", "OpenClaw peer status 已重新上报；NAS 缓存刷新后确认项会下降。");
        return true;
      } catch (err) {
        setReviewFeedback("yellow", "保存已完成，状态刷新失败", String(err));
        return false;
      }
    }

    async function restoreCentralSkill(button) {
      const skillId = button.dataset.skillId || "";
      const peerId = button.dataset.peerId || "";
      const reviewKey = button.dataset.reviewKey || "";
      const endpointBase = centralRestoreEndpointBase(peerId);
      if (!endpointBase) {
        setReviewFeedback("yellow", `${skillId} 暂不能在此面板恢复`, "这个设备还没有接入本机恢复执行器。");
        return;
      }
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        return;
      }
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp("缺失设备的 skill 目录");
        return;
      }
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查恢复 ${skillId}`, "检查只读；先确认共享库里有可恢复版本。");
      setExecutorStatus("restore check", `正在检查从共享库恢复 ${skillId}。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}${endpointBase}-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId] }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_restore) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        updateReviewTaskResult(reviewKey || skillId, { label: "可恢复", kind: "green", publishReady: false });
        const typed = window.prompt(`将从共享库恢复 ${skillId}。请输入 RESTORE 确认：`);
        if (typed !== "RESTORE") {
          setReviewFeedback("yellow", "恢复已取消", "没有写入设备目录，共享库也没有变化。");
          setExecutorStatus("cancelled", "恢复已取消。", "yellow");
          return;
        }
        setReviewFeedback("yellow", `正在恢复 ${skillId}`, "正在写入缺失设备目录，并保留备份记录。");
        setExecutorStatus("restoring", `正在从共享库恢复 ${skillId}。`, "yellow");
        const restoreResponse = await fetch(`${EXECUTOR_URL}${endpointBase}`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], confirm: "RESTORE" }),
        });
        const restorePayload = await restoreResponse.json();
        showExecutorOutput(formatExecutorResult(restorePayload));
        if (!restoreResponse.ok || !restorePayload.ok) {
          throw new Error(executorErrorDetail(restorePayload));
        }
        await refresh(true);
        const stillBlocked = currentReviewQueueItems.some((item) => item.skill_id === skillId && reviewItemKey(item) === reviewKey);
        setReviewFeedback(
          stillBlocked ? "yellow" : "green",
          stillBlocked ? `${skillId} 已恢复，等待状态收敛` : `${skillId} 已恢复`,
          stillBlocked ? "设备状态可能还在刷新中，稍后再刷新一次。" : "确认项已刷新；如果数字下降，说明闭环完成。",
        );
        setExecutorStatus("restored", `${skillId} 已从共享库恢复。`, "green");
      } catch (err) {
        setReviewFeedback("red", "恢复失败", String(err));
        setExecutorStatus("failed", "恢复失败，请查看执行输出。", "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function installCentralSkillToCodex(button) {
      button.dataset.toolId = button.dataset.toolId || "codex";
      button.dataset.toolLabel = button.dataset.toolLabel || "Codex";
      return installCentralSkillToTool(button);
    }

    async function installCentralSkillToTool(button) {
      const skillId = button.dataset.skillId || "";
      const toolId = button.dataset.toolId || "";
      const toolLabel = button.dataset.toolLabel || toolId || "工具";
      const clientName = currentClientName();
      if (!skillId) return;
      if (!toolId) return;
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行安装检查。", "yellow");
        return;
      }
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp(`${toolLabel} skill 目录`);
        return;
      }
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查安装 ${skillId}`, `检查只读；先确认共享库版本能安装到 ${clientName} 的 ${toolLabel}。`);
      setExecutorStatus("install check", `正在检查从共享库安装 ${skillId} 到 ${toolLabel}。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-install-from-central-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], tool_id: toolId }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_restore) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillId}`, `下一步确认后，会只安装到 ${clientName} 的 ${toolLabel}。共享库和其他工具不会被修改。`);
        if (!(await confirmSkillWrite({
          word: "INSTALL",
          title: `确认安装到 ${toolLabel}：${skillId}`,
          will: [
            `把共享库里的 ${skillId} 安装到 ${clientName} 的 ${toolLabel}。`,
            "只处理这一个 skill。",
            "完成后自动刷新本机工具状态。",
          ],
          willNot: [
            "不会保存或删除共享库内容。",
            `不会修改 ${toolLabel} 之外的其他工具目录。`,
            "不会安装项目级 skill 到全局工具目录。",
          ],
        }))) {
          setExecutorStatus("cancelled", `安装到 ${toolLabel} 已取消。`, "yellow");
          rememberSkillRowFeedback(skillId, "yellow", "安装已取消", `没有写入 ${toolLabel} 目录。`);
          setReviewFeedback("yellow", "已取消", `没有写入 ${toolLabel} 目录。`);
          return;
        }
        setReviewFeedback("yellow", `正在安装 ${skillId}`, `正在写入 ${clientName} 的 ${toolLabel} skill 目录；原目录会由安装计划保留备份。`);
        setExecutorStatus("installing", `正在安装 ${skillId} 到 ${toolLabel}。`, "yellow");
        const installResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-install-from-central`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], tool_id: toolId, confirm: "INSTALL" }),
        });
        const installPayload = await installResponse.json();
        showExecutorOutput(formatExecutorResult(installPayload));
        if (!installResponse.ok || !installPayload.ok) {
          throw new Error(executorErrorDetail(installPayload));
        }
        rememberLocalToolChanges([skillId], toolId, "installed");
        rememberSkillRowFeedback(skillId, "green", `已安装到 ${toolLabel}`, "本机状态正在刷新；完成后这一行会显示为已安装。", { render: false });
        setReviewFeedback("green", `${skillId} 已安装到 ${toolLabel}`, `本机状态正在刷新；Skill 清单里 ${toolLabel} 标记会变成已安装。`);
        setExecutorStatus("installed", `${skillId} 已安装到 ${clientName} 的 ${toolLabel}。`, "green");
        await refreshAfterLocalToolOperation();
      } catch (err) {
        rememberSkillRowFeedback(skillId, "red", `安装到 ${toolLabel} 失败`, String(err));
        setReviewFeedback("red", `安装到 ${toolLabel} 失败`, String(err));
        setExecutorStatus("failed", `安装到 ${toolLabel} 失败，请查看执行输出。`, "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function installLocalSkillToTool(button) {
      const skillId = button.dataset.skillId || "";
      const toolId = button.dataset.toolId || "";
      const toolLabel = button.dataset.toolLabel || toolId || "工具";
      const sourcePath = button.dataset.sourcePath || "";
      const clientName = currentClientName();
      if (!skillId || !toolId || !sourcePath) return;
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行安装检查。", "yellow");
        return;
      }
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp(`${toolLabel} skill 目录`);
        return;
      }
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查安装 ${skillId}`, `检查只读；先确认本机来源可以安装到 ${clientName} 的 ${toolLabel}。`);
      setExecutorStatus("install check", `正在检查从本机来源安装 ${skillId} 到 ${toolLabel}。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/local-skill/analyze`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: sourcePath, tool_ids: [toolId] }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        const toolPlan = (Array.isArray(dryRunPayload.tools) ? dryRunPayload.tools : [])
          .find((entry) => text(entry.tool_id) === toolId);
        if (!toolPlan || !toolPlan.allowed || toolPlan.action === "skip") {
          throw new Error((toolPlan && text(toolPlan.reason)) || `无法安装到 ${toolLabel}（本机可能未安装该工具）。`);
        }
        if (toolPlan.action === "noop") {
          rememberSkillRowFeedback(skillId, "green", `${toolLabel} 已是最新`, "本机来源与目标内容一致，无需安装。", { render: false });
          setReviewFeedback("green", `${toolLabel} 已是最新`, "本机来源与目标内容一致，无需安装。");
          setExecutorStatus("noop", `${skillId} 在 ${toolLabel} 已是最新。`, "green");
          await refreshAfterLocalToolOperation();
          return;
        }
        setReviewFeedback("green", `检查通过：${skillId}`, `下一步确认后，会从本机来源安装到 ${clientName} 的 ${toolLabel}。共享库不会被修改。`);
        if (!(await confirmSkillWrite({
          word: "INSTALL",
          title: `确认安装到 ${toolLabel}：${skillId}`,
          will: [
            `把本机来源的 ${skillId} 安装到 ${clientName} 的 ${toolLabel}。`,
            "只处理这一个 skill。",
            "完成后自动刷新本机工具状态。",
          ],
          willNot: [
            "不会保存或修改共享库内容。",
            `不会修改 ${toolLabel} 之外的其他工具目录。`,
            "不会安装项目级 skill 到全局工具目录。",
          ],
        }))) {
          setExecutorStatus("cancelled", `安装到 ${toolLabel} 已取消。`, "yellow");
          rememberSkillRowFeedback(skillId, "yellow", "安装已取消", `没有写入 ${toolLabel} 目录。`);
          setReviewFeedback("yellow", "已取消", `没有写入 ${toolLabel} 目录。`);
          return;
        }
        setReviewFeedback("yellow", `正在安装 ${skillId}`, `正在写入 ${clientName} 的 ${toolLabel} skill 目录；原目录会保留备份。`);
        setExecutorStatus("installing", `正在安装 ${skillId} 到 ${toolLabel}。`, "yellow");
        const installResponse = await fetch(`${EXECUTOR_URL}/api/local-skill/install`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: sourcePath, tool_ids: [toolId], confirm: "INSTALL" }),
        });
        const installPayload = await installResponse.json();
        showExecutorOutput(formatExecutorResult(installPayload));
        if (!installResponse.ok || !installPayload.ok) {
          throw new Error(executorErrorDetail(installPayload));
        }
        rememberLocalToolChanges([skillId], toolId, "installed");
        rememberSkillRowFeedback(skillId, "green", `已安装到 ${toolLabel}`, "本机状态正在刷新；完成后这一行会显示为已安装。", { render: false });
        setReviewFeedback("green", `${skillId} 已安装到 ${toolLabel}`, `本机来源已安装到 ${clientName} 的 ${toolLabel}；状态正在刷新。`);
        setExecutorStatus("installed", `${skillId} 已安装到 ${clientName} 的 ${toolLabel}。`, "green");
        await refreshAfterLocalToolOperation();
      } catch (err) {
        rememberSkillRowFeedback(skillId, "red", `安装到 ${toolLabel} 失败`, String(err));
        setReviewFeedback("red", `安装到 ${toolLabel} 失败`, String(err));
        setExecutorStatus("failed", `安装到 ${toolLabel} 失败，请查看执行输出。`, "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function installSelectedSkillsToTool(button) {
      const toolId = button.dataset.toolId || "";
      const toolLabel = button.dataset.toolLabel || toolId || "工具";
      const tool = skillInventoryLocalInstallTools().find((entry) => entry.id === toolId);
      const clientName = currentClientName();
      if (!tool) return;
      const model = currentSkillInventoryModel || { items: [] };
      const filtered = filterSkillInventoryItems(Array.isArray(model.items) ? model.items : [], skillInventoryFilters());
      const candidates = bulkInstallCandidatesForTool(selectedSkillInventoryItems(filtered), tool);
      const skillIds = candidates.map((item) => text(item.skill_id)).filter(Boolean);
      if (skillIds.length === 0) {
        setReviewFeedback("yellow", `没有可安装到 ${toolLabel} 的 skill`, "已勾选项里没有符合条件的共享库 skill。");
        setExecutorStatus("no changes", `没有可安装到 ${toolLabel} 的 skill。`, "yellow");
        return;
      }
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行批量安装检查。", "yellow");
        return;
      }
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp(`${toolLabel} skill 目录`);
        return;
      }
      const names = compactSkillList(skillIds);
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查批量安装到 ${toolLabel}`, `检查只读；已勾选项会安装 ${names}。`);
      setExecutorStatus("install check", `正在检查安装 ${skillIds.length} 个 skill 到 ${toolLabel}。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-install-from-central-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: skillIds, tool_id: toolId }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_restore || Number(dryRunPayload.planned || 0) <= 0) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillIds.length} 个 skill`, `下一步确认后，会只安装到 ${clientName} 的 ${toolLabel}。共享库和其他工具不会被修改。`);
        if (!confirmProtectedWrite({
          word: "INSTALL",
          title: `确认批量安装到 ${toolLabel}`,
          will: [
            `把已勾选的 ${skillIds.length} 个共享库 skill 安装到 ${clientName} 的 ${toolLabel}。`,
            `本次包括：${names}。`,
            "完成后自动刷新本机工具状态。",
          ],
          willNot: [
            "不会保存或删除共享库内容。",
            `不会修改 ${toolLabel} 之外的其他工具目录。`,
            "不会安装项目级 skill 到全局工具目录。",
          ],
        })) {
          setExecutorStatus("cancelled", `批量安装到 ${toolLabel} 已取消。`, "yellow");
          skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "yellow", "安装已取消", `没有写入 ${toolLabel} 目录。`, { render: false }));
          renderSkillInventoryFiltered();
          setReviewFeedback("yellow", "已取消", `没有写入 ${toolLabel} 目录。`);
          return;
        }
        setReviewFeedback("yellow", `正在批量安装到 ${toolLabel}`, `正在写入 ${clientName} 的 ${toolLabel} skill 目录；原目录会由安装计划保留备份。`);
        setExecutorStatus("installing", `正在安装 ${skillIds.length} 个 skill 到 ${toolLabel}。`, "yellow");
        const installResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-install-from-central`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: skillIds, tool_id: toolId, confirm: "INSTALL" }),
        });
        const installPayload = await installResponse.json();
        showExecutorOutput(formatExecutorResult(installPayload));
        if (!installResponse.ok || !installPayload.ok) {
          throw new Error(executorErrorDetail(installPayload));
        }
        rememberLocalToolChanges(skillIds, toolId, "installed");
        skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "green", `已安装到 ${toolLabel}`, "本机状态正在刷新；完成后这一行会显示为已安装。", { render: false }));
        setReviewFeedback("green", `已安装到 ${toolLabel}`, `已处理 ${names}；本机状态正在刷新。`);
        setExecutorStatus("installed", `${skillIds.length} 个 skill 已安装到 ${clientName} 的 ${toolLabel}。`, "green");
        await refreshAfterLocalToolOperation();
      } catch (err) {
        skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "red", `批量安装到 ${toolLabel} 失败`, String(err), { render: false }));
        renderSkillInventoryFiltered();
        setReviewFeedback("red", `批量安装到 ${toolLabel} 失败`, String(err));
        setExecutorStatus("failed", `批量安装到 ${toolLabel} 失败，请查看执行输出。`, "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function uninstallSelectedSkillsFromTool(button) {
      const toolId = button.dataset.toolId || "";
      const toolLabel = button.dataset.toolLabel || toolId || "工具";
      const tool = skillInventoryLocalInstallTools().find((entry) => entry.id === toolId);
      const clientName = currentClientName();
      if (!tool) return;
      const model = currentSkillInventoryModel || { items: [] };
      const filtered = filterSkillInventoryItems(Array.isArray(model.items) ? model.items : [], skillInventoryFilters());
      const candidates = bulkUninstallCandidatesForTool(selectedSkillInventoryItems(filtered), tool);
      const skillIds = candidates.map((item) => text(item.skill_id)).filter(Boolean);
      if (skillIds.length === 0) {
        setReviewFeedback("yellow", `没有可从 ${toolLabel} 移除的 skill`, "已勾选项里没有已安装到这个工具的 skill。");
        setExecutorStatus("no changes", `没有可从 ${toolLabel} 移除的 skill。`, "yellow");
        return;
      }
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行批量移除检查。", "yellow");
        return;
      }
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp(`${toolLabel} skill 目录`);
        return;
      }
      const names = compactSkillList(skillIds);
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查批量从 ${toolLabel} 移除`, `检查只读；已勾选项会移除 ${names}。`);
      setExecutorStatus("remove check", `正在检查从 ${toolLabel} 移除 ${skillIds.length} 个 skill。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-uninstall-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: skillIds, tool_id: toolId }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_uninstall || Number(dryRunPayload.planned || 0) <= 0) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillIds.length} 个 skill`, `下一步确认后，会只从 ${clientName} 的 ${toolLabel} 移走，并保留备份。共享库不会变化。`);
        if (!confirmProtectedWrite({
          word: "REMOVE",
          title: `确认批量从 ${toolLabel} 移除`,
          will: [
            `把已勾选的 ${skillIds.length} 个 skill 从 ${clientName} 的 ${toolLabel} 可发现目录移走。`,
            `本次包括：${names}。`,
            "把原目录放进 .skill-sync-removed 备份目录。",
            "完成后自动刷新本机工具状态。",
          ],
          willNot: [
            "不会删除共享库内容。",
            "不会修改其他设备。",
            `不会修改 ${toolLabel} 之外的其他工具目录。`,
          ],
        })) {
          setExecutorStatus("cancelled", `批量从 ${toolLabel} 移除已取消。`, "yellow");
          skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "yellow", "移除已取消", `没有修改 ${toolLabel} 目录。`, { render: false }));
          renderSkillInventoryFiltered();
          setReviewFeedback("yellow", "已取消", `没有修改 ${toolLabel} 目录。`);
          return;
        }
        setReviewFeedback("yellow", `正在批量从 ${toolLabel} 移除`, `正在从 ${clientName} 的 ${toolLabel} 移走，并保留备份。`);
        setExecutorStatus("removing", `正在从 ${toolLabel} 移除 ${skillIds.length} 个 skill。`, "yellow");
        const uninstallResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-uninstall`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: skillIds, tool_id: toolId, confirm: "REMOVE" }),
        });
        const uninstallPayload = await uninstallResponse.json();
        showExecutorOutput(formatExecutorResult(uninstallPayload));
        if (!uninstallResponse.ok || !uninstallPayload.ok) {
          throw new Error(executorErrorDetail(uninstallPayload));
        }
        rememberLocalToolChanges(skillIds, toolId, "removed");
        skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "green", `已从 ${toolLabel} 移除`, "本机状态正在刷新；文件已保留在移除备份目录。", { render: false }));
        setReviewFeedback("green", `已从 ${toolLabel} 移除`, `已处理 ${names}；文件已保留在移除备份目录，本机状态正在刷新。`);
        setExecutorStatus("removed", `${skillIds.length} 个 skill 已从 ${clientName} 的 ${toolLabel} 移除。`, "green");
        await refreshAfterLocalToolOperation();
      } catch (err) {
        skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "red", `批量从 ${toolLabel} 移除失败`, String(err), { render: false }));
        renderSkillInventoryFiltered();
        setReviewFeedback("red", `批量从 ${toolLabel} 移除失败`, String(err));
        setExecutorStatus("failed", `批量从 ${toolLabel} 移除失败，请查看执行输出。`, "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function publishSelectedSkillsToCentral(button) {
      const model = currentSkillInventoryModel || { items: [] };
      const filtered = filterSkillInventoryItems(Array.isArray(model.items) ? model.items : [], skillInventoryFilters());
      const candidates = bulkPublishCandidates(selectedSkillInventoryItems(filtered))
        .map((item) => ({
          skillId: text(item.skill_id),
          sourcePath: macPublishSourcePath(item),
        }))
        .filter((entry) => entry.skillId && entry.sourcePath);
      const skillIds = candidates.map((entry) => entry.skillId);
      if (skillIds.length === 0) {
        setReviewFeedback("yellow", "没有可发布的 skill", "已勾选项里没有本机有路径、可发布到中央仓库的 skill。");
        setExecutorStatus("no changes", "没有可发布到中央仓库的 skill。", "yellow");
        return;
      }
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行批量发布检查。", "yellow");
        return;
      }
      if (!executorAllowPublish) {
        showInventoryPublishGateHelp(skillIds[0]);
        return;
      }
      const names = compactSkillList(skillIds);
      setExecutorButtons(false);
      setReviewFeedback("yellow", "正在检查批量发布", `检查只读；已勾选项会检查 ${names}。`);
      setExecutorStatus("publish check", `正在检查 ${skillIds.length} 个 skill 是否可发布到中央仓库。`, "yellow");
      try {
        const checked = [];
        for (const candidate of candidates) {
          const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/local-skill/publish-dry-run`, {
            method: "POST",
            cache: "no-store",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: candidate.sourcePath }),
          });
          const dryRunPayload = await dryRunResponse.json();
          checked.push(candidate.skillId);
          if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_push) {
            throw new Error(`${candidate.skillId}: ${executorErrorDetail(dryRunPayload)}`);
          }
        }
        showExecutorOutput(formatExecutorResult({
          ok: true,
          mode: "bulk_publish_dry_run",
          checked: checked.length,
          skill_ids: checked,
          safe_to_push: true,
        }));
        setReviewFeedback("green", `检查通过：${skillIds.length} 个 skill`, "下一步确认后，会把已勾选项发布到中央仓库。");
        if (!confirmProtectedWrite({
          word: "PUBLISH",
          title: "确认批量发布到中央仓库",
          will: [
            `把已勾选的 ${skillIds.length} 个本机 skill 发布到中央仓库。`,
            `本次包括：${names}。`,
            "开启本机写入时，首次发布的全局 Skill 会自动建立本机正本，并为适用工具创建软链。",
            "完成后自动刷新本机和中央仓库状态。",
          ],
          willNot: [
            "不会直接安装到其他设备。",
            "不会删除中央仓库已有内容。",
            "不会把项目级 skill 当作全局发布动作。",
          ],
        })) {
          setExecutorStatus("cancelled", "批量发布已取消。", "yellow");
          skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "yellow", "发布已取消", "没有写入中央仓库。", { render: false }));
          renderSkillInventoryFiltered();
          setReviewFeedback("yellow", "已取消", "没有写入中央仓库。");
          return;
        }
        setReviewFeedback("yellow", "正在批量发布", `正在把 ${names} 写入中央仓库；完成后会刷新状态。`);
        setExecutorStatus("publishing", `正在发布 ${skillIds.length} 个 skill 到中央仓库。`, "yellow");
        const published = [], incomplete = [];
        for (const candidate of candidates) {
          const response = await fetch(`${EXECUTOR_URL}/api/local-skill/publish`, {
            method: "POST",
            cache: "no-store",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: candidate.sourcePath, confirm: "PUBLISH" }),
          });
          const payload = await response.json();
          if (!response.ok || !payload.ok) {
            throw new Error(`${candidate.skillId}: ${executorErrorDetail(payload)}`);
          }
          published.push(candidate.skillId);
          const warn = payload.distribution?.ok === false;
          if (warn) incomplete.push(candidate.skillId);
          rememberSkillRowFeedback(candidate.skillId, warn ? "yellow" : "green", "已发布到中央仓库",
            warn ? "本机分发未完成，请核对本机正本和工具副本。" : "正在刷新仓库及工具状态。", { render: false });
        }
        showExecutorOutput(formatExecutorResult({
          ok: true,
          mode: "bulk_publish",
          published: published.length,
          skill_ids: published,
        }));
        setReviewFeedback(incomplete.length ? "yellow" : "green", `已发布 ${published.length} 个 skill`,
          incomplete.length ? `本机分发未完成的 Skill 有 ${compactSkillList(incomplete)}。` : "正在刷新仓库及工具状态。");
        setExecutorStatus("published", `${published.length} 个 skill 已发布到中央仓库。`, "green");
        await refreshLocalWorkspace({ quiet: true });
        await refresh(true);
      } catch (err) {
        skillIds.forEach((skillId) => rememberSkillRowFeedback(skillId, "red", "批量发布失败", String(err), { render: false }));
        renderSkillInventoryFiltered();
        setReviewFeedback("red", "批量发布失败", String(err));
        setExecutorStatus("failed", "批量发布失败，请查看执行输出。", "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function toggleMacToolSkill(input) {
      const wasInstalled = input.dataset.installed === "true";
      input.checked = wasInstalled;
      if (wasInstalled) {
        return uninstallMacToolSkill(input);
      }
      return installCentralSkillToTool(input);
    }

    async function uninstallMacToolSkill(button) {
      const skillId = button.dataset.skillId || "";
      const toolId = button.dataset.toolId || "";
      const toolLabel = button.dataset.toolLabel || toolId || "工具";
      const clientName = currentClientName();
      if (!skillId || !toolId) return;
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行移除检查。", "yellow");
        return;
      }
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp(`${toolLabel} skill 目录`);
        return;
      }
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查移除 ${skillId}`, `检查只读；先确认 ${skillId} 当前在 ${clientName} 的 ${toolLabel} 目录里。`);
      setExecutorStatus("remove check", `正在检查从 ${toolLabel} 移除 ${skillId}。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-uninstall-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], tool_id: toolId }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_uninstall || Number(dryRunPayload.planned || 0) <= 0) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillId}`, `下一步确认后，会从 ${clientName} 的 ${toolLabel} 移走，并保留备份。共享库不会变化。`);
        if (!confirmProtectedWrite({
          word: "REMOVE",
          title: `确认从 ${toolLabel} 移除：${skillId}`,
          will: [
            `把 ${skillId} 从 ${clientName} 的 ${toolLabel} 可发现目录移走。`,
            "把原目录放进 .skill-sync-removed 备份目录。",
            "完成后自动刷新本机工具状态。",
          ],
          willNot: [
            "不会删除共享库内容。",
            "不会修改其他设备。",
            "不会修改其他工具目录。",
          ],
        })) {
          setExecutorStatus("cancelled", `从 ${toolLabel} 移除已取消。`, "yellow");
          rememberSkillRowFeedback(skillId, "yellow", "移除已取消", `没有修改 ${toolLabel} 目录。`);
          setReviewFeedback("yellow", "已取消", `没有修改 ${toolLabel} 目录。`);
          return;
        }
        setReviewFeedback("yellow", `正在移除 ${skillId}`, `正在从 ${clientName} 的 ${toolLabel} 移走，并保留备份。`);
        setExecutorStatus("removing", `正在从 ${toolLabel} 移除 ${skillId}。`, "yellow");
        const uninstallResponse = await fetch(`${EXECUTOR_URL}/api/mac-tool-uninstall`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], tool_id: toolId, confirm: "REMOVE" }),
        });
        const uninstallPayload = await uninstallResponse.json();
        showExecutorOutput(formatExecutorResult(uninstallPayload));
        if (!uninstallResponse.ok || !uninstallPayload.ok) {
          throw new Error(executorErrorDetail(uninstallPayload));
        }
        rememberLocalToolChanges([skillId], toolId, "removed");
        rememberSkillRowFeedback(skillId, "green", `已从 ${toolLabel} 移除`, "本机状态正在刷新；文件已保留在移除备份目录。", { render: false });
        setReviewFeedback("green", `${skillId} 已从 ${toolLabel} 移除`, "本机状态正在刷新；文件已保留在移除备份目录。");
        setExecutorStatus("removed", `${skillId} 已从 ${clientName} 的 ${toolLabel} 移除。`, "green");
        await refreshAfterLocalToolOperation();
      } catch (err) {
        rememberSkillRowFeedback(skillId, "red", `从 ${toolLabel} 移除失败`, String(err));
        setReviewFeedback("red", `从 ${toolLabel} 移除失败`, String(err));
        setExecutorStatus("failed", `从 ${toolLabel} 移除失败，请查看执行输出。`, "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function deprecateCentralSkill(button) {
      const skillId = button.dataset.skillId || "";
      if (!skillId) return;
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行废弃检查。", "yellow");
        return;
      }
      if (!executorAllowPublish) {
        showCentralMutationGateHelp(skillId, "标记废弃");
        return;
      }
      const reason = window.prompt(`为什么要废弃 ${skillId}？可留空。`, "") || "";
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查废弃 ${skillId}`, "检查只读；确认共享库当前版本仍是本机看到的版本。");
      setExecutorStatus("deprecate check", `正在检查 ${skillId} 的共享库废弃操作。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/central-deprecate-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], reason }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_deprecate) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillId}`, "下一步确认后，只会标记共享库状态为已废弃；不会删除文件。");
        if (!confirmProtectedWrite({
          word: "DEPRECATE",
          title: `确认标记废弃：${skillId}`,
          will: [
            `把共享库里的 ${skillId} 标记为已废弃。`,
            "只上传新的 index.json。",
            "保留原 skill archive，后续仍可恢复或审计。",
          ],
          willNot: [
            "不会删除 WebDAV 上的 zip 或历史文件。",
            "不会移除本机或其他设备已经安装的 skill。",
            "不会修改 OpenClaw 服务。",
          ],
        })) {
          setExecutorStatus("cancelled", "标记废弃已取消。", "yellow");
          setReviewFeedback("yellow", "已取消", "没有写入共享库。");
          return;
        }
        setReviewFeedback("yellow", `正在标记废弃 ${skillId}`, "正在上传新的共享库 index；原文件保留。");
        setExecutorStatus("deprecating", `正在标记 ${skillId} 为已废弃。`, "yellow");
        const response = await fetch(`${EXECUTOR_URL}/api/central-deprecate`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], reason, confirm: "DEPRECATE" }),
        });
        const payload = await response.json();
        showExecutorOutput(formatExecutorResult(payload));
        if (!response.ok || !payload.ok) {
          throw new Error(executorErrorDetail(payload));
        }
        setReviewFeedback("green", `${skillId} 已标记废弃`, "共享库状态正在刷新；已安装设备不会被自动删除。");
        setExecutorStatus("deprecated", `${skillId} 已标记为共享库废弃。`, "green");
        await refreshLocalWorkspace();
        await refresh(true);
      } catch (err) {
        setReviewFeedback("red", "标记废弃失败", String(err));
        setExecutorStatus("failed", "标记废弃失败，请查看执行输出。", "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function reactivateCentralSkill(button) {
      const skillId = button.dataset.skillId || "";
      if (!skillId) return;
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行恢复可用检查。", "yellow");
        return;
      }
      if (!executorAllowPublish) {
        showCentralMutationGateHelp(skillId, "恢复可用");
        return;
      }
      const reason = window.prompt(`为什么要恢复可用 ${skillId}？可留空。`, "") || "";
      setExecutorButtons(false);
      setReviewFeedback("yellow", `正在检查恢复可用 ${skillId}`, "检查只读；确认共享库当前版本仍是本机看到的版本。");
      setExecutorStatus("reactivate check", `正在检查 ${skillId} 的共享库恢复可用操作。`, "yellow");
      try {
        const dryRunResponse = await fetch(`${EXECUTOR_URL}/api/central-reactivate-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], reason }),
        });
        const dryRunPayload = await dryRunResponse.json();
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunResponse.ok || !dryRunPayload.ok || !dryRunPayload.safe_to_reactivate) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        setReviewFeedback("green", `检查通过：${skillId}`, "下一步确认后，只会恢复共享库可用状态；不会自动安装到设备。");
        if (!confirmProtectedWrite({
          word: "REACTIVATE",
          title: `确认恢复可用：${skillId}`,
          will: [
            `把共享库里的 ${skillId} 从已废弃恢复为可用状态。`,
            "只上传新的 index.json。",
            "恢复后可再次选择安装到本机工具。",
          ],
          willNot: [
            "不会修改 WebDAV 上的 zip 或历史文件。",
            "不会自动安装到 Mac、OpenClaw 或其他设备。",
            "不会修改 OpenClaw 服务。",
          ],
        })) {
          setExecutorStatus("cancelled", "恢复可用已取消。", "yellow");
          setReviewFeedback("yellow", "已取消", "没有写入共享库。");
          return;
        }
        setReviewFeedback("yellow", `正在恢复可用 ${skillId}`, "正在上传新的共享库 index；原文件保持不变。");
        setExecutorStatus("reactivating", `正在恢复 ${skillId} 的可用状态。`, "yellow");
        const response = await fetch(`${EXECUTOR_URL}/api/central-reactivate`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId], reason, confirm: "REACTIVATE" }),
        });
        const payload = await response.json();
        showExecutorOutput(formatExecutorResult(payload));
        if (!response.ok || !payload.ok) {
          throw new Error(executorErrorDetail(payload));
        }
        setReviewFeedback("green", `${skillId} 已恢复可用`, "共享库状态正在刷新；需要安装到工具时再在清单中选择。");
        setExecutorStatus("reactivated", `${skillId} 已恢复共享库可用状态。`, "green");
        await refreshLocalWorkspace();
        await refresh(true);
      } catch (err) {
        setReviewFeedback("red", "恢复可用失败", String(err));
        setExecutorStatus("failed", "恢复可用失败，请查看执行输出。", "red");
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    function loadPendingSkillPublications() {
      try {
        const entries = JSON.parse(sessionStorage.getItem("pendingSkillPublications") || "[]");
        return new Map(entries.filter(([id, receipt]) => typeof id === "string" && receipt && receipt.snapshotId && Number.isFinite(receipt.at)));
      } catch { return new Map(); }
    }

    function savePendingSkillPublications() {
      try { sessionStorage.setItem("pendingSkillPublications", JSON.stringify([...pendingSkillPublications])); }
      catch { /* The current page still holds the receipts if storage is unavailable. */ }
    }

    function reconcileSkillPublications(inventory, snapshotId) {
      if (!pendingSkillPublications.size) return;
      const items = (inventory || {}).items || [];
      for (const [id, receipt] of pendingSkillPublications) {
        const item = items.find((entry) => entry.skill_id === id);
        const central = (item || {}).central || {};
        const confirmed = central.state === "published" && (receipt.digest
          ? central.content_hash === receipt.digest : snapshotId === receipt.snapshotId);
        if (!confirmed && Date.now() - receipt.at < 180000) continue;
        pendingSkillPublications.delete(id);
        savePendingSkillPublications();
        const detail = confirmed ? `已核对仓库发布内容，上传版本 ${receipt.snapshotId}。`
          : `已收到版本 ${receipt.snapshotId} 的上传回执。仓库清单仍待核实，请刷新后再决定是否更新。`;
        rememberSkillRowFeedback(id, confirmed && !receipt.localWarning ? "green" : "yellow",
          confirmed ? "仓库已确认本次发布内容" : "已上传 · 确认超时", detail + (receipt.localNote || ""));
      }
    }

    function skillPublishFeedback(skillId, kind, title, detail) {
      rememberSkillRowFeedback(skillId, kind, title, detail);
      showToolActionToast(kind, title, detail);
      setReviewFeedback(kind, title, detail);
    }

    async function fetchSkillPublishResult(endpoint, body, timeoutMs = 120000) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const response = await fetch(`${EXECUTOR_URL}${endpoint}`, {
          method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body), signal: controller.signal,
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(executorErrorDetail(payload));
        return payload;
      } catch (err) {
        if (controller.signal.aborted || err.name === "AbortError") {
          const error = new Error(endpoint.endsWith("-dry-run")
            ? "发布检查超时，没有提交上传；请稍后重试。"
            : "发布请求超时，执行端可能仍在处理，结果尚未确认；请先刷新核对仓库，避免重复发布。");
          error.publishResultUnknown = !endpoint.endsWith("-dry-run");
          throw error;
        }
        throw err;
      } finally { clearTimeout(timer); }
    }

    async function unifyInventorySkill(item, plan) {
      const id = item.skill_id;
      if (activeSkillPublishId || pendingSkillPublications.has(id)) return;
      if (!executorAvailable || !executorAllowLocalWrites || (!plan.localOnly && !executorAllowPublish)) {
        skillPublishFeedback(id,"yellow","请检查本机助手权限",plan.localOnly ? "需要本机写入权限" : "需要本机写入和发布权限");
        return;
      }
      const request = {skill_id:id, path:plan.sourcePath, digest:plan.digest, remote_hash:item.central.content_hash};
      activeSkillPublishId = id;
      setExecutorButtons(false);
      try {
        const preview = await fetchSkillPublishResult("/api/local-skill/unify-dry-run",request);
        const changes = [`最新版来源：${plan.sourcePath}`];
        if (preview.upload) changes.push("更新远程仓库并核实发布包。");
        if (preview.update_local) changes.push("将此版本设为本机正本，备份已有正本。");
        if (preview.copies.length) changes.push(`备份并替换以下工具的实体目录，含独立修改，改为软链：${preview.copies.join("、")}`);
        if (!await confirmSkillWrite({word:"UNIFY",confirmLabel:"确认统一",title:`统一 ${id} 的版本`,
          will:changes,willNot:["不改动其他设备、项目目录和插件来源。",...(preview.upload ? [] : ["不上传文件。"])]})) return;
        skillPublishFeedback(id,"yellow",preview.upload ? "正在上传 · 等待仓库确认" : "正在统一本机副本","确认仓库内容后切换软链。");
        const result = await fetchSkillPublishResult("/api/local-skill/unify",{...request,revision:preview.revision,confirm:"UNIFY"});
        if (result.upload) {
          pendingSkillPublications.set(id,{snapshotId:result.snapshot_id,digest:plan.digest,at:Date.now()});
          savePendingSkillPublications();
        }
        skillPublishFeedback(id,"green","本机已统一",`已切换 ${result.copies.length} 个工具。备份：${result.backup_path}`);
        await refreshLocalWorkspace();
        await refresh(true);
      } catch (err) {
        skillPublishFeedback(id,"yellow","请核对统一结果",err.message);
      } finally {
        activeSkillPublishId="";
        setExecutorButtons(executorAvailable);
      }
    }


    async function publishInventorySkill(button) {
      const skillId = button.dataset.skillId || "";
      const sourcePath = button.dataset.sourcePath || "";
      if (activeSkillPublishId || pendingSkillPublications.has(skillId)) return;
      if (!skillId || !sourcePath) {
        showToolActionToast("yellow", "无法开始发布", "缺少本机来源，请刷新列表后重试。");
        return;
      }
      const item = ((currentSkillInventoryModel || {}).items || []).find((entry) => entry.skill_id === skillId);
      if (!item) {
        skillPublishFeedback(skillId, "yellow", "列表状态已变化", "请刷新列表后重新选择，没有执行发布。");
        return;
      }
      const plan = skillRowPublishPlan(item);
      if (!plan.allowed || plan.sourcePath !== sourcePath || Boolean(plan.adopt) !== (button.dataset.adopt === "true") || Boolean(plan.unify) !== (button.dataset.unify === "true")) {
        skillPublishFeedback(skillId, "yellow", "发布来源已变化", "已保留当前内容，请刷新列表后重新选择，没有执行发布。");
        return;
      }
      if (plan.unify) return unifyInventorySkill(item,plan);
      if (!executorAvailable) {
        skillPublishFeedback(skillId, "yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        setExecutorStatus("not ready", "本机助手未在线，不能执行保存检查。", "yellow");
        return;
      }
      if (!executorAllowPublish) {
        showInventoryPublishGateHelp(skillId);
        return;
      }
      activeSkillPublishId = skillId;
      setExecutorButtons(false);
      skillPublishFeedback(skillId, "yellow", `正在检查保存 ${skillId}`, "检查只读；先确认这个本机 skill 可以写入共享库。");
      setExecutorStatus("local publish check", `正在检查 ${skillId} 的共享库保存。`, "yellow");
      try {
        const request = plan.adopt ? {path:sourcePath, adopt_marketplace:true} : {path:sourcePath};
        const dryRunPayload = await fetchSkillPublishResult("/api/local-skill/publish-dry-run", request);
        showExecutorOutput(formatExecutorResult(dryRunPayload));
        if (!dryRunPayload.safe_to_push) {
          throw new Error(executorErrorDetail(dryRunPayload));
        }
        if (dryRunPayload.mode === "noop" || (dryRunPayload.item || {}).plan_action === "noop") {
          skillPublishFeedback(skillId, "yellow", "无需更新，未上传文件", "所选来源与仓库快照一致；其他工具副本的差异需分别检查。可点击对应工具图标查看或安装仓库版本。");
          setExecutorStatus("noop", "所选来源与仓库快照一致，没有上传。", "yellow");
          await refreshLocalWorkspace();
          await refresh(true);
          return;
        }
        skillPublishFeedback(skillId, "green", `检查通过：${skillId}`, "下一步确认后，会把这个 skill 保存到共享库。");
        if (!(await confirmSkillWrite({
          word: "PUBLISH",
          confirmLabel: "确认发布",
          title: plan.adopt ? `将市场安装的 ${skillId} 纳入共享仓库？` : `确认发布到远程仓库：${skillId}`,
          will: [
            `把 ${currentClientName()} 上的 ${skillId} 保存到共享库。`,
            `来源：${sourcePath}`,
            "只处理这一个 skill。",
            ...(plan.adopt ? ["纳入后，其他设备可从共享仓库安装这个市场技能。"] : []),
            ...(dryRunPayload.distribution?.planned ? ["自动建立本机只读正本，为适用工具创建软链。相同副本先备份，有差异的副本保留。"] : []),
            "完成后自动刷新本机和共享库状态。",
          ],
          willNot: [
            dryRunPayload.distribution?.planned ? "不会直接安装到其他设备。" : "不会安装到 OpenClaw、Windows 或其他工具。",
            "不会删除共享库已有内容。",
            "不会把项目级 skill 当作全局安装动作。",
          ],
        }))) {
          setExecutorStatus("cancelled", "保存共享库已取消。", "yellow");
          skillPublishFeedback(skillId, "yellow", "保存已取消", "没有写入共享库。");
          return;
        }
        skillPublishFeedback(skillId, "yellow", `正在保存 ${skillId}`, "正在上传共享库快照；完成后会刷新状态。");
        setExecutorStatus("publishing", `正在保存 ${skillId} 到共享库。`, "yellow");
        const payload = await fetchSkillPublishResult("/api/local-skill/publish", { ...request, confirm: "PUBLISH" });
        showExecutorOutput(formatExecutorResult(payload));
        if (payload.mode === "noop" || (payload.item || {}).plan_action === "noop") {
          skillPublishFeedback(skillId, "yellow", "无需更新，未上传文件", "仓库快照已与所选来源一致，没有再次上传；其他工具副本仍可能不同。");
          setExecutorStatus("noop", "没有再次上传。", "yellow");
        } else if (payload.mode !== "publish" || !payload.snapshot_id || Number(payload.uploaded_files || 0) <= 0) {
          skillPublishFeedback(skillId, "yellow", "发布结果待核实", "执行器没有返回有效的上传记录，请刷新并核对仓库后再操作。");
          setExecutorStatus("unknown", "上传记录待核实。", "yellow");
        } else {
          const dist = payload.distribution;
          const localNote = !dist ? "" : dist.ok
            ? `本机正本已就绪，已链接 ${dist.linked.length} 个工具目录。`
            : `本机分发未完成。${dist.error || "已保留有差异的副本 " + (dist.conflicts || []).join("、")}`;
          pendingSkillPublications.set(skillId, {
            snapshotId:payload.snapshot_id, digest:(payload.item || {}).local_hash, at:Date.now(),
            localWarning:dist?.ok === false, localNote,
          });
          savePendingSkillPublications();
          skillPublishFeedback(skillId, "yellow", "已上传 · 等待仓库确认",
            `已写入 ${payload.uploaded_files} 个文件，版本 ${payload.snapshot_id}。正在自动核对仓库清单。${localNote}`);
          setExecutorStatus("published", `${skillId} 已上传到远程仓库。`, "green");
        }
        await Promise.all([refreshLocalWorkspace(), refresh(true)]);
      } catch (err) {
        skillPublishFeedback(skillId, err.publishResultUnknown ? "yellow" : "red", err.publishResultUnknown ? "发布结果待确认" : "保存共享库失败", String(err));
        setExecutorStatus(err.publishResultUnknown ? "unknown" : "failed", err.publishResultUnknown ? "发布结果待确认，请先刷新核对。" : "保存共享库失败，请查看执行输出。", err.publishResultUnknown ? "yellow" : "red");
      } finally {
        activeSkillPublishId = "";
        setExecutorButtons(executorAvailable);
      }
    }

    async function generateConflictPackage(button) {
      const skillId = button.dataset.skillId || "";
      const peerId = button.dataset.peerId || "";
      const reviewKey = button.dataset.reviewKey || "";
      const endpoint = conflictPackageEndpoint(peerId);
      if (!endpoint) {
        setReviewFeedback("yellow", `${skillId} 暂不能生成差异报告`, "这个设备还没有接入差异报告执行器。");
        return;
      }
      if (!executorAvailable) {
        setReviewFeedback("yellow", "本机助手未连接", `请先让${currentClientHelperName()}在线。`);
        return;
      }
      setExecutorButtons(false);
      setExecutorStatus("conflict package", `正在生成 ${skillId} 的差异报告。`, "yellow");
      setReviewFeedback("yellow", `正在生成 ${skillId} 差异报告`, "这是只读诊断，不会写共享库，也不会改设备 skill 目录。");
      try {
        const response = await fetch(`${EXECUTOR_URL}${endpoint}`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId] }),
        });
        const payload = await response.json();
        showExecutorOutput(formatExecutorResult(payload));
        if (!response.ok || !payload.ok) throw new Error(executorErrorDetail(payload));
        const packages = Array.isArray(payload.packages) ? payload.packages : [];
        const packagePath = packages.length > 0 ? text(packages[0].path) : text((payload.result || {}).out || payload.out);
        updateReviewTaskResult(reviewKey || skillId, { label: "差异报告已生成", kind: "yellow", publishReady: false });
        setExecutorStatus("needs decision", `${skillId} 差异报告已生成。`, "yellow");
        renderConflictResolutionPanel(skillId, packages);
        setReviewFeedback(
          "yellow",
          `${skillId} 差异报告已生成`,
          packagePath
            ? "下一步在上方选择：保留 OpenClaw 版、保留共享库版，或手动合并。路径已折叠在诊断里。"
            : "下一步在上方选择：保留 OpenClaw 版、保留共享库版，或手动合并。",
        );
      } catch (err) {
        setExecutorStatus("failed", "差异报告生成失败，请查看输出。", "red");
        setReviewFeedback("red", "差异报告生成失败", String(err));
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    function conflictPackageEndpoint(peerId) {
      if (peerId === "oc-vps" || peerId === "openclaw") return "/api/openclaw-conflict-package";
      return "";
    }

    function centralRestoreEndpointBase(peerId) {
      if (peerId === "mac") return "/api/mac-central-restore";
      if (peerId === "oc-vps" || peerId === "openclaw") return "/api/openclaw-central-restore";
      return "";
    }

    function executorErrorDetail(payload) {
      if (!payload) return "请查看下方执行输出。";
      if (executorPayloadIsStaleSourceChange(payload)) return staleSourceChangeDetail(payload);
      if (payload.error) return text(payload.error);
      const stderr = text(payload.stderr_tail || "").trim();
      if (stderr) return stderr.split("\n").slice(-2).join(" / ");
      const stdout = text(payload.stdout_tail || "").trim();
      if (stdout) return stdout.split("\n").slice(-2).join(" / ");
      return "请查看下方执行输出。";
    }

    function executorPayloadIsStaleSourceChange(payload) {
      if (!payload) return false;
      const detail = [
        payload.error,
        payload.stderr_tail,
        payload.stdout_tail,
      ].map((value) => text(value || "")).join("\n");
      return detail.includes("skill changed since blocked report was generated")
        || detail.includes("stale_or_non_publish_skills_skipped=true");
    }

    function staleSourceChangeDetail(payload) {
      const detail = [
        payload && payload.error,
        payload && payload.stderr_tail,
        payload && payload.stdout_tail,
      ].map((value) => text(value || "")).join("\n");
      const match = detail.match(/skill changed since blocked report was generated: ([^\s]+) \(([^)]+)\)/);
      const skill = match ? match[1] : "这个 skill";
      return `${skill} 在检查/保存期间又发生变化，sidecar 已保护性拒绝写入共享库。等 OpenClaw 这轮修改结束后，刷新状态并重新检查即可。`;
    }

    async function runExecutorActionForSkill(skillId, reviewKey) {
      if (!executorAvailable || !skillId) return;
      const reviewItem = currentReviewQueueItems.find((item) => reviewItemKey(item) === reviewKey)
        || currentReviewQueueItems.find((item) => item.skill_id === skillId);
      if (isDeferredSourceChange(reviewItem)) {
        setReviewFeedback("yellow", `${skillId} 已暂时搁置`, "当前不用处理；需要重新检查或保存时再取消搁置。");
        return;
      }
      if (reviewIsDeleteItem(reviewItem)) {
        const restoreTarget = restoreDeviceLabel(reviewItem);
        if (reviewCanRestoreFromCentral(reviewItem)) {
          updateReviewTaskResult(reviewItem, { label: "准备找回", kind: "yellow", publishReady: false });
          await restoreCentralSkill({
            dataset: {
              skillId,
              peerId: text(reviewItem.peer_id || ""),
              reviewKey: reviewItemKey(reviewItem),
            },
          });
          return;
        }
        updateReviewTaskResult(reviewItem, { label: "删除待决策", kind: "yellow", publishReady: false });
        setReviewFeedback(
          "yellow",
          `${skillId} 是删除确认项`,
          reviewItem.status_action === "local_deleted"
            ? `${restoreTarget} 缺失但共享库仍保留。下一步不是保存；请决定恢复到 ${restoreTarget}，或在共享库标记下架/软删除。`
            : "共享库已删除但本机仍保留。请决定重新保存本机版本；物理删除只走中央仓库专门入口。",
        );
        showExecutorOutput(
          [
            `skill=${skillId}`,
            `status_action=${text(reviewItem.status_action)}`,
            `category=${text(reviewItem.category)}`,
            "safe_to_push=false",
            "next_action=restore_local_or_central_deprecate",
            "",
            "说明：删除类待审不会走保存按钮。sidecar 当前不会通过这个按钮物理删除共享库文件。",
          ].join("\n"),
        );
        return;
      }
      if (reviewItem && reviewItem.category === "conflict") {
        updateReviewTaskResult(reviewItem, { label: "版本待确认", kind: "yellow", publishReady: false });
        setReviewFeedback("yellow", `${skillId} 是版本差异项`, "不能一键保存；先查看只读差异报告，再按推荐恢复、保存或手动处理。");
        return;
      }
      setExecutorButtons(false);
      setExecutorStatus("dry-run", `正在检查 ${skillId}，请稍等。`, "yellow");
      setReviewFeedback("yellow", `正在检查 ${skillId}`, "检查只读，不会写入共享库。");
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/openclaw-approved-push-dry-run`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: [skillId] }),
        });
        const payload = await response.json();
        showExecutorOutput(formatExecutorResult(payload));
        if (payload.ok && payload.safe_to_push) {
          setExecutorStatus("检查通过", `${skillId} 检查通过：可以保存。`, "green");
          updateReviewTaskResult(reviewItem || skillId, { label: "检查通过", kind: "green", publishReady: true });
          setReviewFeedback("green", `${skillId} 检查通过`, "可以继续保存到共享库。");
        } else if (payload.ok) {
          setExecutorStatus("needs review", `${skillId} 检查完成，但还不能保存，请看输出。`, "yellow");
          updateReviewTaskResult(reviewItem || skillId, { label: "需复核", kind: "yellow", publishReady: false });
          setReviewFeedback("yellow", `${skillId} 需要复核`, "检查完成但还不能保存，请查看执行输出。");
        } else {
          if (executorPayloadIsStaleSourceChange(payload)) {
            const detail = staleSourceChangeDetail(payload);
            setExecutorStatus("needs review", detail, "yellow");
            updateReviewTaskResult(reviewItem || skillId, { label: "源端仍在修改", kind: "yellow", publishReady: false });
            setReviewFeedback("yellow", `${skillId} 仍在修改，已拒绝保存`, detail);
            await refreshOpenclawPeerStatus("正在刷新 OpenClaw 状态", "保存已被拒绝；这里只重新读取 OpenClaw 最新队列。");
            await refresh(true);
            return;
          }
          setExecutorStatus("failed", payload.error || `${skillId} 检查失败，请查看输出。`, "red");
          updateReviewTaskResult(reviewItem || skillId, { label: "检查失败", kind: "red", publishReady: false });
          setReviewFeedback("red", `${skillId} 检查失败`, payload.error || "请查看执行输出。");
        }
      } catch (err) {
        showExecutorOutput(String(err));
        setExecutorStatus("failed", "本机助手调用失败，请确认本机服务仍在线。", "red");
        updateReviewTaskResult(reviewItem || skillId, { label: "调用失败", kind: "red", publishReady: false });
        setReviewFeedback("red", "本机助手调用失败", `请确认${currentClientHelperName()}仍在线。`);
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    function formatExecutorResult(payload) {
      const resultReason = (payload && typeof payload.result_reason === "string" && payload.result_reason.trim())
        ? payload.result_reason
        : (payload && payload.result && typeof payload.result.reason === "string" && payload.result.reason.trim())
          ? payload.result.reason
          : "";
      const lines = [
        `ok=${text(payload.ok)}`,
        `mode=${text(payload.mode)}`,
        `exit_code=${text(payload.exit_code)}`,
        `safe_to_push=${text(payload.safe_to_push)}`,
        `safe_to_restore=${text(payload.safe_to_restore)}`,
        `approved=${text(payload.approved)}`,
        `restored=${text(payload.restored)}`,
        `uploaded_files=${text(payload.uploaded_files)}`,
        `snapshot_id=${text(payload.snapshot_id)}`,
        `skill_id=${text(payload.skill_id)}`,
        `conflicts=${text(payload.total_conflicts)}`,
        `skills=${Array.isArray(payload.approved_skill_ids) ? payload.approved_skill_ids.join(", ") : text(payload.approved_skill_ids)}`,
        `command=${text(payload.command)}`,
      ];
      if (resultReason) {
        lines.push(`reason=${resultReason}`);
      }
      if (payload.error) lines.push(`error=${payload.error}`);
      if (payload.stderr_tail) lines.push(`\nstderr:\n${payload.stderr_tail}`);
      if (payload.stdout_tail) lines.push(`\nstdout:\n${payload.stdout_tail}`);
      return lines.join("\n");
    }

    function showExecutorOutput(value) {
      $("executor-output").style.display = "block";
      $("executor-output").textContent = value;
    }

    function renderWorkbench(dashboard) {
      renderPlainDetails(dashboard);
      renderLocalWorkspace(dashboard.local_workspace || {});
      renderCentralRepository(dashboard.central_repository || {});
      renderDeviceMap(dashboard.device_map || {});
      renderSkillInventory(dashboard.skill_inventory || {});
      renderWorkspaceOverviewSummary(dashboard);
      if (!executorAvailable) {
        checkExecutor();
      }
    }

    function renderWorkspaceOverviewSummary(dashboard) {
      const local = dashboard.local_workspace || {};
      const central = dashboard.central_repository || {};
      const map = dashboard.device_map || {};
      const deviceCount = otherDeviceItems(map.items).length;
      $("workspace-overview-summary").textContent = `这里只是高级明细；日常操作请回到页面顶部页签。共享库和 ${text(deviceCount)} 台其他设备只读展示。`;
    }

    function renderPlainDetails(dashboard) {
      const local = dashboard.local_workspace || {};
      const central = dashboard.central_repository || {};
      const deviceMap = dashboard.device_map || {};
      const devices = Array.isArray(deviceMap.items) ? deviceMap.items : [];
      const openclaw = devices.find((device) => device.id === "oc-vps" || device.id === "openclaw") || {};
      const blockedItems = Array.isArray(dashboard.blocked_items) ? dashboard.blocked_items : [];
      const conflictItems = blockedItems.filter((item) => item.category === "conflict" || item.status_action === "conflict");
      const openclawAction = conflictItems.length > 0
        ? `有 ${conflictItems.length} 个版本差异，回到上方任务卡处理。`
        : (Number(openclaw.blocked || 0) > 0 ? "有确认项，回到上方任务卡处理。" : "不用操作。");
      const cards = [
        {
          title: "Mac 本机",
          state: local.health || "green",
          line: "本机可以扫描、安装和显式保存 skill。",
          action: Number(local.blocked || 0) > 0 ? "有需要你确认的本机事项。" : "当前不用处理本机。",
        },
        {
          title: "共享库",
          state: central.health || "green",
          line: `共享库收录 ${text(central.total_skills)} 个 skill。`,
          action: "不要直接编辑；只接受确认后的保存。",
        },
        {
          title: "OpenClaw",
          state: openclaw.health || "unknown",
          line: openclaw.freshness && openclaw.freshness.label
            ? `状态 ${text(openclaw.freshness.label)} 更新。`
            : "等待 OpenClaw Agent 上报。",
          action: openclawAction,
        },
      ];
      $("plain-detail-grid").innerHTML = cards.map((card) => `
        <article class="plain-detail-card">
          <div class="plain-detail-head">
            <div class="plain-detail-title">${escapeHtml(card.title)}</div>
            ${pill(plainHealthLabel(card.state), deviceKind(card.state))}
          </div>
          <div class="plain-detail-line">${escapeHtml(card.line)}</div>
          <div class="plain-detail-action">${escapeHtml(card.action)}</div>
        </article>
      `).join("");
    }

    function plainHealthLabel(value) {
      if (value === "green") return "正常";
      if (value === "yellow") return "有提醒";
      if (value === "red") return "异常";
      if (value === "not_configured") return "未接入";
      return "未知";
    }

    function renderSkillInventory(inventory) {
      const model = inventoryWithLiveLocal(inventory || {});
      currentSkillInventoryModel = model;
      $("skill-inventory-summary").textContent = model.total > 0
        ? `${text(model.total)} 个 skill；点开只看安装矩阵，实际操作仍在当前设备客户端完成。`
        : "等待共享库或本机客户端上报 skill 清单。";
      $("skill-inventory-total").textContent = text(model.total);
      $("skill-inventory-published").textContent = text(model.published);
      $("skill-inventory-unpublished").textContent = text(model.unpublished);
      $("skill-inventory-project").textContent = text(model.project);
      renderSkillInventoryWorkbench(model.items || []);
      renderSkillInventoryToolOverview(model.items || []);
      renderSkillInventoryDeviceToolOverview(model.items || []);
      renderSkillInventoryTriage(model.items || []);
      renderSkillInventoryFiltered();
    }

    const SKILL_SHORT_DESC = {
      "alibabacloud-cli-guidance": "阿里云CLI管理",
      "aliyun-dms-cli": "阿里云DMS查询",
      "aliyun-sls-query": "阿里云SLS日志",
      "automate": "建Cursor自动化",
      "autoplan": "自动评审流水线",
      "babysit": "盯PR到合并",
      "beijing-recruitment": "北京招聘监控",
      "benchmark": "性能回归检测",
      "benchmark-models": "跨模型基准测试",
      "browse": "无头浏览器测试",
      "browser": "浏览器自动化",
      "calendar": "日历日程管理",
      "canary": "部署后金丝雀",
      "canvas": "建实时React画布",
      "careful": "危险命令防护",
      "chengdu-recruitment": "成都招聘监控",
      "chongqing-recruitment": "重庆招聘监控",
      "claude-code-plugin-release": "插件发版流程",
      "claude-mem": "跨会话记忆",
      "cloud-sync": "记忆云同步",
      "codeup-personal-git": "强制个人Codeup",
      "codex": "Codex代码审查",
      "codex-review-loop": "多轮交叉审查",
      "context-restore": "恢复工作上下文",
      "context-save": "保存工作上下文",
      "create-hook": "建Cursor钩子",
      "create-rule": "建Cursor规则",
      "create-skill": "建Cursor技能",
      "create-subagent": "建子代理",
      "cso": "安全审计模式",
      "daily-report": "早晚报生成",
      "design-consultation": "设计咨询调研",
      "design-html": "生成设计HTML",
      "design-is": "设计十诫审计",
      "design-review": "设计视觉QA",
      "design-shotgun": "多方案设计",
      "devex-review": "开发体验审计",
      "dms-image-audit-gallery-report": "图片任务审计",
      "do": "分阶段执行计划",
      "document-release": "发版文档更新",
      "docx": "Word文档处理",
      "env-setup": "环境配置",
      "evoskill": "技能进化追踪",
      "feishu-image-sender": "飞书发图发文件",
      "feishu-keyword-responder": "飞书关键词回复",
      "feishu-notify": "飞书消息通知",
      "finance-auto": "全自动记账",
      "finance-auto-bookkeeping": "智能自动记账",
      "find-skills": "发现安装技能",
      "freeze": "锁定编辑目录",
      "gold-analysis": "黄金行情分析",
      "gstack": "GStack浏览器",
      "gstack-openclaw-ceo-review": "CEO视角评审",
      "gstack-openclaw-investigate": "根因排查调试",
      "gstack-openclaw-office-hours": "创意评估",
      "gstack-openclaw-retro": "工程周回顾",
      "gstack-upgrade": "升级gstack",
      "guard": "全量安全模式",
      "hackernews-frontpage": "抓HN首页",
      "health": "代码质量看板",
      "hebei-recruitment": "河北招聘监控",
      "how-it-works": "记忆原理说明",
      "investigate": "系统化调试",
      "investment-analysis": "投资标的分析",
      "kg-query": "中央知识图谱",
      "knowledge-agent": "建知识库问答",
      "land-and-deploy": "合并并部署",
      "landing-report": "发布队列看板",
      "lark-approval": "飞书审批",
      "lark-apps": "飞书妙搭部署",
      "lark-attendance": "飞书考勤打卡",
      "lark-base": "飞书多维表格",
      "lark-calendar": "飞书日历日程",
      "lark-cli-adapter": "飞书CLI适配器",
      "lark-contact": "飞书通讯录",
      "lark-doc": "飞书云文档",
      "lark-drive": "飞书云空间",
      "lark-event": "飞书实时事件",
      "lark-im": "飞书即时通讯",
      "lark-mail": "飞书邮箱",
      "lark-markdown": "飞书Markdown",
      "lark-minutes": "飞书妙记",
      "lark-note": "飞书会议纪要",
      "lark-okr": "飞书OKR",
      "lark-openapi-explorer": "飞书原生API",
      "lark-shared": "飞书CLI登录",
      "lark-sheets": "飞书电子表格",
      "lark-skill-maker": "建飞书技能",
      "lark-slides": "飞书幻灯片",
      "lark-task": "飞书任务",
      "lark-vc": "飞书视频会议",
      "lark-vc-agent": "飞书会中机器人",
      "lark-whiteboard": "飞书画板",
      "lark-wiki": "飞书知识库",
      "lark-workflow-meeting-summary": "飞书纪要汇总",
      "lark-workflow-standup-report": "飞书日程摘要",
      "learn": "管理项目学习",
      "learn-codebase": "通读代码库",
      "liblibai-skill": "LiblibAI生图",
      "loop": "循环跑技能",
      "make-pdf": "Markdown转PDF",
      "make-plan": "建实施计划",
      "mcp-builder": "建MCP服务器",
      "mem-search": "搜索记忆库",
      "migrate-to-skills": "迁移为技能",
      "model-router": "模型路由选择",
      "ocr": "多源OCR识别",
      "office-hours": "YC办公时间",
      "oh-my-issues": "聚类GitHub问题",
      "onboard": "上手引导",
      "open-gstack-browser": "开GStack浏览器",
      "pair-agent": "远程代理配对",
      "para-second-brain": "PARA第二大脑",
      "pathfinder": "代码流程图",
      "pdf": "PDF处理",
      "plan-ceo-review": "CEO计划评审",
      "plan-design-review": "设计计划评审",
      "plan-devex-review": "体验计划评审",
      "plan-eng-review": "工程计划评审",
      "plan-tune": "评审自调优",
      "proactive-agent": "主动型代理",
      "pua": "高压逼解问题",
      "puter-image-gen": "Puter生图",
      "qa": "QA测试修bug",
      "qa-only": "只报QA测试",
      "read-wechat-article": "读公众号文章",
      "recruitment-core": "招聘监控核心",
      "recruitment-intel-client": "招聘情报客户端",
      "retro": "工程周回顾",
      "review": "落地前PR审查",
      "review-bugbot": "Bugbot审查",
      "review-security": "安全审查",
      "role-maintainer": "维护会话角色",
      "scrape": "抓网页数据",
      "sdk": "SDK开发指南",
      "searxng": "SearXNG搜索",
      "session-knowledge-manager": "会话知识管理",
      "session-lifetime-manager": "会话生命周期",
      "setup-browser-cookies": "导入浏览器Cookie",
      "setup-deploy": "配置部署",
      "setup-gbrain": "配置gbrain",
      "shell": "跑Shell命令",
      "ship": "发布流程",
      "skill-creator": "创建技能",
      "skill-finder-cn": "查找安装技能",
      "skill-vetter": "技能安全审查",
      "skillify": "抓取流程固化",
      "smart-explore": "AST结构搜索",
      "smart-reporter": "早晚报生成",
      "social-search": "社媒内容搜集",
      "split-to-prs": "拆分为多PR",
      "standup": "跨分支站会",
      "statusline": "配置状态栏",
      "sync-probe-autosync": "同步金丝雀探针",
      "task": "任务清单管理",
      "task-complete-summary": "任务完成总结",
      "task-splitter": "拆分子任务",
      "tavily": "Tavily网搜",
      "tianjin-recruitment": "天津招聘监控",
      "timeline-report": "项目历程报告",
      "trigger-manager": "触发词管理",
      "understand": "建代码知识图",
      "understand-chat": "问答代码库",
      "understand-dashboard": "代码知识看板",
      "understand-diff": "分析代码diff",
      "understand-domain": "提取业务领域",
      "understand-explain": "深讲代码",
      "understand-knowledge": "分析wiki知识库",
      "understand-onboard": "生成上手指南",
      "unfreeze": "解锁编辑目录",
      "update-cli-config": "改CLI配置",
      "update-cursor-settings": "改Cursor设置",
      "using-superpowers": "技能使用入门",
      "wechat-editorial-automation": "公众号运营自动化",
      "wechat-publisher": "公众号发文",
      "weekly-digests": "项目周报摘要",
      "what-the": "大白话解释",
      "wowerpoint": "生成幻灯片PDF",
      "xiaodi-writer": "小迪公众号写手",
      "zhengzhou-recruitment": "郑州招聘监控",
    };

    function skillShortDesc(id) {
      return SKILL_SHORT_DESC[String(id || "")] || "";
    }

    const SKILL_SOURCE_TOOL_LABELS = {
      "cc-switch": "cc-switch",
      "skillshub": "skillshub",
      "codex": "Codex",
      "cursor": "Cursor",
      "claude-code": "Claude",
      "qoder": "Qoder",
      "doubao": "豆包",
      "workbuddy": "WorkBuddy",
      "deepseek-harness": "DeepSeek Harness",
      "openclaw": "OpenClaw",
    };

    function skillSourceToolLabel(toolId) {
      const id = text(toolId).toLowerCase();
      return SKILL_SOURCE_TOOL_LABELS[id] || text(toolId);
    }

    function skillSourceBadges(item) {
      const tools = Array.isArray(item.installed_tools) ? item.installed_tools : [];
      const badges = tools
        .map((toolId) => text(toolId))
        .filter(Boolean)
        .map((id) => `<span class="skill-source-badge tool-${escapeHtml(id.toLowerCase())}">${escapeHtml(skillSourceToolLabel(id))}</span>`);
      if (badges.length === 0) return "";
      return `<span class="skill-source-badges" aria-label="工具来源">${badges.join("")}</span>`;
    }

    const SKILL_GROUP_LABELS = {
      "lark": "飞书 / Lark",
      "recruitment": "招聘监控",
      "understand": "代码理解",
      "gstack": "GStack 套件",
      "browser": "浏览器 / 抓取",
      "search": "联网搜索",
      "image": "图像 / OCR",
      "doc": "文档 / PDF",
      "aliyun": "阿里云",
      "plan": "规划 / 评审",
      "design": "设计",
      "review": "评审 / 代码审查",
      "deploy": "发布 / 部署",
      "quality": "调试 / 质量 / 复盘",
      "report": "报告 / 汇总",
      "security": "安全 / 防护",
      "session": "会话 / 上下文",
      "task": "任务",
      "memory": "记忆 / 知识",
      "skill": "技能管理",
      "create": "创建 Cursor 资产",
      "config": "配置 / 元技能",
      "finance": "记账 / 投资",
      "wechat": "公众号 / 微信",
      "misc": "其他",
    };

    const SKILL_GROUP_EXPLICIT = {
      "browse": "browser", "browser": "browser", "scrape": "browser", "skillify": "browser",
      "hackernews-frontpage": "browser", "pair-agent": "browser", "setup-browser-cookies": "browser",
      "open-gstack-browser": "gstack",
      "searxng": "search", "tavily": "search", "social-search": "search",
      "liblibai-skill": "image", "puter-image-gen": "image", "ocr": "image", "dms-image-audit-gallery-report": "image",
      "docx": "doc", "pdf": "doc", "make-pdf": "doc", "wowerpoint": "doc",
      "autoplan": "plan", "make-plan": "plan", "office-hours": "plan", "do": "plan",
      "codex": "review", "codex-review-loop": "review", "babysit": "review", "oh-my-issues": "review",
      "ship": "deploy", "land-and-deploy": "deploy", "landing-report": "deploy", "document-release": "deploy",
      "claude-code-plugin-release": "deploy", "split-to-prs": "deploy", "codeup-personal-git": "deploy",
      "investigate": "quality", "health": "quality", "pathfinder": "quality", "what-the": "quality",
      "devex-review": "quality", "retro": "quality", "pua": "quality", "canary": "quality", "smart-explore": "understand",
      "daily-report": "report", "smart-reporter": "report", "weekly-digests": "report", "timeline-report": "report", "standup": "report",
      "cso": "security", "careful": "security", "guard": "security", "freeze": "security", "unfreeze": "security",
      "role-maintainer": "session", "trigger-manager": "session", "proactive-agent": "session",
      "claude-mem": "memory", "mem-search": "memory", "how-it-works": "memory", "cloud-sync": "memory",
      "knowledge-agent": "memory", "para-second-brain": "memory", "kg-query": "memory", "learn": "memory", "learn-codebase": "memory",
      "find-skills": "skill", "evoskill": "skill", "using-superpowers": "skill", "migrate-to-skills": "skill",
      "automate": "config", "env-setup": "config", "statusline": "config", "model-router": "config",
      "mcp-builder": "config", "sdk": "config", "loop": "config", "onboard": "config", "canvas": "config",
      "shell": "config", "sync-probe-autosync": "config", "calendar": "config",
      "gold-analysis": "finance", "investment-analysis": "finance",
      "alibabacloud-cli-guidance": "aliyun",
      "read-wechat-article": "wechat", "xiaodi-writer": "wechat",
    };

    function skillGroupOf(id) {
      const s = String(id || "");
      let g = SKILL_GROUP_EXPLICIT[s];
      if (!g) {
        if (s.startsWith("lark-") || s.startsWith("feishu-")) g = "lark";
        else if (s.endsWith("-recruitment") || s.startsWith("recruitment")) g = "recruitment";
        else if (s.startsWith("understand")) g = "understand";
        else if (s.startsWith("gstack")) g = "gstack";
        else if (s.startsWith("plan")) g = "plan";
        else if (s.startsWith("design")) g = "design";
        else if (s.startsWith("review")) g = "review";
        else if (s.startsWith("wechat")) g = "wechat";
        else if (s.startsWith("aliyun")) g = "aliyun";
        else if (s.startsWith("finance")) g = "finance";
        else if (s.startsWith("create-")) g = "create";
        else if (s.startsWith("session-") || s.startsWith("context-")) g = "session";
        else if (s.startsWith("setup") || s.startsWith("update-")) g = "config";
        else if (s.startsWith("task")) g = "task";
        else if (s.startsWith("skill")) g = "skill";
        else if (s.startsWith("benchmark")) g = "quality";
        else if (s.startsWith("qa")) g = "quality";
        else if (s.startsWith("learn")) g = "memory";
        else g = "misc";
      }
      return { id: g, label: SKILL_GROUP_LABELS[g] || g };
    }

    // Module evidence follows the selected location, so another device's path
    // or a repository declaration never supplies a local package membership.
    function skillModuleRecords(item, location = 'all') {
      const central = item.central || {};
      if (location === 'repository') return [central];
      const current = inventoryDeviceKey(currentClientId());
      const pairs = skillInstallationPairs(item).filter((record) => {
        const local = inventoryDeviceKey(record.device_id) === current;
        return location === 'local' ? local : (location === 'other' ? !local : true);
      });
      return location === 'local' || location === 'other' ? pairs : [item, central, ...pairs];
    }

    // Reviewed module membership is separate from authorship. Every version
    // in the selected location must be covered; stale or conflicting records
    // never borrow a classification from another device or repository copy.
    function skillReviewedModuleIdentity(item, location = 'all') {
      const records = skillModuleRecords(item, location);
      const hashes = new Set(records.map(record => record.content_hash).filter(Boolean));
      if (!hashes.size || records.some(record => record.tool_id && !record.content_hash)) return null;
      const evidence = (Array.isArray(item.module_evidence) ? item.module_evidence : []).filter(record =>
        record && record.skill_id === item.skill_id && hashes.has(record.content_hash) &&
        typeof record.module_key === 'string' && record.module_key.trim() &&
        typeof record.label === 'string' && record.label.trim());
      if ([...hashes].some(hash => !evidence.some(record => record.content_hash === hash))) return null;
      const identities = new Map(evidence.map(record => [JSON.stringify([record.module_key,record.label]),record]));
      if (identities.size !== 1) return null;
      const record = [...identities.values()][0];
      return {key:record.module_key,label:record.label,hint:'已核对模块关系',mark:record.label.slice(0,1).toUpperCase(),search:`${record.module_key} ${record.label}`};
    }

    function skillProjectModuleIdentity(item, location, owner) {
      if (owner.id !== 'self') return null;
      const projects = new Map(), repositories = new Set();
      let complete = false, invalid = false;
      skillModuleRecords(item, location).forEach((record) => {
        const provenance = record.provenance && typeof record.provenance === 'object' ? record.provenance : {};
        const declared = String(record.ownership || provenance.ownership || provenance.kind || '').toLowerCase();
        if (!['self', 'self-developed', 'first-party', '自研'].includes(declared)) return;
        const project = record.project && typeof record.project === 'object' ? record.project : {};
        const id = String(project.id || record.project_id || '').trim();
        if (!id || !provenance.repository) { invalid = true; return; }
        projects.set(id, String(project.name || record.project_name || id));
        let repository = '';
        if (provenance.repository) {
          try {
            const url = new URL(String(provenance.repository));
            const path = url.pathname.replace(/\/+$/, '').replace(/\.git$/i, '');
            if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password || url.search || url.hash || path.split('/').filter(Boolean).length < 2) throw new Error('not a repository identity');
            repository = `${url.origin}${path}`;
            repositories.add(repository);
          } catch (_) { invalid = true; }
        }
        if (id && repository) complete = true;
      });
      if (invalid || !complete || projects.size !== 1 || repositories.size !== 1) return null;
      const [id, name] = [...projects][0], repository = [...repositories][0];
      const labels = {'fleet-ops':'Fleet Ops', 'kg-hub':'KG Hub', 'zhaopin':'招聘监控', 'wechat':'公众号 / WeChat'};
      const label = labels[id] || name;
      const key = `project:${JSON.stringify([id, repository])}`;
      return {key, label, hint:`自研项目 · ${name}`, mark:label.slice(0,1).toUpperCase(), search:`${key} ${label} ${name} ${id}`};
    }

    // Modules describe a package/family, independently of authorship or purpose.
    function installationPolicy(pair) {
      if (pair.scope === "personal" || pair.publication_policy === "personal") return "personal";
      return pair.publication_policy === "marketplace" || pair.provenance?.source === "marketplace" ? "marketplace" : "";
    }

    function localPublicationPolicy(item, location = "local") {
      if (location === "repository") return "";
      const current = inventoryDeviceKey(currentClientId());
      const copies = skillInstallationPairs(item).filter(pair => {
        if (installationOwner(pair) || pair.plugin?.kind === "managed") return false;
        const local = inventoryDeviceKey(pair.device_id) === current;
        return location === "local" ? local : location === "other" ? !local : true;
      });
      if (!copies.length) return "";
      const policies = copies.map(installationPolicy);
      if (policies.every(Boolean) && policies.includes("personal")) return "personal";
      if (policies.every(p => p === "marketplace") && item.central?.state === "unpublished") return "marketplace";
      return item.scope === "personal" && !copies.some(p => "publication_policy" in p) ? "personal" : "";
    }

    function installationOwner(pair) {
      if (pair.managed_by) return pair.managed_by;
      if (pair.storage === 'cursor_builtin') return 'Cursor';
      return /(^|_)builtin$/.test(pair.storage) ? (pair.tool_name || pair.tool_id) : '';
    }

    function skillToolOwner(item, location = 'local') {
      if (location === 'repository') return '';
      const current = inventoryDeviceKey(currentClientId());
      const owners = skillInstallationPairs(item).filter(pair => {
        const local = inventoryDeviceKey(pair.device_id) === current;
        return location === 'local' ? local : location === 'other' ? !local : true;
      }).map(installationOwner);
      if (!owners.length || owners.some(owner => !owner)) return '';
      return new Set(owners).size === 1 ? owners[0] : '多个工具';
    }

    function skillPlugin(item, location = 'local') {
      const current = inventoryDeviceKey(currentClientId());
      const records = skillInstallationPairs(item).filter(pair => {
        if (location === 'repository') return pair.plugin?.kind === 'integration' &&
          pair.content_hash && pair.content_hash === item.central?.content_hash;
        const local = inventoryDeviceKey(pair.device_id) === current;
        return location === 'local' ? local : location === 'other' ? !local : true;
      });
      if (!records.length) return null;
      const plugin = records[0].plugin;
      // A genuine user copy with the same name remains independently publishable.
      if (!plugin?.id || !['managed','integration'].includes(plugin.kind) ||
          !records.every(r => r.plugin?.kind === plugin.kind)) return null;
      if (records.some(r => r.plugin.id !== plugin.id)) {
        return plugin.kind === 'managed' ? {kind:'managed',id:'多个插件'} : null;
      }
      return plugin;
    }

    function skillModuleIdentity(item, location = 'all') {
      const id = String(item.skill_id || '').toLowerCase();
      const family = (key, label, hint, mark) => ({key, label, hint, mark, search:`${key} ${label} ${hint}`});
      const tool = skillToolOwner(item, location);
      if (tool) {
        const label = tool === '飞书 / Lark' ? tool + ' · 官方技能' : tool + ' 内置';
        const group = family('builtin:'+tool, label, tool+' · 随工具安装和更新', tool.charAt(0));
        if (tool === '飞书 / Lark') group.search += ' feishu lark';
        return {...group, standalone:true};
      }
      const plugin = skillPlugin(item, location);
      if (plugin) {
        const name = String(plugin.id);
        const label = name.split(/[-_]+/).map(s=>s.charAt(0).toUpperCase()+s.slice(1)).join(' ');
        const managed = plugin.kind === 'managed';
        const suffix = managed ? '插件内置技能' : (plugin.host || '独立') + ' 集成';
        const key = JSON.stringify([plugin.kind, name, managed ? '' : plugin.host]);
        return {...family('plugin:'+key, label+' · '+suffix, name+' · '+(managed ? '随插件安装和更新' : '独立集成包'), label.charAt(0)), standalone:true};
      }
      const owner = skillOwnership(item, location);
      if (owner.id === 'third-party' && owner.source === 'Cursor 内置') return family('cursor-builtin','Cursor 内置','Cursor 官方内置技能 · builtin','C');
      if (owner.id === 'third-party' && owner.source === 'claude-mem') return family('claude-mem','Claude Mem','claude-mem · 记忆与协作套件','M');
      if (owner.id === 'third-party' && owner.source === 'GStack') return family('gstack','GStack 套件','gstack','G');
      if (owner.id === 'third-party' && owner.source === 'Anthropic' && ['docx','pdf','mcp-builder','skill-creator'].includes(id)) return family('anthropic-skills','Anthropic 官方 Skills','anthropics/skills · 官方技能集合','A');
      const project = skillProjectModuleIdentity(item, location, owner);
      const reviewed = skillReviewedModuleIdentity(item, location);
      // Explicit project identity keeps priority over a conflicting display record.
      if (project && reviewed && project.key !== reviewed.key) return project;
      if (reviewed) return reviewed;
      if (project) return project;
      if (/^(?:aliyun|alibabacloud)(?:[-:]|$)/.test(id)) return family('aliyun','阿里云','aliyun · alibabacloud','A');
      if (/^(?:lark|feishu)(?:[-:]|$)/.test(id)) return family('lark','飞书 / Lark','feishu · lark','飞');
      if (/^gstack(?:[-:]|$)/.test(id)) return family('gstack','GStack 套件','gstack','G');
      if (/^claude-mem(?:[-:]|$)/.test(id)) return family('claude-mem','Claude Mem','claude-mem','M');
      if (/^understand(?:[-:]|$)/.test(id)) return family('understand-anything','Understand Anything · 代码理解','understand · understand-anything','U');
      // A nested skills/<package>/<child> path is concrete package evidence.
      // Do not infer modules from broad topics such as task-, plan- or review-.
      const packages = new Set();
      const records = skillModuleRecords(item, location);
      records.forEach((record) => {
        [record.path,record.source_path].forEach((value) => {
          const path = String(value || '').replace(/\\/g,'/');
          const match = path.match(/\/skills\/([^/]+)\/(.+)/);
          if (match && !/^SKILL\.md$/i.test(match[2]) && match[1] !== '.' && match[1] !== '..') packages.add(match[1]);
        });
      });
      if (packages.size === 1) {
        const key = [...packages][0];
        if (key.toLowerCase() === 'gstack') return family('gstack','GStack 套件','gstack','G');
        return family(`package:${key}`,key,`套件目录 · ${key}`,key.slice(0,1).toUpperCase());
      }
      // Explicit tool/plugin namespaces are also a bounded package identifier.
      const namespace = id.match(/^([a-z0-9][a-z0-9._-]*):[^:]+$/);
      return namespace ? family(`namespace:${namespace[1]}`,namespace[1],`命名空间 · ${namespace[1]}`,namespace[1].slice(0,1).toUpperCase()) : null;
    }

    function skillModuleSearchText(item, location = 'all') {
      const module = skillModuleIdentity(item, location);
      return module ? module.search : '';
    }

    function skillModuleBuckets(items, universe, location = 'all') {
      const totals = new Map();
      (Array.isArray(universe) ? universe : items).forEach((item) => {
        const module = skillModuleIdentity(item, location);
        if (module) totals.set(module.key,(totals.get(module.key) || 0)+1);
      });
      const buckets = [], seen = new Map();
      (Array.isArray(items) ? items : []).forEach((item) => {
        const module = skillModuleIdentity(item, location);
        if (!module || (!module.standalone && (totals.get(module.key) || 0) < 2)) {
          buckets.push({module:null,items:[item],total:1});
          return;
        }
        let bucket = seen.get(module.key);
        if (!bucket) {
          bucket = {module,items:[],total:totals.get(module.key)};
          seen.set(module.key,bucket);
          buckets.push(bucket);
        }
        bucket.items.push(item);
      });
      return [...buckets.filter(bucket => bucket.module), ...buckets.filter(bucket => !bucket.module)];
    }

    function skillModuleStatus(items, location) {
      const stats = {published:0,unpublished:0,personal:0,marketplace:0,tool:0,plugin:0,retired:0,unknown:0,changed:0,installed:0,pending:0,selected:0};
      items.forEach((item) => {
        const state = (item.central || {}).state;
        const policy = localPublicationPolicy(item,location);
        if (policy) stats[policy]++;
        else if (skillToolOwner(item,location)) stats.tool++;
        else if (skillPlugin(item,location)?.kind === 'managed') stats.plugin++;
        else if (state === 'published') stats.published++;
        else if (state === 'unpublished') stats.unpublished++;
        else if (state === 'deprecated') stats.retired++;
        else stats.unknown++;
        if (location === 'local' && skillPublication(item,location).kind === 'changed') stats.changed++;
        if (skillInstallationPairs(item).some((pair) => pair.tool_id !== 'sidecar' && (inventoryDeviceKey(pair.device_id) === inventoryDeviceKey(currentClientId())))) stats.installed++;
        stats.pending += Math.max(0,Number(item.pending) || 0);
        if (selectedSkillInventoryIds.has(String(item.skill_id))) stats.selected++;
      });
      return stats;
    }

    function skillModuleStateKey(moduleKey) {
      return JSON.stringify([selectValue('skill-inventory-location-filter'),textInputValue('skill-inventory-search').toLowerCase(),moduleKey]);
    }

    function rememberSkillModuleExpansion(target) {
      if (!target || !target.isConnected) return;
      const key = target.dataset.skillGroupId;
      if (!key) return;
      if (target.open) { openSkillInventoryGroups.add(key); closedSkillInventoryGroups.delete(key); }
      else { openSkillInventoryGroups.delete(key); closedSkillInventoryGroups.add(key); }
    }

    function setSkillModulesExpanded(expanded) {
      document.querySelectorAll('#skill-inventory-list .skill-module-group').forEach((group) => {
        group.open = expanded;
        rememberSkillModuleExpansion(group);
      });
    }

    function renderSkillModule(bucket) {
      const location = selectValue('skill-inventory-location-filter');
      const key = skillModuleStateKey(bucket.module.key);
      const searching = Boolean(textInputValue('skill-inventory-search'));
      const open = openSkillInventoryGroups.has(key) || (searching && !closedSkillInventoryGroups.has(key));
      const stats = skillModuleStatus(bucket.items,location);
      const badges = [];
      if (location === 'local') badges.push(`<span>本机已装 ${stats.installed}/${bucket.items.length}</span>`);
      if (stats.published) badges.push(`<span class="module-published">已发布 ${stats.published}</span>`);
      if (stats.personal) badges.push(`<span>个人私有 ${stats.personal}</span>`);
      if (stats.marketplace) badges.push(`<span>市场安装 ${stats.marketplace}</span>`);
      if (stats.tool) badges.push(`<span>工具托管 ${stats.tool}</span>`);
      if (stats.plugin) badges.push(`<span>插件托管 ${stats.plugin}</span>`);
      if (stats.unpublished) badges.push(`<span>未发布 ${stats.unpublished}</span>`);
      if (stats.retired) badges.push(`<span>已废弃 ${stats.retired}</span>`);
      if (stats.unknown) badges.push(`<span>发布待确认 ${stats.unknown}</span>`);
      if (stats.changed) badges.push(`<span class="module-warning">本机差异 ${stats.changed}</span>`);
      if (stats.pending) badges.push(`<span class="module-warning">${stats.pending} 项待确认</span>`);
      if (stats.selected) badges.push(`<span class="module-selected">已选 ${stats.selected}</span>`);
      const partial = bucket.items.length < bucket.total;
      return `<details class="skill-group skill-module-group" data-module-key="${escapeHtml(bucket.module.key)}" data-skill-group-id="${escapeHtml(key)}"${open ? ' open' : ''}>
        <summary aria-label="${escapeHtml(bucket.module.label)} 模块，${bucket.items.length} 个 Skill">
          <span class="skill-module-logo" aria-hidden="true">${escapeHtml(bucket.module.mark)}</span>
          <span class="skill-module-main"><strong>${escapeHtml(bucket.module.label)}<b>${partial ? `${bucket.items.length} / ${bucket.total}` : bucket.total} 个 Skill</b></strong><small>${escapeHtml(bucket.module.hint)}${partial ? ' · 仅展示当前匹配项' : ' · 点击查看细分 Skill'}</small></span>
          <span class="skill-module-status">${badges.join('')}</span>
          <span class="skill-module-toggle"><span class="module-show">展开</span><span class="module-hide">收起</span></span>
        </summary>
        <div class="skill-group-body">${bucket.items.map((item) => renderSkillInventoryRow(item)).join('')}</div>
      </details>`;
    }

    function renderSkillInventoryGroups(items) {
      const location = selectValue('skill-inventory-location-filter');
      const all = (currentSkillInventoryModel || {}).items || items;
      const universe = all.filter((item) => location === 'all' || skillInventoryPresence(item)[location]);
      const buckets = skillModuleBuckets(items,universe,location);
      const modules = buckets.filter((bucket) => bucket.module).length;
      const controls = modules ? `<div class="skill-module-toolbar"><span>${modules} 个模块 · ${buckets.length-modules} 个独立 Skill</span><div><button type="button" onclick="setSkillModulesExpanded(true)">展开全部模块</button><button type="button" onclick="setSkillModulesExpanded(false)">收起全部模块</button></div></div>` : '';
      return controls + buckets.map((bucket) => bucket.module ? renderSkillModule(bucket) : renderSkillInventoryRow(bucket.items[0])).join('');
    }

    function renderSkillInventoryFiltered() {
      const model = currentSkillInventoryModel || { items: [], total: 0 };
      const items = Array.isArray(model.items) ? model.items : [];
      renderSkillDimensions(items);
      const filtered = filterSkillInventoryItems(items, skillInventoryFilters());
      const sort = selectValue("skill-inventory-sort");
      filtered.sort((a, b) => (sort === "pending" ? Number(Number(b.pending || 0) > 0) - Number(Number(a.pending || 0) > 0) : 0) || String(a.skill_id || "").localeCompare(String(b.skill_id || "")));
      const displayLimit = 300;
      const visible = filtered.slice(0, displayLimit);
      pruneSelectedSkillInventoryIds(visible);
      const quickNote = currentSkillInventoryQuick === "all" ? "" : `当前工作区：${skillInventoryQuickLabel(currentSkillInventoryQuick)}。`;
      const triageNote = currentSkillInventoryTriage === "all" ? "" : `当前整理视图：${skillInventoryTriageLabel(currentSkillInventoryTriage)}。`;
      renderSkillInventoryActiveView(skillInventoryActiveViewModel(skillInventoryFilters(), filtered.length, items.length));
      $("skill-inventory-result-note").textContent = items.length > 0
        ? `${quickNote}${triageNote}${filtered.length} 个结果 · 共 ${items.length} 个 Skill${visible.length < filtered.length ? `（当前显示前 ${visible.length} 个）` : ""}`
        : "等待共享库或本机客户端上报 skill 清单。";
      renderSkillInventoryBulkActions(filtered);
      $("skill-inventory-list").innerHTML = items.length > 0
        ? (visible.length > 0
          ? renderSkillInventoryGroups(visible)
          : `<div class="empty">没有匹配的 skill。清空筛选或换个关键词。</div>`)
        : `<div class="empty">暂无可展示 skill。先点“扫描本机”，或等待设备 Agent 上报。</div>`;
      setExecutorButtons(executorAvailable);
    }

    function pruneSelectedSkillInventoryIds(visibleItems) {
      const visibleIds = new Set((Array.isArray(visibleItems) ? visibleItems : []).map((item) => text(item.skill_id)).filter(Boolean));
      selectedSkillInventoryIds = new Set([...selectedSkillInventoryIds].filter((skillId) => visibleIds.has(skillId)));
    }

    function toggleSkillInventorySelection(input) {
      const skillId = input.dataset.skillId || "";
      if (!skillId) return;
      if (input.checked) selectedSkillInventoryIds.add(skillId);
      else selectedSkillInventoryIds.delete(skillId);
      renderSkillInventoryFiltered();
    }

    function selectedSkillInventoryItems(items) {
      return (Array.isArray(items) ? items : []).filter((item) => selectedSkillInventoryIds.has(text(item.skill_id)));
    }

    function clearSkillInventorySelection() {
      selectedSkillInventoryIds.clear();
      renderSkillInventoryFiltered();
    }

    function renderSkillInventoryActiveView(view) {
      const target = $("skill-inventory-active-view");
      if (!target) return;
      target.innerHTML = `<strong>${escapeHtml(view.title)}</strong>${escapeHtml(view.detail)}`;
    }

    function skillInventoryActiveViewModel(filters, count, total) {
      const quick = (filters || {}).quick || "all";
      const triage = (filters || {}).triage || "all";
      const query = (filters || {}).query || "";
      const filtered = Number(count || 0);
      const all = Number(total || 0);
      if (quick === "local_installable") {
        return {
          title: `正在看：可安装到本机 (${filtered})`,
          detail: "下一步：在每个 skill 行里勾选 Codex、Cursor 等工具；真正安装前会再次确认。",
        };
      }
      if (quick === "local_installed") {
        return {
          title: `正在看：本机已安装 (${filtered})`,
          detail: "下一步：保持勾选表示继续可用；取消勾选会先检查并要求 REMOVE。",
        };
      }
      if (quick === "publishable" || triage === "publishable") {
        return {
          title: `正在看：可保存共享 (${filtered})`,
          detail: "下一步：先勾选要发布的 skill，再点“发布到中央仓库”；会先检查，安全后再要求 PUBLISH。",
        };
      }
      if (quick === "pending") {
        return {
          title: `正在看：待确认同步 (${filtered})`,
          detail: "下一步：先处理确认清单；这些项不会自动写入或删除。",
        };
      }
      if (triage === "project") {
        return {
          title: `正在看：项目级 skill (${filtered})`,
          detail: "下一步：随项目仓维护；不要从全局清单一键保存或安装。",
        };
      }
      if (triage === "private") {
        return {
          title: `正在看：设备私有 skill (${filtered})`,
          detail: "下一步：默认只保留在当前设备；确认要共享时再改成公用流程。",
        };
      }
      if (triage === "waiting_path") {
        return {
          title: `正在看：缺本机路径 (${filtered})`,
          detail: `下一步：等待对应设备上报，或先恢复到 ${currentClientName()} 后再处理。`,
        };
      }
      if (query || (filters || {}).central !== "all" || (filters || {}).scope !== "all" || (filters || {}).tool !== "all" || (filters || {}).sync !== "all") {
        return {
          title: `正在看：筛选结果 (${filtered}/${all})`,
          detail: "下一步：筛选只影响显示；需要安装、移除或发布共享时，先勾选，再用上方按钮或每行按钮确认。",
        };
      }
      return {
        title: `正在看：全部 skill (${all})`,
        detail: "下一步：先用上方推荐操作；清单里的路径、状态和矩阵可稍后再看。",
      };
    }

    function renderSkillInventoryBulkActions(filtered) {
      const target = $("skill-inventory-bulk-actions");
      if (!target) return;
      const items = Array.isArray(filtered) ? filtered : [];
      const selectedItems = selectedSkillInventoryItems(items);
      const installTools = skillInventoryLocalInstallTools()
        .map((tool) => ({ tool, candidates: bulkInstallCandidatesForTool(selectedItems, tool) }))
        .filter((entry) => entry.candidates.length > 0);
      const removeTools = skillInventoryLocalInstallTools()
        .map((tool) => ({ tool, candidates: bulkUninstallCandidatesForTool(selectedItems, tool) }))
        .filter((entry) => entry.candidates.length > 0);
      const publishCandidates = bulkPublishCandidates(selectedItems);
      if (selectValue("skill-inventory-location-filter") === "other" || items.length === 0 || selectedItems.length === 0) {
        target.hidden = true;
        target.innerHTML = "";
        return;
      }
      target.hidden = false;
      target.innerHTML = [
        `<span class="skill-inventory-bulk-label">已勾选 ${escapeHtml(text(selectedItems.length))} 项</span>`,
        publishCandidates.length > 0
          ? `<button
              type="button"
              class="inventory-bulk-publish-button"
              data-count="${escapeHtml(text(publishCandidates.length))}"
              onclick="publishSelectedSkillsToCentral(this)"
              disabled>发布到中央仓库 (${escapeHtml(text(publishCandidates.length))})</button>`
          : "",
        ...installTools.map(({ tool, candidates }) => `
          <button
            type="button"
            class="inventory-bulk-install-button"
            data-tool-id="${escapeHtml(tool.id)}"
            data-tool-label="${escapeHtml(tool.label)}"
            data-count="${escapeHtml(text(candidates.length))}"
            onclick="installSelectedSkillsToTool(this)"
            disabled>安装到 ${escapeHtml(tool.label)} (${escapeHtml(text(candidates.length))})</button>
        `),
        ...removeTools.map(({ tool, candidates }) => `
          <button
            type="button"
            class="inventory-bulk-remove-button"
            data-tool-id="${escapeHtml(tool.id)}"
            data-tool-label="${escapeHtml(tool.label)}"
            data-count="${escapeHtml(text(candidates.length))}"
            onclick="uninstallSelectedSkillsFromTool(this)"
            disabled>从 ${escapeHtml(tool.label)} 移除 (${escapeHtml(text(candidates.length))})</button>
        `),
        `<button type="button" onclick="clearSkillInventorySelection()">清空勾选</button>`,
      ].join("");
    }

    function bulkPublishCandidates(items) {
      return (Array.isArray(items) ? items : []).filter((item) => {
        const centralState = text((item.central || {}).state || "unpublished");
        return centralState === "unpublished" && !pendingSkillPublications.has(item.skill_id)
          && !localPublicationPolicy(item) && effectiveSkillScope(item) !== "device-private"
          && !!macPublishSourcePath(item);
      });
    }

    function bulkInstallCandidatesForTool(items, tool) {
      return (Array.isArray(items) ? items : []).filter((item) => {
        if (skillToolOwner(item)) return false;
        const installed = macInstalledToolIds(item);
        const centralState = text((item.central || {}).state || "unpublished");
        return centralState === "published"
          && effectiveSkillScope(item) !== "project"
          && !installed.has(tool.id)
          && skillTargetsTool(item, tool);
      });
    }

    function bulkUninstallCandidatesForTool(items, tool) {
      return (Array.isArray(items) ? items : []).filter((item) => {
        if (skillToolOwner(item)) return false;
        const installed = macInstalledToolIds(item);
        return installed.has(tool.id);
      });
    }

    function rememberLocalToolChanges(skillIds, toolId, action) {
      const now = Date.now();
      const next = (Array.isArray(skillIds) ? skillIds : [])
        .map((skillId) => ({
          skill_id: text(skillId),
          tool_id: text(toolId),
          action,
          at: now,
        }))
        .filter((entry) => entry.skill_id && entry.tool_id);
      if (next.length === 0) return;
      const keys = new Set(next.map((entry) => recentLocalToolChangeKey(entry.skill_id, entry.tool_id)));
      recentLocalToolChanges = [
        ...next,
        ...recentLocalToolChanges.filter((entry) => !keys.has(recentLocalToolChangeKey(entry.skill_id, entry.tool_id))),
      ].slice(0, 80);
      renderSkillInventoryFiltered();
    }

    function rememberSkillRowFeedback(skillId, kind, title, detail, options) {
      const cleanSkillId = text(skillId);
      if (!cleanSkillId) return;
      const entry = {
        skill_id: cleanSkillId,
        kind: text(kind || ""),
        title: text(title || ""),
        detail: text(detail || ""),
        at: Date.now(),
      };
      recentSkillRowFeedback = [
        entry,
        ...recentSkillRowFeedback.filter((item) => text(item.skill_id) !== cleanSkillId),
      ].slice(0, 80);
      const shouldRender = !options || options.render !== false;
      if (shouldRender) renderSkillInventoryFiltered();
    }

    function recentSkillRowFeedbackFor(skillId) {
      const cleanSkillId = text(skillId);
      const maxAgeMs = 30 * 60 * 1000;
      return recentSkillRowFeedback.find((entry) => (
        text(entry.skill_id) === cleanSkillId
        && Date.now() - Number(entry.at || 0) < maxAgeMs
      ));
    }

    function recentLocalToolChangeFor(skillId, toolId) {
      const key = recentLocalToolChangeKey(skillId, toolId);
      const maxAgeMs = 30 * 60 * 1000;
      return recentLocalToolChanges.find((entry) => (
        recentLocalToolChangeKey(entry.skill_id, entry.tool_id) === key
        && Date.now() - Number(entry.at || 0) < maxAgeMs
      ));
    }

    function recentLocalToolChangeKey(skillId, toolId) {
      return `${text(skillId)}::${text(toolId)}`;
    }

    function renderSkillInventoryWorkbench(items) {
      const counts = { local_installable: 0, local_installed: 0, publishable: 0, pending: 0, pending_blocking: 0, pending_ordinary: 0 };
      (Array.isArray(items) ? items : []).forEach((item) => {
        const installed = macInstalledToolIds(item);
        const centralState = text((item.central || {}).state || "unpublished");
        if (macInstallableTools(item, installed, centralState).length > 0) counts.local_installable += 1;
        if (installed.size > 0) counts.local_installed += 1;
        if (unpublishedTriageKind(item) === "publishable") counts.publishable += 1;
        if (Number(item.pending || 0) > 0) {
          counts.pending += 1;
          if (item.sync_state === "source_changed") counts.pending_ordinary += 1;
          else counts.pending_blocking += 1;
        }
      });
      $("skill-inventory-workbench").innerHTML = [
        workbenchButton("local_installable", counts.local_installable, "可安装到本机", "勾选 Codex / Cursor 等工具"),
        workbenchButton("local_installed", counts.local_installed, "本机已安装", "查看并可确认移除"),
        workbenchButton("publishable", counts.publishable, "可保存共享", "本机已有路径，可先检查"),
        workbenchButton("pending", counts.pending, "待确认同步", counts.pending_blocking > 0 ? "先处理高风险确认" : "普通待审，不阻塞本机"),
      ].join("");
      renderSkillInventoryGuide(counts);
    }

    function renderSkillInventoryToolOverview(items) {
      const target = $("skill-inventory-tool-overview");
      if (!target) return;
      const rows = skillInventoryLocalInstallTools().map((tool) => {
        let installedCount = 0;
        let installableCount = 0;
        (Array.isArray(items) ? items : []).forEach((item) => {
          const installed = macInstalledToolIds(item);
          const centralState = text((item.central || {}).state || "unpublished");
          if (installed.has(tool.id)) installedCount += 1;
          else if (!skillToolOwner(item) && centralState === "published" && effectiveSkillScope(item) !== "project" && skillTargetsTool(item, tool)) installableCount += 1;
        });
        return { tool, installedCount, installableCount };
      });
      target.innerHTML = rows.map(({ tool, installedCount, installableCount }) => `
        <button type="button" onclick="openLocalSkillInventory('${escapeHtml(tool.id)}')" title="查看 ${escapeHtml(tool.label)} 已安装的 skill">
          <strong>${escapeHtml(tool.label)}</strong>
          <span>${escapeHtml(text(installedCount))} 已装</span>
          <em>${escapeHtml(text(installableCount))} 可安装</em>
        </button>
      `).join("");
    }

    function renderSkillInventoryDeviceToolOverview(items) {
      const target = $("skill-inventory-device-tool-overview");
      if (!target) return;
      const counts = {};
      (Array.isArray(items) ? items : []).forEach((item) => {
        const pairs = Array.isArray(item.installed_device_tools)
          ? item.installed_device_tools
          : installedDeviceToolPairsFromInstallations(item.installations);
        const seen = new Set();
        pairs.forEach((entry) => {
          const deviceId = text(entry && entry.device_id);
          const toolId = text(entry && entry.tool_id);
          if (!deviceId || !toolId) return;
          const key = `${deviceId}/${toolId}`;
          if (seen.has(key)) return;
          seen.add(key);
          counts[deviceId] = counts[deviceId] || {};
          counts[deviceId][toolId] = (counts[deviceId][toolId] || 0) + 1;
        });
      });
      const rows = Object.entries(counts)
        .flatMap(([deviceId, tools]) => Object.entries(tools).map(([toolId, count]) => ({ deviceId, toolId, count })))
        .sort((a, b) => deviceSortWeight(a.deviceId) - deviceSortWeight(b.deviceId)
          || inventoryDeviceLabel(a.deviceId).localeCompare(inventoryDeviceLabel(b.deviceId))
          || toolLabel(a.toolId).localeCompare(toolLabel(b.toolId)));
      if (rows.length === 0) {
        target.innerHTML = "";
        return;
      }
      target.innerHTML = rows.map((row) => `
        <button type="button" onclick="openDeviceToolInventory('${escapeHtml(row.deviceId)}', '${escapeHtml(row.toolId)}')" title="查看 ${escapeHtml(inventoryDeviceLabel(row.deviceId))} / ${escapeHtml(toolLabel(row.toolId))} 的 skill">
          <strong>${escapeHtml(inventoryDeviceLabel(row.deviceId))} / ${escapeHtml(toolLabel(row.toolId))}</strong>
          <span>${escapeHtml(text(row.count))} 个 skill</span>
          <em>设备和工具分开统计</em>
        </button>
      `).join("");
    }

    function installedDeviceToolPairsFromInstallations(installations) {
      return [...new Map((Array.isArray(installations) ? installations : [])
        .map((installed) => {
          const deviceId = text(installed && installed.device_id);
          const toolId = text(installed && installed.tool_id);
          if (!deviceId || !toolId) return null;
          return [`${deviceId}/${toolId}`, { device_id: deviceId, tool_id: toolId, key: `${deviceId}/${toolId}` }];
        })
        .filter(Boolean)).values()];
    }

    function openDeviceToolInventory(deviceId, toolId) {
      currentSkillInventoryQuick = "all";
      currentSkillInventoryTriage = "all";
      $("skill-inventory-search").value = `${text(deviceId)}/${text(toolId)}`;
      $("skill-inventory-central-filter").value = "all";
      $("skill-inventory-scope-filter").value = "all";
      $("skill-inventory-tool-filter").value = "all";
      $("skill-inventory-device-filter").value = text(deviceId);
      $("skill-inventory-sync-filter").value = "all";
      renderSkillInventoryWorkbench((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryTriage((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryFiltered();
      openSkillInventoryListPanel();
    }

    function deviceSortWeight(deviceId) {
      const clean = text(deviceId);
      if (clean === currentClientId()) return 0;
      if (clean === "mac") return 1;
      if (clean === "oc-vps" || clean === "openclaw") return 2;
      if (clean === "win" || clean === "windows") return 3;
      return 9;
    }

    function toolLabel(toolId) {
      const clean = text(toolId);
      const found = skillInventoryTools().find((tool) => tool.id === clean);
      return found ? found.label : clean || "未知工具";
    }

    function renderSkillInventoryGuide(counts) {
      const target = $("skill-inventory-guide");
      if (!target) return;
      const guide = skillInventoryGuideModel(counts || {});
      target.innerHTML = `
        <div>
          <strong>${escapeHtml(guide.title)}</strong>
          <span>${escapeHtml(guide.detail)}</span>
        </div>
        <button type="button" class="primary" onclick="${escapeHtml(guide.action)}">${escapeHtml(guide.button)}</button>
      `;
    }

    function skillInventoryGuideModel(counts) {
      const pending = Number(counts.pending || 0);
      const blockingPending = Number(counts.pending_blocking || 0);
      const ordinaryPending = Number(counts.pending_ordinary || 0);
      const installable = Number(counts.local_installable || 0);
      const publishable = Number(counts.publishable || 0);
      const installed = Number(counts.local_installed || 0);
      if (blockingPending > 0) {
        return {
          title: "推荐先处理高风险同步",
          detail: `${blockingPending} 个 skill 需要先确认；不会自动写入或删除。`,
          button: "查看待确认",
          action: "openReviewDetails()",
        };
      }
      if (installable > 0) {
        return {
          title: "推荐先让本机工具可用",
          detail: `${installable} 个共享库 skill 可以安装到 ${currentClientName()} 的 Codex、Cursor 等工具。`,
          button: "查看可安装",
          action: "setSkillInventoryQuick('local_installable')",
        };
      }
      if (publishable > 0) {
        return {
          title: "有本机 skill 可以共享",
          detail: `${publishable} 个本机 skill 有路径可检查；确认后再保存到共享库。`,
          button: "查看可保存",
          action: "setSkillInventoryTriage('publishable')",
        };
      }
      if (installed > 0) {
        return {
          title: "本机工具已经有可用 skill",
          detail: `${installed} 个 skill 已安装到 ${currentClientName()} 的工具；需要整理时再查看。`,
          button: "查看已安装",
          action: "setSkillInventoryQuick('local_installed')",
        };
      }
      if (ordinaryPending > 0) {
        return {
          title: "OpenClaw 有普通待审",
          detail: `${ordinaryPending} 个 OpenClaw 新修改待确认；这不阻塞本机工作区。`,
          button: "查看普通待审",
          action: "setSkillInventoryQuick('pending')",
        };
      }
      return {
        title: "还没有可操作的 skill",
        detail: "先扫描本机或等待设备 Agent 上报；高级筛选只用于查看。",
        button: "查看清单",
        action: "openSkillInventoryListPanel()",
      };
    }

    function workbenchButton(kind, count, label, note) {
      const active = currentSkillInventoryQuick === kind ? "primary" : "";
      return `
        <button type="button" class="${active}" onclick="setSkillInventoryQuick('${escapeHtml(kind)}')">
          <strong>${escapeHtml(text(count))}</strong>
          <span>${escapeHtml(label)}</span>
          <span>${escapeHtml(note)}</span>
        </button>
      `;
    }

    function skillInventoryQuickLabel(kind) {
      if (kind === "local_installable") return "可安装到本机";
      if (kind === "local_installed") return "本机已安装";
      if (kind === "publishable") return "可保存共享";
      if (kind === "pending") return "待确认同步";
      return "全部";
    }

    function setSkillInventoryQuick(kind) {
      currentSkillInventoryQuick = currentSkillInventoryQuick === kind ? "all" : kind;
      currentSkillInventoryTriage = "all";
      $("skill-inventory-search").value = "";
      $("skill-inventory-central-filter").value = "all";
      $("skill-inventory-scope-filter").value = "all";
      $("skill-inventory-tool-filter").value = "all";
      $("skill-inventory-sync-filter").value = "all";
      renderSkillInventoryWorkbench((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryTriage((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryFiltered();
      openSkillInventoryListPanel();
    }

    function renderSkillInventoryTriage(items) {
      const counts = { publishable: 0, project: 0, private: 0, waiting_path: 0 };
      (Array.isArray(items) ? items : []).forEach((item) => {
        const kind = unpublishedTriageKind(item);
        if (kind && counts[kind] !== undefined) counts[kind] += 1;
      });
      $("skill-inventory-triage").innerHTML = [
        triageButton("publishable", counts.publishable, "可保存公用", "逐个检查后保存共享库"),
        triageButton("project", counts.project, "项目级", "随项目仓维护，不装全局"),
        triageButton("private", counts.private, "设备私有", "只保留在当前设备"),
        triageButton("waiting_path", counts.waiting_path, "缺本机路径", "等待对应设备上报或恢复到 Mac"),
      ].join("");
    }

    function triageButton(kind, count, label, note) {
      const active = currentSkillInventoryTriage === kind ? "primary" : "";
      return `
        <button type="button" class="${active}" onclick="setSkillInventoryTriage('${escapeHtml(kind)}')">
          <strong>${escapeHtml(text(count))}</strong>
          <span>${escapeHtml(label)}</span>
          <span>${escapeHtml(note)}</span>
        </button>
      `;
    }

    function skillInventoryTriageLabel(kind) {
      if (kind === "publishable") return "可保存公用";
      if (kind === "project") return "项目级";
      if (kind === "private") return "设备私有";
      if (kind === "waiting_path") return "缺本机路径";
      return "全部";
    }

    function setSkillInventoryTriage(kind) {
      currentSkillInventoryTriage = currentSkillInventoryTriage === kind ? "all" : kind;
      currentSkillInventoryQuick = "all";
      currentSkillsHubView = currentSkillInventoryTriage === "publishable" ? "publishable" : "all";
      $("skill-inventory-central-filter").value = kind === "all" ? "all" : "unpublished";
      if (kind === "project") $("skill-inventory-scope-filter").value = "project";
      else if (kind === "private") $("skill-inventory-scope-filter").value = "device-private";
      else if (kind === "publishable" || kind === "waiting_path") $("skill-inventory-scope-filter").value = "global";
      else $("skill-inventory-scope-filter").value = "all";
      renderSkillInventoryTriage((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryWorkbench((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryFiltered();
      renderSkillsHubChrome(window.lastDashboard || {});
      openSkillInventoryListPanel();
    }


    function inventoryDeviceKey(value) {
      const id = String(value || "").toLowerCase();
      if (id === "windows") return "win";
      if (id === "openclaw") return "oc-vps";
      return id;
    }

    function inventoryToolKey(value) {
      const id = String(value || "").toLowerCase();
      if (id === "claude") return "claude-code";
      if (id === "deepseek") return "deepseek-harness";
      return id;
    }

    function skillInstallationPairs(item) {
      const records = Array.isArray(item.installations) ? item.installations : [];
      const fallback = records.length ? [] : (Array.isArray(item.installed_device_tools) ? item.installed_device_tools : []);
      return [...records, ...fallback].filter((record) => (
        record && record.device_id && record.tool_id && (!record.state || record.state === "installed")
      ));
    }

    function skillInventoryPresence(item) {
      const pairs = skillInstallationPairs(item);
      const current = inventoryDeviceKey(currentClientId());
      const central = (item || {}).central || {};
      return {
        repository: central.state === "published" || central.state === "deprecated",
        local: pairs.some((pair) => inventoryDeviceKey(pair.device_id) === current),
        other: pairs.some((pair) => inventoryDeviceKey(pair.device_id) !== current),
      };
    }

    function skillToolIdsAtLocation(item, location) {
      const place = location || "all";
      const current = inventoryDeviceKey(currentClientId());
      const tools = new Set();
      if ((place === "all" || place === "repository") && skillInventoryPresence(item).repository) {
        const targets = Array.isArray((item.central || {}).targets) ? item.central.targets : [];
        targets.forEach((target) => tools.add(inventoryToolKey(target)));
      }
      if (place !== "repository") {
        skillInstallationPairs(item).forEach((pair) => {
          const local = inventoryDeviceKey(pair.device_id) === current;
          if (place === "local" && !local) return;
          if (place === "other" && local) return;
          tools.add(inventoryToolKey(pair.tool_id));
        });
      }
      tools.delete("");
      return tools;
    }

    function skillManagementRecords(item, location) {
      const central = item.central || {};
      const pairs = skillInstallationPairs(item).filter((pair) => {
        const local = inventoryDeviceKey(pair.device_id) === inventoryDeviceKey(currentClientId());
        return location === "local" ? local : (location === "other" ? !local : true);
      });
      return [item, central, ...pairs];
    }

    function skillOwnership(item, location) {
      const tool = skillToolOwner(item, location);
      if (tool) return {id:'third-party',label:'三方',source:tool,detail:tool+' 官方托管',customized:false};
      const declared = new Set();
      const declaredSources = [];
      skillManagementRecords(item, location).forEach((record) => {
        const provenance = record.provenance && typeof record.provenance === "object" ? record.provenance : {};
        const value = String(record.ownership || provenance.ownership || provenance.kind || "").toLowerCase();
        if (["self", "self-developed", "first-party", "自研"].includes(value)) declared.add("self");
        if (["third-party", "third_party", "external", "三方"].includes(value)) declared.add("third-party");
        if (provenance.source || provenance.repository) declaredSources.push(String(provenance.source || provenance.repository));
      });
      let id = "unknown", source = "", detail = "缺少可核实的来源记录", customized = false;
      if (declared.size) {
        id = declared.size === 1 ? [...declared][0] : "unknown";
        detail = declared.size > 1 ? "来源声明存在冲突，待核实" : (declaredSources.join(" · ") || "明确的归属声明");
      } else {
        const current = inventoryDeviceKey(currentClientId());
        const pairs = skillInstallationPairs(item).filter((pair) => {
          const local = inventoryDeviceKey(pair.device_id) === current;
          return location === "repository" ? false : (location === "local" ? local : (location === "other" ? !local : true));
        });
        const records = location === "local" || location === "other" ? pairs : [item.central || {}, ...pairs];
        const hashes = new Set(records.map((record) => record.content_hash).filter(Boolean));
        const evidence = (Array.isArray(item.ownership_evidence) ? item.ownership_evidence : []).filter((record) =>
          record && record.skill_id === item.skill_id && hashes.has(record.content_hash) &&
          ["self", "third-party"].includes(record.ownership) && record.source
        );
        const inferred = new Set(evidence.map((record) => record.ownership));
        if (inferred.size === 1) {
          id = [...inferred][0];
          source = [...new Set(evidence.map((record) => String(record.source)))].join(" / ");
          customized = id === "third-party" && evidence.some((record) => record.customized === true);
          detail = "来源核验 · " + [...new Set(evidence.map((record) => `${record.source}：${record.basis || "版本摘要匹配"}`))].join("；");
        } else if (inferred.size > 1) {
          detail = "来源核验记录存在冲突，待核实";
        }
      }
      const label = id === "self" ? "自研" : (id === "third-party" ? "三方" : "归属待确认");
      return {id, label, source, customized, detail};
    }

    function skillProjects(item, location) {
      const projects = new Map();
      const add = (value, fallbackPath) => {
        const data = value && typeof value === "object" ? value : {name: value};
        const path = String(data.path || fallbackPath || "").replace(/\\/g, "/").replace(/\/$/, "");
        const name = String(data.name || (path ? path.split("/").pop() : "") || data.id || "").trim();
        const id = String(data.id || path || name).trim();
        if (!id || !name) return;
        const existing = projects.get(id);
        if (!existing || (!existing.path && path)) {
          projects.set(id, {id, name: name || (existing && existing.name) || id, path: path || (existing && existing.path) || ""});
        }
      };
      skillManagementRecords(item, location).forEach((record) => {
        (Array.isArray(record.projects) ? record.projects : []).forEach((project) => add(project));
        if (record.project || record.project_path || record.project_id || record.project_name) {
          const project = record.project && typeof record.project === "object" ? record.project : {id: record.project_id, name: record.project_name || record.project};
          add(project, record.project_path);
        }
      });
      if (!projects.size && effectiveSkillScope(item) === "project") {
        skillManagementRecords(item, location).forEach((record) => {
          const path = String(record.path || "").replace(/\\/g, "/");
          const match = path.match(/^(.*?)(?:\/(?:\.claude|\.codex|\.cursor|\.agents))?\/skills\/[^/]+\/?$/);
          if (!match) return;
          const root = match[1];
          // Tool home directories are never evidence of a project.
          if (/^(?:\/(?:Users|home)\/[^/]+|[A-Za-z]:\/Users\/[^/]+)$/.test(root) || /\/\.[^/]+$/.test(root)) return;
          add({}, root);
        });
      }
      return [...projects.values()].sort((a,b) => a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
    }


    function skillPublication(item, location = "local") {
      const policy = localPublicationPolicy(item, location);
      if (policy === "personal") return {kind:policy,label:"个人私有",detail:"仅在本机使用，不上传到共享仓库"};
      if (policy === "marketplace") return {kind:policy,label:"市场安装",detail:"不自动共享"};
      const tool = skillToolOwner(item, location);
      if (tool) return {kind:"tool",label:"工具托管",detail:tool + " · 随工具安装和更新"};
      const plugin = skillPlugin(item, location);
      if (plugin?.kind === "managed") return {kind:"plugin",label:"插件托管",detail:plugin.id + " · 随插件安装和更新"};
      const central = item.central || {};
      if (central.state === "deprecated") return {kind:"retired", label:"仓库已废弃", detail:"保留仓库记录，当前版本不可直接安装"};
      if (central.state === "unpublished") return {kind:"unpublished", label:"未发布到仓库", detail:"最近一次仓库清单中没有此 Skill"};
      if (central.state !== "published") return {kind:"unknown", label:"发布状态待确认", detail:"等待仓库上报"};
      const installations = skillInstallationPairs(item).filter((pair) => pair.plugin?.kind !== "managed" &&
        inventoryDeviceKey(pair.device_id) === inventoryDeviceKey(currentClientId()));
      const digest = central.content_hash;
      const matches = (pair) => digest && (pair.content_hash === digest || pair.publish_content_hash === digest);
      const local = installations.filter(pair => !installationOwner(pair) && installationPolicy(pair) !== "personal");
      const builtins = [...new Set(installations.map(installationOwner).filter(Boolean))];
      const builtinNote = builtins.length ? builtins.join("、") + " 内置同名 Skill，非历史副本" : "";
      const different = local.filter((pair) => digest && pair.content_hash && !matches(pair));
      const matching = local.filter(matches);
      const canonical = local.find(pair => pair.tool_id === "sidecar" && pair.storage === "canonical");
      const copies = local.filter(pair => pair.storage === "tool_copy");
      const outside = local.filter(pair => pair.storage === "external_link");
      const namesOf = pairs => [...new Set(pairs.map(pair=>pair.tool_name || pair.tool_id))].join("、");
      const storage = copies.length ? "仓库外历史实体副本：" + namesOf(copies)
        : local.length && local.every(pair => ["canonical","canonical_link","external_link"].includes(pair.storage)) ? "未发现工具历史实体副本" : "工具副本位置待核实";
      const storageDetail = [builtinNote, different.length || copies.length
        ? storage + (outside.length ? "；其他来源软链：" + namesOf(outside) : "") : ""].filter(Boolean).join("；");

      const repository = (central.provenance || {}).repository;
      const references = pairs => pairs.map(pair => pair.release_version).filter(ref =>
        ref && typeof ref.commit === "string" && ref.commit && ref.content_hash && repository && ref.repository === repository);
      const here = references(local);
      const refs = here.length ? here : references(skillInstallationPairs(item).filter(pair => !installationOwner(pair) && pair.plugin?.kind !== "managed"));
      const release = refs[0];
      if (digest && release && refs.every(ref => ref.content_hash === release.content_hash && ref.commit === release.commit)) {
        const latest = digest === release.content_hash;
        const groups = new Map();
        const states = {current:"最新版", behind:"落后", metadata:"仅清单不同", different:"内容不同，新旧待核实"};
        for (const pair of local) {
          const ref = pair.release_version;
          const state = ref && refs.includes(ref) ? ref.copy_state : "unknown";
          const label = states[state] || "版本待核实";
          if (!groups.has(label)) groups.set(label, new Set());
          groups.get(label).add(pair.tool_name || pair.tool_id);
        }
        const detail = [...groups].map(([label, tools]) => label + "：" + [...tools].join("、")).join("；");
        // A known release can only be published from a matching package.
        const sources = different.filter(pair => pair.publish_content_hash === release.content_hash);
        return {kind:different.length ? "changed" : "published", label:latest ? "远程已是最新版" : "远程与最新版不同",
          detail, release, latest, different:sources, copies, canonical, storageDetail};
      }
      if (different.length) {
        const names = (pairs) => [...new Set(pairs.map((pair) => pair.tool_name || pair.tool_id))].join("、");
        const detail = [matching.length && `一致：${names(matching)}`, `有差异：${names(different)}`].filter(Boolean).join("；");
        return {kind:"changed", label:"已发布 · 本机有差异", detail, different, copies, canonical, storageDetail};
      }
      const same = local.length > 0 && matching.length === local.length;
      return {kind:"published", storageDetail, label:same ? "已发布 · 版本一致" : "已发布到仓库", detail:same ? "本机各工具发布内容与仓库一致" : "已确认仓库记录，版本摘要不完整"};
    }

    function selectSkillManagementTab(tab) {
      if (!["repository", "local", "other"].includes(tab) || tab === currentSkillManagementTab) return;
      skillManagementTabFilters[currentSkillManagementTab] = Object.fromEntries(SKILL_TAB_FILTER_IDS.map((key) => [key, ($( "skill-inventory-" + key) || {}).value || ""]));
      currentSkillManagementTab = tab;
      $("skill-inventory-location-filter").value = tab;
      const saved = skillManagementTabFilters[tab] || (tab === "local" ? {"central-filter":"changed"} : {});
      // Build options before restoring a saved project from another tab.
      renderSkillDimensions((currentSkillInventoryModel || {}).items || []);
      SKILL_TAB_FILTER_IDS.forEach((key) => {
        const control = $("skill-inventory-" + key);
        if (control) control.value = saved[key] || (key === "search" ? "" : (key === "sort" ? "name" : "all"));
      });
      selectedSkillInventoryIds.clear();
      currentSkillInventoryQuick = "all";
      currentSkillInventoryTriage = "all";
      currentSkillsHubView = "all";
      renderSkillInventoryFiltered();
    }

    function renderSkillManagementTabs(items) {
      const location = selectValue("skill-inventory-location-filter");
      const loaded = currentSkillInventoryModel !== null;
      const labels = [["repository", "仓库"], ["local", "当前设备"], ["other", "其他设备"]];
      $("skill-location-tabs").innerHTML = labels.map(([id,label]) => `<button type="button" role="tab" id="skill-tab-${id}" aria-controls="skill-inventory-list" aria-selected="${id === location}" data-location="${id}" onclick="selectSkillManagementTab(this.dataset.location)">${label}<b>${loaded ? items.filter((item) => skillInventoryPresence(item)[id]).length : "—"}</b></button>`).join("");
      const context = {repository:"维护共享仓库：查看发布记录、适用工具及生命周期。",local:`维护 ${currentClientName()}：查看本机安装、仓库发布状态及版本差异；操作仅作用于当前设备。`,other:"查看其他设备最近上报的安装记录；请在对应设备维护，不会从这里操作远端工具。"};
      $("skill-location-context").textContent = context[location] || context.repository;
      const panel = $("skill-inventory-list");
      if (panel) { panel.setAttribute("role", "tabpanel"); panel.setAttribute("aria-labelledby", "skill-tab-" + location); }
      const scan = document.querySelector(".skills-heading-actions button");
      if (scan) scan.hidden = location !== "local";
    }

    function selectSkillDimension(dimension, value) {
      const ids = { central: "skill-inventory-central-filter", scope: "skill-inventory-scope-filter", location: "skill-inventory-location-filter", ownership: "skill-inventory-ownership-filter", project: "skill-inventory-project-filter", tool: "skill-inventory-tool-filter" };
      const control = $(ids[dimension]);
      if (!control) return;
      control.value = value;
      currentSkillInventoryQuick = "all";
      currentSkillInventoryTriage = "all";
      currentSkillsHubView = "all";
      renderSkillInventoryFiltered();
    }

    function skillDimensionButton(dimension, value, label, detail, count, selected) {
      const active = selected === value;
      return `<button type="button" class="skill-dimension-option${active ? " active" : ""}" data-dimension="${escapeHtml(dimension)}" data-value="${escapeHtml(value)}" aria-pressed="${active}" onclick="selectSkillDimension(this.dataset.dimension, this.dataset.value)"><span><strong>${escapeHtml(label)}</strong>${detail ? `<small>${escapeHtml(detail)}</small>` : ""}</span><b>${escapeHtml(text(count))}</b></button>`;
    }

    function renderSkillDimensions(items) {
      const filters = skillInventoryFilters();
      const loaded = currentSkillInventoryModel !== null;
      const count = (dimension, value) => loaded ? filterSkillInventoryItems(items, { ...filters, [dimension]: value }).length : "—";
      const scope = $("skill-scope-options");
      const ownership = $("skill-ownership-options");
      const tools = $("skill-tool-options");
      if (!scope || !ownership || !tools) return;
      renderSkillManagementTabs(items);
      const scopes = [["all", "全部", ""], ["global", "public", "全局公共"], ["project", "private", "项目私有"], ["personal", "个人私有", "仅本机"], ["device-private", "设备私有", "指定设备使用"]];
      scope.innerHTML = scopes.map(([id, label, detail]) => skillDimensionButton("scope", id, label, detail, count("scope", id), filters.scope)).join("");
      const owners = [["all", "全部归属"], ["self", "自研"], ["third-party", "三方"], ["unknown", "待确认"]];
      ownership.innerHTML = owners.map(([id,label]) => skillDimensionButton("ownership",id,label,"",count("ownership",id),filters.ownership)).join("");
      const publicationOptions = $("skill-inventory-central-filter").options;
      $("skill-publication-options").innerHTML = Array.from(publicationOptions, ({value, label}) =>
        skillDimensionButton("central", value, label, "", count("central", value), filters.central)
      ).join("");
      const projectControl = $("skill-inventory-project-filter");
      const projectOptionsEl = $("skill-project-options");
      const projectItems = items.filter((item) => skillInventoryPresence(item)[filters.location]);
      const projects = new Map();
      projectItems.forEach((item) => skillProjects(item, filters.location).forEach((project) => {
        const existing = projects.get(project.id);
        if (!existing || (!existing.path && project.path)) projects.set(project.id, project);
      }));
      const projectCount = (id) => loaded ? filterSkillInventoryItems(items, { ...filters, project: id }).length : "—";
      const options = [...projects.values()].sort((a, b) => {
        if (loaded) {
          const diff = Number(projectCount(b.id)) - Number(projectCount(a.id));
          if (diff) return diff;
        }
        return a.name.localeCompare(b.name) || a.id.localeCompare(b.id);
      });
      const noneCount = loaded ? filterSkillInventoryItems(items, { ...filters, project: "none" }).length : "—";
      const unknownCount = loaded ? filterSkillInventoryItems(items, { ...filters, project: "unknown" }).length : "—";
      projectControl.innerHTML = '<option value="all">全部项目</option>'
        + options.map((project) => `<option value="${escapeHtml(project.id)}">${escapeHtml(project.name)}${project.path ? " · " + escapeHtml(project.path) : ""} (${projectCount(project.id)})</option>`).join("")
        + `<option value="none">通用 / 未归属 (${noneCount})</option>`
        + `<option value="unknown">项目待确认 (${unknownCount})</option>`;
      projectControl.value = filters.project || "all";
      if (!projectControl.value) projectControl.value = "all";
      const selectedProject = projectControl.value;
      if (projectOptionsEl) {
        const primaryProjects = options.slice(0, 6);
        const extraProjects = options.slice(6);
        const projectBtn = (project) => skillDimensionButton("project", project.id, project.name, "", projectCount(project.id), selectedProject);
        const extraHtml = extraProjects.length
          ? `<details class="skill-more-tools"${extraProjects.some((project) => project.id === selectedProject) ? " open" : ""}><summary>更多项目 (${extraProjects.length})</summary><div>${extraProjects.map(projectBtn).join("")}</div></details>`
          : "";
        const noneHtml = (options.length || selectedProject === "none")
          ? skillDimensionButton("project", "none", "未归属", "通用", noneCount, selectedProject)
          : "";
        const unknownHtml = ((loaded && Number(unknownCount) > 0) || selectedProject === "unknown")
          ? skillDimensionButton("project", "unknown", "项目待确认", "", unknownCount, selectedProject)
          : "";
        projectOptionsEl.innerHTML = skillDimensionButton("project", "all", "全部项目", "", count("project", "all"), selectedProject)
          + primaryProjects.map(projectBtn).join("")
          + extraHtml
          + noneHtml
          + unknownHtml;
      }
      $("skill-project-note").textContent = loaded
        ? (options.length ? `${options.length} 个项目 · 覆盖全局与项目私有，可与适用范围组合筛选` : "暂未声明所属项目")
        : "等待项目上报";
      const catalog = skillInventoryTools();
      const primary = ["claude-code", "codex", "cursor", "openclaw"];
      const toolCount = (id) => count("tool", id);
      const toolButton = (tool) => skillDimensionButton("tool", tool.id, tool.label, "", toolCount(tool.id), filters.tool);
      const extra = catalog.filter((tool) => !primary.includes(tool.id));
      tools.innerHTML = skillDimensionButton("tool", "all", "全部工具", "", toolCount("all"), filters.tool)
        + primary.map((id) => catalog.find((tool) => tool.id === id)).filter(Boolean).map(toolButton).join("")
        + `<details class="skill-more-tools"${extra.some((tool) => tool.id === filters.tool) ? " open" : ""}><summary>更多工具</summary><div>${extra.map(toolButton).join("")}</div></details>`;
    }

    // Claude, Cursor and DeepSeek paths: Simple Icons 16.40.0, CC0-1.0.
    // Remaining compact adapter glyphs are local UI symbols, not vendor-supplied logos.
    const TOOL_BRAND_PATHS = {"claude-code":{"path":"m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z","hex":"D97757"},"cursor":{"path":"M11.503.131 1.891 5.678a.84.84 0 0 0-.42.726v11.188c0 .3.162.575.42.724l9.609 5.55a1 1 0 0 0 .998 0l9.61-5.55a.84.84 0 0 0 .42-.724V6.404a.84.84 0 0 0-.42-.726L12.497.131a1.01 1.01 0 0 0-.996 0M2.657 6.338h18.55c.263 0 .43.287.297.515L12.23 22.918c-.062.107-.229.064-.229-.06V12.335a.59.59 0 0 0-.295-.51l-9.11-5.257c-.109-.063-.064-.23.061-.23","hex":"000000"},"deepseek-harness":{"path":"M23.748 4.651c-.254-.124-.364.113-.512.233-.051.04-.094.09-.137.137-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548-.352-.155-.708-.311-.955-.65-.172-.24-.219-.509-.305-.774-.055-.16-.11-.323-.293-.35-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393.137.094.172.187.129.323-.082.28-.18.553-.266.833-.055.179-.137.218-.328.14a5.5 5.5 0 0 1-1.737-1.179c-.857-.828-1.631-1.743-2.597-2.46a12 12 0 0 0-.689-.47c-.985-.957.13-1.743.387-1.836.27-.098.094-.433-.778-.428-.872.003-1.67.295-2.687.685a3 3 0 0 1-.465.136 9.6 9.6 0 0 0-2.883-.101c-1.885.21-3.39 1.1-4.497 2.622C.082 8.776-.231 10.854.152 13.02c.403 2.284 1.568 4.175 3.36 5.653 1.857 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.132-.284 4.994-1.86.47.234.962.328 1.78.398.629.058 1.235-.031 1.705-.129.735-.155.684-.836.418-.961-2.155-1.004-1.682-.595-2.112-.926 1.095-1.295 2.768-3.598 3.284-6.733.05-.346.115-.834.108-1.114-.004-.171.035-.238.23-.257a4.2 4.2 0 0 0 1.545-.475c1.397-.763 1.96-2.016 2.093-3.517.02-.23-.004-.467-.247-.588M11.58 18.168c-2.088-1.642-3.101-2.183-3.52-2.16-.39.024-.32.472-.234.763.09.288.207.487.371.74.114.167.192.416-.113.603-.673.416-1.842-.14-1.897-.168-1.361-.801-2.5-1.86-3.301-3.306-.775-1.393-1.225-2.888-1.299-4.482-.02-.385.094-.522.477-.592a4.7 4.7 0 0 1 1.53-.038c2.131.311 3.946 1.264 5.467 2.774.868.86 1.525 1.887 2.202 2.89.72 1.066 1.494 2.082 2.48 2.915.348.291.626.513.892.677-.802.09-2.14.109-3.055-.615zm1.001-6.44a.306.306 0 0 1 .415-.287.3.3 0 0 1 .113.074.3.3 0 0 1 .086.214c0 .17-.136.307-.308.307a.303.303 0 0 1-.306-.307m3.11 1.596c-.2.081-.4.151-.591.16a1.25 1.25 0 0 1-.798-.254c-.274-.23-.47-.358-.551-.758a1.7 1.7 0 0 1 .015-.588c.07-.327-.007-.537-.238-.727-.188-.156-.426-.199-.689-.199a.6.6 0 0 1-.254-.078.253.253 0 0 1-.114-.358 1 1 0 0 1 .192-.21c.356-.202.767-.136 1.146.016.352.144.618.408 1.001.782.392.451.462.576.685.915.176.264.336.536.446.848.066.194-.02.353-.25.45","hex":"5786FE"}};
    function toolIconSvg(id) {
      const brand = TOOL_BRAND_PATHS[id];
      const symbols = {
        codex: '<rect x="2" y="3" width="20" height="18" rx="5" fill="currentColor"/><path d="m7 8 4 4-4 4m6 0h4" fill="none" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
        qoder: '<path d="M18.5 16.5A8 8 0 1 1 20 12v8l-7-7" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>',
        doubao: '<path d="M3 11a9 8 0 0 1 18 0 9 8 0 0 1-12 7l-5 3 1-6Z" fill="currentColor"/><circle cx="9" cy="11" r="1.1" fill="white"/><circle cx="15" cy="11" r="1.1" fill="white"/>',
        workbuddy: '<path d="m2 6 4 13 6-8 6 8 4-13" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linejoin="round" stroke-linecap="round"/>',
        'cc-switch': '<path d="M3 7h16l-4-4M21 17H5l4 4" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>',
        skillshub: '<path d="M2 6h8l2 3h10v12H2Z" fill="currentColor"/><path d="M7 12h3v3H7zm7 0h3v3h-3zm-7 5h3v2H7zm7 0h3v2h-3z" fill="white"/>',
        openclaw: '<path d="M6 3 3 5l1 5 4 2-1 7 5 3 5-3-1-7 4-2 1-5-3-2-2 5-3 2h-2L8 8Z" fill="currentColor"/>',
      };
      const color = brand ? '#' + brand.hex : ({codex:'#18212e',qoder:'#7357f4',doubao:'#3479dc',workbuddy:'#159b86','cc-switch':'#4382ce',skillshub:'#8b65bb',openclaw:'#dc5860'}[id] || '#64748b');
      const body = brand ? `<path d="${brand.path}"/>` : (symbols[id] || '<circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/>');
      return `<svg viewBox="0 0 24 24" width="23" height="23" aria-hidden="true" focusable="false" style="color:${color}">${body}</svg>`;
    }

    function currentDeviceTools() {
      const catalog = skillInventoryTools();
      if (localToolRegistry && Array.isArray(localToolRegistry.tools)) {
        return localToolRegistry.tools.filter((tool) => tool.registered).map((entry) => ({
          ...(catalog.find((tool) => tool.id === entry.id) || {id:entry.id,label:entry.name,aliases:[entry.id]}),
          label: entry.name, localInstall: Boolean(entry.supports_install), primaryRoot: entry.primary_root,
        }));
      }
      const workspace = localWorkspaceFromExecutor || ((window.lastDashboard || {}).local_workspace || {});
      const observed = Array.isArray(workspace.tools) ? workspace.tools : [];
      const ids = new Set(observed.filter((tool) => tool.managed === true || tool.installed || tool.state === 'detected').map((tool) => tool.id));
      return catalog.filter((tool) => ids.has(tool.id)).map((tool) => ({...tool,localInstall:tool.localInstall && !['cc-switch','skillshub'].includes(tool.id)}));
    }

    function showToolActionToast(kind, title, detail) {
      const toast = $('tool-action-toast');
      if (!toast) return;
      toast.hidden = false;
      toast.className = `tool-action-toast ${kind || ''}`;
      $('tool-action-toast-title').textContent = title;
      $('tool-action-toast-detail').textContent = detail || '';
    }

    function renderToolSetup() {
      const target = $('tool-setup-grid');
      if (!target) return;
      const tools = localToolRegistry && Array.isArray(localToolRegistry.tools) ? localToolRegistry.tools : [];
      $('tool-setup-device').textContent = currentClientName();
      $('tool-setup-count').textContent = tools.length ? `${tools.filter((tool) => tool.registered).length} 个已引入 · ${tools.length} 个适配器` : '等待读取本机工具';
      const ready = executorAvailable && executorAllowLocalWrites && !toolRegistryBusy;
      const cards = (entries) => entries.map((tool) => {
        const canInitialize = tool.supports_install || tool.detected;
        const initialize = tool.registered && !tool.primary_exists && tool.supports_install;
        return `<article class="tool-setup-card" data-tool-id="${escapeHtml(tool.id)}">
          <div class="tool-setup-logo">${toolIconSvg(tool.id)}</div>
          <div class="tool-setup-copy"><strong>${escapeHtml(tool.name)}</strong><span title="${escapeHtml(tool.primary_root)}">${escapeHtml(tool.primary_root)}</span><small>${tool.supports_install ? (tool.primary_exists ? '技能目录可用' : '可初始化技能目录') : '历史工具 · 仅查看已有安装'}</small></div>
          <div class="tool-setup-actions">${initialize ? `<button type="button" data-tool-id="${escapeHtml(tool.id)}" data-register="true" onclick="changeLocalToolRegistration(this)" ${ready ? '' : 'disabled'}>初始化目录</button>` : ''}<button type="button" class="${tool.registered ? 'secondary' : 'primary'}" data-tool-id="${escapeHtml(tool.id)}" data-register="${!tool.registered}" onclick="changeLocalToolRegistration(this)" ${ready && (tool.registered || canInitialize) ? '' : 'disabled'}>${tool.registered ? '移出列表' : (tool.primary_exists ? '引入工具' : '初始化并引入')}</button></div>
        </article>`;
      }).join('');
      const registered = tools.filter((tool) => tool.registered);
      const available = tools.filter((tool) => !tool.registered);
      target.innerHTML = tools.length ? `<h3>当前设备工具 <span>${registered.length}</span></h3><div class="tool-setup-card-list">${cards(registered) || '<div class="empty">尚未引入工具，从下方选择即可。</div>'}</div><h3>可引入的工具 <span>${available.length}</span></h3><div class="tool-setup-card-list">${cards(available) || '<div class="empty">支持的工具已全部引入。</div>'}</div>` : '<div class="empty">连接本机助手后可读取并引入工具。</div>';
      const status = $('tool-setup-feedback');
      status.textContent = toolRegistryFeedback.message;
      status.className = 'tool-setup-feedback ' + toolRegistryFeedback.kind;
      status.hidden = !toolRegistryFeedback.message;
    }

    async function refreshLocalToolRegistry() {
      if (toolRegistryBusy) return;
      toolRegistryBusy = true;
      renderToolSetup();
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/local-tools`, {cache:'no-store'});
        const payload = await response.json();
        if (!response.ok || !payload.ok || !Array.isArray(payload.tools) || !payload.revision) throw new Error(response.status === 404 ? '本机助手需更新后才能管理工具。' : (payload.error || '暂时无法读取本机工具。'));
        localToolRegistry = payload;
        executorAvailable = true;
        executorAllowLocalWrites = Boolean(payload.allow_local_writes);
        executorDeviceId = payload.device_id || executorDeviceId;
        executorDeviceName = payload.device_name || executorDeviceName;
        toolRegistryFeedback = {kind:'',message:payload.allow_local_writes ? '' : '本机助手处于只读模式，暂不能引入或移出工具。'};
        renderSkillInventoryFiltered();
      } catch (error) {
        toolRegistryFeedback = {kind:'error',message:error.message};
      } finally {
        toolRegistryBusy = false;
        renderToolSetup();
      }
    }

    async function changeLocalToolRegistration(button) {
      if (toolRegistryBusy || !localToolRegistry || !executorAvailable || !executorAllowLocalWrites) return;
      const tool = localToolRegistry.tools.find((entry) => entry.id === button.dataset.toolId);
      if (!tool) return;
      const register = button.dataset.register === 'true';
      toolRegistryBusy = true;
      toolRegistryFeedback = {kind:'',message:register ? `正在引入 ${tool.name}…` : `正在将 ${tool.name} 移出列表…`};
      renderToolSetup();
      let saved = false;
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/local-tools/${register ? 'register' : 'remove'}`, {
          method:'POST',headers:{'Content-Type':'application/json'},cache:'no-store',
          body:JSON.stringify({tool_id:tool.id,initialize:register && !tool.primary_exists,expected_revision:localToolRegistry.revision,confirm:register ? 'REGISTER_TOOL' : 'REMOVE_TOOL'}),
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok) {
          if (response.status === 409) {
            const current = await fetch(`${EXECUTOR_URL}/api/local-tools`,{cache:'no-store'});
            const latest = await current.json();
            if (current.ok && latest.ok && Array.isArray(latest.tools)) localToolRegistry = latest;
          }
          throw new Error(payload.error || '工具配置未保存。');
        }
        localToolRegistry = payload;
        saved = true;
        toolRegistryFeedback = {kind:'success',message:register ? `${tool.name} 已引入，已显示在当前设备工具栏。` : `${tool.name} 已移出列表，已有安装和目录保持原样。`};
        renderSkillInventoryFiltered();
        await refreshLocalWorkspace({quiet:true});
      } catch (error) {
        toolRegistryFeedback = {kind:'error',message:error.message};
      } finally {
        toolRegistryBusy = false;
        renderToolSetup();
      }
      if (saved) {
        try {
          const response = await fetch(`${EXECUTOR_URL}/api/mac-peer-status-refresh`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
          const payload = await response.json();
          if (!response.ok || !payload.ok) throw new Error('status pending');
          await refresh(true);
        } catch (_) {
          toolRegistryFeedback.message += ' 设备上报稍后重试，本机配置已保存。';
          renderToolSetup();
        }
      }
    }

    function skillToolActionPlan(item, toolId) {
      if (skillToolOwner(item)) return {allowed:false,reason:"工具托管，请通过所属工具安装或更新。",route:"readonly"};
      if (skillPlugin(item)?.kind === "managed") return {allowed:false,reason:"插件托管，请通过所属插件安装或更新。",route:"readonly"};
      const tool = currentDeviceTools().find((entry) => entry.id === toolId);
      if (!tool) {
        const known = skillInventoryTools().find((entry) => entry.id === toolId);
        return known && !known.localInstall ? {allowed:false,reason:'此工具由对应设备维护。',route:'readonly'} : {allowed:false,reason:'先在“初始化 / 引入工具”中引入此工具。',route:'setup'};
      }
      if (!tool.localInstall) return {allowed:false,reason:'历史工具仅展示已有安装。',route:'readonly'};
      if (effectiveSkillScope(item) === 'project') return {allowed:false,reason:'项目私有 Skill 需要在所属项目中维护。',route:'readonly'};
      const state = (item.central || {}).state;
      if (state === 'deprecated') return {allowed:false,reason:'仓库已废弃此 Skill。',route:'readonly'};
      if (state === 'published') return skillTargetsTool(item, tool) ? {allowed:true,route:'central'} : {allowed:false,route:'readonly',reason:'此 Skill 未声明适用于该工具。'};
      const source = macPublishSourcePath(item);
      return source ? {allowed:true,route:'local',source} : {allowed:false,route:'readonly',reason:'等待本机助手上报可用来源路径。'};
    }

    function closeToolActionDialog() {
      const dialog = $('tool-action-dialog');
      if (!dialog) return;
      if (typeof dialog.close === 'function') dialog.close();
      else dialog.removeAttribute('open');
    }

    function showSkillToolDialog(item, toolId) {
      const tool = skillInventoryTools().find((entry) => entry.id === toolId);
      const plan = skillToolActionPlan(item, toolId);
      const installed = skillInstallationPairs(item).filter((pair) => inventoryDeviceKey(pair.device_id) === inventoryDeviceKey(currentClientId()) && inventoryToolKey(pair.tool_id) === toolId);
      const active = installed.length > 0;
      const label = (tool || {}).label || toolId;
      const dialog = $('tool-action-dialog');
      $('tool-action-dialog-title').textContent = `${label} · ${item.skill_id}`;
      $('tool-action-dialog-body').innerHTML = `<p>${active ? (installed.some((pair) => pair.is_symlink) ? '已链接到当前设备工具' : '已安装到当前设备工具') : '尚未安装到当前设备工具'}</p>${installed.map((pair) => `<div class="tool-installed-path">${escapeHtml(String(pair.path || '路径未上报'))}${pair.is_symlink && pair.source_path ? `<small>→ ${escapeHtml(pair.source_path)}</small>` : ''}</div>`).join('')}${!plan.allowed ? `<p class="muted">${escapeHtml(plan.reason)}</p>` : ''}`;
      const writeReady = executorAvailable && executorAllowLocalWrites && !activeToolIconAction;
      $('tool-action-dialog-actions').innerHTML = (plan.allowed ? `<button type="button" class="primary" data-skill-id="${escapeHtml(item.skill_id)}" data-tool-id="${escapeHtml(toolId)}" data-action="install" onclick="runSkillToolAction(this.dataset.skillId,this.dataset.toolId,this.dataset.action)" ${writeReady ? '' : 'disabled'}>${active ? '检查更新 / 重新安装' : '安装到此工具'}</button>` : '') + (active && !skillToolOwner(item) && currentDeviceTools().some((entry) => entry.id === toolId && entry.localInstall) ? `<button type="button" data-skill-id="${escapeHtml(item.skill_id)}" data-tool-id="${escapeHtml(toolId)}" data-action="remove" onclick="runSkillToolAction(this.dataset.skillId,this.dataset.toolId,this.dataset.action)" ${writeReady ? '' : 'disabled'}>移除此 Skill</button>` : '');
      if (typeof dialog.showModal === 'function') dialog.showModal();
      else dialog.setAttribute('open','');
    }

    function clickSkillToolIcon(button) {
      const item = ((currentSkillInventoryModel || {}).items || []).find((entry) => entry.skill_id === button.dataset.skillId);
      if (!item || selectValue('skill-inventory-location-filter') === 'other') return;
      const plan = skillToolActionPlan(item,button.dataset.toolId);
      if (plan.route === 'setup') {
        selectDashboardTab('tool-setup');
        return;
      }
      const installed = macInstalledToolIds(item).has(button.dataset.toolId);
      if (installed || !plan.allowed) showSkillToolDialog(item,button.dataset.toolId);
      else return runSkillToolAction(item.skill_id,button.dataset.toolId,'install');
    }

    async function runSkillToolAction(skillId,toolId,action) {
      if (activeToolIconAction || !['install','remove'].includes(action)) return;
      if (!executorAvailable || !executorAllowLocalWrites) {
        showToolActionToast('yellow','本机工具操作暂不可用','请连接本机助手并开启本机写入后重试。');
        return;
      }
      const item = ((currentSkillInventoryModel || {}).items || []).find((entry) => entry.skill_id === skillId);
      if (!item || selectValue('skill-inventory-location-filter') === 'other') return;
      const plan = skillToolActionPlan(item,toolId);
      const tool = currentDeviceTools().find((entry) => entry.id === toolId);
      if (skillToolOwner(item) || !tool || !tool.localInstall || (action !== 'remove' && !plan.allowed)) return;
      closeToolActionDialog();
      activeToolIconAction = true;
      try {
        const button = {dataset:{skillId,toolId,toolLabel:tool.label,sourcePath:plan.source || ''}};
        if (action === 'remove') await uninstallMacToolSkill(button);
        else if (plan.route === 'central') await installCentralSkillToTool(button);
        else await installLocalSkillToTool(button);
      } finally {
        activeToolIconAction = false;
        setExecutorButtons(executorAvailable);
      }
    }

    function skillToolCoverage(item) {
      const location = selectValue('skill-inventory-location-filter');
      const otherDevice = location === 'other';
      const ids = skillToolIdsAtLocation(item,location);
      const localTools = currentDeviceTools();
      const localIds = new Set(localTools.map((tool) => tool.id));
      const catalog = otherDevice ? skillInventoryTools().filter((tool) => ids.has(tool.id)) : localTools;
      const declaredElsewhere = location === 'repository'
        ? skillInventoryTools().filter((tool) => ids.has(tool.id) && !localIds.has(tool.id)) : [];
      const title = otherDevice ? '其他设备工具' : '当前设备工具';
      const installations = skillInstallationPairs(item);
      let installedCount = 0;
      const icon = (tool, currentDevice) => {
        const pairs = installations.filter((pair) => {
          const local = inventoryDeviceKey(pair.device_id) === inventoryDeviceKey(currentClientId());
          return inventoryToolKey(pair.tool_id) === tool.id && (currentDevice ? local : (otherDevice && !local));
        });
        const active = pairs.length > 0;
        const linked = pairs.some((pair) => pair.is_symlink);
        if (active && currentDevice) installedCount++;
        const state = active ? (linked ? '已链接' : '已安装') : (currentDevice ? '未安装' : '仓库适用');
        const plan = otherDevice ? {allowed:false,route:'readonly'} : skillToolActionPlan(item,tool.id);
        const action = otherDevice ? '只读上报' : (active ? (skillToolOwner(item) ? '点击查看托管路径' : '点击查看安装或更新') : (plan.route === 'setup' ? '点击引入此工具' : (plan.allowed ? '点击安装' : (plan.reason || '只读'))));
        const label = `${tool.label} · ${state} · ${action}`;
        const classes = `skill-tool-presence tool-icon-button ${active ? 'installed' : (plan.allowed ? 'available' : (currentDevice ? 'unreported' : 'declared'))}`;
        const content = `${toolIconSvg(tool.id)}<span class="tool-icon-state" aria-hidden="true">${active ? (linked ? '↗' : '✓') : (plan.allowed ? '+' : (currentDevice ? '−' : ''))}</span><span class="sr-only">${escapeHtml(label)}</span>`;
        if (otherDevice || (!currentDevice && plan.route === 'readonly')) return `<span class="${classes}" title="${escapeHtml(label)}" role="img" aria-label="${escapeHtml(label)}">${content}</span>`;
        const requiresWrite = !active && plan.allowed;
        return `<button type="button" class="${classes}" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}" data-skill-id="${escapeHtml(item.skill_id)}" data-tool-id="${escapeHtml(tool.id)}" data-requires-write="${requiresWrite}" onclick="clickSkillToolIcon(this)" ${requiresWrite && (!executorAvailable || !executorAllowLocalWrites || activeToolIconAction) ? 'disabled' : ''}>${content}</button>`;
      };
      const chips = catalog.map((tool) => icon(tool,!otherDevice)).join('');
      const extra = declaredElsewhere.length ? `<div class="skill-tool-declarations skill-tool-coverage-group"><small>其他适用工具</small><div class="tool-icon-grid">${declaredElsewhere.map((tool) => icon(tool,false)).join('')}</div></div>` : '';
      const empty = otherDevice ? '<span class="muted">暂无工具安装上报</span>' : '<button class="tool-empty-action" type="button" onclick="selectDashboardTab(\'tool-setup\')">＋ 引入工具</button>';
      return `<div class="skill-tool-coverage" aria-label="${title}"><div class="skill-tool-coverage-group"><small>${title}${!otherDevice && catalog.length ? ` <b>${installedCount}/${catalog.length}</b>` : ''}</small>${chips ? `<div class="tool-icon-grid">${chips}</div>` : empty}</div>${extra}</div>`;
    }

    function skillLocationBadges(item) {
      const location = selectValue("skill-inventory-location-filter");
      const owner = skillOwnership(item, location);
      const ownerBadge = `<span class="skill-owner-badge ${owner.id}" title="${escapeHtml(owner.detail)}">${owner.label}${owner.source ? " · " + escapeHtml(owner.source) : ""}${owner.customized ? " · 本地定制" : ""}</span>`;
      const projects = skillProjects(item, location);
      const projectBadges = projects.length
        ? projects.map((project) => `<span class="skill-project-badge" title="${escapeHtml(project.path || project.id)}">项目 · ${escapeHtml(project.name)}</span>`).join("")
        : (effectiveSkillScope(item) === "project" ? '<span class="skill-project-badge unknown">项目待确认</span>' : "");
      const devices = location === "other" ? [...new Set(skillInstallationPairs(item).filter((pair) => inventoryDeviceKey(pair.device_id) !== inventoryDeviceKey(currentClientId())).map((pair) => pair.device_name || pair.device_id))].map((name) => `<span>${escapeHtml(name)}</span>`).join("") : "";
      return ownerBadge + projectBadges + devices;
    }

    function skillInventoryFilters() {
      return {
        query: textInputValue("skill-inventory-search").toLowerCase(),
        location: selectValue("skill-inventory-location-filter"),
        central: selectValue("skill-inventory-central-filter"),
        scope: selectValue("skill-inventory-scope-filter"),
        ownership: selectValue("skill-inventory-ownership-filter"),
        project: selectValue("skill-inventory-project-filter"),
        tool: selectValue("skill-inventory-tool-filter"),
        device: selectValue("skill-inventory-device-filter"),
        sync: selectValue("skill-inventory-sync-filter"),
        quick: currentSkillInventoryQuick,
        triage: currentSkillInventoryTriage,
      };
    }

    function filterSkillInventoryItems(items, filters) {
      return items.filter((item) => {
        const installed = macInstalledToolIds(item);
        const centralState = text((item.central || {}).state || "unpublished");
        const location = filters.location || "all";
        if (location !== "all" && !skillInventoryPresence(item)[location]) return false;
        if (filters.quick === "local_installable" && macInstallableTools(item, installed, centralState).length === 0) return false;
        if (filters.quick === "local_installed" && installed.size === 0) return false;
        if (filters.quick === "publishable" && unpublishedTriageKind(item) !== "publishable") return false;
        if (filters.quick === "pending" && Number(item.pending || 0) <= 0) return false;
        if (filters.triage !== "all" && unpublishedTriageKind(item) !== filters.triage) return false;
        if (filters.central !== "all") {
          const kind = skillPublication(item, location).kind;
          const match = filters.central === "published" ? ["published", "changed"].includes(kind)
            : kind === (filters.central === "deprecated" ? "retired" : filters.central);
          if (!match) return false;
        }
        if (filters.scope !== "all" && effectiveSkillScope(item) !== filters.scope) return false;
        if (filters.ownership && filters.ownership !== "all" && skillOwnership(item, location).id !== filters.ownership) return false;
        if (filters.project && filters.project !== "all") {
          const projects = skillProjects(item, location);
          if (filters.project === "none") {
            if (projects.length > 0) return false;
          } else if (filters.project === "unknown") {
            if (effectiveSkillScope(item) !== "project" || projects.length > 0) return false;
          } else if (!projects.some((project) => project.id === filters.project)) {
            return false;
          }
        }
        if (filters.sync === "pending" && Number(item.pending || 0) <= 0) return false;
        if (filters.sync === "clean" && Number(item.pending || 0) > 0) return false;
        if (filters.tool === "mac-none" && installed.size > 0) return false;
        if (filters.tool !== "all" && filters.tool !== "mac-none" && !skillToolIdsAtLocation(item, location).has(inventoryToolKey(filters.tool))) return false;
        if (filters.device !== "all") {
          const installedDevices = new Set((Array.isArray(item.installed_devices) ? item.installed_devices : []).map((value) => text(value)));
          if (filters.device === "none") {
            if (installedDevices.size > 0) return false;
          } else if (!deviceFilterMatches(installedDevices, filters.device)) {
            return false;
          }
        }
        if (filters.query) {
          const haystack = [
            item.skill_id,
            item.name,
            item.description,
            skillModuleSearchText(item, location),
            effectiveSkillScope(item),
            centralState,
            skillOwnership(item, location).label,
            ...skillProjects(item, location).flatMap((project) => [project.name, project.path, project.id]),
            ...(Array.isArray(item.installed_tools) ? item.installed_tools : []),
            ...(Array.isArray(item.installed_devices) ? item.installed_devices : []),
            ...(Array.isArray(item.installed_device_tools) ? item.installed_device_tools.map((entry) => entry && (entry.key || `${entry.device_id}/${entry.tool_id}`)) : []),
          ].map((value) => String(value || "").toLowerCase()).join(" ");
          if (!haystack.includes(filters.query)) return false;
        }
        return true;
      });
    }

    function deviceFilterMatches(installedDevices, filterDevice) {
      const clean = text(filterDevice);
      if (installedDevices.has(clean)) return true;
      if (clean === "openclaw") return installedDevices.has("oc-vps");
      if (clean === "oc-vps") return installedDevices.has("openclaw");
      if (clean === "windows") return installedDevices.has("win");
      if (clean === "win") return installedDevices.has("windows");
      return false;
    }

    function resetSkillInventoryFilters() {
      currentSkillInventoryTriage = "all";
      currentSkillInventoryQuick = "all";
      currentSkillsHubView = "all";
      $("skill-inventory-ownership-filter").value = "all";
      $("skill-inventory-project-filter").value = "all";
      $("skill-inventory-sort").value = "name";
      $("skill-inventory-search").value = "";
      $("skill-inventory-central-filter").value = currentSkillManagementTab === "local" ? "changed" : "all";
      $("skill-inventory-scope-filter").value = "all";
      $("skill-inventory-tool-filter").value = "all";
      const deviceFilter = $("skill-inventory-device-filter");
      if (deviceFilter) deviceFilter.value = "all";
      $("skill-inventory-sync-filter").value = "all";
      renderSkillInventoryTriage((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryWorkbench((currentSkillInventoryModel || {}).items || []);
      renderSkillInventoryFiltered();
      renderSkillsHubChrome(window.lastDashboard || {});
    }

    function textInputValue(id) {
      const element = $(id);
      return element ? String(element.value || "").trim() : "";
    }

    function selectValue(id) {
      const element = $(id);
      return element ? String(element.value || "all") : "all";
    }

    function inventoryWithLiveLocal(inventory) {
      const baseItems = Array.isArray(inventory.items) ? inventory.items : [];
      const bySkill = {};
      const liveTools = localWorkspaceFromExecutor && Array.isArray(localWorkspaceFromExecutor.tools)
        ? localWorkspaceFromExecutor.tools : [];
      const authoritativeTools = new Set(liveTools.map((tool) => tool.id));
      if (localWorkspaceFromExecutor && localWorkspaceFromExecutor.tool_registry) {
        (localWorkspaceFromExecutor.tool_registry.tools || []).forEach((tool) => authoritativeTools.add(tool.id));
      }
      baseItems.forEach((item) => {
        const skillId = text(item.skill_id);
        if (!skillId) return;
        bySkill[skillId] = {
          ...item,
          central: item.central || { state: "unpublished" },
          installations: Array.isArray(item.installations) ? [...new Map(item.installations.filter((entry) => !(inventoryDeviceKey(entry.device_id) === inventoryDeviceKey(currentClientId()) && authoritativeTools.has(entry.tool_id))).map((entry) => [`${entry.device_id}::${entry.tool_id}::${entry.path || ''}`, entry])).values()] : [],
        };
      });
      liveTools.forEach((tool) => {
        const toolId = text(tool.id || "unknown");
        const toolName = text(tool.name || toolId);
        const skills = Array.isArray(tool.skill_items) ? tool.skill_items : [];
        skills.forEach((skill) => {
          const skillId = text(skill.skill_id);
          if (!skillId) return;
          const entry = bySkill[skillId] || {
            skill_id: skillId,
            name: skill.name || skillId,
            description: skill.description || "",
            scope: skill.scope || "global",
            central: { state: "unpublished" },
            sync_state: "ok",
            pending: 0,
            installations: [],
          };
          const clientId = currentClientId();
          const installKey = `${clientId}::${toolId}`;
          const existingIndex = entry.installations.findIndex((installed) => `${text(installed.device_id)}::${text(installed.tool_id)}` === installKey);
          const liveInstallation = Object.fromEntries(Object.entries({
              device_id: clientId,
              device_name: currentClientName(),
              tool_id: toolId,
              tool_name: toolName,
              state: "installed",
              path: skill.path,
              content_hash: skill.content_hash,
              publish_content_hash: skill.publish_content_hash,
              storage: skill.storage || "unknown",
              managed_by: skill.managed_by || null,
              publication_policy: installationPolicy(skill),
              plugin: skill.plugin || null,
              release_version: skill.release_version,
              risk_level: skill.risk_level,
              is_symlink: skill.is_symlink,
              source_path: skill.source_path,
              ownership: skill.ownership,
              provenance: skill.provenance,
              project: skill.project,
              projects: skill.projects,
              project_path: skill.project_path,
              project_name: skill.project_name,
              project_id: skill.project_id,
          }).filter(([, value]) => value != null));
          // Preserve the user's independent installation when a tool ships a homonym.
          if (existingIndex >= 0 && installationOwner(liveInstallation) &&
              !installationOwner(entry.installations[existingIndex])) return;
          if (existingIndex < 0) entry.installations.push(liveInstallation);
          else entry.installations[existingIndex] = liveInstallation;
          entry.name = entry.name || skill.name || skillId;
          entry.scope = mergeInventoryScope(entry, skill.scope);
          bySkill[skillId] = entry;
        });
      });
      const items = Object.values(bySkill).map((item) => {
        const installations = Array.isArray(item.installations) ? item.installations : [];
        const installedTools = [...new Set(installations.map((installed) => text(installed.tool_id)).filter(Boolean))].sort();
        const installedDevices = [...new Set(installations.map((installed) => text(installed.device_id)).filter(Boolean))].sort();
        const installedDeviceTools = [...new Map(installations
          .map((installed) => {
            const deviceId = text(installed.device_id);
            const toolId = text(installed.tool_id);
            if (!deviceId || !toolId) return null;
            return [`${deviceId}/${toolId}`, { device_id: deviceId, tool_id: toolId, key: `${deviceId}/${toolId}` }];
          })
          .filter(Boolean)).values()].sort((a, b) => text(a.key).localeCompare(text(b.key)));
        return {
          ...item,
          publication_policy: localPublicationPolicy(item,'all'),
          tool_managed: Boolean(skillToolOwner(item,'all')),
          plugin_managed: skillPlugin(item,'all')?.kind === 'managed',
          installed_tools: installedTools,
          installed_devices: installedDevices,
          installed_device_tools: installedDeviceTools,
          tool_count: installedTools.length,
          device_count: installedDevices.length,
          device_tool_count: installedDeviceTools.length,
        };
      }).sort((a, b) => {
        const pendingA = Number(a.pending || 0) > 0 ? 0 : 1;
        const pendingB = Number(b.pending || 0) > 0 ? 0 : 1;
        return pendingA - pendingB || text(a.skill_id).localeCompare(text(b.skill_id));
      });
      return {
        total: items.length,
        published: items.filter((item) => (item.central || {}).state === "published").length,
        unpublished: items.filter(item => item.central?.state === "unpublished" && !item.plugin_managed && !item.tool_managed && !item.publication_policy).length,
        personal: items.filter(item => item.publication_policy === "personal").length,
        marketplace: items.filter(item => item.publication_policy === "marketplace").length,
        tool_managed: items.filter(item => item.tool_managed).length,
        plugin_managed: items.filter(item => item.plugin_managed).length,
        project: items.filter((item) => effectiveSkillScope(item) === "project").length,
        items,
      };
    }

    function skillRowPublishPlan(item) {
      if (pendingSkillPublications.has(item.skill_id)) return {allowed:false, reason:""};
      const publication = skillPublication(item);
      if (selectValue("skill-inventory-location-filter") !== "local") return {allowed:false, reason:""};
      if (effectiveSkillScope(item) === "device-private") return {allowed:false, reason:"设备私有不共享"};
      if (publication.kind === "marketplace") {
        const sourcePath = macPublishSourcePath(item,true);
        return {allowed:Boolean(sourcePath),sourcePath,adopt:true,label:"纳入仓库"};
      }
      if (effectiveSkillScope(item) === "global" && publication.copies) {
        const {copies, canonical, release, latest} = publication;
        // Only a matching release can establish which local directory is newer.
        const verified = release && [canonical,...copies].find(pair => pair &&
          pair.publish_content_hash === release.content_hash && pair.release_version?.commit === release.commit &&
          pair.release_version?.repository === release.repository && pair.release_version?.copy_state === "current");
        if (verified && (copies.length || !latest)) {
          const label = latest ? "统一到本机正本并改用软链" : "更新本地与远程仓库并统一软链";
          return {allowed:true,unify:true,localOnly:latest,digest:release.content_hash,sourcePath:verified.path,label,reason:""};
        }
        if ((copies.length || (canonical && !release && [canonical.content_hash,canonical.publish_content_hash].includes(item.central.content_hash))) && publication.kind === "changed") {
          return {allowed:false,reason:"版本来源待核实，暂不覆盖仓库"};
        }
      }

      if (!["unpublished", "changed"].includes(publication.kind)) return {allowed:false, reason:""};
      if (publication.release && (publication.latest || !publication.different.length)) return {allowed:false, reason:""};
      // An update must use a genuinely different local copy, not an unchanged preferred tool.
      const source = {...item, installations:publication.different || skillInstallationPairs(item)};
      const sourcePath = macPublishSourcePath(source);
      const selected = source.installations.find((pair) => pair.path === sourcePath && pair.device_id === currentClientId());
      const label = publication.kind === "changed" && selected
        ? `从 ${selected.tool_name || selected.tool_id} 更新到远程仓库` : "发布到远程仓库";
      return {allowed:Boolean(sourcePath), sourcePath, label, reason:sourcePath ? "" : "等待本机来源路径"};
    }

    function skillRowPublicationStatus(item) {
      if (pendingSkillPublications.has(item.skill_id)) {
        return '<div class="skill-row-publication" role="status"><small>远程仓库</small><strong class="skill-publication-state confirming">已上传 · 等待仓库确认</strong></div>';
      }
      const publication = skillPublication(item, selectValue("skill-inventory-location-filter"));
      if (["plugin","tool","personal","marketplace"].includes(publication.kind)) {
        const plan = publication.kind === "marketplace" ? skillRowPublishPlan(item) : null;
        const adopt = plan?.allowed && plan.adopt
          ? `<button type="button" class="inventory-publish-button" data-skill-id="${escapeHtml(item.skill_id)}" data-source-path="${escapeHtml(plan.sourcePath)}" data-adopt="true" data-publish-label="纳入仓库" onclick="publishInventorySkill(this)" disabled>纳入仓库</button>`
          : "";
        return `<div class="skill-row-publication"><strong class="skill-publication-state ${publication.kind}">${publication.label}</strong><span class="skill-row-version">${escapeHtml(publication.detail)}</span>${adopt}</div>`;
      }
      const labels = {published:"已发布", changed:"已发布 · 本机有差异", unpublished:"未发布", retired:"已废弃", unknown:"状态待确认"};
      const plan = skillRowPublishPlan(item);
      const storageNote = publication.storageDetail ? `<span class="skill-row-version">${escapeHtml(publication.storageDetail)}</span>` : "";
      const action = plan.allowed
        ? `<button type="button" class="inventory-publish-button" data-unify="${plan.unify ? "true" : "false"}" data-local-only="${plan.localOnly ? "true" : "false"}" data-skill-id="${escapeHtml(text(item.skill_id))}" data-source-path="${escapeHtml(plan.sourcePath)}" data-publish-label="${escapeHtml(plan.label)}" onclick="publishInventorySkill(this)" disabled>${escapeHtml(plan.label)}</button>`
        : (plan.reason ? `<span class="skill-row-publish-note">${escapeHtml(plan.reason)}</span>` : "");
      if (publication.release) {
        const version = publication.release.commit.slice(0, 8);
        return `<div class="skill-row-publication" title="按项目正式发布版本 ${escapeHtml(version)} 核对"><small>远程仓库</small><strong class="skill-publication-state ${publication.latest ? "published" : "changed"}">${publication.label}</strong><span class="skill-row-version">${escapeHtml(publication.detail)}</span>${storageNote}</div>${action}`;
      }
      return `<div class="skill-row-publication" title="${escapeHtml(publication.detail)}"><small>远程仓库</small><strong class="skill-publication-state ${publication.kind}">${labels[publication.kind] || labels.unknown}</strong>${publication.kind === "changed" ? `<span class="skill-row-version">${escapeHtml(publication.detail)}</span>` : ""}${["published","changed"].includes(publication.kind) ? '<span class="skill-row-version">最新版待核实</span>' : ""}${storageNote}${publication.label === "已发布 · 版本一致" ? '<span class="skill-row-version">版本一致</span>' : ""}</div>${action}`;
    }

    function renderSkillInventoryRow(item) {
      const location = selectValue("skill-inventory-location-filter");
      const readOnly = location === "other" || Boolean(skillToolOwner(item, location));
      const pending = Number(item.pending || 0) > 0;
      const effectiveScope = effectiveSkillScope(item);
      const reviewAction = pending
        ? `<button type="button" class="inventory-review-button skill-row-warning" data-skill-id="${escapeHtml(text(item.skill_id))}" onclick="openReviewDetailsForSkill(this.dataset.skillId)" aria-label="查看该 Skill 的待确认事项" title="${escapeHtml(text(item.pending))} 项待确认">△</button>`
        : "";
      const description = text(item.description || item.name || "");
      const localOnly = localPublicationPolicy(item, location);
      const scopeClass = localOnly ? "scope-device" : effectiveScope === "global" ? "scope-global" : (effectiveScope === "project" ? "scope-project" : (effectiveScope === "device-private" ? "scope-device" : "scope-unknown"));
      return `
        <article class="skill-inventory-row">
          <label class="skill-inventory-row-select"${readOnly ? ' style="visibility:hidden"' : ""}>
            <input
              type="checkbox"
              class="skill-inventory-select"
              data-skill-id="${escapeHtml(text(item.skill_id))}"
              onchange="toggleSkillInventorySelection(this)"
            ${readOnly ? "disabled" : ""} ${selectedSkillInventoryIds.has(text(item.skill_id)) ? "checked" : ""}>
            <span>选择 ${escapeHtml(text(item.skill_id))}</span>
          </label>
          <div class="skill-inventory-row-icon" aria-hidden="true">${escapeHtml(String(item.skill_id || "S").slice(0, 1).toUpperCase())}</div>
          <div class="skill-inventory-row-main">
            <div>
              <div class="skill-inventory-name"><span class="skill-row-title">${escapeHtml(text(item.skill_id))}</span>${skillShortDesc(item.skill_id) ? `<span class="skill-short-desc">${escapeHtml(skillShortDesc(item.skill_id))}</span>` : ""}${skillSourceBadges(item)}${reviewAction}</div>
              ${description !== "-" ? `<div class="skill-inventory-description" title="${escapeHtml(description)}">${escapeHtml(description)}</div>` : ""}
              <div class="skill-inventory-meta">${skillLocationBadges(item)}</div>
            </div>
          </div>
          <div class="skill-row-status"><div class="skill-row-scope ${scopeClass}">${escapeHtml(localOnly ? "仅本机" : skillScopeLabel(effectiveScope))}</div>${skillRowPublicationStatus(item)}</div>
          ${skillToolCoverage(item)}

          ${skillInventoryRowFeedbackHtml(item)}
        </article>
      `;
    }

    function skillInventoryToolSummary(item, installed, installableTools) {
      const installedLabels = skillInventoryLocalInstallTools()
        .filter((tool) => installed.has(tool.id))
        .map((tool) => tool.label);
      const installableLabels = (Array.isArray(installableTools) ? installableTools : [])
        .map((tool) => tool.label)
        .filter(Boolean);
      const installedByDevice = skillInventoryDeviceInstallMap(item);
      const deviceSummary = skillInventoryDeviceSummary(installedByDevice);
      const chips = [];
      if (installedLabels.length > 0) {
        chips.push(`<span class="ready">已装：${escapeHtml(compactSkillList(installedLabels))}</span>`);
      } else {
        chips.push(`<span>本机未安装</span>`);
      }
      if (installableLabels.length > 0) {
        chips.push(`<span>可装：${escapeHtml(compactSkillList(installableLabels))}</span>`);
      } else if (effectiveSkillScope(item) === "project") {
        chips.push(`<span>项目级不装全局</span>`);
      }
      if (deviceSummary) {
        chips.push(`<span>已覆盖：${escapeHtml(deviceSummary)}</span>`);
      }
      return `<div class="skill-inventory-tool-summary" aria-label="本机工具覆盖">${chips.join("")}</div>`;
    }

    function skillInventoryDeviceInstallMap(item) {
      const installs = Array.isArray(item.installations) ? item.installations : [];
      const byDevice = {};
      installs.forEach((installed) => {
        const device = text(installed.device_id);
        if (!device) return;
        const tool = text(installed.tool_name) || text(installed.tool_id);
        byDevice[device] = byDevice[device] || [];
        if (tool && !byDevice[device].includes(tool)) byDevice[device].push(tool);
      });
      Object.values(byDevice).forEach((tools) => tools.sort());
      return byDevice;
    }

    function skillInventoryDeviceSummary(installedByDevice) {
      const entries = Object.entries(installedByDevice || {})
        .map(([deviceId, tools]) => {
          if (!Array.isArray(tools) || tools.length === 0) return "";
          return `${inventoryDeviceLabel(deviceId)}:${tools.join("、")}`;
        })
        .filter(Boolean);
      return entries.join("；");
    }

    function skillInventoryRowFeedbackHtml(item) {
      const feedback = recentSkillRowFeedbackFor(item.skill_id);
      if (!feedback) return "";
      return `
        <div class="skill-inventory-row-feedback ${escapeHtml(feedback.kind)}" role="status" aria-live="polite">
          <strong>${escapeHtml(feedback.title)}</strong>
          <span>${escapeHtml(feedback.detail)}</span>
        </div>
      `;
    }

    function codexInstallStatus(item, installed, centralState) {
      if (installed.has("codex")) return "Codex 已安装";
      if (centralState !== "published") return "先保存共享库";
      if (effectiveSkillScope(item) === "project") return "项目级不装全局";
      return "可安装到 Codex";
    }

    function toolInstallStatus(item, installed, centralState) {
      if (centralState !== "published") return "先保存共享库";
      if (effectiveSkillScope(item) === "project") return "项目级不装全局";
      const localTools = skillInventoryLocalInstallTools();
      const allInstalled = localTools.every((tool) => installed.has(tool.id) || !skillTargetsTool(item, tool));
      if (allInstalled) return "本机兼容工具已安装";
      return "暂无可安装工具";
    }

    function macInstallableTools(item, installed, centralState) {
      if (skillToolOwner(item)) return [];
      if (centralState !== "published" || effectiveSkillScope(item) === "project") return [];
      return skillInventoryLocalInstallTools()
        .filter((tool) => !installed.has(tool.id) && skillTargetsTool(item, tool));
    }

    function macUninstallableTools(item, installed) {
      if (skillToolOwner(item)) return [];
      return skillInventoryLocalInstallTools()
        .filter((tool) => installed.has(tool.id));
    }

    function macUnpublishedInstallTools(item, installed) {
      if (skillToolOwner(item)) return [];
      return skillInventoryLocalInstallTools()
        .filter((tool) => !installed.has(tool.id));
    }

    function macInstalledToolIds(item) {
      const installations = Array.isArray(item.installations) ? item.installations : [];
      return new Set(installations
        .filter((installed) => text(installed.device_id) === currentClientId())
        .map((installed) => text(installed.tool_id))
        .filter(Boolean));
    }

    function macPublishSourcePath(item, adoptMarketplace = false) {
      const installations = Array.isArray(item.installations) ? item.installations : [];
      const candidates = installations.filter(pair => pair.device_id === currentClientId()
        && (!pair.state || pair.state === "installed") && typeof pair.path === "string" && pair.path.trim());
      const local = candidates.filter(pair => !installationOwner(pair) && pair.plugin?.kind !== "managed"
        && installationPolicy(pair) === (adoptMarketplace ? "marketplace" : ""));
      const order = ["cc-switch", "codex", "cursor", "claude-code", "qoder", "doubao", "workbuddy", "deepseek-harness", "skillshub"];
      for (const toolId of order) {
        const found = local.find((installed) => text(installed.tool_id) === toolId);
        if (found) return text(found.path);
      }
      return local.length > 0 ? text(local[0].path) : "";
    }

    function unpublishedTriageKind(item) {
      const centralState = text((item.central || {}).state || "unpublished");
      if (centralState !== "unpublished" || localPublicationPolicy(item) || skillToolOwner(item) || skillPlugin(item)?.kind === "managed") return "";
      const scope = effectiveSkillScope(item);
      if (scope === "project") return "project";
      if (scope === "device-private") return "private";
      if (macPublishSourcePath(item)) return "publishable";
      return "waiting_path";
    }

    function skillTargetsTool(item, tool) {
      const targets = Array.isArray((item.central || {}).targets) ? (item.central || {}).targets : [];
      if (targets.length === 0) return true;
      const normalized = new Set(targets.map((target) => text(target).toLowerCase()).filter(Boolean));
      return tool.aliases.some((alias) => normalized.has(alias));
    }

    function skillInventoryLocalInstallTools() {
      return currentDeviceTools().filter((tool) => tool.localInstall);
    }

    function skillInventoryTools() {
      return [
        { id: "codex", label: "Codex", aliases: ["codex"], localInstall: true },
        { id: "claude-code", label: "Claude", aliases: ["claude-code", "claude"], localInstall: true },
        { id: "cursor", label: "Cursor", aliases: ["cursor"], localInstall: true },
        { id: "qoder", label: "Qoder", aliases: ["qoder"], localInstall: true },
        { id: "doubao", label: "豆包", aliases: ["doubao"], localInstall: true },
        { id: "workbuddy", label: "WorkBuddy", aliases: ["workbuddy"], localInstall: true },
        { id: "deepseek-harness", label: "DeepSeek Harness", aliases: ["deepseek-harness", "deepseek"], localInstall: true },
        { id: "cc-switch", label: "cc-switch", aliases: ["cc-switch"], localInstall: true },
        { id: "skillshub", label: "skillshub", aliases: ["skillshub"], localInstall: true },
        { id: "openclaw", label: "OpenClaw", aliases: ["openclaw"], localInstall: false },
      ];
    }

    function inventoryDeviceLabel(deviceId) {
      const clean = text(deviceId);
      if (clean === "oc-vps" || clean === "openclaw") return "OpenClaw";
      if (clean === "mac") return "Mac";
      if (clean === "windows") return "Windows";
      if (clean === "gateway") return "NAS";
      if (clean === "win") return "Windows";
      if (clean) return clean;
      return "未知设备";
    }

    function skillScopeLabel(scope) {
      if (scope === "project") return "private · 项目私有";
      if (scope === "personal") return "个人私有";
      if (scope === "device-private") return "设备私有";
      if (scope === "global") return "public · 全局公共";
      return "范围未标记";
    }

    function effectiveSkillScope(item) {
      const central = item && item.central ? item.central : {};
      const centralState = text(central.state || "");
      const centralScope = String(central.scope || "");
      if ((centralState === "published" || centralState === "deprecated") && centralScope) return centralScope;
      return text((item || {}).scope || "global");
    }

    function mergeInventoryScope(entry, incomingScope) {
      const central = entry && entry.central ? entry.central : {};
      const centralState = text(central.state || "");
      const centralScope = String(central.scope || "");
      if ((centralState === "published" || centralState === "deprecated") && centralScope) return centralScope;
      const existingScope = text((entry || {}).scope || "");
      const nextScope = text(incomingScope || "");
      if (existingScope === "personal" || nextScope === "personal") return "personal";
      if (existingScope === "project" || nextScope === "project") return "project";
      if (existingScope === "device-private" || nextScope === "device-private") return "device-private";
      return existingScope || nextScope || "global";
    }

    function centralLabel(state) {
      if (state === "published") return "已在共享库";
      if (state === "deprecated") return "已废弃";
      return "未在共享库";
    }

    function renderLocalWorkspace(workspace) {
      const live = localWorkspaceFromExecutor || {};
      const tools = Array.isArray(live.tools) ? live.tools : (Array.isArray(workspace.tools) ? workspace.tools : []);
      const total = live.total_skills ?? workspace.total_skills;
      const blocked = live.blocked ?? workspace.blocked;
      const deviceName = text(workspace.device_name || live.device_name || "Mac 本机");
      const source = localWorkspaceFromExecutor ? "本机实时扫描" : (workspace.reported ? `最近一次 ${deviceName} 上报` : "等待本机授权");
      renderCurrentClientBoundary(workspace, tools);
      $("local-workspace-pill").outerHTML = pill(source, localWorkspaceFromExecutor ? "green" : deviceKind(workspace.health)).replace("<span", "<span id=\"local-workspace-pill\"");
      $("local-workspace-summary").textContent = `${deviceName} 是当前页面唯一能直接操作的设备。日常操作请用页面顶部页签。`;
      $("local-workspace-total").textContent = text(total);
      $("local-workspace-blocked").textContent = text(blocked);
      $("local-workspace-source").textContent = localWorkspaceFromExecutor ? "实时" : (workspace.reported ? "上报" : "未授权");
      renderLocalToolSummary(tools);
      $("local-workspace-tools").innerHTML = tools.map((tool) => `
        <div class="workspace-tool">
          <div class="workspace-tool-row">
            <div class="workspace-tool-name">${escapeHtml(text(tool.name))}</div>
            <div class="workspace-tool-count">${escapeHtml(text(tool.skills))}</div>
            ${toolStatePill(tool)}
            ${localToolInventoryButton(tool)}
          </div>
        </div>
      `).join("");
      const remoteNote = workspace.remote_blocked_note && Number(workspace.remote_blocked || 0) > 0
        ? ` ${workspace.remote_blocked_note}`
        : "";
      $("local-workspace-boundary").textContent = (workspace.boundary || "这里不会跨设备改 OpenClaw 或 Windows；其他设备只看状态。") + remoteNote;
    }

    function renderCurrentClientBoundary(workspace, tools) {
      const live = localWorkspaceFromExecutor || {};
      const deviceName = text(live.device_name || (workspace || {}).device_name || "本机客户端");
      const detectedTools = (Array.isArray(tools) ? tools : [])
        .filter((tool) => tool && (tool.state === "detected" || tool.installed || Number(tool.skills || 0) > 0))
        .map((tool) => text(tool.name || tool.id || tool.tool_id))
        .filter((name) => name && name !== "-");
      const toolText = detectedTools.length > 0
        ? compactSkillList(detectedTools)
        : "Codex、Cursor、cc-switch 等";
      const title = $("skill-inventory-current-client-title");
      const detail = $("skill-inventory-current-client-detail");
      const toolDetail = $("skill-inventory-current-client-tools");
      if (title) title.textContent = `当前客户端：${deviceName}`;
      if (detail) detail.textContent = `${deviceName} 的安装、移除和扫描只通过当前设备的本机助手执行。`;
      if (toolDetail) toolDetail.textContent = `只安装到 ${deviceName} 的 ${toolText} 本机工具。`;
    }

    function localToolInventoryButton(tool) {
      const toolId = localWorkspaceToolInventoryId(tool);
      if (!toolId) return "";
      return `<button type="button" class="workspace-tool-manage" onclick="openLocalSkillInventory('${escapeHtml(toolId)}')">查看 skill</button>`;
    }

    function localWorkspaceToolInventoryId(tool) {
      const raw = text(tool.id || tool.tool_id || "").toLowerCase();
      const known = new Set(skillInventoryTools().map((item) => item.id));
      if (known.has(raw)) return raw;
      const name = text(tool.name || "").toLowerCase();
      if (name.includes("codex")) return "codex";
      if (name.includes("claude")) return "claude-code";
      if (name.includes("cursor")) return "cursor";
      if (name.includes("qoder")) return "qoder";
      if (name.includes("doubao") || name.includes("豆包")) return "doubao";
      if (name.includes("workbuddy")) return "workbuddy";
      if (name.includes("deepseek")) return "deepseek-harness";
      if (name.includes("cc-switch")) return "cc-switch";
      if (name.includes("skillshub")) return "skillshub";
      return "";
    }

    function renderLocalToolSummary(tools) {
      const items = Array.isArray(tools) ? tools : [];
      const detected = items.filter((tool) => tool.state === "detected" || tool.installed).length;
      const warnings = items.reduce((sum, tool) => sum + Number((tool.risk || {}).warning || 0), 0);
      const errors = items.reduce((sum, tool) => sum + Number((tool.risk || {}).error || 0), 0);
      $("local-workspace-tool-summary").innerHTML = [
        toolSummaryItem(detected, "已检测工具"),
        toolSummaryItem(warnings, "需整理提示"),
        toolSummaryItem(errors, "错误"),
      ].join("");
    }

    function toolSummaryItem(value, label) {
      return `
        <div class="workspace-tool-summary-item">
          <div class="workspace-tool-summary-value">${escapeHtml(text(value))}</div>
          <div class="workspace-tool-summary-label">${escapeHtml(label)}</div>
        </div>
      `;
    }

    function renderCentralRepository(repo) {
      $("central-repository-pill").outerHTML = pill("共享库", "green").replace("<span", "<span id=\"central-repository-pill\"");
      $("central-repository-summary").textContent = `共享库收录 ${text(repo.total_skills)} 个 skill。这里是只读明细，不能直接编辑。`;
      $("central-repository-kv").innerHTML = [
        row("当前版本", repo.snapshot_id),
        row("更新时间", repo.created_at),
        row("协议版本", repo.protocol_version),
        row("目标覆盖", repo.targeted_projection_total),
        row("已废弃", repo.deprecated_skills || 0),
      ].join("");
      $("central-repository-boundary").textContent = repo.boundary || "共享库只接受你确认后的保存。";
    }

    function renderDeviceMap(map) {
      const items = otherDeviceItems(map.items);
      $("device-map-summary").textContent = items.length > 0
        ? (map.boundary || "其他设备默认只读。")
        : "暂无其他设备上报；本机操作在左侧完成。";
      $("device-map").innerHTML = items.length > 0 ? items.map((device) => `
        <div class="device-map-item">
          <div class="card-head">
            <div>
              <div class="card-name">${escapeHtml(text(device.name))}</div>
              <div class="card-kind">${escapeHtml(text(device.capability))}</div>
            </div>
            ${pill(statusLabel(device.health || device.operation_scope), deviceKind(device.health))}
          </div>
          <div class="device-map-meta">
            <div>技能 ${escapeHtml(text(device.skills))} · 需确认 ${escapeHtml(text(device.blocked))}</div>
            <div>权限 ${escapeHtml(scopeLabel(device.operation_scope))} · ${freshnessPill(device.freshness)}</div>
          </div>
        </div>
      `).join("") : `<div class="empty">暂无其他设备状态。</div>`;
    }

    function otherDeviceItems(items) {
      return (Array.isArray(items) ? items : []).filter((device) => device && device.operation_scope !== "local");
    }

    async function refreshAfterLocalToolOperation() {
      await refreshLocalWorkspace({ quiet: true });
    }

    async function refreshLocalWorkspace(options) {
      const quiet = Boolean(options && options.quiet);
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/local-workspace`, { method: "GET", cache: "no-store" });
        const payload = await response.json();
        if (response.ok && payload.ok) {
          localWorkspaceFromExecutor = payload;
          if (payload.tool_registry && Array.isArray(payload.tool_registry.tools)) localToolRegistry = payload.tool_registry;
          renderToolSetup();
          executorAvailable = true;
          executorAllowPublish = Boolean(payload.allow_publish);
          executorAllowLocalWrites = Boolean(payload.allow_local_writes);
          executorDeviceId = text(payload.device_id || executorDeviceId || "local");
          executorDeviceName = text(payload.device_name || executorDeviceName || "本机客户端");
          renderLocalWorkspace(window.lastDashboard ? window.lastDashboard.local_workspace || {} : {});
          renderSkillInventory(window.lastDashboard ? window.lastDashboard.skill_inventory || {} : {});
          if (window.lastDashboard) renderSimpleWorkbench(window.lastDashboard, { health: window.lastDashboard.health || "unknown" });
          if (!quiet) {
            setExecutorStatus("online", payload.allow_publish ? `${currentClientHelperName()}在线：本机扫描可用，保存已开启。` : `${currentClientHelperName()}在线：本机扫描和检查可用，保存未开启。`, "green");
          }
          setExecutorButtons(true);
        } else {
          throw new Error(payload.error || "local workspace scan failed");
        }
      } catch (err) {
        localWorkspaceFromExecutor = null;
        setExecutorOffline();
      }
    }

    async function analyzeLocalSkill() {
      if (!executorAvailable) return;
      const path = $("local-skill-path").value.trim();
      if (!path) {
        renderLocalSkillError("请先填写 skill 目录或 SKILL.md 路径。");
        return;
      }
      lastLocalSkillAnalysis = null;
      setLocalSkillDetail([]);
      setLocalSkillStatus("analyzing", "正在分析本地 skill。", "yellow");
      setExecutorButtons(false);
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/local-skill/analyze`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path }),
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(payload.error || "analyze failed");
        if (payload.publication_policy === "personal" || payload.publication_policy === "marketplace") {
          lastLocalSkillAnalysis = payload;
          renderLocalSkillAnalysis(payload);
          const personal = payload.publication_policy === "personal";
          setLocalSkillStatus(payload.publication_policy, personal ? "个人私有" : "市场安装", "green");
          setLocalSkillResult(payload.skill_id, personal ? "仅在本机使用，不上传到共享仓库。" : "如需共享，请在当前设备的「市场安装」列表选择「纳入仓库」。");
          return;
        }
        if (payload.managed_by) {
          setLocalSkillStatus("tool", "工具托管", "yellow");
          setLocalSkillResult(payload.skill_id, "请通过 " + payload.managed_by + " 安装或更新。");
          return;
        }
        if (payload.plugin?.kind === "managed") {
          setLocalSkillStatus("plugin", "插件托管", "yellow");
          setLocalSkillResult(payload.skill_id, "请通过所属插件 " + payload.plugin.id + " 安装或更新。");
          return;
        }
        lastLocalSkillAnalysis = payload;
        setLocalSkillStatus("ready", payload.operator_action || "分析完成。下一步可以安装到本机工具。", payload.risk && payload.risk.level === "ok" ? "green" : "yellow");
        renderLocalSkillAnalysis(payload);
        renderLocalSkillPublishHint();
      } catch (err) {
        renderLocalSkillError(String(err));
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function installLocalSkill() {
      if (!executorAvailable || !lastLocalSkillAnalysis) return;
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp(`${currentClientName()} 的工具目录`);
        return;
      }
      const writes = Number((lastLocalSkillAnalysis.summary || {}).will_write || 0);
      if (writes <= 0) return;
      const typed = window.prompt(`将安装 ${lastLocalSkillAnalysis.skill_id} 到 ${writes} 个本机工具。请输入 INSTALL 确认：`);
      if (typed !== "INSTALL") {
        setLocalSkillDetail([]);
        setLocalSkillStatus("cancelled", "已取消安装，没有写入本机工具目录。", "yellow");
        return;
      }
      setLocalSkillDetail([]);
      setLocalSkillStatus("installing", "正在安装到本机工具目录。", "yellow");
      setExecutorButtons(false);
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/local-skill/install`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: lastLocalSkillAnalysis.source_path, confirm: "INSTALL" }),
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(payload.error || "install failed");
        setLocalSkillStatus("installed", "安装完成；已写入本机工具目录并保留备份。下一步可选择保存到共享库。", "green");
        renderLocalSkillInstall(payload);
        renderLocalSkillPublishHint();
        await refreshLocalWorkspace();
      } catch (err) {
        renderLocalSkillError(String(err));
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    async function publishLocalSkill(realPublish) {
      if (lastLocalSkillAnalysis?.publication_policy) return;
      if (!executorAvailable || !lastLocalSkillAnalysis) return;
      if (realPublish && !executorAllowPublish) {
        showLocalSkillPublishGateHelp();
        return;
      }
      if (realPublish) {
        const typed = window.prompt(`将 ${lastLocalSkillAnalysis.skill_id} 保存到共享库。开启本机写入时，首次发布全局 Skill 将自动建立本机正本和工具软链。请输入 PUBLISH 确认：`);
        if (typed !== "PUBLISH") {
          setLocalSkillDetail([]);
          setLocalSkillStatus("cancelled", "已取消保存，没有写入共享库。", "yellow");
          return;
        }
      }
      setLocalSkillDetail([]);
      setLocalSkillStatus(realPublish ? "publishing" : "checking", realPublish ? "正在保存到共享库。" : "正在检查共享。", "yellow");
      setExecutorButtons(false);
      try {
        const endpoint = realPublish ? "/api/local-skill/publish" : "/api/local-skill/publish-dry-run";
        const response = await fetch(`${EXECUTOR_URL}${endpoint}`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: lastLocalSkillAnalysis.source_path, confirm: realPublish ? "PUBLISH" : undefined }),
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(payload.error || "publish failed");
        if (payload.distribution?.ok === false) {
          setLocalSkillStatus("published", "共享库已更新，本机分发未完成。", "yellow");
          setLocalSkillResult(payload.skill_id, payload.distribution.error || "已保留有差异的副本 " + (payload.distribution.conflicts || []).join("、"));
          return;
        }
        setLocalSkillStatus(realPublish ? "published" : "publish ok", realPublish ? "共享库已更新。" : "检查通过，可以保存到共享库。", "green");
        setLocalSkillResult(
          `${payload.skill_id}：${realPublish ? "已保存到共享库。" : (payload.safe_to_push ? "检查通过，可以保存。" : "需要复核后再保存。")}`,
          realPublish
            ? (payload.distribution?.ok ? "本机正本和适用工具软链已就绪。" : "请在 Skill 清单查看各工具安装状态。")
            : (payload.safe_to_push
              ? "下一步：点“保存到共享库”，输入 PUBLISH 后写入共享库。"
              : "下一步：打开“查看保存明细”，确认风险后再决定是否保存。"),
        );
        setLocalSkillDetail([
          ["检查结果", payload.safe_to_push ? "可以保存" : "需要复核"],
          ["文件", text(payload.uploaded_files)],
          ["共享库版本", text(payload.snapshot_id)],
          ["执行模式", modeLabel(payload.mode)],
        ]);
      } catch (err) {
        renderLocalSkillError(String(err));
      } finally {
        setExecutorButtons(executorAvailable);
      }
    }

    function renderLocalSkillAnalysis(payload) {
      const summary = payload.summary || {};
      const writes = Number(summary.will_write || 0);
      const scopeText = payload.scope === "project" ? "项目级" : "公用";
      setLocalSkillResult(
        `${payload.skill_id}：识别为${scopeText} skill，可安装到 ${writes} 个本机工具。`,
        writes > 0
          ? "下一步：点“安装到本机工具”；要共享给其他设备，再点“检查共享”。"
          : "下一步：查看下方工具原因；当前没有可写入的本机工具。",
      );
      setLocalSkillDetail([]);
      renderLocalSkillTools(payload.tools || []);
    }

    function renderLocalSkillInstall(payload) {
      const summary = payload.summary || {};
      setLocalSkillResult(
        `${payload.skill_id} 已安装到本机工具，写入 ${text(summary.will_write)} 处；已保留安装记录和备份。`,
        "下一步：需要跨设备复用时，先点“检查共享”；只在本机使用则到这里就完成。",
      );
      setLocalSkillDetail([]);
      renderLocalSkillTools(payload.items || []);
    }

    function renderLocalSkillPublishHint() {
      if (!lastLocalSkillAnalysis) return;
      if (!executorAllowPublish) {
        const writes = Number((lastLocalSkillAnalysis.summary || {}).will_write || 0);
        setLocalSkillNext(
          writes > 0
            ? "下一步：先点“安装到本机工具”；要共享给其他设备，先点“检查共享”，真实保存需开启保存权限。"
            : "下一步：可以先点“检查共享”；真实保存需开启保存权限。",
        );
      }
    }

    function renderLocalSkillTools(items) {
      $("local-skill-tools").innerHTML = (Array.isArray(items) ? items : []).map((item) => `
        <div class="local-skill-tool">
          <strong>${escapeHtml(text(item.tool_name || item.tool_id))}</strong>
          <span>${escapeHtml(text(item.action))}${item.reason ? " · " + escapeHtml(text(item.reason)) : ""}</span>
        </div>
      `).join("");
    }

    function renderLocalSkillError(message) {
      lastLocalSkillAnalysis = null;
      setLocalSkillResult(message, "");
      $("local-skill-tools").innerHTML = "";
      setLocalSkillDetail([]);
      setLocalSkillStatus("error", message, "red");
      setExecutorButtons(executorAvailable);
    }

    function setLocalSkillStatus(label, detail, kind) {
      $("local-skill-pill").outerHTML = pill(statusPillLabel(label), kind).replace("<span", "<span id=\"local-skill-pill\"");
      setLocalSkillResult(detail, "");
      updateLocalSkillGuide(label);
    }

    function setLocalSkillResult(message, nextStep) {
      $("local-skill-result").textContent = message;
      setLocalSkillNext(nextStep);
    }

    function setLocalSkillNext(nextStep) {
      const next = $("local-skill-next");
      if (!next) return;
      const clean = text(nextStep);
      next.hidden = !clean;
      next.textContent = clean;
    }

    function setLocalSkillDetail(rows) {
      const detail = $("local-skill-detail");
      const body = $("local-skill-detail-body");
      if (!detail || !body) return;
      const cleanRows = Array.isArray(rows) ? rows.filter(([label, value]) => text(label) && text(value)) : [];
      detail.hidden = cleanRows.length === 0;
      body.innerHTML = cleanRows.map(([label, value]) => `<div><strong>${escapeHtml(text(label))}：</strong>${escapeHtml(text(value))}</div>`).join("");
    }

    function updateLocalSkillGuide(label) {
      const states = { pick: "", install: "", publish: "" };
      if (["ready", "installing", "installed", "publish ok", "publishing", "published"].includes(label)) {
        states.pick = "done";
      } else {
        states.pick = "active";
      }
      if (["ready", "installing"].includes(label)) states.install = "active";
      if (["installed", "publish ok", "publishing", "published"].includes(label)) states.install = "done";
      if (["installed", "publish ok", "publishing"].includes(label)) states.publish = "active";
      if (label === "published") states.publish = "done";
      [
        ["local-skill-step-pick", states.pick],
        ["local-skill-step-install", states.install],
        ["local-skill-step-publish", states.publish],
      ].forEach(([id, state]) => {
        const element = $(id);
        if (!element) return;
        element.classList.remove("active", "done");
        if (state) element.classList.add(state);
      });
    }

    function briefLine(label, value) {
      return `
        <div class="brief-line">
          <div class="brief-label">${escapeHtml(label)}</div>
          <div class="brief-value mono">${escapeHtml(value)}</div>
        </div>
      `;
    }

    function renderDevices(devices) {
      $("devices").innerHTML = devices.map((device) => `
        <article class="device-card">
          <div class="card-head">
            <div>
              <div class="card-name">${escapeHtml(device.name)}</div>
              <div class="card-kind">${escapeHtml(device.kind)}</div>
            </div>
            ${pill(healthLabel(device.health), deviceKind(device.health))}
          </div>
          <div class="card-note">${escapeHtml(device.note)}</div>
          <div class="card-stats">
            <div class="mini-stat"><div class="mini-label">技能数</div><div class="mini-value">${escapeHtml(text(device.skills))}</div></div>
            <div class="mini-stat"><div class="mini-label">需确认</div><div class="mini-value">${escapeHtml(text(device.blocked))}</div></div>
            <div class="mini-stat"><div class="mini-label">策略</div><div class="mini-value">${escapeHtml(scopeLabel(device.policy))}</div></div>
            <div class="mini-stat"><div class="mini-label">本机例外</div><div class="mini-value">${escapeHtml(pretty(device.local_policy || []))}</div></div>
            <div class="mini-stat"><div class="mini-label">更新于</div><div class="mini-value subtle">${escapeHtml(formatDateTime(device.last_seen_at))}</div></div>
            <div class="mini-stat"><div class="mini-label">新鲜度</div><div class="mini-value">${freshnessPill(device.freshness)}</div></div>
          </div>
        </article>
      `).join("");
    }

    function renderPlannedDevices(devices) {
      $("planned-devices-title").hidden = devices.length === 0;
      $("planned-devices").hidden = devices.length === 0;
      $("planned-devices").innerHTML = devices.map((device) => `
        <article class="device-card planned-card">
          <div class="card-head">
            <div>
              <div class="card-name">${escapeHtml(device.name)}</div>
              <div class="card-kind">${escapeHtml(device.kind)}</div>
            </div>
            ${pill(scopeLabel(device.policy || device.health), "")}
          </div>
          <div class="card-note">${escapeHtml(device.note)}</div>
        </article>
      `).join("");
    }

    function freshnessPill(freshness) {
      const state = freshness && freshness.state ? freshness.state : "unknown";
      const label = freshness && freshness.label ? freshness.label : "未知";
      return `<span class="freshness ${freshnessClass(state)}">${escapeHtml(label)}</span>`;
    }

    function freshnessClass(state) {
      if (state === "fresh" || state === "aging" || state === "stale") return state;
      return "";
    }

    function formatDateTime(value) {
      if (!value) return "-";
      const date = new Date(value);
      if (Number.isNaN(date.getTime())) return text(value);
      return date.toLocaleString();
    }

    function renderTools(tools) {
      $("tools").innerHTML = tools.map((tool) => `
        <article class="tool-card">
          <div class="card-head">
            <div>
              <div class="card-name">${escapeHtml(tool.name)}</div>
              <div class="card-kind">${escapeHtml(tool.role)}</div>
            </div>
            ${toolStatePill(tool)}
          </div>
          <div class="card-note mono">${escapeHtml(tool.path)}</div>
          <div class="card-stats">
            <div class="mini-stat"><div class="mini-label">技能数</div><div class="mini-value">${escapeHtml(text(tool.skills))}</div></div>
            <div class="mini-stat"><div class="mini-label">风险</div><div class="mini-value">${escapeHtml(pretty(tool.risk))}</div></div>
            <div class="mini-stat"><div class="mini-label">目标数</div><div class="mini-value">${escapeHtml(text((tool.projection || {}).canonical_targeted))}</div></div>
            <div class="mini-stat"><div class="mini-label">缺失/漂移</div><div class="mini-value">${escapeHtml(projectionGap(tool.projection))}</div></div>
          </div>
        </article>
      `).join("");
    }

    function renderDeviceTools(groups) {
      $("device-tools").innerHTML = groups.map((group) => `
        <article class="device-tool-group">
          <div class="device-tool-head">
            <div>
              <div class="card-name">${escapeHtml(text(group.device_name))}</div>
              <div class="card-kind">${escapeHtml(text(group.note))}</div>
            </div>
            <div>${freshnessPill(group.freshness)}</div>
          </div>
          <div class="device-tool-grid">
            ${(Array.isArray(group.tools) ? group.tools : []).map((tool) => `
              <article class="tool-card">
                <div class="card-head">
                  <div>
                    <div class="card-name">${escapeHtml(text(tool.name))}</div>
                    <div class="card-kind">${escapeHtml(text(tool.role))}</div>
                  </div>
                  ${toolStatePill(tool)}
                </div>
                <div class="card-note mono">${escapeHtml(text(tool.path || (Array.isArray(tool.roots) ? tool.roots.join(", ") : "")))}</div>
                <div class="card-stats">
                  <div class="mini-stat"><div class="mini-label">技能数</div><div class="mini-value">${escapeHtml(text(tool.skills))}</div></div>
                  ${toolPluginInventory(tool) ? `<div class="mini-stat"><div class="mini-label">插件</div><div class="mini-value">${escapeHtml(text(toolPluginInventory(tool).count))}</div></div>` : `<div class="mini-stat"><div class="mini-label">风险</div><div class="mini-value">${escapeHtml(pretty(tool.risk))}</div></div>`}
                  <div class="mini-stat"><div class="mini-label">实测时间</div><div class="mini-value subtle">${escapeHtml(formatDateTime(tool.measured_at))}</div></div>
                  <div class="mini-stat"><div class="mini-label">说明</div><div class="mini-value subtle">${escapeHtml(text(tool.note))}</div></div>
                </div>
                ${toolPluginInventory(tool) ? `<div class="card-note">${escapeHtml(toolPluginDescription(tool))}</div>` : ""}
              </article>
            `).join("")}
          </div>
        </article>
      `).join("");
    }

    function toolPluginInventory(tool) {
      const plugins = tool && tool.plugins;
      return plugins && typeof plugins === "object" ? plugins : null;
    }

    function toolPluginDescription(tool) {
      const plugins = toolPluginInventory(tool) || {};
      const items = Array.isArray(plugins.items) ? plugins.items : [];
      const names = items.map((item) => text(item && item.name)).filter(Boolean);
      const count = text(plugins.count);
      const detail = names.length ? `：${names.join("、")}` : "";
      const note = text(plugins.note);
      return `${count} 个 Harness 插件${detail}${note ? `（${note}）` : ""}`;
    }

    function toolStatePill(tool) {
      if (tool.state === "observer") return pill("已上报", "green");
      if (tool.state === "error") return pill("异常", "red");
      if (tool.state === "detected" || tool.installed === true) return pill("已发现", "green");
      if (tool.state === "unsupported") return pill("暂不支持", "");
      if (tool.installed === false) return pill("未发现", "");
      return pill(statusLabel(tool.state || "unknown"), "");
    }

    function renderHubImport(hubImport) {
      const summary = hubImport.summary || {};
      const actionPlan = hubImport.action_plan || {};
      const actionSummary = actionPlan.summary || {};
      $("hub-import-summary").innerHTML = [
        row("Hub 已有", hubImport.hub_total),
        row("外部候选", hubImport.source_total),
        row("可导入", summary.importable || 0),
        row("可更新", summary.update_available || 0),
        row("无需导入", summary.already_in_hub || 0),
      ].join("");
      $("hub-import-plan").innerHTML = [
        planCell("模式", modeLabel(actionPlan.mode || "dry_run")),
        planCell("预演导入", actionSummary.preview_import || 0),
        planCell("更新审查", actionSummary.review_update || 0),
        planCell("选择来源", actionSummary.review_duplicate_import || 0),
        planCell("跳过", actionSummary.skip_existing || 0),
      ].join("");
      const items = hubImportPreviewItems(Array.isArray(hubImport.items) ? hubImport.items : []);
      $("hub-import-empty").hidden = items.length > 0;
      $("hub-import-table").hidden = items.length === 0;
      $("hub-import-body").innerHTML = items.map((item) => `
        <tr>
          <td class="mono">${escapeHtml(text(item.skill_id))}</td>
          <td>${pill(item.status_label || item.status, hubStatusKind(item.status))}<div class="mini-label">${escapeHtml(text(item.reason_label))}</div></td>
          <td>${escapeHtml(text(item.operator_action))}<div class="mini-label">${escapeHtml(text(item.status_description))}</div></td>
          <td class="mono">${escapeHtml(text(item.source))}<div class="mini-label">${escapeHtml(duplicateSourceText(item))}</div></td>
        </tr>
      `).join("");
    }

    async function generateHubImportPreview() {
      const button = $("hub-import-preview-button");
      button.disabled = true;
      $("hub-import-preview-status").textContent = "生成预览包中...";
      $("hub-import-preview-result").innerHTML = "";
      $("hub-import-apply-table").hidden = true;
      $("hub-import-apply-body").innerHTML = "";
      try {
        const response = await fetch("/api/hub-import-preview", { method: "POST", cache: "no-store" });
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(payload.error || `HTTP ${response.status}`);
        renderHubImportPreview(payload);
      } catch (error) {
        $("hub-import-preview-status").textContent = `生成失败：${error.message}`;
      } finally {
        button.disabled = false;
      }
    }

    function renderHubImportPreview(payload) {
      const preview = payload.preview || {};
      const applyPlan = payload.apply_plan || {};
      $("hub-import-preview-status").textContent = "预览包已生成，当前只做检查，不执行写入。";
      $("hub-import-preview-result").innerHTML = [
        row("preview_json", preview.preview_json),
        row("preview_md", preview.preview_md),
        row("dry_run_allowed", applyPlan.allowed),
        row("dry_run_blocked", applyPlan.blocked),
        row("dry_run_total", applyPlan.total),
      ].join("");
      const items = Array.isArray(applyPlan.items) ? applyPlan.items.slice(0, 12) : [];
      $("hub-import-apply-table").hidden = items.length === 0;
      $("hub-import-apply-body").innerHTML = items.map((item) => `
        <tr>
          <td class="mono">${escapeHtml(text(item.skill_id))}</td>
          <td>${pill(item.allowed ? "allow" : "block", item.allowed ? "green" : "yellow")}<div class="mini-label">${escapeHtml(text(item.action))}</div></td>
          <td>${escapeHtml(text(item.reason))}</td>
        </tr>
      `).join("");
    }

    function planCell(label, value) {
      return `<div class="plan-cell"><div class="mini-label">${escapeHtml(label)}</div><div class="mini-value mono">${escapeHtml(text(value))}</div></div>`;
    }

    function hubImportPreviewItems(items) {
      const order = ["importable", "update_available", "already_in_hub"];
      const selected = [];
      for (const status of order) {
        selected.push(...items.filter((item) => item.status === status).slice(0, 8));
      }
      return selected;
    }

    function hubStatusKind(status) {
      if (status === "importable") return "green";
      if (status === "update_available") return "yellow";
      if (status === "already_in_hub") return "";
      return "";
    }

    function duplicateSourceText(item) {
      const duplicateSources = Array.isArray(item.duplicate_sources) ? item.duplicate_sources : [];
      if (!duplicateSources.length) return text(item.path);
      return `${text(item.path)}; 同名来源 ${duplicateSources.length} 个`;
    }

    async function loadLegacySkillshubMigration() {
      const button = $("legacy-skillshub-check-button");
      if (!executorAvailable) {
        setExecutorStatus("offline", `${currentClientHelperName()}未连接，无法检查旧目录。`, "yellow");
        return;
      }
      button.disabled = true;
      $("legacy-skillshub-status").textContent = "正在只读检查旧目录依赖和中央仓库版本...";
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/legacy-skillshub-migration`, { method: "GET", cache: "no-store" });
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(payload.error || "legacy migration check failed");
        legacySkillshubMigrationPreview = payload;
        selectedLegacySkillshubMigrationIds.clear();
        renderLegacySkillshubMigration(payload);
      } catch (error) {
        $("legacy-skillshub-status").textContent = `检查失败：${error.message}`;
      } finally {
        button.disabled = false;
      }
    }

    function renderLegacySkillshubMigration(payload) {
      const summary = payload.summary || {};
      const livePreview = payload.mode === "dry_run" && payload.record_type === "skill-sync-legacy-skillshub-migration-preview";
      const linkedSkills = Number(summary.linked_skills || 0);
      const linkedEntries = Number(summary.linked_entries || 0);
      $("legacy-skillshub-summary").innerHTML = [
        row("旧目录 skill", summary.legacy_skills || 0),
        row("仍依赖旧目录", `${linkedSkills} 个 skill / ${linkedEntries} 条链接`),
        row("中央缺失", summary.central_missing || 0),
        row("内容不同", summary.central_changed || 0),
        row("可立即解除", summary.detachable_links || 0),
      ].join("");
      const measuredAt = payload.measured_at ? `更新于 ${new Date(payload.measured_at).toLocaleString()}` : "";
      $("legacy-skillshub-status").textContent = payload.operator_action || payload.note || (payload.available === false ? "Mac Agent 尚未上报旧目录依赖报告。" : `检查完成。${measuredAt ? ` ${measuredAt}` : ""}`);
      const items = (Array.isArray(payload.items) ? payload.items : []).filter((item) => {
        const links = Array.isArray(item.links) ? item.links : (Array.isArray(item.tools) ? item.tools : []);
        return links.length > 0;
      });
      $("legacy-skillshub-empty").hidden = items.length > 0;
      $("legacy-skillshub-table").hidden = items.length === 0;
      $("legacy-skillshub-body").innerHTML = items.map((item) => {
        const detachedLinkCount = Number(item.detachable_link_count || (Array.isArray(item.detachable_links) ? item.detachable_links.length : 0));
        const detachable = livePreview && detachedLinkCount > 0;
        const rawLinks = Array.isArray(item.links) ? item.links : (Array.isArray(item.tools) ? item.tools : []);
        const links = rawLinks.map((link) => typeof link === "string" ? link : link.tool_id).filter(Boolean).join("、") || "-";
        const state = legacyCentralStateLabel(item.central_state);
        const action = detachable
          ? `<label><input type="checkbox" data-legacy-skill-id="${escapeHtml(text(item.skill_id))}" onchange="toggleLegacySkillshubMigration(this)"> 选择迁移</label>`
          : `<button type="button" onclick="openLegacySkillshubItem('${escapeHtml(text(item.skill_id))}', '${escapeHtml(text(item.central_state))}')">${escapeHtml(legacyActionLabel(item.central_state))}</button>`;
        return `
          <tr>
            <td class="mono">${escapeHtml(text(item.skill_id))}<div class="mini-label">${escapeHtml(text(item.name))}</div></td>
            <td>${pill(state, legacyCentralStateKind(item.central_state))}<div class="mini-label">${escapeHtml(text(item.central_reason))}</div></td>
            <td>${escapeHtml(links)}<div class="mini-label">${detachable ? `可迁移 ${detachedLinkCount} 个` : escapeHtml(text(item.action_detail))}</div></td>
            <td>${action}</td>
          </tr>
        `;
      }).join("");
      $("legacy-skillshub-actions").hidden = !livePreview || !items.some((item) => Number(item.detachable_link_count || (Array.isArray(item.detachable_links) ? item.detachable_links.length : 0)) > 0);
      updateLegacySkillshubMigrationButton();
    }

    function legacyCentralStateLabel(state) {
      if (state === "match") return "已验证一致";
      if (state === "missing") return "未在中央库";
      if (state === "changed") return "版本不同";
      return "未知";
    }

    function legacyCentralStateKind(state) {
      if (state === "match") return "green";
      if (state === "missing" || state === "changed") return "yellow";
      return "";
    }

    function legacyActionLabel(state) {
      if (state === "missing") return "去保存到中央库";
      if (state === "changed") return "查看 Skill 清单";
      return "查看 Skill 清单";
    }

    function toggleLegacySkillshubMigration(input) {
      const skillId = input.dataset.legacySkillId || "";
      if (!skillId) return;
      if (input.checked) selectedLegacySkillshubMigrationIds.add(skillId);
      else selectedLegacySkillshubMigrationIds.delete(skillId);
      updateLegacySkillshubMigrationButton();
    }

    function updateLegacySkillshubMigrationButton() {
      const button = $("legacy-skillshub-migrate-button");
      if (!button) return;
      const count = selectedLegacySkillshubMigrationIds.size;
      button.textContent = count > 0 ? `迁移已选 (${count})` : "迁移已选";
      button.disabled = count === 0 || !executorAvailable || !executorAllowLocalWrites;
      button.title = !executorAllowLocalWrites ? "需要本机写入权限" : "只替换选中的已验证软链接";
    }

    function openLegacySkillshubItem(skillId, state) {
      selectDashboardTab("inventory");
      const search = $("skill-inventory-search");
      const central = $("skill-inventory-central-filter");
      if (search) search.value = skillId;
      if (central) central.value = state === "missing" ? "unpublished" : "all";
      renderSkillInventoryFiltered();
      const panel = $("skill-inventory-list-panel");
      if (panel) {
        panel.open = true;
        panel.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }

    async function migrateSelectedLegacySkillshubLinks() {
      const skillIds = [...selectedLegacySkillshubMigrationIds];
      if (skillIds.length === 0) return;
      if (!executorAllowLocalWrites) {
        showLocalWriteGateHelp("旧 Skillshub 软链接");
        return;
      }
      const typed = window.prompt(`将把 ${skillIds.length} 个已验证 skill 从旧目录软链接替换为中央仓库副本。旧目录保留，并可按记录回滚。请输入 MIGRATE 确认：`);
      if (typed !== "MIGRATE") return;
      $("legacy-skillshub-status").textContent = "正在迁移选中的工具软链接...";
      updateLegacySkillshubMigrationButton();
      try {
        const response = await fetch(`${EXECUTOR_URL}/api/legacy-skillshub-migration`, {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skill_ids: skillIds, confirm: "MIGRATE" }),
        });
        const payload = await response.json();
        showExecutorOutput(formatExecutorResult(payload));
        if (!response.ok || !payload.ok) throw new Error(executorErrorDetail(payload));
        $("legacy-skillshub-status").textContent = `迁移完成：已替换 ${text(payload.migrated_links)} 个软链接；旧目录仍保留。`;
        await refreshLocalWorkspace({ quiet: true });
        await loadLegacySkillshubMigration();
      } catch (error) {
        $("legacy-skillshub-status").textContent = `迁移失败：${error.message}`;
      } finally {
        updateLegacySkillshubMigrationButton();
      }
    }

    function projectionGap(projection) {
      if (!projection) return "-";
      return `${text(projection.missing)} / ${text(projection.drift)}`;
    }

    function shortHash(value) {
      if (!value) return "-";
      const raw = String(value);
      if (raw.length <= 12) return escapeHtml(raw);
      return `<span title="${escapeHtml(raw)}">${escapeHtml(raw.slice(0, 12))}</span>`;
    }

    function renderOperatorDevices(devices) {
      const rows = [
        ["Mac", devices.mac],
        ["OpenClaw", devices.openclaw],
      ];
      $("operator-devices").innerHTML = rows.map(([name, value]) => `
        <div class="device-line">
          <div class="key">${escapeHtml(name)}</div>
          <div class="value mono">${escapeHtml(text(value))}</div>
        </div>
      `).join("");
    }

    let summaryRefreshInFlight = false;

    async function refreshDashboardInterval() {
      if (pendingSkillPublications.size) {
        reconcileSkillPublications(null, null);
        if (checkingPendingPublications || activeSkillPublishId) return;
        checkingPendingPublications = true;
        try { await refresh(true); } finally { checkingPendingPublications = false; }
        return;
      }
      if (currentDashboardTab === "skill-list") {
        refreshLocalWorkspace({ quiet: true });
      } else if (!summaryRefreshInFlight) {
        refresh(false);
      }
    }

    async function refresh(force) {
      const request = ++latestSummaryRequest;
      summaryRefreshInFlight = true;
      try {
        const endpoint = force ? `/api/summary?refresh=1&_=${Date.now()}` : `/api/summary?_=${Date.now()}`;
        const response = await fetch(endpoint, { cache: "no-store" });
        const status = await response.json();
        if (request !== latestSummaryRequest) return;
        if (!response.ok) throw new Error(status.error || `HTTP ${response.status}`);
        const inventory = (status.dashboard || {}).skill_inventory;
        if (status.error && (!inventory || !Array.isArray(inventory.items))) throw new Error(status.error);
        const cache = status.summary_cache || (status.dashboard || {}).summary_cache || {};
        if (!status.error && cache.state !== "stale") {
          reconcileSkillPublications(inventory, (status.remote_snapshot || {}).snapshot_id);
        }
        render(status);
        if (!force && cache.state === "stale") {
          $("updated").textContent = "显示最近上报 · 正在后台更新";
        }
      } catch (error) {
        if (request !== latestSummaryRequest) return;
        reconcileSkillPublications(null, null);
        $("error").textContent = "暂时无法读取最新 Skill 状态，已保留现有结果。请稍后刷新。";
        $("error").title = error.message;
        $("error").style.display = "block";
        $("updated").textContent = "暂未更新";
      } finally {
        if (request === latestSummaryRequest) summaryRefreshInFlight = false;
      }
    }

    $("refresh").addEventListener("click", () => refresh(true));
    $("hub-import-preview-button").addEventListener("click", generateHubImportPreview);
    $("legacy-skillshub-check-button").addEventListener("click", loadLegacySkillshubMigration);
    ["skill-inventory-search", "skill-inventory-sort", "skill-inventory-ownership-filter", "skill-inventory-project-filter", "skill-inventory-location-filter", "skill-inventory-central-filter", "skill-inventory-scope-filter", "skill-inventory-tool-filter", "skill-inventory-device-filter", "skill-inventory-sync-filter"].forEach((id) => {
      const element = $(id);
      if (element) element.addEventListener(id === "skill-inventory-search" ? "input" : "change", () => {
        renderSkillInventoryFiltered();
      });
    });
    $("skill-inventory-reset").addEventListener("click", resetSkillInventoryFilters);
    document.addEventListener("toggle", (event) => {
      const target = event.target;
      if (!target || target.tagName !== "DETAILS") return;
      if (target.classList.contains("skill-group")) {
        rememberSkillModuleExpansion(target);
      }
    }, true);
    window.addEventListener("resize", rerenderReviewQueueIfViewportModeChanged);
    selectDashboardTab("skill-list");
    let lastProjectVisibility = null;
    let activeProjectReport = null;
    let showAllProjectGlobals = false;
    let activeProjectToolFilter = "all";

    const PV_TOOL_LABELS = {
      "claude-code": "Claude",
      "codex": "Codex",
      "cursor": "Cursor",
      "qoder": "Qoder",
    };

    function pvToolLabel(id) {
      return PV_TOOL_LABELS[id] || id;
    }

    function pvOriginMeta(origin) {
      const map = {
        "sidecar-canonical": ["云端正本", "published"],
        "sidecar-local-only": ["本机 local-only", "personal"],
        "repo-tracked": ["仓内 Git 跟踪", "confirming"],
        "repo-untracked": ["仓内未跟踪", "unpublished"],
        "dir-local": ["目录本地", "changed"],
        "tool-local": ["工具本地", "tool"],
        "foreign-link": ["外部软链", "retired"],
      };
      return map[origin] || [origin || "未知", ""];
    }

    function pvRenderToolCoverage(toolStatus, tools, locations) {
      const locNote = Array.isArray(locations) && locations.length ? `\n${locations.join("\n")}` : "";
      let mounted = 0;
      const icons = tools.map((t) => {
        const st = toolStatus && toolStatus[t];
        const ok = st === "mounted";
        const broken = st === "broken";
        if (ok) mounted += 1;
        const stateText = ok ? "已挂载" : (broken ? "软链失效或缺少 SKILL.md" : "未挂载");
        const cls = `skill-tool-presence tool-icon-button ${ok ? "installed" : (broken ? "pv-tool-broken" : "unreported")}`;
        const mark = ok ? "✓" : (broken ? "!" : "−");
        const tip = `${pvToolLabel(t)} · ${stateText}${locNote}`;
        return `<span class="${cls}" title="${escapeHtml(tip)}" role="img" aria-label="${escapeHtml(tip)}">${toolIconSvg(t)}<span class="tool-icon-state" aria-hidden="true">${mark}</span></span>`;
      }).join("");
      return `<div class="skill-tool-coverage"><div class="skill-tool-coverage-group"><small>工具挂载 <b>${mounted}/${tools.length}</b></small><div class="tool-icon-grid">${icons}</div></div></div>`;
    }

    function renderProjectVisibilityRows(items, tools, layer, emptyText) {
      const q = ($("project-vis-search") ? $("project-vis-search").value : "").trim().toLowerCase();
      const filtered = items.filter((it) => {
        if (activeProjectToolFilter !== "all") {
          const st = it.tool_status && it.tool_status[activeProjectToolFilter];
          if (st !== "mounted") return false;
        }
        if (!q) return true;
        return String(it.name || "").toLowerCase().includes(q)
          || String(it.description || "").toLowerCase().includes(q)
          || String(it.origin || "").toLowerCase().includes(q);
      });
      if (!filtered.length) {
        return `<div class="pv-empty-note">${escapeHtml(emptyText)}</div>`;
      }
      return filtered.map((it) => {
        const name = String(it.name || "");
        const initial = (name.replace(/[^A-Za-z0-9一-龥]/g, "")[0] || "S").toUpperCase();
        const [originLabel, originState] = pvOriginMeta(it.origin);
        const scopeCls = layer === "project" ? "scope-project" : "scope-global";
        const scopeLabel = layer === "project" ? "private · 项目专属" : "public · 继承全局";
        const badges = [];
        if (it.only_in_extra_dir) badges.push('<span class="skill-location-badge">仅自定义目录</span>');
        if (it.overridden_by_project) badges.push('<span class="skill-location-badge">已被项目级覆盖</span>');
        if (Array.isArray(it.locations) && it.locations.length) {
          badges.push(`<span class="skill-location-badge" title="${escapeHtml(it.locations.join('\n'))}">${escapeHtml(it.locations.length === 1 ? it.locations[0].replace(/^\/Users\/[^/]+/, "~") : `${it.locations.length} 处路径`)}</span>`);
        }
        const desc = it.description
          ? `<p class="skill-inventory-description" title="${escapeHtml(String(it.description))}">${escapeHtml(String(it.description))}</p>`
          : "";
        return `<article class="skill-inventory-row pv-skill-row">
          <span class="skill-inventory-row-icon" aria-hidden="true">${escapeHtml(initial)}</span>
          <div class="skill-inventory-row-main">
            <div class="skill-row-title"><strong class="skill-inventory-name">${escapeHtml(name)}</strong></div>
            ${desc}
            ${badges.length ? `<div class="pv-skill-badges">${badges.join("")}</div>` : ""}
          </div>
          <div class="skill-row-status">
            <span class="skill-row-scope ${scopeCls}">${scopeLabel}</span>
            <div class="skill-row-publication">
              <span class="skill-publication-state ${originState}">${escapeHtml(originLabel)}</span>
            </div>
          </div>
          ${pvRenderToolCoverage(it.tool_status, tools, it.locations)}
        </article>`;
      }).join("");
    }

    function renderActiveProjectReport(report) {
      if (!report) {
        $("project-vis-meta").textContent = "暂无已登记项目；可点上方「查看未登记目录」输入任意本机路径即时查看。";
        $("project-vis-cards").innerHTML = "";
        $("project-vis-result-note").textContent = "";
        $("project-vis-project-table").innerHTML = "";
        $("project-vis-global-table").innerHTML = "";
        return;
      }
      activeProjectReport = report;
      const tools = Array.isArray(report.tools) && report.tools.length ? report.tools : ["claude-code", "codex", "cursor", "qoder"];
      if (activeProjectToolFilter !== "all" && !tools.includes(activeProjectToolFilter)) {
        activeProjectToolFilter = "all";
      }
      const summary = report.summary || {};
      const perTool = summary.per_tool_counts || {};
      const modeLabel = report.mode === "observe" ? "只读观察" : (report.mode === "ad-hoc" ? "临时查看" : (report.discover ? "受管 · 自动发现" : "受管 · 固定清单"));
      const gitLabel = report.is_git ? "Git 仓库" : "非 Git 目录";
      const partial = Array.isArray(summary.partial_mount_project_skills) ? summary.partial_mount_project_skills : [];
      const warn = partial.length ? ` · ⚠ ${partial.length} 个项目 skill 未全工具挂载` : "";
      $("project-vis-meta").textContent = `${report.project_id}（${modeLabel} / ${gitLabel}）· ${report.root}${warn}`;

      const toolOptionsHtml = [
        `<button type="button" class="skill-dimension-option${activeProjectToolFilter === "all" ? " active" : ""}" data-pv-tool="all"><span><strong>全部工具</strong><small>项目 ${escapeHtml(String(summary.project_skill_count ?? 0))} · 全局 ${escapeHtml(String(summary.global_skill_count ?? 0))}</small></span><b>${escapeHtml(String(summary.effective_total ?? 0))}</b></button>`,
        ...tools.map((t) => {
          const c = perTool[t] || { project: 0, global: 0, total: 0 };
          const active = activeProjectToolFilter === t;
          return `<button type="button" class="skill-dimension-option${active ? " active" : ""}" data-pv-tool="${escapeHtml(t)}"><span><strong>${escapeHtml(pvToolLabel(t))}</strong><small>项目 ${escapeHtml(String(c.project))} · 全局 ${escapeHtml(String(c.global))}</small></span><b>${escapeHtml(String(c.total))}</b></button>`;
        }),
      ].join("");
      const cardsEl = $("project-vis-cards");
      cardsEl.innerHTML = toolOptionsHtml;
      cardsEl.querySelectorAll("button[data-pv-tool]").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeProjectToolFilter = btn.dataset.pvTool || "all";
          renderActiveProjectReport(activeProjectReport);
        });
      });

      const projSkills = Array.isArray(report.project_skills) ? report.project_skills : [];
      $("project-vis-project-count").textContent = `${projSkills.length} 个 Skill`;
      $("project-vis-project-status").innerHTML = partial.length
        ? `<span class="module-warning">${partial.length} 个未全挂</span>`
        : (projSkills.length ? '<span class="module-published">已覆盖</span>' : "<span>暂无专属</span>");
      $("project-vis-project-table").innerHTML = renderProjectVisibilityRows(
        projSkills,
        tools,
        "project",
        activeProjectToolFilter === "all"
          ? "该项目目录下暂无项目专属 skill。"
          : `当前工具（${pvToolLabel(activeProjectToolFilter)}）下没有已挂载的项目专属 skill。`
      );

      const hasFullGlobals = Array.isArray(report.global_skills);
      const globalsToShow = (showAllProjectGlobals && hasFullGlobals)
        ? report.global_skills
        : (Array.isArray(report.relevant_global_skills)
            ? report.relevant_global_skills
            : (hasFullGlobals ? report.global_skills.filter((g) => g.relevant_to_project) : []));
      $("project-vis-global-title").textContent = (showAllProjectGlobals && hasFullGlobals)
        ? "全部继承全局 Skill"
        : "与本项目相关的继承全局 Skill";
      $("project-vis-global-count").textContent = (showAllProjectGlobals && hasFullGlobals)
        ? `${report.global_skills.length} 个 Skill`
        : `${globalsToShow.length} / ${summary.global_skill_count ?? 0} 个`;
      $("project-vis-global-status").innerHTML = (showAllProjectGlobals && hasFullGlobals)
        ? '<span class="module-selected">全部继承</span>'
        : `<span>总全局 ${escapeHtml(String(summary.global_skill_count ?? 0))}</span>`;
      $("project-vis-toggle-global").textContent = showAllProjectGlobals ? "仅看与本项目相关全局" : "展开全部继承全局";
      $("project-vis-global-table").innerHTML = renderProjectVisibilityRows(
        globalsToShow,
        tools,
        "global",
        showAllProjectGlobals ? "未发现匹配的继承全局 skill。" : "未发现与该项目直接关联的全局 skill（可点右上角“展开全部继承全局”查看全部）。"
      );

      const toolNote = activeProjectToolFilter === "all" ? "全部工具" : `仅看 ${pvToolLabel(activeProjectToolFilter)} 已挂载`;
      $("project-vis-result-note").textContent = `当前项目：${report.project_id} · ${toolNote} · 可用总数 ${summary.effective_total ?? 0} 个（项目专属 ${projSkills.length} + 继承全局 ${summary.global_skill_count ?? 0}）`;
    }

    function renderLocalOnlySummary(pv) {
      const box = $("project-vis-local-only");
      if (!box) return;
      const items = Array.isArray(pv && pv.local_only_skills) ? pv.local_only_skills : [];
      const root = (pv && pv.local_only_root) || "";
      const cntEl = $("project-vis-local-only-count");
      const rootEl = $("project-vis-local-only-root");
      if (cntEl) cntEl.textContent = `${items.length} 个 Skill`;
      if (rootEl) rootEl.textContent = root ? `${root} · 暂不上云，由 sidecar 统一本机扇出` : "暂不上云，由 sidecar 统一本机扇出";
      if (!items.length) {
        box.innerHTML = '<div class="pv-empty-note">当前 local-only 目录中暂无 skill。</div>';
        return;
      }
      box.innerHTML = items.map((it) => {
        const name = String(it.skill_id || "");
        const initial = (name.replace(/[^A-Za-z0-9一-龥]/g, "")[0] || "L").toUpperCase();
        const targets = Array.isArray(it.targets) ? it.targets : [];
        const icons = targets.map((t) => {
          const tip = `目标工具：${pvToolLabel(t)}`;
          return `<span class="skill-tool-presence tool-icon-button declared" title="${escapeHtml(tip)}" role="img" aria-label="${escapeHtml(tip)}">${toolIconSvg(t)}<span class="tool-icon-state" aria-hidden="true">↗</span></span>`;
        }).join("");
        const scopeCls = it.scope === "project" ? "scope-project" : (it.scope === "global" ? "scope-global" : "scope-device");
        const scopeLabel = it.scope === "project" ? "private · 项目级" : (it.scope === "global" ? "public · 全局" : "个人私有 · 仅本机");
        const statusHtml = it.canonical_conflict
          ? '<span class="skill-publication-state retired">与云端正本同名冲突</span>'
          : '<span class="skill-publication-state personal">本机第二正本 · 暂不上云</span>';
        return `<article class="skill-inventory-row pv-skill-row">
          <span class="skill-inventory-row-icon" aria-hidden="true">${escapeHtml(initial)}</span>
          <div class="skill-inventory-row-main">
            <div class="skill-row-title"><strong class="skill-inventory-name">${escapeHtml(name)}</strong></div>
            <div class="pv-skill-badges"><span class="skill-location-badge">scope=${escapeHtml(it.scope || "personal")}</span><span class="skill-location-badge">targets: ${escapeHtml(targets.length ? targets.join(", ") : "未声明")}</span></div>
          </div>
          <div class="skill-row-status">
            <span class="skill-row-scope ${scopeCls}">${scopeLabel}</span>
            <div class="skill-row-publication">${statusHtml}</div>
          </div>
          <div class="skill-tool-coverage"><div class="skill-tool-coverage-group"><small>声明扇出 <b>${targets.length}</b></small><div class="tool-icon-grid">${icons || '<span class="skill-location-unreported">未声明 targets</span>'}</div></div></div>
        </article>`;
      }).join("");
    }

    let selectedProjectId = "";

    function selectProjectPill(projectId) {
      selectedProjectId = projectId;
      activeProjectToolFilter = "all";
      document.querySelectorAll("#project-vis-pills .skill-dimension-option").forEach((btn) => {
        const active = btn.dataset.projectId === projectId;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      if (showAllProjectGlobals) {
        fetchProjectSkills({ project_id: projectId });
        return;
      }
      const projects = (lastProjectVisibility && lastProjectVisibility.projects) || [];
      const found = projects.find((p) => p.project_id === projectId);
      if (found) renderActiveProjectReport(found);
    }

    function renderProjectVisibility(pv) {
      if (!pv || typeof pv !== "object") return;
      lastProjectVisibility = pv;
      const projects = Array.isArray(pv.projects) ? pv.projects : [];
      const loCount = Array.isArray(pv.local_only_skills) ? pv.local_only_skills.length : 0;
      const sidebarCount = $("sidebar-projects-count");
      if (sidebarCount) sidebarCount.textContent = String(projects.length);
      $("project-vis-summary").textContent = `已登记 ${projects.length} 个项目（受管 ${pv.managed_count ?? 0} / 观察 ${pv.observed_count ?? 0}）· 本机 local-only ${loCount} 个 · 只读查看每个项目实际可用的项目专属与继承全局 Skill。`;
      if (!selectedProjectId || !projects.some((p) => p.project_id === selectedProjectId)) {
        selectedProjectId = projects.length ? projects[0].project_id : "";
      }
      const pills = $("project-vis-pills");
      if (pills) {
        pills.innerHTML = projects.map((p) => {
          const tag = p.mode === "observe" ? "只读观察" : "受管";
          const cnt = (p.summary && p.summary.project_skill_count) || 0;
          const active = !(activeProjectReport && activeProjectReport.mode === "ad-hoc") && p.project_id === selectedProjectId;
          return `<button type="button" class="skill-dimension-option${active ? " active" : ""}" role="tab" aria-selected="${active ? "true" : "false"}" data-project-id="${escapeHtml(p.project_id)}"><span><strong>${escapeHtml(p.project_id)}</strong><small>${escapeHtml(tag)}</small></span><b>${escapeHtml(String(cnt))}</b></button>`;
        }).join("") || '<span class="skill-location-unreported">暂无已登记项目</span>';
        pills.querySelectorAll(".skill-dimension-option").forEach((btn) => {
          btn.addEventListener("click", () => selectProjectPill(btn.dataset.projectId));
        });
      }
      renderLocalOnlySummary(pv);
      if (activeProjectReport && activeProjectReport.mode === "ad-hoc") {
        renderActiveProjectReport(activeProjectReport);
        return;
      }
      const chosen = projects.find((p) => p.project_id === selectedProjectId) || projects[0] || null;
      if (chosen && (!activeProjectReport || activeProjectReport.project_id !== chosen.project_id || !Array.isArray(activeProjectReport.global_skills))) {
        renderActiveProjectReport(chosen);
      }
    }

    async function fetchProjectSkills(params) {
      const qs = new URLSearchParams();
      if (params.project_id) qs.set("project_id", params.project_id);
      if (params.project_root) qs.set("project_root", params.project_root);
      (params.extra_dirs || []).forEach((d) => qs.append("extra_dir", d));
      $("project-vis-meta").textContent = "正在只读扫描项目目录…";
      const resp = await fetch(`/api/project-skills?${qs.toString()}`);
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        $("project-vis-meta").textContent = `查询失败：${data.error || resp.status}`;
        return;
      }
      if (data.mode === "ad-hoc") {
        document.querySelectorAll("#project-vis-pills .skill-dimension-option").forEach((btn) => {
          btn.classList.remove("active");
          btn.setAttribute("aria-selected", "false");
        });
      }
      renderActiveProjectReport(data);
    }

    if ($("project-vis-inspect")) {
      $("project-vis-inspect").addEventListener("click", () => {
        const rawPath = ($("project-vis-path").value || "").trim();
        const extra = ($("project-vis-extra").value || "").split(",").map((s) => s.trim()).filter(Boolean);
        if (rawPath) {
          fetchProjectSkills({ project_root: rawPath, extra_dirs: extra });
        } else if (selectedProjectId) {
          fetchProjectSkills({ project_id: selectedProjectId, extra_dirs: extra });
        }
      });
    }
    if ($("project-vis-toggle-global")) {
      $("project-vis-toggle-global").addEventListener("click", () => {
        showAllProjectGlobals = !showAllProjectGlobals;
        if (showAllProjectGlobals && activeProjectReport && !Array.isArray(activeProjectReport.global_skills)) {
          if (activeProjectReport.registered && activeProjectReport.project_id) {
            fetchProjectSkills({ project_id: activeProjectReport.project_id });
            return;
          }
          if (activeProjectReport.root) {
            fetchProjectSkills({ project_root: activeProjectReport.root, extra_dirs: activeProjectReport.extra_dirs || [] });
            return;
          }
        }
        renderActiveProjectReport(activeProjectReport);
      });
    }
    if ($("project-vis-search")) {
      $("project-vis-search").addEventListener("input", () => {
        if (activeProjectReport) renderActiveProjectReport(activeProjectReport);
      });
    }
    renderSkillDimensions([]);
    refresh(false);
    setInterval(refreshDashboardInterval, 30000);
  </script>
</body>
</html>
"""
