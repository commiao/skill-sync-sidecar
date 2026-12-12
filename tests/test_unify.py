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
