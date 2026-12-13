import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_sync_sidecar.dashboard import _compact_skill_inventory_summary, _skill_inventory_model
from skill_sync_sidecar.local_skill import LocalSkillError, analyze_local_skill, publish_local_skill
from skill_sync_sidecar.operator_executor import publish_selected_tool_skill
from skill_sync_sidecar.remote import FileRemote, RemoteError, upload_snapshot
from skill_sync_sidecar.scanner import scan_roots
from skill_sync_sidecar.snapshot import write_snapshot
from skill_sync_sidecar.sync_apply import execute_sync_apply
from skill_sync_sidecar.tool_status import build_device_tool_status


class PublicationPolicyTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.skills = self.root / "skills"
        self.skills.mkdir()
        self.cache = self.root / "cache"
        self.remote = FileRemote(self.root / "remote")
        write_snapshot(scan_roots([f"test={self.skills}"]), self.cache)
        upload_snapshot(self.cache, self.remote)
        for name in ["mine", "store", "ordinary", "declared"]:
            path = self.skills / name
            path.mkdir()
            (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Test\n---\nTest")
        (self.skills / "mine/manifest.json").write_text('{"scope":"personal"}')
        (self.skills / "mine/_skillhub_meta.json").write_text('{"source":"marketplace"}')
        (self.skills / "ordinary/_skillhub_meta.json").write_text('invalid')
        (self.skills / "store/_skillhub_meta.json").write_text('{"source":"marketplace"}')
        (self.skills / "declared/manifest.json").write_text('{"provenance":{"source":"marketplace"}}')

    def test_aliases_gateway_and_summary(self):
        aliases = self.root / "aliases"
        aliases.mkdir()
        for path in self.skills.iterdir():
            (aliases / path.name).symlink_to(path, target_is_directory=True)
        tools = build_device_tool_status([("example", "Example", [aliases], "skills")])
        inv = _skill_inventory_model([{"device_id": "mac", "tools": tools}], central_skills=[], blocked_items=[])
        self.assertEqual((inv["personal"], inv["marketplace"], inv["unpublished"]), (1, 2, 1))
        self.assertEqual(_compact_skill_inventory_summary(inv)["publishable"], 1)
        self.assertEqual(analyze_local_skill(aliases / "mine")["publication_policy"], "personal")
        self.assertEqual(analyze_local_skill(aliases / "store")["publication_policy"], "marketplace")
        self.assertIsNone(analyze_local_skill(aliases / "ordinary")["publication_policy"])

    def test_private_and_implicit_market_publish_blocked_before_io(self):
        with patch("skill_sync_sidecar.operator_executor._local_publish_remote") as remote:
            for yes in (True, False):
                for name, reason in (("mine","个人私有"), ("store","市场安装")):
                    with self.assertRaisesRegex(LocalSkillError, reason):
                        publish_selected_tool_skill(self.skills / name, yes=yes)
                    with self.assertRaisesRegex(LocalSkillError, reason):
                        publish_local_skill(self.skills, self.cache, name, self.remote, yes=yes)
                with self.assertRaisesRegex(LocalSkillError, "个人私有"):
                    publish_selected_tool_skill(self.skills / "mine", yes=yes, adopt_marketplace=True)
            remote.assert_not_called()
        write_snapshot(scan_roots([f"test={self.skills}"]), self.cache)
        with self.assertRaisesRegex(RemoteError,"个人私有"):
            upload_snapshot(self.cache, self.remote)
        self.assertEqual(json.loads(self.remote.get_bytes("index.json"))["skills"], [])

    def test_automatic_push_skips_local_only_files_and_index_entries(self):
        execute_sync_apply(self.skills, self.cache, allow_new=True, remote=self.remote)
        result = json.loads(self.remote.get_bytes("index.json"))
        self.assertEqual([entry["skill_id"] for entry in result["skills"]], ["ordinary"])
        self.assertEqual(len(list((self.root / "remote").rglob("*.zip"))), 1)

    def test_adopt_only_on_explicit_request_and_never_overwrite_homonym(self):
        with patch("skill_sync_sidecar.operator_executor._local_publish_remote", return_value=(self.remote, "")), \
                patch("skill_sync_sidecar.operator_executor.configured_base_record", return_value=None):
            source = self.skills / "store"
            self.assertTrue(publish_selected_tool_skill(source, adopt_marketplace=True)["safe_to_push"])
            self.assertEqual(json.loads(self.remote.get_bytes("index.json"))["skills"], [])
            result = publish_selected_tool_skill(source, yes=True, adopt_marketplace=True)
            self.assertEqual(result["mode"], "publish")
            with self.assertRaisesRegex(LocalSkillError, "同名"):
                publish_selected_tool_skill(source, yes=True, adopt_marketplace=True)
            index = json.loads(self.remote.get_bytes("index.json"))
            self.assertEqual([s["skill_id"] for s in index["skills"]], ["store"])
