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

    def snapshot(self, names=None):
        from skill_sync_sidecar.scanner import scan_skill
        rows = []
        for name in self.ids if names is None else names:
            path = self.canonical / name
            row = json.loads((path / "manifest.json").read_bytes())
            row["content_hash"] = scan_skill("canonical", path, path / "SKILL.md").content_hash
            rows.append(row)
        return self.publish(rows)

    def publish(self, rows):
        (self.base / "index.json").write_text(json.dumps({
            "snapshot_id": "test", "total": len(rows), "skills": rows,
        }))
        return rows

    def discover(self, yes=True):
        return project_links("demo", root=self.repo, state=self.state, tools=self.tools,
                             discover=True, yes=yes, snapshot=self.base)

    def daemon_args(self):
        from skill_sync_sidecar.scanner import scan_roots
        from skill_sync_sidecar.snapshot import write_snapshot

        remote = self.base / "remote"
        index = write_snapshot(scan_roots([f"cc-switch={self.canonical}"]), remote, "initial")
        base = self.base / "base.json"
        base.write_text(json.dumps({"record_type": "skill-sync-apply", "applied": index["skills"]}))
        enrolled = project_links("demo", root=self.repo, tools=self.tools, state=self.state,
                                 discover=True, yes=True, snapshot=remote)
        self.assertEqual(enrolled["summary"], {"link": 6})
        return cli.build_parser().parse_args([
            "sync-daemon", "--local-root", str(self.canonical), "--remote", remote.as_uri(),
            "--cache-dir", str(self.base / "cache"), "--work-dir", str(self.base / "work"),
            "--last-applied-record", str(base), "--base-record-file", str(base),
            "--max-cycles", "1", "--interval-seconds", "0", "--fanout", "--yes", "--json",
        ])

    def daemon_cycles(self, args):
        from contextlib import redirect_stdout
        from io import StringIO

        output = StringIO()
        runner = {"tools": [], "run_id": "test", "record_path": "test"}
        with patch("skill_sync_sidecar.project_links.sidecar_state_dir", return_value=self.state), \
                patch("skill_sync_sidecar.fanout.sidecar_state_dir", return_value=self.state), \
                patch("skill_sync_sidecar.fanout.run_fanout", return_value=runner), \
                redirect_stdout(output):
            self.assertEqual(cli.cmd_sync_daemon(args), 0)
        return json.loads(output.getvalue())["cycles"]

    def test_discovery_keeps_links_during_push_and_rollback(self):
        args = self.daemon_args()
        skill = self.canonical / self.ids[0] / "SKILL.md"
        original = skill.read_bytes()
        ledger = self.state / "fanout/projects/demo.json"
        before = ledger.read_bytes(), self.exclude.read_bytes()
        for content in (original + b"Update\n", original):
            previous = (self.base / "remote/index.json").read_bytes()
            skill.write_bytes(content)
            cycle, = self.daemon_cycles(args)
            self.assertEqual(cycle["status"], "complete", cycle)
            self.assertGreater(cycle["uploaded"], 0)
            self.assertEqual((self.base / "cache/index.json").read_bytes(), previous)
            self.assertNotEqual((self.base / "remote/index.json").read_bytes(), previous)
            self.assertEqual(cycle["fanout"]["projects"]["demo"], {"ok": 6})
            self.assertEqual((ledger.read_bytes(), self.exclude.read_bytes()), before)
            for rel in json.loads(ledger.read_bytes())["links"]:
                link = self.repo / rel
                self.assertEqual(link.resolve(strict=True), self.canonical / link.name)
        # A later remote withdrawal still owns the decision when nothing is pushed.
        remote_index = self.base / "remote/index.json"
        index = json.loads(remote_index.read_bytes())
        index["skills"][0]["disabled"] = True
        remote_index.write_text(json.dumps(index))
        cycle, = self.daemon_cycles(args)
        self.assertEqual(cycle["uploaded"], 0)
        self.assertEqual(cycle["fanout"]["projects"]["demo"], {"ok": 3, "retire": 3})

    def test_new_project_skill_is_discovered_on_push_without_an_extra_fanout(self):
        args = self.daemon_args()
        args.allow_new = True
        args.max_cycles = 2
        new = self.canonical / "new-skill"
        new.mkdir()
        (new / "SKILL.md").write_text("---\nname: new-skill\ndescription: test\n---\nNew skill\n")
        (new / "manifest.json").write_text(json.dumps({
            "skill_id": new.name, "scope": "project", "project": {"id": "demo"}, "targets": ["codex"],
        }))
        published, following = self.daemon_cycles(args)
        self.assertGreater(published["uploaded"], 0)
        self.assertEqual(published["fanout"]["projects"]["demo"], {"ok": 6, "link": 1})
        self.assertEqual((self.entry.parent / new.name).resolve(strict=True), new)
        self.assertEqual(following["uploaded"], 0)
        self.assertEqual(following["fanout"]["status"], "skipped")

    def test_failed_upload_does_not_reconcile_against_stale_cache(self):
        args = self.daemon_args()
        skill = self.canonical / self.ids[0] / "SKILL.md"
        skill.write_bytes(skill.read_bytes() + b"New body\n")
        with patch("skill_sync_sidecar.sync_apply.upload_snapshot", side_effect=OSError("offline")):
            cycle, = self.daemon_cycles(args)
        self.assertEqual(cycle["status"], "error", cycle)
        self.assertNotIn("fanout", cycle)
        self.assertTrue(self.entry.is_symlink())

    def test_empty_authorization_discovers_future_skills_and_repairs_on_schedule(self):
        self.exclude.unlink()
        self.snapshot([])
        self.assertEqual(self.discover(False)["actions"], {})
        self.assertFalse(self.state.exists())
        self.assertEqual(self.discover()["summary"], {})
        self.assertFalse(self.exclude.exists())

        def runner(*args, **kwargs):
            return {"tools": [], "record_path": "test", "run_id": "test"}
        scheduler = FanoutScheduler(self.canonical, state_dir=self.state, yes=True,
                                    runner=runner, snapshot=self.base)
        self.assertEqual(scheduler.maybe_run()["projects"]["demo"], {})
        rows = self.snapshot(self.ids[:1])
        self.assertEqual(scheduler.maybe_run()["projects"]["demo"], {"link": 3})
        self.assertTrue(self.entry.is_symlink())
        self.assertEqual(scheduler.maybe_run()["status"], "skipped")
        rows[0]["lifecycle"] = {"state": "deprecated"}
        self.publish(rows)
        self.assertEqual(scheduler.maybe_run()["projects"]["demo"], {"retire": 3})
        self.assertTrue((self.canonical / self.ids[0]).exists())
        self.assertFalse(self.exclude.exists())
        self.snapshot()
        self.assertEqual(scheduler.maybe_run()["projects"]["demo"], {"link": 6})
        self.entry.unlink()
        self.assertEqual(self.discover()["summary"], {"link": 1, "ok": 5})
        self.snapshot(self.ids[1:])
        self.assertEqual(scheduler.maybe_run()["projects"]["demo"], {"retire": 3, "ok": 3})
        self.assertFalse(os.path.lexists(self.entry))
        self.assertEqual(self.git("status", "--porcelain"), b"")
        (self.base / "index.json").unlink()
        self.assertEqual(self.reconcile(remove=True)["summary"], {"retire": 3})
        self.assertFalse(self.exclude.exists())

    def test_upgrade_requires_opt_in_and_can_freeze_without_unlinking(self):
        self.args["skills"] = self.ids[:1]
        self.enroll()
        initial = self.entry.lstat().st_ino
        self.snapshot()
        self.assertEqual(self.reconcile()["summary"], {"ok": 3})
        plan = project_links("demo", state=self.state, snapshot=self.base, discover=True)
        self.assertEqual(plan["summary"], {"ok": 3, "link": 3})
        self.assertEqual(self.reconcile()["summary"], {"ok": 3})
        self.assertEqual(self.discover()["summary"], plan["summary"])
        self.assertEqual(self.discover()["summary"], {"ok": 6})
        with self.assertRaises(ConfigError):
            project_links("demo", state=self.state, root=self.repo, tools=self.tools[:1], discover=True)
        with self.assertRaises(ConfigError):
            project_links("demo", state=self.state, discover=True, skills=self.ids)
        with self.assertRaises(ConfigError):
            project_links("another", state=self.state, discover=True, snapshot=self.base, yes=True)
        result = project_links("demo", state=self.state, freeze=True, yes=True)
        self.assertNotIn("discover", result["binding"])
        self.assertEqual(self.entry.lstat().st_ino, initial)
        self.snapshot([])
        self.assertEqual(self.reconcile()["summary"], {"ok": 6})

    def test_discovery_requires_matching_identity_path_digest_and_authorized_target(self):
        self.change(targets=["codex", "claude-code"])
        rows = self.snapshot()
        rows[1]["project"]["id"] = "other"
        self.publish(rows)
        rows[0]["project_path"] = str(self.base)
        self.publish(rows)
        self.assertEqual(self.discover()["summary"], {})
        del rows[0]["project_path"]
        self.publish(rows)
        self.assertEqual(self.discover()["summary"], {"link": 1})
        self.assertEqual(dict(bound_roots(self.canonical, state=self.state)), {"codex": self.entry.parent})
        self.assertTrue(all(not list(t.root.iterdir()) for t in self.configured))
        self.assertFalse((self.repo / ".claude").exists())
        rows[0]["targets"] = ["cursor"]
        self.publish(rows)
        self.assertEqual(self.discover()["summary"], {"retire": 1})
        self.assertFalse(os.path.lexists(self.entry))
        for update in ({"project": {"id": "demo", "path": str(self.base)}},
                       {"project": {"id": "other"}}, {"scope": "global"},
                       {"enabled": False}, {"disabled": True}):
            self.change(project={"id": "demo"}, scope="project", enabled=True, disabled=False)
            self.change(**update)
            self.snapshot(self.ids[:1])
            self.assertEqual(self.discover()["summary"], {})
        self.change(enabled=True, disabled=False)
        rows = self.snapshot(self.ids[:1])
        rows[0]["content_hash"] = "mismatch"
        self.publish(rows)
        self.assertEqual(self.discover()["summary"], {})
        self.snapshot(self.ids[:1])
        self.assertEqual(self.discover()["summary"], {"link": 1})
        (self.canonical / self.ids[0]).rename(self.base / "removed")
        self.assertEqual(self.discover()["summary"], {"retire": 1})

    def test_bad_index_and_new_conflicts_preserve_prior_ledger_and_exclusions(self):
        self.snapshot(self.ids[:1])
        self.discover()
        ledger = self.state / "fanout/projects/demo.json"
        before = (ledger.read_bytes(), self.exclude.read_bytes())
        (self.base / "index.json").write_text('{"skills":[]}')
        with self.assertRaises(ConfigError):
            self.discover()
        rows = self.snapshot()
        self.publish(rows + rows)
        with self.assertRaises(ConfigError):
            self.discover()
        self.snapshot()
        conflict = self.entry.parent / self.ids[1]
        conflict.mkdir()
        with self.assertRaisesRegex(ConfigError, "unmanaged"):
            self.discover()
        self.assertTrue(conflict.is_dir())
        self.assertTrue(self.entry.is_symlink())
        self.assertEqual((ledger.read_bytes(), self.exclude.read_bytes()), before)
        conflict.rmdir()
        with patch.object(Path, "symlink_to", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.discover()
        self.assertEqual((ledger.read_bytes(), self.exclude.read_bytes()), before)
        self.assertEqual(self.discover()["summary"], {"link": 3, "ok": 3})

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
