import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from skill_sync_sidecar.apply import rollback_apply_record
from skill_sync_sidecar.stage import stage_skill
from skill_sync_sidecar.daemon import run_sync_daemon
from skill_sync_sidecar.remote import open_remote, upload_snapshot
from skill_sync_sidecar.scanner import scan_roots
from skill_sync_sidecar.snapshot import write_snapshot


class OpenClawPullTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.local = self.root / "local"
        self.source = self.root / "source"
        self.remote = open_remote((self.root / "remote").as_uri())
        self.base = self.root / "base.json"
        self.skill(self.local, "old", "v1", folder="old-search")
        self.skill(self.local, "conflict", "v1")
        self.skill(self.local, "excluded", "v1")
        self.skill(self.local, "deleted", "v1")
        self.original = self.hashes()
        self.base.write_text(json.dumps({"applied": [
            {"skill_id": n, "content_hash": h} for n, h in self.original.items()
        ]}))
        self.skill(self.local, "conflict", "mine")
        self.skill(self.local, "private-copy", "local")
        self.skill(self.source, "conflict", "theirs")
        self.skill(self.source, "old", "v2")
        self.skill(self.source, "new", "fresh")
        self.skill(self.source, "excluded", "v2", targets=["cursor"])
        self.skill(self.source, "project", "private", scope="project")
        (self.local / "old-search/.git").mkdir()
        (self.local / "old-search/.git/keep").write_text("preserve")

    def skill(self, root, name, text, folder=None, **extra):
        path = root / (folder or name)
        path.mkdir(parents=True, exist_ok=True)
        (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: example\n---\n{text}")
        manifest = dict(skill_id=name, scope="global", targets=["openclaw"], protocol_version=0)
        manifest.update(extra)
        (path / "manifest.json").write_text(json.dumps(manifest))

    def hashes(self):
        return {s.skill_id: s.content_hash for s in scan_roots([f"test={self.local}"]).skills}

    def cycle(self, enabled=True, allow_new=True, dry_run=False, policy="pull-only", corrupt=None):
        snap = self.root / "snapshot"
        write_snapshot(scan_roots([f"test={self.source}"]), snap, "v2")
        if corrupt:
            entry = next(i for i in json.loads((snap / "index.json").read_text())["skills"]
                         if i["skill_id"] == corrupt)
            (snap / entry["archive"]).write_bytes(b"broken")
        upload_snapshot(snap, self.remote, "current")
        with patch.dict(os.environ, {"SKILL_SYNC_OPENCLAW_PULL": "1" if enabled else ""}):
            state = run_sync_daemon(
                self.local, self.remote, "current", self.root / "cache", self.root / "work",
                last_applied_record=self.base, base_record_file=self.base,
                allow_new=allow_new, writer_policy=policy, target="mixed-scope-root",
                dry_run=dry_run, max_cycles=1)
        return state["cycles"][-1]

    def test_partial_pull_preserves_conflicts_paths_and_baselines(self):
        cycle = self.cycle()
        self.assertEqual(cycle["status"], "blocked")
        self.assertEqual(cycle["applied"], 2)
        self.assertEqual(cycle["uploaded"], 0)
        self.assertEqual(cycle["conflicts"], 1)
        self.assertFalse((self.local / "old").exists())
        self.assertEqual((self.local / "old-search/.git/keep").read_text(), "preserve")
        self.assertTrue((self.local / "old-search/SKILL.md").read_text().endswith("v2"))
        self.assertTrue((self.local / "conflict/SKILL.md").read_text().endswith("mine"))
        base = {r["skill_id"]: r["content_hash"] for r in json.loads(self.base.read_text())["applied"]}
        self.assertEqual(base, dict(self.original, old=self.hashes()["old"], new=self.hashes()["new"]))
        self.assertEqual(self.hashes()["excluded"], self.original["excluded"])
        self.assertNotIn("project", self.hashes())
        self.assertEqual(self.cycle()["applied"], 0)

    def test_no_mutation_outside_profile_or_during_preview(self):
        before = self.hashes(), self.base.read_bytes()
        for args in (dict(enabled=False), dict(dry_run=True), dict(policy="push-pull")):
            self.assertEqual(self.cycle(**args)["applied"], 0)
            self.assertEqual((self.hashes(), self.base.read_bytes()), before)

    def test_allow_new_is_respected(self):
        self.assertEqual(self.cycle(allow_new=False)["applied"], 1)
        self.assertFalse((self.local / "new").exists())

    def test_unmanaged_destination_and_marketplace_are_not_replaced(self):
        self.skill(self.source, "market", "market", provenance={"source": "marketplace"})
        (self.local / "new").mkdir()
        (self.local / "new/data").write_text("keep")
        self.assertEqual(self.cycle()["applied"], 1)
        self.assertEqual((self.local / "new/data").read_text(), "keep")
        self.assertNotIn("market", self.hashes())

    def test_corrupt_archive_is_isolated_even_with_conflicts(self):
        cycle = self.cycle(corrupt="old")
        self.assertEqual(set(cycle["failed"]), {"old"})
        self.assertEqual(set(cycle["receipts"]), {"new"})
        self.assertEqual(self.hashes()["old"], self.original["old"])
        self.assertEqual(cycle["conflicts"], 1)

    def test_changed_while_staging_is_not_overwritten(self):
        def stage(cache, root, entry):
            if entry["skill_id"] == "old":
                (self.local / "old-search/SKILL.md").write_text("editing")
            return stage_skill(cache, root, entry)
        with patch("skill_sync_sidecar.openclaw_pull.stage_skill", stage):
            cycle = self.cycle()
        self.assertIn("old", cycle["failed"])
        self.assertEqual((self.local / "old-search/SKILL.md").read_text(), "editing")
        self.assertEqual(cycle["applied"], 1)

    def test_metadata_only_preserves_private_tree_and_can_rollback(self):
        self.skill(self.source, "old", "v1", ownership="self")
        folder = self.local / "old-search"
        inode = (folder / "SKILL.md").stat().st_ino
        cycle = self.cycle()
        self.assertEqual((folder / "SKILL.md").stat().st_ino, inode)
        self.assertEqual(json.loads((folder / "manifest.json").read_text())["ownership"], "self")
        (folder / ".git/keep").write_text("changed")
        rollback_apply_record(Path(cycle["receipts"]["old"]))
        self.assertEqual(self.hashes()["old"], self.original["old"])
        self.assertEqual((folder / ".git/keep").read_text(), "changed")

    def test_conflict_package_failure_does_not_prevent_safe_pulls(self):
        cycle = self.cycle(corrupt="conflict")
        self.assertIn("conflicts", cycle["report_errors"])
        self.assertEqual(cycle["conflicts"], 1)
        self.assertEqual(cycle["applied"], 2)
        self.assertTrue((self.local / "conflict/SKILL.md").read_text().endswith("mine"))

    def test_blocked_and_skipped_without_receipts_leave_baseline_intact(self):
        before = self.base.read_bytes()
        self.skill(self.source, "old", "v2", targets=["cursor"])
        self.assertEqual(self.cycle(allow_new=False)["applied"], 0)
        self.assertEqual(self.base.read_bytes(), before)

    def test_workspace_inference_does_not_override_verified_legacy_base(self):
        self.local = self.root / "clawd/skills"
        self.skill(self.local, "old", "v1")
        self.skill(self.local, "explicit", "v1", scope="project")
        (self.local.parent / ".git").mkdir()
        (self.local.parent / "AGENTS.md").write_text("workspace")
        (self.local / "old/manifest.json").unlink()
        before = self.hashes()
        self.base.write_text(json.dumps({"applied": [
            {"skill_id": n, "content_hash": h} for n, h in before.items()
        ]}))
        self.skill(self.source, "explicit", "v2")
        cycle = self.cycle(allow_new=False)
        self.assertEqual(set(cycle["receipts"]), {"old"})
        self.assertTrue((self.local / "old/SKILL.md").read_text().endswith("v2"))
        self.assertIn("explicit", cycle["failed"])
        self.assertEqual(self.hashes()["explicit"], before["explicit"])
        self.assertEqual(self.cycle(allow_new=False)["applied"], 0)
