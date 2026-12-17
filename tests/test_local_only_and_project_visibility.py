from __future__ import annotations

import http.client
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from skill_sync_sidecar import cli
from skill_sync_sidecar.config import ConfigError
from skill_sync_sidecar.dashboard import _compact_project_visibility, _handler_factory
from skill_sync_sidecar.fanout import FanoutScheduler, FanoutTool
from skill_sync_sidecar.local_only import (
    build_local_only_fanout_plan,
    list_local_only_skills,
    run_local_only_fanout,
)
from skill_sync_sidecar.project_links import project_links, reconcile_projects
from skill_sync_sidecar.project_visibility import build_projects_visibility, inspect_project_skills


def _make_skill(parent: Path, name: str, *, manifest: Optional[dict] = None, description: str = "test skill") -> Path:
    skill_dir = parent / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
        encoding="utf-8",
    )
    if manifest is not None:
        (skill_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return skill_dir


class LocalOnlyFanoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.canonical = self.base / "canonical"
        self.canonical.mkdir()
        self.state = self.base / "state"
        self.local_only = self.state / "local-only"
        self.local_only.mkdir(parents=True)
        self.tool_roots = {}
        self.tools = []
        for tid in ("claude-code", "codex", "cursor", "qoder"):
            root = self.base / "tools" / tid
            root.mkdir(parents=True)
            self.tool_roots[tid] = root
            self.tools.append(FanoutTool(tid, root, "link", frozenset([tid])))

    def test_fanout_targets_relink_chain_and_retire(self):
        src = _make_skill(
            self.local_only,
            "libtv-m-forward",
            manifest={
                "skill_id": "libtv-m-forward",
                "scope": "personal",
                "targets": ["claude-code", "codex", "cursor"],
            },
        )
        # 模拟二级中转软链：claude-code -> codex -> local-only
        codex_link = self.tool_roots["codex"] / "libtv-m-forward"
        codex_link.symlink_to(src, target_is_directory=True)
        claude_link = self.tool_roots["claude-code"] / "libtv-m-forward"
        claude_link.symlink_to(codex_link, target_is_directory=True)

        # 未声明 targets 和 project scope 均不得漏到全局
        _make_skill(self.local_only, "no-targets", manifest={"skill_id": "no-targets", "scope": "personal"})
        _make_skill(
            self.local_only,
            "proj-only",
            manifest={"skill_id": "proj-only", "scope": "project", "project": {"id": "demo"}, "targets": ["codex"]},
        )

        plan = build_local_only_fanout_plan(
            self.local_only, canonical_root=self.canonical, tools=self.tools, state_dir=self.state
        )
        self.assertEqual(plan["skills"], 1)
        self.assertEqual(plan["skipped_skills"]["no-targets"], "no_targets")
        self.assertEqual(plan["skipped_skills"]["proj-only"], "project_scope")
        by_tool = {t["tool_id"]: t for t in plan["tools"]}
        self.assertEqual(by_tool["codex"]["summary"], {"ok": 1})
        self.assertEqual(by_tool["claude-code"]["summary"], {"relink": 1})
        self.assertEqual(by_tool["cursor"]["summary"], {"link": 1})
        self.assertEqual(by_tool["qoder"]["summary"], {})

        record = run_local_only_fanout(
            self.local_only, canonical_root=self.canonical, tools=self.tools, yes=True, state_dir=self.state
        )
        self.assertEqual(sum(len(t.get("failed", [])) for t in record["tools"]), 0)
        # 二级中转链已升级为指向 local-only 的直链
        self.assertEqual(os.readlink(claude_link), str(src))
        self.assertEqual(os.readlink(self.tool_roots["cursor"] / "libtv-m-forward"), str(src))
        self.assertFalse((self.tool_roots["qoder"] / "libtv-m-forward").exists())

        # 从 targets 撤出 cursor 后应自动回收 cursor 软链
        (src / "manifest.json").write_text(
            json.dumps({"skill_id": "libtv-m-forward", "scope": "personal", "targets": ["claude-code", "codex"]}),
            encoding="utf-8",
        )
        retire_record = run_local_only_fanout(
            self.local_only, canonical_root=self.canonical, tools=self.tools, yes=True, state_dir=self.state
        )
        retire_by_tool = {t["tool_id"]: t for t in retire_record["tools"]}
        self.assertEqual(retire_by_tool["cursor"]["executed"][0]["action"], "retire_link")
        self.assertFalse((self.tool_roots["cursor"] / "libtv-m-forward").is_symlink())

    def test_canonical_name_conflict_and_foreign_link_protection(self):
        _make_skill(self.canonical, "shared-name", manifest={"skill_id": "shared-name", "scope": "global", "targets": ["codex"]})
        _make_skill(self.local_only, "shared-name", manifest={"skill_id": "shared-name", "scope": "personal", "targets": ["codex"]})
        _make_skill(self.local_only, "private-tool", manifest={"skill_id": "private-tool", "scope": "personal", "targets": ["codex", "cursor"]})

        # codex 存在外部软链，cursor 存在同名实体目录
        external = self.base / "external-skill"
        external.mkdir()
        (self.tool_roots["codex"] / "private-tool").symlink_to(external, target_is_directory=True)
        (self.tool_roots["cursor"] / "private-tool").mkdir()

        plan = build_local_only_fanout_plan(
            self.local_only, canonical_root=self.canonical, tools=self.tools, state_dir=self.state
        )
        self.assertEqual(plan["canonical_conflicts"], ["shared-name"])
        by_tool = {t["tool_id"]: t for t in plan["tools"]}
        self.assertEqual(by_tool["codex"]["summary"], {"foreign_link": 1})
        self.assertEqual(by_tool["cursor"]["summary"], {"conflict": 1})

        run_local_only_fanout(
            self.local_only, canonical_root=self.canonical, tools=self.tools, yes=True, state_dir=self.state
        )
        # 外部软链与实体目录均保持原样，不破坏
        self.assertEqual(os.readlink(self.tool_roots["codex"] / "private-tool"), str(external))
        self.assertTrue((self.tool_roots["cursor"] / "private-tool").is_dir())
        self.assertFalse((self.tool_roots["cursor"] / "private-tool").is_symlink())
        listed = {i["skill_id"]: i for i in list_local_only_skills(self.local_only, canonical_root=self.canonical)}
        self.assertTrue(listed["shared-name"]["canonical_conflict"])
        self.assertFalse(listed["private-tool"]["canonical_conflict"])

    def test_scheduler_tracks_local_only_changes(self):
        src = _make_skill(
            self.local_only,
            "local-helper",
            manifest={"skill_id": "local-helper", "scope": "personal", "targets": ["codex"]},
        )
        with patch("skill_sync_sidecar.local_only.configured_tools", return_value=self.tools), \
             patch("skill_sync_sidecar.fanout.configured_tools", return_value=self.tools), \
             patch("skill_sync_sidecar.project_links.configured_local_root", return_value=self.canonical):
            scheduler = FanoutScheduler(
                self.canonical,
                yes=True,
                protect=False,
                state_dir=self.state,
                local_only_root=self.local_only,
                clock=lambda: 100.0,
            )
            first = scheduler.maybe_run()
            self.assertEqual(first["status"], "ran")
            self.assertEqual(first["local_only"]["executed"], 1)
            self.assertEqual(os.readlink(self.tool_roots["codex"] / "local-helper"), str(src))

            # 未变更时跳过
            second = scheduler.maybe_run()
            self.assertEqual(second["status"], "skipped")

            # 修改 targets 新增 cursor 后自动触发重跑
            (src / "manifest.json").write_text(
                json.dumps({"skill_id": "local-helper", "scope": "personal", "targets": ["codex", "cursor"]}),
                encoding="utf-8",
            )
            third = scheduler.maybe_run()
            self.assertEqual(third["status"], "ran")
            self.assertEqual(os.readlink(self.tool_roots["cursor"] / "local-helper"), str(src))


class ObserveAndProjectVisibilityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.canonical = self.base / "canonical"
        self.canonical.mkdir()
        self.state = self.base / "state"
        self.local_only = self.state / "local-only"
        self.local_only.mkdir(parents=True)
        self.tool_roots = {}
        self.tools = []
        for tid in ("claude-code", "codex", "cursor", "qoder"):
            root = self.base / "tools" / tid
            root.mkdir(parents=True)
            self.tool_roots[tid] = root
            self.tools.append(FanoutTool(tid, root, "link", frozenset([tid])))

        for mod in ("project_links",):
            p1 = patch(f"skill_sync_sidecar.{mod}.configured_tools", return_value=self.tools)
            p2 = patch(f"skill_sync_sidecar.{mod}.configured_local_root", return_value=self.canonical)
            p3 = patch(f"skill_sync_sidecar.{mod}.assert_tool_not_removed")
            for p in (p1, p2, p3):
                p.start()
                self.addCleanup(p.stop)

    def test_observe_mode_allows_non_git_and_never_touches_project(self):
        aone = self.base / "Aone"
        aone.mkdir()
        _make_skill(aone / "skills", "lib-aone-fix-bug-private", description="Fix Aone bugs")
        before_entries = sorted(p.relative_to(aone).as_posix() for p in aone.rglob("*"))

        res = project_links(
            "aone", root=aone, extra_dirs=["skills"], observe=True, state=self.state, yes=True
        )
        self.assertEqual(res["binding"]["mode"], "observe")
        self.assertEqual(res["binding"]["extra_dirs"], ["skills"])
        self.assertEqual(res["summary"], {"observed": 1})

        # reconcile_projects 绝不修改观察目录
        rec = reconcile_projects(self.canonical, state=self.state, yes=True, local_only_root=self.local_only)
        self.assertEqual(rec, {"aone": {"observed": 1}})
        after_entries = sorted(p.relative_to(aone).as_posix() for p in aone.rglob("*"))
        self.assertEqual(before_entries, after_entries)

        # extra_dir 越界应拒绝
        with self.assertRaises(ConfigError):
            project_links("bad", root=aone, extra_dirs=["../canonical"], observe=True, state=self.state, yes=True)

        # remove 仅删台账不碰目录
        removed = project_links("aone", remove=True, state=self.state, yes=True)
        self.assertEqual(removed["summary"], {"removed_observe": 1})
        self.assertTrue((aone / "skills" / "lib-aone-fix-bug-private" / "SKILL.md").is_file())

    def test_managed_non_git_and_local_only_project_source(self):
        non_git = self.base / "non-git-app"
        non_git.mkdir()
        lo_skill = _make_skill(
            self.local_only,
            "corp-helper",
            manifest={
                "skill_id": "corp-helper",
                "scope": "project",
                "project": {"id": "corp-app"},
                "targets": ["claude-code", "codex"],
            },
        )
        # 默认拒绝非 Git 目录
        with self.assertRaises(ConfigError):
            project_links(
                "corp-app",
                root=non_git,
                tools=["claude-code", "codex"],
                discover=True,
                snapshot={"snapshot_id": "s1", "total": 0, "skills": []},
                state=self.state,
                yes=True,
            )

        # 显式 allow_non_git=True 时可从 local-only 发现并挂软链
        res = project_links(
            "corp-app",
            root=non_git,
            tools=["claude-code", "codex"],
            discover=True,
            allow_non_git=True,
            snapshot={"snapshot_id": "s1", "total": 0, "skills": []},
            state=self.state,
            yes=True,
            local_only_root=self.local_only,
        )
        self.assertEqual(res["summary"], {"link": 2})
        self.assertEqual((non_git / ".claude/skills/corp-helper").resolve(strict=True), lo_skill)
        self.assertEqual((non_git / ".agents/skills/corp-helper").resolve(strict=True), lo_skill)
        self.assertFalse((non_git / ".git").exists())

        # canonical 与 local-only 同名时 fail closed
        _make_skill(self.canonical, "corp-helper", manifest={"skill_id": "corp-helper", "scope": "project"})
        with self.assertRaises(ConfigError):
            project_links(
                "corp-app",
                snapshot={"snapshot_id": "s1", "total": 0, "skills": []},
                state=self.state,
                yes=False,
                local_only_root=self.local_only,
            )

    def test_project_visibility_origins_matrix_and_dashboard_api(self):
        # 构造 Git 仓库，包含：Git 跟踪 skill、未跟踪 skill、云端受管软链、local-only 软链
        repo = self.base / "company-repo"
        repo.mkdir()
        subprocess.check_call(["git", "-C", str(repo), "init", "-q"])
        subprocess.check_call(["git", "-C", str(repo), "config", "user.email", "test@example.com"])
        subprocess.check_call(["git", "-C", str(repo), "config", "user.name", "Test"])

        _make_skill(repo / ".claude/skills", "repo-tracked-skill", description="Tracked in git")
        subprocess.check_call(["git", "-C", str(repo), "add", ".claude/skills/repo-tracked-skill"])
        subprocess.check_call(["git", "-C", str(repo), "commit", "-qm", "add tracked skill"])

        _make_skill(repo / ".agents/skills", "repo-untracked-skill", description="Untracked local skill")
        _make_skill(repo / "skills", "extra-dir-skill", description="Extra dir prompt")

        canon_global = _make_skill(
            self.canonical,
            "shared-global",
            manifest={"skill_id": "shared-global", "scope": "global", "targets": ["claude-code", "codex", "cursor", "qoder"]},
            description="Shared global skill",
        )
        lo_global = _make_skill(
            self.local_only,
            "company-repo-helper",
            manifest={"skill_id": "company-repo-helper", "scope": "personal", "project": "company-repo", "targets": ["claude-code", "codex"]},
            description="Local-only helper",
        )
        desc_matched = _make_skill(
            self.canonical,
            "generic-triage",
            manifest={"skill_id": "generic-triage", "scope": "global", "targets": ["claude-code", "codex"]},
            description="Triage failures in company-repo service pipelines.",
        )
        for tid in ("claude-code", "codex", "cursor", "qoder"):
            (self.tool_roots[tid] / "shared-global").symlink_to(canon_global, target_is_directory=True)
        for tid in ("claude-code", "codex"):
            (self.tool_roots[tid] / "company-repo-helper").symlink_to(lo_global, target_is_directory=True)
            (self.tool_roots[tid] / "generic-triage").symlink_to(desc_matched, target_is_directory=True)

        # 以 observe 模式登记
        project_links("company-repo", root=repo, extra_dirs=["skills"], observe=True, state=self.state, yes=True)

        report = inspect_project_skills(
            "company-repo",
            canonical_root=self.canonical,
            local_only_root=self.local_only,
            state_dir=self.state,
            tools=self.tools,
        )
        self.assertEqual(report["mode"], "observe")
        self.assertTrue(report["is_git"])
        proj_by_name = {s["name"]: s for s in report["project_skills"]}
        self.assertEqual(proj_by_name["repo-tracked-skill"]["origin"], "repo-tracked")
        self.assertEqual(proj_by_name["repo-tracked-skill"]["mounted_tools"], ["claude-code"])
        self.assertEqual(proj_by_name["repo-untracked-skill"]["origin"], "repo-untracked")
        self.assertEqual(proj_by_name["repo-untracked-skill"]["mounted_tools"], ["codex"])
        self.assertTrue(proj_by_name["extra-dir-skill"]["only_in_extra_dir"])

        glob_by_name = {s["name"]: s for s in report["global_skills"]}
        self.assertEqual(glob_by_name["shared-global"]["origin"], "sidecar-canonical")
        self.assertEqual(glob_by_name["company-repo-helper"]["origin"], "sidecar-local-only")
        self.assertTrue(glob_by_name["company-repo-helper"]["relevant_to_project"])
        self.assertTrue(glob_by_name["generic-triage"]["relevant_to_project"])
        self.assertEqual(report["summary"]["per_tool_counts"]["claude-code"], {"project": 1, "global": 3, "total": 4})
        self.assertEqual(report["summary"]["per_tool_counts"]["cursor"], {"project": 0, "global": 1, "total": 1})

        # 测试 /api/project-skills HTTP 接口
        overview = build_projects_visibility(
            canonical_root=self.canonical,
            local_only_root=self.local_only,
            state_dir=self.state,
            tools=self.tools,
        )
        compact = _compact_project_visibility(overview)
        compact_twice = _compact_project_visibility(compact)
        self.assertEqual(compact["project_count"], 1)
        self.assertEqual(len(compact["local_only_skills"]), 1)
        self.assertEqual(len(compact["projects"][0]["relevant_global_skills"]), 2)
        self.assertEqual(
            compact_twice["projects"][0]["relevant_global_skills"],
            compact["projects"][0]["relevant_global_skills"],
        )

        handler = _handler_factory(
            status_provider=lambda: {"ok": True, "dashboard": {"project_visibility": compact}},
            project_skills_provider=lambda pid, proot, ex: (
                inspect_project_skills(
                    pid,
                    project_root=Path(proot) if proot else None,
                    canonical_root=self.canonical,
                    local_only_root=self.local_only,
                    state_dir=self.state,
                    extra_dirs=ex,
                    tools=self.tools,
                )
                if (pid or proot)
                else overview
            ),
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("GET", "/api/project-skills?project_id=company-repo")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(body["project_id"], "company-repo")
        self.assertEqual(len(body["project_skills"]), 3)
        conn.close()

        # 测试 CLI project-skills --json
        with patch("skill_sync_sidecar.cli.inspect_project_skills", return_value=report), \
             patch("sys.stdout", new_callable=StringIO) as out:
            code = cli.main(["project-skills", "--project-id", "company-repo", "--json"])
        self.assertEqual(code, 0)
        cli_json = json.loads(out.getvalue())
        self.assertEqual(cli_json["project_id"], "company-repo")


if __name__ == "__main__":
    unittest.main()
