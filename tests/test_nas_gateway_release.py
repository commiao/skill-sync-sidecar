"""Formal provenance and real remote-shell rollback guards, without production I/O."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("nas_release", REPO / "scripts/release-nas-gateway.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
SHA = "a" * 40
OLD = "b" * 40
OLD_IMAGE = "sha256:" + "1" * 64
NEW_IMAGE = "sha256:" + "2" * 64


def packed(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as stream:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            stream.addfile(info, io.BytesIO(content))
    return output.getvalue()


class ProvenanceTest(unittest.TestCase):
    def batch(self):
        return {"id": "c" * 16, "status": "running", "requested_by": "human", "claimed_by": "deploy-worker@mac",
                "snapshots": {"skill-sync-sidecar": SHA}, "events": [
                    {"project": "skill-sync-sidecar", "commit": SHA, "phase": phase, "result": "passed"}
                    for phase in ("preflight", "full-tests")]}

    def check_batch(self, batch):
        with patch.object(release.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps({"batches": [batch]}).encode())):
            return release.verify_batch("c" * 16, SHA)

    def test_requires_actual_running_batch_and_both_exact_sha_passes(self):
        self.assertEqual(self.check_batch(self.batch())["commit"], SHA)
        for kind in ("wrong_sha", "failed_tests", "no_preflight", "finished", "agent_claim", "no_requester"):
            item = self.batch()
            if kind == "wrong_sha": item["snapshots"]["skill-sync-sidecar"] = OLD
            if kind == "failed_tests": item["events"][1]["result"] = "failed"
            if kind == "no_preflight": item["events"].pop(0)
            if kind == "finished": item["status"] = "succeeded"
            if kind == "agent_claim": item["claimed_by"] = "codex@mac"
            if kind == "no_requester": item.pop("requested_by")
            with self.assertRaises(release.ReleaseError, msg=kind): self.check_batch(item)

    def test_missing_batch_and_wrong_checkout_never_contact_nas(self):
        with patch.object(release, "ssh") as ssh:
            with self.assertRaises(release.ReleaseError): release.publish(REPO, SHA, Path("unused"), "")
            ssh.assert_not_called()
        with patch.object(release, "verify_batch", return_value={}), patch.object(release, "git", return_value=OLD), patch.object(release, "ssh") as ssh:
            with self.assertRaises(release.ReleaseError): release.publish(REPO, SHA, Path("unused"), "c" * 16)
            ssh.assert_not_called()

    def test_archive_refuses_secrets_and_escaping_or_linked_paths(self):
        files = {"Dockerfile": b"FROM python", "examples/docker-compose.gateway.yml": b"services: {}", "src/skill_sync_sidecar/dashboard.py": b"DASHBOARD_HTML='page'"}
        self.assertEqual(release.html_hash(release.archive_files(packed(files))), hashlib.sha256(b"page").hexdigest())
        for name in (".env", "../escape", "/absolute", "backups/secret", "file with spaces"):
            with self.assertRaises(release.ReleaseError, msg=name): release.archive_files(packed({**files, name: b"value"}))
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as stream:
            info = tarfile.TarInfo("link"); info.type = tarfile.SYMTYPE; info.linkname = "/etc/passwd"; stream.addfile(info)
        with self.assertRaises(release.ReleaseError): release.archive_files(raw.getvalue())


FAKE_DOCKER = r'''#!/usr/bin/env python3
import json,os,pathlib,sys
p=pathlib.Path(os.environ['FAKE_STATE']);s=json.loads(p.read_text());args=sys.argv[1:]
def save():p.write_text(json.dumps(s))
def image(name):return s['tags'].get(name,name)
if args[0]=='inspect':
 if args[2]=='{{.Image}}':print(s['gateway'])
 else:
  for name in args[3:]: print(name+' '+name+'-id fixed-image fixed-start')
elif args[:2]==['image','inspect']:print(image(args[-1]))
elif args[0]=='tag':s['tags'][args[2]]=image(args[1]);save()
elif args[0]=='compose':
 if 'up' in args:
  assert args[-1]=='skill-sync-gateway'
  assert '--no-deps' in args and '--no-build' in args
  s['gateway']=s['tags']['skill-sync-sidecar:local'];save()
elif args[0]=='exec':
 if s['gateway']==s['new'] and os.environ.get('FAIL_CANDIDATE')=='1':raise SystemExit(1)
 print('healthz_ok=true')
else:raise SystemExit('Unexpected Docker command '+repr(args))
'''


class RemoteShellTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name);self.stage = self.root / '.deploy-staging/candidate'
        self.stage.mkdir(parents=True);self.backup = self.root / 'backups/candidate';self.backup.mkdir(parents=True)
        self.old = {'Dockerfile': b'unchanged', 'examples/docker-compose.gateway.yml': b'fixed compose',
                    'src/skill_sync_sidecar/dashboard.py': b'old', 'obsolete.py': b'old tracked file'}
        self.new = {k:v for k,v in self.old.items() if k != 'obsolete.py'}
        self.new.update({'src/skill_sync_sidecar/dashboard.py': b'new', 'added.py': b'new file'})
        for name,value in self.old.items():
            p=self.root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(value)
        (self.root/'.env').write_text('private runtime value')
        (self.root/'deployed-commit.txt').write_text(OLD+'\n')
        (self.stage/'old-files.sha256').write_text(release.manifest(self.old))
        (self.stage/'candidate-files.sha256').write_text(release.manifest(self.new))
        (self.stage/'candidate.tar').write_bytes(packed(self.new))
        (self.stage/'removed-files.list').write_text('obsolete.py\n')
        (self.backup/'old-source.tar').write_bytes(packed(self.old))
        (self.backup/'added-files.list').write_text('added.py\n')
        (self.backup/'runtime.private.tar').write_bytes(packed({'.env':b'private runtime value',
            'deployed-commit.txt':(OLD+'\n').encode(),'examples/docker-compose.gateway.yml':b'fixed compose'}))
        (self.backup/'candidate-image.txt').write_text(NEW_IMAGE+'\n')
        protected=''.join(name+' '+name+'-id fixed-image fixed-start\n' for name in ('skill-sync-nas-deepseek-harness-agent','skill-sync-monitor','dsh-personal'))
        (self.backup/'protected.before.txt').write_text(protected)
        self.state=self.root/'state.json';self.state.write_text(json.dumps({'gateway':OLD_IMAGE,'new':NEW_IMAGE,'tags':{'skill-sync-sidecar:local':OLD_IMAGE,'skill-sync-sidecar:candidate':NEW_IMAGE}}))
        self.docker=self.root/'docker';self.docker.write_text(FAKE_DOCKER);self.docker.chmod(0o755)
        bin_dir=self.root/'bin';bin_dir.mkdir()
        sudo=bin_dir/'sudo';sudo.write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n');sudo.chmod(0o755)
        checksum=bin_dir/'sha256sum'
        checksum.write_text("#!/usr/bin/env python3\nimport hashlib,pathlib,sys\nif sys.argv[1:] and sys.argv[1]=='-c':\n for line in pathlib.Path(sys.argv[2]).read_text().splitlines():\n  expected,name=line.split('  ',1)\n  if hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest()!=expected: raise SystemExit(1)\nelse:\n data=pathlib.Path(sys.argv[1]).read_bytes() if sys.argv[1:] else sys.stdin.buffer.read()\n print(hashlib.sha256(data).hexdigest()+'  -')\n")
        checksum.chmod(0o755)
        self.env={**os.environ,'PATH':str(bin_dir)+os.pathsep+os.environ['PATH'],'FAKE_STATE':str(self.state)}

    def execute(self, failure=False):
        return subprocess.run(['sh',str(REPO/'deploy/nas-gateway-release.sh'),'publish',str(self.root),str(self.docker),str(self.stage),OLD,OLD_IMAGE,SHA,'old-html','new-html'],
            env={**self.env,'FAIL_CANDIDATE':'1' if failure else '0'},capture_output=True,text=True)

    def test_publish_changes_only_gateway_and_binds_marker_to_verified_source(self):
        done=self.execute();self.assertEqual(done.returncode,0,done.stderr)
        self.assertEqual((self.root/'deployed-commit.txt').read_text().strip(),SHA)
        self.assertEqual((self.root/'src/skill_sync_sidecar/dashboard.py').read_bytes(),b'new')
        self.assertFalse((self.root/'obsolete.py').exists());self.assertTrue((self.root/'added.py').exists())
        self.assertEqual(json.loads(self.state.read_text())['gateway'],NEW_IMAGE)
        self.assertFalse((self.root/'.gateway-release.lock').exists())

    def test_failed_start_restores_real_files_marker_image_and_new_file_removal(self):
        done=self.execute(failure=True);self.assertNotEqual(done.returncode,0)
        self.assertIn('release_failed_attempting_rollback=true',done.stderr)
        for name,value in self.old.items():self.assertEqual((self.root/name).read_bytes(),value)
        self.assertEqual((self.root/'deployed-commit.txt').read_text().strip(),OLD)
        self.assertEqual(json.loads(self.state.read_text())['gateway'],OLD_IMAGE)
        self.assertFalse((self.root/'added.py').exists());self.assertFalse((self.root/'.gateway-release.lock').exists())
        self.assertTrue((self.backup/'restored-source.log').exists())

    def test_hot_source_or_config_edit_prevents_any_switch(self):
        for name in ('src/skill_sync_sidecar/dashboard.py','.env'):
            original=(self.root/name).read_bytes();(self.root/name).write_bytes(b'concurrent edit')
            done=self.execute();self.assertNotEqual(done.returncode,0,name)
            self.assertEqual(json.loads(self.state.read_text())['gateway'],OLD_IMAGE)
            self.assertEqual((self.root/name).read_bytes(),b'concurrent edit')
            self.assertFalse((self.root/'added.py').exists())
            (self.root/name).write_bytes(original)

    def test_existing_release_lock_is_not_removed_or_bypassed(self):
        (self.root/'.gateway-release.lock').mkdir()
        done=self.execute();self.assertNotEqual(done.returncode,0)
        self.assertTrue((self.root/'.gateway-release.lock').exists())
        self.assertEqual(json.loads(self.state.read_text())['gateway'],OLD_IMAGE)


if __name__ == '__main__':unittest.main()
