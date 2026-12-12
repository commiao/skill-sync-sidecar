import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from skill_sync_sidecar.local_skill import publication_content_hash
from skill_sync_sidecar.release_versions import release_version
from skill_sync_sidecar.scanner import scan_skill


class ReleaseVersionsTest(unittest.TestCase):
    def test_current_metadata_history_and_unverified_copy(self):
        with TemporaryDirectory() as tmp:
            share = Path(tmp).resolve()
            repo = share / "repo"
            skill = repo / "skills/demo"
            skill.mkdir(parents=True)
            manifest = {"skill_id": "demo", "scope": "global", "project": {"id": "provider"},
                        "provenance": {"repository": "source"}}

            def write(directory, body, meta):
                (directory / "SKILL.md").write_text("---\nname: demo\ndescription: Demo\n---\n" + body)
                (directory / "manifest.json").write_text(json.dumps(meta))

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=test",
                                                "-c", "user.email=test@example.com", *args]).decode().strip()

            def observe(directory):
                record = scan_skill("tool", directory, directory / "SKILL.md")
                return release_version(record, publication_content_hash(record), share)

            git("init", "-q")
            for body in ("old", "live"):
                write(skill, body, manifest)
                git("add", "skills")
                git("commit", "-qm", body)
            sha = git("rev-parse", "HEAD")
            base = share / "provider"
            root = base / "releases" / sha
            source = root / "skills/demo"
            source.mkdir(parents=True)
            write(source, "live", manifest)
            (root / "RELEASE.json").write_text(json.dumps({"name": "provider", "repo": str(repo), "commit": sha}))
            (base / "current").symlink_to(root)
            self.assertEqual(observe(skill)["copy_state"], "current")
            write(skill, "live", dict(manifest, targets=["cursor"]))
            self.assertEqual(observe(skill)["copy_state"], "metadata")
            write(skill, "old", manifest)
            self.assertEqual(observe(skill)["copy_state"], "behind")
            write(skill, "independent", manifest)
            self.assertEqual(observe(skill)["copy_state"], "different")
            write(skill, "live", dict(manifest, provenance={"repository": "other"}))
            self.assertIsNone(observe(skill))
            (base / "current").unlink()
            self.assertIsNone(observe(skill))
