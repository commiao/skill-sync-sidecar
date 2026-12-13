import re
import shutil
import subprocess
import unittest

from skill_sync_sidecar.dashboard import DASHBOARD_HTML


@unittest.skipUnless(shutil.which("node"), "Node is needed to verify publication interactions")
class SkillRowPublicationTest(unittest.TestCase):
    def run_js(self, names, script):
        functions = []
        for name in ["installationPolicy","localPublicationPolicy","installationOwner", "skillToolOwner", "skillPlugin", *names]:
            start = re.search(r"    (?:async )?function " + name + r"\(", DASHBOARD_HTML).start()
            rest = DASHBOARD_HTML[start:]
            end = re.search(r"\n    (?:async )?function |\n    const |\n    \$\(", rest[1:])
            functions.append(rest[:end.start() + 1])
        result = subprocess.run([shutil.which("node"), "-e", "\n".join(functions) + script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_remote_status_and_publish_sources_respect_location_scope_and_versions(self):
        self.run_js(["bulkPublishCandidates", "skillRowPublishPlan", "skillRowPublicationStatus", "skillPublication", "macPublishSourcePath", "skillInstallationPairs", "inventoryDeviceKey"], r"""
const assert = require('node:assert/strict');
const pendingSkillPublications=new Map();
const text=v=>v==null||v===''?'-':String(v),escapeHtml=v=>String(v).replaceAll('&','&amp;').replaceAll('"','&quot;').replaceAll('<','&lt;');
const currentClientId=()=>'mac',effectiveSkillScope=item=>item.scope||'global';
let location='local';const selectValue=()=>location;
const copy=(tool,hash,path,device='mac')=>({device_id:device,tool_id:tool,content_hash:hash,path});
const item={skill_id:'example',central:{state:'unpublished'},installations:[copy('cursor','new','/local/"example') ]};
let html=skillRowPublicationStatus(item);
assert.ok(html.includes('未发布'));assert.ok(html.includes('发布到远程仓库'));assert.ok(html.includes('/local/&quot;example'));
assert.equal(skillRowPublishPlan(item).sourcePath,'/local/"example');
const personal={...item,scope:'personal',installations:[{...item.installations[0],publication_policy:'personal'}]};
const market={...item,installations:[{...item.installations[0],publication_policy:'marketplace'}]};
assert.ok(skillRowPublicationStatus(personal).includes('个人私有'));
assert.ok(!/未发布|<button/.test(skillRowPublicationStatus(personal)));
assert.equal(skillRowPublishPlan(personal).allowed,false);
assert.ok(skillRowPublicationStatus(market).includes('市场安装'));
assert.ok(skillRowPublicationStatus(market).includes('纳入仓库'));
assert.ok(!/未发布|发布到远程仓库/.test(skillRowPublicationStatus(market)));
assert.equal(skillRowPublishPlan(market).adopt,true);
assert.deepEqual(bulkPublishCandidates([market,personal,item]),[item]);
assert.equal(skillPublication({...market,central:{state:'published',content_hash:'new'}}).kind,'published');
const mixedPolicy={...market,installations:[...market.installations,copy('codex','y','/user/ordinary')]};
assert.equal(skillRowPublishPlan(mixedPolicy).sourcePath,'/user/ordinary');
location='other';assert.ok(!skillRowPublicationStatus(market).includes('<button'));location='local';
const plugin={...item,installations:[{...copy('cursor','a','/local/example'),plugin:{id:'another',kind:'managed'}}]};
assert.ok(skillRowPublicationStatus(plugin).includes('插件托管'));
assert.ok(!/未发布|inventory-publish-button/.test(skillRowPublicationStatus(plugin)));
assert.deepEqual(bulkPublishCandidates([plugin,item]),[item]);
assert.equal(macPublishSourcePath(plugin),'');
assert.equal(skillRowPublishPlan(plugin).allowed,false);
const separate={...plugin,installations:[...plugin.installations,copy('qoder','b','/own/example')]};
assert.equal(skillRowPublishPlan(separate).sourcePath,'/own/example');
assert.equal(skillPublication({...plugin,central:{state:'published',content_hash:'x'}},'repository').kind,'published');
const peer={...item,installations:[...item.installations,{...plugin.installations[0],device_id:'win'}]};
assert.equal(skillPublication(peer,'other').kind,'plugin');
assert.equal(skillPublication(peer,'local').kind,'unpublished');
const changed={...item,central:{state:'published',content_hash:'old'},installations:[copy('codex','old','/unchanged'),copy('cursor','new','/changed'),copy('qoder','foreign','/foreign','nas')]};
assert.equal(skillRowPublishPlan(changed).sourcePath,'/changed');
assert.ok(skillRowPublicationStatus(changed).includes('更新到远程仓库'));
// The publisher adds a manifest to Cursor's copy. Compare the resulting package
// with the actual refreshed repository hash and leave other copies actionable.
const packaged={...copy('cursor','cursor-raw','/cursor'),publish_content_hash:'package'};
const linked=copy('codex','old','/linked');
const mixed={...changed,central:{state:'published',content_hash:'package'},installations:[packaged,linked]};
const mixedHtml=skillRowPublicationStatus(mixed);
assert.ok(mixedHtml.includes('一致：cursor；有差异：codex'));
assert.ok(mixedHtml.includes('从 codex 更新到远程仓库'));
assert.equal(skillRowPublishPlan(mixed).sourcePath,'/linked');
const reference={repository:'source',commit:'abc12345',content_hash:'package'};
const verified={...mixed,central:{...mixed.central,provenance:{repository:'source'}},installations:[
 {...packaged,release_version:{...reference,copy_state:'current'}},
 {...linked,release_version:{...reference,copy_state:'behind'}}]};
assert.ok(skillRowPublicationStatus(verified).includes('远程已是最新版'));
assert.ok(skillRowPublicationStatus(verified).includes('落后：codex'));
assert.ok(!skillRowPublicationStatus(verified).includes('<button'));
const outdated={...verified,central:{...verified.central,content_hash:'outdated'}};
assert.ok(skillRowPublicationStatus(outdated).includes('远程与最新版不同'));
assert.equal(skillRowPublishPlan(outdated).sourcePath,'/cursor');
assert.equal(skillRowPublishPlan({...outdated,installations:[verified.installations[1]]}).allowed,false);
const historical={...outdated,installations:[
 {...verified.installations[0],storage:'tool_copy'},
 {...verified.installations[1],tool_id:'sidecar',storage:'canonical'},
 {...verified.installations[1],tool_id:'qoder',storage:'external_link'}]};
assert.ok(skillRowPublicationStatus(historical).includes('仓库外历史实体副本：cursor'));
assert.ok(skillRowPublicationStatus(historical).includes('其他来源软链：qoder'));
assert.ok(skillRowPublishPlan(historical).unify);
assert.equal(skillRowPublishPlan(historical).sourcePath,'/cursor');
assert.equal(skillRowPublishPlan(historical).localOnly,false);
assert.ok(skillRowPublishPlan({...historical,central:verified.central}).localOnly);
assert.ok(!skillRowPublishPlan({...historical,central:changed.central}).allowed);
assert.ok(!skillRowPublishPlan({...historical,scope:'device-private'}).allowed);
const builtin={...copy('cursor','other','/skills-cursor/review'),storage:'cursor_builtin'};
const homonym={...changed,installations:[{...copy('sidecar','old','/gstack/review'),storage:'canonical'},builtin]};
assert.equal(skillPublication(homonym).kind,'published');
assert.ok(skillRowPublicationStatus(homonym).includes('Cursor 内置同名 Skill，非历史副本'));
assert.equal(skillRowPublishPlan(homonym).allowed,false);
const fresh={...item,skill_id:'automate',installations:[{...builtin,path:'/skills-cursor/automate'}]};
const lark={...item,installations:[{...copy('codex','x','/user/lark'),managed_by:'飞书 / Lark'}]};
for(const managed of [fresh,lark]){
 assert.equal(skillRowPublishPlan(managed).allowed,false);
 assert.ok(skillRowPublicationStatus(managed).includes('工具托管'));
 assert.ok(!/未发布|inventory-publish-button/.test(skillRowPublicationStatus(managed)));
 assert.equal(macPublishSourcePath(managed),'');
 assert.equal(skillPublication(managed,'repository').kind,'unpublished');
 assert.equal(skillPublication({...managed,installations:managed.installations.map(a=>({...a,device_id:'nas'}))},'other').kind,'tool');
}
assert.deepEqual(bulkPublishCandidates([fresh,homonym,lark,item]),[item]);
const saved={...fresh,central:{state:'published',content_hash:'other'}};
assert.equal(skillPublication(saved).kind,'tool');
assert.equal(skillPublication(saved,'repository').kind,'published');
assert.equal(skillRowPublishPlan(saved).allowed,false);
assert.equal(macPublishSourcePath(fresh,false),'');
assert.equal(macPublishSourcePath({...fresh,installations:[builtin,copy('qoder','local','/user/automate')]}),'/user/automate');
assert.equal(macPublishSourcePath({...fresh,central:{state:'published'}}),'');
assert.equal(skillRowPublishPlan({...fresh,installations:[{...builtin,path:''}]}).allowed,false);
assert.equal(skillRowPublishPlan({...fresh,scope:'device-private'}).allowed,false);
assert.equal(skillRowPublishPlan({...fresh,installations:[{...builtin,device_id:'nas'}]}).allowed,false);
pendingSkillPublications.set('automate',{});
assert.equal(skillRowPublishPlan(fresh).allowed,false);
assert.deepEqual(bulkPublishCandidates([fresh]),[]);
pendingSkillPublications.clear();
const otherSource={...verified,central:{...verified.central,provenance:{repository:'other'}}};
assert.ok(skillRowPublicationStatus(otherSource).includes('最新版待核实'));
const published={...mixed,installations:[packaged]};
assert.ok(skillRowPublicationStatus(published).includes('版本一致'));
assert.equal(skillRowPublishPlan(published).allowed,false);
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
        self.run_js(["savePendingSkillPublications", "reconcileSkillPublications", "skillRowPublicationStatus", "confirmSkillWrite", "skillPublishFeedback", "fetchSkillPublishResult", "publishInventorySkill", "skillRowPublishPlan", "skillPublication", "macPublishSourcePath", "skillInstallationPairs", "inventoryDeviceKey"], r"""
const assert=require('node:assert/strict');
const pendingSkillPublications=new Map();
const text=v=>v==null||v===''?'-':String(v),escapeHtml=v=>String(v).replaceAll('<','&lt;');
const currentClientId=()=>'mac',currentClientName=()=>'Mac',currentClientHelperName=()=>'Mac helper';
const effectiveSkillScope=item=>item.scope||'global';let location='local';const selectValue=()=>location;
const item={skill_id:'example',central:{state:'unpublished'},installations:[{device_id:'mac',tool_id:'cursor',path:'/local/example',content_hash:'new'}]};
let currentSkillInventoryModel={items:[item]},executorAvailable=true,executorAllowPublish=true,activeSkillPublishId='';
const nodes={};const $=id=>nodes[id]||(nodes[id]={value:'',disabled:false,focus(){}});
const dialog=$('skill-install-confirm-dialog');dialog.showModal=()=>{dialog.open=true};dialog.close=()=>{dialog.open=false};
const EXECUTOR_URL='http://test.invalid';let safe=true,help=0,refreshes=0;
const calls=[],feedback=[];
const setExecutorButtons=()=>{},setReviewFeedback=()=>{},setExecutorStatus=()=>{},showExecutorOutput=()=>{},showToolActionToast=()=>{};
const showInventoryPublishGateHelp=()=>help++;
const formatExecutorResult=JSON.stringify,executorErrorDetail=()=> 'unsafe preview';
const rememberSkillRowFeedback=(...args)=>feedback.push(args);
const refreshLocalWorkspace=async()=>refreshes++;
let listRefreshed=true;
const refresh=async()=>{
 refreshes++;
 assert.ok(skillRowPublicationStatus(item).includes('已上传 · 等待仓库确认'));
 assert.ok(!skillRowPublishPlan(item).allowed);
 if(listRefreshed)item.central={state:'published',content_hash:'new'};
 reconcileSkillPublications({items:[item]},listRefreshed?'snapshot-new':'old');
};
const fetch=async(url,options)=>{calls.push([url,JSON.parse(options.body)]);return {ok:true,json:async()=>({ok:true,safe_to_push:safe,distribution:url.endsWith('/publish')?{ok:false,conflicts:['cursor']}:{planned:true},mode:url.endsWith('/publish')?'publish':'dry_run',uploaded_files:2,snapshot_id:'snapshot-new',item:{local_hash:'new'}})}};
const button={dataset:{skillId:'example',sourcePath:'/local/example'}};
const tick=()=>new Promise(setImmediate),event={preventDefault(){}};
(async()=>{
 let task=publishInventorySkill(button);await tick();
 assert.equal(calls.length,1);assert.ok(calls[0][0].endsWith('/publish-dry-run'));assert.equal(dialog.open,true);
 assert.equal($('skill-install-confirm-label').textContent,'输入 PUBLISH 确认发布');
 assert.equal($('skill-install-confirm-word').placeholder,'PUBLISH');assert.equal($('skill-install-confirm-submit').textContent,'确认发布');
 assert.ok($('skill-install-confirm-detail').innerHTML.includes('/local/example'));
 assert.ok($('skill-install-confirm-detail').innerHTML.includes('只读正本'));
 const input=$('skill-install-confirm-word'),form=$('skill-install-confirm-form');
 input.value='INSTALL';input.oninput();form.onsubmit(event);assert.equal(calls.length,1);assert.equal(dialog.open,true);
 $('skill-install-confirm-cancel').onclick();await task;assert.equal(calls.length,1);assert.equal(refreshes,0);
 calls.length=0;task=publishInventorySkill(button);await tick();input.value='PUBLISH';input.oninput();form.onsubmit(event);await task;
 assert.equal(calls.length,2);assert.ok(calls[1][0].endsWith('/api/local-skill/publish'));
 assert.deepEqual(calls[1][1],{path:'/local/example',confirm:'PUBLISH'});assert.equal(refreshes,2);
 assert.ok(feedback.at(-1)[2].includes('仓库已确认本次发布内容'));assert.ok(skillRowPublicationStatus(item).includes('版本一致'));
 assert.equal(feedback.at(-1)[1],'yellow');assert.ok(feedback.at(-1)[3].includes('cursor'));
 item.central={state:'unpublished'};listRefreshed=false;
 task=publishInventorySkill(button);await tick();input.value='PUBLISH';input.oninput();form.onsubmit(event);await task;
 assert.equal(feedback.at(-1)[1],'yellow');assert.ok(feedback.at(-1)[2].includes('等待仓库确认'));
 const requestCount=calls.length;await publishInventorySkill(button);assert.equal(calls.length,requestCount);
 reconcileSkillPublications({items:[{...item,central:{state:'published',content_hash:'new'}}]},'snapshot-new');
 assert.equal(pendingSkillPublications.size,0);
 calls.length=0;safe=false;await publishInventorySkill(button);assert.equal(calls.length,1);assert.equal(dialog.open,false);
 calls.length=0;safe=true;executorAllowPublish=false;await publishInventorySkill(button);assert.equal(calls.length,0);assert.equal(help,1);
 executorAllowPublish=true;executorAvailable=false;await publishInventorySkill(button);assert.equal(calls.length,0);
 executorAvailable=true;location='other';await publishInventorySkill(button);assert.equal(calls.length,0);
 location='local';item.installations[0].publication_policy='marketplace';
 await publishInventorySkill(button);assert.equal(calls.length,0);
 button.dataset.adopt='true';task=publishInventorySkill(button);await tick();
 assert.equal(calls[0][1].adopt_marketplace,true);assert.ok(dialog.open);
 input.value='PUBLISH';input.oninput();form.onsubmit(event);await task;
 assert.equal(calls[1][1].adopt_marketplace,true);
 pendingSkillPublications.clear();calls.length=0;delete item.installations[0].publication_policy;delete button.dataset.adopt;
 item.scope='device-private';await publishInventorySkill(button);assert.equal(calls.length,0);
 item.scope='global';await publishInventorySkill({dataset:{skillId:'example',sourcePath:'/forged'}});assert.equal(calls.length,0);
})().catch(error=>{console.error(error);process.exitCode=1});
""")

    def test_noop_pending_failure_and_duplicate_clicks_have_visible_row_feedback(self):
        self.run_js(["skillPublishFeedback", "publishInventorySkill"], r"""
const assert=require('node:assert/strict');
const pendingSkillPublications=new Map();
let activeSkillPublishId='',executorAvailable=true,executorAllowPublish=true;
const item={skill_id:'example'};let currentSkillInventoryModel={items:[item]};
const button={dataset:{skillId:'example',sourcePath:'/local/example'}};
const skillRowPublishPlan=()=>({allowed:true,sourcePath:'/local/example'});
const currentClientName=()=>'Mac',currentClientHelperName=()=>'helper';
const rows=[],toasts=[],requests=[];let refreshes=0,confirms=0,mode='noop',release;
const rememberSkillRowFeedback=(...v)=>rows.push(v),showToolActionToast=(...v)=>toasts.push(v),setReviewFeedback=()=>{},setExecutorStatus=()=>{},setExecutorButtons=()=>{},showExecutorOutput=()=>{},formatExecutorResult=JSON.stringify,executorErrorDetail=()=> 'unsafe';
const showInventoryPublishGateHelp=()=>{};
const refreshLocalWorkspace=async()=>refreshes++,refresh=async()=>refreshes++;
const confirmSkillWrite=async()=>{confirms++;return true};
async function fetchSkillPublishResult(endpoint) {
 requests.push(endpoint);
 if(mode==='hold')return new Promise(resolve=>release=resolve);
 if(mode==='failure')throw new Error('server rejected');
 if(mode==='uncertain'){const e=new Error('result unknown');e.publishResultUnknown=true;throw e}
 if(mode==='noop')return {ok:true,safe_to_push:true,mode:'noop',uploaded_files:0,item:{plan_action:'noop'}};
 return endpoint.endsWith('dry-run')?{ok:true,safe_to_push:true,mode:'dry_run'}:{ok:true,mode:'noop',uploaded_files:0};
}
(async()=>{
 await publishInventorySkill(button);
 assert.equal(requests.length,1);assert.equal(confirms,0);assert.equal(refreshes,2);
 assert.ok(rows.some(v=>v[2].includes('无需更新')));assert.ok(toasts.some(v=>v[1].includes('无需更新')));
 assert.equal(activeSkillPublishId,'');
 mode='hold';let task=publishInventorySkill(button);await Promise.resolve();
 assert.equal(activeSkillPublishId,'example');const before=requests.length;await publishInventorySkill(button);assert.equal(requests.length,before);
 assert.ok(rows.at(-1)[2].includes('正在检查'));
 release({safe_to_push:true,mode:'noop'});await task;assert.equal(activeSkillPublishId,'');
 mode='failure';await publishInventorySkill(button);assert.equal(rows.at(-1)[1],'red');assert.ok(toasts.at(-1)[2].includes('server rejected'));
 mode='uncertain';await publishInventorySkill(button);assert.equal(rows.at(-1)[1],'yellow');assert.equal(rows.at(-1)[2],'发布结果待确认');
 mode='race';await publishInventorySkill(button);assert.ok(rows.at(-1)[2].includes('无需更新'));
 assert.equal(rows.filter(v=>v[1]==='green'&&v[2].includes('已上传')).length,0);
 await publishInventorySkill({dataset:{skillId:'example',sourcePath:'/stale'}});assert.equal(rows.at(-1)[2],'发布来源已变化');
})().catch(e=>{console.error(e);process.exitCode=1});
""")

    def test_delayed_receipt_survives_reload_and_expires_without_claiming_confirmation(self):
        self.run_js(["loadPendingSkillPublications", "savePendingSkillPublications", "reconcileSkillPublications"], r"""
const assert=require('node:assert/strict');
let stored=null;
const sessionStorage={getItem:()=>stored,setItem:(k,v)=>stored=v};
let pendingSkillPublications=loadPendingSkillPublications();
const feedback=[],rememberSkillRowFeedback=(...args)=>feedback.push(args);
pendingSkillPublications.set('skill',{snapshotId:'upload',at:Date.now()});
savePendingSkillPublications();
pendingSkillPublications=loadPendingSkillPublications();
const inventory={items:[{skill_id:'skill',central:{state:'published'}}]};
reconcileSkillPublications(inventory,'old');
assert.equal(pendingSkillPublications.size,1);assert.equal(feedback.length,0);
reconcileSkillPublications(inventory,'upload');
assert.equal(loadPendingSkillPublications().size,0);assert.equal(feedback.at(-1)[1],'green');
pendingSkillPublications.set('skill',{snapshotId:'upload',digest:'new',at:Date.now()-181000});
reconcileSkillPublications(inventory,'old');
assert.equal(pendingSkillPublications.size,0);assert.equal(feedback.at(-1)[2],'已上传 · 确认超时');
""")

    def test_poll_checks_pending_repository_once_per_tick_without_overlapping_reads(self):
        self.run_js(["refreshDashboardInterval"], r"""
const assert=require('node:assert/strict');
const pendingSkillPublications=new Map([['skill',{}]]);
let checkingPendingPublications=false,activeSkillPublishId='',currentDashboardTab='skill-list';
let reads=0,localReads=0,release;
const refresh=async force=>{assert.equal(force,true);reads++;await new Promise(resolve=>release=resolve)};
const refreshLocalWorkspace=()=>localReads++,reconcileSkillPublications=()=>{};
(async()=>{
 const first=refreshDashboardInterval();await refreshDashboardInterval();
 assert.equal(reads,1);assert.equal(localReads,0);
 release();await first;assert.equal(checkingPendingPublications,false);
 const next=refreshDashboardInterval();assert.equal(reads,2);release();await next;
 pendingSkillPublications.clear();await refreshDashboardInterval();assert.equal(localReads,1);
})().catch(e=>{console.error(e);process.exitCode=1});
""")

    def test_publish_timeout_keeps_unknown_result_distinct_from_precheck_timeout(self):
        self.run_js(["fetchSkillPublishResult"], r"""
const assert=require('node:assert/strict');const EXECUTOR_URL='http://example.invalid';
const executorErrorDetail=p=>p.error;
const fetch=async(url,options)=>new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>{const e=new Error('aborted');e.name='AbortError';reject(e)}));
(async()=>{
 await assert.rejects(fetchSkillPublishResult('/api/local-skill/publish',{},5),e=>e.publishResultUnknown===true&&e.message.includes('避免重复发布'));
 await assert.rejects(fetchSkillPublishResult('/api/local-skill/publish-dry-run',{},5),e=>e.publishResultUnknown===false&&e.message.includes('没有提交上传'));
})().catch(e=>{console.error(e);process.exitCode=1});
""")
