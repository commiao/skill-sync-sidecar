import json
import re
import shutil
import subprocess
import os
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from skill_sync_sidecar.cli import build_parser, parse_device_tool_roots, parse_peer_status_files, parse_remote_peer_status_paths, parse_tool_plugin_manifests
from skill_sync_sidecar.dashboard import (
    DASHBOARD_HTML,
    DashboardConfig,
    DashboardSummaryCache,
    RemoteSnapshotCache,
    build_dashboard_overview,
    build_dashboard_status,
    build_dashboard_summary,
    build_gateway_status,
    build_hub_import_preview_response,
)
from skill_sync_sidecar.central_lifecycle import (
    build_central_deprecate_preview,
    build_central_reactivate_preview,
    execute_central_deprecate,
    execute_central_reactivate,
)
from skill_sync_sidecar.remote import FileRemote
from skill_sync_sidecar.operator_executor import (
    MAC_TOOL_INSTALL_TARGETS,
    OperatorExecutorError,
    local_device_identity,
    local_publish_root_for_source,
    run_mac_codex_install_from_central,
    run_mac_tool_install_from_central,
    run_mac_tool_uninstall,
    run_openclaw_approved_push_batch,
    run_openclaw_conflict_package,
)
from skill_sync_sidecar.ops_status import build_ops_status, reconcile_summary, render_ops_status_text
from skill_sync_sidecar.scanner import scan_roots
from skill_sync_sidecar.snapshot import write_snapshot
from skill_sync_sidecar.tool_status import build_device_tool_status


class OpsStatusTest(unittest.TestCase):

    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute module grouping")
    def test_modules_follow_families_and_package_paths_without_topic_or_ownership_guesses(self):
        names = ["installationPolicy","localPublicationPolicy","installationOwner", "skillToolOwner", "skillPlugin", "skillOwnership", "skillManagementRecords", "skillModuleRecords", "skillProjectModuleIdentity", "skillReviewedModuleIdentity", "skillModuleIdentity", "skillModuleSearchText", "skillModuleBuckets", "skillModuleStatus", "renderSkillModule", "renderSkillInventoryGroups", "skillModuleStateKey", "rememberSkillModuleExpansion", "setSkillModulesExpanded"]
        functions = []
        for name in names:
            start = DASHBOARD_HTML.index("    function " + name + "(")
            end = re.search(r"\n    (?:async )?function |\n    const |\n    \$\(", DASHBOARD_HTML[start+1:])
            functions.append(DASHBOARD_HTML[start:start+end.start()+1])
        script = r"""
const assert = require('node:assert/strict');
let location='local',query='';
const selectValue=()=>location,textInputValue=()=>query;
const currentClientId=()=>'mac',inventoryDeviceKey=id=>id==='openclaw'?'oc-vps':id;
const skillInstallationPairs=item=>item.installations||[];
const skillPublication=item=>({kind:item.changed?'changed':'published'});
const skillInventoryPresence=item=>({local:(item.installations||[]).some(p=>p.device_id==='mac'),repository:item.central.state==='published'||item.central.state==='deprecated',other:(item.installations||[]).some(p=>p.device_id==='oc-vps')});
const selectedSkillInventoryIds=new Set(['aliyun-b']),openSkillInventoryGroups=new Set(),closedSkillInventoryGroups=new Set();
const escapeHtml=s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const renderSkillInventoryRow=item=>`<article data-child="${escapeHtml(item.skill_id)}">child status</article>`;
const local=(id,state='published',extra={})=>({skill_id:id,central:{state},installations:[{device_id:'mac',tool_id:'codex',path:'/home/me/.codex/skills/'+id}],...extra});
const a=local('aliyun-a'),b=local('aliyun-b','unpublished',{pending:2,changed:true});
const ali=local('alibabacloud-cli-guidance');
const gs=local('gstack'),browse=local('browse','published',{installations:[{device_id:'mac',tool_id:'cursor',path:'/home/me/.cursor/skills/gstack/browse'}]});
const unrelated=local('task-unrelated');
assert.equal(skillModuleIdentity(a).key,'aliyun');assert.equal(skillModuleIdentity(ali).key,'aliyun');
assert.equal(skillModuleIdentity(local('feishu-notify')).key,'lark');assert.equal(skillModuleIdentity(local('lark-mail')).key,'lark');
assert.equal(skillModuleIdentity(gs).key,'gstack');assert.equal(skillModuleIdentity(browse).key,'gstack');
assert.equal(skillModuleIdentity(local('task-hub')),null);assert.equal(skillModuleIdentity(local('review-quality')),null);
assert.equal(skillModuleIdentity(local('gstackish')),null);assert.equal(skillModuleIdentity(local('aliyunrelated')),null);
assert.equal(skillModuleIdentity(local('tool:child')).key,'namespace:tool');
assert.equal(skillModuleIdentity(local('win-child','published',{installations:[{path:'C:\\Users\\me\\.codex\\skills\\my-package\\win-child'}]})).key,'package:my-package');
assert.equal(skillModuleIdentity(local('demo','published',{path:'/home/me/skills/demo/SKILL.md'})),null);
assert.equal(skillModuleIdentity(local('review','published',{installations:[{path:'/skills/gstack/review'},{path:'/skills/other/review'}]})),null);
assert.equal(skillModuleIdentity(local('review','published',{description:'Do not use gstack'})),null);
const independent=local('another-independent');
const items=[unrelated,a,independent,b,ali,gs,browse];const before=JSON.stringify(items);
let buckets=skillModuleBuckets(items,items);assert.equal(buckets.length,4);assert.equal(buckets[0].items.length,3);assert.equal(buckets[1].items.length,2);assert.deepEqual(buckets.filter(b=>!b.module).map(b=>b.items[0].skill_id),['task-unrelated','another-independent']);assert.deepEqual(buckets.filter(b=>b.module).map(b=>b.module.key),['aliyun','gstack']);assert.ok(buckets.slice(0,2).every(b=>b.module));
assert.equal(skillModuleBuckets([b],items)[0].total,3);assert.equal(skillModuleBuckets([b],[b])[0].module,null);
let stats=skillModuleStatus([a,b],'local');assert.deepEqual(stats,{published:1,unpublished:1,personal:0,marketplace:0,tool:0,plugin:0,retired:0,unknown:0,changed:1,installed:2,pending:2,selected:1});
assert.equal(skillModuleStatus([a,b],'repository').changed,0);
let currentSkillInventoryModel={items};
let html=renderSkillInventoryGroups(items);assert.equal((html.match(/class="skill-group skill-module-group"/g)||[]).length,2);assert.ok(!html.includes(' open>'));assert.ok(html.includes('已选 1'));assert.ok(html.includes('2 项待确认'));assert.ok(html.includes('data-child="aliyun-b"'));
const normalKey=skillModuleStateKey('aliyun');rememberSkillModuleExpansion({isConnected:true,open:true,dataset:{skillGroupId:normalKey}});
html=renderSkillInventoryGroups(items);assert.ok(html.includes(' open>'));assert.equal(openSkillInventoryGroups.size,1);
location='other';assert.notEqual(skillModuleStateKey('aliyun'),normalKey);location='local';
query='sls';html=renderSkillInventoryGroups([b]);assert.ok(html.includes(' open>'));assert.ok(html.includes('1 / 3'));assert.ok(html.includes('仅展示当前匹配项'));
const searchKey=skillModuleStateKey('aliyun');assert.notEqual(searchKey,normalKey);
rememberSkillModuleExpansion({isConnected:true,open:false,dataset:{skillGroupId:searchKey}});html=renderSkillInventoryGroups([b]);assert.ok(!html.includes(' open>'),'manual close wins even during a search');
rememberSkillModuleExpansion({isConnected:false,open:true,dataset:{skillGroupId:searchKey}});assert.ok(!openSkillInventoryGroups.has(searchKey),'detached toggle events ignored');
const groups=[{isConnected:true,open:true,dataset:{skillGroupId:searchKey}}];global.document={querySelectorAll:()=>groups};setSkillModulesExpanded(false);assert.equal(groups[0].open,false);setSkillModulesExpanded(true);assert.ok(openSkillInventoryGroups.has(searchKey));
assert.equal(JSON.stringify(items),before,'module presentation never rewrites authorship, paths or Skill content');
assert.ok(skillModuleSearchText(browse).includes('gstack'));assert.ok(skillModuleSearchText(local('lark-mail')).includes('feishu'));

const understandIds=['understand','understand-chat','understand-dashboard','understand-diff','understand-domain','understand-explain','understand-knowledge','understand-onboard'];
const understanding=understandIds.map(id=>local(id,'unpublished'));
const understandingBefore=JSON.stringify(understanding);
understanding.forEach(item=>assert.equal(skillModuleIdentity(item).key,'understand-anything'));
assert.equal(skillModuleIdentity(local('understand-anything:understand-chat')).key,'understand-anything');
assert.equal(skillModuleIdentity(local('understanding')),null);
assert.equal(skillModuleIdentity(local('understandable-tool')),null);
assert.equal(skillModuleIdentity(local('smart-explore')),null,'same topic does not imply the same package');
assert.equal(skillModuleBuckets(understanding,understanding).length,1);
query='';currentSkillInventoryModel={items:understanding};
html=renderSkillInventoryGroups(understanding);
assert.equal((html.match(/class="skill-group skill-module-group"/g)||[]).length,1);
assert.ok(html.includes('Understand Anything · 代码理解'));assert.ok(html.includes('8 个 Skill'));
assert.ok(html.includes('未发布 8'));assert.ok(!html.includes(' open>'));
understandIds.forEach(id=>assert.ok(html.includes(`data-child="${id}"`)));
query='understand-anything';
assert.ok(understanding.every(item=>skillModuleSearchText(item).includes(query)));
html=renderSkillInventoryGroups([understanding[1]]);
assert.ok(html.includes(' open>'));assert.ok(html.includes('1 / 8'));
const understandingKey=skillModuleStateKey('understand-anything');
rememberSkillModuleExpansion({isConnected:true,open:false,dataset:{skillGroupId:understandingKey}});
assert.ok(!renderSkillInventoryGroups([understanding[1]]).includes(' open>'));
assert.equal(JSON.stringify(understanding),understandingBefore,'grouping preserves source and ownership records');

// Cursor membership comes from version-matched reviewed provenance, not the tool or folder.
const cursorIds=['create-rule','create-skill','create-subagent','migrate-to-skills','shell','update-cursor-settings','automate','canvas','review-security'];
const cursorBuiltin=id=>local(id,'published',{
 central:{state:'published',content_hash:'cursor-version'},
 installations:[{device_id:'mac',tool_id:'cursor',path:'/home/me/.cursor/skills-cursor/'+id,content_hash:'cursor-version'}],
 ownership_evidence:[{skill_id:id,content_hash:'cursor-version',ownership:'third-party',source:'Cursor 内置',basis:'Reviewed bundled package'}]
});
const cursorItems=cursorIds.map(cursorBuiltin),cursorBefore=JSON.stringify(cursorItems);
query='';currentSkillInventoryModel={items:cursorItems};
cursorItems.forEach(item=>assert.equal(skillModuleIdentity(item).key,'cursor-builtin'));
assert.equal(skillModuleIdentity(cursorBuiltin('future-builtin')).key,'cursor-builtin');
assert.equal(skillModuleIdentity(local('create-rule')),null,'a name alone does not establish built-in provenance');
assert.equal(skillModuleIdentity(local('user-skill','published',{installations:[{device_id:'mac',tool_id:'cursor',path:'/home/me/.cursor/skills-cursor/user-skill'}]})),null);
const stale=cursorBuiltin('create-rule');stale.installations[0].content_hash='changed';
assert.equal(skillModuleIdentity(stale,'local'),null,'stale provenance is not enough to group a local copy');
assert.equal(skillModuleIdentity({...cursorBuiltin('create-rule'),ownership:'self'}),null,'explicit ownership declarations take precedence');
const elsewhere=cursorBuiltin('create-rule');elsewhere.ownership_evidence[0].source='Other vendor';
assert.equal(skillModuleIdentity(elsewhere),null);
assert.equal(skillModuleBuckets(cursorItems,cursorItems).length,1);
html=renderSkillInventoryGroups(cursorItems);assert.ok(html.includes('Cursor 内置'));assert.ok(!html.includes(' open>'));
assert.equal((html.match(/class="skill-group skill-module-group"/g)||[]).length,1);
query='Cursor';assert.ok(cursorItems.every(item=>skillModuleSearchText(item).includes(query)));
html=renderSkillInventoryGroups([cursorItems[0]]);assert.ok(html.includes(' open>'));assert.ok(html.includes('1 / 9'));
location='repository';assert.equal(skillModuleIdentity(stale,location).key,'cursor-builtin','repository uses its own matching version');
location='other';assert.equal(skillModuleIdentity(cursorItems[0],location),null,'local provenance does not classify an absent remote version');
location='local';query='';currentSkillInventoryModel={items:[...understanding,...cursorItems]};
html=renderSkillInventoryGroups(currentSkillInventoryModel.items);
assert.equal((html.match(/class="skill-group skill-module-group"/g)||[]).length,2,'the two packages remain separate');
assert.equal(JSON.stringify(cursorItems),cursorBefore);

const sourced=(id,source)=>local(id,'published',{
 central:{state:'published',content_hash:'checked'},
 installations:[{device_id:'mac',tool_id:'cursor',content_hash:'checked'}],
 ownership_evidence:[{skill_id:id,content_hash:'checked',ownership:'third-party',source}]
});
const mem=[sourced('mem-search','claude-mem'),sourced('make-plan','claude-mem'),sourced('babysit','claude-mem'),local('claude-mem')];
assert.ok(mem.every(item=>skillModuleIdentity(item,'local').key==='claude-mem'));
assert.equal(skillModuleIdentity(sourced('flattened-child','GStack'),'local').key,'gstack');
const anthropic=['docx','pdf','mcp-builder','skill-creator'].map(id=>sourced(id,'Anthropic'));
assert.ok(anthropic.every(item=>skillModuleIdentity(item,'local').key==='anthropic-skills'));
assert.equal(skillModuleIdentity(sourced('another-product','Anthropic'),'local'),null,'same company is not automatically a module');
const staleMem=sourced('mem-search','claude-mem');staleMem.installations[0].content_hash='new';
assert.equal(skillModuleIdentity(staleMem,'local'),null);assert.equal(skillModuleIdentity(staleMem,'repository').key,'claude-mem');
assert.equal(skillModuleIdentity({...sourced('make-plan','claude-mem'),ownership:'self'},'local'),null);
const ext=(id,kind)=>local(id,kind==='integration'?'published':'unpublished',{installations:[{
 device_id:'mac',tool_id:'cursor',plugin:{id:'sample-tools',kind,host:'OpenClaw'}
}]});
const pkgs=[ext('one','managed'),ext('two','managed'),ext('sample-tools','integration')];
const grouped=skillModuleBuckets(pkgs,pkgs,'local');
assert.deepEqual(grouped.map(b=>b.items.length),[2,1]);
assert.equal(grouped[0].module.label,'Sample Tools · 插件内置技能');
assert.equal(grouped[1].module.label,'Sample Tools · OpenClaw 集成');
assert.ok(renderSkillModule(grouped[0]).includes('插件托管 2'));
assert.ok(!renderSkillModule(grouped[0]).includes('未发布'));
assert.ok(renderSkillModule(grouped[1]).includes('已发布 1'));
const bundledItems=['agent-sdk-create-agent','autopilot','canvas'].map(id=>local(id,'unpublished',{installations:[{device_id:'mac',tool_id:'cursor',storage:'cursor_builtin'}]}));
const builtinGroups=skillModuleBuckets(bundledItems,bundledItems,'local');
assert.equal(builtinGroups.length,1);
assert.equal(builtinGroups[0].module.label,'Cursor 内置');
assert.ok(renderSkillModule(builtinGroups[0]).includes('工具托管 3'));
assert.ok(!renderSkillModule(builtinGroups[0]).includes('未发布'));
const own=(id,project='demo',repository='https://github.com/example/demo')=>local(id,'published',{
 central:{state:'published',ownership:'self',provenance:{ownership:'self',repository},project:{id:project,name:project}},
 installations:[{device_id:'mac',tool_id:'cursor',ownership:'self',provenance:{ownership:'self',repository},project:{id:project,name:project}}]
});
const selfItems=[own('first'),own('second')],selfBefore=JSON.stringify(selfItems);
assert.equal(skillModuleIdentity(selfItems[0],'local').key,skillModuleIdentity(selfItems[1],'local').key);
assert.equal(skillModuleIdentity(own('third','demo','https://github.com/example/demo.git/'),'local').key,skillModuleIdentity(selfItems[0],'local').key);
assert.notEqual(skillModuleIdentity(own('other-project','another'),'local').key,skillModuleIdentity(selfItems[0],'local').key,'projects within a repository stay distinct');
assert.notEqual(skillModuleIdentity(own('other-repository','demo','https://github.com/other/demo'),'local').key,skillModuleIdentity(selfItems[0],'local').key);
const conflict=own('conflict');conflict.installations.push({...conflict.installations[0],provenance:{ownership:'self',repository:'https://github.com/other/demo'}});
assert.equal(skillModuleIdentity(conflict,'local'),null);
const incomplete=own('incomplete');incomplete.installations.push({device_id:'mac',tool_id:'codex',ownership:'self',project:{id:'demo'}});
assert.equal(skillModuleIdentity(incomplete,'local'),null,'an incomplete self declaration cannot borrow another local copy');
assert.ok(skillModuleIdentity(incomplete,'repository'),'repository declaration is checked independently');
const noProject=own('missing-project');noProject.installations.push({device_id:'mac',tool_id:'codex',ownership:'self',provenance:{repository:'https://github.com/example/demo'}});
assert.equal(skillModuleIdentity(noProject,'local'),null);
const invalid=own('invalid','demo','https://github.com/example/demo?token=secret');assert.equal(skillModuleIdentity(invalid,'local'),null);
assert.equal(skillModuleIdentity(own('host-only','demo','https://github.com/example'),'local'),null);
const repoOnly=own('repo-only');repoOnly.installations[0]={device_id:'mac',tool_id:'cursor'};
assert.equal(skillModuleIdentity(repoOnly,'local'),null);assert.ok(skillModuleIdentity(repoOnly,'repository'));
const remote=own('remote');remote.installations[0].device_id='oc-vps';
assert.equal(skillModuleIdentity(remote,'local'),null);assert.ok(skillModuleIdentity(remote,'other'));
const different=own('different-location');different.installations.push({...different.installations[0],device_id:'oc-vps',project:{id:'other',name:'other'}});
assert.ok(skillModuleIdentity(different,'local'));assert.ok(skillModuleIdentity(different,'other'));assert.equal(skillModuleIdentity(different,'all'),null);
const remotePath=local('plain','published',{installations:[{device_id:'mac',tool_id:'cursor',path:'/skills/plain'},{device_id:'oc-vps',tool_id:'openclaw',path:'/skills/package/plain'}]});
assert.equal(skillModuleIdentity(remotePath,'local'),null);assert.equal(skillModuleIdentity(remotePath,'other').key,'package:package');
// Reviewed module evidence is independent of ownership and version/location bound.
const reviewed=(id,hash='local')=>local(id,'published',{
 central:{state:'published',content_hash:'repo'},
 installations:[{device_id:'mac',tool_id:'codex',content_hash:hash},{device_id:'oc-vps',tool_id:'openclaw',content_hash:'remote'}],
 module_evidence:[{skill_id:id,content_hash:'local',module_key:'reviewed:demo',label:'Demo <module>'}]
});
const reviewedItems=[reviewed('child-one'),reviewed('child-two')];
assert.equal(skillModuleIdentity(reviewedItems[0],'local').key,'reviewed:demo');
assert.equal(skillOwnership(reviewedItems[0],'local').id,'unknown','a module record never grants authorship');
assert.equal(skillModuleIdentity(reviewedItems[0],'repository'),null);assert.equal(skillModuleIdentity(reviewedItems[0],'other'),null);assert.equal(skillModuleIdentity(reviewedItems[0],'all'),null);
assert.equal(skillModuleIdentity(reviewed('child-one','new-version'),'local'),null);
const multiple=reviewed('multi');multiple.installations.push({device_id:'mac',tool_id:'cursor',content_hash:'unreviewed'});
assert.equal(skillModuleIdentity(multiple,'local'),null,'every selected version needs its own review');
multiple.module_evidence.push({skill_id:'multi',content_hash:'unreviewed',module_key:'reviewed:demo',label:'Demo <module>'});assert.ok(skillModuleIdentity(multiple,'local'));
multiple.module_evidence[1].module_key='another';assert.equal(skillModuleIdentity(multiple,'local'),null);
multiple.module_evidence[1].module_key='reviewed:demo';multiple.module_evidence[1].label='Different';assert.equal(skillModuleIdentity(multiple,'local'),null);
const absentHash=reviewed('absent');absentHash.installations.push({device_id:'mac',tool_id:'cursor'});assert.equal(skillModuleIdentity(absentHash,'local'),null);
const wrongId=reviewed('wrong');wrongId.module_evidence[0].skill_id='elsewhere';assert.equal(skillModuleIdentity(wrongId,'local'),null);
const declaredProject=own('declared-project');declaredProject.installations[0].content_hash='local';declaredProject.module_evidence=[{skill_id:'declared-project',content_hash:declaredProject.installations[0].content_hash,module_key:'wrong',label:'Wrong'}];
assert.notEqual(skillModuleIdentity(declaredProject,'local').key,'wrong','explicit project wins over conflicting display evidence');
location='local';query='';currentSkillInventoryModel={items:reviewedItems};html=renderSkillInventoryGroups(reviewedItems);assert.ok(!html.includes(' open>'));assert.ok(html.includes('Demo &lt;module&gt;'));assert.ok(!html.includes('Demo <module>'));
query='Demo';assert.ok(renderSkillInventoryGroups(reviewedItems).includes(' open>'));query='';
const combined=[...mem,...anthropic,...selfItems];currentSkillInventoryModel={items:combined};query='';location='local';
html=renderSkillInventoryGroups(combined);assert.equal((html.match(/class="skill-group skill-module-group"/g)||[]).length,3);assert.ok(!html.includes(' open>'));
query='Claude Mem';assert.ok(mem.every(item=>skillModuleSearchText(item,'local').includes(query)));assert.ok(renderSkillInventoryGroups(mem).includes(' open>'));
query='';assert.equal(JSON.stringify(selfItems),selfBefore);
"""
        result = subprocess.run([shutil.which("node"), "-e", "\n".join(functions)+script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)


    def test_reviewed_module_catalog_is_validated_and_never_changes_ownership(self):
        from skill_sync_sidecar.dashboard import _load_skill_ownership_catalog, _skill_inventory_model
        with TemporaryDirectory() as temp:
            path = Path(temp) / "skill-ownership.json"
            record = {"skill_id": "child", "content_hash": "a" * 64,
                      "module_key": "reviewed:demo", "label": "Demo", "basis": "shared runtime"}
            path.write_text(json.dumps({"version": 1, "entries": [], "modules": [record]}))
            catalog = _load_skill_ownership_catalog(path)
            self.assertEqual(catalog["state"], "loaded")
            skills = [{"skill_id": "child", "content_hash": "a" * 64}]
            before = json.dumps(skills)
            model = _skill_inventory_model([], central_skills=skills, blocked_items=[], ownership_catalog=catalog)
            self.assertEqual(model["items"][0]["module_evidence"], [record])
            self.assertNotIn("ownership_evidence", model["items"][0])
            self.assertNotIn("ownership", model["items"][0])
            self.assertEqual(model["ownership_catalog"]["module_matched_items"], 1)
            self.assertEqual(json.dumps(skills), before)
            skills[0]["content_hash"] = "b" * 64
            model = _skill_inventory_model([], central_skills=skills, blocked_items=[], ownership_catalog=catalog)
            self.assertEqual(model["items"][0]["module_evidence"], [])
            for bad in (None, {}, [None], [{**record, "content_hash": "invalid"}],
                        [{**record, "module_key": ""}], [{**record, "label": 4}],
                        [{**record, "module_key": "bad\nkey"}], [{**record, "label": "x" * 121}]):
                path.write_text(json.dumps({"version": 1, "entries": [], "modules": bad}))
                self.assertEqual(_load_skill_ownership_catalog(path)["state"], "invalid")

    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute dashboard filtering JavaScript")
    def test_reviewed_ownership_catalog_is_optional_validated_and_version_bound(self):
        from skill_sync_sidecar.dashboard import _load_skill_ownership_catalog, _skill_inventory_model
        with TemporaryDirectory() as temp:
            path = Path(temp) / "skill-ownership.json"
            self.assertEqual(_load_skill_ownership_catalog(path)["state"], "missing")
            record = {"skill_id": "demo", "content_hash": "a" * 64, "ownership": "self", "source": "Owned repo", "basis": "tracked source"}
            path.write_text(json.dumps({"version": 1, "entries": [record]}))
            catalog = _load_skill_ownership_catalog(path)
            self.assertEqual(catalog["state"], "loaded")
            skills = [{"skill_id": "demo", "content_hash": "a" * 64}, {"skill_id": "other", "content_hash": "b" * 64}]
            before = json.dumps(skills)
            model = _skill_inventory_model([], central_skills=skills, blocked_items=[], ownership_catalog=catalog)
            self.assertEqual(model["ownership_catalog"]["matched_items"], 1)
            self.assertEqual(model["items"][0]["ownership_evidence"][0]["source"], "Owned repo")
            self.assertEqual(json.dumps(skills), before)
            skills[0]["content_hash"] = "c" * 64
            model = _skill_inventory_model([], central_skills=skills, blocked_items=[], ownership_catalog=catalog)
            self.assertEqual(model["ownership_catalog"]["matched_items"], 0)
            for bad in ({}, {"version": 1, "entries": [{**record, "ownership": "guessed"}]},
                        {"version": 1, "entries": [{**record, "content_hash": "bad"}]},
                        {"version": 1, "entries": [None]}):
                path.write_text(json.dumps(bad))
                self.assertEqual(_load_skill_ownership_catalog(path)["state"], "invalid")
            path.write_text("invalid json")
            self.assertEqual(_load_skill_ownership_catalog(path)["entries"], [])

    def test_skill_dimensions_combine_scope_location_and_tool_without_changing_metadata(self):
        names = ["installationPolicy","localPublicationPolicy","installationOwner", "skillToolOwner", "skillPlugin", "inventoryDeviceKey", "inventoryToolKey", "skillInstallationPairs", "skillInventoryPresence", "skillToolIdsAtLocation", "filterSkillInventoryItems", "skillPublication", "skillModuleRecords", "skillProjectModuleIdentity", "skillReviewedModuleIdentity", "skillModuleIdentity", "skillModuleSearchText", "deviceFilterMatches", "macInstalledToolIds", "effectiveSkillScope", "skillScopeLabel", "selectSkillDimension", "skillManagementRecords", "skillOwnership", "skillProjects"]
        functions = []
        for name in names:
            start = DASHBOARD_HTML.index("    function " + name + "(")
            rest = DASHBOARD_HTML[start:]
            end = re.search(r"\n    (?:async )?function |\n    const |\n    \$\(", rest[1:])
            self.assertIsNotNone(end, name)
            functions.append(rest[:end.start() + 1])
        script = r"""
const assert = require('node:assert/strict');
const text = (value) => value == null || value === '' ? '-' : String(value);
let client = 'mac';
const currentClientId = () => client;
const defaults = {query:'', scope:'all', location:'all', tool:'all', central:'all', device:'all', sync:'all', quick:'all', triage:'all'};
const filter = (items, overrides) => filterSkillInventoryItems(items, {...defaults, ...overrides}).map(i => i.skill_id);
const items = [
 {skill_id:'repo', scope:'global', central:{state:'published', targets:['codex','claude']}, installations:[]},
 {skill_id:'local', scope:'project', central:{state:'unpublished'}, installations:[{device_id:'mac', tool_id:'cursor', state:'installed'}]},
 {skill_id:'remote', scope:'device-private', central:{state:'unpublished'}, installations:[{device_id:'oc-vps', tool_id:'openclaw', state:'installed'}]},
 {skill_id:'mixed', scope:'global', central:{state:'published', targets:['codex']}, installations:[{device_id:'mac', tool_id:'cursor'}, {device_id:'oc-vps', tool_id:'openclaw'}]},
 {skill_id:'unreported', scope:'unclassified', central:{state:'unpublished'}, installations:[]}
];
const managed={...items[1],skill_id:'extension',scope:'global',installations:[{device_id:'mac',tool_id:'cursor',plugin:{kind:'managed',id:'vendor'}}]};
assert.deepEqual(filter([managed,items[1]],{central:'unpublished',location:'local'}),['local']);
assert.deepEqual(filter([managed,items[1]],{central:'plugin',location:'local'}),['extension']);
const differing = {skill_id:'changed', central:{state:'published',content_hash:'repo'}, installations:[{device_id:'mac',tool_id:'cursor',content_hash:'local'}]};
const states = [...items,differing,{skill_id:'unknown'},{skill_id:'retired',central:{state:'deprecated'}}];
assert.deepEqual(filter(states,{central:'published'}), ['repo','mixed','changed']);
assert.deepEqual(filter(states,{central:'changed'}), ['changed']);
assert.deepEqual(filter(states,{central:'unpublished',location:'local'}), ['local']);
assert.deepEqual(filter(states,{central:'unknown'}), ['unknown']);
assert.deepEqual(filter(states,{central:'deprecated'}), ['retired']);
const before = JSON.stringify(items);
assert.deepEqual(filter(items, {scope:'project'}), ['local']);
assert.deepEqual(filter(items, {scope:'device-private'}), ['remote']);
assert.deepEqual(filter(items, {scope:'global', location:'repository', tool:'codex'}), ['repo', 'mixed']);
assert.deepEqual(filter(items, {location:'local', tool:'cursor'}), ['local', 'mixed']);
assert.deepEqual(filter(items, {location:'other', tool:'openclaw'}), ['remote', 'mixed']);
// A repository declaration must never stand in for a local/other installation.
assert.deepEqual(filter(items, {location:'local', tool:'codex'}), []);
assert.deepEqual(filter(items, {location:'other', tool:'codex'}), []);
assert.deepEqual(filter(items, {location:'repository', tool:'openclaw'}), []);
assert.deepEqual(filter(items, {location:'repository', tool:'claude-code'}), ['repo']);
assert.deepEqual(skillInventoryPresence(items[3]), {repository:true, local:true, other:true});
assert.deepEqual(skillInventoryPresence(items[4]), {repository:false, local:false, other:false});
assert.equal(skillScopeLabel('unclassified'), '范围未标记');
assert.deepEqual(filter([{skill_id:'lark-mail',scope:'global',central:{state:'published'},installations:[]}], {query:'feishu'}), ['lark-mail']);
assert.deepEqual(filter([{skill_id:'alibabacloud-cli-guidance',scope:'global',central:{state:'published'},installations:[]}], {query:'aliyun'}), ['alibabacloud-cli-guidance']);
assert.equal(JSON.stringify(items), before);
let currentSkillInventoryQuick = 'pending', currentSkillInventoryTriage = 'publishable', currentSkillsHubView = 'pending';
let redraws = 0;
const controls = {'skill-inventory-scope-filter':{value:'all'},'skill-inventory-location-filter':{value:'other'},'skill-inventory-tool-filter':{value:'openclaw'}};
const $ = (id) => controls[id];
function renderSkillInventoryFiltered() { redraws++; }
selectSkillDimension('scope','project');
assert.equal(controls['skill-inventory-scope-filter'].value,'project');
assert.equal(controls['skill-inventory-location-filter'].value,'other');
assert.equal(controls['skill-inventory-tool-filter'].value,'openclaw');
assert.equal(currentSkillInventoryQuick,'all');
assert.equal(currentSkillInventoryTriage,'all');
assert.equal(redraws,1);

// Current device identity is dynamic; Windows aliases are not other devices.
client = 'win';
const windows = [{skill_id:'windows', scope:'project', central:{state:'unpublished'}, installations:[{device_id:'windows',tool_id:'codex'}, {device_id:'mac',tool_id:'cursor'}]}];
assert.deepEqual(filter(windows, {location:'local',tool:'codex'}), ['windows']);
assert.deepEqual(filter(windows, {location:'other',tool:'codex'}), []);
assert.deepEqual(filter(windows, {location:'other',tool:'cursor'}), ['windows']);
// Empty targets remain unknown, not all tools; removed records do not count.
assert.equal(skillToolIdsAtLocation({central:{state:'published'}, installations:[]}, 'repository').size, 0);
assert.equal(skillInventoryPresence({central:{state:'unpublished'}, installations:[{device_id:'win',tool_id:'codex',state:'removed'}]}).local, false);
client = 'mac';
// Authorship is never inferred from tool, path, Skill ID or publishing status.
assert.equal(skillOwnership(items[3], 'local').id, 'unknown');
const self = {...items[1], ownership:'self', project_path:'/work/a'};
const external = {...items[3], central:{...items[3].central, ownership:'third-party'}};
assert.deepEqual(filter([self,external], {ownership:'self'}), ['local']);
assert.deepEqual(filter([self,external], {ownership:'third-party'}), ['mixed']);
assert.equal(skillOwnership({...self, central:{ownership:'third-party'}},'local').id,'unknown');
// Reviewed source evidence is version-bound and scoped to the maintenance tab.
const audited = {skill_id:'audited', central:{state:'published',content_hash:'repo'}, installations:[
 {device_id:'mac',tool_id:'codex',content_hash:'local'}, {device_id:'oc-vps',tool_id:'openclaw',content_hash:'other'}
], ownership_evidence:[
 {skill_id:'audited',content_hash:'repo',ownership:'self',source:'Owned repository',basis:'tracked source'},
 {skill_id:'audited',content_hash:'local',ownership:'third-party',source:'Vendor',basis:'installation receipt',customized:true}
]};
const auditBefore = JSON.stringify(audited);
assert.equal(skillOwnership(audited,'repository').id,'self');
assert.equal(skillOwnership(audited,'local').id,'third-party');
assert.equal(skillOwnership(audited,'local').customized,true);
assert.equal(skillOwnership(audited,'other').id,'unknown');
assert.equal(skillOwnership(audited,'all').id,'unknown');
assert.equal(skillOwnership({...audited,ownership:'self'},'local').id,'self','explicit declarations win');
assert.equal(skillOwnership({...audited,installations:[{device_id:'mac',tool_id:'codex',content_hash:'changed'}]},'local').id,'unknown','new versions need renewed evidence');
assert.equal(skillOwnership({...audited,ownership_evidence:[{skill_id:'different',content_hash:'local',ownership:'self',source:'wrong'}]},'local').id,'unknown');
assert.equal(JSON.stringify(audited),auditBefore);
assert.deepEqual(filter([audited],{location:'local',ownership:'third-party'}),['audited']);
const bundled={...audited,ownership_evidence:[{skill_id:'audited',content_hash:'local',ownership:'third-party',source:'Cursor 内置'}]};
assert.deepEqual(filter([bundled],{location:'local',query:'cursor 内置'}),['audited']);
assert.deepEqual(filter([bundled],{location:'repository',query:'cursor 内置'}),[]);


assert.deepEqual(skillProjects(self,'local'), [{id:'/work/a',name:'a',path:'/work/a'}]);
assert.deepEqual(filter([self,external],{project:'/work/a'}), ['local']);
assert.deepEqual(filter([self,external],{project:'unknown'}), []);
const pathProject = {...items[1],installations:[{device_id:'mac',tool_id:'codex',path:'/work/app/.codex/skills/demo'}]};
assert.equal(skillProjects(pathProject,'local')[0].path,'/work/app');
client = 'win';
const windowsProject = {...pathProject,installations:[{device_id:'win',tool_id:'codex',path:'C:\\work\\app\\.codex\\skills\\demo'}]};
assert.equal(skillProjects(windowsProject,'local')[0].path,'C:/work/app');
assert.equal(skillProjects({...pathProject,installations:[{device_id:'win',tool_id:'codex',path:'/Users/mac/.codex/skills/demo'}]},'local').length,0);
assert.equal(skillProjects({...pathProject,installations:[{device_id:'win',tool_id:'codex',path:'/home/admin/clawd/skills/demo'}]},'local')[0].name,'clawd');
// Identical display names are separate projects when paths differ.
assert.equal(skillProjects({...self,projects:[{path:'/work/a/app'},{path:'/work/b/app'}]},'local').length,3);
// Global skills with explicit project/projects declarations participate in project dimension orthogonally to scope.
const globalAone = {
  skill_id:'lib-aone-fix-bug-private', scope:'global',
  central:{state:'published',scope:'global',projects:[{id:'aone',name:'Aone'},{id:'sd-server',name:'sd-server'}]},
  installations:[{device_id:'win',tool_id:'codex',path:'/Users/mac/.codex/skills/lib-aone-fix-bug-private'}],
};
const globalPlain = {
  skill_id:'plain-global', scope:'global',
  central:{state:'published',scope:'global'},
  installations:[{device_id:'win',tool_id:'codex',path:'/work/app/.codex/skills/plain-global'}],
};
const mergedKg = {
  skill_id:'kg-use', scope:'global',
  central:{state:'published',scope:'global',project:{id:'kg-hub',name:'kg-hub'}},
  installations:[{device_id:'win',tool_id:'codex',project:{id:'kg-hub',name:'kg-hub',path:'/Users/mac/work-ai/kg-hub'}}],
};
assert.deepEqual(skillProjects(globalAone,'local').map(p=>p.id), ['aone','sd-server']);
assert.deepEqual(skillProjects(globalPlain,'local'), [], 'path inference stays restricted to project-scoped skills');
assert.deepEqual(skillProjects(mergedKg,'local'), [{id:'kg-hub',name:'kg-hub',path:'/Users/mac/work-ai/kg-hub'}]);
assert.deepEqual(filter([globalAone,globalPlain,self],{project:'aone'}), ['lib-aone-fix-bug-private']);
assert.deepEqual(filter([globalAone,globalPlain,self],{scope:'global',project:'aone'}), ['lib-aone-fix-bug-private']);
assert.deepEqual(filter([globalAone,globalPlain,self],{scope:'project',project:'aone'}), []);
assert.deepEqual(filter([globalAone,globalPlain,self],{project:'none'}), ['plain-global']);
assert.deepEqual(filter([globalAone,globalPlain,self],{project:'unknown'}), []);
console.log('scope, overlapping locations, tool-location relation, current-device identity, missing data and immutability verified');
"""
        done = subprocess.run([shutil.which("node"), "-e", "\n".join(functions) + script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute dashboard loading JavaScript")
    def test_dashboard_load_failure_preserves_last_result_and_stale_reads_stay_bounded(self):
        start = DASHBOARD_HTML.index("    async function refresh(force)")
        end = DASHBOARD_HTML.index('\n    $("refresh").addEventListener', start)
        script = r"""
const assert = require('node:assert/strict');
const fields = {error:{textContent:'',style:{}},updated:{textContent:'last successful read'}};
const $ = (id) => fields[id];
let mode = 'error', rendered = 0, forced = 0, latestSummaryRequest = 0;
const checks = [];
const reconcileSkillPublications = (inventory) => checks.push(inventory);
function render(status) { rendered++; }
async function fetch(url) {
  if (url.includes('refresh=1')) forced++;
  return {ok:true,json:async () => mode === 'error' ? {error:'certificate has expired'} : {dashboard:{skill_inventory:{items:[]}},summary_cache:{state:'stale'}}};
}
(async () => {
  await refresh(false);
  assert.equal(rendered,0); // A failed source never becomes an apparently empty inventory.
  assert.equal(fields.error.title,'certificate has expired');
  assert.equal(fields.error.textContent.includes('certificate'),false);
  mode = 'stale';
  await refresh(false);
  assert.equal(rendered,1);
  assert.equal(forced,0); // The server's existing background refresh keeps the request bounded.
  assert.equal(fields.updated.textContent.includes('最近上报'),true);
  assert.deepEqual(checks,[null]); // Stale inventory cannot confirm an upload.
})().catch(error => { console.error(error); process.exitCode=1; });
"""
        done = subprocess.run([shutil.which("node"), "-e", DASHBOARD_HTML[start:end] + script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_skill_dimensions_are_visible_and_rows_use_direct_tool_actions(self):
        self.assertIn('aria-label="Skill 主要分类"', DASHBOARD_HTML)
        for dimension in ("scope", "ownership", "project", "tool"):
            self.assertIn('data-dimension="' + dimension + '"', DASHBOARD_HTML)
        self.assertIn('id="skill-project-options"', DASHBOARD_HTML)
        for label in ("全局公共", "项目私有", "设备私有", "当前设备", "其他设备", "Skill 维护页签"):
            self.assertIn(label, DASHBOARD_HTML)
        row_start = DASHBOARD_HTML.index("    function renderSkillInventoryRow(")
        row_end = DASHBOARD_HTML.index("    function skillInventoryToolSummary(", row_start)
        row = DASHBOARD_HTML[row_start:row_end]
        self.assertNotIn('class="skill-tool-matrix"', row)
        self.assertNotIn('class="skill-inventory-local-install-buttons"', row)
        self.assertIn("skillToolCoverage(item)", row)
        self.assertIn("skillLocationBadges(item)", row)
        self.assertNotIn("skill-more-tools", DASHBOARD_HTML)
        self.assertIn("toggleSkillDimensionMore", DASHBOARD_HTML)

    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute dashboard dimension JavaScript")
    def test_skill_dimension_more_expands_inline_without_details_wrap(self):
        start = DASHBOARD_HTML.index("    function skillDimensionButton(")
        end = DASHBOARD_HTML.index("    // Claude, Cursor and DeepSeek paths:", start)
        snippet = DASHBOARD_HTML[start:end]
        script = r"""
const assert = require('node:assert/strict');
const escapeHtml = (v) => String(v ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
const text = (v) => v == null || v === '' ? '-' : String(v);
const renderSkillManagementTabs = () => {};
const skillInventoryTools = () => [
  {id:'claude-code',label:'Claude'},{id:'codex',label:'Codex'},{id:'cursor',label:'Cursor'},{id:'openclaw',label:'OpenClaw'},
  {id:'qoder',label:'Qoder'},{id:'doubao',label:'豆包'},{id:'workbuddy',label:'WorkBuddy'},
];
let activeFilters = {location:'local',scope:'all',ownership:'all',central:'all',project:'all',tool:'all'};
const skillInventoryFilters = () => ({...activeFilters});
const skillInventoryPresence = () => ({local:true});
const skillProjects = (item) => item.projects || [];
const filterSkillInventoryItems = (items, f) => items.filter((it) => {
  if (f.project === 'all') return true;
  if (f.project === 'none') return !(it.projects && it.projects.length);
  if (f.project === 'unknown') return false;
  return (it.projects || []).some((p) => p.id === f.project);
});
const els = {
  'skill-scope-options': {innerHTML:''},
  'skill-ownership-options': {innerHTML:''},
  'skill-publication-options': {innerHTML:''},
  'skill-inventory-central-filter': {options:[{value:'all',label:'全部状态'}]},
  'skill-inventory-project-filter': {innerHTML:'', value:'all'},
  'skill-project-options': {innerHTML:''},
  'skill-project-note': {textContent:'', hidden:false},
  'skill-tool-options': {innerHTML:''},
};
const $ = (id) => els[id];
const items = [
  ...Array.from({length:9}, (_, i) => ({skill_id:'p'+i, projects:[{id:`proj-${i+1}`, name:`Proj${i+1}`}]})),
  {skill_id:'common-1', projects:[]},
];
let currentSkillInventoryModel = {items};

renderSkillDimensions(items);
assert.equal(els['skill-project-note'].hidden, true);
assert.ok(!els['skill-project-options'].innerHTML.includes('<details'));
assert.ok(els['skill-project-options'].innerHTML.includes('更多项目 (4) ▾'));
assert.ok(els['skill-project-options'].innerHTML.includes('通用 / 未归属'));
assert.ok(!els['skill-project-options'].innerHTML.includes('Proj9'));
assert.ok(els['skill-tool-options'].innerHTML.includes('更多工具 (3) ▾'));
assert.ok(!els['skill-tool-options'].innerHTML.includes('Qoder'));

toggleSkillDimensionMore('project');
assert.ok(els['skill-project-options'].innerHTML.includes('Proj9'));
assert.ok(els['skill-project-options'].innerHTML.includes('收起 ▴'));
assert.ok(els['skill-project-options'].innerHTML.includes('aria-expanded="true"'));

activeFilters.project = 'proj-9';
toggleSkillDimensionMore('project');
assert.ok(els['skill-project-options'].innerHTML.includes('Proj9'));
assert.ok(els['skill-project-options'].innerHTML.includes('更多项目 (3) ▾'));

toggleSkillDimensionMore('tool');
assert.ok(els['skill-tool-options'].innerHTML.includes('Qoder'));
assert.ok(els['skill-tool-options'].innerHTML.includes('收起 ▴'));
"""
        done = subprocess.run([shutil.which("node"), "-e", snippet + "\n" + script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute dashboard tab JavaScript")
    def test_skill_management_tabs_preserve_filters_and_publication_status(self):
        names = ["installationPolicy","localPublicationPolicy","installationOwner", "skillToolOwner", "skillPlugin", "selectSkillManagementTab", "resetSkillInventoryFilters", "skillPublication", "skillInstallationPairs", "inventoryDeviceKey", "inventoryWithLiveLocal", "mergeInventoryScope", "effectiveSkillScope"]
        functions = []
        for name in names:
            start = DASHBOARD_HTML.index("    function " + name + "(")
            end = re.search(r"\n    (?:async )?function |\n    const |\n    \$\(", DASHBOARD_HTML[start + 1:])
            functions.append(DASHBOARD_HTML[start:start + end.start() + 1])
        script = r"""
const assert = require('node:assert/strict');
const currentClientId=()=>'mac',currentClientName=()=>'Mac';
const text=(v)=>v==null||v===''?'-':String(v);
let localWorkspaceFromExecutor=null;
const SKILL_TAB_FILTER_IDS=['search','sort','central-filter','scope-filter','ownership-filter','project-filter','tool-filter','device-filter','sync-filter'];
let currentSkillManagementTab='repository',currentSkillInventoryModel={items:[]};
let currentSkillInventoryQuick='all',currentSkillInventoryTriage='all',currentSkillsHubView='all';
const skillManagementTabFilters={};
let selectedSkillInventoryIds=new Set(['repo-selection']);
const controls=Object.fromEntries(SKILL_TAB_FILTER_IDS.map(key=>['skill-inventory-'+key,{value:key==='search'?'repo search':(key==='sort'?'name':'all')}]));
controls['skill-inventory-location-filter']={value:'repository'};
const $=(id)=>controls[id];
const renderSkillDimensions=()=>{},renderSkillInventoryFiltered=()=>{},renderSkillInventoryTriage=()=>{},renderSkillInventoryWorkbench=()=>{},renderSkillsHubChrome=()=>{};
global.window={lastDashboard:{}};
selectSkillManagementTab('local');
assert.equal(controls['skill-inventory-search'].value,'');
assert.equal(controls['skill-inventory-location-filter'].value,'local');
assert.equal(controls['skill-inventory-central-filter'].value,'changed');
assert.equal(selectedSkillInventoryIds.size,0);
controls['skill-inventory-search'].value='local search';
controls['skill-inventory-ownership-filter'].value='self';
selectSkillManagementTab('repository');
assert.equal(controls['skill-inventory-search'].value,'repo search');
assert.equal(controls['skill-inventory-ownership-filter'].value,'all');
selectSkillManagementTab('local');
assert.equal(controls['skill-inventory-search'].value,'local search');
assert.equal(controls['skill-inventory-ownership-filter'].value,'self');
resetSkillInventoryFilters();
assert.equal(controls['skill-inventory-location-filter'].value,'local');
assert.equal(controls['skill-inventory-search'].value,'');
assert.equal(controls['skill-inventory-central-filter'].value,'changed');
selectSkillManagementTab('other');assert.equal(controls['skill-inventory-location-filter'].value,'other');
assert.equal(controls['skill-inventory-central-filter'].value,'all');
resetSkillInventoryFilters();
assert.equal(controls['skill-inventory-central-filter'].value,'all');
const item={central:{state:'published',content_hash:'aaa'},installations:[{device_id:'mac',tool_id:'codex',content_hash:'aaa'},{device_id:'oc-vps',tool_id:'openclaw',content_hash:'different'}]};
assert.equal(skillPublication(item).label,'已发布 · 版本一致');
item.installations.push({device_id:'mac',tool_id:'cursor',content_hash:'bbb'});
assert.equal(skillPublication(item).kind,'changed');
item.central={state:'unpublished'};assert.equal(skillPublication(item).kind,'unpublished');
item.central={state:'deprecated'};assert.equal(skillPublication(item).kind,'retired');
item.central={};assert.equal(skillPublication(item).kind,'unknown');
item.central={state:'published',scope:'global',content_hash:'aaa'};item.skill_id='demo';item.installations=item.installations.slice(0,1);
const before=JSON.stringify(item);
localWorkspaceFromExecutor={tools:[{id:'codex',skill_items:[{skill_id:'demo',content_hash:'new-live-hash',ownership:'self'}]}]};
const merged=inventoryWithLiveLocal({items:[item]}).items[0];
assert.equal(merged.installations.length,1);
assert.equal(merged.installations[0].content_hash,'new-live-hash');
assert.equal(merged.installations[0].ownership,'self');
assert.equal(skillPublication(merged).kind,'changed');
assert.equal(JSON.stringify(item),before);
// Fresh local scans replace stale reported installations, including removed tools.
localWorkspaceFromExecutor={tools:[{id:'codex',skill_items:[]}],tool_registry:{tools:[{id:'codex'},{id:'cursor'}]}};
const stale={...item,installations:[{device_id:'mac',tool_id:'codex'},{device_id:'mac',tool_id:'cursor'},{device_id:'oc-vps',tool_id:'openclaw'}]};
assert.deepEqual(inventoryWithLiveLocal({items:[stale]}).items[0].installed_tools,['openclaw']);
"""
        result = subprocess.run([shutil.which("node"), "-e", "\n".join(functions) + script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_declared_skill_management_metadata_survives_snapshot_and_peer_inventory(self):
        from skill_sync_sidecar.dashboard import _central_snapshot_skill_items, _skill_inventory_model
        central = {"skill_id":"shared","scope":"project","project_path":"/work/shared","ownership":"self","targets":["codex"]}
        peer = {"skill_id":"external","scope":"project","path":"/work/vendor/skills/external","metadata":{"ownership":"third-party","project_name":"Vendor","project_path":"/work/vendor"}}
        with TemporaryDirectory() as tmp:
            snapshot = Path(tmp)
            (snapshot / "index.json").write_text(json.dumps({"skills":[central]}))
            records = _central_snapshot_skill_items(snapshot)
        result = _skill_inventory_model([{"device_id":"mac","tools":[{"id":"codex","skill_items":[peer]}]}], central_skills=records, blocked_items=[])
        items = {item["skill_id"]:item for item in result["items"]}
        self.assertEqual(items["shared"]["central"]["project_path"],"/work/shared")
        self.assertEqual(items["shared"]["central"]["ownership"],"self")
        installation = items["external"]["installations"][0]
        self.assertEqual(installation["ownership"],"third-party")
        self.assertEqual(installation["project_name"],"Vendor")
        self.assertNotIn("ownership",peer)  # Read-only transformation.

    def test_global_skill_projects_metadata_preserved_by_scanner_and_inventory(self):
        from skill_sync_sidecar.dashboard import _central_snapshot_skill_items, _skill_inventory_model
        from skill_sync_sidecar.scanner import scan_skill
        with TemporaryDirectory() as tmp:
            skill_dir = Path(tmp).resolve() / "lib-aone-fix-bug-private"
            skill_dir.mkdir()
            skill_md = skill_dir / "SKILL.md"
            skill_md.write_text("# Fix bug\n", encoding="utf-8")
            (skill_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "skill_id": "lib-aone-fix-bug-private",
                        "scope": "global",
                        "targets": ["claude-code", "codex"],
                        "projects": [{"id": "aone", "name": "Aone"}],
                    }
                ),
                encoding="utf-8",
            )
            record = scan_skill("sidecar", skill_dir, skill_md)
            self.assertEqual(record.scope, "global")
            self.assertEqual(record.management.get("projects"), [{"id": "aone", "name": "Aone"}])
            snapshot = Path(tmp) / "snapshot"
            snapshot.mkdir()
            (snapshot / "index.json").write_text(
                json.dumps(
                    {
                        "skills": [
                            {
                                "skill_id": "lib-aone-fix-bug-private",
                                "scope": "global",
                                "targets": ["claude-code", "codex"],
                                "projects": [{"id": "aone", "name": "Aone"}],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            records = _central_snapshot_skill_items(snapshot)
        result = _skill_inventory_model([], central_skills=records, blocked_items=[])
        items = {item["skill_id"]: item for item in result["items"]}
        self.assertEqual(items["lib-aone-fix-bug-private"]["scope"], "global")
        self.assertEqual(items["lib-aone-fix-bug-private"]["central"]["projects"], [{"id": "aone", "name": "Aone"}])


    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute compact tool actions")
    def test_all_registered_tool_icons_and_direct_action_routes(self):
        names = ["installationPolicy","localPublicationPolicy","installationOwner", "skillToolOwner", "skillPlugin", "toolIconSvg", "currentDeviceTools", "skillToolActionPlan", "skillToolCoverage", "skillInstallationPairs", "inventoryDeviceKey", "inventoryToolKey", "skillToolIdsAtLocation", "skillInventoryPresence", "skillInventoryTools", "skillTargetsTool", "effectiveSkillScope", "clickSkillToolIcon", "runSkillToolAction"]
        functions = []
        start = DASHBOARD_HTML.index("    const TOOL_BRAND_PATHS =")
        functions.append(DASHBOARD_HTML[start:DASHBOARD_HTML.index("    function toolIconSvg", start)])
        for name in names:
            start = re.search(r"    (?:async )?function " + name + r"\(", DASHBOARD_HTML).start()
            rest = DASHBOARD_HTML[start:]
            end = re.search(r"\n    (?:async )?function |\n    const |\n    \$\(", rest[1:])
            functions.append(rest[:end.start() + 1])
        script = r"""
const assert=require('node:assert/strict');
const text=v=>v==null||v===''?'-':String(v),escapeHtml=v=>String(v).replaceAll('"','&quot;');
const currentClientId=()=>'mac';let location='local';const selectValue=()=>location;
const macPublishSourcePath=item=>item.local_path||'';
const macInstalledToolIds=item=>new Set((item.installations||[]).filter(p=>p.device_id==='mac').map(p=>p.tool_id));
let executorAvailable=true,executorAllowLocalWrites=true,activeToolIconAction=false;
const writable=['codex','claude-code','cursor','qoder','doubao','workbuddy','deepseek-harness'];
let localToolRegistry={tools:writable.map(id=>({id,name:id,registered:true,supports_install:true,primary_root:'/home/'+id}))};
const localWorkspaceFromExecutor=null;global.window={lastDashboard:{}};
const repo={skill_id:'repo',scope:'global',central:{state:'published',targets:writable},installations:[{device_id:'mac',tool_id:'codex',is_symlink:true,path:'/home/codex/repo'}]};
const local={skill_id:'local',scope:'global',central:{state:'unpublished'},local_path:'/home/source/local',installations:[]};
const project={...local,skill_id:'private',scope:'project'};
let currentSkillInventoryModel={items:[repo,local,project]};
const calls=[];let destination='';
function showSkillToolDialog(item,toolId){calls.push(['inspect',item.skill_id,toolId]);}
function selectDashboardTab(tab){destination=tab;}
function closeToolActionDialog(){}
function showToolActionToast(){}
function setExecutorButtons(available){calls.push(['enabled',available,activeToolIconAction]);}
async function installCentralSkillToTool(button){calls.push(['central',button.dataset]);}
async function installLocalSkillToTool(button){calls.push(['local',button.dataset]);}
async function uninstallMacToolSkill(button){calls.push(['remove',button.dataset]);}
const button=(skillId,toolId)=>({dataset:{skillId,toolId}});
(async()=>{
 location='repository';
 const repositoryHtml=skillToolCoverage(repo);
 assert.ok(repositoryHtml.includes('当前设备工具'));
 assert.ok(repositoryHtml.includes('codex · 已链接 · 点击查看安装或更新'));
 assert.ok(repositoryHtml.includes('cursor · 未安装 · 点击安装'));
 assert.ok(repositoryHtml.includes('tool-icon-button available'));
 const restricted={...repo,central:{state:'published',targets:['codex','openclaw']}};
 const restrictedHtml=skillToolCoverage(restricted);
 for(const id of writable)assert.ok(restrictedHtml.includes('data-tool-id="'+id+'"'),id+' remains visible even without a target declaration');
 assert.ok(restrictedHtml.includes('其他适用工具'));
 assert.ok(restrictedHtml.includes('OpenClaw · 仓库适用'));
 assert.ok(restrictedHtml.includes('此 Skill 未声明适用于该工具。'));
 calls.length=0;await clickSkillToolIcon(button('repo','cursor'));
 assert.equal(calls[0][0],'central');assert.equal(calls[0][1].toolId,'cursor');
 calls.length=0;await clickSkillToolIcon(button('repo','codex'));
 assert.deepEqual(calls,[['inspect','repo','codex']]);
 // A different device's installation must not count as installed here.
 const remoteOnly=skillToolCoverage({...repo,installations:[{device_id:'oc-vps',tool_id:'cursor'}]});
 assert.ok(remoteOnly.includes('cursor · 未安装 · 点击安装'));
 calls.length=0;location='local';
 const html=skillToolCoverage(repo);
 for(const id of writable)assert.ok(html.includes('data-tool-id="'+id+'"'),id+' must be visible');
 assert.equal((html.match(/data-tool-id=/g)||[]).length,7);
 assert.ok(!html.includes('skill-tool-extra'));
 assert.ok(html.includes('已链接'));
 assert.notEqual(toolIconSvg('cursor'),toolIconSvg('codex'));
 await clickSkillToolIcon(button('repo','cursor'));
 assert.equal(calls[0][0],'central');assert.equal(calls[0][1].toolId,'cursor');
 assert.deepEqual(calls.at(-1),['enabled',true,false]); // Icons unlock after the operation.
 calls.length=0;
 await clickSkillToolIcon(button('local','qoder'));
 assert.equal(calls[0][0],'local');assert.equal(calls[0][1].sourcePath,'/home/source/local');
 calls.length=0;
 await clickSkillToolIcon(button('repo','codex'));
 assert.deepEqual(calls,[['inspect','repo','codex']]); // Installed icon never silently removes a Skill.
 calls.length=0;
 await runSkillToolAction('repo','codex','remove');
 assert.equal(calls[0][0],'remove');
 calls.length=0;
 await clickSkillToolIcon(button('private','cursor'));
 assert.deepEqual(calls,[['inspect','private','cursor']]);
 localToolRegistry.tools.find(t=>t.id==='doubao').registered=false;
 assert.ok(!skillToolCoverage(repo).includes('data-tool-id="doubao"'));
 calls.length=0;
 await clickSkillToolIcon(button('repo','doubao'));assert.equal(destination,'tool-setup');assert.equal(calls.length,0);
 location='other';calls.length=0;await clickSkillToolIcon(button('repo','cursor'));assert.equal(calls.length,0);
 assert.ok(!skillToolCoverage({...repo,installations:[{device_id:'oc-vps',tool_id:'openclaw'}]}).includes('<button'));
 location='local';executorAllowLocalWrites=false;calls.length=0;
 await runSkillToolAction('repo','cursor','install');assert.equal(calls.length,0);
 executorAllowLocalWrites=true;await runSkillToolAction('repo','cursor','unknown');assert.equal(calls.length,0);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
        result = subprocess.run([shutil.which("node"), "-e", "\n".join(functions)+script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute in-page installation confirmation")
    def test_tool_install_confirmation_cancels_and_writes_only_selected_tool(self):
        functions = []
        for name in ("confirmSkillWrite", "installCentralSkillToTool"):
            start = DASHBOARD_HTML.index("    async function " + name + "(")
            end = re.search(r"\n    (?:async )?function ", DASHBOARD_HTML[start + 1:])
            functions.append(DASHBOARD_HTML[start:start + end.start() + 1])
        script = r"""
const assert=require('node:assert/strict');
const nodes={};const $=id=>nodes[id]||(nodes[id]={value:'',disabled:false,focus(){}});
const dialog=$('skill-install-confirm-dialog');
dialog.showModal=()=>{dialog.open=true};dialog.close=()=>{dialog.open=false};
const escapeHtml=v=>String(v).replaceAll('<','&lt;');
const text=String,currentClientName=()=>'Mac',currentClientHelperName=()=>'Mac helper';
let executorAvailable=true,executorAllowLocalWrites=true;
const EXECUTOR_URL='http://preview.invalid';
const calls=[],changes=[],feedback=[];
const setReviewFeedback=()=>{},setExecutorStatus=()=>{},setExecutorButtons=()=>{},showExecutorOutput=()=>{},showLocalWriteGateHelp=()=>{};
const formatExecutorResult=JSON.stringify,executorErrorDetail=()=> 'preview failed';
const rememberLocalToolChanges=(...args)=>changes.push(args);
const rememberSkillRowFeedback=(...args)=>feedback.push(args);
const refreshAfterLocalToolOperation=async()=>changes.push(['refresh']);
let safe=true;
const fetch=async(url,options)=>{calls.push([url,JSON.parse(options.body)]);return {ok:true,json:async()=>({ok:true,safe_to_restore:safe})}};
const button={dataset:{skillId:'browser',toolId:'codex',toolLabel:'Codex'}};
const tick=()=>new Promise(setImmediate),event={preventDefault(){}};
(async()=>{
 let task=installCentralSkillToTool(button);await tick();
 assert.equal(dialog.open,true);assert.equal(calls.length,1);
 const input=$('skill-install-confirm-word'),submit=$('skill-install-confirm-submit'),form=$('skill-install-confirm-form');
 input.value='WRONG';input.oninput();assert.equal(submit.disabled,true);
 form.onsubmit(event);assert.equal(calls.length,1);assert.equal(dialog.open,true);
 $('skill-install-confirm-cancel').onclick();await task;
 assert.equal(calls.length,1);assert.equal(changes.length,0);assert.equal(dialog.open,false);
 calls.length=0;
 task=installCentralSkillToTool(button);await tick();
 assert.equal(input.value,'');assert.equal(submit.disabled,true);
 input.value='INSTALL';input.oninput();assert.equal(submit.disabled,false);
 form.onsubmit(event);await task;
 assert.equal(calls.length,2);
 assert.ok(calls[0][0].endsWith('/api/mac-tool-install-from-central-dry-run'));
 assert.ok(calls[1][0].endsWith('/api/mac-tool-install-from-central'));
 assert.deepEqual(calls[1][1],{skill_ids:['browser'],tool_id:'codex',confirm:'INSTALL'});
 assert.deepEqual(changes,[[['browser'],'codex','installed'],['refresh']]);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
        result = subprocess.run([shutil.which("node"), "-e", "\n".join(functions) + script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_operator_executor_reports_local_device_identity(self):
        with patch.dict(os.environ, {}, clear=True):
            identity = local_device_identity()

        self.assertEqual(identity["device_id"], "mac")
        self.assertEqual(identity["device_name"], "Mac 本机")
        self.assertEqual(identity["scope"], "local")

    def test_operator_executor_device_identity_can_be_configured(self):
        with patch.dict(os.environ, {"SKILL_SYNC_DEVICE_ID": "win", "SKILL_SYNC_DEVICE_NAME": "Windows 笔记本"}):
            identity = local_device_identity()

        self.assertEqual(identity["device_id"], "win")
        self.assertEqual(identity["device_name"], "Windows 笔记本")
        self.assertEqual(identity["scope"], "local")

    def test_device_tool_status_includes_lightweight_skill_items(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool_root = root / "codex-skills"
            self._write_skill(tool_root / "demo", "Demo", "Demo skill")

            tools = build_device_tool_status(
                [("codex", "Codex", [tool_root], "Codex 可发现目录")],
                measured_at="2026-07-23T00:00:00Z",
            )

            self.assertEqual(tools[0]["skills"], 1)
            self.assertEqual(tools[0]["skill_items"][0]["skill_id"], "demo")
            self.assertEqual(tools[0]["skill_items"][0]["scope"], "global")

    def test_parse_device_tool_roots_limits_observer_to_configured_tool(self):
        roots = parse_device_tool_roots(["deepseek-harness=/dsh-home/.dsh/skills"])

        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0][0], "deepseek-harness")
        self.assertEqual(roots[0][2], (Path("/dsh-home/.dsh/skills"),))

        manifests = parse_tool_plugin_manifests(["deepseek-harness=/dsh-data/profiles/web/package.json"])
        self.assertEqual(manifests["deepseek-harness"], Path("/dsh-data/profiles/web/package.json"))

    def test_device_tool_status_keeps_harness_plugins_separate_from_skills(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_root = root / ".dsh" / "skills"
            manifest = root / "profiles" / "web" / "package.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(
                json.dumps({"dependencies": {"dshmarket": "1.40.0", "dsh-knowledge-base": "0.1.5"}}),
                encoding="utf-8",
            )

            tools = build_device_tool_status(
                [("deepseek-harness", "DeepSeek Harness", [skill_root], "DeepSeek Harness 技能目录")],
                plugin_manifests={"deepseek-harness": manifest},
            )

            self.assertTrue(tools[0]["installed"])
            self.assertEqual(tools[0]["state"], "detected")
            self.assertEqual(tools[0]["skills"], 0)
            self.assertEqual(tools[0]["plugins"]["count"], 2)
            self.assertEqual([item["name"] for item in tools[0]["plugins"]["items"]], ["dsh-knowledge-base", "dshmarket"])

    def test_build_ops_status_summarizes_clean_sync_state(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            state_file = root / "state.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            state_file.write_text(
                json.dumps(
                    {
                        "status": "complete",
                        "daemon_status": "running",
                        "updated_at": "2026-06-14T00:00:00Z",
                        "cycles_run": 3,
                        "current_base_record": str(base_record),
                        "target": "mixed-scope-root",
                        "writer_policy": "push-pull",
                        "interval_seconds": 300,
                        "stop_on_blocked": False,
                        "cycles": [
                            {
                                "status": "complete",
                                "reason": "sync actions applied",
                                "snapshot_id": "snap-1",
                                "summary": {"noop": 1},
                                "blocked": 0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            status = build_ops_status(local_root, snapshot_dir, base_record=base_record, state_file=state_file)

            self.assertTrue(status["ok"])
            self.assertEqual(status["health"], "green")
            self.assertEqual(status["remote_snapshot"]["snapshot_id"], "snap-1")
            self.assertEqual(status["remote_snapshot"]["total"], 1)
            self.assertEqual(status["base_record"]["applied_count"], 1)
            self.assertEqual(status["daemon_state"]["cycles_run"], 3)
            self.assertEqual(status["daemon_state"]["target"], "mixed-scope-root")
            self.assertEqual(status["daemon_state"]["writer_policy"], "push-pull")
            self.assertEqual(status["daemon_state"]["interval_seconds"], 300)
            self.assertFalse(status["daemon_state"]["stop_on_blocked"])
            self.assertEqual(status["sync_plan"]["summary"], {"noop": 1})
            self.assertTrue(status["sync_plan"]["safe_to_apply"])

    def test_build_ops_status_reports_blocked_queue_as_yellow(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            blocked_report = root / "blocked-report.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            blocked_report.write_text(
                json.dumps(
                    {
                        "record_type": "skill-sync-blocked-report",
                        "created_at": "2026-06-23T00:00:00Z",
                        "writer_policy": "pull-only",
                        "total": 1,
                        "summary": {"writer_policy": 1},
                        "items": [
                            {
                                "skill_id": "demo",
                                "category": "writer_policy",
                                "status_action": "push",
                                "plan_action": "blocked",
                                "reason": "writer policy pull-only blocks push",
                                "recommendation": "Review before approved-push.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            status = build_ops_status(
                local_root,
                snapshot_dir,
                base_record=base_record,
                blocked_report=blocked_report,
                writer_policy="pull-only",
            )

            self.assertFalse(status["ok"])
            self.assertEqual(status["health"], "yellow")
            self.assertEqual(status["blocked_report"]["total"], 1)
            self.assertEqual(status["blocked_report"]["items"][0]["skill_id"], "demo")

            text = render_ops_status_text(status)

            self.assertIn("health: yellow", text)
            self.assertIn("blocked_report: total=1 writer_policy=pull-only", text)
            self.assertIn("blocked_item: demo", text)

    def test_reconcile_summary_extracts_openclaw_adoption_signals(self):
        with TemporaryDirectory() as tmp:
            report_path = Path(tmp) / "reconcile-report.json"
            report_path.write_text(
                json.dumps(
                    {
                        "label": "after-drift",
                        "local_total": 92,
                        "remote_total": 92,
                        "safe_to_auto_apply": True,
                        "summary": {"same_without_base": 32, "remote_new": 60},
                        "changed_since_previous": {"changed_count": 0, "changed": []},
                    }
                ),
                encoding="utf-8",
            )

            summary = reconcile_summary(report_path)

            self.assertTrue(summary["ok"])
            self.assertTrue(summary["safe_to_auto_apply"])
            self.assertEqual(summary["summary"]["remote_new"], 60)
            self.assertEqual(summary["changed_since_previous"]["changed_count"], 0)

    def test_build_ops_status_finds_latest_openclaw_reconcile_report(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            reconcile_report = root / "openclaw" / "run" / "reconcile" / "reconcile-report.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            reconcile_report.parent.mkdir(parents=True)
            reconcile_report.write_text(
                json.dumps(
                    {
                        "label": "openclaw-latest",
                        "created_at": "2026-06-14T00:00:00+00:00",
                        "local_total": 1,
                        "remote_total": 1,
                        "safe_to_auto_apply": True,
                        "summary": {"same_without_base": 1},
                        "changed_since_previous": {"changed_count": 0, "changed": []},
                    }
                ),
                encoding="utf-8",
            )

            status = build_ops_status(
                local_root,
                snapshot_dir,
                base_record=base_record,
                openclaw_reconcile_root=root / "openclaw",
            )

            self.assertTrue(status["openclaw_gate"]["ok"])
            self.assertEqual(status["openclaw_gate"]["selected_by"], "latest")
            self.assertEqual(status["openclaw_reconcile"]["label"], "openclaw-latest")

    def test_blocked_openclaw_gate_is_not_counted_as_artifact_error(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            reconcile_report = root / "openclaw" / "run" / "reconcile" / "reconcile-report.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            reconcile_report.parent.mkdir(parents=True)
            reconcile_report.write_text(
                json.dumps(
                    {
                        "label": "openclaw-blocked",
                        "created_at": "2026-06-14T00:00:00+00:00",
                        "local_total": 1,
                        "remote_total": 1,
                        "safe_to_auto_apply": False,
                        "summary": {"conflict": 1},
                        "changed_since_previous": {"changed_count": 1, "changed": ["demo"]},
                    }
                ),
                encoding="utf-8",
            )

            status = build_ops_status(
                local_root,
                snapshot_dir,
                base_record=base_record,
                openclaw_reconcile_root=root / "openclaw",
            )

            self.assertFalse(status["ok"])
            self.assertEqual(status["error_count"], 0)
            self.assertIn("conflict=1", status["openclaw_gate"]["blockers"])

    def test_render_ops_status_text_includes_key_operational_lines(self):
        status = {
            "ok": True,
            "health": "green",
            "local_root": "/tmp/skills",
            "remote_snapshot": {"ok": True, "snapshot_id": "snap-1", "total": 1, "created_at": "now"},
            "base_record": {"ok": True, "sync_id": "base-1", "snapshot_id": "snap-1", "applied_count": 1},
            "daemon_state": {
                "ok": True,
                "daemon_status": "running",
                "cycles_run": 2,
                "updated_at": "now",
                "last_cycle": {"status": "complete", "snapshot_id": "snap-1", "blocked": 0, "summary": {"noop": 1}},
            },
            "blocked_report": None,
            "sync_plan": {
                "ok": True,
                "safe_to_apply": True,
                "blocked": 0,
                "allowed": 1,
                "summary": {"noop": 1},
                "status_summary": {"unchanged": 1},
            },
            "openclaw_reconcile": {
                "ok": True,
                "safe_to_auto_apply": True,
                "local_total": 92,
                "remote_total": 92,
                "summary": {"same_without_base": 32},
                "changed_since_previous": {"changed_count": 0},
            },
            "openclaw_gate": {"available": True, "ok": True, "blockers": [], "selected_by": "latest"},
        }

        text = render_ops_status_text(status)

        self.assertIn("remote_snapshot: snap-1 total=1", text)
        self.assertIn("health: green", text)
        self.assertIn("blocked_report: none", text)
        self.assertIn("sync_plan: safe_to_apply=True blocked=0", text)
        self.assertIn("openclaw_reconcile: safe_to_auto_apply=True", text)
        self.assertIn("openclaw_gate: ok=True", text)
        self.assertIn("overall_ok: True", text)

    def test_ops_status_parser_command_emits_json(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-cli-ops")
            self._write_base_record(base_record, index)

            parser = build_parser()
            args = parser.parse_args(
                [
                    "ops-status",
                    "--local-root",
                    str(local_root),
                    "--remote-snapshot",
                    str(snapshot_dir),
                    "--base-record",
                    str(base_record),
                    "--json",
                ]
            )
            output = StringIO()

            with redirect_stdout(output):
                result = args.func(args)

            payload = json.loads(output.getvalue())
            self.assertEqual(result, 0)
            self.assertEqual(payload["remote_snapshot"]["snapshot_id"], "snap-cli-ops")
            self.assertEqual(payload["sync_plan"]["summary"], {"noop": 1})

    def test_status_command_includes_tool_summary(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool_root = root / "tool-root"
            self._write_skill(tool_root / "demo1", "Demo One", "Demo skill one")

            parser = build_parser()
            args = parser.parse_args(
                [
                    "status",
                    "--root",
                    f"local={root}",
                    "--tool-summary",
                    "--tool-root",
                    f"codex={tool_root}",
                    "--json",
                ]
            )
            output = StringIO()

            with redirect_stdout(output):
                result = args.func(args)

            payload = json.loads(output.getvalue())
            self.assertEqual(result, 0)
            self.assertEqual(payload["total"], 1)
            self.assertIn("tools", payload)
            self.assertEqual(len(payload["tools"]), 1)
            self.assertEqual(payload["tools"][0]["id"], "codex")
            self.assertEqual(payload["tools"][0]["skills"], 1)
            self.assertEqual(payload["tools"][0]["skill_items"][0]["skill_id"], "demo-one")

    def test_ops_status_exposes_live_blocked_plan_items(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"

            self._write_skill(local_root / "demo", "Demo", "Base skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-live-blocked")
            self._write_base_record(base_record, index)
            self._write_skill(local_root / "demo", "Demo", "Local change")

            status = build_ops_status(
                local_root,
                snapshot_dir,
                base_record=base_record,
                writer_policy="pull-only",
            )

            self.assertEqual(status["health"], "yellow")
            self.assertEqual(status["sync_plan"]["blocked"], 1)
            self.assertEqual(status["sync_plan"]["blocked_items"][0]["skill_id"], "demo")
            self.assertEqual(status["sync_plan"]["blocked_items"][0]["category"], "writer_policy")
            self.assertIn("approved-push", status["sync_plan"]["blocked_items"][0]["recommendation"])

    @patch("skill_sync_sidecar.dashboard._safe_hub_import_diagnosis", return_value={})
    def test_local_and_gateway_use_the_same_reviewed_sources(self, _diagnosis):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills = root / "local" / "skills"
            snapshot = root / "remote"
            cache = RemoteSnapshotCache(FileRemote(snapshot), "", root / "gateway" / "cache", 3600)
            self._write_skill(skills / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={skills}"]), snapshot, "snap-1")
            config = DashboardConfig(local_root=skills, remote_snapshot=snapshot)
            entry = {"skill_id": "demo", "content_hash": index["skills"][0]["content_hash"],
                     "ownership": "third-party", "source": "Reviewed bundle"}
            cache.cache_dir.parent.mkdir(parents=True)
            with patch("skill_sync_sidecar.dashboard.build_device_tool_status", return_value=[]):
                for expected, payload in (
                    ("missing", None),
                    ("loaded", {"version": 1, "entries": [entry]}),
                    ("loaded", {"version": 1, "entries": [dict(entry, content_hash="0" * 64)]}),
                    ("invalid", {"version": 1, "entries": [None]}),
                ):
                    if payload is not None:
                        for base in (skills.parent, cache.cache_dir.parent):
                            (base / "skill-ownership.json").write_text(json.dumps(payload))
                    local = build_dashboard_status(config)["dashboard"]["skill_inventory"]
                    gateway = build_gateway_status(cache)["dashboard"]["skill_inventory"]
                    self.assertEqual(local["ownership_catalog"]["state"], expected)
                    self.assertEqual(local["ownership_catalog"], gateway["ownership_catalog"])
                    for inventory in (local, gateway):
                        item = next(i for i in inventory["items"] if i["skill_id"] == "demo")
                        evidence = item.get("ownership_evidence", [])
                        self.assertEqual([e["source"] for e in evidence],
                                         ["Reviewed bundle"] if payload and payload["entries"] == [entry] else [])
            self.assertEqual(index["skills"][0]["content_hash"],
                             scan_roots([f"cc-switch={skills}"]).skills[0].content_hash)

    def test_dashboard_status_reuses_ops_status_model(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            peer_status = root / "openclaw-status.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            peer_status.write_text(
                json.dumps(
                    {
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "yellow",
                        "writer_policy": "pull-only",
                        "remote_snapshot": {"total": 95},
                        "sync_plan": {
                            "writer_policy": "pull-only",
                            "blocked": 1,
                            "local_overrides": {"total": 2, "skills": ["disk-cleanup", "lark-cli-adapter"]},
                        },
                        "blocked_report": {
                            "total": 1,
                            "items": [
                                {
                                    "skill_id": "beijing-recruitment",
                                    "status_action": "push",
                                    "category": "writer_policy",
                                    "reason": "writer policy pull-only blocks push",
                                    "recommendation": "Review the local change. If it should publish upstream, run an explicit approved push path instead of changing the unattended OpenClaw policy.",
                                }
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )

            status = build_dashboard_status(
                DashboardConfig(
                    local_root=local_root,
                    remote_snapshot=snapshot_dir,
                    base_record=base_record,
                    allow_new=True,
                    peer_status_files={"oc-vps": peer_status},
                )
            )
            devices = {device["id"]: device for device in status["dashboard"]["devices"]}

            self.assertEqual(status["health"], "yellow")
            self.assertEqual(status["service_health"], "green")
            self.assertEqual(status["sync_plan"]["summary"], {"noop": 1})
            self.assertIn("dashboard", status)
            self.assertEqual(status["dashboard"]["health"], "yellow")
            self.assertEqual(status["dashboard"]["blocked"], 1)
            self.assertEqual(status["dashboard"]["operator"]["headline"], "OpenClaw 更新待确认")
            self.assertIn("检查确认", status["dashboard"]["operator"]["next_action"])
            self.assertEqual(status["dashboard"]["operator"]["blocked_count"], 1)
            self.assertEqual(status["dashboard"]["operator"]["top_issue"]["peer_id"], "oc-vps")
            self.assertEqual(status["dashboard"]["operator"]["top_issue"]["skill_id"], "beijing-recruitment")
            self.assertEqual(status["dashboard"]["operator"]["top_issue"]["category"], "writer_policy")
            self.assertIn("检查", status["dashboard"]["operator"]["top_issue"]["action"])
            guide = status["dashboard"]["operator"]["action_guide"]
            self.assertEqual(guide["title"], "OpenClaw 更新需要确认")
            self.assertIn("OpenClaw 有 1 个本地 skill 变更", guide["summary"])
            self.assertIn("不是按钮失效", guide["summary"])
            self.assertIn("反复出现同一个 skill", guide["note"])
            self.assertEqual(guide["skills"], ["beijing-recruitment"])
            self.assertEqual(
                guide["steps"][0]["command"],
                "scripts/openclaw-approved-push-batch.sh beijing-recruitment",
            )
            self.assertEqual(
                guide["steps"][1]["command"],
                "scripts/openclaw-approved-push-batch.sh --yes beijing-recruitment",
            )
            self.assertEqual(
                status["dashboard"]["operator"]["top_issue"]["command"],
                "scripts/openclaw-approved-push-batch.sh beijing-recruitment",
            )
            self.assertIn("beijing-recruitment", status["dashboard"]["operator"]["next_action"])
            self.assertIn("保存到共享库", status["dashboard"]["operator"]["next_action"])
            self.assertIn("OpenClaw", status["dashboard"]["operator"]["sync_path"])
            self.assertEqual(status["dashboard"]["blocked_items"][0]["peer_id"], "oc-vps")
            self.assertEqual(status["dashboard"]["blocked_items"][0]["skill_id"], "beijing-recruitment")
            self.assertIn("saved to the shared library", status["dashboard"]["blocked_items"][0]["recommendation"])
            self.assertIn("approved-push", status["dashboard"]["blocked_items"][0]["recommendation"])
            self.assertIn("检查", status["dashboard"]["blocked_items"][0]["operator_action"])
            self.assertEqual(
                status["dashboard"]["blocked_items"][0]["operator_command"],
                "scripts/openclaw-approved-push-batch.sh beijing-recruitment",
            )
            self.assertEqual(devices["oc-vps"]["health"], "yellow")
            self.assertEqual(devices["oc-vps"]["blocked"], 1)
            self.assertEqual(devices["oc-vps"]["skills"], 95)
            self.assertEqual(devices["oc-vps"]["local_policy"], ["disk-cleanup", "lark-cli-adapter"])
            self.assertEqual(devices["oc-vps"]["freshness"]["state"], "fresh")
            self.assertIsNotNone(devices["oc-vps"]["last_seen_at"])
            self.assertNotIn("win", devices)
            self.assertEqual(status["dashboard"]["planned_devices"][0]["id"], "win")
            self.assertEqual(status["dashboard"]["planned_devices"][0]["policy"], "本阶段跳过")
            self.assertNotIn("windows", status["dashboard"]["operator"]["devices"])
            self.assertIn("deferred_devices", status["dashboard"]["operator"])
            self.assertIn("freshness=", status["dashboard"]["operator"]["devices"]["openclaw"])
            self.assertTrue(any(tool["id"] == "cc-switch" for tool in status["dashboard"]["tools"]))
            self.assertEqual(status["dashboard"]["local_workspace"]["scope"], "local")
            self.assertEqual(status["dashboard"]["local_workspace"]["device_id"], "mac")
            self.assertFalse(status["dashboard"]["local_workspace"]["operations"]["operate_other_devices"])
            self.assertEqual(status["dashboard"]["central_repository"]["scope"], "central")
            self.assertFalse(status["dashboard"]["central_repository"]["operations"]["direct_edit"])
            self.assertEqual(status["dashboard"]["device_map"]["scope"], "devices")
            self.assertTrue(any(device["id"] == "mac" and device["operation_scope"] == "local" for device in status["dashboard"]["device_map"]["items"]))
            self.assertTrue(any(device["id"] == "oc-vps" and device["operation_scope"] == "remote_read_only" for device in status["dashboard"]["device_map"]["items"]))
            self.assertIn("/api/summary", DASHBOARD_HTML)
            self.assertIn("Skill 管理", DASHBOARD_HTML)
            self.assertIn('class="dashboard-sidebar"', DASHBOARD_HTML)
            self.assertIn('id="skills-hub-header"', DASHBOARD_HTML)
            self.assertIn('id="skills-sync-notice"', DASHBOARD_HTML)
            self.assertIn("function selectSkillsHubView", DASHBOARD_HTML)
            self.assertIn("function renderSkillsHubChrome", DASHBOARD_HTML)
            self.assertIn("class=\"dashboard-tabs\"", DASHBOARD_HTML)
            self.assertIn("data-dashboard-tab=\"workbench\"", DASHBOARD_HTML)
            self.assertIn("data-dashboard-tab=\"next\"", DASHBOARD_HTML)
            self.assertIn("data-dashboard-tab=\"skill-list\"", DASHBOARD_HTML)
            self.assertIn("data-dashboard-tab=\"manual-import\"", DASHBOARD_HTML)
            self.assertIn("data-dashboard-tab=\"inventory\"", DASHBOARD_HTML)
            self.assertIn("data-dashboard-tab=\"other\"", DASHBOARD_HTML)
            self.assertIn("推荐下一步", DASHBOARD_HTML)
            self.assertIn("工作台", DASHBOARD_HTML)
            self.assertIn("id=\"simple-workbench-panel\"", DASHBOARD_HTML)
            self.assertIn("renderSimpleWorkbench", DASHBOARD_HTML)
            self.assertIn("openSimpleWorkbenchLibrary", DASHBOARD_HTML)
            self.assertIn("openSimpleWorkbenchPublish", DASHBOARD_HTML)
            self.assertIn("查看 skill 列表和安装勾选", DASHBOARD_HTML)
            self.assertIn("手动导入 skill（高级）", DASHBOARD_HTML)
            self.assertIn("Skill 清单", DASHBOARD_HTML)
            self.assertIn("<details class=\"support-drawer tab-mode\" open>", DASHBOARD_HTML)
            self.assertIn("selectDashboardTab", DASHBOARD_HTML)
            self.assertIn("support-drawer-body", DASHBOARD_HTML)
            self.assertIn("quick-status-details", DASHBOARD_HTML)
            self.assertIn("二级详情：状态数字", DASHBOARD_HTML)
            self.assertIn("status-strip", DASHBOARD_HTML)
            self.assertIn("状态摘要", DASHBOARD_HTML)
            self.assertIn("当前状态", DASHBOARD_HTML)
            self.assertIn("id=\"strip-health\"", DASHBOARD_HTML)
            self.assertIn("id=\"strip-blocked\"", DASHBOARD_HTML)
            self.assertIn("id=\"strip-focus-note\"", DASHBOARD_HTML)
            self.assertIn("id=\"strip-action-note\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"strip-scan-local\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"strip-dry-run\"", DASHBOARD_HTML)
            self.assertIn("个需要确认", DASHBOARD_HTML)
            self.assertIn("先看报告，不会自动覆盖", DASHBOARD_HTML)
            self.assertIn("先看报告，再决定保留哪一版", DASHBOARD_HTML)
            self.assertIn("runFirstConflictPackage", DASHBOARD_HTML)
            self.assertIn("还有 ${blocked} 件事要你确认", DASHBOARD_HTML)
            self.assertIn("不会自动写入共享库；确认后才会保存", DASHBOARD_HTML)
            self.assertIn("只剩版本差异", DASHBOARD_HTML)
            self.assertIn("先看只读差异报告，报告会给出推荐动作", DASHBOARD_HTML)
            self.assertIn("同步范围摘要", DASHBOARD_HTML)
            self.assertIn("renderStatusStrip", DASHBOARD_HTML)
            self.assertLess(
                DASHBOARD_HTML.index("id=\"simple-action-panel\""),
                DASHBOARD_HTML.index("id=\"conflict-resolution-panel\""),
            )
            self.assertNotIn("id=\"onboarding-wizard-panel\"", DASHBOARD_HTML)
            self.assertNotIn("新 skill 上架", DASHBOARD_HTML)
            self.assertNotIn("一条龙", DASHBOARD_HTML)
            self.assertLess(
                DASHBOARD_HTML.index("id=\"conflict-resolution-panel\""),
                DASHBOARD_HTML.index("class=\"support-drawer tab-mode\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("class=\"support-drawer tab-mode\""),
                DASHBOARD_HTML.index("class=\"easy-workspace panel\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("class=\"easy-workspace panel\""),
                DASHBOARD_HTML.index("class=\"quick-status-details\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("class=\"quick-status-details\""),
                DASHBOARD_HTML.index("class=\"status-strip\""),
            )
            self.assertIn("scope-switchboard", DASHBOARD_HTML)
            self.assertIn("Skill 同步分区", DASHBOARD_HTML)
            self.assertIn("scope-readonly-rail", DASHBOARD_HTML)
            self.assertIn("<details class=\"secondary-context\">", DASHBOARD_HTML)
            self.assertIn("二级详情：权限边界和执行细节", DASHBOARD_HTML)
            self.assertIn("id=\"scope-local-count\"", DASHBOARD_HTML)
            self.assertIn("id=\"scope-central-count\"", DASHBOARD_HTML)
            self.assertIn("id=\"scope-device-count\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"scope-scan\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"scope-dry-run\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"scope-publish\"", DASHBOARD_HTML)
            self.assertIn("renderScopeSwitchboard", DASHBOARD_HTML)
            self.assertIn("授权发现本机目录", DASHBOARD_HTML)
            self.assertIn("这里的操作只影响当前设备", DASHBOARD_HTML)
            self.assertIn("共享库和其他设备只读状态", DASHBOARD_HTML)
            self.assertIn("decision-console", DASHBOARD_HTML)
            self.assertLess(
                DASHBOARD_HTML.index("<section class=\"workspace-overview\""),
                DASHBOARD_HTML.index("<details id=\"review-queue-panel\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("<section class=\"workspace-overview\""),
                DASHBOARD_HTML.index("<section class=\"scope-switchboard\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("<details id=\"review-queue-panel\""),
                DASHBOARD_HTML.index("<section class=\"decision-console\""),
            )
            self.assertIn("id=\"operator-panel\"", DASHBOARD_HTML)
            self.assertIn("当前要做", DASHBOARD_HTML)
            self.assertIn("下一步", DASHBOARD_HTML)
            self.assertIn("技术摘要", DASHBOARD_HTML)
            self.assertIn("安全边界", DASHBOARD_HTML)
            self.assertIn("boundary-title", DASHBOARD_HTML)
            self.assertIn("高级：本机助手和执行日志", DASHBOARD_HTML)
            self.assertIn("guide-details", DASHBOARD_HTML)
            self.assertIn("conciseOperatorNext", DASHBOARD_HTML)
            self.assertIn("conciseGuideSummary", DASHBOARD_HTML)
            self.assertIn("renderSkillChips", DASHBOARD_HTML)
            self.assertIn("skill-chip-row", DASHBOARD_HTML)
            self.assertIn("id=\"review-queue-panel\"", DASHBOARD_HTML)
            self.assertIn("summary class=\"review-queue-head-summary\"", DASHBOARD_HTML)
            self.assertIn("处理入口", DASHBOARD_HTML)
            self.assertIn("收起", DASHBOARD_HTML)
            self.assertIn("确认清单", DASHBOARD_HTML)
            self.assertIn("需要确认", DASHBOARD_HTML)
            self.assertIn("renderReviewQueue", DASHBOARD_HTML)
            self.assertIn("id=\"review-queue-label\"", DASHBOARD_HTML)
            self.assertIn("id=\"review-queue-title\"", DASHBOARD_HTML)
            self.assertIn("版本确认", DASHBOARD_HTML)
            self.assertIn("先看差异报告，再决定保留哪一版", DASHBOARD_HTML)
            self.assertIn("当前版本差异", DASHBOARD_HTML)
            self.assertIn("点“生成只读报告”，报告会把推荐动作放在最上方", DASHBOARD_HTML)
            self.assertIn("版本差异处理进度", DASHBOARD_HTML)
            self.assertIn("id=\"simple-action-panel\"", DASHBOARD_HTML)
            self.assertIn("renderSimpleActionPanel", DASHBOARD_HTML)
            self.assertIn("现在不用做任何事", DASHBOARD_HTML)
            self.assertIn("当前没有需要你处理的同步事项", DASHBOARD_HTML)
            self.assertIn("没有确认前，本页不会自动改其他设备", DASHBOARD_HTML)
            self.assertIn("simple-action-done-line", DASHBOARD_HTML)
            self.assertIn("推荐下一步", DASHBOARD_HTML)
            self.assertIn("simple-choice-grid", DASHBOARD_HTML)
            self.assertIn("aria-label=\"处理版本差异\"", DASHBOARD_HTML)
            self.assertIn("先看版本差异", DASHBOARD_HTML)
            self.assertIn("两边都改过。现在只生成只读报告", DASHBOARD_HTML)
            self.assertIn("生成报告", DASHBOARD_HTML)
            self.assertIn("只看差异，不会改文件", DASHBOARD_HTML)
            self.assertNotIn("选择 ${skill} 保留哪一版", DASHBOARD_HTML)
            self.assertNotIn("我确定 OpenClaw 上的是最新版", DASHBOARD_HTML)
            self.assertNotIn("我确定共享库是正确版", DASHBOARD_HTML)
            self.assertIn("id=\"simple-action-feedback\"", DASHBOARD_HTML)
            self.assertIn("id=\"simple-action-feedback-title\"", DASHBOARD_HTML)
            self.assertIn("选择一个按钮后，这里会显示进度", DASHBOARD_HTML)
            self.assertIn("lastOperationFeedback", DASHBOARD_HTML)
            self.assertIn("simpleActionFeedbackHtml", DASHBOARD_HTML)
            self.assertIn("recentOperationFeedback", DASHBOARD_HTML)
            self.assertIn("shouldRememberOperationFeedback", DASHBOARD_HTML)
            self.assertIn("if (!cleanTitle || /^正在/.test(cleanTitle)) return false;", DASHBOARD_HTML)
            self.assertIn("kind === \"yellow\"", DASHBOARD_HTML)
            self.assertIn("kind === \"red\"", DASHBOARD_HTML)
            self.assertIn("没有写入|已拒绝|仍在修改|还有其他提醒|等待设备上报", DASHBOARD_HTML)
            self.assertIn("本次保存已完成", DASHBOARD_HTML)
            self.assertIn("操作边界：", DASHBOARD_HTML)
            self.assertIn("本页直接操作当前设备", DASHBOARD_HTML)
            self.assertIn("共享库只有确认保存才写入", DASHBOARD_HTML)
            self.assertIn("OpenClaw、Windows 和其他设备只展示状态", DASHBOARD_HTML)
            self.assertIn("simpleActionFactsHtml", DASHBOARD_HTML)
            self.assertIn("class=\"simple-action-facts\"", DASHBOARD_HTML)
            self.assertIn("状态概览", DASHBOARD_HTML)
            self.assertIn("simple-action-secondary", DASHBOARD_HTML)
            self.assertIn("<summary>其他选项</summary>", DASHBOARD_HTML)
            self.assertIn("simple-action-secondary-body", DASHBOARD_HTML)
            self.assertIn("simpleActionSecondaryHtml", DASHBOARD_HTML)
            self.assertIn("详情留在二级页面，需要时再看", DASHBOARD_HTML)
            self.assertIn("管理本机 skill", DASHBOARD_HTML)
            self.assertNotIn("renderSimpleActionMore", DASHBOARD_HTML)
            self.assertNotIn("simple-action-more", DASHBOARD_HTML)
            self.assertNotIn("查看详情（可选）", DASHBOARD_HTML)
            self.assertNotIn("simple-action-more-body", DASHBOARD_HTML)
            self.assertNotIn("查看清单<span>需要时再看原始队列", DASHBOARD_HTML)
            self.assertNotIn("看详情<span>只展开清单", DASHBOARD_HTML)
            self.assertIn("没有可保存更新", DASHBOARD_HTML)
            self.assertIn("不会自动删除", DASHBOARD_HTML)
            self.assertNotIn("renderSimpleDecisionList", DASHBOARD_HTML)
            self.assertNotIn("renderSimpleDecisionCard", DASHBOARD_HTML)
            self.assertIn("showDecisionExplanation", DASHBOARD_HTML)
            self.assertIn("恢复缺失设备", DASHBOARD_HTML)
            self.assertIn("从共享库恢复到", DASHBOARD_HTML)
            self.assertIn("restoreCentralSkill", DASHBOARD_HTML)
            self.assertIn("找回到 ${restoreDeviceLabel(item)}", DASHBOARD_HTML)
            self.assertIn("准备找回", DASHBOARD_HTML)
            self.assertIn("await restoreCentralSkill", DASHBOARD_HTML)
            self.assertIn("showLocalWriteGateHelp", DASHBOARD_HTML)
            self.assertIn("开启本机写入", DASHBOARD_HTML)
            self.assertIn("--allow-local-writes", DASHBOARD_HTML)
            self.assertIn("centralRestoreEndpointBase", DASHBOARD_HTML)
            self.assertIn("/api/mac-central-restore", DASHBOARD_HTML)
            self.assertIn("/api/openclaw-central-restore", DASHBOARD_HTML)
            self.assertIn("生成差异报告", DASHBOARD_HTML)
            self.assertIn("generateConflictPackage", DASHBOARD_HTML)
            self.assertIn("id=\"conflict-resolution-panel\"", DASHBOARD_HTML)
            self.assertIn("renderConflictResolutionPanel", DASHBOARD_HTML)
            self.assertIn("只读差异报告已生成", DASHBOARD_HTML)
            self.assertIn("版本差异摘要", DASHBOARD_HTML)
            self.assertIn("renderConflictVersionCard", DASHBOARD_HTML)
            self.assertIn("renderConflictChoiceGrid", DASHBOARD_HTML)
            self.assertIn("conflictFilesText", DASHBOARD_HTML)
            self.assertIn("OpenClaw 版", DASHBOARD_HTML)
            self.assertIn("共享库版", DASHBOARD_HTML)
            self.assertIn("共同基线", DASHBOARD_HTML)
            self.assertIn("文件：${count} 个", DASHBOARD_HTML)
            self.assertIn("版本指纹", DASHBOARD_HTML)
            self.assertIn("OpenClaw 当前缺失这个 skill，共享库仍有完整版本", DASHBOARD_HTML)
            self.assertIn("renderConflictRecommendedAction", DASHBOARD_HTML)
            self.assertIn("推荐下一步", DASHBOARD_HTML)
            self.assertIn("报告判断：OpenClaw 当前缺失，共享库仍有完整版本", DASHBOARD_HTML)
            self.assertIn("恢复共享库版到 OpenClaw", DASHBOARD_HTML)
            self.assertIn("其他选择和风险说明", DASHBOARD_HTML)
            self.assertIn("当前面板只会引导软删除/下架", DASHBOARD_HTML)
            self.assertIn("报告判断：共享库缺失，OpenClaw 仍有版本", DASHBOARD_HTML)
            self.assertIn("保存 OpenClaw 版到共享库", DASHBOARD_HTML)
            self.assertIn("先看版本差异", DASHBOARD_HTML)
            self.assertIn("两边都改过", DASHBOARD_HTML)
            self.assertIn("生成报告", DASHBOARD_HTML)
            self.assertIn("只看差异，不会改文件", DASHBOARD_HTML)
            self.assertIn("single-choice", DASHBOARD_HTML)
            self.assertIn("保留 OpenClaw 版", DASHBOARD_HTML)
            self.assertIn("保存 OpenClaw 版到共享库", DASHBOARD_HTML)
            self.assertIn("publishOpenclawVersionForConflict", DASHBOARD_HTML)
            self.assertIn("allow_conflict_local_wins", DASHBOARD_HTML)
            self.assertIn("confirmProtectedWrite", DASHBOARD_HTML)
            self.assertIn("确认保存 OpenClaw 版", DASHBOARD_HTML)
            self.assertIn("确认恢复共享库版", DASHBOARD_HTML)
            self.assertIn("将会：", DASHBOARD_HTML)
            self.assertIn("不会：", DASHBOARD_HTML)
            self.assertIn("直接取消或输入其他内容，不会写入", DASHBOARD_HTML)
            self.assertIn("只处理这一个 skill", DASHBOARD_HTML)
            self.assertIn("执行前保留 OpenClaw 当前目录备份", DASHBOARD_HTML)
            self.assertNotIn("这会把 OpenClaw 上的", DASHBOARD_HTML)
            self.assertIn("保留共享库版", DASHBOARD_HTML)
            self.assertIn("恢复共享库版到 OpenClaw", DASHBOARD_HTML)
            self.assertIn("restoreCentralVersionForConflict", DASHBOARD_HTML)
            self.assertIn("/api/openclaw-central-restore-dry-run", DASHBOARD_HTML)
            self.assertNotIn("这会用共享库版本覆盖 OpenClaw", DASHBOARD_HTML)
            self.assertIn("waitForSkillResolution", DASHBOARD_HTML)
            self.assertIn("waitForSkillsResolution", DASHBOARD_HTML)
            self.assertIn("正在确认是否完成", DASHBOARD_HTML)
            self.assertIn("正在确认结果是否收敛", DASHBOARD_HTML)
            self.assertIn("这一步只读，不会再写入", DASHBOARD_HTML)
            self.assertIn("版本差异已清空", DASHBOARD_HTML)
            self.assertIn("已写入，但确认项还没清空", DASHBOARD_HTML)
            self.assertIn("reviewItemsForSkill", DASHBOARD_HTML)
            self.assertIn("reviewItemsForSkills", DASHBOARD_HTML)
            self.assertIn("我手动合并", DASHBOARD_HTML)
            self.assertIn("查看诊断路径和版本指纹", DASHBOARD_HTML)
            self.assertIn("explainConflictChoice", DASHBOARD_HTML)
            self.assertIn("conflictPackageEndpoint", DASHBOARD_HTML)
            self.assertIn("/api/openclaw-conflict-package", DASHBOARD_HTML)
            self.assertIn("差异报告已生成", DASHBOARD_HTML)
            self.assertIn("先查看只读差异报告，再按推荐恢复、保存或手动处理", DASHBOARD_HTML)
            self.assertIn("approved=0", DASHBOARD_HTML)
            self.assertIn("没有写入共享库", DASHBOARD_HTML)
            self.assertIn("当前没有可保存更新。版本差异和删除确认不会通过这个按钮自动处理。", DASHBOARD_HTML)
            self.assertIn("本机助手未连接，无法执行检查或保存。", DASHBOARD_HTML)
            self.assertIn("RESTORE", DASHBOARD_HTML)
            self.assertIn("自动确认结果", DASHBOARD_HTML)
            self.assertIn("写入后回查", DASHBOARD_HTML)
            self.assertNotIn("simple-task-dry-run", DASHBOARD_HTML)
            self.assertNotIn("const simpleTaskDryRun", DASHBOARD_HTML)
            self.assertIn("id=\"simple-dry-run\"", DASHBOARD_HTML)
            self.assertIn("id=\"simple-publish\"", DASHBOARD_HTML)
            self.assertIn("id=\"simple-action-disabled-note\"", DASHBOARD_HTML)
            self.assertIn("primaryButtonText", DASHBOARD_HTML)
            self.assertIn("检查只读，不会写入共享库。", DASHBOARD_HTML)
            self.assertIn("下一步：点“保存到共享库”；会先检查，预览确认后才写入。", DASHBOARD_HTML)
            self.assertIn("setButtonLabel", DASHBOARD_HTML)
            self.assertIn("先检查更新", DASHBOARD_HTML)
            self.assertIn("可以保存更新", DASHBOARD_HTML)
            self.assertIn("保存到共享库", DASHBOARD_HTML)
            self.assertIn("检查通过后按钮会变成“保存到共享库”", DASHBOARD_HTML)
            self.assertIn("renderSimpleActionPanel(window.lastDashboard, currentReviewQueueItems)", DASHBOARD_HTML)
            self.assertIn("openAdvancedDetails", DASHBOARD_HTML)
            self.assertIn("openReviewDetails", DASHBOARD_HTML)
            self.assertIn("reviewDetailsUserOpened", DASHBOARD_HTML)
            self.assertIn("if (!reviewDetailsUserOpened) panel.open = false;", DASHBOARD_HTML)
            self.assertIn("if (advanced) advanced.open = true;", DASHBOARD_HTML)
            self.assertIn("const technical = document.querySelector(\".technical-workspace\");", DASHBOARD_HTML)
            self.assertIn("if (technical) technical.open = true;", DASHBOARD_HTML)
            self.assertIn("function openReviewDetails() {\n      reviewDetailsUserOpened = true;\n      selectDashboardTab(\"other\");", DASHBOARD_HTML)
            self.assertIn("openSupportDrawer", DASHBOARD_HTML)
            self.assertIn("<details class=\"advanced-workspace\">", DASHBOARD_HTML)
            self.assertIn("<details id=\"easy-workspace\" class=\"easy-workspace panel\"", DASHBOARD_HTML)
            self.assertIn("<summary class=\"easy-workspace-head\">", DASHBOARD_HTML)
            self.assertIn("手动导入 skill（高级）", DASHBOARD_HTML)
            self.assertIn("只有导入不在 Skill 清单里的 skill 时才用这里粘贴路径。", DASHBOARD_HTML)
            self.assertNotIn("场景 1", DASHBOARD_HTML)
            self.assertNotIn("场景 2", DASHBOARD_HTML)
            self.assertIn("手动导入（高级）", DASHBOARD_HTML)
            self.assertIn("粘贴一个 skill 文件夹或 SKILL.md 路径", DASHBOARD_HTML)
            self.assertIn("手动导入不在列表里的 skill", DASHBOARD_HTML)
            self.assertIn("三步添加到本机", DASHBOARD_HTML)
            self.assertIn("local-skill-guide", DASHBOARD_HTML)
            self.assertIn("新增本地 skill 流程", DASHBOARD_HTML)
            self.assertIn("粘贴路径", DASHBOARD_HTML)
            self.assertIn("安装本机", DASHBOARD_HTML)
            self.assertIn("保存共享", DASHBOARD_HTML)
            self.assertIn("安装到本机工具", DASHBOARD_HTML)
            self.assertIn("检查共享", DASHBOARD_HTML)
            self.assertIn("保存到共享库", DASHBOARD_HTML)
            self.assertIn("updateLocalSkillGuide", DASHBOARD_HTML)
            self.assertIn("保存到共享库", DASHBOARD_HTML)
            self.assertNotIn("把已确认的更新同步出去", DASHBOARD_HTML)
            self.assertNotIn("id=\"easy-sync-empty\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"easy-sync-actions\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"easy-sync-steps\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"easy-dry-run\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"easy-publish\"", DASHBOARD_HTML)
            self.assertIn("二级详情：Mac / OpenClaw / 中央库明细", DASHBOARD_HTML)
            self.assertIn("currentReviewQueueItems", DASHBOARD_HTML)
            self.assertIn("rerenderReviewQueueIfViewportModeChanged", DASHBOARD_HTML)
            self.assertIn("window.addEventListener(\"resize\"", DASHBOARD_HTML)
            self.assertIn("reviewActionText", DASHBOARD_HTML)
            self.assertIn("reviewRiskText", DASHBOARD_HTML)
            self.assertIn("reviewNextStepText", DASHBOARD_HTML)
            self.assertIn("review-meta", DASHBOARD_HTML)
            self.assertIn("review-controls", DASHBOARD_HTML)
            self.assertIn("review-dry-run-button", DASHBOARD_HTML)
            self.assertIn("runExecutorActionForSkill", DASHBOARD_HTML)
            self.assertIn("id=\"review-progress\"", DASHBOARD_HTML)
            self.assertIn("id=\"review-feedback\"", DASHBOARD_HTML)
            self.assertIn("确认处理进度", DASHBOARD_HTML)
            self.assertIn("reviewTaskResults", DASHBOARD_HTML)
            self.assertIn("renderReviewProgress", DASHBOARD_HTML)
            self.assertIn("renderReviewRecommendation", DASHBOARD_HTML)
            self.assertIn("review-recommendation", DASHBOARD_HTML)
            self.assertIn("下一步", DASHBOARD_HTML)
            self.assertIn("确认缺失项是恢复还是删除", DASHBOARD_HTML)
            self.assertIn("待同步：OpenClaw 普通待审", DASHBOARD_HTML)
            self.assertIn("OpenClaw 有新修改，可稍后处理", DASHBOARD_HTML)
            self.assertIn("reviewSourceChangedItems", DASHBOARD_HTML)
            self.assertIn("reviewIsSourceChangedItem", DASHBOARD_HTML)
            self.assertIn("先检查", DASHBOARD_HTML)
            self.assertIn("需单独处理：缺失/删除确认", DASHBOARD_HTML)
            self.assertIn("待同步：可保存更新", DASHBOARD_HTML)
            self.assertLess(DASHBOARD_HTML.index("待同步：OpenClaw 普通待审"), DASHBOARD_HTML.index("需单独处理：缺失/删除确认"))
            self.assertIn("<button id=\"review-sync-all\" type=\"button\" class=\"primary\" onclick=\"runExecutorAction('sync')\" disabled>", DASHBOARD_HTML)
            self.assertNotIn("id=\"review-dry-run-all\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"review-publish-all\"", DASHBOARD_HTML)
            self.assertIn("同步 ${syncSkillIds.length} 个 skill", DASHBOARD_HTML)
            self.assertIn("reviewSyncListHtml", DASHBOARD_HTML)
            self.assertIn("review-target-chip sync-${escapeHtml(state)}", DASHBOARD_HTML)
            for state_class in ("sync-conflict", "sync-delete", "sync-changed", "sync-ready", "sync-deferred"):
                self.assertIn(f".review-target-chip.{state_class}", DASHBOARD_HTML)
            self.assertIn("同步清单：", DASHBOARD_HTML)
            self.assertIn("syncPreviewConfirmText", DASHBOARD_HTML)
            self.assertIn("expected_local_hashes: expectedLocalHashes", DASHBOARD_HTML)
            self.assertIn("本次跳过（OpenClaw 仍在修改）", DASHBOARD_HTML)
            self.assertNotIn("保存会写入共享库。请输入 PUBLISH 确认", DASHBOARD_HTML)
            self.assertIn("allReviewPublishCandidatesReady", DASHBOARD_HTML)
            self.assertIn("publishCandidateSkillIds", DASHBOARD_HTML)
            self.assertIn("currentActionSkillIds", DASHBOARD_HTML)
            self.assertIn("lastPublishReceipt", DASHBOARD_HTML)
            self.assertIn("publishRemainingFeedback", DASHBOARD_HTML)
            self.assertIn("保存完成，还有其他提醒", DASHBOARD_HTML)
            self.assertIn("保存完成，OpenClaw 又有新修改", DASHBOARD_HTML)
            self.assertIn("保存写入成功，等待设备上报", DASHBOARD_HTML)
            self.assertNotIn("发布已提交，等待状态收敛", DASHBOARD_HTML)
            self.assertIn("refreshOpenclawPeerStatus", DASHBOARD_HTML)
            self.assertIn("/api/openclaw-peer-status-refresh", DASHBOARD_HTML)
            self.assertIn("executorErrorDetail", DASHBOARD_HTML)
            self.assertIn("点上方“同步”，预览确认后写入共享库", DASHBOARD_HTML)
            self.assertIn("重新检查", DASHBOARD_HTML)
            self.assertIn("renderReviewGroup", DASHBOARD_HTML)
            self.assertIn("renderReviewItem", DASHBOARD_HTML)
            self.assertIn("setReviewFeedback", DASHBOARD_HTML)
            self.assertIn("updateReviewTaskResult", DASHBOARD_HTML)
            self.assertIn("等待检查", DASHBOARD_HTML)
            self.assertIn("检查通过", DASHBOARD_HTML)
            self.assertIn("可以继续保存到共享库", DASHBOARD_HTML)
            self.assertIn("本次保存已完成", DASHBOARD_HTML)
            self.assertIn("这不是同一批保存失败", DASHBOARD_HTML)
            self.assertIn("相关确认项", DASHBOARD_HTML)
            self.assertIn("OpenClaw 仍在修改，已拒绝保存", DASHBOARD_HTML)
            self.assertIn("executorPayloadIsStaleSourceChange", DASHBOARD_HTML)
            self.assertIn("staleSourceChangeDetail", DASHBOARD_HTML)
            self.assertIn("源端仍在修改", DASHBOARD_HTML)
            self.assertIn("OpenClaw 有新修改", DASHBOARD_HTML)
            self.assertIn("OpenClaw 修改可稍后处理", DASHBOARD_HTML)
            self.assertIn("服务正常；OpenClaw 有新版本：${sourceChangedNames}。这是普通待审，可以稍后处理，不影响你继续管理当前设备的 skill。", DASHBOARD_HTML)
            self.assertIn("服务正常，普通待审", DASHBOARD_HTML)
            self.assertIn("可稍后处理", DASHBOARD_HTML)
            self.assertIn("待同步：OpenClaw 普通待审", DASHBOARD_HTML)
            self.assertIn(".review-item.deferrable", DASHBOARD_HTML)
            self.assertIn(".review-group.deferrable", DASHBOARD_HTML)
            self.assertIn(".simple-action-panel.deferrable", DASHBOARD_HTML)
            self.assertIn("reviewStatusKind", DASHBOARD_HTML)
            self.assertIn("reviewItemClass", DASHBOARD_HTML)
            self.assertIn("const ordinaryOnly = blocked > 0 && sourceChangedItems.length === blocked", DASHBOARD_HTML)
            self.assertIn("const pendingLabel = ordinaryOnly ? \"普通待审\" : \"待办\"", DASHBOARD_HTML)
            self.assertIn("OpenClaw 有新修改，可稍后处理。", DASHBOARD_HTML)
            self.assertIn("下一步：可稍后处理；继续管理本机 skill", DASHBOARD_HTML)
            self.assertIn("不阻塞", DASHBOARD_HTML)
            self.assertIn(".review-item.risky", DASHBOARD_HTML)
            self.assertIn(".review-group.risky", DASHBOARD_HTML)
            self.assertIn("继续管理本机 skill<span>新增、安装、保存共享。</span>", DASHBOARD_HTML)
            self.assertIn("这不是保存失败", DASHBOARD_HTML)
            self.assertIn("检查最新版本", DASHBOARD_HTML)
            self.assertNotIn("source-change-actions", DASHBOARD_HTML)
            self.assertNotIn("aria-label=\"OpenClaw 新修改处理\"", DASHBOARD_HTML)
            self.assertIn("先不提醒", DASHBOARD_HTML)
            self.assertNotIn("<button id=\"simple-defer-source\" type=\"button\" class=\"primary\" onclick=\"deferSourceChangedItems()\">先不提醒", DASHBOARD_HTML)
            self.assertIn("<button id=\"simple-defer-source\" type=\"button\" title=\"只隐藏首页提醒\" onclick=\"deferSourceChangedItems()\">先不提醒", DASHBOARD_HTML)
            self.assertIn("普通待审可稍后处理，不会阻塞本机工作区；OpenClaw 改完后，到二级确认清单检查最新版本。", DASHBOARD_HTML)
            self.assertIn("查看待审详情", DASHBOARD_HTML)
            self.assertNotIn("<button id=\"simple-dry-run\" type=\"button\" onclick=\"runExecutorAction('dry_run')\" disabled>检查最新版本</button>", DASHBOARD_HTML)
            self.assertIn("只隐藏首页提醒", DASHBOARD_HTML)
            self.assertIn("检查期间又变化会自动拒绝写入", DASHBOARD_HTML)
            self.assertIn("allSourceChangedReady", DASHBOARD_HTML)
            self.assertIn("可以保存 OpenClaw 更新", DASHBOARD_HTML)
            self.assertIn("showPublishGateHelp", DASHBOARD_HTML)
            self.assertIn("开启保存权限", DASHBOARD_HTML)
            self.assertIn("本机助手当前只允许检查", DASHBOARD_HTML)
            self.assertIn("检查通过：${names}。下一步保存到共享库。", DASHBOARD_HTML)
            self.assertIn("现在可以保存；保存前仍需要确认词。", DASHBOARD_HTML)
            self.assertIn("SOURCE_CHANGE_DEFERRALS_KEY", DASHBOARD_HTML)
            self.assertIn("sourceChangeDeferrals", DASHBOARD_HTML)
            self.assertIn("deferSourceChangedItems", DASHBOARD_HTML)
            self.assertIn("clearSourceChangeDeferrals", DASHBOARD_HTML)
            self.assertIn("clearSourceChangeDeferral", DASHBOARD_HTML)
            self.assertIn("actionableReviewItems", DASHBOARD_HTML)
            self.assertIn("!isDeferredSourceChange", DASHBOARD_HTML)
            self.assertIn("data-deferred", DASHBOARD_HTML)
            self.assertIn("暂时搁置", DASHBOARD_HTML)
            self.assertIn("当前不用处理", DASHBOARD_HTML)
            self.assertIn("首页已搁置", DASHBOARD_HTML)
            self.assertIn("review-clear-deferral-button", DASHBOARD_HTML)
            self.assertIn("先取消搁置", DASHBOARD_HTML)
            self.assertIn("已搁置；需要重新处理时再取消搁置", DASHBOARD_HTML)
            self.assertIn("当前不用处理；需要重新检查或保存时再取消搁置", DASHBOARD_HTML)
            self.assertIn("当前没有需要你马上处理的同步事项", DASHBOARD_HTML)
            self.assertIn("需要重新处理时再取消搁置", DASHBOARD_HTML)
            self.assertIn("搁置不会写入任何位置；需要重新处理时再取消搁置", DASHBOARD_HTML)
            self.assertIn("个普通待审", DASHBOARD_HTML)
            self.assertIn("可稍后处理；继续管理本机 skill，OpenClaw 改完后再检查最新版本。", DASHBOARD_HTML)
            self.assertIn("检查最新版本", DASHBOARD_HTML)
            self.assertNotIn("sourceChangedOnly) {\\n        panel.hidden = true", DASHBOARD_HTML)
            self.assertIn("保护性拒绝写入共享库", DASHBOARD_HTML)
            self.assertIn("保存已被拒绝；这里只重新读取 OpenClaw 最新队列。", DASHBOARD_HTML)
            self.assertIn("OpenClaw 待确认清单", DASHBOARD_HTML)
            self.assertIn("多设备待确认清单", DASHBOARD_HTML)
            self.assertIn("显示最近上报 · 正在后台更新", DASHBOARD_HTML)
            self.assertIn("refresh(true);", DASHBOARD_HTML)
            self.assertNotIn("setTimeout(() => refresh(true), 800)", DASHBOARD_HTML)
            self.assertIn("检查", DASHBOARD_HTML)
            self.assertIn(".review-meta-item:not(:last-child)", DASHBOARD_HTML)
            self.assertIn("查看检查命令", DASHBOARD_HTML)
            self.assertIn("确认缺失项是恢复还是删除", DASHBOARD_HTML)
            self.assertIn("reviewItemKey", DASHBOARD_HTML)
            self.assertIn("reviewItemVersionToken", DASHBOARD_HTML)
            self.assertIn("item.local_hash", DASHBOARD_HTML)
            self.assertIn("item.remote_hash", DASHBOARD_HTML)
            self.assertIn("item.base_hash", DASHBOARD_HTML)
            self.assertIn("item.source_hash", DASHBOARD_HTML)
            self.assertIn("simpleFeedback.className", DASHBOARD_HTML)
            self.assertIn("simple-action-feedback-detail", DASHBOARD_HTML)
            self.assertIn("只剩版本差异", DASHBOARD_HTML)
            self.assertIn("先看报告", DASHBOARD_HTML)
            self.assertNotIn("冲突表示 OpenClaw 和共享库都改过", DASHBOARD_HTML)
            self.assertNotIn("两边都改过，系统不会自动覆盖", DASHBOARD_HTML)
            self.assertNotIn("先生成冲突包", DASHBOARD_HTML)
            self.assertNotIn("先人工合并", DASHBOARD_HTML)
            self.assertIn("reviewIsPublishCandidate", DASHBOARD_HTML)
            self.assertIn(".review-item > div:nth-child(2)", DASHBOARD_HTML)
            self.assertNotIn("完整队列在下方高级诊断", DASHBOARD_HTML)
            self.assertNotIn("检查待审批", DASHBOARD_HTML)
            self.assertNotIn("display: none;\\n      }\\n      .review-list::after", DASHBOARD_HTML)
            self.assertIn("id=\"plain-detail-grid\"", DASHBOARD_HTML)
            self.assertIn("renderPlainDetails", DASHBOARD_HTML)
            self.assertIn("Mac 本机", DASHBOARD_HTML)
            self.assertIn("共享库收录", DASHBOARD_HTML)
            self.assertIn("回到上方任务卡处理", DASHBOARD_HTML)
            self.assertIn("<details class=\"technical-workspace\">", DASHBOARD_HTML)
            self.assertIn("高级：工具目录、版本号、原始队列", DASHBOARD_HTML)
            self.assertIn("workspace-overview", DASHBOARD_HTML)
            self.assertIn("只操作本机", DASHBOARD_HTML)
            self.assertIn("这里只是高级明细；日常操作请回到页面顶部页签", DASHBOARD_HTML)
            self.assertIn("日常操作请用页面顶部页签", DASHBOARD_HTML)
            self.assertIn("只有导入不在 Skill 清单里的 skill 时才用这里粘贴路径", DASHBOARD_HTML)
            self.assertNotIn("常用操作", DASHBOARD_HTML)
            self.assertLess(
                DASHBOARD_HTML.index("id=\"simple-action-panel\""),
                DASHBOARD_HTML.index("id=\"conflict-resolution-panel\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("id=\"conflict-resolution-panel\""),
                DASHBOARD_HTML.index("class=\"support-drawer tab-mode\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("class=\"support-drawer tab-mode\""),
                DASHBOARD_HTML.index("class=\"easy-workspace panel\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("class=\"easy-workspace panel\""),
                DASHBOARD_HTML.index("id=\"plain-detail-grid\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("class=\"easy-workspace panel\""),
                DASHBOARD_HTML.index("<section class=\"workspace-overview\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("id=\"plain-detail-grid\""),
                DASHBOARD_HTML.index("<section class=\"workspace-overview\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("<section class=\"workspace-overview\""),
                DASHBOARD_HTML.index("<section class=\"decision-console\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("<section class=\"workspace-overview\""),
                DASHBOARD_HTML.index("<details id=\"review-queue-panel\""),
            )
            self.assertIn("id=\"workspace-overview-summary\"", DASHBOARD_HTML)
            self.assertIn("renderWorkspaceOverviewSummary", DASHBOARD_HTML)
            self.assertIn("高级明细", DASHBOARD_HTML)
            self.assertIn("可操作 · 只影响当前设备", DASHBOARD_HTML)
            self.assertIn("workspace-flow", DASHBOARD_HTML)
            self.assertIn("本机操作流程", DASHBOARD_HTML)
            self.assertIn("1. 扫描", DASHBOARD_HTML)
            self.assertIn("只看会改什么，不写共享库", DASHBOARD_HTML)
            self.assertIn("确认无误后再写入共享库", DASHBOARD_HTML)
            self.assertNotIn("id=\"local-workspace-refresh\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"local-workspace-dry-run\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"local-workspace-publish\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"executor-dry-run\"", DASHBOARD_HTML)
            self.assertNotIn("id=\"executor-publish\"", DASHBOARD_HTML)
            self.assertIn("粘贴路径后点“开始”", DASHBOARD_HTML)
            self.assertIn("管理本机 skill", DASHBOARD_HTML)
            self.assertIn("新增、安装、保存共享。", DASHBOARD_HTML)
            self.assertIn("openLocalSkillWorkbench", DASHBOARD_HTML)
            self.assertIn("workspace.open = true", DASHBOARD_HTML)
            self.assertIn("inventory.open = true", DASHBOARD_HTML)
            self.assertIn("const input = $(\"local-skill-path\");", DASHBOARD_HTML)
            self.assertIn("input.focus()", DASHBOARD_HTML)
            self.assertIn("document.querySelector(\".local-skill-manager\")", DASHBOARD_HTML)
            technical_start = DASHBOARD_HTML.index("function openTechnicalWorkspace()")
            technical_end = DASHBOARD_HTML.index("function openSupportDrawer()", technical_start)
            technical_block = DASHBOARD_HTML[technical_start:technical_end]
            self.assertNotIn("local-skill-path", technical_block)
            self.assertNotIn("input.focus()", technical_block)
            self.assertIn("value=\"\" placeholder=\"粘贴 skill 文件夹或 SKILL.md 路径\"", DASHBOARD_HTML)
            self.assertNotIn("value=\"/Users/mac/.codex/skills/read-wechat-article\"", DASHBOARD_HTML)
            self.assertIn("id=\"local-skill-followup\"", DASHBOARD_HTML)
            self.assertIn("id=\"local-skill-detail\"", DASHBOARD_HTML)
            self.assertIn("id=\"local-skill-next\"", DASHBOARD_HTML)
            self.assertIn("local-skill-next", DASHBOARD_HTML)
            self.assertIn("查看保存明细", DASHBOARD_HTML)
            self.assertIn("setLocalSkillDetail", DASHBOARD_HTML)
            self.assertIn("setLocalSkillResult", DASHBOARD_HTML)
            self.assertIn("下一步：点“安装到本机工具”", DASHBOARD_HTML)
            self.assertIn("下一步：点“保存到共享库”", DASHBOARD_HTML)
            self.assertIn("需要跨设备复用时", DASHBOARD_HTML)
            self.assertIn("分析后的下一步", DASHBOARD_HTML)
            self.assertIn("localSkillFollowup.hidden", DASHBOARD_HTML)
            self.assertIn("保存权限未开启；点击查看开启方法", DASHBOARD_HTML)
            self.assertIn("showLocalSkillPublishGateHelp", DASHBOARD_HTML)
            self.assertIn("showLocalWriteGateHelp", DASHBOARD_HTML)
            self.assertIn("开启本机写入", DASHBOARD_HTML)
            self.assertIn("查看说明；不会写本机。", DASHBOARD_HTML)
            self.assertIn("--allow-local-writes", DASHBOARD_HTML)
            self.assertIn("当前可以先检查共享；保存到共享库需要先开启保存权限", DASHBOARD_HTML)
            self.assertIn("先点“安装到本机工具”；要共享给其他设备", DASHBOARD_HTML)
            self.assertIn("id=\"local-workspace-total\"", DASHBOARD_HTML)
            self.assertIn("id=\"local-workspace-blocked\"", DASHBOARD_HTML)
            self.assertIn("id=\"local-workspace-source\"", DASHBOARD_HTML)
            self.assertIn("id=\"local-workspace-action-note\"", DASHBOARD_HTML)
            self.assertIn("workspace-secondary", DASHBOARD_HTML)
            self.assertIn("查看数量和工具目录", DASHBOARD_HTML)
            self.assertIn("id=\"local-workspace-tool-summary\"", DASHBOARD_HTML)
            self.assertIn("本机 skill 管理入口", DASHBOARD_HTML)
            self.assertIn("按 skill 管理安装/移除", DASHBOARD_HTML)
            self.assertIn("重新扫描本机", DASHBOARD_HTML)
            self.assertIn("workspace-tool-details", DASHBOARD_HTML)
            self.assertIn("工具目录明细", DASHBOARD_HTML)
            self.assertIn("workspace-tool-manage", DASHBOARD_HTML)
            self.assertIn("查看 skill", DASHBOARD_HTML)
            self.assertIn("openLocalSkillInventory", DASHBOARD_HTML)
            self.assertIn("localWorkspaceToolInventoryId", DASHBOARD_HTML)
            self.assertIn("Skill 清单", DASHBOARD_HTML)
            self.assertIn('<option value="published">已发布</option>', DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-list-panel\"", DASHBOARD_HTML)
            self.assertIn("查看 skill 列表和安装勾选", DASHBOARD_HTML)
            self.assertIn("openSkillInventoryListPanel", DASHBOARD_HTML)
            self.assertIn("aria-label=\"发布状态\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-list\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-active-view\"", DASHBOARD_HTML)
            self.assertIn("skill-inventory-active-view", DASHBOARD_HTML)
            self.assertIn("renderSkillInventoryActiveView", DASHBOARD_HTML)
            self.assertIn("skillInventoryActiveViewModel", DASHBOARD_HTML)
            self.assertIn("skill-inventory-tool-summary", DASHBOARD_HTML)
            self.assertIn("aria-label=\"本机工具覆盖\"", DASHBOARD_HTML)
            self.assertIn("skillInventoryToolSummary", DASHBOARD_HTML)
            self.assertIn("已装：${escapeHtml(compactSkillList(installedLabels))}", DASHBOARD_HTML)
            self.assertIn("可装：${escapeHtml(compactSkillList(installableLabels))}", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-device-tool-overview\"", DASHBOARD_HTML)
            self.assertIn("renderSkillInventoryDeviceToolOverview", DASHBOARD_HTML)
            self.assertIn("openDeviceToolInventory", DASHBOARD_HTML)
            self.assertIn("本机未安装", DASHBOARD_HTML)
            self.assertIn("正在看：可安装到本机", DASHBOARD_HTML)
            self.assertIn("下一步：在每个 skill 行里勾选 Codex、Cursor 等工具", DASHBOARD_HTML)
            self.assertIn("正在看：本机已安装", DASHBOARD_HTML)
            self.assertIn("取消勾选会先检查并要求 REMOVE", DASHBOARD_HTML)
            self.assertIn("正在看：可保存共享", DASHBOARD_HTML)
            self.assertIn("先勾选要发布的 skill，再点“发布到中央仓库”", DASHBOARD_HTML)
            self.assertIn("正在看：项目级 skill", DASHBOARD_HTML)
            self.assertIn("正在看：全部 skill", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-search\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-central-filter\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-scope-filter\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-tool-filter\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-sync-filter\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-result-note\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-bulk-actions\"", DASHBOARD_HTML)
            self.assertIn("skill-inventory-filter-panel", DASHBOARD_HTML)
            self.assertIn('aria-label="搜索和筛选"', DASHBOARD_HTML)
            self.assertIn("已勾选项批量操作", DASHBOARD_HTML)
            self.assertIn("已勾选 ${escapeHtml(text(selectedItems.length))} 项", DASHBOARD_HTML)
            self.assertIn("先检查已勾选项，再一次确认发布到中央仓库", DASHBOARD_HTML)
            self.assertIn("skill-inventory-select", DASHBOARD_HTML)
            self.assertIn("toggleSkillInventorySelection", DASHBOARD_HTML)
            self.assertIn("selectedSkillInventoryItems", DASHBOARD_HTML)
            self.assertIn("clearSkillInventorySelection", DASHBOARD_HTML)
            self.assertIn("inventory-bulk-publish-button", DASHBOARD_HTML)
            self.assertIn("inventory-bulk-install-button", DASHBOARD_HTML)
            self.assertIn("inventory-bulk-remove-button", DASHBOARD_HTML)
            self.assertIn("publishSelectedSkillsToCentral", DASHBOARD_HTML)
            self.assertIn("bulkPublishCandidates", DASHBOARD_HTML)
            self.assertIn("installSelectedSkillsToTool", DASHBOARD_HTML)
            self.assertIn("uninstallSelectedSkillsFromTool", DASHBOARD_HTML)
            self.assertIn("showInventoryPublishGateHelp", DASHBOARD_HTML)
            self.assertIn("showCentralMutationGateHelp", DASHBOARD_HTML)
            self.assertIn("发布到中央仓库", DASHBOARD_HTML)
            self.assertIn("先检查，再确认，把这个本机 Skill 发布到远程仓库", DASHBOARD_HTML)
            self.assertIn("保存权限未开启；点击查看开启方法", DASHBOARD_HTML)
            self.assertIn("开启保存权限", DASHBOARD_HTML)
            self.assertIn("bulkInstallCandidatesForTool", DASHBOARD_HTML)
            self.assertIn("bulkUninstallCandidatesForTool", DASHBOARD_HTML)
            self.assertIn("recentLocalToolChanges", DASHBOARD_HTML)
            self.assertIn("rememberLocalToolChanges", DASHBOARD_HTML)
            self.assertIn("recentLocalToolChangeFor", DASHBOARD_HTML)
            self.assertIn("recentSkillRowFeedback", DASHBOARD_HTML)
            self.assertIn("rememberSkillRowFeedback", DASHBOARD_HTML)
            self.assertIn("recentSkillRowFeedbackFor", DASHBOARD_HTML)
            self.assertIn("skillInventoryRowFeedbackHtml", DASHBOARD_HTML)
            self.assertIn("skill-inventory-row-feedback", DASHBOARD_HTML)
            self.assertIn("已安装到 ${toolLabel}", DASHBOARD_HTML)
            self.assertIn("安装已取消", DASHBOARD_HTML)
            self.assertIn("保存已取消", DASHBOARD_HTML)
            self.assertIn("保存共享库失败", DASHBOARD_HTML)
            self.assertIn("recent-installed", DASHBOARD_HTML)
            self.assertIn("recent-removed", DASHBOARD_HTML)
            self.assertIn("tool-icon-state", DASHBOARD_HTML)
            self.assertIn("点击查看安装或更新", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-workbench\"", DASHBOARD_HTML)
            self.assertIn("本机工作区快捷操作", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-tool-overview\"", DASHBOARD_HTML)
            self.assertIn("本机工具覆盖概览", DASHBOARD_HTML)
            self.assertIn("renderSkillInventoryToolOverview", DASHBOARD_HTML)
            self.assertIn("${escapeHtml(text(installedCount))} 已装", DASHBOARD_HTML)
            self.assertIn("${escapeHtml(text(installableCount))} 可安装", DASHBOARD_HTML)
            self.assertIn("查看 ${escapeHtml(tool.label)} 已安装的 skill", DASHBOARD_HTML)
            self.assertIn("aria-label=\"当前客户端操作边界\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-current-client-title\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-current-client-detail\"", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-current-client-tools\"", DASHBOARD_HTML)
            self.assertIn("renderCurrentClientBoundary", DASHBOARD_HTML)
            self.assertIn("当前客户端：${deviceName}", DASHBOARD_HTML)
            self.assertIn("${deviceName} 的安装、移除和扫描只通过当前设备的本机助手执行。", DASHBOARD_HTML)
            self.assertIn("currentClientName", DASHBOARD_HTML)
            self.assertIn("currentClientId", DASHBOARD_HTML)
            self.assertIn("currentClientHelperName", DASHBOARD_HTML)
            self.assertIn("executorDeviceName", DASHBOARD_HTML)
            self.assertIn("${currentClientHelperName()}在线", DASHBOARD_HTML)
            self.assertIn("payload.device_name", DASHBOARD_HTML)
            self.assertIn("OpenClaw、Windows、NAS 只在这里展示状态，由各自客户端执行本机操作。", DASHBOARD_HTML)
            self.assertIn("这里是当前设备的 skill 工作区", DASHBOARD_HTML)
            self.assertIn("renderSkillInventoryWorkbench", DASHBOARD_HTML)
            self.assertIn("setSkillInventoryQuick", DASHBOARD_HTML)
            self.assertIn("skillInventoryQuickLabel", DASHBOARD_HTML)
            self.assertIn("可安装到本机", DASHBOARD_HTML)
            self.assertIn("本机已安装", DASHBOARD_HTML)
            self.assertIn("可保存共享", DASHBOARD_HTML)
            self.assertIn("待确认同步", DASHBOARD_HTML)
            self.assertIn("currentSkillInventoryQuick", DASHBOARD_HTML)
            self.assertIn("当前工作区", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-triage\"", DASHBOARD_HTML)
            self.assertIn("未共享整理", DASHBOARD_HTML)
            self.assertIn("id=\"skill-inventory-guide\"", DASHBOARD_HTML)
            self.assertIn("Skill 清单推荐操作", DASHBOARD_HTML)
            self.assertIn("renderSkillInventoryGuide", DASHBOARD_HTML)
            self.assertIn("skillInventoryGuideModel", DASHBOARD_HTML)
            self.assertIn("pending_blocking", DASHBOARD_HTML)
            self.assertIn("pending_ordinary", DASHBOARD_HTML)
            self.assertIn("推荐先处理高风险同步", DASHBOARD_HTML)
            self.assertIn("普通待审，不阻塞本机", DASHBOARD_HTML)
            self.assertIn("OpenClaw 有普通待审", DASHBOARD_HTML)
            self.assertIn("这不阻塞本机工作区", DASHBOARD_HTML)
            self.assertIn("推荐先让本机工具可用", DASHBOARD_HTML)
            self.assertIn("查看可安装", DASHBOARD_HTML)
            self.assertIn("有本机 skill 可以共享", DASHBOARD_HTML)
            self.assertIn("查看可保存", DASHBOARD_HTML)
            self.assertIn("本机工具已经有可用 skill", DASHBOARD_HTML)
            self.assertIn("可保存公用", DASHBOARD_HTML)
            self.assertIn("缺本机路径", DASHBOARD_HTML)
            self.assertIn("设备私有", DASHBOARD_HTML)
            self.assertIn("项目级 skill 怎么处理", DASHBOARD_HTML)
            self.assertIn("随项目仓维护，不装全局", DASHBOARD_HTML)
            self.assertIn("不从全局清单一键安装", DASHBOARD_HTML)
            self.assertIn("项目仓的 skills/ 目录和根级 AGENTS.md", DASHBOARD_HTML)
            self.assertLess(
                DASHBOARD_HTML.index("id=\"skill-inventory-workbench\""),
                DASHBOARD_HTML.index("id=\"skill-inventory-tool-overview\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("id=\"skill-inventory-tool-overview\""),
                DASHBOARD_HTML.index("id=\"skill-inventory-triage\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("id=\"skill-inventory-workbench\""),
                DASHBOARD_HTML.index("id=\"skill-inventory-list-panel\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("id=\"skill-inventory-triage\""),
                DASHBOARD_HTML.index("id=\"skill-inventory-list-panel\""),
            )
            self.assertIn("renderSkillInventoryTriage", DASHBOARD_HTML)
            self.assertIn("setSkillInventoryTriage", DASHBOARD_HTML)
            self.assertIn("unpublishedTriageKind", DASHBOARD_HTML)
            self.assertIn("当前整理视图", DASHBOARD_HTML)
            self.assertIn("filterSkillInventoryItems", DASHBOARD_HTML)
            self.assertIn("resetSkillInventoryFilters", DASHBOARD_HTML)
            self.assertIn("${filtered.length} 个结果 · 共 ${items.length} 个 Skill", DASHBOARD_HTML)
            self.assertIn("同一 Skill 可出现在多个页签", DASHBOARD_HTML)
            self.assertIn("renderSkillInventory", DASHBOARD_HTML)
            self.assertIn("inventoryWithLiveLocal", DASHBOARD_HTML)
            self.assertIn("按 skill 查看", DASHBOARD_HTML)
            self.assertIn("安装到 Codex", DASHBOARD_HTML)
            self.assertIn("Codex 已安装", DASHBOARD_HTML)
            self.assertIn("项目级不装全局", DASHBOARD_HTML)
            self.assertIn("tool-icon-grid", DASHBOARD_HTML)
            self.assertIn("skill-tool-matrix", DASHBOARD_HTML)
            self.assertIn("clickSkillToolIcon", DASHBOARD_HTML)
            self.assertIn("已链接", DASHBOARD_HTML)
            self.assertIn("未安装", DASHBOARD_HTML)
            self.assertIn(".skill-inventory-row-select {\n      grid-column: 1;\n      grid-row: 1;", DASHBOARD_HTML)
            self.assertIn(".skill-inventory-row-main { grid-column: 3; grid-row: 1;", DASHBOARD_HTML)
            self.assertIn('id="tool-action-dialog"', DASHBOARD_HTML)
            self.assertIn("查看路径和状态", DASHBOARD_HTML)
            self.assertIn("refreshAfterLocalToolOperation", DASHBOARD_HTML)
            self.assertIn("refreshLocalWorkspace({ quiet: true })", DASHBOARD_HTML)
            self.assertIn("document.addEventListener(\"toggle\"", DASHBOARD_HTML)
            self.assertIn("openSkillInventoryGroups", DASHBOARD_HTML)
            self.assertIn("skill-inventory-row-icon", DASHBOARD_HTML)
            self.assertIn("currentDashboardTab === \"skill-list\"", DASHBOARD_HTML)
            self.assertIn("openReviewDetailsForSkill", DASHBOARD_HTML)
            self.assertIn("查看该 Skill 的待确认事项", DASHBOARD_HTML)
            self.assertIn("data-review-skill-id", DASHBOARD_HTML)
            self.assertIn("review-item.focused", DASHBOARD_HTML)
            self.assertIn("skill-tool-toggle", DASHBOARD_HTML)
            self.assertIn("toggleMacToolSkill", DASHBOARD_HTML)
            self.assertIn("data-requires-write", DASHBOARD_HTML)
            self.assertIn("移除此 Skill", DASHBOARD_HTML)
            self.assertIn("installCentralSkillToCodex", DASHBOARD_HTML)
            self.assertIn("installCentralSkillToTool", DASHBOARD_HTML)
            self.assertIn("/api/mac-tool-install-from-central-dry-run", DASHBOARD_HTML)
            self.assertIn("/api/mac-tool-install-from-central", DASHBOARD_HTML)
            self.assertIn("/api/mac-tool-uninstall-dry-run", DASHBOARD_HTML)
            self.assertIn("/api/mac-tool-uninstall", DASHBOARD_HTML)
            self.assertIn("/api/central-deprecate-dry-run", DASHBOARD_HTML)
            self.assertIn("/api/central-deprecate", DASHBOARD_HTML)
            self.assertIn("/api/central-reactivate-dry-run", DASHBOARD_HTML)
            self.assertIn("/api/central-reactivate", DASHBOARD_HTML)
            self.assertIn("tool-action-dialog-actions", DASHBOARD_HTML)
            self.assertIn("把已勾选的 ${skillIds.length} 个共享库 skill 安装到 ${clientName} 的 ${toolLabel}", DASHBOARD_HTML)
            self.assertIn("把已勾选的 ${skillIds.length} 个 skill 从 ${clientName} 的 ${toolLabel} 可发现目录移走", DASHBOARD_HTML)
            self.assertIn("不会删除共享库内容", DASHBOARD_HTML)
            self.assertIn("保存到共享库", DASHBOARD_HTML)
            self.assertIn("inventory-publish-button", DASHBOARD_HTML)
            self.assertIn("publishInventorySkill", DASHBOARD_HTML)
            self.assertIn("macPublishSourcePath", DASHBOARD_HTML)
            self.assertIn("不会安装到 OpenClaw、Windows 或其他工具", DASHBOARD_HTML)
            self.assertIn("标记废弃", DASHBOARD_HTML)
            self.assertIn("恢复可用", DASHBOARD_HTML)
            self.assertIn("deprecateCentralSkill", DASHBOARD_HTML)
            self.assertIn("reactivateCentralSkill", DASHBOARD_HTML)
            self.assertIn("REACTIVATE", DASHBOARD_HTML)
            self.assertIn("不会删除 WebDAV 上的 zip 或历史文件", DASHBOARD_HTML)
            self.assertIn("不会自动安装到 Mac、OpenClaw 或其他设备", DASHBOARD_HTML)
            self.assertIn("row(\"已废弃\"", DASHBOARD_HTML)
            self.assertIn("查看详细清单和技术状态", DASHBOARD_HTML)
            self.assertIn("同步会做什么", DASHBOARD_HTML)
            self.assertLess(
                DASHBOARD_HTML.index("id=\"review-recommendation\""),
                DASHBOARD_HTML.index("id=\"review-progress\""),
            )
            self.assertLess(
                DASHBOARD_HTML.index("id=\"review-feedback\""),
                DASHBOARD_HTML.index("id=\"review-progress\""),
            )
            self.assertIn("按下方推荐按钮走；详情可以稍后再看。", DASHBOARD_HTML)
            self.assertIn("检查一下", DASHBOARD_HTML)
            self.assertIn("检查 ${syncSkillIds.length} 个（保存权限未开启）", DASHBOARD_HTML)
            self.assertIn("rerenderTopActionPanel", DASHBOARD_HTML)
            self.assertIn("现在可以点“同步”写入共享库", DASHBOARD_HTML)
            self.assertIn("涉及 skill", DASHBOARD_HTML)
            self.assertIn("<button id=\"simple-defer-source\" type=\"button\" title=\"只隐藏首页提醒\" onclick=\"deferSourceChangedItems()\">先不提醒", DASHBOARD_HTML)
            self.assertNotIn("source-change-actions", DASHBOARD_HTML)
            self.assertNotIn("<button type=\"button\" onclick=\"deferSourceChangedItems()\">暂时搁置</button>", DASHBOARD_HTML)
            self.assertNotIn("暂时搁置<span>仅隐藏首页提醒。</span>", DASHBOARD_HTML)
            self.assertNotIn("<ol class=\"review-recommendation-steps\">", DASHBOARD_HTML)
            self.assertIn("data-tool-id", DASHBOARD_HTML)
            self.assertIn("skillInventoryLocalInstallTools", DASHBOARD_HTML)
            self.assertIn("macInstallableTools", DASHBOARD_HTML)
            self.assertIn("macUninstallableTools", DASHBOARD_HTML)
            self.assertIn("macInstalledToolIds", DASHBOARD_HTML)
            self.assertIn("deepseek-harness", DASHBOARD_HTML)
            self.assertIn("DeepSeek Harness", DASHBOARD_HTML)
            self.assertIn("uninstallMacToolSkill", DASHBOARD_HTML)
            self.assertIn("toolInstallStatus", DASHBOARD_HTML)
            self.assertIn("本机兼容工具已安装", DASHBOARD_HTML)
            self.assertNotIn("items.slice(0, 40)", DASHBOARD_HTML)
            self.assertLess(
                DASHBOARD_HTML.index("id=\"skill-inventory-list\""),
                DASHBOARD_HTML.index("installCentralSkillToCodex"),
            )
            self.assertIn("renderLocalToolSummary", DASHBOARD_HTML)
            self.assertIn("toolSummaryItem", DASHBOARD_HTML)
            self.assertIn("已检测工具", DASHBOARD_HTML)
            self.assertIn("需整理提示", DASHBOARD_HTML)
            self.assertIn("只读状态 · 不直接编辑", DASHBOARD_HTML)
            self.assertIn("其他设备 · 只读观察", DASHBOARD_HTML)
            self.assertIn("是当前页面唯一能直接操作的设备", DASHBOARD_HTML)
            self.assertIn("otherDeviceItems", DASHBOARD_HTML)
            self.assertNotIn("<div class=\"workspace-actions\">", DASHBOARD_HTML)
            self.assertIn("<details class=\"workspace-secondary\">", DASHBOARD_HTML)
            self.assertIn("共享库", DASHBOARD_HTML)
            self.assertIn("这里是只读明细，不能直接编辑", DASHBOARD_HTML)
            self.assertIn("statusLabel", DASHBOARD_HTML)
            self.assertIn("scopeLabel", DASHBOARD_HTML)
            self.assertIn("共享库状态", DASHBOARD_HTML)
            self.assertIn("其他设备状态", DASHBOARD_HTML)
            self.assertIn("id=\"local-workspace-tools\"", DASHBOARD_HTML)
            self.assertIn("id=\"central-repository-kv\"", DASHBOARD_HTML)
            self.assertIn("id=\"device-map\"", DASHBOARD_HTML)
            self.assertIn("<details class=\"advanced-diagnostics\">", DASHBOARD_HTML)
            self.assertIn("高级诊断：原始状态、设备、工具、队列明细", DASHBOARD_HTML)
            self.assertIn("refreshLocalWorkspace", DASHBOARD_HTML)
            self.assertIn("id=\"devices\"", DASHBOARD_HTML)
            self.assertIn("id=\"planned-devices\"", DASHBOARD_HTML)
            self.assertIn("id=\"tools\"", DASHBOARD_HTML)
            self.assertIn("id=\"device-tools\"", DASHBOARD_HTML)
            self.assertIn("id=\"operator-headline\"", DASHBOARD_HTML)
            self.assertIn("id=\"operator-verdict\"", DASHBOARD_HTML)
            self.assertIn("dashboardHealthLabel", DASHBOARD_HTML)
            self.assertIn("服务正常，有同步提醒", DASHBOARD_HTML)
            self.assertIn("服务正常", DASHBOARD_HTML)
            self.assertIn("id=\"operator-brief\"", DASHBOARD_HTML)
            self.assertIn("renderOperatorBrief", DASHBOARD_HTML)
            self.assertIn("id=\"action-guide\"", DASHBOARD_HTML)
            self.assertIn("renderActionGuide", DASHBOARD_HTML)
            self.assertIn("copyCommand", DASHBOARD_HTML)
            self.assertIn("executor-panel", DASHBOARD_HTML)
            self.assertIn("runExecutorAction", DASHBOARD_HTML)
            self.assertIn("127.0.0.1:18765", DASHBOARD_HTML)
            self.assertIn("现在怎么做", DASHBOARD_HTML)
            self.assertIn("topIssueText", DASHBOARD_HTML)
            self.assertIn("blockedItemAction", DASHBOARD_HTML)
            self.assertIn("建议 / 下一步", DASHBOARD_HTML)
            self.assertIn("action-cell", DASHBOARD_HTML)
            self.assertIn("briefLine(\"issue\"", DASHBOARD_HTML)
            self.assertIn("有提醒", DASHBOARD_HTML)
            self.assertIn("正常", DASHBOARD_HTML)
            self.assertIn("更新于", DASHBOARD_HTML)
            self.assertIn("新鲜度", DASHBOARD_HTML)
            self.assertIn("renderDeviceTools", DASHBOARD_HTML)
            self.assertIn("freshnessPill", DASHBOARD_HTML)
            self.assertIn("daemon_writer_policy", DASHBOARD_HTML)
            self.assertIn("原始确认队列", DASHBOARD_HTML)
            self.assertIn("同步摘要", DASHBOARD_HTML)
            self.assertIn("同步进程", DASHBOARD_HTML)
            self.assertIn("设备本地策略", DASHBOARD_HTML)
            self.assertIn("产物路径", DASHBOARD_HTML)
            self.assertIn("暂无需要确认项", DASHBOARD_HTML)
            self.assertIn("shortHash", DASHBOARD_HTML)
            self.assertIn("/api/hub-import-preview", DASHBOARD_HTML)
            self.assertIn("id=\"hub-import-preview-button\"", DASHBOARD_HTML)

    def test_dashboard_beginner_guide_batches_openclaw_push_and_new_items(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            peer_status = root / "openclaw-status.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            peer_status.write_text(
                json.dumps(
                    {
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "yellow",
                        "writer_policy": "pull-only",
                        "remote_snapshot": {"total": 96},
                        "sync_plan": {
                            "writer_policy": "pull-only",
                            "blocked": 2,
                            "blocked_items": [
                                {
                                    "skill_id": "finance-auto-bookkeeping",
                                    "status_action": "push",
                                    "plan_action": "blocked",
                                    "allowed": False,
                                    "category": "writer_policy",
                                    "reason": "writer policy pull-only blocks push",
                                },
                                {
                                    "skill_id": "wechat-editorial-automation",
                                    "status_action": "local_new",
                                    "plan_action": "blocked",
                                    "allowed": False,
                                    "category": "writer_policy",
                                    "reason": "writer policy pull-only blocks push_new",
                                },
                            ],
                        },
                        "blocked_report": {"total": 0, "summary": {}, "items": []},
                    }
                ),
                encoding="utf-8",
            )

            status = build_dashboard_status(
                DashboardConfig(
                    local_root=local_root,
                    remote_snapshot=snapshot_dir,
                    base_record=base_record,
                    allow_new=True,
                    peer_status_files={"oc-vps": peer_status},
                )
            )

            guide = status["dashboard"]["operator"]["action_guide"]
            self.assertEqual(guide["state"], "yellow")
            self.assertEqual(guide["skills"], ["finance-auto-bookkeeping", "wechat-editorial-automation"])
            self.assertEqual(
                guide["steps"][0]["command"],
                "scripts/openclaw-approved-push-batch.sh finance-auto-bookkeeping wechat-editorial-automation",
            )
            self.assertEqual(
                guide["steps"][1]["command"],
                "scripts/openclaw-approved-push-batch.sh --yes finance-auto-bookkeeping wechat-editorial-automation",
            )
            self.assertEqual(
                status["dashboard"]["blocked_items"][1]["operator_command"],
                "scripts/openclaw-approved-push-batch.sh wechat-editorial-automation",
            )

    def test_dashboard_uses_live_blocked_items_when_report_is_stale(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            peer_status = root / "openclaw-status.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            peer_status.write_text(
                json.dumps(
                    {
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "yellow",
                        "writer_policy": "pull-only",
                        "remote_snapshot": {"total": 96},
                        "sync_plan": {
                            "writer_policy": "pull-only",
                            "blocked": 1,
                            "blocked_items": [
                                {
                                    "skill_id": "hebei-recruitment",
                                    "status_action": "push",
                                    "plan_action": "blocked",
                                    "allowed": False,
                                    "category": "writer_policy",
                                    "reason": "writer policy pull-only blocks push",
                                    "recommendation": "Review before approved-push.",
                                    "base_hash": "hash-before",
                                    "local_hash": "hash-after",
                                    "remote_hash": "hash-before",
                                }
                            ],
                        },
                        "blocked_report": {"total": 0, "summary": {}, "items": []},
                    }
                ),
                encoding="utf-8",
            )

            status = build_dashboard_status(
                DashboardConfig(
                    local_root=local_root,
                    remote_snapshot=snapshot_dir,
                    base_record=base_record,
                    allow_new=True,
                    peer_status_files={"oc-vps": peer_status},
                )
            )

            self.assertEqual(status["dashboard"]["blocked"], 1)
            self.assertEqual(status["dashboard"]["blocked_items"][0]["skill_id"], "hebei-recruitment")
            self.assertEqual(status["dashboard"]["blocked_items"][0]["source"], "live_sync_plan")
            self.assertEqual(status["dashboard"]["blocked_items"][0]["operator_state"], "source_changed")
            self.assertIn("不是上次保存失败", status["dashboard"]["blocked_items"][0]["status_description"])
            self.assertEqual(status["dashboard"]["operator"]["headline"], "服务正常，OpenClaw 可稍后处理")
            self.assertEqual(status["dashboard"]["operator"]["next_action"], "可以继续管理本机 skill；OpenClaw 改完后再检查。")
            self.assertEqual(status["dashboard"]["operator"]["action_guide"]["title"], "OpenClaw 修改可稍后处理")
            self.assertIn("可以稍后处理", status["dashboard"]["operator"]["action_guide"]["summary"])
            self.assertIn("不应阻塞其他独立更新", status["dashboard"]["operator"]["action_guide"]["note"])
            devices = {device["id"]: device for device in status["dashboard"]["devices"]}
            self.assertEqual(devices["oc-vps"]["note"], "普通待审：OpenClaw 有新修改")

    def test_dashboard_prioritizes_delete_review_over_source_changed(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "remote"
            base_record = root / "base-record.json"
            peer_status = root / "openclaw-status.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-1")
            self._write_base_record(base_record, index)
            peer_status.write_text(
                json.dumps(
                    {
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "yellow",
                        "writer_policy": "pull-only",
                        "remote_snapshot": {"total": 96},
                        "sync_plan": {
                            "writer_policy": "pull-only",
                            "blocked": 2,
                            "blocked_items": [
                                {
                                    "skill_id": "finance-auto-bookkeeping",
                                    "status_action": "push",
                                    "plan_action": "blocked",
                                    "allowed": False,
                                    "category": "writer_policy",
                                    "reason": "writer policy pull-only blocks push",
                                    "recommendation": "Review before approved-push.",
                                    "base_hash": "hash-before",
                                    "local_hash": "hash-after",
                                    "remote_hash": "hash-before",
                                },
                                {
                                    "skill_id": "session-knowledge-manager",
                                    "status_action": "local_deleted",
                                    "plan_action": "blocked",
                                    "allowed": False,
                                    "category": "delete_review",
                                    "reason": "local deletion requires restore or central deprecate review; remote files are not physically deleted",
                                    "recommendation": "Restore to the missing device or mark deprecated in central.",
                                    "base_hash": "delete-base",
                                    "local_hash": None,
                                    "remote_hash": "delete-base",
                                },
                            ],
                        },
                        "blocked_report": {"total": 0, "summary": {}, "items": []},
                    }
                ),
                encoding="utf-8",
            )

            status = build_dashboard_status(
                DashboardConfig(
                    local_root=local_root,
                    remote_snapshot=snapshot_dir,
                    base_record=base_record,
                    allow_new=True,
                    peer_status_files={"oc-vps": peer_status},
                )
            )

            guide = status["dashboard"]["operator"]["action_guide"]
            self.assertEqual(status["dashboard"]["blocked"], 2)
            self.assertEqual(status["dashboard"]["blocked_items"][0]["skill_id"], "session-knowledge-manager")
            self.assertEqual(status["dashboard"]["blocked_items"][0]["operator_state"], "delete_review")
            self.assertEqual(status["dashboard"]["blocked_items"][1]["skill_id"], "finance-auto-bookkeeping")
            self.assertEqual(status["dashboard"]["blocked_items"][1]["operator_state"], "source_changed")
            self.assertEqual(status["dashboard"]["operator"]["top_issue"]["skill_id"], "session-knowledge-manager")
            self.assertEqual(status["dashboard"]["operator"]["top_issue"]["category"], "delete_review")
            self.assertIn("建议先从共享库找回", status["dashboard"]["operator"]["top_issue"]["action"])
            self.assertIn("标记下架", status["dashboard"]["operator"]["top_issue"]["action"])
            self.assertEqual(guide["title"], "先处理缺失/删除确认")
            self.assertIn("session-knowledge-manager", guide["summary"])
            self.assertIn("不会静默删除", guide["summary"])
            self.assertIn("红色邮件提醒", guide["note"])
            self.assertIn("标记下架", guide["note"])

    def test_dashboard_hub_import_preview_response_is_non_writing_dry_run(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            hub = home / ".skillshub"
            cc_switch = home / ".cc-switch" / "skills"
            work = root / "work"

            self._write_skill(hub / "stale", "stale", "old")
            self._write_skill(cc_switch / "stale", "stale", "new")
            self._write_skill(cc_switch / "fresh", "fresh", "fresh")
            # skillshub 已不在默认 targets 里（T-0260 第 6 步）；要导入 Hub 的技能得显式声明
            for name in ("stale", "fresh"):
                (cc_switch / name / "manifest.json").write_text(
                    json.dumps({"skill_id": name, "scope": "global", "targets": ["skillshub"]}), encoding="utf-8"
                )

            response = build_hub_import_preview_response(
                work,
                hub_root=hub,
                source_roots=[("cc-switch", cc_switch)],
            )

            self.assertTrue(response["ok"])
            self.assertEqual(response["mode"], "dry_run")
            self.assertFalse(response["writes_files"])
            self.assertTrue(Path(response["preview"]["preview_json"]).exists())
            self.assertEqual(response["apply_plan"]["allowed"], 1)
            self.assertEqual(response["apply_plan"]["blocked"], 1)
            self.assertFalse((hub / "fresh").exists())

    def test_dashboard_parser_accepts_ops_status_arguments(self):
        parser = build_parser()

        args = parser.parse_args(
            [
                "dashboard",
                "--local-root",
                "/tmp/skills",
                "--remote-snapshot",
                "/tmp/snapshot",
                "--writer-policy",
                "pull-only",
                "--allow-new",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--peer-status",
                "oc-vps=/tmp/openclaw.json",
            ]
        )

        self.assertEqual(args.command, "dashboard")
        self.assertEqual(args.writer_policy, "pull-only")
        self.assertTrue(args.allow_new)
        self.assertEqual(args.port, 0)
        self.assertEqual(parse_peer_status_files(args.peer_status)["oc-vps"], Path("/tmp/openclaw.json"))

        with self.assertRaises(ValueError):
            parse_peer_status_files(["broken"])

    def test_gateway_status_reads_remote_snapshot_without_static_export(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"
            peer_status = root / "openclaw-status.json"

            self._write_skill(source_skills / "demo", "Demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-gateway")
            index["skills"][0]["state"] = "published"
            index["skills"][0]["lifecycle"] = {
                "state": "deprecated",
                "deprecated_at": "2026-07-23T00:00:00Z",
                "deprecated_by": "mac",
                "reason": "obsolete",
            }
            (remote_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            peer_status.write_text(
                json.dumps(
                    {
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "green",
                        "writer_policy": "pull-only",
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "pull-only", "blocked": 0},
                    }
                ),
                encoding="utf-8",
            )

            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)
            status = build_gateway_status(
                cache,
                {"oc-vps": peer_status},
                {
                    "mac": {
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "green",
                        "writer_policy": "push-pull",
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "push-pull", "blocked": 0},
                    }
                },
            )

            self.assertEqual(status["mode"], "gateway")
            self.assertEqual(status["remote_snapshot"]["snapshot_id"], "snap-gateway")
            self.assertEqual(status["remote_snapshot"]["total"], index["total"])
            self.assertEqual(status["dashboard"]["central_repository"]["deprecated_skills"], 1)
            self.assertEqual(status["dashboard"]["skill_inventory"]["deprecated"], 1)
            self.assertEqual(status["dashboard"]["skill_inventory"]["published"], 0)
            self.assertEqual(status["dashboard"]["skill_inventory"]["items"][0]["central"]["state"], "deprecated")
            self.assertEqual(status["writer_policy"], "read-only")
            self.assertEqual(status["sync_plan"]["summary"], {"observed": 1})
            self.assertTrue((cache_dir / "index.json").exists())
            self.assertTrue((cache_dir / index["skills"][0]["archive"]).exists())
            devices = {device["id"]: device for device in status["dashboard"]["devices"]}
            self.assertEqual(devices["gateway"]["policy"], "read-only")
            self.assertEqual(devices["mac"]["health"], "green")
            self.assertEqual(devices["oc-vps"]["health"], "green")
            self.assertEqual(devices["gateway"]["snapshot_id"], "snap-gateway")
            self.assertEqual(devices["mac"]["freshness"]["state"], "fresh")
            self.assertEqual(devices["oc-vps"]["freshness"]["state"], "fresh")
            self.assertIsNotNone(devices["gateway"]["last_seen_at"])
            tools = {tool["id"]: tool for tool in status["dashboard"]["tools"]}
            self.assertEqual(tools["cc-switch"]["state"], "observer")
            self.assertIsNone(tools["cc-switch"]["installed"])
            self.assertEqual(tools["cc-switch"]["role"], "远端投影")
            self.assertNotEqual(tools["cc-switch"]["state"], "not_found")
            self.assertIn("不扫描 NAS", tools["cc-switch"]["note"])
            device_tools = {group["device_id"]: group for group in status["dashboard"]["device_tools"]}
            self.assertIn("mac", device_tools)
            self.assertIn("oc-vps", device_tools)
            self.assertNotIn("win", devices)
            self.assertEqual(status["dashboard"]["planned_devices"][0]["id"], "win")
            self.assertFalse(device_tools["mac"]["reported"])
            self.assertEqual(device_tools["mac"]["tools"][0]["state"], "unknown")
            self.assertEqual(device_tools["oc-vps"]["tools"][0]["state"], "unknown")

    def test_gateway_status_exposes_mac_legacy_skillshub_report(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"

            self._write_skill(source_skills / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-legacy-report")
            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)
            status = build_gateway_status(
                cache,
                remote_peer_status={
                    "mac": {
                        "peer_status_version": 1,
                        "published_at": "2026-08-23T00:02:00+00:00",
                        "health": "green",
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "push-pull", "blocked": 0},
                        "legacy_skillshub": {
                            "legacy_skillshub_report_version": 1,
                            "available": True,
                            "measured_at": "2026-08-23T00:01:00+00:00",
                            "snapshot_id": "snap-legacy-report",
                            "summary": {"legacy_skills": 77, "linked_skills": 64, "linked_entries": 130, "central_missing": 58, "central_changed": 6},
                            "items": [{"skill_id": "demo", "name": "Demo", "central_state": "missing", "tools": ["codex"], "link_count": 1}],
                        },
                    }
                },
            )

            report = status["dashboard"]["legacy_skillshub"]
            self.assertTrue(report["available"])
            self.assertEqual(report["source"], "Mac Agent")
            self.assertEqual(report["summary"]["linked_entries"], 130)
            self.assertEqual(report["items"][0]["skill_id"], "demo")

    def test_remote_snapshot_cache_force_refresh_bypasses_interval(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"

            self._write_skill(source_skills / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-1")
            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)

            first_dir = cache.snapshot_dir()
            self.assertEqual(json.loads((first_dir / "index.json").read_text(encoding="utf-8"))["snapshot_id"], "snap-1")

            self._write_skill(source_skills / "new-demo", "New Demo", "New demo skill")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-2")

            cached_dir = cache.snapshot_dir()
            self.assertEqual(json.loads((cached_dir / "index.json").read_text(encoding="utf-8"))["snapshot_id"], "snap-1")

            refreshed_dir = cache.force_refresh()
            self.assertEqual(json.loads((refreshed_dir / "index.json").read_text(encoding="utf-8"))["snapshot_id"], "snap-2")

    def test_gateway_status_groups_reported_device_tools(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"

            self._write_skill(source_skills / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-gateway-tools")

            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)
            status = build_gateway_status(
                cache,
                remote_peer_status={
                    "mac": {
                        "peer_status_version": 1,
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "green",
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "push-pull", "blocked": 0},
                        "tools": [
                            {
                                "id": "codex",
                                "name": "Codex",
                                "roots": ["/tmp/codex"],
                                "path": "/tmp/codex",
                                "role": "Codex 可发现目录",
                                "installed": True,
                                "state": "detected",
                                "skills": 3,
                                "skill_items": [
                                    {
                                        "skill_id": "demo",
                                        "name": "Demo",
                                        "scope": "global",
                                        "content_hash": "hash-demo",
                                        "risk_level": "ok",
                                    }
                                ],
                                "risk": {"ok": 3, "warning": 0, "error": 0},
                                "measured_at": "2026-06-28T00:00:00Z",
                                "note": "已检测到目录",
                            }
                        ],
                    }
                },
            )

            device_tools = {group["device_id"]: group for group in status["dashboard"]["device_tools"]}

            self.assertTrue(device_tools["mac"]["reported"])
            self.assertEqual(device_tools["mac"]["peer_status_version"], 1)
            self.assertEqual(device_tools["mac"]["tools"][0]["id"], "codex")
            self.assertEqual(device_tools["mac"]["tools"][0]["state"], "detected")
            self.assertFalse(device_tools["oc-vps"]["reported"])
            inventory = status["dashboard"]["skill_inventory"]
            self.assertEqual(inventory["total"], 1)
            self.assertEqual(inventory["published"], 1)
            self.assertEqual(inventory["items"][0]["skill_id"], "demo")
            self.assertIn("codex", inventory["items"][0]["installed_tools"])

    def test_gateway_status_keeps_duplicate_tools_separate_by_device(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"

            self._write_skill(source_skills / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-device-tools")

            peer_tools = [
                {
                    "id": "codex",
                    "name": "Codex",
                    "state": "detected",
                    "skills": 1,
                    "skill_items": [{"skill_id": "demo", "name": "Demo", "scope": "global"}],
                }
            ]
            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)
            status = build_gateway_status(
                cache,
                remote_peer_status={
                    "mac": {
                        "peer_status_version": 1,
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "green",
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "push-pull", "blocked": 0},
                        "tools": peer_tools,
                    },
                    "win": {
                        "peer_status_version": 1,
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "green",
                        "device": {"id": "win", "name": "Windows"},
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "push-pull", "blocked": 0},
                        "tools": peer_tools,
                    },
                },
            )

            device_tools = {group["device_id"]: group for group in status["dashboard"]["device_tools"]}
            self.assertIn("mac", device_tools)
            self.assertIn("win", device_tools)
            self.assertEqual(device_tools["mac"]["tools"][0]["id"], "codex")
            self.assertEqual(device_tools["win"]["tools"][0]["id"], "codex")
            self.assertNotIn("win", {device["id"] for device in status["dashboard"]["planned_devices"]})

            item = status["dashboard"]["skill_inventory"]["items"][0]
            self.assertEqual(item["installed_tools"], ["codex"])
            self.assertEqual(item["installed_devices"], ["mac", "win"])
            self.assertEqual(item["device_tool_count"], 2)
            self.assertEqual(
                {entry["key"] for entry in item["installed_device_tools"]},
                {"mac/codex", "win/codex"},
            )

            overview = build_dashboard_overview(status)
            summary = overview["dashboard"]["skill_inventory"]["summary"]
            self.assertEqual(summary["installed_by_tool"]["codex"], 1)
            self.assertEqual(summary["installed_by_device"]["mac"], 1)
            self.assertEqual(summary["installed_by_device"]["win"], 1)
            self.assertEqual(summary["installed_by_device_tool"]["mac"]["codex"], 1)
            self.assertEqual(summary["installed_by_device_tool"]["win"]["codex"], 1)

    def test_dashboard_summary_and_overview_strip_redundant_tool_skill_items(self):
        heavy_skill_items = [
            {
                "skill_id": f"demo-{idx}",
                "name": f"Demo {idx}",
                "description": "x" * 400,
                "scope": "global",
            }
            for idx in range(10)
        ]
        raw_status = {
            "ok": True,
            "health": "green",
            "service_health": "green",
            "remote_snapshot": {"ok": True, "snapshot_id": "snap-1", "total": 10},
            "dashboard": {
                "health": "green",
                "blocked": 0,
                "tools": [
                    {
                        "id": "codex",
                        "name": "Codex",
                        "state": "detected",
                        "skills": 10,
                        "skill_items": heavy_skill_items,
                    }
                ],
                "device_tools": [
                    {
                        "device_id": "mac",
                        "device_name": "Mac",
                        "reported": True,
                        "tools": [
                            {
                                "id": "codex",
                                "name": "Codex",
                                "state": "detected",
                                "skills": 10,
                                "skill_items": heavy_skill_items,
                            }
                        ],
                    }
                ],
                "local_workspace": {
                    "scope": "local",
                    "device_id": "mac",
                    "tools": [
                        {
                            "id": "codex",
                            "name": "Codex",
                            "state": "detected",
                            "skills": 10,
                            "skill_items": heavy_skill_items,
                        }
                    ],
                },
                "skill_inventory": {
                    "total": 1,
                    "published": 1,
                    "items": [{"skill_id": "demo-0", "central": {"state": "published"}, "installations": []}],
                },
            },
        }

        summary = build_dashboard_summary(raw_status)
        self.assertNotIn("skill_items", summary["dashboard"]["tools"][0])
        self.assertNotIn("skill_items", summary["dashboard"]["device_tools"][0]["tools"][0])
        self.assertNotIn("skill_items", summary["dashboard"]["local_workspace"]["tools"][0])
        self.assertEqual(summary["dashboard"]["tools"][0]["skills"], 10)
        self.assertEqual(summary["dashboard"]["skill_inventory"]["items"][0]["skill_id"], "demo-0")
        # Original full status object must remain untouched for /api/status callers.
        self.assertEqual(len(raw_status["dashboard"]["tools"][0]["skill_items"]), 10)

        overview = build_dashboard_overview(raw_status)
        self.assertNotIn("skill_items", overview["dashboard"]["tools"][0])
        self.assertNotIn("skill_items", overview["dashboard"]["device_tools"][0]["tools"][0])

    def test_dashboard_http_gzip_negotiation(self):
        import gzip
        import threading
        from http.server import ThreadingHTTPServer
        from urllib.request import Request, urlopen
        from skill_sync_sidecar.dashboard import _handler_factory

        big_items = [
            {"skill_id": f"skill-{idx}", "description": "repeated payload text " * 20, "installations": []}
            for idx in range(30)
        ]
        handler = _handler_factory(
            lambda: {
                "ok": True,
                "health": "green",
                "dashboard": {
                    "health": "green",
                    "tools": [],
                    "device_tools": [],
                    "local_workspace": {},
                    "skill_inventory": {"total": len(big_items), "items": big_items},
                },
            }
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"

            # 1. /api/summary with Accept-Encoding: gzip returns valid gzip and shrinks payload
            req_gz = Request(base + "/api/summary", headers={"Accept-Encoding": "gzip, deflate"})
            with urlopen(req_gz, timeout=5) as resp:
                self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
                self.assertIn("Accept-Encoding", resp.headers.get("Vary", ""))
                gz_bytes = resp.read()
            decoded = json.loads(gzip.decompress(gz_bytes).decode("utf-8"))
            self.assertEqual(decoded["dashboard"]["skill_inventory"]["total"], 30)

            # 2. /api/summary with Accept-Encoding: identity or gzip;q=0 returns uncompressed JSON
            req_plain = Request(base + "/api/summary", headers={"Accept-Encoding": "gzip;q=0, identity"})
            with urlopen(req_plain, timeout=5) as resp:
                self.assertIsNone(resp.headers.get("Content-Encoding"))
                self.assertIn("Accept-Encoding", resp.headers.get("Vary", ""))
                plain_bytes = resp.read()
            self.assertLess(len(gz_bytes), len(plain_bytes))
            self.assertEqual(json.loads(plain_bytes.decode("utf-8"))["dashboard"]["skill_inventory"]["total"], 30)

            # 3. Root HTML page supports gzip negotiation too
            req_html = Request(base + "/", headers={"Accept-Encoding": "gzip"})
            with urlopen(req_html, timeout=5) as resp:
                self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
                html_gz = resp.read()
            self.assertIn("<!doctype html>", gzip.decompress(html_gz).decode("utf-8").lower())

            # 4. Small /healthz payload stays uncompressed
            req_health = Request(base + "/healthz", headers={"Accept-Encoding": "gzip"})
            with urlopen(req_health, timeout=5) as resp:
                self.assertIsNone(resp.headers.get("Content-Encoding"))
                health_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(health_data["ok"])
        finally:
            server.shutdown()
            server.server_close()

    def test_gateway_status_adds_nas_deepseek_harness_as_distinct_device(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"

            self._write_skill(source_skills / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-nas-dsh")
            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)
            status = build_gateway_status(
                cache,
                remote_peer_status={
                    "nas-deepseek-harness": {
                        "peer_status_version": 1,
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "mode": "peer-observer",
                        "health": "green",
                        "device": {"id": "nas-deepseek-harness", "name": "NAS / DeepSeek Harness"},
                        "sync_plan": {"writer_policy": "status-only", "blocked": 0},
                        "tools": [
                            {
                                "id": "deepseek-harness",
                                "name": "DeepSeek Harness",
                                "state": "not_found",
                                "installed": False,
                                "skills": 0,
                                "skill_items": [],
                                "risk": {"ok": 0, "warning": 0, "error": 0},
                                "plugins": {
                                    "state": "detected",
                                    "count": 3,
                                    "items": [{"name": "dshmarket", "version": "1.40.0"}],
                                    "note": "已读取插件清单",
                                },
                                "note": "已检测到 3 个插件；未检测到技能目录",
                            }
                        ],
                    }
                },
            )

            devices = {item["id"]: item for item in status["dashboard"]["devices"]}
            device_tools = {item["device_id"]: item for item in status["dashboard"]["device_tools"]}
            self.assertEqual(devices["nas-deepseek-harness"]["name"], "NAS / DeepSeek Harness")
            self.assertEqual(devices["nas-deepseek-harness"]["note"], "设备 Agent 已上报只读实测状态")
            self.assertEqual(device_tools["nas-deepseek-harness"]["tools"][0]["id"], "deepseek-harness")
            self.assertEqual(device_tools["nas-deepseek-harness"]["tools"][0]["plugins"]["count"], 3)

    def test_skill_inventory_prefers_central_scope_for_published_skill(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"

            self._write_skill(source_skills / "kg-use", "kg-use", "KG workflow")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-central-global")

            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)
            status = build_gateway_status(
                cache,
                remote_peer_status={
                    "oc-vps": {
                        "peer_status_version": 1,
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "green",
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "pull-only", "blocked": 0},
                        "tools": [
                            {
                                "id": "openclaw",
                                "name": "OpenClaw",
                                "state": "detected",
                                "skills": 1,
                                "skill_items": [
                                    {
                                        "skill_id": "kg-use",
                                        "name": "kg-use",
                                        "scope": "project",
                                        "path": "/home/admin/clawd/skills/kg-use",
                                    }
                                ],
                            }
                        ],
                    }
                },
            )

            item = status["dashboard"]["skill_inventory"]["items"][0]
            self.assertEqual(item["skill_id"], "kg-use")
            self.assertEqual(item["central"]["state"], "published")
            self.assertEqual(item["central"]["scope"], "global")
            self.assertEqual(item["scope"], "global")
            self.assertIn("openclaw", item["installed_tools"])
            self.assertEqual(item["action"], "可选择安装到本机工具。")

    def test_dashboard_summary_keeps_ui_data_without_heavy_projection(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_skills = root / "source-skills"
            remote_dir = root / "remote"
            cache_dir = root / "gateway-cache"

            self._write_skill(source_skills / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={source_skills}"]), remote_dir, "snap-summary")

            cache = RemoteSnapshotCache(FileRemote(remote_dir), "", cache_dir, refresh_interval_seconds=3600)
            status = build_gateway_status(
                cache,
                remote_peer_status={
                    "mac": {
                        "peer_status_version": 1,
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "health": "green",
                        "remote_snapshot": {"total": 1},
                        "sync_plan": {"writer_policy": "push-pull", "blocked": 0},
                        "tools": [{"id": "cc-switch", "name": "cc-switch", "state": "detected", "skills": 1}],
                    }
                },
            )
            status["dashboard"]["hub_import"] = {
                "ok": True,
                "hub_total": 30,
                "source_total": 60,
                "summary": {"already_in_hub": 80},
                "action_plan": {
                    "mode": "dry_run",
                    "safe_to_apply_automatically": False,
                    "summary": {"skip_existing": 80},
                    "review_required": 0,
                    "actions": [{"skill_id": f"skill-{i}", "action": "skip_existing"} for i in range(80)],
                },
                "items": [{"skill_id": f"hub-{i}", "status": "already_in_hub"} for i in range(80)],
            }

            summary = build_dashboard_summary(status)

            self.assertEqual(summary["remote_snapshot"]["snapshot_id"], "snap-summary")
            self.assertEqual(summary["dashboard"]["operator"]["snapshot_id"], "snap-summary")
            self.assertIn("tools", summary["dashboard"])
            self.assertIn("device_tools", summary["dashboard"])
            self.assertIn("skill_inventory", summary["dashboard"])
            self.assertIn("planned_devices", summary["dashboard"])
            self.assertEqual(summary["dashboard"]["planned_devices"][0]["id"], "win")
            self.assertEqual(summary["dashboard"]["skill_inventory"]["items"][0]["skill_id"], "demo")
            self.assertNotIn("tool_projection", summary["dashboard"])
            self.assertNotIn("items", summary["sync_plan"])
            self.assertNotIn("actions", summary["dashboard"]["hub_import"]["action_plan"])
            self.assertLess(len(summary["dashboard"]["hub_import"]["items"]), 80)
            self.assertEqual(summary["dashboard"]["hub_import"]["items"][0]["skill_id"], "hub-0")

    def test_dashboard_overview_omits_heavy_skill_lists(self):
        summary = {
            "ok": True,
            "health": "yellow",
            "service_health": "green",
            "mode": "gateway",
            "writer_policy": "read-only",
            "remote_snapshot": {"snapshot_id": "snap-1", "created_at": "2026-07-23T00:00:00Z", "total": 2},
            "daemon_state": {"status": "gateway", "daemon_status": "running", "target": "webdav-observer"},
            "sync_plan": {"summary": {"observed": 2}, "allowed": 0, "blocked": 0, "safe_to_apply": False, "has_conflicts": False},
            "dashboard": {
                "health": "yellow",
                "blocked": 1,
                "operator": {"headline": "存在需要确认的同步项"},
                "blocked_items": [{"skill_id": "demo", "category": "writer_policy"}],
                "devices": [{"id": "mac", "health": "green"}],
                "planned_devices": [{"id": "win", "health": "not_configured"}],
                "tools": [{"id": "codex", "skills": 2}],
                "device_tools": [
                    {
                        "device_id": "mac",
                        "device_name": "Mac 本机",
                        "health": "green",
                        "reported": True,
                        "tools": [
                            {
                                "id": "codex",
                                "name": "Codex",
                                "state": "detected",
                                "skills": 2,
                                "skill_items": [{"skill_id": "demo"}, {"skill_id": "heavy"}],
                            }
                        ],
                    }
                ],
                "skill_inventory": {
                    "total": 2,
                    "published": 1,
                    "unpublished": 1,
                    "project": 0,
                    "deprecated": 0,
                    "pending": 1,
                    "items": [
                        {
                            "skill_id": "demo",
                            "sync_state": "source_changed",
                            "pending": 1,
                            "central": {"state": "published"},
                            "installations": [
                                {"path": "/tmp/demo", "tool_id": "codex", "device_id": "mac"},
                                {"path": "/tmp/demo-copy", "tool_id": "codex", "device_id": "mac"},
                            ],
                        },
                        {
                            "skill_id": "heavy",
                            "sync_state": "ok",
                            "pending": 0,
                            "scope": "global",
                            "central": {"state": "unpublished"},
                            "installations": [
                                {"path": "/tmp/heavy", "tool_id": "cursor", "device_id": "mac"},
                                {"path": "/tmp/heavy-oc", "tool_id": "claude-code", "device_id": "oc-vps"},
                            ],
                        },
                    ],
                },
            },
            "summary_cache": {"state": "fresh"},
        }

        overview = build_dashboard_overview(summary)

        self.assertEqual(overview["health"], "yellow")
        self.assertEqual(overview["dashboard"]["skill_inventory"]["total"], 2)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["pending"], 1)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["installed"], 2)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["publishable"], 1)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["pending_ordinary"], 1)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["pending_blocking"], 0)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["installed_by_tool"]["codex"], 1)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["installed_by_tool"]["cursor"], 1)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["installed_by_tool"]["claude-code"], 1)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["installed_by_device"]["mac"], 2)
        self.assertEqual(overview["dashboard"]["skill_inventory"]["summary"]["installed_by_device"]["oc-vps"], 1)
        self.assertNotIn("items", overview["dashboard"]["skill_inventory"])
        self.assertNotIn("skill_items", overview["dashboard"]["device_tools"][0]["tools"][0])
        self.assertEqual(overview["dashboard"]["device_tools"][0]["tools"][0]["skills"], 2)
        self.assertEqual(overview["summary_cache"]["state"], "fresh")

    def test_dashboard_summary_cache_returns_503_without_seed_when_provider_times_out(self):
        def slow_provider():
            time.sleep(0.2)
            return {"ok": True, "health": "green", "dashboard": {"health": "green"}}

        cache = DashboardSummaryCache(slow_provider, timeout_seconds=0.01, stale_after_seconds=0)

        status_code, payload = cache.get_summary()

        self.assertEqual(status_code, 503)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["health"], "red")
        self.assertEqual(payload["summary_cache"]["state"], "miss")
        self.assertIn("timed out", payload["summary_cache"]["last_error"])

    def test_dashboard_summary_cache_serves_stale_payload_when_refresh_times_out(self):
        mode = {"slow": False}

        def provider():
            if mode["slow"]:
                time.sleep(0.2)
            return {
                "ok": True,
                "health": "green",
                "remote_snapshot": {"snapshot_id": "snap-cache", "total": 1},
                "daemon_state": {},
                "sync_plan": {},
                "dashboard": {"health": "green", "blocked": 0, "operator": {"snapshot_id": "snap-cache"}},
            }

        cache = DashboardSummaryCache(provider, timeout_seconds=0.01, stale_after_seconds=0)
        first_status, first_payload = cache.get_summary()
        mode["slow"] = True

        second_status, second_payload = cache.get_summary()

        self.assertEqual(first_status, 200)
        self.assertEqual(first_payload["summary_cache"]["state"], "fresh")
        self.assertEqual(second_status, 200)
        self.assertEqual(second_payload["summary_cache"]["state"], "stale")
        self.assertEqual(second_payload["remote_snapshot"]["snapshot_id"], "snap-cache")
        self.assertTrue(second_payload["summary_cache"]["refresh_in_flight"])

    def test_dashboard_summary_cache_force_refreshes_payload(self):
        calls = {"count": 0}

        def provider():
            calls["count"] += 1
            return {
                "ok": True,
                "health": "green",
                "remote_snapshot": {"snapshot_id": f"snap-{calls['count']}", "total": 1},
                "daemon_state": {},
                "sync_plan": {},
                "dashboard": {"health": "green", "blocked": 0, "operator": {"snapshot_id": f"snap-{calls['count']}"}},
            }

        cache = DashboardSummaryCache(provider, timeout_seconds=0.01, stale_after_seconds=120)
        first_status, first_payload = cache.get_summary()
        second_status, second_payload = cache.get_summary()
        forced_status, forced_payload = cache.get_summary(force=True)

        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 200)
        self.assertEqual(forced_status, 200)
        self.assertEqual(first_payload["remote_snapshot"]["snapshot_id"], "snap-1")
        self.assertEqual(second_payload["remote_snapshot"]["snapshot_id"], "snap-1")
        self.assertEqual(forced_payload["remote_snapshot"]["snapshot_id"], "snap-2")
        self.assertEqual(forced_payload["summary_cache"]["state"], "fresh")

    def test_gateway_parser_accepts_remote_arguments(self):
        parser = build_parser()

        args = parser.parse_args(
            [
                "gateway",
                "--remote",
                "file:///tmp/snapshot",
                "--prefix",
                "current",
                "--cache-dir",
                "/tmp/cache",
                "--refresh-interval-seconds",
                "5",
                "--host",
                "0.0.0.0",
                "--port",
                "8766",
                "--peer-status",
                "oc-vps=/tmp/openclaw.json",
                "--remote-peer-status",
                "mac=skill-sync-sidecar-peer-status/mac.json",
            ]
        )

        self.assertEqual(args.command, "gateway")
        self.assertEqual(args.remote, "file:///tmp/snapshot")
        self.assertEqual(args.prefix, "current")
        self.assertEqual(args.cache_dir, "/tmp/cache")
        self.assertEqual(args.refresh_interval_seconds, 5)
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 8766)
        self.assertEqual(parse_peer_status_files(args.peer_status)["oc-vps"], Path("/tmp/openclaw.json"))
        self.assertEqual(parse_remote_peer_status_paths(args.remote_peer_status)["mac"], "skill-sync-sidecar-peer-status/mac.json")

        with self.assertRaises(ValueError):
            parse_remote_peer_status_paths(["broken"])

    def test_operator_executor_parser_accepts_local_executor_arguments(self):
        parser = build_parser()

        args = parser.parse_args(
            [
                "operator-executor",
                "--repo-root",
                "/tmp/skill-sync-sidecar",
                "--host",
                "127.0.0.1",
                "--port",
                "18765",
                "--allow-publish",
                "--allow-local-writes",
            ]
        )

        self.assertEqual(args.command, "operator-executor")
        self.assertEqual(args.repo_root, "/tmp/skill-sync-sidecar")
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 18765)
        self.assertTrue(args.allow_publish)
        self.assertTrue(args.allow_local_writes)

    def test_operator_executor_infers_local_publish_root_from_source_path(self):
        self.assertEqual(
            local_publish_root_for_source(Path("/tmp/codex/demo"), "demo"),
            Path("/tmp/codex"),
        )
        self.assertEqual(
            local_publish_root_for_source(Path("/tmp/codex/demo/SKILL.md"), "demo"),
            Path("/tmp/codex"),
        )
        self.assertEqual(
            local_publish_root_for_source(Path("/tmp/codex"), "demo"),
            Path("/tmp"),
        )

    def test_local_skill_publish_parser_accepts_selective_publish_arguments(self):
        parser = build_parser()
        help_text = parser.format_help()
        self.assertIn("local-skill-publish", help_text)
        self.assertIn("Save one installed local skill", help_text)
        self.assertIn("Save explicitly approved blocked local push items", help_text)

        args = parser.parse_args(
            [
                "local-skill-publish",
                "--path",
                "/tmp/read-wechat-article",
                "--local-root",
                "/tmp/local",
                "--remote-snapshot",
                "/tmp/cache",
                "--last-applied-record",
                "/tmp/base.json",
                "--base-record-out",
                "/tmp/base-next.json",
                "--remote",
                "file:///tmp/remote",
                "--prefix",
                "skill-sync-sidecar-dev/current-mac",
                "--dry-run",
            ]
        )

        self.assertEqual(args.command, "local-skill-publish")
        self.assertEqual(args.path, "/tmp/read-wechat-article")
        self.assertEqual(args.local_root, "/tmp/local")
        self.assertEqual(args.remote_snapshot, "/tmp/cache")
        self.assertEqual(args.last_applied_record, "/tmp/base.json")
        self.assertEqual(args.base_record_out, "/tmp/base-next.json")
        self.assertEqual(args.remote, "file:///tmp/remote")
        self.assertEqual(args.prefix, "skill-sync-sidecar-dev/current-mac")
        self.assertTrue(args.dry_run)

    def test_operator_executor_runs_dry_run_and_blocks_publish_by_default(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            scripts = repo / "scripts"
            scripts.mkdir()
            helper = scripts / "openclaw-approved-push-batch.sh"
            helper.write_text(
                "#!/usr/bin/env bash\n"
                "echo openclaw_approved_push_batch_mode=${1#--}\n"
                "printf '{\"safe_to_push\":true,\"approved\":2,\"approved_skill_ids\":[\"%s\",\"%s\"]}\\n' \"$2\" \"$3\"\n",
                encoding="utf-8",
            )
            os.chmod(helper, 0o755)

            result = run_openclaw_approved_push_batch(repo, ["finance-auto-bookkeeping", "wechat-publisher"])

            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "dry_run")
            self.assertTrue(result["safe_to_push"])
            self.assertEqual(result["approved"], 2)
            self.assertEqual(result["approved_skill_ids"], ["finance-auto-bookkeeping", "wechat-publisher"])
            self.assertIn("--dry-run", result["command"])

            with self.assertRaises(OperatorExecutorError):
                run_openclaw_approved_push_batch(repo, ["finance-auto-bookkeeping"], yes=True)

    def test_operator_executor_pins_reviewed_hashes_and_reports_changed_skips(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            scripts = repo / "scripts"
            scripts.mkdir()
            helper = scripts / "openclaw-approved-push-batch.sh"
            helper.write_text(
                "#!/usr/bin/env bash\n"
                "echo \"args=$*\"\n"
                "printf '{\"approved\":1,\"approved_skill_ids\":[\"finance-auto-bookkeeping\"],"
                "\"changed_skipped_skill_ids\":[\"kg-use\"],\"stale_skipped_skill_ids\":[]}\\n'\n",
                encoding="utf-8",
            )
            os.chmod(helper, 0o755)

            result = run_openclaw_approved_push_batch(
                repo,
                ["finance-auto-bookkeeping", "kg-use"],
                yes=True,
                allow_publish=True,
                expected_local_hashes={"finance-auto-bookkeeping": "sha256:aaa", "kg-use": "sha256:old"},
            )

            self.assertTrue(result["ok"])
            self.assertIn("--expect finance-auto-bookkeeping=sha256:aaa", result["command"])
            self.assertIn("--expect kg-use=sha256:old", result["command"])
            self.assertEqual(result["approved_skill_ids"], ["finance-auto-bookkeeping"])
            self.assertEqual(result["changed_skipped_skill_ids"], ["kg-use"])
            self.assertEqual(result["stale_skipped_skill_ids"], [])

            with self.assertRaises(OperatorExecutorError):
                run_openclaw_approved_push_batch(repo, ["kg-use"], expected_local_hashes={"other-skill": "sha256:x"})
            with self.assertRaises(OperatorExecutorError):
                run_openclaw_approved_push_batch(repo, ["kg-use"], expected_local_hashes={"kg-use": "bad hash; rm -rf"})
            with self.assertRaises(OperatorExecutorError):
                run_openclaw_approved_push_batch(repo, ["kg-use"], expected_local_hashes=["kg-use"])

    def test_operator_executor_publish_refreshes_openclaw_peer_status(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            scripts = repo / "scripts"
            scripts.mkdir()
            helper = scripts / "openclaw-approved-push-batch.sh"
            helper.write_text(
                "#!/usr/bin/env bash\n"
                "printf '{\"safe_to_push\":false,\"approved\":1,\"approved_skill_ids\":[\"%s\"]}\\n' \"$2\"\n",
                encoding="utf-8",
            )
            refresh = scripts / "publish-openclaw-peer-status.sh"
            refresh.write_text(
                "#!/usr/bin/env bash\n"
                "echo peer_status_published=true\n",
                encoding="utf-8",
            )
            os.chmod(helper, 0o755)
            os.chmod(refresh, 0o755)

            result = run_openclaw_approved_push_batch(
                repo,
                ["finance-auto-bookkeeping"],
                yes=True,
                allow_publish=True,
                refresh_peer_status=True,
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "publish")
            self.assertEqual(result["approved"], 1)
            self.assertTrue(result["peer_status_refresh"]["ok"])
            self.assertEqual(result["peer_status_refresh"]["mode"], "refresh_openclaw_peer_status")
            self.assertIn("peer_status_published=true", result["peer_status_refresh"]["stdout_tail"])

    def test_operator_executor_preserves_approved_push_reason(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            scripts = repo / "scripts"
            scripts.mkdir()
            helper = scripts / "openclaw-approved-push-batch.sh"
            helper.write_text(
                "#!/usr/bin/env bash\n"
                "printf '{\"safe_to_push\":false,\"approved\":0,\"reason\":\"none of the requested skills are currently blocked publish candidates\"}\\n'\n",
                encoding="utf-8",
            )
            os.chmod(helper, 0o755)

            result = run_openclaw_approved_push_batch(repo, ["finance-auto-bookkeeping"], yes=False)

            self.assertTrue(result["ok"])
            self.assertEqual(result["approved"], 0)
            self.assertFalse(result["safe_to_push"])
            self.assertEqual(
                result["result_reason"],
                "none of the requested skills are currently blocked publish candidates",
            )
            self.assertEqual(
                result["result"]["reason"] if isinstance(result.get("result"), dict) else None,
                "none of the requested skills are currently blocked publish candidates",
            )

    def test_operator_executor_allows_explicit_conflict_local_wins_preview(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            scripts = repo / "scripts"
            scripts.mkdir()
            helper = scripts / "openclaw-approved-push-batch.sh"
            helper.write_text(
                "#!/usr/bin/env bash\n"
                "printf '{\"safe_to_push\":true,\"approved\":1,\"approved_skill_ids\":[\"%s\"],\"allow_conflict_local_wins\":true}\\n' \"${@: -1}\"\n",
                encoding="utf-8",
            )
            os.chmod(helper, 0o755)

            result = run_openclaw_approved_push_batch(
                repo,
                ["finance-auto-bookkeeping"],
                allow_conflict_local_wins=True,
            )

            self.assertTrue(result["ok"])
            self.assertTrue(result["allow_conflict_local_wins"])
            self.assertIn("--allow-conflict-local-wins", result["command"])
            self.assertEqual(result["approved_skill_ids"], ["finance-auto-bookkeeping"])

    def test_operator_executor_runs_openclaw_conflict_package(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            scripts = repo / "scripts"
            scripts.mkdir()
            package_dir = repo / "conflict"
            (package_dir / "local" / "scripts").mkdir(parents=True)
            (package_dir / "remote").mkdir(parents=True)
            (package_dir / "local" / "SKILL.md").write_text(
                "---\nname: Finance Local\ndescription: OpenClaw edited version\n---\n# Finance Local\n",
                encoding="utf-8",
            )
            (package_dir / "local" / "scripts" / "run.py").write_text("print('local')\n", encoding="utf-8")
            (package_dir / "remote" / "SKILL.md").write_text(
                "---\nname: Finance Central\ndescription: Central repository version\n---\n# Finance Central\n",
                encoding="utf-8",
            )
            helper = scripts / "openclaw-conflict-package.sh"
            helper.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '{{\"ok\":true,\"total_conflicts\":1,\"packages\":[{{\"skill_id\":\"%s\",\"path\":\"{package_dir}\"}}]}}\\n' \"$1\"\n",
                encoding="utf-8",
            )
            os.chmod(helper, 0o755)

            result = run_openclaw_conflict_package(repo, ["finance-auto-bookkeeping"])

            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "conflict_package")
            self.assertEqual(result["total_conflicts"], 1)
            self.assertEqual(result["packages"][0]["skill_id"], "finance-auto-bookkeeping")
            review = result["packages"][0]["review"]
            self.assertEqual(review["local"]["title"], "Finance Local")
            self.assertEqual(review["local"]["description"], "OpenClaw edited version")
            self.assertEqual(review["local"]["file_count"], 2)
            self.assertEqual(review["remote"]["title"], "Finance Central")
            self.assertEqual(review["remote"]["description"], "Central repository version")
            self.assertEqual(review["base"]["state"], "absent")
            self.assertIn("先比较 OpenClaw 版和共享库版", review["decision_hint"])
            self.assertIn("openclaw-conflict-package.sh finance-auto-bookkeeping", result["command"])

    def test_publish_peer_status_writes_remote_json(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            legacy_root = root / ".skillshub"
            snapshot_dir = root / "snapshot"
            remote_dir = root / "remote"
            base_record = root / "base-record.json"
            state_file = root / "state.json"
            legacy_report = root / "legacy-skillshub-report.json"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            self._write_skill(legacy_root / "legacy-demo", "Legacy demo", "Legacy skill")
            index = write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-publish")
            self._write_base_record(base_record, index)
            state_file.write_text(
                json.dumps(
                    {
                        "status": "complete",
                        "daemon_status": "running",
                        "updated_at": "2026-06-28T00:00:00Z",
                        "cycles_run": 1,
                        "target": "mixed-scope-root",
                        "writer_policy": "push-pull",
                    }
                ),
                encoding="utf-8",
            )

            parser = build_parser()
            args = parser.parse_args(
                [
                    "publish-peer-status",
                    "--remote",
                    f"file://{remote_dir}",
                    "--peer-id",
                    "mac",
                    "--status-path",
                    "skill-sync-sidecar-peer-status/mac.json",
                    "--local-root",
                    str(local_root),
                    "--remote-snapshot",
                    str(snapshot_dir),
                    "--base-record",
                    str(base_record),
                    "--state-file",
                    str(state_file),
                    "--legacy-skillshub-root",
                    str(legacy_root),
                    "--legacy-skillshub-report-file",
                    str(legacy_report),
                    "--allow-new",
                ]
            )

            self.assertEqual(args.func(args), 0)
            payload = json.loads((remote_dir / "skill-sync-sidecar-peer-status" / "mac.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["record_type"], "skill-sync-peer-status")
            self.assertEqual(payload["peer_status_version"], 1)
            self.assertEqual(payload["peer_id"], "mac")
            self.assertEqual(payload["device"]["id"], "mac")
            self.assertTrue(payload["capabilities"]["tool_status"])
            self.assertIsInstance(payload["tools"], list)
            self.assertTrue(any(tool["id"] == "cc-switch" for tool in payload["tools"]))
            self.assertEqual(payload["remote_snapshot"]["snapshot_id"], "snap-publish")
            self.assertTrue(payload["legacy_skillshub"]["available"])
            self.assertEqual(payload["legacy_skillshub"]["summary"]["legacy_skills"], 1)
            self.assertTrue(legacy_report.exists())
            self.assertEqual(json.loads(legacy_report.read_text(encoding="utf-8"))["snapshot_id"], "snap-publish")

    def test_publish_peer_status_uses_configured_device_identity_by_default(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "snapshot"
            remote_dir = root / "remote"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-win")

            parser = build_parser()
            with patch.dict(os.environ, {"SKILL_SYNC_DEVICE_ID": "win", "SKILL_SYNC_DEVICE_NAME": "Windows 笔记本"}):
                args = parser.parse_args(
                    [
                        "publish-peer-status",
                        "--remote",
                        f"file://{remote_dir}",
                        "--status-path",
                        "skill-sync-sidecar-peer-status/win.json",
                        "--local-root",
                        str(local_root),
                        "--remote-snapshot",
                        str(snapshot_dir),
                    ]
                )
                self.assertEqual(args.func(args), 0)

            payload = json.loads((remote_dir / "skill-sync-sidecar-peer-status" / "win.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["peer_id"], "win")
            self.assertEqual(payload["device"]["id"], "win")
            self.assertEqual(payload["device"]["name"], "Windows 笔记本")

    def test_publish_peer_status_explicit_peer_id_overrides_local_identity(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_root = root / "skills"
            snapshot_dir = root / "snapshot"
            remote_dir = root / "remote"

            self._write_skill(local_root / "demo", "Demo", "Demo skill")
            write_snapshot(scan_roots([f"cc-switch={local_root}"]), snapshot_dir, "snap-openclaw")

            parser = build_parser()
            with patch.dict(os.environ, {"SKILL_SYNC_DEVICE_ID": "mac", "SKILL_SYNC_DEVICE_NAME": "Mac 本机"}):
                args = parser.parse_args(
                    [
                        "publish-peer-status",
                        "--remote",
                        f"file://{remote_dir}",
                        "--peer-id",
                        "oc-vps",
                        "--status-path",
                        "skill-sync-sidecar-peer-status/oc-vps.json",
                        "--local-root",
                        str(local_root),
                        "--remote-snapshot",
                        str(snapshot_dir),
                    ]
                )
                self.assertEqual(args.func(args), 0)

            payload = json.loads((remote_dir / "skill-sync-sidecar-peer-status" / "oc-vps.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["peer_id"], "oc-vps")
            self.assertEqual(payload["device"]["id"], "oc-vps")
            self.assertEqual(payload["device"]["name"], "oc-vps / OpenClaw")

    def test_mac_tool_install_from_central_uses_home_scoped_paths(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_source = root / "remote-source"
            remote_snapshot = root / "public-sync" / "skill-sync-sidecar-dev" / "current-mac"
            codex_root = root / ".codex" / "skills"
            # 根从被测的那张表取，不在用例里再抄一份——抄的那份会和实现漂开
            cursor_root = root.joinpath(*MAC_TOOL_INSTALL_TARGETS["cursor"][1])
            self._write_skill(remote_source / "demo", "demo", "Demo skill")
            (remote_source / "demo" / "manifest.json").write_text(
                '{"protocol_version":0,"scope":"global","targets":["codex","cursor"]}',
                encoding="utf-8",
            )
            write_snapshot(scan_roots([f"cc-switch={remote_source}"]), remote_snapshot, "remote-snapshot")

            with patch("skill_sync_sidecar.operator_executor.Path.home", return_value=root):
                preview = run_mac_codex_install_from_central(["demo"], yes=False)

                self.assertTrue(preview["ok"])
                self.assertTrue(preview["safe_to_restore"])
                self.assertEqual(preview["target"], "codex-global")
                self.assertEqual(preview["target_root"], str(codex_root.resolve()))
                self.assertEqual(preview["planned"], 1)
                self.assertEqual(preview["tool_id"], "codex")
                self.assertFalse((codex_root / "demo" / "SKILL.md").exists())

                with self.assertRaises(OperatorExecutorError):
                    run_mac_tool_install_from_central("cursor", ["demo"], yes=True, allow_local_writes=False)
                with self.assertRaises(OperatorExecutorError):
                    run_mac_tool_install_from_central("not-a-tool", ["demo"], yes=False)

                result = run_mac_tool_install_from_central("cursor", ["demo"], yes=True, allow_local_writes=True)

            self.assertTrue(result["ok"])
            self.assertEqual(result["operation"], "mac-tool-install-from-central")
            self.assertEqual(result["tool_id"], "cursor")
            self.assertEqual(result["tool_name"], "Cursor")
            self.assertEqual(result["target"], "cursor-global")
            self.assertEqual(result["restored"], 1)
            self.assertTrue((cursor_root / "demo" / "SKILL.md").exists())

    def test_mac_tool_uninstall_moves_skill_to_removed_backup(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 根从被测的那张表取，不在用例里再抄一份——抄的那份会和实现漂开
            cursor_root = root.joinpath(*MAC_TOOL_INSTALL_TARGETS["cursor"][1])
            self._write_skill(cursor_root / "demo", "demo", "Demo skill")

            with patch("skill_sync_sidecar.operator_executor.Path.home", return_value=root):
                preview = run_mac_tool_uninstall("cursor", ["demo"], yes=False)

                self.assertTrue(preview["ok"])
                self.assertTrue(preview["safe_to_uninstall"])
                self.assertEqual(preview["tool_id"], "cursor")
                self.assertEqual(preview["planned"], 1)
                self.assertTrue((cursor_root / "demo" / "SKILL.md").exists())

                with self.assertRaises(OperatorExecutorError):
                    run_mac_tool_uninstall("cursor", ["demo"], yes=True, allow_local_writes=False)

                result = run_mac_tool_uninstall("cursor", ["demo"], yes=True, allow_local_writes=True)

            self.assertTrue(result["ok"])
            self.assertEqual(result["record_type"], "skill-sync-mac-tool-uninstall")
            self.assertEqual(result["removed"], 1)
            self.assertFalse((cursor_root / "demo").exists())
            backup_path = Path(result["items"][0]["backup_path"])
            self.assertTrue((backup_path / "SKILL.md").exists())
            self.assertTrue(Path(result["record_path"]).exists())

    def test_central_deprecate_marks_index_without_removing_archive(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            snapshot_dir = root / "snapshot"
            remote_dir = root / "remote"
            self._write_skill(source / "demo", "demo", "Demo skill")
            index = write_snapshot(scan_roots([f"cc-switch={source}"]), snapshot_dir, "snap-central")
            FileRemote(remote_dir).put_bytes("index.json", (snapshot_dir / "index.json").read_bytes())
            archive_rel = index["skills"][0]["archive"]
            FileRemote(remote_dir).put_bytes(archive_rel, (snapshot_dir / archive_rel).read_bytes())

            preview = build_central_deprecate_preview(snapshot_dir, ["demo"], actor="mac", reason="obsolete")

            self.assertTrue(preview["safe_to_deprecate"])
            self.assertEqual(preview["planned"], 1)
            self.assertEqual(preview["items"][0]["action"], "mark_deprecated")

            result = execute_central_deprecate(snapshot_dir, ["demo"], FileRemote(remote_dir), actor="mac", reason="obsolete")

            self.assertTrue(result["ok"])
            self.assertFalse(result["dry_run"])
            self.assertEqual(result["uploaded_files"], 1)
            self.assertTrue((remote_dir / archive_rel).exists())
            remote_index = json.loads((remote_dir / "index.json").read_text(encoding="utf-8"))
            lifecycle = remote_index["skills"][0]["lifecycle"]
            self.assertEqual(lifecycle["state"], "deprecated")
            self.assertEqual(lifecycle["deprecated_by"], "mac")
            self.assertEqual(lifecycle["reason"], "obsolete")
            self.assertEqual(remote_index["skills"][0]["content_hash"], index["skills"][0]["content_hash"])

            reactivate_preview = build_central_reactivate_preview(
                snapshot_dir,
                ["demo"],
                actor="mac",
                reason="needed again",
            )

            self.assertTrue(reactivate_preview["safe_to_reactivate"])
            self.assertEqual(reactivate_preview["planned"], 1)
            self.assertEqual(reactivate_preview["items"][0]["action"], "mark_published")

            reactivate_result = execute_central_reactivate(
                snapshot_dir,
                ["demo"],
                FileRemote(remote_dir),
                actor="mac",
                reason="needed again",
            )

            self.assertTrue(reactivate_result["ok"])
            self.assertFalse(reactivate_result["dry_run"])
            self.assertEqual(reactivate_result["uploaded_files"], 1)
            self.assertTrue((remote_dir / archive_rel).exists())
            reactivated_index = json.loads((remote_dir / "index.json").read_text(encoding="utf-8"))
            reactivated_lifecycle = reactivated_index["skills"][0]["lifecycle"]
            self.assertEqual(reactivated_lifecycle["state"], "published")
            self.assertEqual(reactivated_lifecycle["reactivated_by"], "mac")
            self.assertEqual(reactivated_lifecycle["reactivate_reason"], "needed again")
            self.assertEqual(reactivated_index["skills"][0]["content_hash"], index["skills"][0]["content_hash"])

            noop = execute_central_reactivate(snapshot_dir, ["demo"], FileRemote(remote_dir), actor="mac")
            self.assertTrue(noop["ok"])
            self.assertEqual(noop["uploaded_files"], 0)
            self.assertEqual(noop["noop_reason"], "selected skills are already published")

    def test_publish_peer_status_can_publish_existing_peer_file(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_dir = root / "remote"
            status_file = root / "openclaw-status.json"
            status_file.write_text(
                json.dumps(
                    {
                        "health": "green",
                        "remote_snapshot": {"snapshot_id": "snap-openclaw", "total": 94},
                        "sync_plan": {"writer_policy": "pull-only", "blocked": 0},
                    }
                ),
                encoding="utf-8",
            )

            parser = build_parser()
            args = parser.parse_args(
                [
                    "publish-peer-status",
                    "--remote",
                    f"file://{remote_dir}",
                    "--peer-id",
                    "oc-vps",
                    "--status-path",
                    "skill-sync-sidecar-peer-status/oc-vps.json",
                    "--status-file",
                    str(status_file),
                ]
            )

            self.assertEqual(args.func(args), 0)
            payload = json.loads((remote_dir / "skill-sync-sidecar-peer-status" / "oc-vps.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["record_type"], "skill-sync-peer-status")
            self.assertEqual(payload["peer_id"], "oc-vps")
            self.assertEqual(payload["remote_snapshot"]["snapshot_id"], "snap-openclaw")
            self.assertNotIn("tools", payload)

    def test_publish_peer_status_status_only_reports_one_nas_tool(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_dir = root / "remote"
            harness_root = root / "dsh-home" / ".dsh" / "skills"
            plugin_manifest = root / "dsh-data" / "profiles" / "web" / "package.json"
            self._write_skill(harness_root / "nas-demo", "NAS Demo", "Harness skill")
            plugin_manifest.parent.mkdir(parents=True)
            plugin_manifest.write_text(json.dumps({"dependencies": {"dshmarket": "1.40.0"}}), encoding="utf-8")

            parser = build_parser()
            args = parser.parse_args(
                [
                    "publish-peer-status",
                    "--remote",
                    f"file://{remote_dir}",
                    "--peer-id",
                    "nas-deepseek-harness",
                    "--peer-name",
                    "NAS / DeepSeek Harness",
                    "--status-path",
                    "skill-sync-sidecar-peer-status/nas-deepseek-harness.json",
                    "--status-only",
                    "--tool-root",
                    f"deepseek-harness={harness_root}",
                    "--tool-plugin-manifest",
                    f"deepseek-harness={plugin_manifest}",
                ]
            )

            self.assertEqual(args.func(args), 0)
            payload = json.loads((remote_dir / "skill-sync-sidecar-peer-status" / "nas-deepseek-harness.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["mode"], "peer-observer")
            self.assertEqual(payload["device"]["name"], "NAS / DeepSeek Harness")
            self.assertFalse(payload["capabilities"]["sync_status"])
            self.assertEqual(payload["sync_plan"]["blocked"], 0)
            self.assertEqual([tool["id"] for tool in payload["tools"]], ["deepseek-harness"])
            self.assertEqual(payload["tools"][0]["skills"], 1)
            self.assertEqual(payload["tools"][0]["plugins"]["count"], 1)

    def _write_skill(self, skill: Path, name: str, description: str):
        skill.mkdir(parents=True, exist_ok=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n",
            encoding="utf-8",
        )

    def _write_base_record(self, record_path: Path, index: dict):
        record_path.write_text(
            json.dumps(
                {
                    "protocol_version": 0,
                    "record_type": "skill-sync-base",
                    "sync_id": "base-1",
                    "created_at": "2026-06-14T00:00:00Z",
                    "snapshot_id": index["snapshot_id"],
                    "applied": [
                        {
                            "skill_id": skill["skill_id"],
                            "content_hash": skill["content_hash"],
                        }
                        for skill in index["skills"]
                    ],
                }
            ),
            encoding="utf-8",
        )


if __name__ == "__main__":
    unittest.main()
