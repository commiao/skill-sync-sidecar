import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from skill_sync_sidecar.local_skill import LocalToolTarget, analyze_local_skill, install_local_skill
from skill_sync_sidecar.scanner import scan_roots
from skill_sync_sidecar.snapshot import write_snapshot
from skill_sync_sidecar.tool_status import _tool_skill_items


class SkillManagementMetadataTest(unittest.TestCase):
    def make_skill(self, root, project):
        root.mkdir(parents=True)
        (root / 'SKILL.md').write_text('---\nname: demo-private\ndescription: project test\n---\n# Demo\n')
        manifest = {'protocol_version': 0, 'skill_id': 'demo-private', 'name': 'demo-private',
                    'scope': 'project', 'targets': ['codex'], 'ownership': 'self',
                    'project': {'id': 'demo', 'name': 'Demo', 'path': str(project)},
                    'provenance': {'ownership': 'self', 'repository': 'https://example.com/owned/demo'}}
        (root / 'manifest.json').write_text(json.dumps(manifest))
        return manifest

    def test_management_metadata_survives_relocation_scan_snapshot_and_peer(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'project'
            source = root / 'sources' / 'demo-private'
            expected = self.make_skill(source, project)
            relocated = root / 'isolated' / 'demo-private'
            shutil.copytree(source, relocated)
            summary = scan_roots(['local='+str(relocated)])
            record = summary.skills[0]
            self.assertEqual(record.project_path, project)
            scanned = record.to_dict()
            peer = _tool_skill_items({'skills': [scanned]})[0]
            index = write_snapshot(summary, root / 'snapshot')
            for value in (scanned, peer, index['skills'][0]):
                self.assertEqual(value['ownership'], 'self')
                self.assertEqual(value['project'], expected['project'])
                self.assertEqual(value['provenance'], expected['provenance'])
                self.assertEqual(value['project_path'], str(project))
            self.assertEqual(json.loads((source / 'manifest.json').read_text()), expected)

    def test_private_install_allows_canonical_and_declared_project_but_blocks_global(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'project'
            source = root / 'source' / 'demo-private'
            expected = self.make_skill(source, project)
            canonical, global_root, project_root = root / 'canonical', root / 'global', project / '.codex' / 'skills'
            for target in (canonical, global_root, project_root):
                target.mkdir(parents=True)
            targets = [LocalToolTarget('sidecar', 'Canonical', canonical, 'sidecar'),
                       LocalToolTarget('global-codex', 'Global Codex', global_root, 'codex'),
                       LocalToolTarget('project-codex', 'Project Codex', project_root, 'codex')]
            plan = analyze_local_skill(source, tool_targets=targets)
            allowed = {item['tool_id']: item['allowed'] for item in plan['tools']}
            self.assertEqual(allowed, {'sidecar': True, 'global-codex': False, 'project-codex': True})
            self.assertEqual(plan['manifest']['ownership'], 'self')
            self.assertEqual(plan['manifest']['provenance'], expected['provenance'])
            install_local_skill(source, tool_targets=targets, yes=True, allow_local_writes=True)
            self.assertTrue((canonical / 'demo-private' / 'SKILL.md').exists())
            self.assertTrue((project_root / 'demo-private' / 'SKILL.md').exists())
            self.assertFalse((global_root / 'demo-private').exists())

    def test_private_install_does_not_trust_an_existing_global_link_or_root_symlink(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, canonical, global_root = root / 'project', root / 'canonical', root / 'global'
            source = root / 'source' / 'demo-private'
            self.make_skill(source, project)
            canonical.mkdir(); global_root.mkdir()
            (global_root / 'demo-private').symlink_to(source, target_is_directory=True)
            targets = [LocalToolTarget('codex', 'Global', global_root, 'codex')]
            plan = analyze_local_skill(source, tool_targets=targets)
            self.assertFalse(plan['tools'][0]['allowed'])
            # A project root symlink must not turn the global tool directory into an authorized root.
            (project / '.codex').mkdir(parents=True)
            (project / '.codex' / 'skills').symlink_to(global_root, target_is_directory=True)
            targets = [LocalToolTarget('codex', 'Global', global_root, 'codex')]
            self.assertFalse(analyze_local_skill(source, tool_targets=targets)['tools'][0]['allowed'])


if __name__ == '__main__':
    unittest.main()
