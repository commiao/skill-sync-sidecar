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

from .config import ConfigError, configured_local_root, configured_remote_snapshot, sidecar_state_dir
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


def _project(path):
    root = Path(path).expanduser()
    _require(root.is_absolute() and root.resolve() == root and root not in (Path.home(), Path("/")),
             "expected the absolute physical path of a project checkout")
    git = root / ".git"
    _require(git.is_dir() and not git.is_symlink(), "a primary Git checkout is required")
    _require(Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))) == root,
             "unexpected project root")
    return root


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


def _apply(root, canonical, actions, exclude, registry, wanted):
    path, before, after = exclude
    with ExitStack() as undo:
        if before != after:
            _write(path, before, after)
            undo.callback(_write, path, after, before)
        for rel, action in actions.items():
            entry = root / rel
            source = canonical / entry.name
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
            paths = [p.encode() for p in sorted(wanted)]
            ignored = _git(root, "check-ignore", "-z", "--stdin", data=b"\0".join(paths) + b"\0")
            _require(set(ignored.split(b"\0")[:-1]) == set(paths), "Git did not ignore all managed links")
            for rel in wanted:
                link = root / rel
                _require(link.is_symlink() and link.resolve(strict=True) == canonical / link.name,
                         f"link verification failed: {link}")
        if registry[1] != registry[2]:
            _write(*registry)
        undo.pop_all()


def project_links(project_id, *, root=None, skills=(), tools=(), yes=False, remove=False, state=None,
                  discover=False, freeze=False, snapshot=None):
    """Enroll a checkout, reconcile a prior enrollment or undo it."""
    _require(sum(map(bool, (discover, freeze, remove))) <= 1, "conflicting project actions")
    _require(not (discover and skills), "discovery does not accept a skill allowlist")
    project_id = _identifier(project_id)
    registry = _registry(state) / (project_id + ".json")
    with tool_lock("project-links", state) if yes else nullcontext():
        raw = _file(registry)
        saved = json.loads(raw) if raw is not None else {}
        _require(raw is None or (isinstance(saved, dict) and isinstance(saved.get("binding"), dict)
                                 and isinstance(saved.get("links"), list)), "invalid project link ledger")
        canonical = configured_local_root().expanduser().resolve()
        if root is not None:
            _require((skills or discover) and tools and not remove and not freeze,
                     "binding requires tools and either discovery or skills")
            spec = dict(root=str(Path(root).expanduser()), project_id=project_id, canonical=str(canonical),
                        skills=sorted(set(skills)), tools=sorted(set(tools)))
            if saved and discover:
                _require(all(saved["binding"][k] == spec[k] for k in ("root", "canonical", "project_id", "tools")),
                         "remove the previous binding before changing it")
                spec = saved["binding"]
            else:
                _require(not saved or saved["binding"] == spec, "remove the previous binding before changing it")
        else:
            _require(saved and not skills and not tools, "expected an existing binding without overrides")
            spec = saved["binding"]
        if discover:
            spec["discover"] = True
        if freeze:
            _require(spec.pop("discover", False) is True, "expected a discovery binding")
        root = _project(spec["root"])
        _require(spec["project_id"] == project_id and spec["canonical"] == str(canonical),
                 "binding identity or canonical root changed")
        _require(root != canonical and root not in canonical.parents and canonical not in root.parents,
                 "canonical and project roots must be separate")
        _require(remove or canonical.is_dir(), "canonical store unavailable")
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
        candidates = set(published) if automatic else prior
        pairs = {}
        wanted = set()
        selected = set()
        for name in sorted(prior | candidates):
            source = canonical / _identifier(name)
            targets = set()
            if not remove and name in candidates:
                targets = _eligible(source, project_id, root, published.get(name))
            for tool in spec["tools"]:
                rel = PROJECT_TOOL_DIRS[tool] + "/" + name
                pairs[rel] = source
                if tool in enabled and tool in targets:
                    selected.add(name)
                    wanted.add(rel)
        previous = set(saved.get("links", []))
        _require(previous <= pairs.keys(), "inconsistent project link ledger")
        if automatic and not remove:
            spec["skills"] = sorted(selected)
        if not saved and not automatic:
            _require(wanted == pairs.keys(), "each selected package must match the project and all tools")
        folders = sorted({p.split("/")[0] for p in previous | wanted})
        tracked = _git(root, "ls-files", "-z", "--", *folders) if folders else b""
        tracked = set(os.fsdecode(tracked).split("\0"))
        actions = {}
        for rel in sorted(previous | wanted):
            entry = root / rel
            _require(entry.parent.resolve() == entry.parent, f"redirected project directory: {entry}")
            _require(not any(p == rel or p.startswith(rel + "/") or rel.startswith(p + "/")
                             for p in tracked if p), f"tracked project path: {rel}")
            if os.path.lexists(entry):
                _require(rel in previous and entry.is_symlink() and os.readlink(entry) == str(pairs[rel]),
                         f"unmanaged or changed entry: {entry}")
                actions[rel] = "ok" if rel in wanted else "retire"
            else:
                actions[rel] = "link" if rel in wanted else "absent"
        exclude = _exclusions(root, project_id, previous, wanted)
        updated = {"binding": spec, "links": sorted(wanted)}
        updated["created_exclude"] = saved.get("created_exclude", exclude[1] is None)
        if not wanted and not exclude[2] and updated["created_exclude"]:
            exclude = (*exclude[:2], None)
        contents = None if remove else (json.dumps(updated, indent=2, sort_keys=True) + "\n").encode()
        if yes:
            _apply(root, canonical, actions, exclude, (registry, raw, contents), wanted)
        return {"binding": spec, "dry_run": not yes, "remove": remove, "actions": actions,
                "summary": {a: list(actions.values()).count(a) for a in sorted(set(actions.values()))}}


def reconcile_projects(canonical, *, state=None, yes=False, snapshot=None):
    """Run on the existing fanout schedule, isolated from global distribution."""
    registry = _registry(state)
    if not registry.is_dir() or canonical.resolve() != configured_local_root().expanduser().resolve():
        return {}
    results = {}
    for path in sorted(registry.glob("*.json")):
        try:
            results[path.stem] = project_links(path.stem, state=state, yes=yes, snapshot=snapshot)["summary"]
        except Exception as exc:
            results[path.stem] = {"error": str(exc)}
    return results


def bound_roots(canonical, *, state=None):
    """Only report enrolled tool roots with an actual managed entry."""
    registry = _registry(state)
    if not registry.is_dir():
        return
    for path in sorted(registry.glob("*.json")):
        try:
            record = json.loads(_file(path))
            spec = record["binding"]
            if spec["canonical"] != str(canonical.resolve()):
                continue
            root = Path(spec["root"])
            if (not root.is_absolute() or root.resolve() != root or root in (Path.home(), Path("/"))
                    or not (root / ".git").is_dir() or (root / ".git").is_symlink()):
                continue
            for tool in spec["tools"]:
                folder = root / PROJECT_TOOL_DIRS[tool]
                if folder.resolve() != folder:
                    continue
                for name in spec["skills"]:
                    entry = folder / _identifier(name)
                    if (str(entry.relative_to(root)) in record["links"] and entry.is_symlink()
                            and os.readlink(entry) == str(canonical.resolve() / name)
                            and entry.resolve() == canonical.resolve() / name
                            and (entry / "SKILL.md").is_file()):
                        yield tool, folder
                        break
        except (ConfigError, KeyError, TypeError, ValueError, RuntimeError, OSError):
            continue
