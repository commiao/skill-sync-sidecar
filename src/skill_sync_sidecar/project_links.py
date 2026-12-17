"""Device-local, explicitly enrolled Git projects. Never infer a write root from a package."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import ExitStack, nullcontext
from pathlib import Path

from .config import (
    ConfigError,
    configured_local_only_root,
    configured_local_root,
    configured_remote_snapshot,
    sidecar_state_dir,
)
from .diff import load_index
from .fanout import configured_tools, tool_lock
from .project_tools import PROJECT_TOOL_DIRS
from .scanner import scan_skill
from .tool_registry import assert_tool_not_removed


def _require(ok, message):
    if not ok:
        raise ConfigError(message)


def _identifier(value):
    _require(isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]*", value),
             f"invalid project or skill id: {value!r}")
    return value


def _registry(state):
    return (state or sidecar_state_dir()) / "fanout" / "projects"


def _git(root, *args, data=None):
    # Callers can include Git hooks. Never inherit their repository/index selection.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(root), *args], input=data, env=env,
                          capture_output=True, timeout=15)
    if proc.returncode:
        raise ConfigError(f"git {args[0]} failed in {root}: {proc.stderr.decode(errors='replace')}")
    return proc.stdout


def _project(path, *, allow_non_git=False):
    root = Path(path).expanduser()
    _require(root.is_absolute() and root.resolve() == root and root not in (Path.home(), Path("/")),
             "expected the absolute physical path of a project checkout")
    _require(root.is_dir(), f"project directory does not exist: {root}")
    git = root / ".git"
    if allow_non_git and not git.exists():
        return root
    _require(git.is_dir() and not git.is_symlink(), "a primary Git checkout is required")
    _require(Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))) == root,
             "unexpected project root")
    return root


def _is_primary_git(root: Path) -> bool:
    git = root / ".git"
    return git.is_dir() and not git.is_symlink()


def _normalize_extra_dirs(root: Path, extra_dirs) -> list[str]:
    cleaned: list[str] = []
    for raw in extra_dirs or ():
        value = str(raw).strip().strip("/")
        _require(bool(value) and not Path(value).is_absolute(), f"invalid extra dir: {raw!r}")
        _require(".." not in Path(value).parts, f"extra dir escapes project root: {raw!r}")
        candidate = (root / value).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            raise ConfigError(f"extra dir escapes project root: {raw!r}")
        if value not in cleaned:
            cleaned.append(value)
    return sorted(cleaned)


def _file(path):
    _require(not path.is_symlink(), f"refusing symlink at {path}")
    return path.read_bytes() if path.exists() else None


def _write(path, before, after):
    """Replace a small local file only if its content is still what we planned."""
    _require(_file(path) == before, f"concurrent change to {path}")
    if after is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            if before is not None:
                os.fchmod(f.fileno(), stat.S_IMODE(path.stat().st_mode))
            f.write(after)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            _require(_file(path) == before, f"concurrent change to {path}")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _active(record):
    lifecycle = record.get("lifecycle") or {}
    _require(isinstance(lifecycle, dict), "invalid skill lifecycle")
    return ((lifecycle.get("state") or record.get("state") or "published") == "published"
            and record.get("enabled", True) is True and record.get("disabled", False) is False)


def _published(snapshot, project_id, root):
    """Index selects candidates, never a destination. Reject incomplete snapshots."""
    index = snapshot if isinstance(snapshot, dict) else load_index(snapshot or configured_remote_snapshot())
    _require(isinstance(index, dict) and index.get("snapshot_id") and isinstance(index.get("skills"), list)
             and index.get("total") == len(index["skills"]), "invalid project discovery index")
    seen = set()
    result = {}
    for row in index["skills"]:
        _require(isinstance(row, dict) and isinstance(row.get("skill_id"), str), "invalid index entry")
        name = row["skill_id"]
        _require(name not in seen, f"duplicate skill id in index: {name}")
        seen.add(name)
        project = row.get("project")
        if (row.get("scope") != "project" or not isinstance(project, dict)
                or project.get("id") != project_id):
            continue
        _identifier(name)
        if not _active(row) or row.get("project_id", project_id) != project_id:
            continue
        if any(path and Path(path).expanduser().resolve() != root
               for path in (project.get("path"), row.get("project_path"))):
            continue
        _require(row.get("content_hash") and isinstance(row.get("targets"), list),
                 f"incomplete project index entry: {name}")
        result[name] = row
    return result


def _eligible(source, project_id, root, published=None):
    if source.is_symlink() or not source.is_dir() or any(p.is_symlink() for p in source.rglob("*")):
        return set()
    manifest = source / "manifest.json"
    if not manifest.is_file() or not (source / "SKILL.md").is_file():
        return set()
    m = json.loads(manifest.read_bytes())
    _require(isinstance(m, dict), f"invalid manifest: {source}")
    project = m.get("project") or {}
    _require(isinstance(project, dict), f"invalid project metadata: {source}")
    if (m.get("scope") != "project" or m.get("skill_id") != source.name
            or project.get("id") != project_id):
        return set()
    if published is not None and (not _active(m) or m.get("project_id", project_id) != project_id):
        return set()
    for declared in (m.get("project_path"), project.get("path")):
        if declared and Path(declared).expanduser().resolve() != root:
            return set()
    skill = scan_skill("canonical", source, source / "SKILL.md")
    _require(skill.risk_level != "error", f"package failed validation: {source}")
    targets = m.get("targets", [])
    _require(isinstance(targets, list), f"invalid targets: {source}")
    if published is not None:
        if skill.content_hash != published["content_hash"]:
            return set()
        return set(targets).intersection(published["targets"])
    return set(targets)


def _exclude_block(project_id, links):
    if not links:
        return b""
    lines = [f"# skill-sync-sidecar project {project_id}", *("/" + p for p in sorted(links)),
             f"# end skill-sync-sidecar project {project_id}"]
    return ("\n" + "\n".join(lines) + "\n").encode()


def _exclusions(root, project_id, prior, wanted):
    path = root / ".git/info/exclude"
    _require(path.parent.resolve() == path.parent, "redirected Git info directory")
    before = _file(path)
    text = before or b""
    previous = _exclude_block(project_id, prior)
    if previous:
        _require(text.count(previous) == 1, f"managed Git exclusions changed: {path}")
        return path, before, text.replace(previous, _exclude_block(project_id, wanted), 1)
    _require(f"# skill-sync-sidecar project {project_id}\n".encode() not in text,
             f"unowned Git exclusions: {path}")
    after = text + _exclude_block(project_id, wanted) if wanted else before
    return path, before, after


def _unlink(entry, source):
    _require(entry.is_symlink() and os.readlink(entry) == str(source), f"changed link: {entry}")
    entry.unlink()


def _empty_dir(path):
    if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
        path.rmdir()


def _local_only_candidates(local_only_root, project_id, root):
    """Discover project-scoped skills stored in local-only/ (never uploaded to central index)."""
    if local_only_root is None or not local_only_root.is_dir():
        return {}
    found = {}
    for entry in sorted(local_only_root.iterdir()):
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        if any(p.is_symlink() for p in entry.rglob("*")):
            continue
        manifest = entry / "manifest.json"
        if not manifest.is_file() or not (entry / "SKILL.md").is_file():
            continue
        try:
            m = json.loads(manifest.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict) or m.get("scope") != "project":
            continue
        if m.get("skill_id") != entry.name or not _active(m):
            continue
        project = m.get("project")
        declared_id = (
            project.get("id") if isinstance(project, dict)
            else (project if isinstance(project, str) else m.get("project_id"))
        )
        if declared_id != project_id:
            continue
        if m.get("project_id", project_id) != project_id:
            continue
        declared_paths = [m.get("project_path")]
        if isinstance(project, dict):
            declared_paths.append(project.get("path"))
        if any(p and Path(p).expanduser().resolve() != root for p in declared_paths):
            continue
        targets = m.get("targets", [])
        if not isinstance(targets, list):
            continue
        skill = scan_skill("local-only", entry, entry / "SKILL.md")
        if skill.risk_level == "error":
            continue
        found[entry.name] = (entry, set(targets))
    return found


def _apply(root, pairs, actions, exclude, registry, wanted, *, use_git=True):
    with ExitStack() as undo:
        if exclude is not None:
            path, before, after = exclude
            if before != after:
                _write(path, before, after)
                undo.callback(_write, path, after, before)
        for rel, action in actions.items():
            entry = root / rel
            source = pairs[rel]
            _require(entry.parent.resolve() == entry.parent, f"redirected project directory: {entry}")
            if action == "link":
                for parent in (entry.parent.parent, entry.parent):
                    if not parent.exists():
                        parent.mkdir()
                        undo.callback(_empty_dir, parent)
                entry.symlink_to(source, target_is_directory=True)
                undo.callback(_unlink, entry, source)
            elif action == "retire":
                _unlink(entry, source)
                undo.callback(entry.symlink_to, source, True)
        if wanted:
            if use_git:
                paths = [p.encode() for p in sorted(wanted)]
                ignored = _git(root, "check-ignore", "-z", "--stdin", data=b"\0".join(paths) + b"\0")
                _require(set(ignored.split(b"\0")[:-1]) == set(paths), "Git did not ignore all managed links")
            for rel in wanted:
                link = root / rel
                _require(link.is_symlink() and link.resolve(strict=True) == pairs[rel],
                         f"link verification failed: {link}")
        if registry[1] != registry[2]:
            _write(*registry)
        undo.pop_all()


def _observe_project(project_id, *, root=None, tools=(), extra_dirs=(), yes=False, remove=False,
                     saved=None, raw=None, registry=None, canonical=None):
    """Enroll, inspect, or remove a read-only observed project without touching its files."""
    if remove:
        _require(bool(saved), "expected an existing project binding to remove")
        spec = saved["binding"]
        if yes:
            _write(registry, raw, None)
        return {"binding": spec, "dry_run": not yes, "remove": True, "actions": {},
                "summary": {"removed_observe": 1}}
    if root is not None:
        resolved_root = _project(root, allow_non_git=True)
        norm_tools = sorted(set(tools) if tools else PROJECT_TOOL_DIRS.keys())
        _require(set(norm_tools) <= PROJECT_TOOL_DIRS.keys(), "unsupported project tool")
        norm_extra = _normalize_extra_dirs(resolved_root, extra_dirs)
        spec = dict(
            root=str(resolved_root),
            project_id=project_id,
            canonical=str(canonical),
            mode="observe",
            skills=[],
            tools=norm_tools,
            extra_dirs=norm_extra,
        )
        if saved:
            _require(saved["binding"].get("mode") == "observe",
                     "remove the previous managed binding before switching to observe mode")
            _require(saved["binding"]["root"] == spec["root"],
                     "remove the previous binding before changing project root")
    else:
        _require(bool(saved), "expected an existing binding without overrides")
        spec = dict(saved["binding"])
        resolved_root = _project(spec["root"], allow_non_git=True)
        if extra_dirs:
            spec["extra_dirs"] = _normalize_extra_dirs(resolved_root, extra_dirs)
    updated = {"binding": spec, "links": []}
    contents = (json.dumps(updated, indent=2, sort_keys=True) + "\n").encode()
    if yes and raw != contents:
        _write(registry, raw, contents)
    return {"binding": spec, "dry_run": not yes, "remove": False, "actions": {},
            "summary": {"observed": 1}}


def project_links(project_id, *, root=None, skills=(), tools=(), yes=False, remove=False, state=None,
                  discover=False, freeze=False, snapshot=None, observe=False, extra_dirs=(),
                  allow_non_git=False, local_only_root=None):
    """Enroll a checkout, reconcile a prior enrollment or undo it."""
    _require(sum(map(bool, (discover, freeze, remove, observe))) <= 1, "conflicting project actions")
    _require(not (discover and skills), "discovery does not accept a skill allowlist")
    _require(not (observe and skills), "observe mode does not accept a skill allowlist")
    project_id = _identifier(project_id)
    registry = _registry(state) / (project_id + ".json")
    with tool_lock("project-links", state) if yes else nullcontext():
        raw = _file(registry)
        saved = json.loads(raw) if raw is not None else {}
        _require(raw is None or (isinstance(saved, dict) and isinstance(saved.get("binding"), dict)
                                 and isinstance(saved.get("links"), list)), "invalid project link ledger")
        canonical = configured_local_root().expanduser().resolve()
        if local_only_root is not None:
            lo_root = Path(local_only_root).expanduser()
        elif state is not None:
            lo_root = Path(state) / "local-only"
        else:
            lo_root = configured_local_only_root()
        lo_resolved = lo_root.resolve() if lo_root.is_dir() else None

        is_saved_observe = bool(saved and saved["binding"].get("mode") == "observe")
        if observe or (is_saved_observe and root is None):
            _require(not (is_saved_observe and (discover or freeze)),
                     "remove the observe binding before switching to managed mode")
            return _observe_project(
                project_id,
                root=root,
                tools=tools,
                extra_dirs=extra_dirs,
                yes=yes,
                remove=remove,
                saved=saved,
                raw=raw,
                registry=registry,
                canonical=canonical,
            )

        if root is not None:
            _require((skills or discover) and tools and not remove and not freeze,
                     "binding requires tools and either discovery or skills")
            spec = dict(root=str(Path(root).expanduser()), project_id=project_id, canonical=str(canonical),
                        skills=sorted(set(skills)), tools=sorted(set(tools)))
            if allow_non_git:
                spec["allow_non_git"] = True
            if extra_dirs:
                spec["extra_dirs"] = _normalize_extra_dirs(_project(spec["root"], allow_non_git=allow_non_git),
                                                           extra_dirs)
            if saved and discover:
                _require(all(saved["binding"].get(k) == spec.get(k)
                             for k in ("root", "canonical", "project_id", "tools")),
                         "remove the previous binding before changing it")
                spec = saved["binding"]
                if allow_non_git:
                    spec["allow_non_git"] = True
            else:
                _require(not saved or saved["binding"] == spec, "remove the previous binding before changing it")
        else:
            _require(saved and not skills and not tools, "expected an existing binding without overrides")
            spec = saved["binding"]
        if discover:
            spec["discover"] = True
        if freeze:
            _require(spec.pop("discover", False) is True, "expected a discovery binding")
        non_git_allowed = bool(allow_non_git or spec.get("allow_non_git"))
        root = _project(spec["root"], allow_non_git=non_git_allowed)
        use_git = _is_primary_git(root)
        _require(spec["project_id"] == project_id and spec["canonical"] == str(canonical),
                 "binding identity or canonical root changed")
        _require(root != canonical and root not in canonical.parents and canonical not in root.parents,
                 "canonical and project roots must be separate")
        if lo_resolved is not None:
            _require(root != lo_resolved and root not in lo_resolved.parents and lo_resolved not in root.parents,
                     "local-only and project roots must be separate")
        _require(remove or canonical.is_dir() or lo_resolved is not None, "canonical store unavailable")
        _require(set(spec["tools"]) <= PROJECT_TOOL_DIRS.keys(), "unsupported project tool")
        enabled = set() if remove else {
            t.tool_id for t in configured_tools() if t.mode == "link" and t.root.is_dir()
        }
        if not remove:
            for tool in spec["tools"]:
                assert_tool_not_removed(tool)
            _require(set(spec["tools"]) <= enabled, "tool missing, disabled or not in link mode")
        # Keep last applied names in the ledger for inventory, removal and downgrade.
        prior = set(spec["skills"])
        automatic = spec.get("discover") is True
        published = _published(snapshot, project_id, root) if automatic and not remove else {}
        lo_candidates = _local_only_candidates(lo_resolved, project_id, root) if not remove else {}
        # Fail closed on ambiguous skill_id present in both canonical and local-only.
        if canonical.is_dir() and lo_candidates:
            overlap = sorted(name for name in lo_candidates if os.path.lexists(canonical / name))
            _require(not overlap, f"skill exists in both canonical and local-only: {', '.join(overlap)}")
        candidates = (set(published) | set(lo_candidates)) if automatic else prior
        saved_sources = saved.get("link_sources") if isinstance(saved.get("link_sources"), dict) else {}
        pairs = {}
        wanted = set()
        selected = set()
        for name in sorted(prior | candidates):
            ident = _identifier(name)
            canon_source = canonical / ident
            lo_entry = lo_candidates.get(ident)
            targets = set()
            source = canon_source
            if not remove and ident in candidates:
                if lo_entry is not None:
                    source, targets = lo_entry
                else:
                    targets = _eligible(canon_source, project_id, root, published.get(ident))
            elif lo_resolved is not None and not canon_source.exists():
                saved_hint = next((saved_sources.get(PROJECT_TOOL_DIRS[t] + "/" + ident)
                                   for t in spec["tools"]
                                   if (PROJECT_TOOL_DIRS[t] + "/" + ident) in saved_sources), None)
                if saved_hint:
                    source = Path(saved_hint)
                elif (lo_resolved / ident).exists():
                    source = lo_resolved / ident
            for tool in spec["tools"]:
                rel = PROJECT_TOOL_DIRS[tool] + "/" + ident
                if rel in saved_sources and (remove or ident not in candidates):
                    pairs[rel] = Path(saved_sources[rel])
                else:
                    pairs[rel] = source
                if tool in enabled and tool in targets:
                    selected.add(ident)
                    wanted.add(rel)
        previous = set(saved.get("links", []))
        _require(previous <= pairs.keys(), "inconsistent project link ledger")
        if automatic and not remove:
            spec["skills"] = sorted(selected)
        if not saved and not automatic:
            _require(wanted == pairs.keys(), "each selected package must match the project and all tools")
        tracked = set()
        if use_git:
            folders = sorted({p.split("/")[0] for p in previous | wanted})
            tracked_raw = _git(root, "ls-files", "-z", "--", *folders) if folders else b""
            tracked = set(os.fsdecode(tracked_raw).split("\0"))
        actions = {}
        for rel in sorted(previous | wanted):
            entry = root / rel
            _require(entry.parent.resolve() == entry.parent, f"redirected project directory: {entry}")
            if use_git:
                _require(not any(p == rel or p.startswith(rel + "/") or rel.startswith(p + "/")
                                 for p in tracked if p), f"tracked project path: {rel}")
            if os.path.lexists(entry):
                _require(rel in previous and entry.is_symlink() and os.readlink(entry) == str(pairs[rel]),
                         f"unmanaged or changed entry: {entry}")
                actions[rel] = "ok" if rel in wanted else "retire"
            else:
                actions[rel] = "link" if rel in wanted else "absent"
        exclude = _exclusions(root, project_id, previous, wanted) if use_git else None
        updated = {"binding": spec, "links": sorted(wanted)}
        non_canonical_sources = {
            rel: str(pairs[rel]) for rel in sorted(wanted)
            if pairs[rel] != canonical / Path(rel).name
        }
        if non_canonical_sources:
            updated["link_sources"] = non_canonical_sources
        if exclude is not None:
            updated["created_exclude"] = saved.get("created_exclude", exclude[1] is None)
            if not wanted and not exclude[2] and updated["created_exclude"]:
                exclude = (*exclude[:2], None)
        contents = None if remove else (json.dumps(updated, indent=2, sort_keys=True) + "\n").encode()
        if yes:
            _apply(root, pairs, actions, exclude, (registry, raw, contents), wanted, use_git=use_git)
        return {"binding": spec, "dry_run": not yes, "remove": remove, "actions": actions,
                "summary": {a: list(actions.values()).count(a) for a in sorted(set(actions.values()))}}


def reconcile_projects(canonical, *, state=None, yes=False, snapshot=None, local_only_root=None):
    """Run on the existing fanout schedule, isolated from global distribution."""
    registry = _registry(state)
    if not registry.is_dir() or canonical.resolve() != configured_local_root().expanduser().resolve():
        return {}
    results = {}
    for path in sorted(registry.glob("*.json")):
        try:
            raw = _file(path)
            saved = json.loads(raw) if raw is not None else {}
            if isinstance(saved, dict) and isinstance(saved.get("binding"), dict) and saved["binding"].get("mode") == "observe":
                results[path.stem] = {"observed": 1}
                continue
            results[path.stem] = project_links(
                path.stem, state=state, yes=yes, snapshot=snapshot, local_only_root=local_only_root
            )["summary"]
        except Exception as exc:
            results[path.stem] = {"error": str(exc)}
    return results


def list_registered_projects(*, state=None):
    """Return metadata for all enrolled projects (managed + observe)."""
    registry = _registry(state)
    if not registry.is_dir():
        return []
    projects = []
    for path in sorted(registry.glob("*.json")):
        try:
            raw = _file(path)
            record = json.loads(raw) if raw is not None else {}
            spec = record.get("binding")
            if not isinstance(spec, dict) or not isinstance(spec.get("root"), str):
                continue
            projects.append({
                "project_id": str(spec.get("project_id") or path.stem),
                "root": str(spec["root"]),
                "mode": str(spec.get("mode") or "managed"),
                "discover": bool(spec.get("discover")),
                "allow_non_git": bool(spec.get("allow_non_git")),
                "tools": list(spec.get("tools") or []),
                "skills": list(spec.get("skills") or []),
                "extra_dirs": list(spec.get("extra_dirs") or []),
                "links": list(record.get("links") or []),
                "link_sources": dict(record.get("link_sources") or {}),
                "ledger_path": str(path),
            })
        except (ConfigError, KeyError, TypeError, ValueError, OSError):
            continue
    return projects


def bound_roots(canonical, *, state=None, local_only_root=None):
    """Only report enrolled tool roots with an actual managed entry."""
    registry = _registry(state)
    if not registry.is_dir():
        return
    lo_root = (local_only_root if local_only_root is not None
               else configured_local_only_root(state_dir=state)).expanduser()
    lo_resolved = lo_root.resolve() if lo_root.is_dir() else None
    canon_resolved = canonical.resolve()
    for path in sorted(registry.glob("*.json")):
        try:
            record = json.loads(_file(path))
            spec = record["binding"]
            if spec.get("mode") == "observe":
                continue
            if spec["canonical"] != str(canon_resolved):
                continue
            root = Path(spec["root"])
            allow_non_git = bool(spec.get("allow_non_git"))
            if not root.is_absolute() or root.resolve() != root or root in (Path.home(), Path("/")):
                continue
            if not allow_non_git and (not (root / ".git").is_dir() or (root / ".git").is_symlink()):
                continue
            link_sources = record.get("link_sources") if isinstance(record.get("link_sources"), dict) else {}
            for tool in spec["tools"]:
                folder = root / PROJECT_TOOL_DIRS[tool]
                if folder.resolve() != folder:
                    continue
                for name in spec["skills"]:
                    entry = folder / _identifier(name)
                    rel = str(entry.relative_to(root))
                    expected_sources = [canon_resolved / name]
                    if lo_resolved is not None:
                        expected_sources.append(lo_resolved / name)
                    if rel in link_sources:
                        expected_sources.append(Path(link_sources[rel]))
                    if (rel in record["links"] and entry.is_symlink()
                            and any(os.readlink(entry) == str(src) and entry.resolve() == src for src in expected_sources)
                            and (entry / "SKILL.md").is_file()):
                        yield tool, folder
                        break
        except (ConfigError, KeyError, TypeError, ValueError, RuntimeError, OSError):
            continue
