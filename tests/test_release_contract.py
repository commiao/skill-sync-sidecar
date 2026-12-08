import subprocess
import os
import json
import shutil
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / "scripts" / "verify-nas-dashboard-release-contract.py"
RELEASE_GATE = REPO / "scripts" / "verify-release.sh"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit(repo: Path, message: str) -> None:
    subprocess.check_call(["git", "-C", str(repo), "add", "."])
    subprocess.check_call(["git", "-C", str(repo), "commit", "-qm", message])


class NasDashboardReleaseContractTest(unittest.TestCase):
    def make_repo(self, base: Path) -> tuple[Path, str]:
        repo = base / "repo"
        subprocess.check_call(["git", "init", "-q", str(repo)])
        git(repo, "config", "user.name", "release-test")
        git(repo, "config", "user.email", "release-test@example.invalid")
        repo.joinpath("README.md").write_text("base\n", encoding="utf-8")
        repo.joinpath("setup.cfg").write_text("[metadata]\nname = skill-sync-sidecar\n", encoding="utf-8")
        commit(repo, "base")
        return repo, git(repo, "rev-parse", "HEAD")

    def verify(self, repo: Path, base: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(CONTRACT), "--repo", str(repo), "--base", base],
            capture_output=True,
            text=True,
        )

    def test_allows_only_dashboard_contract_paths(self):
        with TemporaryDirectory() as tmp:
            repo, base = self.make_repo(Path(tmp))
            dashboard = repo / "src" / "skill_sync_sidecar" / "dashboard.py"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("DASHBOARD_HTML = 'new-ui'\n", encoding="utf-8")
            commit(repo, "dashboard")
            result = self.verify(repo, base)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nas_dashboard_contract=ok", result.stdout)
        self.assertIn("dashboard-sidebar", result.stdout)

    def test_rejects_other_project_even_with_matching_dashboard_path(self):
        with TemporaryDirectory() as tmp:
            repo, base = self.make_repo(Path(tmp))
            repo.joinpath("setup.cfg").write_text("[metadata]\nname = other-service\n", encoding="utf-8")
            dashboard = repo / "src" / "skill_sync_sidecar" / "dashboard.py"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("DASHBOARD_HTML = 'new-ui'\n", encoding="utf-8")
            commit(repo, "other project dashboard")
            result = self.verify(repo, base)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("belongs to skill-sync-sidecar", result.stderr)

    def test_rejects_missing_project_identity(self):
        with TemporaryDirectory() as tmp:
            repo, base = self.make_repo(Path(tmp))
            repo.joinpath("setup.cfg").unlink()
            dashboard = repo / "src" / "skill_sync_sidecar" / "dashboard.py"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("DASHBOARD_HTML = 'new-ui'\n", encoding="utf-8")
            commit(repo, "dashboard without project identity")
            result = self.verify(repo, base)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("belongs to skill-sync-sidecar", result.stderr)

    def test_rejects_sync_or_write_path(self):
        with TemporaryDirectory() as tmp:
            repo, base = self.make_repo(Path(tmp))
            remote = repo / "src" / "skill_sync_sidecar" / "remote.py"
            remote.parent.mkdir(parents=True)
            remote.write_text("changed = True\n", encoding="utf-8")
            commit(repo, "remote change")
            result = self.verify(repo, base)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside its allowlist", result.stderr)
        self.assertIn("remote.py", result.stderr)

    def test_rejects_dirty_release_worktree(self):
        with TemporaryDirectory() as tmp:
            repo, base = self.make_repo(Path(tmp))
            dashboard = repo / "src" / "skill_sync_sidecar" / "dashboard.py"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("DASHBOARD_HTML = 'new-ui'\n", encoding="utf-8")
            commit(repo, "dashboard")
            dashboard.write_text("DASHBOARD_HTML = 'dirty'\n", encoding="utf-8")
            result = self.verify(repo, base)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("worktree must be clean", result.stderr)

    def make_gateway_override_repo(self, directory: Path):
        repo, _ = self.make_repo(directory)
        relative = Path("examples/docker-compose.gateway.yml")
        after = (REPO / relative).read_text(encoding="utf-8")
        override = '${SKILL_SYNC_GATEWAY_WEBDAV_URL:-${SKILL_SYNC_WEBDAV_URL:?set SKILL_SYNC_WEBDAV_URL}}'
        before = after.replace(override, '${SKILL_SYNC_WEBDAV_URL:?set SKILL_SYNC_WEBDAV_URL}', 1)
        target = repo / relative
        target.parent.mkdir(parents=True)
        target.write_text(before, encoding="utf-8")
        commit(repo, "baseline Compose")
        base = git(repo, "rev-parse", "HEAD")
        target.write_text(after, encoding="utf-8")
        commit(repo, "Gateway endpoint override")
        return repo, base, target

    def test_allows_gateway_url_override_and_preserves_other_services(self):
        with TemporaryDirectory() as tmp:
            repo, base, _ = self.make_gateway_override_repo(Path(tmp))
            result = self.verify(repo, base)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_observer_permission_change_hidden_in_gateway_override(self):
        with TemporaryDirectory() as tmp:
            repo, base, target = self.make_gateway_override_repo(Path(tmp))
            content = target.read_text(encoding="utf-8")
            self.assertIn('user: "1027:100"', content)
            target.write_text(content.replace('user: "1027:100"', 'user: "0:0"'), encoding="utf-8")
            commit(repo, "unrelated observer change")
            result = self.verify(repo, base)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("beyond its single read-only URL override", result.stderr)

    def make_gate_fixture(self, directory):
        repo, _ = self.make_repo(directory)
        scripts = repo / "scripts"
        scripts.mkdir()
        shutil.copyfile(RELEASE_GATE, scripts / "verify-release.sh")
        shutil.copyfile(CONTRACT, scripts / CONTRACT.name)
        (scripts / "package-smoke.sh").write_text("#!/bin/sh\necho package_smoke=fixture\n")
        (scripts / "package-smoke.sh").chmod(0o755)
        commit(repo, "release gate baseline")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-qb", "upstream")
        (repo / "metadata.py").write_text("unrelated = True\n")
        commit(repo, "unreleased upstream work")
        git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "HEAD"))
        git(repo, "checkout", "-q", "--detach", base)
        dashboard = repo / "src/skill_sync_sidecar/dashboard.py"
        dashboard.parent.mkdir(parents=True)
        dashboard.write_text("DASHBOARD_HTML = 'ui-only'\n")
        commit(repo, "UI-only candidate")
        calls = directory / "python-calls.jsonl"
        runner = directory / "recording-python"
        runner.write_text(
            "#!" + sys.executable + "\nimport sys,json,subprocess\n"
            + "with open(" + repr(str(calls)) + ", 'a') as out: out.write(json.dumps(sys.argv[1:])+'\\n')\n"
            + "if sys.argv[1].endswith('verify-nas-dashboard-release-contract.py'): "
            + "raise SystemExit(subprocess.call([" + repr(sys.executable) + ", *sys.argv[1:]]))\n"
        )
        runner.chmod(0o755)
        env = {**os.environ, "PYTHON_BIN": str(runner), "SKILL_SYNC_NAS_RELEASE_BASE": base}
        return repo, base, calls, env

    def test_frozen_deployed_base_keeps_full_gate_steps_and_allowlist(self):
        with TemporaryDirectory() as tmp:
            repo, base, calls, env = self.make_gate_fixture(Path(tmp))
            result = subprocess.run(["bash", "scripts/verify-release.sh", "nas-dashboard-only"], cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            steps = [json.loads(line) for line in calls.read_text().splitlines()]
            self.assertIn(["-m", "unittest", "discover", "-s", "tests"], steps)
            self.assertIn(["-m", "compileall", "-q", "src", "tests"], steps)
            self.assertEqual(steps[-1][-2:], ["--base", base])
            self.assertIn("package_smoke=fixture", result.stdout)
            (repo / "unsafe.py").write_text("write = True\n")
            commit(repo, "unrelated candidate change")
            result = subprocess.run(["bash", "scripts/verify-release.sh", "nas-dashboard-only"], cwd=repo, env={**env, "SKILL_SYNC_SKIP_OPS_STATUS": "1"}, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("outside its allowlist", result.stderr)

    def test_explicit_base_rejects_non_sha_and_commits_outside_either_history(self):
        with TemporaryDirectory() as tmp:
            repo, _, calls, env = self.make_gate_fixture(Path(tmp))
            for base in ["origin/main", git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "origin/main")]:
                result = subprocess.run(["bash", "scripts/verify-release.sh", "nas-dashboard-only"], cwd=repo, env={**env, "SKILL_SYNC_NAS_RELEASE_BASE": base}, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0, base)
                self.assertFalse(calls.exists(), "invalid base must fail before any test/package work")

    def test_release_gate_exposes_the_narrow_profile(self):
        text = RELEASE_GATE.read_text(encoding="utf-8")
        self.assertIn("nas-dashboard-only", text)
        self.assertIn("verify-nas-dashboard-release-contract.py", text)
        self.assertIn("ops-status --allow-new --fail-on-blocked --fail-on-error", text)


if __name__ == "__main__":
    unittest.main()
