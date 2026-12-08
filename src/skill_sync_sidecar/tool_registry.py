"""Device-local tool-list preferences; never uninstall an app or its Skills."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import sidecar_state_dir

# Only existing, supported adapters may create directories. No path comes from HTTP.
TOOL_CATALOG = (
    ("codex", "Codex", ((".codex", "skills"), (".agents", "skills")), True),
    ("claude-code", "Claude Code", ((".claude", "skills"),), True),
    ("cursor", "Cursor", ((".cursor", "skills"), (".cursor", "skills-cursor")), True),
    ("qoder", "Qoder", ((".qoder", "skills"),), True),
    ("doubao", "豆包", (("Doubao", "skills"),), True),
    ("workbuddy", "WorkBuddy", ((".workbuddy", "skills"),), True),
    ("deepseek-harness", "DeepSeek Harness", ((".dsh", "skills"),), True),
    ("cc-switch", "cc-switch", ((".cc-switch", "skills"),), False),
    ("skillshub", "skillshub", ((".skillshub",),), False),
)
_LOCK = threading.RLock()


class ToolRegistryError(ValueError):
    pass


class ToolRegistryConflict(ToolRegistryError):
    pass


def _registry_path(path: Optional[Path]) -> Path:
    return path if path is not None else sidecar_state_dir() / "tool-registry.json"


def _read(path: Path) -> tuple[dict, str]:
    if path.is_symlink():
        raise ToolRegistryError("tool registry must not be a symlink")
    try:
        if path.stat().st_size > 65536:
            raise ToolRegistryError("tool registry is too large")
        raw = path.read_bytes()
    except FileNotFoundError:
        return {"version": 1, "overrides": {}}, "unconfigured"
    except OSError as exc:
        raise ToolRegistryError(f"cannot read tool registry: {exc}") from exc
    if len(raw) > 65536:
        raise ToolRegistryError("tool registry is too large")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ToolRegistryError("tool registry is invalid; existing preferences were not reset") from exc
    ids = {row[0] for row in TOOL_CATALOG}
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("overrides"), dict):
        raise ToolRegistryError("invalid tool registry schema")
    if any(key not in ids or not isinstance(value, bool) for key, value in data["overrides"].items()):
        raise ToolRegistryError("invalid tool registry overrides")
    return data, hashlib.sha256(raw).hexdigest()


def get_tool_registry(*, path: Optional[Path] = None, home: Optional[Path] = None) -> dict:
    state, revision = _read(_registry_path(path))
    user_home = home if home is not None else Path.home()
    tools = []
    for tool_id, name, parts, writable in TOOL_CATALOG:
        roots = [user_home.joinpath(*entry) for entry in parts]
        detected = any(root.is_dir() for root in roots)
        tools.append({
            "id": tool_id, "name": name, "roots": [str(root) for root in roots],
            "primary_root": str(roots[0]), "detected": detected, "primary_exists": roots[0].is_dir(),
            "registered": state["overrides"].get(tool_id, detected),
            "supports_install": writable,
            "note": "" if writable else "历史工具，仅查看已有安装",
        })
    return {"ok": True, "version": 1, "revision": revision, "tools": tools}


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".tool-registry-", delete=False) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def update_tool_registry(tool_id: str, *, registered: bool, initialize: bool = False,
                         expected_revision: str, allow_local_writes: bool = False,
                         path: Optional[Path] = None, home: Optional[Path] = None) -> dict:
    if not allow_local_writes:
        raise PermissionError("local writes are disabled")
    if not isinstance(registered, bool) or not isinstance(initialize, bool):
        raise ToolRegistryError("registered and initialize must be booleans")
    if not isinstance(tool_id, str) or tool_id not in {row[0] for row in TOOL_CATALOG}:
        raise ToolRegistryError("unsupported local tool")
    target = _registry_path(path)
    with _LOCK:
        state, revision = _read(target)
        if not isinstance(expected_revision, str) or expected_revision != revision:
            raise ToolRegistryConflict("工具配置已变化，请刷新后重试")
        registry = get_tool_registry(path=target, home=home)
        tool = next(entry for entry in registry["tools"] if entry["id"] == tool_id)
        root = Path(tool["primary_root"])
        created_root = False
        if registered:
            if not tool["supports_install"] and not tool["detected"]:
                raise ToolRegistryError("retired tools cannot be initialized")
            if not root.is_dir():
                if not initialize:
                    raise ToolRegistryError("tool Skill directory is missing; initialization is required")
                user_home = (home if home is not None else Path.home()).resolve()
                if root.is_symlink() or not root.resolve().is_relative_to(user_home):
                    raise ToolRegistryError("initialization path escapes the current user's home")
                if root.exists():
                    raise ToolRegistryError("tool Skill path exists and is not a directory")
                root.mkdir(parents=True, mode=0o700)
                created_root = True
        previous = {"version": 1, "overrides": dict(state["overrides"])}
        updated = {"version": 1, "overrides": {**{entry["id"]: entry["registered"] for entry in registry["tools"]}, tool_id: registered}}
        try:
            if revision != "unconfigured":
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                _atomic_write(target.parent / "tool-registry-history" / (stamp + ".json"), previous)
            _atomic_write(target, updated)
        except Exception:
            if created_root:
                try:
                    root.rmdir()  # Only an empty directory created by this request.
                except OSError:
                    pass
            raise
        result = get_tool_registry(path=target, home=home)
        result.update(operation="register" if registered else "remove_from_list", tool_id=tool_id,
                      created_skill_directory=created_root, skill_files_changed=False)
        return result


def assert_tool_not_removed(tool_id: str) -> None:
    state, _ = _read(_registry_path(None))
    if state["overrides"].get(tool_id) is False:
        raise ToolRegistryError("工具已移出当前设备列表，请先重新引入")


def managed_tool_roots() -> tuple:
    # Keep canonical observation independent of which applications are shown.
    from .tool_status import default_device_tool_roots
    enabled = {entry["id"] for entry in get_tool_registry()["tools"] if entry["registered"]}
    return tuple(entry for entry in default_device_tool_roots() if entry[0] == "sidecar" or entry[0] in enabled)
