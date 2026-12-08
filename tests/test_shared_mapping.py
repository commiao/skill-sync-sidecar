import json
import contextlib
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from skill_sync_sidecar import fanout
from skill_sync_sidecar.config import ConfigError
from skill_sync_sidecar.fanout import FanoutScheduler, FanoutTool, build_fanout_plan, rollback_fanout, run_fanout


def skill(root, name, body="v1", manifest=None):
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Example skill\n---\n\n{body}\n")
    if manifest is not None:
        (path / "manifest.json").write_text(json.dumps(manifest))
    return path


class SharedMappingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.canonical = self.root / "canonical"
        self.canonical.mkdir()
        self.user = self.root / "shared-user"
        self.user.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "config.json"
        self.tools = [FanoutTool(name, self.root / name, "link", frozenset({name})) for name in ["doubao", "workbuddy"]]
        for tool in self.tools:
            tool.root.mkdir()
        self.environment = mock.patch.dict(os.environ, {"SKILL_SYNC_CONFIG": str(self.config)})
        self.environment.start()
        self.state_patch = mock.patch.object(fanout, "sidecar_state_dir", return_value=self.state)
        self.state_patch.start()
        self.group = {"tools": ["doubao", "workbuddy"], "skills": ["demo"],
                      "sources": [{"kind": "canonical"}, {"kind": "user", "root": str(self.user)}]}
        self.configure()

    def tearDown(self):
        self.state_patch.stop()
        self.environment.stop()
        self.tmp.cleanup()

    def configure(self, groups=None):
        self.config.write_text(json.dumps({"fanout": {"shared_groups": {"desktop": self.group} if groups is None else groups}}))

    def plan(self, tools=None):
        return build_fanout_plan(self.canonical, tools=self.tools if tools is None else tools)

    def run_mapping(self, tools=None):
        return run_fanout(self.canonical, tools=self.tools if tools is None else tools, yes=True, protect=False, state_dir=self.state)

    def test_user_source_reaches_both_tools_and_is_idempotent(self):
        source = skill(self.user, "demo")
        before = self.plan()
        self.assertFalse(before["shared_groups"]["desktop"]["aligned"])
        self.assertFalse(any((tool.root / "demo").exists() for tool in self.tools))
        first = self.run_mapping()
        self.assertTrue(first["shared_groups"]["desktop"]["aligned"])
        self.assertEqual(first["shared_groups"]["desktop"]["client_load"], "unverified")
        for tool in self.tools:
            self.assertEqual((tool.root / "demo").resolve(), source)
        second = self.run_mapping()
        self.assertTrue(all(not tool["executed"] for tool in second["tools"]))
        self.assertTrue(self.plan()["shared_groups"]["desktop"]["aligned"])

    def test_source_priority_is_explicit_and_tools_are_not_source_libraries(self):
        canonical = skill(self.canonical, "demo", body="canonical")
        skill(self.user, "demo", body="user variant")
        skill(self.tools[1].root, "exclusive")
        self.run_mapping()
        self.assertEqual((self.tools[0].root / "demo").resolve(), canonical)
        self.assertFalse((self.tools[0].root / "exclusive").exists())

    def test_targets_need_explicit_extension_and_project_scope_stays_blocked(self):
        skill(self.canonical, "demo", manifest={"scope": "global", "targets": ["codex"]})
        blocked = self.plan()
        self.assertTrue(all(t["items"][0]["action"] == "conflict" for t in blocked["tools"]))
        self.assertIn("extend_targets", blocked["tools"][0]["items"][0]["reason"])
        self.group["extend_targets"] = True
        self.configure()
        self.assertTrue(self.run_mapping()["shared_groups"]["desktop"]["aligned"])
        (self.canonical / "demo/manifest.json").write_text(json.dumps({"scope": "project"}))
        result = self.run_mapping()
        self.assertFalse(result["shared_groups"]["desktop"]["aligned"])
        self.assertEqual(result["tools"][0]["conflicts"], ["demo"])
        self.assertTrue((self.tools[0].root / "demo").is_symlink())

    def test_error_risk_missing_and_corrupt_sources_are_preserved(self):
        source = skill(self.user, "demo")
        self.run_mapping()
        (source / "manifest.json").write_text('invalid json')
        self.assertEqual(self.plan()["tools"][0]["items"][0]["reason"], "risk_error")
        (source / "SKILL.md").unlink()
        result = self.run_mapping()
        self.assertFalse(result["shared_groups"]["desktop"]["aligned"])
        self.assertTrue((self.tools[0].root / "demo").is_symlink())
        self.assertEqual(result["tools"][0]["executed"], [])

    def plugin(self, version):
        root = self.root / "plugins" / version
        source = skill(root / "skills", "demo", body=version)
        registry = self.root / "installed_plugins.json"
        registry.write_text(json.dumps({"plugins": {"example@market": [{"scope": "user", "installPath": str(root), "version": version}]}}))
        self.group["sources"] = [{"kind": "plugin", "registry": str(registry), "plugin": "example@market"}]
        self.configure()
        return source, registry

    def test_active_plugin_upgrade_relinks_managed_entries_and_rolls_back(self):
        first_source, _ = self.plugin("v1")
        self.run_mapping()
        second_source, registry = self.plugin("v2")
        # Old cache can already be gone when the installed registry advances.
        (first_source / "SKILL.md").unlink()
        record = self.run_mapping()
        self.assertTrue(record["shared_groups"]["desktop"]["aligned"])
        self.assertEqual((self.tools[0].root / "demo").resolve(), second_source)
        self.assertEqual(record["tools"][0]["executed"][0]["action"], "relink")
        restored = rollback_fanout(Path(record["record_path"]), yes=True, state_dir=self.state)
        self.assertTrue(all(item["result"] == "restored" for item in restored["items"]))
        self.assertEqual((self.tools[0].root / "demo").readlink(), first_source)
        ledger = fanout._load_link_ledger("doubao", self.state)
        self.assertEqual(ledger["demo"]["source_path"], str(first_source))

    def test_plugin_registry_errors_and_project_installs_do_not_delete_links(self):
        source, registry = self.plugin("v1")
        self.run_mapping()
        for text in ['not JSON', '{"plugins":[]}', json.dumps({"plugins": {"example@market": [{"scope": "project", "installPath": str(source.parent.parent)}]}})]:
            registry.write_text(text)
            result = self.run_mapping()
            self.assertFalse(result["shared_groups"]["desktop"]["aligned"])
            self.assertEqual(result["tools"][0]["executed"], [])
            self.assertTrue((self.tools[0].root / "demo").is_symlink())

    def test_legacy_dangling_links_are_repaired_even_without_legacy_root(self):
        source = skill(self.user, "demo")
        legacy = self.root / "removed-skillshub"
        old = self.tools[0].root / "demo"
        old.symlink_to(legacy / "demo")
        with mock.patch.object(fanout, "ADOPTABLE_ROOTS", (legacy,)):
            record = self.run_mapping()
        self.assertEqual(old.resolve(), source)
        self.assertEqual(record["tools"][0]["executed"][0]["action"], "relink")
        rollback_fanout(Path(record["record_path"]), yes=True, state_dir=self.state)
        self.assertEqual(old.readlink(), legacy / "demo")

    def test_local_edits_and_foreign_links_are_not_overwritten(self):
        skill(self.user, "demo")
        edited = skill(self.tools[0].root, "demo", body="local edits")
        other = skill(self.root / "foreign", "demo", body="unrelated")
        (self.tools[1].root / "demo").symlink_to(other)
        result = self.run_mapping()
        self.assertFalse(result["shared_groups"]["desktop"]["aligned"])
        self.assertIn("local edits", (edited / "SKILL.md").read_text())
        self.assertEqual((self.tools[1].root / "demo").resolve(), other)
        self.assertEqual(result["tools"][0]["conflicts"], ["demo"])

    def test_identical_directory_adoption_has_backup_and_exact_link_rollback(self):
        skill(self.user, "demo")
        original = skill(self.tools[0].root, "demo")
        record = self.run_mapping()
        saved = Path(record["tools"][0]["executed"][0]["backup_path"])
        self.assertTrue((saved / "SKILL.md").is_file())
        # A later link to another canonical skill must not be undone.
        replacement = skill(self.canonical, "other")
        current = self.tools[1].root / "demo"
        current.unlink()
        current.symlink_to(replacement)
        result = rollback_fanout(Path(record["record_path"]), yes=True, state_dir=self.state)
        self.assertFalse(original.is_symlink())
        self.assertTrue((original / "SKILL.md").is_file())
        self.assertEqual(current.resolve(), replacement)
        self.assertTrue(any(item["result"].startswith("skipped") for item in result["items"]))

    def test_missing_or_filtered_tool_cannot_report_group_parity(self):
        skill(self.user, "demo")
        self.run_mapping()
        self.assertFalse(self.plan(tools=[self.tools[0]])["shared_groups"]["desktop"]["aligned"])
        (self.tools[1].root / "demo").unlink()
        self.tools[1].root.rmdir()
        self.assertFalse(self.run_mapping()["shared_groups"]["desktop"]["aligned"])

    def test_copy_mode_uses_existing_content_ledger(self):
        skill(self.user, "demo")
        copy = FanoutTool("doubao", self.tools[0].root, "copy", frozenset({"doubao"}))
        self.group["tools"] = ["doubao"]
        self.configure()
        existing = skill(copy.root, "demo", manifest={"scope": "global", "targets": ["doubao"]})
        (existing / ".gitignore").write_text("cache/\n")
        first = self.run_mapping(tools=[copy])
        self.assertTrue(first["shared_groups"]["desktop"]["aligned"])
        self.assertEqual(first["tools"][0]["executed"][0]["action"], "adopt")
        skill(self.user, "demo", body="v2")
        result = self.run_mapping(tools=[copy])
        self.assertEqual(result["tools"][0]["executed"][0]["action"], "update_copy")
        self.assertIn("v2", (copy.root / "demo/SKILL.md").read_text())
        self.assertFalse((copy.root / "demo").is_symlink())

    def test_invalid_config_is_rejected_before_any_writes(self):
        skill(self.user, "demo")
        invalid = [
            {"tools": ["unknown"], "skills": ["demo"]},
            {"tools": ["doubao"], "skills": ["../escape"]},
            {"tools": ["doubao"], "skills": ["demo"], "extend_targets": "yes"},
            {"tools": ["doubao"], "skills": ["demo"], "sources": [{"kind": "user", "root": "relative"}]},
        ]
        for group in invalid:
            self.configure({"bad": group})
            with self.assertRaises(ConfigError):
                self.run_mapping()
        self.configure({"a": self.group, "b": self.group})
        with self.assertRaises(ConfigError):
            self.run_mapping()
        self.assertTrue(all(not (t.root / "demo").exists() for t in self.tools))

    def test_daemon_notices_user_content_plugin_version_and_rule_changes(self):
        self.plugin("v1")
        runs = []
        def runner(canonical, **kwargs):
            runs.append(1)
            return self.run_mapping()
        scheduler = FanoutScheduler(self.canonical, yes=True, runner=runner)
        self.assertEqual(scheduler.maybe_run()["status"], "ran")
        self.assertEqual(scheduler.maybe_run()["status"], "skipped")
        self.plugin("v2")
        self.assertEqual(scheduler.maybe_run()["status"], "ran")
        self.group["sources"] = [{"kind": "user", "root": str(self.user)}]
        skill(self.user, "demo")
        self.configure()
        self.assertEqual(scheduler.maybe_run()["status"], "ran")
        skill(self.user, "demo", body="changed")
        self.assertEqual(scheduler.maybe_run()["status"], "ran")
        self.assertEqual(len(runs), 4)

    def test_failed_post_write_verification_keeps_a_rollback_record(self):
        skill(self.user, "demo")
        real = fanout.build_fanout_plan
        def broken_verify(*args, **kwargs):
            if len(kwargs.get("tools", [])) > 1:
                raise OSError("verification unavailable")
            return real(*args, **kwargs)
        with mock.patch.object(fanout, "build_fanout_plan", broken_verify):
            record = self.run_mapping()
        self.assertIn("verification unavailable", record["verification_error"])
        self.assertTrue(Path(record["record_path"]).is_file())
        self.assertFalse(record["shared_groups"]["desktop"]["aligned"])
        rollback_fanout(Path(record["record_path"]), yes=True, state_dir=self.state)
        self.assertTrue(all(not (tool.root / "demo").is_symlink() for tool in self.tools))

    def test_source_changed_after_resolution_is_not_installed(self):
        source = skill(self.user, "demo")
        selected = fanout._shared_entries(self.canonical)
        (source / "SKILL.md").write_text("changed content")
        plan = build_fanout_plan(self.canonical, tools=self.tools, shared_entries=selected)
        self.assertTrue(all(t["items"][0]["action"] == "conflict" for t in plan["tools"]))
        self.assertIn("changed", plan["tools"][0]["items"][0]["reason"])

    def test_source_changed_immediately_before_execution_has_no_write(self):
        source = skill(self.user, "demo")
        original = fanout._execute_item
        def change_then_execute(tool, item, *args):
            (source / "SKILL.md").write_text("changed immediately before install")
            return original(tool, item, *args)
        with mock.patch.object(fanout, "_execute_item", change_then_execute):
            result = self.run_mapping()
        self.assertFalse(result["shared_groups"]["desktop"]["aligned"])
        self.assertEqual(len(result["tools"][0]["failed"]), 1)
        self.assertTrue(all(not (t.root / "demo").exists() for t in self.tools))

    def test_nested_error_and_invalid_declared_targets_are_blocked(self):
        source = skill(self.user, "demo")
        child = skill(source / "skills", "child")
        (child / "manifest.json").write_text("bad JSON")
        self.assertEqual(self.plan()["tools"][0]["items"][0]["reason"], "risk_error")
        (child / "manifest.json").unlink()
        (source / "manifest.json").write_text(json.dumps({"targets": "doubao"}))
        self.assertIn("invalid declared targets", self.plan()["tools"][0]["items"][0]["reason"])
        (source / "manifest.json").write_text(json.dumps({"targets": 42}))
        self.assertFalse(self.run_mapping()["shared_groups"]["desktop"]["aligned"])

    def test_ambiguous_user_plugin_registry_does_not_select_arbitrary_version(self):
        source, registry = self.plugin("v1")
        entry = {"scope": "user", "installPath": str(source.parent.parent)}
        registry.write_text(json.dumps({"plugins": {"example@market": [entry, entry]}}))
        result = self.run_mapping()
        self.assertFalse(result["shared_groups"]["desktop"]["aligned"])
        self.assertIn("exactly one", result["tools"][0]["conflicts"] and self.plan()["tools"][0]["items"][0]["reason"])

    def test_cli_reports_alignment_and_returns_failure_for_incomplete_mapping(self):
        from skill_sync_sidecar import cli
        skill(self.user, "demo")
        args = ["fanout", "--local-root", str(self.canonical), "--json"]
        with mock.patch.object(fanout, "configured_tools", return_value=self.tools), mock.patch.object(cli, "fanout_protect_canonical", return_value=False):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(args + ["--dry-run"]), 0)
            self.assertFalse(json.loads(output.getvalue())["shared_groups"]["desktop"]["aligned"])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(args + ["--yes"]), 0)
            self.group["skills"].append("missing")
            self.configure()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(args + ["--yes"]), 1)
            self.assertEqual(json.loads(output.getvalue())["shared_groups"]["desktop"]["client_load"], "unverified")

    def test_daemon_retries_incomplete_mapping(self):
        skill(self.user, "demo")
        runs = []
        def runner(canonical, **kwargs):
            runs.append(1)
            return {"run_id": "r", "record_path": "r.json", "tools": [],
                    "shared_groups": {"desktop": {"aligned": False}}}
        scheduler = FanoutScheduler(self.canonical, yes=True, runner=runner)
        scheduler.maybe_run()
        self.assertEqual(scheduler.maybe_run()["reason"], "previous run had failures")
        self.assertEqual(len(runs), 2)

    def test_source_read_error_without_a_message_remains_a_conflict(self):
        from skill_sync_sidecar import shared_mapping
        skill(self.user, "demo")
        with mock.patch.object(shared_mapping, "scan_roots", side_effect=OSError()):
            result = self.run_mapping()
        self.assertFalse(result["shared_groups"]["desktop"]["aligned"])
        self.assertEqual(result["tools"][0]["conflicts"], ["demo"])
        self.assertTrue(all(not (tool.root / "demo").exists() for tool in self.tools))


if __name__ == "__main__":
    unittest.main()
