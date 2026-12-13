import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_sync_sidecar.dashboard import _compact_skill_inventory_summary, _skill_inventory_model
from skill_sync_sidecar.local_skill import LocalSkillError, install_local_skill, publish_local_skill
from skill_sync_sidecar.operator_executor import publish_selected_tool_skill, run_mac_tool_uninstall
from skill_sync_sidecar.tool_source import tool_owner
from skill_sync_sidecar.tool_status import build_device_tool_status


class ToolSourceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def skill(self, relative):
        path = self.home / relative
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(f"---\nname: {path.name}\ndescription: test\n---\nTest")
        return path

    def test_official_roots_and_links_are_read_only(self):
        state = self.home / ".lark-cli/skills-state.json"
        state.parent.mkdir()
        state.write_text(json.dumps({"official_skills": ["lark-im"]}))
        with patch("skill_sync_sidecar.operator_executor._local_publish_remote") as remote:
            for root, name, owner in [
                (".cursor/skills-cursor", "canvas", "Cursor"),
                (".codex/skills/.system", "imagegen", "Codex"),
                (".agents/skills", "lark-im", "飞书 / Lark"),
            ]:
                source = self.skill(f"{root}/{name}")
                alias = self.home / ".claude/skills" / name
                alias.parent.mkdir(parents=True, exist_ok=True)
                alias.symlink_to(source, target_is_directory=True)
                for yes in (False, True):
                    with self.assertRaisesRegex(LocalSkillError, "工具托管"):
                        publish_selected_tool_skill(alias / "SKILL.md", yes=yes)
                    with self.assertRaisesRegex(LocalSkillError, "工具托管"):
                        publish_local_skill(source.parent, self.home, name, None, yes=yes)
                with self.assertRaisesRegex(LocalSkillError, "工具托管"):
                    install_local_skill(alias, yes=True, allow_local_writes=True)
                self.assertFalse(run_mac_tool_uninstall("claude-code", [name])["safe_to_uninstall"])
                self.assertTrue(alias.is_symlink())
                self.assertEqual(tool_owner(alias), owner)
                self.assertIsNone(tool_owner(self.skill(f"canonical/{name}")))
            remote.assert_not_called()
        result = build_device_tool_status([("claude-code", "Claude", (alias.parent,), "skills")])
        self.assertEqual({a["managed_by"] for a in result[0]["skill_items"]}, {"Cursor", "Codex", "飞书 / Lark"})
        self.assertIsNone(tool_owner(self.skill(".agents/skills/lark-private")))
        state.write_text("bad data")
        self.assertIsNone(tool_owner(alias))

    def test_gateway_uses_peer_evidence_and_excludes_managed_from_unpublished(self):
        skills = [
            dict(skill_id="one", storage="cursor_builtin", path="/skills/one"),
            dict(skill_id="two", path=r"C:\Users\me\.codex\skills\.system\two"),
            dict(skill_id="three", path="/skills/three", managed_by="飞书 / Lark"),
            dict(skill_id="four", path="/skills/four", storage="tool_builtin"),
            dict(skill_id="own", path="/skills/own"),
        ]
        groups = [{"device_id":"mac","tools":[{"id":"other","name":"Other","skill_items":skills}]}]
        inv = _skill_inventory_model(groups, central_skills=[], blocked_items=[])
        self.assertEqual((inv["tool_managed"], inv["unpublished"]), (4, 1))
        self.assertEqual(_compact_skill_inventory_summary(inv)["publishable"], 1)
        self.assertEqual(sum("工具托管" in item["action"] for item in inv["items"]), 4)
