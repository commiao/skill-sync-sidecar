import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from skill_sync_sidecar import cli
from skill_sync_sidecar.config import ConfigError
from skill_sync_sidecar.fanout import FanoutScheduler, FanoutTool, build_fanout_plan
from skill_sync_sidecar.project_links import project_links, bound_roots
from skill_sync_sidecar.project_tools import PROJECT_TOOL_DIRS
from skill_sync_sidecar.tool_status import build_device_tool_status


class ProjectLinksTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.repo = self.base / "repo with spaces"
        self.repo.mkdir()
        self.git("init", "-q")
        self.exclude = self.repo / ".git/info/exclude"
        self.exclude.parent.mkdir(exist_ok=True)
        self.exclude.write_bytes(b"# keep user rules\n*.tmp")
        self.canonical = self.base / "library"
        self.state = self.base / "state"
        self.ids = ["example-core", "example-client"]
        self.tools = ["codex", "cursor", "qoder"]
        self.configured = []
        for tool in self.tools:
            root = self.base / tool
            root.mkdir()
            self.configured.append(FanoutTool(tool, root, "link", frozenset([tool])))
        for name in self.ids:
            source = self.canonical / name
            source.mkdir(parents=True)
            (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\n\nExample\n")
            (source / "manifest.json").write_text(json.dumps({
                "skill_id": name, "scope": "project", "project": {"id": "demo"}, "targets": self.tools,
            }))
        for name, value in [("configured_tools", self.configured), ("configured_local_root", self.canonical)]:
            mock = patch("skill_sync_sidecar.project_links." + name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        registry = patch("skill_sync_sidecar.project_links.assert_tool_not_removed")
        self.registered = registry.start()
        self.addCleanup(registry.stop)
        self.args = dict(root=self.repo, skills=self.ids, tools=self.tools)
        self.entry = self.repo / ".agents/skills" / self.ids[0]

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args])

    def enroll(self, yes=True):
        return project_links("demo", state=self.state, yes=yes, **self.args)

    def reconcile(self, remove=False):
        return project_links("demo", state=self.state, yes=True, remove=remove)

    def change(self, **updates):
        f = self.canonical / self.ids[0] / "manifest.json"
        f.write_text(json.dumps({**json.loads(f.read_text()), **updates}))

    def test_only_explicit_links_visible_in_inventory_and_ignored_by_git(self):
        before = self.exclude.read_bytes()
        self.assertEqual(self.enroll(False)["summary"], {"link": 6})
        self.assertFalse(self.state.exists())
        self.assertFalse(self.entry.parent.exists())
        self.assertEqual(self.exclude.read_bytes(), before)
        self.assertEqual(self.enroll()["summary"], {"link": 6})
        self.assertEqual(self.reconcile()["summary"], {"ok": 6})
        self.assertEqual(self.git("status", "--porcelain"), b"")
        (self.entry.parent / "unrelated").touch()
        self.assertIn(b"unrelated", self.git("ls-files", "--others", "--exclude-standard"))
        self.assertTrue(all(not list(t.root.iterdir()) for t in self.configured))
        roots = dict(bound_roots(self.canonical, state=self.state))
        self.assertEqual(set(roots), set(self.tools))
        for tool in self.tools:
            self.assertEqual(roots[tool], self.repo / PROJECT_TOOL_DIRS[tool])
            with patch("skill_sync_sidecar.tool_status.configured_local_root", return_value=self.canonical):
                status, = build_device_tool_status([(tool, tool, [roots[tool]], "test")])
            self.assertEqual({x["storage"] for x in status["skill_items"]}, {"canonical_link"})
            self.assertEqual({x["skill_id"] for x in status["skill_items"]}, set(self.ids))
        original = self.entry.lstat().st_ino
        (self.canonical / self.ids[0] / "SKILL.md").write_text("updated")
        self.assertEqual((self.entry / "SKILL.md").read_text(), "updated")
        self.assertEqual(self.entry.lstat().st_ino, original)
        with self.exclude.open("ab") as f:
            f.write(b"\n# user addition\n")
        self.assertEqual(self.reconcile(remove=True)["summary"], {"retire": 6})
        self.assertEqual(self.exclude.read_bytes(), before + b"\n# user addition\n")
        self.assertFalse(os.path.lexists(self.entry))
        self.assertTrue((self.entry.parent / "unrelated").is_file())
        self.assertTrue((self.canonical / self.ids[0]).is_dir())

    def test_scheduler_repairs_missing_links_and_retires_missing_packages(self):
        self.enroll()
        self.entry.unlink()
        def runner(*args, **kwargs):
            return {"tools": [], "record_path": "test", "run_id": "test"}
        scheduler = FanoutScheduler(self.canonical, state_dir=self.state, yes=True, runner=runner)
        self.assertEqual(scheduler.maybe_run()["projects"]["demo"], {"link": 1, "ok": 5})
        (self.canonical / self.ids[0]).rename(self.base / "retired")
        self.assertEqual(scheduler.maybe_run()["projects"]["demo"], {"retire": 3, "ok": 3})
        self.assertFalse(os.path.lexists(self.entry))
        self.assertNotIn(self.ids[0], self.exclude.read_text())
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_target_change_and_unenrollment_survive_missing_exclude(self):
        self.exclude.unlink()
        self.enroll()
        self.change(targets=["cursor"])
        self.assertEqual(self.reconcile()["summary"], {"retire": 2, "ok": 4})
        self.assertFalse(os.path.lexists(self.entry))
        self.reconcile(remove=True)
        self.assertFalse(self.exclude.exists())

    def test_fail_closed_on_wrong_scope_project_target_and_paths(self):
        for field in ({"scope": "global"}, {"project": {"id": "other"}},
                      {"project": {"id": "demo", "path": str(self.base)}},
                      {"targets": ["cursor"]}, {"skill_id": "different"}):
            f = self.canonical / self.ids[0] / "manifest.json"
            original = f.read_bytes()
            self.change(**field)
            with self.subTest(field=field), self.assertRaises(ConfigError):
                self.enroll()
            f.write_bytes(original)
        for key, value in (("root", self.base), ("skills", ["../outside"]), ("tools", ["bogus"])):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                project_links("demo", state=self.state, yes=True, **{**self.args, key: value})
        self.configured.pop()
        with self.assertRaises(ConfigError):
            self.enroll()
        self.assertFalse(self.entry.parent.exists())

    def test_symlink_escape_and_tracked_or_unmanaged_paths_are_never_adopted(self):
        parent = self.repo / ".agents"
        parent.symlink_to(self.base)
        with self.assertRaises(ConfigError):
            self.enroll()
        parent.unlink()
        source = self.canonical / self.ids[0]
        (source / "foreign").symlink_to(self.base / "outside")
        with self.assertRaises(ConfigError):
            self.enroll()
        (source / "foreign").unlink()
        self.entry.parent.mkdir(parents=True)
        self.entry.symlink_to(source)
        with self.assertRaises(ConfigError):
            self.enroll()
        self.entry.unlink()
        self.entry.write_text("local")
        with self.assertRaises(ConfigError):
            self.enroll()
        self.assertEqual(self.entry.read_text(), "local")
        self.git("add", "-f", str(self.entry))
        self.entry.unlink()
        with self.assertRaisesRegex(ConfigError, "tracked"):
            self.enroll()
        self.assertFalse(os.path.lexists(self.entry))

    def test_does_not_replace_foreign_links_or_overwrite_edited_ignore_block(self):
        self.enroll()
        self.entry.unlink()
        self.entry.symlink_to(self.base / "foreign")
        with self.assertRaises(ConfigError):
            self.reconcile(remove=True)
        self.assertEqual(os.readlink(self.entry), str(self.base / "foreign"))
        self.entry.unlink()
        self.exclude.write_text("# user edits")
        with self.assertRaises(ConfigError):
            self.reconcile()
        self.assertEqual(self.exclude.read_text(), "# user edits")

    def test_failed_link_restores_exclusions_and_partial_changes(self):
        before = self.exclude.read_bytes()
        orig = Path.symlink_to
        def fail_second(path, *args, **kwargs):
            if path == self.entry:
                raise OSError("fail after first link")
            return orig(path, *args, **kwargs)
        with patch.object(Path, "symlink_to", fail_second), self.assertRaisesRegex(OSError, "fail after"):
            self.enroll()
        self.assertEqual(self.exclude.read_bytes(), before)
        self.assertFalse(self.entry.parent.exists())
        self.assertEqual(list(bound_roots(self.canonical, state=self.state)), [])

    def test_no_global_distribution_or_write_from_development_cli(self):
        plan = build_fanout_plan(self.canonical, self.configured)
        self.assertTrue(all(t["not_placed"] == {"project_scope": 2} for t in plan["tools"]))
        with patch.object(cli, "_code_release", return_value=None):
            self.assertEqual(cli.main(["project-links", "--project-id", "demo", "--yes"]), 2)

    def test_registration_change_leaves_existing_links_alone(self):
        self.enroll()
        self.registered.side_effect = ValueError("tool removed")
        with self.assertRaisesRegex(ValueError, "tool removed"):
            self.reconcile()
        self.assertTrue(self.entry.is_symlink())
        self.assertEqual(self.reconcile(remove=True)["summary"], {"retire": 6})

    def test_withdrawn_project_and_redirected_source_are_retired(self):
        self.enroll()
        self.change(project={"id": "other"})
        self.assertEqual(self.reconcile()["summary"], {"retire": 3, "ok": 3})
        other = self.canonical / self.ids[1]
        other.rename(self.base / "external")
        other.symlink_to(self.base / "external")
        self.assertEqual(self.reconcile()["summary"], {"retire": 3})
        self.assertFalse(list(bound_roots(self.canonical, state=self.state)))
        self.assertTrue((other / "SKILL.md").exists())
