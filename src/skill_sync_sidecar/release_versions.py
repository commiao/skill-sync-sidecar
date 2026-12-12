"""Compare observed copies with the project's installed, versioned Mac release."""
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Optional

from .local_skill import publication_content_hash
from .model import SkillRecord
from .scanner import hash_skill_files, scan_skill


def _payload(record):
    return hash_skill_files([f for f in record.files if f.path != "manifest.json"])


def _git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL, timeout=3,
    )


@lru_cache(maxsize=128)
def _reference(directory, skill_id):
    path = directory / "skills" / skill_id
    if not (path / "SKILL.md").is_file() or directory not in path.resolve().parents:
        return None
    record = scan_skill("released", path, path / "SKILL.md")
    provenance = record.management.get("provenance")
    if record.skill_id != skill_id or not isinstance(provenance, dict):
        return None
    return publication_content_hash(record), _payload(record), provenance.get("repository")


@lru_cache(maxsize=128)
def _prior_payloads(repo, commit, skill_id):
    # Git trees let us distinguish a previous version from an independent edit.
    # Older history outside the lookup window stays unclassified.
    folder = "skills/" + skill_id
    result = []
    history = _git(repo, "log", "-16", "--format=%H", commit, "--", folder).splitlines()
    for revision in history:
        entries = {}
        for line in _git(repo, "ls-tree", "-rz", revision.decode() + ":" + folder).split(b"\0"):
            if not line:
                continue
            header, name = line.split(b"\t", 1)
            if name != b"manifest.json":
                entries[name.decode()] = header.split()[-1].decode()
        if entries:
            result.append(entries)
    return result


def release_version(record: SkillRecord, publish_hash: Optional[str], share: Path) -> Optional[dict]:
    project = record.management.get("project")
    provider = project.get("id") if isinstance(project, dict) else None
    provenance = record.management.get("provenance")
    repository = provenance.get("repository") if isinstance(provenance, dict) else None
    if not isinstance(repository, str) or not repository or not all(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", key)
                                 for key in (provider, record.skill_id)):
        return None
    try:
        base = share / provider
        directory = (base / "current").resolve()
        if directory.parent != (base / "releases").resolve():
            return None
        receipt = json.loads((directory / "RELEASE.json").read_text())
        commit = receipt["commit"]
        if receipt["name"] != provider or not re.fullmatch(r"[a-f0-9]{40}", commit) or directory.name != commit:
            return None
        ref = _reference(directory, record.skill_id)
        if not ref or not ref[0] or ref[2] != repository:
            return None
        latest, body, _ = ref
        state = "different"
        if latest in (record.content_hash, publish_hash):
            state = "current"
        elif body == _payload(record):
            state = "metadata"
        else:
            try:
                history = _prior_payloads(receipt["repo"], commit, record.skill_id)
                if history:
                    blobs = {}
                    for file in record.files:
                        if file.path != "manifest.json":
                            data = (record.path / file.path).read_bytes()
                            blobs[file.path] = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
                    if blobs in history:
                        state = "behind"
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                pass
        return {"repository": repository, "commit": commit, "content_hash": latest, "copy_state": state}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None
