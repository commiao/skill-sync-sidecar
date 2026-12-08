import json
import os
import threading
import unittest
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from skill_sync_sidecar import tool_registry, operator_executor
from skill_sync_sidecar.tool_status import build_device_tool_status


class ToolRegistryTest(unittest.TestCase):
    def test_discovery_is_readonly_and_initialization_removal_persists_without_deleting_skills(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp); path = home / 'state/tools.json'
            (home / '.codex/skills').mkdir(parents=True)
            first = tool_registry.get_tool_registry(path=path, home=home)
            self.assertFalse(path.exists())
            self.assertTrue(next(x for x in first['tools'] if x['id']=='codex')['registered'])
            registered = tool_registry.update_tool_registry('qoder', registered=True, initialize=True,
                expected_revision=first['revision'], allow_local_writes=True, path=path, home=home)
            folder = home / '.qoder/skills'; sentinel = folder / 'keep.txt'; sentinel.write_text('preserve')
            self.assertTrue(registered['created_skill_directory'])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            result = tool_registry.update_tool_registry('qoder', registered=False,
                expected_revision=registered['revision'], allow_local_writes=True, path=path, home=home)
            self.assertEqual(result['operation'], 'remove_from_list')
            self.assertEqual(sentinel.read_text(), 'preserve')
            self.assertFalse(next(x for x in tool_registry.get_tool_registry(path=path,home=home)['tools'] if x['id']=='qoder')['registered'])
            self.assertTrue(list((path.parent/'tool-registry-history').glob('*.json')))

    def test_write_gate_unknown_tools_and_stale_revision_do_not_create_directories(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp);path=home/'state/tools.json'
            for kwargs, error in [({'tool_id':'codex','allow_local_writes':False},PermissionError),
                                  ({'tool_id':'../../outside','allow_local_writes':True},tool_registry.ToolRegistryError),
                                  ({'tool_id':'codex','allow_local_writes':True,'expected_revision':'stale'},tool_registry.ToolRegistryConflict)]:
                params=dict(registered=True,initialize=True,expected_revision='unconfigured',path=path,home=home)
                params.update(kwargs)
                with self.assertRaises(error):tool_registry.update_tool_registry(**params)
                self.assertEqual(list(home.iterdir()),[])

    def test_malformed_registry_is_never_silently_reset(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp);path=home/'tools.json';path.write_text('{bad json')
            with self.assertRaises(tool_registry.ToolRegistryError):tool_registry.get_tool_registry(path=path,home=home)
            with self.assertRaises(tool_registry.ToolRegistryError):tool_registry.update_tool_registry('codex',registered=True,initialize=True,expected_revision='unconfigured',allow_local_writes=True,path=path,home=home)
            self.assertEqual(path.read_text(),'{bad json');self.assertFalse((home/'.codex').exists())

    def test_initialization_rejects_symlink_escape_and_file_collision(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as other:
            home=Path(tmp);path=home/'state/tools.json';(home/'.qoder').symlink_to(other,target_is_directory=True)
            with self.assertRaises(tool_registry.ToolRegistryError):tool_registry.update_tool_registry('qoder',registered=True,initialize=True,expected_revision='unconfigured',allow_local_writes=True,path=path,home=home)
            self.assertFalse((Path(other)/'skills').exists())
            (home/'.codex').mkdir();(home/'.codex/skills').write_text('do not replace')
            with self.assertRaises(tool_registry.ToolRegistryError):tool_registry.update_tool_registry('codex',registered=True,initialize=True,expected_revision='unconfigured',allow_local_writes=True,path=path,home=home)
            self.assertEqual((home/'.codex/skills').read_text(),'do not replace')

    def test_concurrent_updates_cannot_lose_preferences(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp);path=home/'state/tools.json';gate=threading.Barrier(2)
            def change(tool):
                gate.wait()
                try:
                    tool_registry.update_tool_registry(tool,registered=True,initialize=True,expected_revision='unconfigured',allow_local_writes=True,path=path,home=home)
                    return 'saved'
                except tool_registry.ToolRegistryConflict:return 'conflict'
            with ThreadPoolExecutor(max_workers=2) as pool:result=list(pool.map(change,['codex','cursor']))
            self.assertCountEqual(result,['saved','conflict'])
            self.assertEqual(sum(json.loads(path.read_text())['overrides'].values()),1)

    def test_registry_adapter_roots_match_existing_supported_install_targets(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp)
            for entry in tool_registry.get_tool_registry(path=home/'absent.json',home=home)['tools']:
                if not entry['supports_install']:continue
                _,parts,_=operator_executor.MAC_TOOL_INSTALL_TARGETS[entry['id']]
                self.assertEqual(entry['primary_root'],str(home.joinpath(*parts)))

    def test_shared_discovery_roots_do_not_duplicate_tool_skill_and_preserve_link_path(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp);real=home/'shared/demo';real.mkdir(parents=True)
            (real/'SKILL.md').write_text('---\nname: demo\ndescription: demo\n---\n')
            first=home/'tool-a';second=home/'tool-b';first.mkdir();second.mkdir()
            (first/'demo').symlink_to(real,target_is_directory=True);(second/'demo').symlink_to(real,target_is_directory=True)
            result=build_device_tool_status([('codex','Codex',(first,second),'test')])[0]
            self.assertEqual(result['skills'],1)
            item=result['skill_items'][0];self.assertEqual(item['path'],str(first/'demo'))
            self.assertEqual(item['source_path'],str(real.resolve()));self.assertTrue(item['is_symlink'])
            self.assertEqual(item['discovered_paths'],[str(first/'demo'),str(second/'demo')])


class ToolRegistryHttpTest(unittest.TestCase):
    def serve(self, root, *, allow):
        servers=[];real=operator_executor.ThreadingHTTPServer
        def capture(*args,**kwargs):
            server=real(*args,**kwargs);servers.append(server);return server
        patcher=mock.patch.object(operator_executor,'ThreadingHTTPServer',side_effect=capture);patcher.start();self.addCleanup(patcher.stop)
        thread=threading.Thread(target=operator_executor.serve_operator_executor,args=('127.0.0.1',0,root),kwargs={'allow_local_writes':allow},daemon=True);thread.start()
        for _ in range(200):
            if servers:break
            threading.Event().wait(.01)
        self.assertTrue(servers);server=servers[0];self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        return 'http://127.0.0.1:'+str(server.server_port)

    def request(self, base, path, payload=None):
        data=None if payload is None else json.dumps(payload).encode()
        req=urllib.request.Request(base+path,data=data,headers={'Content-Type':'application/json'})
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req,timeout=5) as response:return response.status,json.load(response)
        except urllib.error.HTTPError as response:return response.code,json.load(response)

    def test_http_registration_revision_permission_and_removed_write_guards(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp)
            with mock.patch.object(Path,'home',return_value=home),mock.patch.object(tool_registry,'sidecar_state_dir',return_value=home/'state'):
                base=self.serve(home,allow=True)
                status,registry=self.request(base,'/api/local-tools');self.assertEqual(status,200)
                action={'tool_id':'codex','initialize':True,'expected_revision':registry['revision'],'confirm':'REGISTER_TOOL'}
                code,current=self.request(base,'/api/local-tools/register',action);self.assertEqual(code,200,current)
                self.assertTrue((home/'.codex/skills').is_dir())
                self.assertEqual(self.request(base,'/api/local-tools/register',action)[0],409)
                self.assertEqual(self.request(base,'/api/local-tools/register',{**action,'path':'/tmp/not-allowed'})[0],400)
                remove={'tool_id':'codex','expected_revision':current['revision'],'confirm':'REMOVE_TOOL'}
                self.assertEqual(self.request(base,'/api/local-tools/remove',remove)[0],200)
                with mock.patch.object(operator_executor,'restore_from_central') as restore:
                    code,body=self.request(base,'/api/mac-tool-install-from-central-dry-run',{'tool_id':'codex','skill_ids':['demo']})
                    self.assertEqual(code,400,body);restore.assert_not_called()
                self.assertTrue((home/'.codex/skills').is_dir())

    def test_http_disabled_writes_never_initialize(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp)
            with mock.patch.object(Path,'home',return_value=home),mock.patch.object(tool_registry,'sidecar_state_dir',return_value=home/'state'):
                base=self.serve(home,allow=False)
                code,_=self.request(base,'/api/local-tools/register',{'tool_id':'cursor','initialize':True,'expected_revision':'unconfigured','confirm':'REGISTER_TOOL'})
                self.assertEqual(code,403);self.assertEqual(list(home.iterdir()),[])
