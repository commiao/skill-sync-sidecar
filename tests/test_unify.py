import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_sync_sidecar import unify
from skill_sync_sidecar.approved_push import _write_sync_base_record
from skill_sync_sidecar.fanout import FanoutTool
from skill_sync_sidecar.local_skill import LocalSkillError, publication_content_hash
from skill_sync_sidecar.protect import make_writable
from skill_sync_sidecar.remote import FileRemote, upload_snapshot
from skill_sync_sidecar.scanner import scan_roots
from skill_sync_sidecar.snapshot import write_snapshot


class UnifyTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.addCleanup(make_writable, self.root)
        self.central = self.root / "central/demo"
        self.tool = self.root / "tool/demo"
        self.other = self.root / "other/demo"
        self.remote = FileRemote(self.root / "remote")
        base = self.root / "base.json"
        def skill(path, body):
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text("---\nname: demo\ndescription: Demo\n---\n" + body)
            (path / "manifest.json").write_text(json.dumps({
                "skill_id": "demo", "scope": "global", "project": {"id": "provider"},
                "provenance": {"repository": "source"}}))
        skill(self.central, "old")
        skill(self.tool, "latest")
        skill(self.other, "other")
        write_snapshot(scan_roots(["central=" + str(self.central.parent)]), self.root / "cache", "base")
        upload_snapshot(self.root / "cache", self.remote)
        index = json.loads(self.remote.get_bytes("index.json"))
        _write_sync_base_record(self.central.parent, index, "", out=base)
        tools = [FanoutTool(n, self.root / n, "link", frozenset({n})) for n in ("tool", "other")]
        digest = publication_content_hash(unify._read(self.tool, "demo"))
        self.data = dict(path=str(self.tool), skill_id="demo", digest=digest, remote_hash=index["skills"][0]["content_hash"])
        for key, value in [
            ("configured_local_root", self.central.parent), ("sidecar_state_dir", self.root),
            ("configured_base_record", base), ("configured_tools", tools),
            ("managed_tool_roots", [("tool",), ("other",)]),
            ("release_version", {"repository": "source", "content_hash": digest, "copy_state": "current"}),
        ]:
            p = patch.object(unify, key, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = patch("skill_sync_sidecar.fanout.sidecar_state_dir", return_value=self.root)
        p.start()
        self.addCleanup(p.stop)

    def run_action(self, yes=False, publish=True):
        result = unify.unify_local_skill(self.data, self.remote, "", yes=yes, allow_publish=publish)
        self.data["revision"] = result["revision"]
        return result

    def publish_new(self, *, yes=True, writes=True):
        from skill_sync_sidecar.operator_executor import publish_selected_tool_skill
        with patch("skill_sync_sidecar.operator_executor._local_publish_remote", return_value=(self.remote, "")), \
                patch("skill_sync_sidecar.operator_executor.configured_base_record", return_value=None):
            return publish_selected_tool_skill(self.source, yes=yes, allow_local_writes=writes)

    def new_source(self):
        self.source = self.root / ".cursor/skills/fresh"
        self.source.mkdir(parents=True)
        (self.source / "SKILL.md").write_text("---\nname: fresh\ndescription: fresh\n---\nnew")
        (self.source / "manifest.json").write_text(json.dumps({"targets": ["tool", "other"]}))
        self.fresh = self.central.parent / "fresh"
        self.links = [p.parent / "fresh" for p in (self.tool, self.other)]

    def test_explicit_adoption_migrates_verified_local_only_source_and_keeps_backup(self):
        from skill_sync_sidecar.operator_executor import publish_selected_tool_skill
        self.new_source()
        local = self.root / "local-only/fresh"
        local.parent.mkdir()
        self.source.rename(local)
        (local / "_skillhub_meta.json").write_text('{"source":"marketplace"}')
        self.links[0].symlink_to(local, target_is_directory=True)
        with patch("skill_sync_sidecar.operator_executor._local_publish_remote", return_value=(self.remote, "")), \
                patch("skill_sync_sidecar.operator_executor.configured_base_record", return_value=None):
            receipt = publish_selected_tool_skill(self.links[0], yes=True, allow_local_writes=True, adopt_marketplace=True)
        self.assertTrue(receipt["distribution"]["ok"], receipt)
        for path in [local, *self.links]:
            self.assertTrue(path.is_symlink() and path.samefile(self.fresh))
        backup = Path(receipt["distribution"]["backup_path"])
        self.assertTrue((backup / "local-only/fresh/SKILL.md").is_file())

    def test_first_upload_stages_only_the_uploaded_skill_and_links_it(self):
        from skill_sync_sidecar.protect import is_readonly
        self.new_source()
        self.assertTrue(self.publish_new(yes=False)["distribution"]["planned"])
        self.assertFalse(self.fresh.exists())
        self.assertFalse(any(p.exists() for p in self.links))
        receipt = self.publish_new()
        self.assertTrue(receipt["distribution"]["ok"], receipt)
        self.assertTrue(is_readonly(self.fresh))
        self.assertEqual(unify._read(self.fresh, "fresh").content_hash, receipt["item"]["local_hash"])
        for path in self.links:
            self.assertTrue(path.is_symlink() and path.samefile(self.fresh))
        self.assertFalse(self.source.is_symlink())
        self.assertFalse(self.tool.is_symlink())
        self.assertTrue((self.tool / "SKILL.md").read_text().endswith("latest"))

    def test_matching_tool_is_backed_up_and_conflict_is_preserved(self):
        self.new_source()
        self.source.rename(self.links[0])
        self.source = self.links[0]
        self.links[1].mkdir()
        (self.links[1] / "SKILL.md").write_text("different")
        result = self.publish_new()["distribution"]
        self.assertEqual(result["conflicts"], ["other"])
        self.assertTrue(self.source.is_symlink() and self.source.samefile(self.fresh))
        self.assertTrue((Path(result["backup_path"]) / "tool/fresh/SKILL.md").is_file())
        self.assertEqual((self.links[1] / "SKILL.md").read_text(), "different")

    def test_no_implicit_local_write_without_permission_or_on_failed_upload(self):
        self.new_source()
        with patch("skill_sync_sidecar.local_skill.upload_snapshot", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.publish_new()
        self.assertFalse(self.fresh.exists())
        self.assertIsNone(self.publish_new(writes=False)["distribution"])
        self.assertFalse(self.fresh.exists())

    def test_first_upload_respects_targets_and_foreign_links(self):
        self.new_source()
        (self.source / "manifest.json").write_text(json.dumps({"targets": ["tool"]}))
        self.links[0].symlink_to(self.other)
        dist = self.publish_new()["distribution"]
        self.assertEqual(dist["conflicts"], ["tool"])
        self.assertTrue(self.links[0].samefile(self.other))
        self.assertFalse(self.links[1].is_symlink())
        self.assertTrue(self.fresh.is_dir())

    def test_first_upload_never_replaces_a_different_canonical(self):
        self.new_source()
        self.fresh.mkdir()
        doc = self.fresh / "SKILL.md"
        doc.write_text("independent change")
        receipt = self.publish_new()
        self.assertFalse(receipt["distribution"]["ok"])
        self.assertEqual(doc.read_text(), "independent change")
        self.assertFalse(any(p.is_symlink() for p in self.links))

    def test_partial_link_failure_rolls_back_and_preserves_publish_receipt(self):
        self.new_source()
        real_link = Path.symlink_to
        def fail_second(path, *args, **kwargs):
            if path == self.links[0]:
                raise OSError("link failed")
            return real_link(path, *args, **kwargs)
        with patch.object(Path, "symlink_to", fail_second):
            receipt = self.publish_new()
        self.assertEqual(receipt["mode"], "publish")
        self.assertEqual(receipt["distribution"], {"ok": False, "error": "link failed"})
        self.assertFalse(self.fresh.exists())
        self.assertFalse(any(p.is_symlink() for p in self.links))
        self.assertEqual(json.loads(self.remote.get_bytes("index.json"))["snapshot_id"], receipt["snapshot_id"])

    def test_manual_install_from_repository_reuses_local_copy(self):
        from skill_sync_sidecar.apply import _apply_item
        target = self.root / "new/demo"
        tool = FanoutTool("new", target.parent, "link", frozenset({"new"}))
        item = dict(source_path=str(self.central), target_path=str(target),
                    backup_path=str(self.root / "backup"), scope="global")
        with patch("skill_sync_sidecar.config.configured_local_root", return_value=self.central.parent), \
             patch("skill_sync_sidecar.fanout.configured_tools", return_value=[tool]):
            _apply_item(item, "test")
        self.assertTrue(target.is_symlink() and target.samefile(self.central))

    def test_promote_one_tool_and_link_others(self):
        preview = self.run_action()
        self.assertTrue(preview["upload"])
        self.assertEqual(sorted(preview["copies"]), ["other", "tool"])
        self.assertFalse(self.tool.is_symlink())
        with self.assertRaises(LocalSkillError):
            self.run_action(True, False)
        result = self.run_action(True)
        self.assertTrue(self.tool.is_symlink() and self.other.is_symlink())
        self.assertTrue(self.tool.samefile(self.central) and self.other.samefile(self.central))
        self.assertEqual(unify._read(self.central, "demo").content_hash, self.data["digest"])
        self.assertEqual(json.loads(self.remote.get_bytes("index.json"))["skills"][0]["content_hash"], self.data["digest"])
        self.assertTrue((Path(result["backup_path"]) / "other/demo/SKILL.md").read_text().endswith("other"))

    def test_remote_current_local_only_and_rollback(self):
        self.run_action()
        self.run_action(True)
        self.data.update(path=str(self.central), remote_hash=self.data["digest"])
        self.other.unlink()
        self.other.mkdir()
        for f in self.central.iterdir():
            (self.other / f.name).write_bytes(f.read_bytes())
        self.assertFalse(self.run_action()["upload"])
        with patch.object(Path, "symlink_to", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                self.run_action(True, False)
        self.assertFalse(self.other.is_symlink())
        self.assertTrue((self.other / "SKILL.md").exists())
        with patch.object(self.remote, "put_bytes", side_effect=AssertionError("unexpected upload")):
            self.run_action(True, False)
        self.assertTrue(self.other.samefile(self.central))

    def test_wait_for_repository_before_switching(self):
        self.run_action()
        read = self.remote.get_bytes
        old = read("index.json")
        delayed = []

        def lag(path):
            result = read(path)
            if path == "index.json" and result != old and not delayed:
                self.assertFalse(self.tool.is_symlink())
                delayed.append(True)
                return old
            return result

        with patch.object(self.remote, "get_bytes", side_effect=lag), patch("skill_sync_sidecar.unify.time.sleep"):
            self.run_action(True)
        self.assertTrue(delayed)
        self.assertTrue(self.tool.samefile(self.central))

    def test_reject_changed_copy_stale_or_untrusted_source(self):
        self.run_action()
        (self.other / "SKILL.md").write_text("changed")
        with self.assertRaises(LocalSkillError):
            self.run_action(True)
        for path in (self.other, self.root / "external", self.root / "tool/../tool/demo"):
            self.data.update(path=str(path))
            with self.assertRaises(LocalSkillError):
                self.run_action()
        self.assertFalse(self.other.is_symlink())
        self.assertTrue((self.central / "SKILL.md").read_text().endswith("old"))
