"""Classify local publication intent without relying on skill names or tool aliases."""
import json
from typing import Optional

from .model import SkillRecord


def declared_policy(skill: dict) -> Optional[str]:
    if skill.get("scope") == "personal" or skill.get("publication_policy") == "personal":
        return "personal"
    if skill.get("publication_policy") == "marketplace":
        return "marketplace"
    provenance = skill.get("provenance")
    if isinstance(provenance, dict) and provenance.get("source") == "marketplace":
        return "marketplace"
    return None


def publication_policy(record: SkillRecord) -> Optional[str]:
    policy = declared_policy({"scope": record.scope, **record.management})
    if policy:
        return policy
    metadata = record.path / "_skillhub_meta.json"
    try:
        if not metadata.is_file() or metadata.is_symlink() or metadata.stat().st_size > 65536:
            return None
        data = json.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("source") == "marketplace":
        return "marketplace"
    return None
