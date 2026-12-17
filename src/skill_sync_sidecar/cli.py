from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from typing import Optional, Sequence, Tuple

from . import __version__
from .apply import ApplyError, ApplyPlanError, build_apply_plan, execute_apply_plan, rollback_apply_record
from .approved_push import ApprovedPushError, build_approved_push_preview, execute_approved_push, write_approved_push_preview
from .base_adoption import BaseAdoptionError, build_base_adoption_preview, execute_base_adoption
from .blocked_report import build_blocked_report
from .config import (
    ConfigError,
    configured_base_record,
    configured_local_only_root,
    configured_local_root,
    configured_remote_snapshot,
    init_config_from_cc_switch,
    load_cc_switch_webdav_settings,
    load_webdav_settings,
    sidecar_skills_root,
    sidecar_state_dir,
)
from .local_only import build_local_only_fanout_plan, run_local_only_fanout
from .local_root import LocalRootMigrationError, migrate_local_root
from .fanout import FanoutError, FanoutScheduler, build_fanout_plan, fanout_protect_canonical, rollback_fanout, run_fanout
from .project_visibility import build_projects_visibility, inspect_project_skills
from .conflicts import ConflictPackageError, build_conflict_packages
from .dashboard import DashboardConfig, GatewayConfig, serve_dashboard, serve_gateway
from .daemon import run_sync_daemon
from .diff import diff_snapshot_dirs
from .hub_import import (
    HubImportApplyError,
    HubImportDiagnosisError,
    build_hub_import_diagnosis,
    build_hub_import_preview_package,
    execute_hub_import_apply,
    parse_hub_source_spec,
    render_hub_import_apply_text,
    render_hub_import_diagnosis_text,
    render_hub_import_preview_text,
)
from .local_skill import LocalSkillError, analyze_local_skill, install_local_skill, publish_local_skill
from .legacy_skillshub_migration import (
    LegacySkillshubMigrationError,
    build_legacy_skillshub_peer_report,
    build_legacy_skillshub_migration_preview,
    default_central_snapshot_root,
    default_legacy_skillshub_root,
    execute_legacy_skillshub_migration,
    rollback_legacy_skillshub_migration,
)
from .monitor import (
    DEFAULT_FETCH_FAILURE_ALERT_THRESHOLD,
    DEFAULT_FETCH_RETRIES,
    DEFAULT_FETCH_RETRY_BACKOFF_SECONDS,
    monitor_once,
    render_monitor_brief,
    render_monitor_report,
    run_monitor_loop,
)
from .openclaw_gate import build_openclaw_gate, render_openclaw_gate_text
from .operator_executor import local_device_identity, serve_operator_executor
from .ops_status import build_ops_status, render_ops_status_text
from .projection import ProjectionError, build_tool_projection, parse_tool_adapter_spec
from .remote import RemoteError, build_upload_plan, download_snapshot, join_remote_path, open_remote, upload_snapshot
from .reconcile import ReconcileError, build_reconcile_report, load_inventory, write_reconcile_outputs
from .scanner import scan_roots
from .scanner import collect_missing_referenced_package_files
from .snapshot import write_snapshot
from .stage import StageError, stage_snapshot
from .sync_apply import SyncApplyError, build_sync_apply_preview, execute_sync_apply
from .sync_cycle import run_sync_cycle
from .sync_plan import WRITER_POLICIES, build_sync_plan
from .sync_state import SyncStateError, build_sync_status
from .tombstones import TombstoneError, build_tombstones
from .tool_registry import get_tool_registry, managed_tool_roots
from .tool_status import DEFAULT_TOOL_ROOTS, build_device_status, build_device_tool_status, build_peer_capabilities, select_device_tool_roots


APPLY_TARGETS = [
    "cc-switch-global",
    "skillshub-global",
    "codex-global",
    "cursor-global",
    "claude-code-global",
    "qoder-global",
    "doubao-global",
    "workbuddy-global",
    "deepseek-harness-global",
    "codex-project",
    "mixed-scope-root",
]
TOOL_GLOBAL_TARGETS = {"skillshub-global", "codex-global", "cursor-global", "claude-code-global", "qoder-global", "doubao-global", "workbuddy-global", "deepseek-harness-global"}

# 本包所在的代码根。发布产物（~/.local/share/skill-sync-sidecar/releases/<sha>）
# 根目录有发布脚本写入的 RELEASE.json，开发检出没有 —— 它不进 git。
# 2026-10-13：在停在 9-30 的共享树上 `PYTHONPATH=src ... local-skill-install --yes`，
# 跑的是 #11 之前的代码，Cursor 那份被写进了内置区 ~/.cursor/skills-cursor，
# 而 dry-run 只看 action 时看不出来。
CODE_ROOT = Path(__file__).resolve().parents[2]
RELEASE_META = "RELEASE.json"


def _code_release(root: Path) -> Optional[dict]:
    """发布产物返回 RELEASE.json 的内容；开发检出（或读不了）返回 None。"""
    try:
        value = json.loads((root / RELEASE_META).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _default_or(fn, fallback: str) -> str:
    """CLI 路径默认值取自 sidecar 配置；配置读不出来时回退旧字面量（解析器构造不能因配置坏掉而失败）。"""
    try:
        return str(fn())
    except (ConfigError, OSError):
        return fallback


def _state_file(name: str) -> str:
    return _default_or(lambda: sidecar_state_dir() / name, f"~/Library/Application Support/skill-sync-sidecar/{name}")


DEFAULT_REMOTE_SNAPSHOT = _default_or(configured_remote_snapshot, "~/public-sync/skill-sync-sidecar-dev/current-mac")
DEFAULT_BASE_RECORD = _default_or(configured_base_record, "~/Library/Application Support/skill-sync-sidecar/base-record.json")
DEFAULT_STATE_FILE = _state_file("state.json")
DEFAULT_LEGACY_SKILLSHUB_REPORT = _state_file("peers/legacy-skillshub-report.json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skill-sync",
        description="WebDAV-backed sidecar for scanning and validating agent skills.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subcommands = parser.add_subparsers(dest="command", required=True)

    scan = subcommands.add_parser("scan", help="Scan local skill roots and emit a normalized inventory.")
    add_common_scan_args(scan)
    scan.add_argument("--include-files", action="store_true", help="Include per-file hashes in JSON output.")
    scan.set_defaults(func=cmd_scan)

    status = subcommands.add_parser("status", help="Summarize local skill roots.")
    add_common_scan_args(status)
    status.add_argument("--tool-summary", action="store_true", help="Also print per-tool local skill summary.")
    status.add_argument(
        "--tool-root",
        action="append",
        help="Tool root for status summary, format tool-id=/path. Repeat for multiple tools.",
    )
    status.set_defaults(func=cmd_status)

    ops_status = subcommands.add_parser("ops-status", help="Summarize daemon, base record, remote snapshot, and optional OpenClaw reconcile state.")
    ops_status.add_argument("--local-root", default=None, help="Local skill root (canonical copy). Defaults to local_root in the sidecar config, else ~/.cc-switch/skills.")
    ops_status.add_argument("--remote-snapshot", default=DEFAULT_REMOTE_SNAPSHOT, help="Local remote snapshot/cache directory with index.json.")
    ops_status.add_argument("--base-record", default=DEFAULT_BASE_RECORD, help="Stable base record used by sync-daemon.")
    ops_status.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Daemon state file written by sync-daemon.")
    ops_status.add_argument("--blocked-report", help="Optional blocked-report.json to show the current approval queue.")
    ops_status.add_argument("--openclaw-reconcile-report", help="Existing reconcile-report.json to include; this command does not SSH.")
    ops_status.add_argument("--openclaw-reconcile-root", default="/private/tmp/openclaw-skill-sync-validate", help="Directory to search for the latest OpenClaw reconcile-report.json when no explicit report is provided.")
    ops_status.add_argument("--allow-new", action="store_true", help="Evaluate the sync plan with new skills allowed.")
    ops_status.add_argument("--allow-delete", action="store_true", help="Evaluate the sync plan with delete/deprecate review allowed; central files are not physically deleted.")
    add_writer_policy_arg(ops_status)
    ops_status.add_argument("--fail-on-error", action="store_true", help="Exit non-zero when required local artifacts are unreadable.")
    ops_status.add_argument("--fail-on-blocked", action="store_true", help="Exit non-zero when the sync plan has blocked items.")
    ops_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    ops_status.set_defaults(func=cmd_ops_status)

    publish_peer_status = subcommands.add_parser("publish-peer-status", help="Publish this device's ops status JSON to WebDAV for shared gateways.")
    add_common_remote_args(publish_peer_status)
    publish_peer_status.add_argument("--peer-id", help="Stable peer id, for example mac, oc-vps, or win. Defaults to SKILL_SYNC_DEVICE_ID or mac.")
    publish_peer_status.add_argument("--peer-name", help="Human-readable device name. Defaults to SKILL_SYNC_DEVICE_NAME when peer-id matches this client.")
    publish_peer_status.add_argument("--status-path", required=True, help="Remote JSON path, for example skill-sync-sidecar-peer-status/mac.json.")
    publish_status_mode = publish_peer_status.add_mutually_exclusive_group()
    publish_status_mode.add_argument("--status-file", help="Existing peer status JSON to publish instead of building status for this device.")
    publish_status_mode.add_argument("--status-only", action="store_true", help="Publish only local tool observation; do not create a sync plan or manage skills.")
    publish_peer_status.add_argument("--tool-root", action="append", default=[], metavar="TOOL_ID=PATH", help="Restrict v1 tool observation to this tool root. Repeat for multiple roots.")
    publish_peer_status.add_argument("--managed-local-tools", action="store_true", help="Report this device's registered tool list; cannot be combined with --tool-root.")
    publish_peer_status.add_argument("--tool-plugin-manifest", action="append", default=[], metavar="TOOL_ID=PATH", help="Read a tool's package manifest for installed plugins. Plugin data is observation-only.")
    publish_peer_status.add_argument("--local-root", default=None, help="Local skill root (canonical copy). Defaults to local_root in the sidecar config, else ~/.cc-switch/skills.")
    publish_peer_status.add_argument("--remote-snapshot", default=DEFAULT_REMOTE_SNAPSHOT, help="Local remote snapshot/cache directory with index.json.")
    publish_peer_status.add_argument("--legacy-skillshub-root", default="~/.skillshub", help="Legacy Skills Hub root to audit when publishing Mac status.")
    publish_peer_status.add_argument("--legacy-skillshub-report-file", default=DEFAULT_LEGACY_SKILLSHUB_REPORT, help="Local cache for the sanitized legacy dependency report.")
    publish_peer_status.add_argument("--base-record", default=DEFAULT_BASE_RECORD, help="Stable base record used by sync-daemon.")
    publish_peer_status.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Daemon state file written by sync-daemon.")
    publish_peer_status.add_argument("--blocked-report", help="Optional blocked-report.json to show the current approval queue.")
    publish_peer_status.add_argument("--openclaw-reconcile-report", help="Existing reconcile-report.json to include; this command does not SSH.")
    publish_peer_status.add_argument("--openclaw-reconcile-root", default="/private/tmp/openclaw-skill-sync-validate", help="Directory to search for the latest OpenClaw reconcile-report.json when no explicit report is provided.")
    publish_peer_status.add_argument("--allow-new", action="store_true", help="Evaluate the sync plan with new skills allowed.")
    publish_peer_status.add_argument("--allow-delete", action="store_true", help="Evaluate the sync plan with delete/deprecate review allowed; central files are not physically deleted.")
    add_writer_policy_arg(publish_peer_status)
    publish_peer_status.set_defaults(func=cmd_publish_peer_status)

    dashboard = subcommands.add_parser("dashboard", help="Serve a read-only local status dashboard.")
    dashboard.add_argument("--local-root", default=None, help="Local skill root (canonical copy). Defaults to local_root in the sidecar config, else ~/.cc-switch/skills.")
    dashboard.add_argument("--remote-snapshot", default=DEFAULT_REMOTE_SNAPSHOT, help="Local remote snapshot/cache directory with index.json.")
    dashboard.add_argument("--base-record", default=DEFAULT_BASE_RECORD, help="Stable base record used by sync-daemon.")
    dashboard.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Daemon state file written by sync-daemon.")
    dashboard.add_argument("--legacy-skillshub-report-file", default=DEFAULT_LEGACY_SKILLSHUB_REPORT, help="Sanitized Mac legacy dependency report cached by publish-peer-status.")
    dashboard.add_argument("--blocked-report", help="Optional blocked-report.json to show the current approval queue.")
    dashboard.add_argument("--openclaw-reconcile-report", help="Existing reconcile-report.json to include; this command does not SSH.")
    dashboard.add_argument("--openclaw-reconcile-root", default="/private/tmp/openclaw-skill-sync-validate", help="Directory to search for the latest OpenClaw reconcile-report.json when no explicit report is provided.")
    dashboard.add_argument("--allow-new", action="store_true", help="Evaluate the sync plan with new skills allowed.")
    dashboard.add_argument("--allow-delete", action="store_true", help="Evaluate the sync plan with delete/deprecate review allowed; central files are not physically deleted.")
    add_writer_policy_arg(dashboard)
    dashboard.add_argument("--host", default="127.0.0.1", help="Dashboard listen host.")
    dashboard.add_argument("--port", type=int, default=8765, help="Dashboard listen port. Use 0 to allocate a free port.")
    dashboard.add_argument("--peer-status", action="append", default=[], help="Peer status JSON as id=/path/status.json. Repeat for multiple peers.")
    dashboard.set_defaults(func=cmd_dashboard)

    gateway = subcommands.add_parser("gateway", help="Serve a read-only dashboard by reading WebDAV directly.")
    add_common_remote_args(gateway)
    gateway.add_argument("--cache-dir", default="~/.cache/skill-sync-sidecar/gateway/current", help="Local runtime cache for the downloaded remote snapshot.")
    gateway.add_argument("--refresh-interval-seconds", type=float, default=60.0, help="Minimum seconds between WebDAV snapshot refreshes.")
    gateway.add_argument("--host", default="127.0.0.1", help="Gateway listen host.")
    gateway.add_argument("--port", type=int, default=8765, help="Gateway listen port. Use 0 to allocate a free port.")
    gateway.add_argument("--peer-status", action="append", default=[], help="Peer status JSON as id=/path/status.json. Repeat for multiple peers.")
    gateway.add_argument("--remote-peer-status", action="append", default=[], help="Peer status JSON on the same WebDAV remote as id=path/status.json. Repeat for multiple peers.")
    gateway.set_defaults(func=cmd_gateway)

    monitor_summary = subcommands.add_parser("monitor-summary", help="Check a dashboard /api/overview endpoint and print operator actions.")
    monitor_summary.add_argument("--url", default="http://100.123.208.32:8765/api/overview", help="Dashboard overview endpoint URL.")
    monitor_summary.add_argument("--summary-file", help="Read a local /api/overview JSON snapshot instead of fetching over network.")
    monitor_summary.add_argument("--timeout-seconds", type=float, default=20.0, help="HTTP timeout in seconds.")
    monitor_summary.add_argument("--fetch-retries", type=int, default=1, help="Attempts for a single summary fetch before giving up. Defaults to a genuine single shot for this one-off command.")
    monitor_summary.add_argument("--fetch-retry-backoff-seconds", type=float, default=DEFAULT_FETCH_RETRY_BACKOFF_SECONDS, help="Base backoff (doubled each retry) between transient fetch retries.")
    monitor_summary.add_argument("--stale-after-seconds", type=int, default=2 * 60 * 60, help="Mark active devices stale after this many seconds.")
    monitor_summary.add_argument("--min-canonical-total", type=int, default=1, help="Alert if canonical snapshot total is below this value.")
    monitor_summary.add_argument("--fail-on-alert", action="store_true", help="Exit 3 when alerts are present.")
    monitor_summary.add_argument("--brief", action="store_true", help="Print a concise operator decision instead of the full monitor report.")
    monitor_summary.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    monitor_summary.set_defaults(func=cmd_monitor_summary)

    monitor_loop = subcommands.add_parser("monitor-loop", help="Continuously monitor a dashboard /api/overview endpoint and write report artifacts.")
    monitor_loop.add_argument("--url", default="http://100.123.208.32:8765/api/overview", help="Dashboard overview endpoint URL.")
    monitor_loop.add_argument("--summary-file", help="Read a local /api/overview JSON snapshot instead of fetching over network.")
    monitor_loop.add_argument("--out-dir", default="~/.cache/skill-sync-sidecar/monitor", help="Directory for last-report.json, last-report.txt, and events.jsonl.")
    monitor_loop.add_argument("--interval-seconds", type=float, default=30 * 60, help="Seconds between monitor checks.")
    monitor_loop.add_argument("--timeout-seconds", type=float, default=20.0, help="HTTP timeout in seconds.")
    monitor_loop.add_argument("--fetch-retries", type=int, default=DEFAULT_FETCH_RETRIES, help="Attempts per poll to fetch the summary before treating it as a failure. Absorbs deploy/startup windows.")
    monitor_loop.add_argument("--fetch-retry-backoff-seconds", type=float, default=DEFAULT_FETCH_RETRY_BACKOFF_SECONDS, help="Base backoff (doubled each retry) between transient fetch retries.")
    monitor_loop.add_argument("--fetch-failure-alert-threshold", type=int, default=DEFAULT_FETCH_FAILURE_ALERT_THRESHOLD, help="Only emit a red summary_fetch_failed alert after this many consecutive failed polls; earlier failures are reported as non-alerting transient warnings.")
    monitor_loop.add_argument("--stale-after-seconds", type=int, default=2 * 60 * 60, help="Mark active devices stale after this many seconds.")
    monitor_loop.add_argument("--min-canonical-total", type=int, default=1, help="Alert if canonical snapshot total is below this value.")
    monitor_loop.add_argument("--max-iterations", type=int, help=argparse.SUPPRESS)
    monitor_loop.add_argument("--json", action="store_true", help="Emit final report as JSON when the loop exits.")
    monitor_loop.set_defaults(func=cmd_monitor_loop)

    operator_executor = subcommands.add_parser("operator-executor", help="Serve a local browser-callable executor for approved OpenClaw operations.")
    operator_executor.add_argument("--repo-root", default=".", help="skill-sync-sidecar repo root containing scripts/openclaw-approved-push-batch.sh.")
    operator_executor.add_argument("--host", default="127.0.0.1", help="Executor listen host.")
    operator_executor.add_argument("--port", type=int, default=18765, help="Executor listen port.")
    operator_executor.add_argument("--allow-publish", action="store_true", help="Allow the publish endpoint to run approved-push --yes after confirmation.")
    operator_executor.add_argument("--allow-local-writes", action="store_true", help="Allow local skill install endpoints to write into local tool roots after confirmation.")
    operator_executor.set_defaults(func=cmd_operator_executor)

    local_skill_analyze = subcommands.add_parser("local-skill-analyze", help="Analyze a local skill directory and infer one-click install metadata.")
    local_skill_analyze.add_argument("--path", required=True, help="Skill directory or SKILL.md path.")
    local_skill_analyze.add_argument("--tool", action="append", default=[], help="Limit to a local tool id such as cc-switch, skillshub, codex, cursor, claude-code, qoder, doubao, workbuddy, or deepseek-harness.")
    local_skill_analyze.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    local_skill_analyze.set_defaults(func=cmd_local_skill_analyze)

    local_skill_install = subcommands.add_parser("local-skill-install", help="Install a local skill into selected local tool roots with backups.")
    local_skill_install.add_argument("--path", required=True, help="Skill directory or SKILL.md path.")
    local_skill_install.add_argument("--tool", action="append", default=[], help="Limit to a local tool id such as cc-switch, skillshub, codex, cursor, claude-code, qoder, doubao, workbuddy, or deepseek-harness.")
    local_skill_install.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    local_skill_install.add_argument("--allow-dev-tree", action="store_true", help="Allow --yes from a development checkout instead of an installed release.")
    local_skill_install_mode = local_skill_install.add_mutually_exclusive_group(required=True)
    local_skill_install_mode.add_argument("--dry-run", action="store_true", help="Only print the install plan.")
    local_skill_install_mode.add_argument("--yes", action="store_true", help="Install into local tool roots and write backup records.")
    local_skill_install.set_defaults(func=cmd_local_skill_install)

    local_skill_publish = subcommands.add_parser("local-skill-publish", help="Save one installed local skill to the central snapshot without applying unrelated conflicts.")
    add_common_remote_args(local_skill_publish)
    local_skill_publish.add_argument("--path", required=True, help="Skill directory or SKILL.md path used to determine the skill id.")
    local_skill_publish.add_argument("--local-root", default=None, help="Local skill root (canonical copy). Defaults to local_root in the sidecar config, else ~/.cc-switch/skills.")
    local_skill_publish.add_argument("--remote-snapshot", default=DEFAULT_REMOTE_SNAPSHOT, help="Local remote snapshot/cache directory with index.json.")
    local_skill_publish.add_argument("--last-applied-record", default=DEFAULT_BASE_RECORD, help="Stable base record used as common ancestor.")
    local_skill_publish.add_argument("--base-record-out", default=DEFAULT_BASE_RECORD, help="Stable base record path to update after --yes.")
    local_skill_publish.add_argument("--adopt-marketplace", action="store_true", help="Explicitly adopt one new marketplace installation.")
    local_skill_publish_mode = local_skill_publish.add_mutually_exclusive_group(required=True)
    local_skill_publish_mode.add_argument("--dry-run", action="store_true", help="Only preview the selective save.")
    local_skill_publish_mode.add_argument("--yes", action="store_true", help="Save the selected local skill and merged index to the shared library.")
    local_skill_publish.set_defaults(func=cmd_local_skill_publish)

    config_init = subcommands.add_parser(
        "config-init",
        help="Create the sidecar's own WebDAV config, importing URL/username from cc-switch and the password into Keychain.",
    )
    config_init.add_argument("--from-cc-switch", action="store_true", required=True, help="Import from ~/.cc-switch/settings.json (the only source for now).")
    config_init.add_argument("--config", default=None, help="Config path to write. Defaults to the platform config path or $SKILL_SYNC_CONFIG.")
    config_init.add_argument("--keychain-service", default="skill-sync-sidecar-webdav", help="Keychain service name for the password.")
    config_init.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    config_init_mode = config_init.add_mutually_exclusive_group(required=True)
    config_init_mode.add_argument("--dry-run", action="store_true", help="Only print what would be written.")
    config_init_mode.add_argument("--yes", action="store_true", help="Write the Keychain item and the config file.")
    config_init.set_defaults(func=cmd_config_init)

    local_root_migrate = subcommands.add_parser(
        "local-root-migrate",
        help="Copy the canonical local skill root (default ~/.cc-switch/skills) to the sidecar's own root, verify, then point the config at it.",
    )
    local_root_migrate.add_argument("--to", default=None, help="Destination root. Defaults to the sidecar skills root for this platform.")
    local_root_migrate.add_argument("--remote-snapshot", default=DEFAULT_REMOTE_SNAPSHOT, help="Local remote snapshot/cache directory with index.json, used to compare sync actions.")
    local_root_migrate.add_argument("--base-record", default=DEFAULT_BASE_RECORD, help="Base record used by sync-daemon.")
    local_root_migrate.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    local_root_migrate_mode = local_root_migrate.add_mutually_exclusive_group(required=True)
    local_root_migrate_mode.add_argument("--dry-run", action="store_true", help="Only check and report.")
    local_root_migrate_mode.add_argument("--yes", action="store_true", help="Copy, verify, then update the config's local_root.")
    local_root_migrate.set_defaults(func=cmd_local_root_migrate)

    links = subcommands.add_parser("project-links", help="Manage explicitly bound project-private Skill links.")
    links.add_argument("--project-id", required=True)
    links.add_argument("--project-root", type=Path, help="Project directory path. Only needed for enrollment.")
    links.add_argument("--skill-id", action="append", default=[])
    links.add_argument("--tool", action="append", default=[])
    links.add_argument("--extra-dir", action="append", default=[],
                       help="Additional project-relative skill directory to observe (e.g. skills). Repeatable.")
    links.add_argument("--allow-non-git", action="store_true",
                       help="Allow managed project links in a non-Git directory (skips Git exclude/tracking checks).")
    selection = links.add_mutually_exclusive_group()
    selection.add_argument("--discover", action="store_true",
                           help="Follow published project packages within the authorized tools.")
    selection.add_argument("--freeze", action="store_true",
                           help="Return an existing discovery binding to its last fixed skill list.")
    selection.add_argument("--observe", action="store_true",
                           help="Register project as read-only observed (no symlinks or Git files modified).")
    selection.add_argument("--remove", action="store_true", help="Unbind and remove only recorded links and exclusions.")
    link_mode = links.add_mutually_exclusive_group(required=True)
    link_mode.add_argument("--dry-run", action="store_true")
    link_mode.add_argument("--yes", action="store_true")
    links.set_defaults(func=cmd_project_links)

    project_skills = subcommands.add_parser(
        "project-skills",
        help="Show effective skills available in a project (project-private + inherited global) across AI tools.",
    )
    project_skills.add_argument("--project-id", default=None, help="Registered project id to inspect.")
    project_skills.add_argument("--project-root", type=Path, default=None, help="Inspect any directory path directly without enrolling.")
    project_skills.add_argument("--extra-dir", action="append", default=[], help="Extra project-relative skill directory to scan (e.g. skills). Repeatable.")
    project_skills.add_argument("--all", action="store_true", help="List all registered projects and local-only inventory.")
    project_skills.add_argument("--include-global", action="store_true", help="In text output, also list every inherited global skill.")
    project_skills.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    project_skills.set_defaults(func=cmd_project_skills)

    lo_fanout = subcommands.add_parser(
        "local-only-fanout",
        help="Fan out device-local (local-only/) skills into targeted local tools without uploading to WebDAV.",
    )
    lo_fanout.add_argument("--tool", action="append", default=[], help="Limit to a tool id. Repeatable.")
    lo_fanout.add_argument("--local-only-root", default=None, help="Local-only canonical root. Defaults to sidecar state dir / local-only.")
    lo_fanout.add_argument("--local-root", default=None, help="Cloud canonical root for name-conflict checks.")
    lo_fanout.add_argument("--all-items", action="store_true", help="List every item, including ok and foreign links.")
    lo_fanout.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    lo_fanout_mode = lo_fanout.add_mutually_exclusive_group(required=True)
    lo_fanout_mode.add_argument("--dry-run", action="store_true", help="Only print the plan.")
    lo_fanout_mode.add_argument("--yes", action="store_true", help="Execute local-only symlink fanout.")
    lo_fanout.set_defaults(func=cmd_local_only_fanout)

    fanout = subcommands.add_parser(
        "fanout",
        help="Place canonical skills into each tool (symlink, or copy for tools configured as copy).",
    )
    fanout.add_argument("--tool", action="append", default=[], help="Limit to a tool id (codex, cursor, claude-code, qoder, doubao, workbuddy, deepseek-harness, cc-switch). Repeatable.")
    fanout.add_argument("--local-root", default=None, help="Canonical root. Defaults to local_root in the sidecar config, else ~/.cc-switch/skills.")
    fanout.add_argument("--all-items", action="store_true", help="List every item, including ok and foreign links.")
    fanout.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    fanout_mode = fanout.add_mutually_exclusive_group(required=True)
    fanout_mode.add_argument("--dry-run", action="store_true", help="Only print the plan.")
    fanout_mode.add_argument("--yes", action="store_true", help="Execute: lock each tool, back up what is replaced, write a run record, then make the canonical skills read-only.")
    fanout.set_defaults(func=cmd_fanout)

    fanout_rollback = subcommands.add_parser("fanout-rollback", help="Undo a fanout run from its run record.")
    fanout_rollback.add_argument("--record", required=True, help="Run record path printed by fanout --yes (fanout/runs/<run_id>.json).")
    fanout_rollback.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    fanout_rollback_mode = fanout_rollback.add_mutually_exclusive_group(required=True)
    fanout_rollback_mode.add_argument("--dry-run", action="store_true", help="Only show what would be restored.")
    fanout_rollback_mode.add_argument("--yes", action="store_true", help="Restore.")
    fanout_rollback.set_defaults(func=cmd_fanout_rollback)

    legacy_migration = subcommands.add_parser(
        "legacy-skillshub-migration",
        help="Preview or detach verified tool symlinks from the legacy ~/.skillshub root.",
    )
    legacy_migration.add_argument("--legacy-root", default=str(default_legacy_skillshub_root()), help="Legacy Skillshub root to inspect.")
    legacy_migration.add_argument("--remote-snapshot", default=str(default_central_snapshot_root()), help="Local cache of the central snapshot.")
    legacy_migration.add_argument("--skill-id", action="append", default=[], help="Verified skill id to detach. Repeat for multiple skills.")
    legacy_migration.add_argument("--record-out", help="Migration record path. Defaults to Application Support.")
    legacy_migration.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    legacy_migration_mode = legacy_migration.add_mutually_exclusive_group(required=True)
    legacy_migration_mode.add_argument("--dry-run", action="store_true", help="Only inspect the legacy root and migration candidates.")
    legacy_migration_mode.add_argument("--yes", action="store_true", help="Replace only selected verified symlinks and write a rollback record.")
    legacy_migration.set_defaults(func=cmd_legacy_skillshub_migration)

    legacy_migration_rollback = subcommands.add_parser(
        "legacy-skillshub-migration-rollback",
        help="Restore legacy symlinks from one completed migration record.",
    )
    legacy_migration_rollback.add_argument("--record", required=True, help="Completed legacy migration record JSON.")
    legacy_migration_rollback.add_argument("--yes", action="store_true", help="Confirm rollback of this migration record.")
    legacy_migration_rollback.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    legacy_migration_rollback.set_defaults(func=cmd_legacy_skillshub_migration_rollback)

    tool_projection = subcommands.add_parser("tool-projection", help="Preview canonical snapshot projection into local tool skill roots.")
    tool_projection.add_argument("--snapshot-dir", default=DEFAULT_REMOTE_SNAPSHOT, help="Canonical snapshot/cache directory with index.json.")
    tool_projection.add_argument("--tool", action="append", default=[], help="Tool root as id=/path or id=/path1,/path2. Repeat for multiple tools.")
    tool_projection.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    tool_projection.set_defaults(func=cmd_tool_projection)

    hub_import_diagnosis = subcommands.add_parser("hub-import-diagnosis", help="Explain why external skills can or cannot be imported into skillshub.")
    hub_import_diagnosis.add_argument("--hub-root", default="~/.skillshub", help="Skillshub Hub root.")
    hub_import_diagnosis.add_argument("--source-root", action="append", default=[], help="External skill root as id=/path. Repeat for multiple roots.")
    hub_import_diagnosis.add_argument("--canonical-snapshot", default=DEFAULT_REMOTE_SNAPSHOT, help="Canonical snapshot used to recover scope/targets when local tool roots lack manifest.json. Use an empty value to disable.")
    hub_import_diagnosis.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    hub_import_diagnosis.set_defaults(func=cmd_hub_import_diagnosis)

    hub_import_preview = subcommands.add_parser("hub-import-preview", help="Write a dry-run skillshub import preview package.")
    hub_import_preview.add_argument("--hub-root", default="~/.skillshub", help="Skillshub Hub root.")
    hub_import_preview.add_argument("--source-root", action="append", default=[], help="External skill root as id=/path. Repeat for multiple roots.")
    hub_import_preview.add_argument("--canonical-snapshot", default=DEFAULT_REMOTE_SNAPSHOT, help="Canonical snapshot used to recover scope/targets when local tool roots lack manifest.json. Use an empty value to disable.")
    hub_import_preview.add_argument("--out", required=True, help="Output directory for preview.json and preview.md.")
    hub_import_preview.add_argument("--max-diff-lines", type=int, default=160, help="Maximum SKILL.md diff lines per update action.")
    hub_import_preview.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    hub_import_preview.set_defaults(func=cmd_hub_import_preview)

    hub_import_apply = subcommands.add_parser("hub-import-apply", help="Apply preview_import actions from a skillshub import preview package.")
    hub_import_apply.add_argument("--preview", required=True, help="Path to preview.json from hub-import-preview.")
    hub_import_apply.add_argument("--yes", action="store_true", help="Actually import allowed preview_import skills. Without this flag, only prints a plan.")
    hub_import_apply.add_argument("--out", help="Optional output directory for apply records when --yes is used.")
    hub_import_apply.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    hub_import_apply.set_defaults(func=cmd_hub_import_apply)

    openclaw_gate = subcommands.add_parser("openclaw-gate", help="Evaluate a read-only OpenClaw reconcile report as a sync safety gate.")
    openclaw_source = openclaw_gate.add_mutually_exclusive_group()
    openclaw_source.add_argument("--report", help="Explicit reconcile-report.json.")
    openclaw_source.add_argument("--report-root", default="/private/tmp/openclaw-skill-sync-validate", help="Directory to search for the latest reconcile-report.json.")
    openclaw_gate.add_argument("--require-complete", action="store_true", help="Block when remote_new remains; use before enabling automatic OpenClaw writes.")
    openclaw_gate.add_argument("--fail-on-blocked", action="store_true", help="Exit non-zero when the gate has blockers.")
    openclaw_gate.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    openclaw_gate.set_defaults(func=cmd_openclaw_gate)

    doctor = subcommands.add_parser("doctor", help="Validate local skills and report sync blockers.")
    add_common_scan_args(doctor)
    doctor.add_argument("--fail-on-warning", action="store_true", help="Exit non-zero when warnings are present.")
    doctor.add_argument(
        "--suggest-external-references",
        action="store_true",
        help="Also print manifest external_references suggestions for missing script references.",
    )
    doctor.set_defaults(func=cmd_doctor)

    snapshot = subcommands.add_parser("snapshot", help="Write a local WebDAV-ready snapshot directory.")
    add_common_scan_args(snapshot)
    snapshot.add_argument("--out", required=True, help="Output directory for index.json and skill archives.")
    snapshot.add_argument("--label", help="Optional snapshot id label.")
    snapshot.set_defaults(func=cmd_snapshot)

    remote_status = subcommands.add_parser("remote-status", help="Read remote snapshot metadata without applying it.")
    add_common_remote_args(remote_status)
    remote_status.set_defaults(func=cmd_remote_status)

    push = subcommands.add_parser("push", help="Upload a local snapshot directory to a remote. Dry-run unless --yes is set.")
    add_common_remote_args(push)
    push.add_argument("--snapshot-dir", required=True, help="Local snapshot directory produced by snapshot.")
    push.add_argument("--yes", action="store_true", help="Actually upload files. Without this flag, only prints a plan.")
    push.set_defaults(func=cmd_push)

    pull_cache = subcommands.add_parser("pull-cache", help="Download a remote snapshot into a local cache directory without applying it.")
    add_common_remote_args(pull_cache)
    pull_cache.add_argument("--out", required=True, help="Local cache directory.")
    pull_cache.set_defaults(func=cmd_pull_cache)

    diff = subcommands.add_parser("diff", help="Compare two local snapshot directories.")
    diff.add_argument("--left", required=True, help="Baseline snapshot directory.")
    diff.add_argument("--right", required=True, help="Candidate snapshot directory.")
    diff.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    diff.set_defaults(func=cmd_diff)

    stage = subcommands.add_parser("stage", help="Safely extract a snapshot cache into a staging directory.")
    stage.add_argument("--snapshot-dir", required=True, help="Local snapshot/cache directory with index.json and archives.")
    stage.add_argument("--out", required=True, help="Output staging directory.")
    stage.add_argument("--clean", action="store_true", help="Remove the snapshot staging subdirectory before extracting.")
    stage.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    stage.set_defaults(func=cmd_stage)

    apply = subcommands.add_parser("apply", help="Install from a staged snapshot with dry-run and explicit --yes modes.")
    apply.add_argument("--staged-dir", required=True, help="Staged snapshot directory containing .stage-index.json.")
    apply.add_argument("--target", required=True, choices=APPLY_TARGETS, help="Apply target adapter.")
    apply.add_argument("--target-root", help="Override target root for global tool targets or set the mixed-scope-root root.")
    apply.add_argument("--project-root", help="Project root for codex-project.")
    apply.add_argument("--skill-id", action="append", default=[], help="Only apply this skill id. Repeat for a small allowlist.")
    apply_mode = apply.add_mutually_exclusive_group(required=True)
    apply_mode.add_argument("--dry-run", action="store_true", help="Print an apply plan without writing files.")
    apply_mode.add_argument("--yes", action="store_true", help="Actually install allowed skills and write rollback metadata.")
    apply.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    apply.set_defaults(func=cmd_apply)

    rollback = subcommands.add_parser("rollback", help="Rollback a previous apply using its .apply-record.json.")
    rollback.add_argument("--record", required=True, help="Path to .apply-record.json.")
    rollback.add_argument("--yes", action="store_true", help="Actually rollback the recorded install.")
    rollback.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    rollback.set_defaults(func=cmd_rollback)

    sync_status = subcommands.add_parser("sync-status", help="Compare local, remote, and last-applied state for safe sync decisions.")
    sync_status.add_argument("--local-root", required=True, help="Local installed skill root to scan.")
    sync_status.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    sync_status.add_argument("--last-applied-record", help="Optional .apply-record.json used as the base version.")
    sync_status.add_argument("--fail-on-conflict", action="store_true", help="Exit non-zero when conflicts are present.")
    sync_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    sync_status.set_defaults(func=cmd_sync_status)

    sync_plan = subcommands.add_parser("sync-plan", help="Build a safe dry-run sync plan from local, remote, and last-applied state.")
    sync_plan.add_argument("--local-root", required=True, help="Local installed skill root to scan.")
    sync_plan.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    sync_plan.add_argument("--last-applied-record", help="Optional .apply-record.json used as the base version.")
    sync_plan.add_argument("--allow-new", action="store_true", help="Allow new local/remote skills to be planned for push/pull.")
    sync_plan.add_argument("--allow-delete", action="store_true", help="Allow one-sided deletes to be planned as restore/deprecate review; central files are not physically deleted.")
    add_writer_policy_arg(sync_plan)
    sync_plan.add_argument("--fail-on-blocked", action="store_true", help="Exit non-zero when any item is blocked.")
    sync_plan.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    sync_plan.set_defaults(func=cmd_sync_plan)

    sync_apply = subcommands.add_parser("sync-apply", help="Execute safe pull/push sync actions from a sync plan.")
    sync_apply.add_argument("--local-root", help="Local installed skill root to scan and update.")
    sync_apply.add_argument("--target", default="cc-switch-global", choices=APPLY_TARGETS, help="Apply target adapter.")
    sync_apply.add_argument("--project-root", help="Project root for codex-project; defaults local root to <project-root>/skills.")
    sync_apply.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    sync_apply.add_argument("--last-applied-record", help="Optional .apply-record.json used as the base version.")
    sync_apply.add_argument("--allow-new", action="store_true", help="Allow new local/remote skills to be pushed or pulled.")
    sync_apply.add_argument("--allow-delete", action="store_true", help="Plan deletions, but real deletion execution is not enabled yet.")
    add_writer_policy_arg(sync_apply)
    sync_apply_remote = sync_apply.add_mutually_exclusive_group()
    sync_apply_remote.add_argument("--remote", help="Remote URL for push actions. Supports file:// for tests and http(s) WebDAV.")
    sync_apply_remote.add_argument("--webdav-config", action="store_true", help="Use WebDAV settings from the sidecar config (see config-init); falls back to ~/.cc-switch/settings.json while no config exists.")
    sync_apply_remote.add_argument("--cc-switch-webdav", action="store_true", help="Legacy: always read WebDAV settings from ~/.cc-switch/settings.json.")
    sync_apply.add_argument("--prefix", default="", help="Remote path prefix under the remote URL for push actions.")
    sync_apply.add_argument("--username-env", default="SKILL_SYNC_WEBDAV_USER", help="Environment variable containing WebDAV username.")
    sync_apply.add_argument("--password-env", default="SKILL_SYNC_WEBDAV_PASSWORD", help="Environment variable containing WebDAV password.")
    sync_apply_mode = sync_apply.add_mutually_exclusive_group(required=True)
    sync_apply_mode.add_argument("--dry-run", action="store_true", help="Print executable sync actions without writing files.")
    sync_apply_mode.add_argument("--yes", action="store_true", help="Actually apply supported pull actions and/or push local snapshot changes.")
    sync_apply.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    sync_apply.set_defaults(func=cmd_sync_apply)

    adopt_base = subcommands.add_parser("adopt-base", help="Write a stable base record when local and remote hashes already match.")
    adopt_base.add_argument("--local-root", required=True, help="Local installed skill root to scan.")
    adopt_base.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    adopt_base.add_argument("--out", required=True, help="Stable base record path to write when --yes is set.")
    adopt_base.add_argument("--last-applied-record", help="Optional existing base/apply record.")
    adopt_base.add_argument("--prefix", default="", help="Remote path prefix recorded in the base record.")
    adopt_base_mode = adopt_base.add_mutually_exclusive_group(required=True)
    adopt_base_mode.add_argument("--dry-run", action="store_true", help="Validate adoption without writing a base record.")
    adopt_base_mode.add_argument("--yes", action="store_true", help="Write the base record when adoption is safe.")
    adopt_base.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    adopt_base.set_defaults(func=cmd_adopt_base)

    conflict_package = subcommands.add_parser("conflict-package", help="Materialize local/remote/base conflict packages for review.")
    conflict_package.add_argument("--local-root", required=True, help="Local installed skill root to scan.")
    conflict_package.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    conflict_package.add_argument("--last-applied-record", help="Optional .apply-record.json or base record used as the common ancestor.")
    conflict_package.add_argument("--out", required=True, help="Output directory for conflict packages.")
    conflict_package.add_argument("--fail-on-empty", action="store_true", help="Exit non-zero when no conflicts are found.")
    conflict_package.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    conflict_package.set_defaults(func=cmd_conflict_package)

    tombstone = subcommands.add_parser("tombstone", help="Materialize non-destructive delete tombstones for one-sided deletes.")
    tombstone.add_argument("--local-root", required=True, help="Local installed skill root to scan.")
    tombstone.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    tombstone.add_argument("--last-applied-record", required=True, help=".apply-record.json or base record used as the common ancestor.")
    tombstone.add_argument("--out", required=True, help="Output directory for tombstone records.")
    tombstone.add_argument("--fail-on-empty", action="store_true", help="Exit non-zero when no one-sided deletes are found.")
    tombstone.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    tombstone.set_defaults(func=cmd_tombstone)

    blocked_report = subcommands.add_parser("blocked-report", help="Write a JSON/Markdown review report for blocked sync-plan items.")
    blocked_report.add_argument("--local-root", required=True, help="Local installed skill root to scan.")
    blocked_report.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    blocked_report.add_argument("--last-applied-record", help="Optional .apply-record.json or base record used as the common ancestor.")
    blocked_report.add_argument("--allow-new", action="store_true", help="Evaluate blocked items with new skills allowed.")
    blocked_report.add_argument("--allow-delete", action="store_true", help="Evaluate blocked items with delete/deprecate review planned.")
    add_writer_policy_arg(blocked_report)
    blocked_report.add_argument("--out", required=True, help="Output directory for blocked-report.json and blocked-report.md.")
    blocked_report.add_argument("--fail-on-empty", action="store_true", help="Exit non-zero when no blocked items are found.")
    blocked_report.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    blocked_report.set_defaults(func=cmd_blocked_report)

    approved_push = subcommands.add_parser("approved-push", help="Save explicitly approved blocked local push items to the remote.")
    approved_push.add_argument("--local-root", required=True, help="Local installed skill root to scan.")
    approved_push.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json.")
    approved_push.add_argument("--last-applied-record", help="Optional .apply-record.json or base record used as the common ancestor.")
    approved_push.add_argument("--blocked-report", required=True, help="blocked-report.json generated by blocked-report, sync-cycle, or sync-daemon.")
    approved_push.add_argument("--skill-id", action="append", required=True, help="Blocked local skill id approved for this push. Repeat for multiple skills.")
    approved_push.add_argument("--allow-new", action="store_true", help="Allow approved local_new items to publish as push_new.")
    approved_push.add_argument("--allow-conflict-local-wins", action="store_true", help="Allow selected conflict items to publish the current local version after stale-hash validation.")
    approved_push.add_argument("--base-record-out", help="Stable base record path to write after a successful approved push.")
    approved_push.add_argument("--out", required=True, help="Output directory for approved-push preview/record files.")
    add_common_remote_args(approved_push)
    approved_push_mode = approved_push.add_mutually_exclusive_group(required=True)
    approved_push_mode.add_argument("--dry-run", action="store_true", help="Validate approval and write a preview without uploading.")
    approved_push_mode.add_argument("--yes", action="store_true", help="Upload approved local changes and write the new base record.")
    approved_push.set_defaults(func=cmd_approved_push)

    reconcile_report = subcommands.add_parser("reconcile-report", help="Build a multi-writer adoption/reconcile report.")
    reconcile_source = reconcile_report.add_mutually_exclusive_group(required=True)
    reconcile_source.add_argument("--local-root", help="Local installed skill root to scan.")
    reconcile_source.add_argument("--local-inventory", help="Inventory JSON produced by scan --include-files or remote-inventory-py36.py.")
    reconcile_report.add_argument("--remote-snapshot", required=True, help="Local remote snapshot/cache directory with index.json and archives.")
    reconcile_report.add_argument("--previous-local-inventory", help="Previous inventory JSON for drift detection.")
    reconcile_report.add_argument("--label", help="Optional report label.")
    reconcile_report.add_argument("--out", help="Optional output directory for reconcile-report.json and reconcile-report.md.")
    reconcile_report.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    reconcile_report.set_defaults(func=cmd_reconcile_report)

    sync_cycle = subcommands.add_parser("sync-cycle", help="Run one safe pull-plan-apply cycle against a remote snapshot.")
    sync_cycle.add_argument("--local-root", help="Local installed skill root to scan and update.")
    sync_cycle.add_argument("--target", default="cc-switch-global", choices=APPLY_TARGETS, help="Apply target adapter.")
    sync_cycle.add_argument("--project-root", help="Project root for codex-project; defaults local root to <project-root>/skills.")
    sync_cycle_remote = sync_cycle.add_mutually_exclusive_group(required=True)
    sync_cycle_remote.add_argument("--remote", help="Remote URL. Supports file:// for tests and http(s) WebDAV.")
    sync_cycle_remote.add_argument("--webdav-config", action="store_true", help="Use WebDAV settings from the sidecar config (see config-init); falls back to ~/.cc-switch/settings.json while no config exists.")
    sync_cycle_remote.add_argument("--cc-switch-webdav", action="store_true", help="Legacy: always read WebDAV settings from ~/.cc-switch/settings.json.")
    sync_cycle.add_argument("--prefix", default="", help="Remote path prefix under the remote URL.")
    sync_cycle.add_argument("--username-env", default="SKILL_SYNC_WEBDAV_USER", help="Environment variable containing WebDAV username.")
    sync_cycle.add_argument("--password-env", default="SKILL_SYNC_WEBDAV_PASSWORD", help="Environment variable containing WebDAV password.")
    sync_cycle.add_argument("--cache-dir", required=True, help="Local cache directory for the downloaded remote snapshot.")
    sync_cycle.add_argument("--work-dir", required=True, help="Local work directory for conflict packages and tombstones.")
    sync_cycle.add_argument("--last-applied-record", help="Optional .apply-record.json used as the base version.")
    sync_cycle.add_argument("--allow-new", action="store_true", help="Allow new local/remote skills to be pushed or pulled.")
    sync_cycle.add_argument("--allow-delete", action="store_true", help="Plan deletions as tombstones; delete execution is not automatic.")
    add_writer_policy_arg(sync_cycle)
    sync_cycle_mode = sync_cycle.add_mutually_exclusive_group(required=True)
    sync_cycle_mode.add_argument("--dry-run", action="store_true", help="Download and plan without changing local or remote skill contents.")
    sync_cycle_mode.add_argument("--yes", action="store_true", help="Apply supported pull/push actions when the plan is safe.")
    sync_cycle.add_argument("--fail-on-blocked", action="store_true", help="Exit non-zero when the cycle is blocked.")
    sync_cycle.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    sync_cycle.set_defaults(func=cmd_sync_cycle)

    sync_daemon = subcommands.add_parser("sync-daemon", help="Run repeated safe sync-cycle passes against a remote snapshot.")
    sync_daemon.add_argument("--local-root", help="Local installed skill root to scan and update.")
    sync_daemon.add_argument("--target", default="cc-switch-global", choices=APPLY_TARGETS, help="Apply target adapter.")
    sync_daemon.add_argument("--project-root", help="Project root for codex-project; defaults local root to <project-root>/skills.")
    sync_daemon_remote = sync_daemon.add_mutually_exclusive_group(required=True)
    sync_daemon_remote.add_argument("--remote", help="Remote URL. Supports file:// for tests and http(s) WebDAV.")
    sync_daemon_remote.add_argument("--webdav-config", action="store_true", help="Use WebDAV settings from the sidecar config (see config-init); falls back to ~/.cc-switch/settings.json while no config exists.")
    sync_daemon_remote.add_argument("--cc-switch-webdav", action="store_true", help="Legacy: always read WebDAV settings from ~/.cc-switch/settings.json.")
    sync_daemon.add_argument("--prefix", default="", help="Remote path prefix under the remote URL.")
    sync_daemon.add_argument("--username-env", default="SKILL_SYNC_WEBDAV_USER", help="Environment variable containing WebDAV username.")
    sync_daemon.add_argument("--password-env", default="SKILL_SYNC_WEBDAV_PASSWORD", help="Environment variable containing WebDAV password.")
    sync_daemon.add_argument("--cache-dir", required=True, help="Local cache directory for the downloaded remote snapshot.")
    sync_daemon.add_argument("--work-dir", required=True, help="Local work directory for conflict packages and tombstones.")
    sync_daemon.add_argument("--last-applied-record", help="Optional .apply-record.json used as the base version.")
    sync_daemon.add_argument("--allow-new", action="store_true", help="Allow new local/remote skills to be pushed or pulled.")
    sync_daemon.add_argument("--allow-delete", action="store_true", help="Plan deletions as tombstones; delete execution is not automatic.")
    add_writer_policy_arg(sync_daemon)
    sync_daemon.add_argument("--interval-seconds", type=float, default=300.0, help="Seconds to sleep between cycles.")
    sync_daemon.add_argument("--max-cycles", type=int, help="Stop after this many cycles; omit for continuous daemon mode.")
    sync_daemon.add_argument("--continue-on-blocked", action="store_true", help="Keep polling when a cycle is blocked.")
    sync_daemon.add_argument("--state-file", help="Write latest daemon status JSON to this path after every cycle.")
    sync_daemon.add_argument("--base-record-file", help="Copy each successful apply/push base record to this stable path for future cycles.")
    sync_daemon.add_argument("--fanout", action="store_true", help="After each cycle, place the local root into tools (see fanout) when it changed, hourly, or after a failed run. With --dry-run only plans.")
    sync_daemon.add_argument("--fanout-interval-seconds", type=float, default=3600.0, help="Re-run fanout at least this often even if the local root did not change.")
    sync_daemon_mode = sync_daemon.add_mutually_exclusive_group(required=True)
    sync_daemon_mode.add_argument("--dry-run", action="store_true", help="Poll and plan without changing local or remote skill contents.")
    sync_daemon_mode.add_argument("--yes", action="store_true", help="Apply supported pull/push actions when each cycle is safe.")
    sync_daemon.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    sync_daemon.set_defaults(func=cmd_sync_daemon)

    return parser


def add_common_scan_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--root",
        action="append",
        help="Skill root to scan. Use source=/path to name a source. May be passed multiple times.",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")


def add_common_remote_args(parser: argparse.ArgumentParser) -> None:
    remote_group = parser.add_mutually_exclusive_group(required=True)
    remote_group.add_argument("--remote", help="Remote URL. Supports file:// for tests and http(s) WebDAV.")
    remote_group.add_argument("--webdav-config", action="store_true", help="Use WebDAV settings from the sidecar config (see config-init); falls back to ~/.cc-switch/settings.json while no config exists.")
    remote_group.add_argument("--cc-switch-webdav", action="store_true", help="Legacy: always read WebDAV settings from ~/.cc-switch/settings.json.")
    parser.add_argument("--prefix", default="", help="Remote path prefix under the remote URL.")
    parser.add_argument("--username-env", default="SKILL_SYNC_WEBDAV_USER", help="Environment variable containing WebDAV username.")
    parser.add_argument("--password-env", default="SKILL_SYNC_WEBDAV_PASSWORD", help="Environment variable containing WebDAV password.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")


def add_writer_policy_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--writer-policy",
        choices=WRITER_POLICIES,
        default="push-pull",
        help="Restrict automatic sync direction. Default preserves existing push/pull behavior.",
    )


def cmd_scan(args: argparse.Namespace) -> int:
    summary = scan_roots(args.root)
    if args.json:
        print(json.dumps(summary.to_dict(include_files=args.include_files), ensure_ascii=False, indent=2))
        return 0

    print(f"skills: {len(summary.skills)}")
    for skill in summary.skills:
        print(f"{skill.source}\t{skill.risk_level}\t{skill.skill_id}\t{skill.path}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    summary = scan_roots(args.root)
    data = summary.to_dict()
    tool_status: list[dict] = []
    if args.tool_summary:
        tool_roots = None
        if args.tool_root:
            parsed: list[tuple[str, str, tuple[Path, ...], str]] = []
            for raw in args.tool_root:
                if "=" not in raw:
                    print(f"status failed: --tool-root must be tool-id=/path, got: {raw}", file=sys.stderr)
                    return 2
                tool_id, raw_path = raw.split("=", 1)
                tool_id = tool_id.strip()
                raw_path = raw_path.strip()
                if not tool_id or not raw_path:
                    print(f"status failed: --tool-root must be tool-id=/path, got: {raw}", file=sys.stderr)
                    return 2
                parsed.append((tool_id, tool_id, (Path(raw_path).expanduser(),), tool_id))
            tool_roots = tuple(parsed)
        try:
            tool_status = build_device_tool_status(tool_roots)
        except OSError as exc:
            print(f"status failed: build tool summary: {exc}", file=sys.stderr)
            return 2
    if args.json:
        payload = {key: data[key] for key in ("total", "by_source", "by_risk", "duplicates")}
        if args.tool_summary:
            payload["tools"] = tool_status
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"total: {data['total']}")
    print("by_source:")
    for source, count in data["by_source"].items():
        print(f"  {source}: {count}")
    print("by_risk:")
    for risk, count in data["by_risk"].items():
        print(f"  {risk}: {count}")
    duplicates = data["duplicates"]
    print(f"duplicates: {len(duplicates)}")
    for skill_id, count in duplicates.items():
        print(f"  {skill_id}: {count}")
    if args.tool_summary:
        print("tools:")
        for item in tool_status:
            skill_ids = ", ".join(
                skill["skill_id"] for skill in item.get("skill_items", []) if isinstance(skill.get("skill_id"), str)
            )
            if len(skill_ids) > 200:
                skill_ids = skill_ids[:200] + " ..."
            print(f"  {item['id']}: state={item['state']} installed={item['installed']} skills={item['skills']}")
            print(f"    name: {item['name']}")
            print(f"    roots: {', '.join(item['roots'])}")
            if skill_ids:
                print(f"    skill_ids: {skill_ids}")
    return 0


def cmd_ops_status(args: argparse.Namespace) -> int:
    status = build_ops_status(
        Path(args.local_root),
        Path(args.remote_snapshot),
        base_record=Path(args.base_record) if args.base_record else None,
        state_file=Path(args.state_file) if args.state_file else None,
        blocked_report=Path(args.blocked_report) if args.blocked_report else None,
        openclaw_reconcile_report=Path(args.openclaw_reconcile_report) if args.openclaw_reconcile_report else None,
        openclaw_reconcile_root=Path(args.openclaw_reconcile_root) if args.openclaw_reconcile_root else None,
        allow_new=args.allow_new,
        allow_delete=args.allow_delete,
        writer_policy=args.writer_policy,
    )
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print(render_ops_status_text(status))

    sync_plan = status.get("sync_plan")
    blocked = isinstance(sync_plan, dict) and sync_plan.get("blocked", 0)
    openclaw_gate = status.get("openclaw_gate")
    openclaw_blocked = isinstance(openclaw_gate, dict) and openclaw_gate.get("available") and not openclaw_gate.get("ok", True)
    if args.fail_on_error and status.get("error_count", 0):
        return 2
    if args.fail_on_blocked and (blocked or openclaw_blocked):
        return 3
    return 0


def cmd_publish_peer_status(args: argparse.Namespace) -> int:
    try:
        remote = open_remote_from_args(args)
    except (RemoteError, SystemExit) as exc:
        print(f"publish-peer-status failed: {exc}", file=sys.stderr)
        return 2

    identity = local_device_identity()
    peer_id = args.peer_id or identity["device_id"]
    peer_name = args.peer_name or (identity["device_name"] if peer_id == identity["device_id"] else None)
    try:
        tool_roots = parse_device_tool_roots(args.tool_root)
        if getattr(args, "managed_local_tools", False):
            if args.tool_root:
                raise ValueError("--managed-local-tools cannot be combined with --tool-root")
            tool_roots = managed_tool_roots()
        tool_plugin_manifests = parse_tool_plugin_manifests(args.tool_plugin_manifest)
    except ValueError as exc:
        print(f"publish-peer-status failed: {exc}", file=sys.stderr)
        return 2

    if args.status_file:
        try:
            status = json.loads(Path(args.status_file).expanduser().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"publish-peer-status failed: {exc}", file=sys.stderr)
            return 2
        if not isinstance(status, dict):
            print("publish-peer-status failed: --status-file must contain a JSON object", file=sys.stderr)
            return 2
        peer_id = args.peer_id or str(status.get("peer_id") or status.get("id") or peer_id)
    elif args.status_only:
        status = build_observer_peer_status()
    else:
        status = build_ops_status(
            Path(args.local_root),
            Path(args.remote_snapshot),
            base_record=Path(args.base_record) if args.base_record else None,
            state_file=Path(args.state_file) if args.state_file else None,
            blocked_report=Path(args.blocked_report) if args.blocked_report else None,
            openclaw_reconcile_report=Path(args.openclaw_reconcile_report) if args.openclaw_reconcile_report else None,
            openclaw_reconcile_root=Path(args.openclaw_reconcile_root) if args.openclaw_reconcile_root else None,
            allow_new=args.allow_new,
            allow_delete=args.allow_delete,
            writer_policy=args.writer_policy,
        )
    payload = dict(status)
    if not args.status_file:
        payload.update(
            {
                "peer_status_version": 1,
                "device": build_device_status(peer_id, name=peer_name),
                "capabilities": build_peer_capabilities(
                    sync_status=not args.status_only,
                    blocked_report=not args.status_only,
                ),
                "tools": build_device_tool_status(tool_roots, plugin_manifests=tool_plugin_manifests),
            }
        )
        if getattr(args, "managed_local_tools", False):
            registry = get_tool_registry()
            payload["tool_registry"] = {"version": 1, "revision": registry["revision"], "registered_ids": [entry["id"] for entry in registry["tools"] if entry["registered"]]}
            for tool in payload["tools"]:
                tool["managed"] = tool["id"] != "sidecar"
        if peer_id == "mac":
            legacy_report = build_legacy_skillshub_peer_report(
                Path(args.legacy_skillshub_root),
                Path(args.remote_snapshot),
            )
            payload["legacy_skillshub"] = legacy_report
            report_path = Path(args.legacy_skillshub_report_file).expanduser()
            try:
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(json.dumps(legacy_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except OSError:
                # The WebDAV payload remains valid even when the local dashboard cache cannot be refreshed.
                pass
    payload.update(
        {
            "record_type": "skill-sync-peer-status",
            "peer_id": peer_id,
            "published_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    remote_path = join_remote_path(args.prefix, args.status_path)
    parent = str(Path(remote_path).parent).replace("\\", "/")
    if parent and parent != ".":
        remote.ensure_dir(parent)
    remote.put_bytes(remote_path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    result = {
        "ok": True,
        "record_type": "skill-sync-peer-status-publish-result",
        "peer_id": peer_id,
        "path": remote_path,
        "health": payload.get("health"),
        "snapshot_id": payload.get("remote_snapshot", {}).get("snapshot_id") if isinstance(payload.get("remote_snapshot"), dict) else None,
        "blocked": payload.get("sync_plan", {}).get("blocked") if isinstance(payload.get("sync_plan"), dict) else None,
        "peer_status_version": payload.get("peer_status_version"),
        "tools": len(payload.get("tools", [])) if isinstance(payload.get("tools"), list) else None,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("peer_status_published=true")
        print(f"peer_id={result['peer_id']}")
        print(f"path={result['path']}")
        print(f"health={result['health']}")
        print(f"snapshot_id={result['snapshot_id']}")
        print(f"blocked={result['blocked']}")
        print(f"peer_status_version={result['peer_status_version']}")
        print(f"tools={result['tools']}")
    return 0


def build_observer_peer_status() -> dict:
    """Status for an Agent that can observe a local tool but must not sync it."""
    return {
        "ok": True,
        "health": "green",
        "mode": "peer-observer",
        "writer_policy": "status-only",
        "remote_snapshot": {"ok": True, "state": "not_applicable"},
        "sync_plan": {
            "writer_policy": "status-only",
            "total": 0,
            "allowed": 0,
            "blocked": 0,
            "safe_to_apply": False,
            "blocked_items": [],
        },
        "blocked_report": {"ok": True, "total": 0, "items": []},
        "daemon_state": {"ok": True, "status": "observer", "daemon_status": "running", "writer_policy": "status-only"},
        "error_count": 0,
    }


def cmd_dashboard(args: argparse.Namespace) -> int:
    try:
        peer_status_files = parse_peer_status_files(args.peer_status)
    except ValueError as exc:
        print(f"dashboard failed: {exc}", file=sys.stderr)
        return 2
    config = DashboardConfig(
        local_root=Path(args.local_root),
        remote_snapshot=Path(args.remote_snapshot),
        base_record=Path(args.base_record) if args.base_record else None,
        state_file=Path(args.state_file) if args.state_file else None,
        blocked_report=Path(args.blocked_report) if args.blocked_report else None,
        openclaw_reconcile_report=Path(args.openclaw_reconcile_report) if args.openclaw_reconcile_report else None,
        openclaw_reconcile_root=Path(args.openclaw_reconcile_root) if args.openclaw_reconcile_root else None,
        allow_new=args.allow_new,
        allow_delete=args.allow_delete,
        writer_policy=args.writer_policy,
        peer_status_files=peer_status_files,
        legacy_skillshub_report_file=Path(args.legacy_skillshub_report_file) if args.legacy_skillshub_report_file else None,
    )
    serve_dashboard(args.host, args.port, config)
    return 0


def cmd_gateway(args: argparse.Namespace) -> int:
    try:
        peer_status_files = parse_peer_status_files(args.peer_status)
        remote_peer_status_paths = parse_remote_peer_status_paths(args.remote_peer_status)
    except ValueError as exc:
        print(f"gateway failed: {exc}", file=sys.stderr)
        return 2
    try:
        remote = open_remote_from_args(args)
    except (RemoteError, SystemExit) as exc:
        print(f"gateway failed: {exc}", file=sys.stderr)
        return 2
    config = GatewayConfig(
        remote=remote,
        remote_prefix=args.prefix,
        cache_dir=Path(args.cache_dir),
        refresh_interval_seconds=args.refresh_interval_seconds,
        peer_status_files=peer_status_files,
        remote_peer_status_paths=remote_peer_status_paths,
    )
    serve_gateway(args.host, args.port, config)
    return 0


def cmd_operator_executor(args: argparse.Namespace) -> int:
    serve_operator_executor(
        args.host,
        args.port,
        Path(args.repo_root).expanduser(),
        allow_publish=args.allow_publish,
        allow_local_writes=args.allow_local_writes,
    )
    return 0


def cmd_local_skill_analyze(args: argparse.Namespace) -> int:
    try:
        result = analyze_local_skill(Path(args.path), tool_ids=args.tool)
    except LocalSkillError as exc:
        print(f"local-skill-analyze failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"skill: {result['skill_id']}")
        print(f"scope: {result['scope']}")
        print(f"manifest: {result['manifest_source']}")
        print(f"risk: {result['risk']['level']}")
        print(result["operator_action"])
        for item in result["tools"]:
            print(f"{item['tool_id']}: {item['action']} -> {item['target_path']}")
    return 0


def cmd_local_skill_install(args: argparse.Namespace) -> int:
    release = _code_release(CODE_ROOT)
    if release is None:
        code_label = f"development checkout {CODE_ROOT}"
    else:
        code_label = f"release {str(release.get('commit') or '?')[:12]} at {CODE_ROOT}"
    if args.yes and release is None and not args.allow_dev_tree:
        print(
            f"local-skill-install refused: running from a {code_label}, not an installed release.\n"
            "Tool target paths come from this code, and a stale checkout writes to the wrong places.\n"
            "Run it from ~/.local/share/skill-sync-sidecar/current (PYTHONPATH=src), "
            "or pass --allow-dev-tree if this checkout is intentional.",
            file=sys.stderr,
        )
        return 2
    if not args.json:
        print(f"code: {code_label}")
    try:
        result = install_local_skill(
            Path(args.path),
            tool_ids=args.tool,
            yes=args.yes,
            allow_local_writes=args.yes,
        )
    except LocalSkillError as exc:
        print(f"local-skill-install failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"mode: {result['mode']}")
        print(f"skill: {result['skill_id']}")
        print(f"will_write: {result['summary'].get('will_write', 0)}")
        for item in result["items"]:
            status = "done" if item.get("executed") else "plan"
            print(f"{status}\t{item['tool_id']}\t{item['action']}\t{item['target_path']}")
        if result.get("record_path"):
            print(f"record: {result['record_path']}")
    return 0


def cmd_local_skill_publish(args: argparse.Namespace) -> int:
    try:
        if args.yes:
            guard_http_upload(args)
        remote = open_remote_from_args(args)
        from .local_skill import check_publication_policy
        analysis = analyze_local_skill(Path(args.path))
        check_publication_policy(analysis, args.adopt_marketplace)
        result = publish_local_skill(
            Path(args.local_root).expanduser(),
            Path(args.remote_snapshot).expanduser(),
            str(analysis["skill_id"]),
            remote,
            adopt_marketplace=args.adopt_marketplace,
            remote_prefix=args.prefix,
            last_applied_record=Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
            base_record_out=Path(args.base_record_out).expanduser() if args.base_record_out else None,
            yes=args.yes,
        )
    except (LocalSkillError, RemoteError, SystemExit) as exc:
        print(f"local-skill-publish failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"mode: {result['mode']}")
        print(f"skill: {result['skill_id']}")
        print(f"safe_to_push: {result.get('safe_to_push')}")
        print(f"uploaded_files: {result.get('uploaded_files')}")
        print(f"snapshot_id: {result.get('snapshot_id')}")
        if result.get("base_record_path"):
            print(f"base_record: {result['base_record_path']}")
    return 0


def cmd_legacy_skillshub_migration(args: argparse.Namespace) -> int:
    try:
        if args.dry_run:
            result = build_legacy_skillshub_migration_preview(
                Path(args.legacy_root),
                Path(args.remote_snapshot),
            )
        else:
            result = execute_legacy_skillshub_migration(
                Path(args.legacy_root),
                Path(args.remote_snapshot),
                args.skill_id,
                record_out=Path(args.record_out) if args.record_out else None,
                yes=True,
                allow_local_writes=True,
            )
    except LegacySkillshubMigrationError as exc:
        print(f"legacy-skillshub-migration failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        summary = result.get("summary") or {}
        print(result.get("operator_action") or "legacy Skillshub migration preview")
        print(f"legacy_skills={summary.get('legacy_skills', 0)}")
        print(f"central_missing={summary.get('central_missing', 0)}")
        print(f"central_changed={summary.get('central_changed', 0)}")
        print(f"detachable_links={summary.get('detachable_links', 0)}")
        if result.get("record_path"):
            print(f"record={result['record_path']}")
    return 0


def cmd_legacy_skillshub_migration_rollback(args: argparse.Namespace) -> int:
    if not args.yes:
        print("legacy-skillshub-migration-rollback requires --yes", file=sys.stderr)
        return 2
    try:
        result = rollback_legacy_skillshub_migration(Path(args.record))
    except LegacySkillshubMigrationError as exc:
        print(f"legacy-skillshub-migration-rollback failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"rolled_back={result.get('total', 0)}")
        print(f"rollback_record={result.get('rollback_record_path')}")
    return 0


def cmd_monitor_summary(args: argparse.Namespace) -> int:
    report = monitor_once(
        args.url,
        timeout_seconds=args.timeout_seconds,
        stale_after_seconds=args.stale_after_seconds,
        min_canonical_total=args.min_canonical_total,
        summary_file=args.summary_file,
        fetch_retries=args.fetch_retries,
        fetch_retry_backoff_seconds=args.fetch_retry_backoff_seconds,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.brief:
        print(render_monitor_brief(report))
    else:
        print(render_monitor_report(report))
    if args.fail_on_alert and report.get("alerts"):
        return 3
    return 0 if report.get("record_type") == "skill-sync-monitor-report" else 2


def cmd_monitor_loop(args: argparse.Namespace) -> int:
    report = run_monitor_loop(
        args.url,
        Path(args.out_dir),
        interval_seconds=args.interval_seconds,
        timeout_seconds=args.timeout_seconds,
        stale_after_seconds=args.stale_after_seconds,
        min_canonical_total=args.min_canonical_total,
        summary_file=args.summary_file,
        max_iterations=args.max_iterations,
        print_status=not args.json,
        fetch_retries=args.fetch_retries,
        fetch_retry_backoff_seconds=args.fetch_retry_backoff_seconds,
        fetch_failure_alert_threshold=args.fetch_failure_alert_threshold,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_tool_projection(args: argparse.Namespace) -> int:
    try:
        adapters = [parse_tool_adapter_spec(value) for value in args.tool] if args.tool else None
        projection = build_tool_projection(Path(args.snapshot_dir), adapters=adapters)
    except (ProjectionError, ValueError) as exc:
        print(f"tool-projection failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(projection, ensure_ascii=False, indent=2))
    else:
        print(f"snapshot: {projection.get('snapshot_id')}")
        print(f"canonical_total: {projection.get('canonical_total')}")
        for tool in projection["tools"]:
            summary = tool["summary"]
            print(
                "{}: installed={} targeted={} missing={} drift={} not_targeted={} unsupported_scope={} blocked_error={} extra_local={}".format(
                    tool["name"],
                    tool["installed_total"],
                    tool["canonical_targeted"],
                    summary.get("missing", 0),
                    summary.get("drift", 0),
                    summary.get("not_targeted", 0),
                    summary.get("unsupported_scope", 0),
                    summary.get("blocked_error", 0),
                    len(tool["extra_local"]),
                )
            )
    return 0


def cmd_hub_import_diagnosis(args: argparse.Namespace) -> int:
    try:
        source_roots = [parse_hub_source_spec(value) for value in args.source_root] if args.source_root else None
        diagnosis = build_hub_import_diagnosis(
            Path(args.hub_root),
            source_roots=source_roots,
            canonical_snapshot=Path(args.canonical_snapshot).expanduser() if args.canonical_snapshot else None,
        )
    except (HubImportDiagnosisError, ValueError) as exc:
        print(f"hub-import-diagnosis failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(diagnosis, ensure_ascii=False, indent=2))
    else:
        print(render_hub_import_diagnosis_text(diagnosis))
    return 0


def cmd_hub_import_preview(args: argparse.Namespace) -> int:
    try:
        source_roots = [parse_hub_source_spec(value) for value in args.source_root] if args.source_root else None
        package = build_hub_import_preview_package(
            Path(args.hub_root),
            source_roots=source_roots,
            out_dir=Path(args.out),
            max_diff_lines=max(1, args.max_diff_lines),
            canonical_snapshot=Path(args.canonical_snapshot).expanduser() if args.canonical_snapshot else None,
        )
    except (HubImportDiagnosisError, ValueError, OSError) as exc:
        print(f"hub-import-preview failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(package, ensure_ascii=False, indent=2))
    else:
        print(render_hub_import_preview_text(package))
    return 0


def cmd_hub_import_apply(args: argparse.Namespace) -> int:
    try:
        result = execute_hub_import_apply(
            Path(args.preview),
            yes=args.yes,
            out_dir=Path(args.out) if args.out else None,
        )
    except (HubImportApplyError, OSError, ValueError) as exc:
        print(f"hub-import-apply failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_hub_import_apply_text(result))
    return 0


def parse_peer_status_files(values: Sequence[str]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"--peer-status must be id=/path/status.json: {value}")
        peer_id, raw_path = value.split("=", 1)
        peer_id = peer_id.strip()
        raw_path = raw_path.strip()
        if not peer_id or not raw_path:
            raise ValueError(f"--peer-status must be id=/path/status.json: {value}")
        result[peer_id] = Path(raw_path).expanduser()
    return result


def parse_device_tool_roots(values: Sequence[str]):
    if not values:
        return None
    roots: dict[str, list[Path]] = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"--tool-root must be TOOL_ID=PATH: {value}")
        tool_id, raw_path = value.split("=", 1)
        tool_id = tool_id.strip()
        raw_path = raw_path.strip()
        if not tool_id or not raw_path:
            raise ValueError(f"--tool-root must be TOOL_ID=PATH: {value}")
        roots.setdefault(tool_id, []).append(Path(raw_path).expanduser())
    return select_device_tool_roots(roots)


def parse_tool_plugin_manifests(values: Sequence[str]) -> dict[str, Path]:
    manifests: dict[str, Path] = {}
    known_tools = {tool_id for tool_id, _name, _roots, _role in DEFAULT_TOOL_ROOTS}
    for value in values:
        if "=" not in value:
            raise ValueError(f"--tool-plugin-manifest must be TOOL_ID=PATH: {value}")
        tool_id, raw_path = value.split("=", 1)
        tool_id = tool_id.strip()
        raw_path = raw_path.strip()
        if not tool_id or not raw_path:
            raise ValueError(f"--tool-plugin-manifest must be TOOL_ID=PATH: {value}")
        if tool_id not in known_tools:
            raise ValueError(f"unknown tool id for --tool-plugin-manifest: {tool_id}")
        if tool_id in manifests:
            raise ValueError(f"duplicate --tool-plugin-manifest for tool: {tool_id}")
        manifests[tool_id] = Path(raw_path).expanduser()
    return manifests


def parse_remote_peer_status_paths(values: Sequence[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"--remote-peer-status must be id=path/status.json: {value}")
        peer_id, raw_path = value.split("=", 1)
        peer_id = peer_id.strip()
        raw_path = raw_path.strip().lstrip("/")
        if not peer_id or not raw_path:
            raise ValueError(f"--remote-peer-status must be id=path/status.json: {value}")
        result[peer_id] = raw_path
    return result


def cmd_openclaw_gate(args: argparse.Namespace) -> int:
    gate = build_openclaw_gate(
        report_path=Path(args.report) if args.report else None,
        report_root=Path(args.report_root) if args.report_root else None,
        require_complete=args.require_complete,
    )
    if args.json:
        print(json.dumps(gate, ensure_ascii=False, indent=2))
    else:
        print(render_openclaw_gate_text(gate))
    if args.fail_on_blocked and not gate.get("ok"):
        return 3
    return 0


def _read_skill_text(skill_md: Path) -> str:
    try:
        return skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def cmd_doctor(args: argparse.Namespace) -> int:
    summary = scan_roots(args.root)
    data = summary.to_dict()
    warning_count = 0
    error_count = 0

    suggestions = []
    if args.suggest_external_references:
        for skill in summary.skills:
            if not skill.manifest_path:
                continue

            try:
                manifest_text = skill.manifest_path.read_text(encoding="utf-8", errors="replace")
                manifest = json.loads(manifest_text)
                if not isinstance(manifest, dict):
                    manifest = {}
            except (OSError, json.JSONDecodeError):
                manifest = {}

            missing = collect_missing_referenced_package_files(skill.path, manifest, _read_skill_text(skill.skill_md))
            if not missing:
                continue
            suggestion = sorted(set(missing))
            suggestions.append(
                {
                    "skill_id": skill.skill_id,
                    "manifest_path": str(skill.manifest_path),
                    "missing_references": suggestion,
                }
            )

    if args.json:
        payload = dict(data)
        if args.suggest_external_references:
            payload["external_reference_suggestions"] = suggestions
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"checked: {data['total']} skills")
        for skill in summary.skills:
            if not skill.issues:
                continue
            print(f"\n{skill.source}/{skill.skill_id}")
            print(f"  path: {skill.path}")
            for issue in skill.issues:
                print(f"  [{issue.severity}] {issue.code}: {issue.message}")
                if issue.path:
                    print(f"    {issue.path}")

        if args.suggest_external_references:
            if suggestions:
                print("\nexternal_references suggestions")
            for suggestion in suggestions:
                print(f"\n{suggestion['skill_id']}")
                print(f"  manifest: {suggestion['manifest_path']}")
                refs = ", ".join(suggestion['missing_references'])
                print(f"  missing refs: {refs}")
                print(
                    f"  apply: add/update external_references: {json.dumps(suggestion['missing_references'], ensure_ascii=False)}"
                )

    for skill in summary.skills:
        for issue in skill.issues:
            if issue.severity == "error":
                error_count += 1
            elif issue.severity == "warning":
                warning_count += 1

    if error_count:
        return 2
    if warning_count and args.fail_on_warning:
        return 1
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    summary = scan_roots(args.root)
    index = write_snapshot(summary, Path(args.out), args.label)
    if args.json:
        print(json.dumps(index, ensure_ascii=False, indent=2))
    else:
        print(f"snapshot: {index['snapshot_id']}")
        print(f"skills: {index['total']}")
        print(f"out: {Path(args.out).resolve()}")
    return 0


def cmd_remote_status(args: argparse.Namespace) -> int:
    remote = open_remote_from_args(args)
    try:
        index_bytes = remote.get_bytes(_remote_index_path(args.prefix))
        index = json.loads(index_bytes.decode("utf-8"))
        payload = {
            "ok": True,
            "snapshot_id": index.get("snapshot_id"),
            "created_at": index.get("created_at"),
            "total": index.get("total"),
            "protocol_version": index.get("protocol_version"),
        }
    except RemoteError as exc:
        payload = {"ok": False, "error": str(exc)}

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif payload["ok"]:
        print(f"snapshot: {payload.get('snapshot_id')}")
        print(f"created_at: {payload.get('created_at')}")
        print(f"skills: {payload.get('total')}")
        print(f"protocol_version: {payload.get('protocol_version')}")
    else:
        print(f"remote unavailable: {payload['error']}", file=sys.stderr)
        return 2
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    snapshot_dir = Path(args.snapshot_dir)
    if not (snapshot_dir / "index.json").exists():
        print(f"snapshot directory has no index.json: {snapshot_dir}", file=sys.stderr)
        return 2

    plan = build_upload_plan(snapshot_dir)
    payload = {
        "dry_run": not args.yes,
        "files": len(plan.files),
        "bytes": plan.total_bytes,
        "remote": _remote_label(args),
        "prefix": args.prefix,
    }
    if not args.yes:
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("dry-run: no files uploaded")
            print(f"files: {payload['files']}")
            print(f"bytes: {payload['bytes']}")
            print(f"remote: {payload['remote']}")
            print("add --yes to upload")
        return 0

    guard_http_upload(args)
    remote = open_remote_from_args(args)
    try:
        upload_plan = upload_snapshot(snapshot_dir, remote, args.prefix)
    except RemoteError as exc:
        print(f"upload failed: {exc}", file=sys.stderr)
        return 2

    payload["dry_run"] = False
    payload["uploaded_files"] = len(upload_plan.files)
    payload["uploaded_bytes"] = upload_plan.total_bytes
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("upload complete")
        print(f"files: {payload['files']}")
        print(f"bytes: {payload['bytes']}")
        print(f"uploaded_files: {payload['uploaded_files']}")
        print(f"uploaded_bytes: {payload['uploaded_bytes']}")
        print(f"remote: {payload['remote']}")
    return 0


def cmd_pull_cache(args: argparse.Namespace) -> int:
    remote = open_remote_from_args(args)
    try:
        index = download_snapshot(remote, Path(args.out), args.prefix)
    except RemoteError as exc:
        print(f"pull-cache failed: {exc}", file=sys.stderr)
        return 2

    payload = {
        "snapshot_id": index.get("snapshot_id"),
        "created_at": index.get("created_at"),
        "total": index.get("total"),
        "out": str(Path(args.out).resolve()),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"snapshot: {payload['snapshot_id']}")
        print(f"skills: {payload['total']}")
        print(f"out: {payload['out']}")
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    diff = diff_snapshot_dirs(Path(args.left), Path(args.right))
    data = diff.to_dict()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    for key, value in data["summary"].items():
        print(f"{key}: {value}")
    for group in ("added", "removed", "changed", "risk_changed"):
        items = data[group]
        if items:
            print(f"{group}:")
            for item in items:
                print(f"  {item}")
    return 0


def cmd_stage(args: argparse.Namespace) -> int:
    try:
        stage_index = stage_snapshot(Path(args.snapshot_dir), Path(args.out), clean=args.clean)
    except StageError as exc:
        print(f"stage failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(stage_index, ensure_ascii=False, indent=2))
    else:
        print(f"snapshot: {stage_index['snapshot_id']}")
        print(f"skills: {stage_index['total']}")
        print(f"out: {Path(args.out).resolve() / str(stage_index['snapshot_id'])}")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    if args.yes and args.target in {"cc-switch-global", "mixed-scope-root", *TOOL_GLOBAL_TARGETS} and not args.target_root:
        print(f"real {args.target} apply requires explicit --target-root", file=sys.stderr)
        return 2
    if args.yes and args.target in TOOL_GLOBAL_TARGETS and not args.skill_id:
        print(f"real {args.target} apply requires at least one --skill-id allowlist entry", file=sys.stderr)
        return 2
    try:
        plan = build_apply_plan(
            Path(args.staged_dir),
            args.target,
            target_root=Path(args.target_root).expanduser() if args.target_root else None,
            project_root=Path(args.project_root).expanduser() if args.project_root else None,
            skill_ids=args.skill_id,
        )
    except ApplyPlanError as exc:
        print(f"apply plan failed: {exc}", file=sys.stderr)
        return 2

    if args.yes:
        try:
            result = execute_apply_plan(plan)
        except ApplyError as exc:
            print(f"apply failed: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"snapshot: {result['snapshot_id']}")
            print(f"target: {result['target']}")
            print(f"applied: {result['total_applied']}")
            print(f"skipped: {result['total_skipped']}")
            print(f"record: {result['record_path']}")
        return 0

    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        print(f"snapshot: {plan['snapshot_id']}")
        print(f"target: {plan['target']}")
        print(f"allowed: {plan['allowed']}")
        print(f"skipped: {plan['skipped']}")
        for item in plan["items"]:
            if item["allowed"]:
                print(f"install {item['key']} -> {item['target_path']}")
            else:
                print(f"skip {item['key']}: {item['reason']}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    if not args.yes:
        print("rollback requires --yes", file=sys.stderr)
        return 2
    try:
        result = rollback_apply_record(Path(args.record).expanduser())
    except ApplyError as exc:
        print(f"rollback failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"rolled_back: {result['total']}")
        print(f"record: {result['rollback_record_path']}")
    return 0


def cmd_sync_status(args: argparse.Namespace) -> int:
    try:
        status = build_sync_status(
            Path(args.local_root).expanduser(),
            Path(args.remote_snapshot).expanduser(),
            Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
        )
    except SyncStateError as exc:
        print(f"sync-status failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print(f"total: {status['total']}")
        print(f"conflicts: {status['summary'].get('conflict', 0)}")
        print("summary:")
        for action, count in status["summary"].items():
            print(f"  {action}: {count}")
        for item in status["items"]:
            if item["action"] in {"conflict", "pull", "push", "local_new", "remote_new", "local_deleted", "remote_deleted"}:
                print(f"{item['action']} {item['skill_id']}: {item['reason']}")
    if args.fail_on_conflict and status["has_conflicts"]:
        return 3
    return 0


def cmd_sync_plan(args: argparse.Namespace) -> int:
    try:
        status = build_sync_status(
            Path(args.local_root).expanduser(),
            Path(args.remote_snapshot).expanduser(),
            Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
        )
    except (SyncStateError, ValueError) as exc:
        print(f"sync-plan failed: {exc}", file=sys.stderr)
        return 2
    plan = build_sync_plan(status, allow_new=args.allow_new, allow_delete=args.allow_delete, writer_policy=args.writer_policy)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        print("dry-run: no files changed")
        print(f"total: {plan['total']}")
        print(f"writer_policy: {plan['writer_policy']}")
        print(f"allowed: {plan['allowed']}")
        print(f"blocked: {plan['blocked']}")
        print("summary:")
        for action, count in plan["summary"].items():
            print(f"  {action}: {count}")
        for item in plan["items"]:
            if item["plan_action"] != "noop":
                print(f"{item['plan_action']} {item['skill_id']}: {item['reason']}")
    if args.fail_on_blocked and plan["blocked"]:
        return 3
    return 0


def cmd_sync_apply(args: argparse.Namespace) -> int:
    try:
        local_root, backup_root = sync_apply_roots_from_args(args)
    except ValueError as exc:
        print(f"sync-apply failed: {exc}", file=sys.stderr)
        return 2
    remote_snapshot = Path(args.remote_snapshot).expanduser()
    last_applied = Path(args.last_applied_record).expanduser() if args.last_applied_record else None

    if args.dry_run:
        try:
            preview = build_sync_apply_preview(
                local_root,
                remote_snapshot,
                last_applied_record=last_applied,
                allow_new=args.allow_new,
                allow_delete=args.allow_delete,
                writer_policy=args.writer_policy,
                target=args.target,
            )
        except (SyncStateError, ValueError) as exc:
            print(f"sync-apply failed: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(preview, ensure_ascii=False, indent=2))
        else:
            print("dry-run: no files changed")
            print(f"mode: {preview['mode']}")
            print(f"total: {preview['total']}")
            print(f"executable: {preview['executable']}")
            print(f"blocked: {preview['blocked']}")
            print(f"unsupported: {preview['unsupported']}")
            for item in preview["items"]:
                if item["sync_apply_action"] != "none" or not item["sync_apply_supported"]:
                    print(f"{item['plan_action']} {item['skill_id']}: {item['sync_apply_reason']}")
        return 0 if preview["supported_to_apply"] else 3

    remote = None
    if args.remote or args.cc_switch_webdav or args.webdav_config:
        try:
            guard_http_upload(args)
            remote = open_remote_from_args(args)
        except (ConfigError, RemoteError, SystemExit) as exc:
            print(f"sync-apply failed: {exc}", file=sys.stderr)
            return 2

    try:
        result = execute_sync_apply(
            local_root,
            remote_snapshot,
            last_applied_record=last_applied,
            allow_new=args.allow_new,
            allow_delete=args.allow_delete,
            writer_policy=args.writer_policy,
            remote=remote,
            remote_prefix=args.prefix,
            target=args.target,
            backup_root=backup_root,
        )
    except (SyncStateError, SyncApplyError, StageError, ApplyError, ValueError) as exc:
        print(f"sync-apply failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"status: {result['status']}")
        print(f"mode: {result['mode']}")
        print(f"applied: {result['applied']}")
        print(f"uploaded: {result['uploaded']}")
        apply_result = result.get("apply_result")
        if apply_result:
            print(f"record: {apply_result['record_path']}")
        if result.get("base_record_path"):
            print(f"base_record: {result['base_record_path']}")
    return 0


def cmd_adopt_base(args: argparse.Namespace) -> int:
    local_root = Path(args.local_root).expanduser()
    remote_snapshot = Path(args.remote_snapshot).expanduser()
    last_applied = Path(args.last_applied_record).expanduser() if args.last_applied_record else None
    out = Path(args.out).expanduser()

    try:
        if args.dry_run:
            result = build_base_adoption_preview(local_root, remote_snapshot, last_applied)
        else:
            result = execute_base_adoption(
                local_root,
                remote_snapshot,
                out,
                last_applied_record=last_applied,
                remote_prefix=args.prefix,
            )
    except (SyncStateError, BaseAdoptionError) as exc:
        print(f"adopt-base failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"mode: {result['mode']}")
        print(f"safe_to_adopt: {result['safe_to_adopt']}")
        print(f"total: {result['total']}")
        print(f"adoptable: {result['adoptable']}")
        print(f"blocked: {result['blocked']}")
        print("summary:")
        for action, count in result["summary"].items():
            print(f"  {action}: {count}")
        if result.get("record_path"):
            print(f"record: {result['record_path']}")
        for item in result.get("blocked_items", []):
            print(f"blocked {item['skill_id']}: {item['action']} {item['reason']}")

    return 0 if result["safe_to_adopt"] else 3


def sync_apply_roots_from_args(args: argparse.Namespace) -> Tuple[Path, Optional[Path]]:
    if args.target == "codex-project":
        if not args.project_root:
            raise ValueError("--project-root is required for --target codex-project")
        project_root = Path(args.project_root).expanduser()
        local_root = Path(args.local_root).expanduser() if args.local_root else project_root / "skills"
        return local_root, project_root / ".skill-sync-backups"
    if not args.local_root:
        raise ValueError(f"--local-root is required for --target {args.target}")
    return Path(args.local_root).expanduser(), None


def cmd_conflict_package(args: argparse.Namespace) -> int:
    try:
        result = build_conflict_packages(
            Path(args.local_root).expanduser(),
            Path(args.remote_snapshot).expanduser(),
            Path(args.out).expanduser(),
            Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
        )
    except (SyncStateError, StageError, ConflictPackageError) as exc:
        print(f"conflict-package failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"conflicts: {result['total_conflicts']}")
        print(f"out: {result['out']}")
        for package in result["packages"]:
            print(f"{package['skill_id']}: {package['path']}")
    if args.fail_on_empty and result["total_conflicts"] == 0:
        return 3
    return 0


def cmd_tombstone(args: argparse.Namespace) -> int:
    try:
        result = build_tombstones(
            Path(args.local_root).expanduser(),
            Path(args.remote_snapshot).expanduser(),
            Path(args.out).expanduser(),
            Path(args.last_applied_record).expanduser(),
        )
    except (SyncStateError, StageError, TombstoneError) as exc:
        print(f"tombstone failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"tombstones: {result['total_tombstones']}")
        print(f"out: {result['out']}")
        for tombstone in result["tombstones"]:
            print(f"{tombstone['action']} {tombstone['skill_id']}: {tombstone['path']}")
    if args.fail_on_empty and result["total_tombstones"] == 0:
        return 3
    return 0


def cmd_blocked_report(args: argparse.Namespace) -> int:
    try:
        result = build_blocked_report(
            Path(args.local_root).expanduser(),
            Path(args.remote_snapshot).expanduser(),
            Path(args.out).expanduser(),
            Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
            allow_new=args.allow_new,
            allow_delete=args.allow_delete,
            writer_policy=args.writer_policy,
        )
    except (SyncStateError, ValueError) as exc:
        print(f"blocked-report failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"blocked: {result['total']}")
        print(f"out: {result['out']}")
        print("summary:")
        for category, count in result["summary"].items():
            print(f"  {category}: {count}")
    if args.fail_on_empty and result["total"] == 0:
        return 3
    return 0


def cmd_approved_push(args: argparse.Namespace) -> int:
    try:
        if args.dry_run:
            preview = build_approved_push_preview(
                Path(args.local_root).expanduser(),
                Path(args.remote_snapshot).expanduser(),
                Path(args.blocked_report).expanduser(),
                args.skill_id,
                last_applied_record=Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
                allow_new=args.allow_new or None,
                allow_conflict_local_wins=args.allow_conflict_local_wins,
            )
            result = write_approved_push_preview(preview, Path(args.out).expanduser())
        else:
            guard_http_upload(args)
            remote = open_remote_from_args(args)
            result = execute_approved_push(
                Path(args.local_root).expanduser(),
                Path(args.remote_snapshot).expanduser(),
                Path(args.blocked_report).expanduser(),
                args.skill_id,
                remote,
                remote_prefix=args.prefix,
                last_applied_record=Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
                allow_new=args.allow_new or None,
                allow_conflict_local_wins=args.allow_conflict_local_wins,
                base_record_out=Path(args.base_record_out).expanduser() if args.base_record_out else None,
                out_dir=Path(args.out).expanduser(),
            )
    except (ApprovedPushError, SyncStateError, ConfigError, RemoteError) as exc:
        print(f"approved-push failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"dry_run: {result['dry_run']}")
        print(f"approved: {result['approved']}")
        print(f"skills: {', '.join(result['approved_skill_ids'])}")
        if result.get("uploaded_files") is not None:
            print(f"uploaded_files: {result['uploaded_files']}")
        if result.get("base_record_path"):
            print(f"base_record: {result['base_record_path']}")
        print(f"out: {result['out']}")
    return 0


def cmd_reconcile_report(args: argparse.Namespace) -> int:
    try:
        if args.local_inventory:
            local_inventory = load_inventory(Path(args.local_inventory).expanduser())
        else:
            local_inventory = scan_roots([f"local={Path(args.local_root).expanduser()}"]).to_dict(include_files=True)
        previous = load_inventory(Path(args.previous_local_inventory).expanduser()) if args.previous_local_inventory else None
        report = build_reconcile_report(
            local_inventory,
            Path(args.remote_snapshot).expanduser(),
            previous_local_inventory=previous,
            label=args.label,
        )
        outputs = write_reconcile_outputs(report, Path(args.out).expanduser()) if args.out else None
    except ReconcileError as exc:
        print(f"reconcile-report failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        payload = dict(report)
        if outputs:
            payload["outputs"] = outputs
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"local: {report['local_total']}")
        print(f"remote: {report['remote_total']}")
        print(f"safe_to_auto_apply: {report['safe_to_auto_apply']}")
        print("summary:")
        for status, count in report["summary"].items():
            print(f"  {status}: {count}")
        changed = report.get("changed_since_previous")
        if isinstance(changed, dict):
            print(f"changed_since_previous: {changed['changed_count']}")
        if outputs:
            print(f"json: {outputs['json']}")
            print(f"markdown: {outputs['markdown']}")
    return 0


def cmd_sync_cycle(args: argparse.Namespace) -> int:
    try:
        local_root, backup_root = sync_apply_roots_from_args(args)
        if args.yes:
            guard_http_upload(args)
        remote = open_remote_from_args(args)
        result = run_sync_cycle(
            local_root,
            remote,
            args.prefix,
            Path(args.cache_dir).expanduser(),
            Path(args.work_dir).expanduser(),
            last_applied_record=Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
            allow_new=args.allow_new,
            allow_delete=args.allow_delete,
            writer_policy=args.writer_policy,
            dry_run=args.dry_run,
            target=args.target,
            backup_root=backup_root,
        )
    except (ValueError, ConfigError, RemoteError, SyncStateError, StageError, ApplyError, SyncApplyError, ConflictPackageError, TombstoneError) as exc:
        print(f"sync-cycle failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        plan = result["sync_plan"]
        print(f"status: {result['status']}")
        print(f"reason: {result['reason']}")
        print(f"snapshot: {result['snapshot_id']}")
        print(f"total: {plan['total']}")
        print(f"allowed: {plan['allowed']}")
        print(f"blocked: {plan['blocked']}")
        print("summary:")
        for action, count in plan["summary"].items():
            print(f"  {action}: {count}")
        conflicts = result.get("conflicts")
        tombstones = result.get("tombstones")
        if conflicts:
            print(f"conflicts: {conflicts['total_conflicts']} -> {conflicts['out']}")
        if tombstones:
            print(f"tombstones: {tombstones['total_tombstones']} -> {tombstones['out']}")
        apply_result = result.get("apply_result")
        if apply_result:
            print(f"applied: {apply_result['applied']}")
            print(f"uploaded: {apply_result['uploaded']}")

    if args.fail_on_blocked and (result["status"] == "blocked" or result["sync_plan"]["blocked"]):
        return 3
    return 0


def cmd_sync_daemon(args: argparse.Namespace) -> int:
    if args.max_cycles is not None and args.max_cycles < 1:
        print("sync-daemon failed: --max-cycles must be >= 1", file=sys.stderr)
        return 2
    if args.interval_seconds < 0:
        print("sync-daemon failed: --interval-seconds must be >= 0", file=sys.stderr)
        return 2
    try:
        local_root, backup_root = sync_apply_roots_from_args(args)
        if args.yes:
            guard_http_upload(args)
        remote = open_remote_from_args(args)
        scheduler = None
        if args.fanout:
            scheduler = FanoutScheduler(
                local_root,
                yes=args.yes,
                interval_seconds=args.fanout_interval_seconds,
                snapshot=Path(args.cache_dir).expanduser(),
                protect=fanout_protect_canonical(),
            )
        result = run_sync_daemon(
            local_root,
            remote,
            args.prefix,
            Path(args.cache_dir).expanduser(),
            Path(args.work_dir).expanduser(),
            last_applied_record=Path(args.last_applied_record).expanduser() if args.last_applied_record else None,
            allow_new=args.allow_new,
            allow_delete=args.allow_delete,
            writer_policy=args.writer_policy,
            dry_run=args.dry_run,
            target=args.target,
            backup_root=backup_root,
            interval_seconds=args.interval_seconds,
            max_cycles=args.max_cycles,
            stop_on_blocked=not args.continue_on_blocked,
            state_file=Path(args.state_file).expanduser() if args.state_file else None,
            base_record_file=Path(args.base_record_file).expanduser() if args.base_record_file else None,
            fanout=scheduler,
        )
    except (ValueError, ConfigError, RemoteError, SyncStateError, StageError, ApplyError, SyncApplyError, ConflictPackageError, TombstoneError) as exc:
        print(f"sync-daemon failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"status: {result['status']}")
        print(f"cycles_run: {result['cycles_run']}")
        for index, cycle in enumerate(result["cycles"], start=1):
            fanout_note = f" fanout={cycle['fanout']}" if cycle.get("fanout") else ""
            print(f"cycle {index}: {cycle['status']} {cycle['summary']} blocked={cycle['blocked']}{fanout_note}")
    return 0


def _remote_index_path(prefix: str) -> str:
    clean = prefix.strip("/")
    return f"{clean}/index.json" if clean else "index.json"


def _webdav_settings_from_args(args: argparse.Namespace):
    if getattr(args, "webdav_config", False):
        return load_webdav_settings()
    return load_cc_switch_webdav_settings()


def _uses_configured_webdav(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "webdav_config", False) or getattr(args, "cc_switch_webdav", False))


def cmd_project_links(args: argparse.Namespace) -> int:
    from .project_links import project_links

    if args.yes and _code_release(CODE_ROOT) is None:
        print("project-links requires an installed release for writes", file=sys.stderr)
        return 2
    try:
        result = project_links(
            args.project_id,
            root=args.project_root,
            skills=args.skill_id,
            tools=args.tool,
            remove=args.remove,
            yes=args.yes,
            discover=args.discover,
            freeze=args.freeze,
            observe=args.observe,
            extra_dirs=args.extra_dir,
            allow_non_git=args.allow_non_git,
        )
    except (ConfigError, FanoutError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"project-links failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _format_tool_matrix(tool_status: dict, tools: Sequence[str]) -> str:
    symbols = {"mounted": "✓", "broken": "!", "missing": "-"}
    return " ".join(f"{t}:{symbols.get(tool_status.get(t, 'missing'), '-')}" for t in tools)


def cmd_project_skills(args: argparse.Namespace) -> int:
    try:
        if args.all or (args.project_id is None and args.project_root is None):
            overview = build_projects_visibility()
            if args.json:
                print(json.dumps(overview, indent=2, ensure_ascii=False))
                return 0
            print(
                f"Registered projects: {overview['project_count']} "
                f"(managed={overview['managed_count']}, observe={overview['observed_count']})"
            )
            for proj in overview["projects"]:
                summary = proj.get("summary") or {}
                tag = proj.get("mode", "managed")
                if proj.get("discover"):
                    tag += "/discover"
                warn = f"  [partial: {len(summary.get('partial_mount_project_skills', []))}]" if summary.get("partial_mount_project_skills") else ""
                print(
                    f"  - {proj['project_id']:<20} [{tag}] {proj['root']}  "
                    f"project={summary.get('project_skill_count', 0)} global={summary.get('global_skill_count', 0)} "
                    f"total={summary.get('effective_total', 0)}{warn}"
                )
            lo_skills = overview.get("local_only_skills") or []
            print(f"\nLocal-only canonical ({overview['local_only_root']}): {len(lo_skills)} skills")
            for item in lo_skills:
                targets = ",".join(item.get("targets") or []) or "(none)"
                conflict = " [CONFLICT with canonical]" if item.get("canonical_conflict") else ""
                print(f"  - {item['skill_id']:<28} scope={item['scope']:<8} targets={targets}{conflict}")
            return 0

        report = inspect_project_skills(
            args.project_id,
            project_root=args.project_root,
            extra_dirs=args.extra_dir,
        )
    except (ConfigError, OSError, ValueError) as exc:
        print(f"project-skills failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    tools = report["tools"]
    summary = report["summary"]
    mode_tag = report["mode"] + ("/discover" if report.get("discover") else "")
    git_tag = "git" if report["is_git"] else "non-git"
    print(f"Project: {report['project_id']} ({mode_tag}, {git_tag})")
    print(f"Path:    {report['root']}" + ("" if report["exists"] else "  [NOT FOUND]"))
    counts = "  ".join(
        f"{t}={summary['per_tool_counts'][t]['total']}({summary['per_tool_counts'][t]['project']}+{summary['per_tool_counts'][t]['global']})"
        for t in tools
    )
    print(f"Totals:  effective={summary['effective_total']} (project={summary['project_skill_count']}, global={summary['global_skill_count']}, local-only={summary['local_only_count']})")
    print(f"By tool: {counts}")

    print(f"\n## Project skills ({len(report['project_skills'])})")
    if not report["project_skills"]:
        print("  (none)")
    for item in report["project_skills"]:
        matrix = _format_tool_matrix(item["tool_status"], tools)
        extra_note = " [extra-dir only]" if item["only_in_extra_dir"] else ""
        print(f"  {item['name']:<32} [{item['origin']:<18}] {matrix}{extra_note}")

    relevant_global = [g for g in report["global_skills"] if g["relevant_to_project"]]
    if relevant_global and not args.include_global:
        print(f"\n## Project-related inherited global skills ({len(relevant_global)})")
        for item in relevant_global:
            matrix = _format_tool_matrix(item["tool_status"], tools)
            print(f"  {item['name']:<32} [{item['origin']:<18}] {matrix}")

    if args.include_global:
        print(f"\n## Inherited global skills ({len(report['global_skills'])})")
        for item in report["global_skills"]:
            matrix = _format_tool_matrix(item["tool_status"], tools)
            override = " [overridden]" if item["overridden_by_project"] else ""
            print(f"  {item['name']:<32} [{item['origin']:<18}] {matrix}{override}")
    return 0


def cmd_local_only_fanout(args: argparse.Namespace) -> int:
    lo_root = Path(args.local_only_root).expanduser() if args.local_only_root else configured_local_only_root()
    canon_root = Path(args.local_root).expanduser() if args.local_root else configured_local_root()
    try:
        if args.yes:
            record = run_local_only_fanout(
                lo_root,
                canonical_root=canon_root,
                tool_ids=args.tool or None,
                yes=True,
            )
        else:
            plan = build_local_only_fanout_plan(
                lo_root,
                canonical_root=canon_root,
                tool_ids=args.tool or None,
            )
    except (ConfigError, FanoutError) as exc:
        print(f"local-only-fanout failed: {exc}", file=sys.stderr)
        return 2

    if args.yes:
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            if record.get("canonical_conflicts"):
                print(f"canonical conflicts skipped: {', '.join(record['canonical_conflicts'])}")
            for tool in record["tools"]:
                if tool.get("skipped"):
                    print(f"{tool['tool_id']}: skipped ({tool['skipped']})")
                    continue
                print(
                    f"{tool['tool_id']}: executed {len(tool['executed'])}, "
                    f"failed {len(tool['failed'])}, conflicts left alone {len(tool['conflicts'])}"
                )
                for failed in tool["failed"]:
                    print(f"  FAILED {failed['action']} {failed['name']}: {failed['error']}")
        failed = sum(len(t.get("failed", [])) for t in record["tools"])
        return 1 if failed else 0

    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    print(f"local-only: {plan['local_only_root']} ({plan['skills']} eligible skills)  [dry run]")
    if plan.get("canonical_conflicts"):
        print(f"canonical conflicts (skipped): {', '.join(plan['canonical_conflicts'])}")
    if plan.get("skipped_skills"):
        print(f"skipped packages: {plan['skipped_skills']}")
    quiet = {"ok", "foreign_link"}
    for tool in plan["tools"]:
        print(f"\n## {tool['tool_id']} ({tool['mode']}) {tool['root']}")
        if tool.get("skipped"):
            print(f"  skipped: {tool['skipped']}")
            continue
        print(f"  actions: {tool['summary']}")
        for item in tool["items"]:
            if args.all_items or item["action"] not in quiet:
                extra = f"  ({item['reason']})" if item.get("reason") else ""
                link = f"  -> {item['link_target']}" if item.get("link_target") else ""
                print(f"  {item['action']:<22} {item['name']}{link}{extra}")
    return 0


def cmd_fanout(args: argparse.Namespace) -> int:
    try:
        if args.yes:
            record = run_fanout(
                Path(args.local_root).expanduser(),
                tool_ids=args.tool or None,
                yes=True,
                protect=fanout_protect_canonical(),
            )
        else:
            plan = build_fanout_plan(Path(args.local_root).expanduser(), tool_ids=args.tool or None)
    except (ConfigError, FanoutError) as exc:
        print(f"fanout failed: {exc}", file=sys.stderr)
        return 2
    if args.yes:
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            for tool in record["tools"]:
                if tool.get("skipped"):
                    print(f"{tool['tool_id']}: skipped ({tool['skipped']})")
                    continue
                print(f"{tool['tool_id']}: executed {len(tool['executed'])}, failed {len(tool['failed'])}, conflicts left alone {len(tool['conflicts'])}")
                for failed in tool["failed"]:
                    print(f"  FAILED {failed['action']} {failed['name']}: {failed['error']}")
            if "protected_entries" in record:
                print(f"canonical made read-only: {record['protected_entries']} entries")
            print(f"run record: {record['record_path']}")
        failed = sum(len(t.get("failed", [])) for t in record["tools"])
        return 1 if failed else 0
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    print(f"canonical: {plan['canonical_root']} ({plan['skills']} skills)  [dry run]")
    quiet = {"ok", "foreign_link"}
    for tool in plan["tools"]:
        print(f"\n## {tool['tool_id']} ({tool['mode']}) {tool['root']}")
        if tool.get("skipped"):
            print(f"  skipped: {tool['skipped']}")
            continue
        print(f"  actions: {tool['summary']}")
        if tool["not_placed"]:
            print(f"  not placed: {tool['not_placed']}")
        if tool["warnings"]:
            print(f"  risk warnings among changes: {', '.join(tool['warnings'])}")
        for item in tool["items"]:
            if args.all_items or item["action"] not in quiet:
                extra = f"  ({item['reason']})" if item.get("reason") else ""
                link = f"  -> {item['link_target']}" if item.get("link_target") else ""
                print(f"  {item['action']:<22} {item['name']}{link}{extra}")
    return 0


def cmd_fanout_rollback(args: argparse.Namespace) -> int:
    try:
        result = rollback_fanout(Path(args.record).expanduser(), yes=args.yes)
    except (OSError, json.JSONDecodeError, FanoutError) as exc:
        print(f"fanout-rollback failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    for item in result["items"]:
        print(f"{item['result']:<40} {item['tool_id']}/{item['name']} ({item['action']})")
    return 0


def cmd_local_root_migrate(args: argparse.Namespace) -> int:
    base_record = Path(args.base_record).expanduser()
    try:
        result = migrate_local_root(
            configured_local_root(),
            Path(args.to).expanduser() if args.to else sidecar_skills_root(),
            Path(args.remote_snapshot).expanduser(),
            base_record if base_record.exists() else None,
            yes=args.yes,
        )
    except (ConfigError, LocalRootMigrationError) as exc:
        print(f"local-root-migrate failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"source: {result['source']}")
    print(f"dest: {result['dest']}")
    print(f"skills: {result['skills']}  sync actions: {result['sync_actions']}")
    if result["skipped"]:
        print(f"left in source (not copied): {', '.join(result['skipped'])}")
    if result["config_updated"]:
        print(f"config local_root -> {result['dest']} ({result['config_path']})")
        print("services that pass --local-root explicitly (launchd) still use the old root until switched")
    else:
        print("dry run: nothing copied, config unchanged")
    return 0


def cmd_config_init(args: argparse.Namespace) -> int:
    try:
        plan = init_config_from_cc_switch(
            config_path=Path(args.config).expanduser() if args.config else None,
            keychain_service=args.keychain_service,
            dry_run=not args.yes,
        )
    except ConfigError as exc:
        print(f"config-init failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    verb = "would write" if plan["dry_run"] else "wrote"
    print(f"{verb} config: {plan['config_path']}")
    print(json.dumps(plan["config"], ensure_ascii=False, indent=2))
    if plan["keychain"]:
        print(f"{verb} Keychain item: service={plan['keychain']['service']} account={plan['keychain']['account']}")
    else:
        print("cc-switch has no WebDAV password; no Keychain item")
    return 0


def open_remote_from_args(args: argparse.Namespace):
    if _uses_configured_webdav(args):
        try:
            settings = _webdav_settings_from_args(args)
        except ConfigError as exc:
            raise SystemExit(str(exc))
        return open_remote(
            settings.base_url,
            args.username_env,
            args.password_env,
            username=settings.username,
            password=settings.password,
        )
    return open_remote(args.remote, args.username_env, args.password_env)


def guard_http_upload(args: argparse.Namespace) -> None:
    remote_url = _remote_url_for_guard(args)
    scheme = urlparse(remote_url).scheme
    if scheme not in {"http", "https"}:
        return
    clean_prefix = args.prefix.strip("/")
    if not clean_prefix:
        raise SystemExit("refusing HTTP upload without --prefix; use a dedicated test prefix")
    if clean_prefix == "cc-switch-sync" or clean_prefix.startswith("cc-switch-sync/"):
        raise SystemExit("refusing to upload to official cc-switch-sync prefix")


def _remote_url_for_guard(args: argparse.Namespace) -> str:
    if _uses_configured_webdav(args):
        try:
            return _webdav_settings_from_args(args).base_url
        except ConfigError as exc:
            raise SystemExit(str(exc))
    return args.remote or ""


def _remote_label(args: argparse.Namespace) -> str:
    if getattr(args, "webdav_config", False):
        return "sidecar-webdav-config"
    if getattr(args, "cc_switch_webdav", False):
        return "cc-switch-webdav"
    return _redact_remote(args.remote)


def _redact_remote(remote: str) -> str:
    if "@" not in remote:
        return remote
    scheme, rest = remote.split("://", 1) if "://" in remote else ("", remote)
    host = rest.split("@", 1)[1]
    return f"{scheme}://***@{host}" if scheme else f"***@{host}"


# 这几个命令的 --local-root 不传时取配置里的本机正本；其余命令要么必须显式传，
# 要么 None 有别的含义（codex-project 用 <project-root>/skills），不在此列
LOCAL_ROOT_FROM_CONFIG = {"ops-status", "publish-peer-status", "dashboard", "local-skill-publish", "fanout"}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "local_root", "unset") is None and args.command in LOCAL_ROOT_FROM_CONFIG:
        try:
            args.local_root = str(configured_local_root())
        except ConfigError as exc:
            print(f"{args.command} failed: {exc}", file=sys.stderr)
            return 2
    try:
        return args.func(args)
    except BrokenPipeError:
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
