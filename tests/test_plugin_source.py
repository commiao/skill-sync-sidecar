import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_sync_sidecar.dashboard import _compact_skill_inventory_summary, _skill_inventory_model
from skill_sync_sidecar.local_skill import LocalSkillError, publish_local_skill
from skill_sync_sidecar.operator_executor import publish_selected_tool_skill
from skill_sync_sidecar.plugin_source import plugin_source
from skill_sync_sidecar.tool_status import build_device_tool_status


class PluginSourceTest(unittest.TestCase):
    def test_plugin_link_and_integration_have_separate_lifecycles(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sample/skills/action"
            source.mkdir(parents=True)
            (source / "SKILL.md").write_text("---\nname: action\ndescription: test\n---\nTest")
            manifest = root / "sample/.codex-plugin/plugin.json"
            manifest.parent.mkdir()
            manifest.write_text(json.dumps({"name": "sample"}))
            tools = root / "tools"
            tools.mkdir()
            (tools / "action").symlink_to(source, target_is_directory=True)
            standalone = tools / "sample"
            standalone.mkdir()
            (standalone / "SKILL.md").write_text("# Sample")
            (standalone / "openclaw.plugin.json").write_text('{"id":"sample"}')
            report = build_device_tool_status(tool_roots=[("cursor", "Cursor", (tools,), "skills")])
            items = {s["skill_id"]:s for s in report[0]["skill_items"]}
            self.assertEqual(items["action"]["plugin"]["kind"], "managed")
            self.assertEqual(items["sample"]["plugin"], {"id":"sample","kind":"integration","host":"OpenClaw"})
            with patch("skill_sync_sidecar.operator_executor._local_publish_remote") as remote:
                for yes in (False, True):
                    with self.assertRaisesRegex(LocalSkillError, "插件托管"):
                        publish_selected_tool_skill(tools / "action/SKILL.md", yes=yes)
                remote.assert_not_called()
            with self.assertRaisesRegex(LocalSkillError, "插件托管"):
                publish_local_skill(tools, root, "action", None, yes=True)
            manifest.write_text("invalid")
            self.assertIsNone(plugin_source(source))

    def test_old_peer_cache_paths_and_ordinary_external_links(self):
        old = dict(skill_id="one",path="/tools/one",source_path=r"C:\Users\me\.claude\plugins\cache\publisher\pkg\1.2\skills\one")
        plain = dict(skill_id="two",path="/tools/two",source_path="/work/pkg/skills/two")
        groups = [{"device_id":"mac","tools":[{"id":"cursor","skill_items":[old,plain]}]}]
        inv = _skill_inventory_model(groups, central_skills=[], blocked_items=[])
        self.assertEqual((inv["plugin_managed"],inv["unpublished"]),(1,1))
        self.assertEqual(_compact_skill_inventory_summary(inv)["publishable"],1)
        self.assertIn("插件托管",inv["items"][0]["action"])
        self.assertEqual(inv["items"][0]["installations"][0]["plugin"]["id"],"pkg")
