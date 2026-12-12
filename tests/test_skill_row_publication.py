import re
import shutil
import subprocess
import unittest

from skill_sync_sidecar.dashboard import DASHBOARD_HTML


@unittest.skipUnless(shutil.which("node"), "Node is needed to verify publication interactions")
class SkillRowPublicationTest(unittest.TestCase):
    def run_js(self, names, script):
        functions = []
        for name in names:
            start = re.search(r"    (?:async )?function " + name + r"\(", DASHBOARD_HTML).start()
            rest = DASHBOARD_HTML[start:]
            end = re.search(r"\n    (?:async )?function |\n    const |\n    \$\(", rest[1:])
            functions.append(rest[:end.start() + 1])
        result = subprocess.run([shutil.which("node"), "-e", "\n".join(functions) + script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_remote_status_and_publish_sources_respect_location_scope_and_versions(self):
        self.run_js(["skillRowPublishPlan", "skillRowPublicationStatus", "skillPublication", "macPublishSourcePath", "skillInstallationPairs", "inventoryDeviceKey"], r"""
const assert = require('node:assert/strict');
const text=v=>v==null||v===''?'-':String(v),escapeHtml=v=>String(v).replaceAll('&','&amp;').replaceAll('"','&quot;').replaceAll('<','&lt;');
const currentClientId=()=>'mac',effectiveSkillScope=item=>item.scope||'global';
let location='local';const selectValue=()=>location;
const copy=(tool,hash,path,device='mac')=>({device_id:device,tool_id:tool,content_hash:hash,path});
const item={skill_id:'example',central:{state:'unpublished'},installations:[copy('cursor','new','/local/"example') ]};
let html=skillRowPublicationStatus(item);
assert.ok(html.includes('未发布'));assert.ok(html.includes('发布到远程仓库'));assert.ok(html.includes('/local/&quot;example'));
assert.equal(skillRowPublishPlan(item).sourcePath,'/local/"example');
const changed={...item,central:{state:'published',content_hash:'old'},installations:[copy('codex','old','/unchanged'),copy('cursor','new','/changed'),copy('qoder','foreign','/foreign','nas')]};
assert.equal(skillRowPublishPlan(changed).sourcePath,'/changed');
assert.ok(skillRowPublicationStatus(changed).includes('更新到远程仓库'));
const same={...changed,installations:[copy('codex','old','/same')]};
assert.ok(skillRowPublicationStatus(same).includes('版本一致'));assert.equal(skillRowPublishPlan(same).allowed,false);
for (const state of [{}, {state:'deprecated'}]) {
 const record={...item,central:state};assert.equal(skillRowPublishPlan(record).allowed,false);assert.ok(!skillRowPublicationStatus(record).includes('<button'));
}
assert.ok(skillRowPublicationStatus({...item,central:{}}).includes('状态待确认'));
assert.equal(skillRowPublishPlan({...item,scope:'device-private'}).allowed,false);
assert.ok(skillRowPublicationStatus({...item,scope:'device-private'}).includes('设备私有不共享'));
assert.equal(skillRowPublishPlan({...item,installations:[copy('cursor','x','/foreign','nas')]}).allowed,false);
assert.equal(skillRowPublishPlan({...item,installations:[{...item.installations[0],state:'removed'}]}).allowed,false);
for (location of ['repository','other']) {
 assert.equal(skillRowPublishPlan(item).allowed,false);assert.ok(!skillRowPublicationStatus(item).includes('<button'));
}
""")

    def test_publish_precheck_cancel_confirmation_and_permission_boundaries(self):
        self.run_js(["confirmSkillWrite", "publishInventorySkill", "skillRowPublishPlan", "skillPublication", "macPublishSourcePath", "skillInstallationPairs", "inventoryDeviceKey"], r"""
const assert=require('node:assert/strict');
const text=v=>v==null||v===''?'-':String(v),escapeHtml=v=>String(v).replaceAll('<','&lt;');
const currentClientId=()=>'mac',currentClientName=()=>'Mac',currentClientHelperName=()=>'Mac helper';
const effectiveSkillScope=item=>item.scope||'global';let location='local';const selectValue=()=>location;
const item={skill_id:'example',central:{state:'unpublished'},installations:[{device_id:'mac',tool_id:'cursor',path:'/local/example',content_hash:'new'}]};
let currentSkillInventoryModel={items:[item]},executorAvailable=true,executorAllowPublish=true;
const nodes={};const $=id=>nodes[id]||(nodes[id]={value:'',disabled:false,focus(){}});
const dialog=$('skill-install-confirm-dialog');dialog.showModal=()=>{dialog.open=true};dialog.close=()=>{dialog.open=false};
const EXECUTOR_URL='http://test.invalid';let safe=true,help=0,refreshes=0;
const calls=[],feedback=[];
const setExecutorButtons=()=>{},setReviewFeedback=()=>{},setExecutorStatus=()=>{},showExecutorOutput=()=>{};
const showInventoryPublishGateHelp=()=>help++;
const formatExecutorResult=JSON.stringify,executorErrorDetail=()=> 'unsafe preview';
const rememberSkillRowFeedback=(...args)=>feedback.push(args);
const refreshLocalWorkspace=async()=>refreshes++,refresh=async()=>refreshes++;
const fetch=async(url,options)=>{calls.push([url,JSON.parse(options.body)]);return {ok:true,json:async()=>({ok:true,safe_to_push:safe})}};
const button={dataset:{skillId:'example',sourcePath:'/local/example'}};
const tick=()=>new Promise(setImmediate),event={preventDefault(){}};
(async()=>{
 let task=publishInventorySkill(button);await tick();
 assert.equal(calls.length,1);assert.ok(calls[0][0].endsWith('/publish-dry-run'));assert.equal(dialog.open,true);
 assert.equal($('skill-install-confirm-label').textContent,'输入 PUBLISH 确认发布');
 assert.equal($('skill-install-confirm-word').placeholder,'PUBLISH');assert.equal($('skill-install-confirm-submit').textContent,'确认发布');
 assert.ok($('skill-install-confirm-detail').innerHTML.includes('/local/example'));
 const input=$('skill-install-confirm-word'),form=$('skill-install-confirm-form');
 input.value='INSTALL';input.oninput();form.onsubmit(event);assert.equal(calls.length,1);assert.equal(dialog.open,true);
 $('skill-install-confirm-cancel').onclick();await task;assert.equal(calls.length,1);assert.equal(refreshes,0);
 calls.length=0;task=publishInventorySkill(button);await tick();input.value='PUBLISH';input.oninput();form.onsubmit(event);await task;
 assert.equal(calls.length,2);assert.ok(calls[1][0].endsWith('/api/local-skill/publish'));
 assert.deepEqual(calls[1][1],{path:'/local/example',confirm:'PUBLISH'});assert.equal(refreshes,2);
 calls.length=0;safe=false;await publishInventorySkill(button);assert.equal(calls.length,1);assert.equal(dialog.open,false);
 calls.length=0;safe=true;executorAllowPublish=false;await publishInventorySkill(button);assert.equal(calls.length,0);assert.equal(help,1);
 executorAllowPublish=true;executorAvailable=false;await publishInventorySkill(button);assert.equal(calls.length,0);
 executorAvailable=true;location='other';await publishInventorySkill(button);assert.equal(calls.length,0);
 location='local';item.scope='device-private';await publishInventorySkill(button);assert.equal(calls.length,0);
 item.scope='global';await publishInventorySkill({dataset:{skillId:'example',sourcePath:'/forged'}});assert.equal(calls.length,0);
})().catch(error=>{console.error(error);process.exitCode=1});
""")
