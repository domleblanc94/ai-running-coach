"""Browser consent payload and independent scheduled-mode behavior."""
from pathlib import Path
import subprocess
import unittest

class McpPolicyUITests(unittest.TestCase):
    def test_consent_and_schedule_forms_do_not_change_unrelated_settings(self):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');let values={},calls=[];
const context={FormData:class{get(key){return values[key]??null;}has(key){return values[key]===true;}},configureHost:async data=>calls.push(data),toast(){},render(){},state:{rows:{}},esc:value=>String(value),check:(name,label,checked)=>JSON.stringify({name,label,checked})};
vm.createContext(context);
for(const name of ['async function saveMcpApproval(','async function saveSchedule(','function mcpApprovalCard(','function renderMcpApplications(']){const start=src.indexOf(name);assert(start>=0);vm.runInContext(src.slice(start,src.indexOf('\n',start)),context);}
(async()=>{
assert.match(context.mcpApprovalCard({}),/"checked":false/);
assert.match(context.mcpApprovalCard({mcp_auto_apply:true}),/"checked":true/);
assert.match(context.mcpApprovalCard({}),/Existing pending proposals/);
assert.match(context.mcpApprovalCard({}),/Off by default/);
values={mcp_auto_apply:true};await context.saveMcpApproval({});assert.equal(JSON.stringify(calls.pop()),'{"mcp_auto_apply":true}');
values={};await context.saveMcpApproval({});assert.equal(JSON.stringify(calls.pop()),'{"mcp_auto_apply":false}');
values={timezone:'UTC',sync_time:'07:00',details_time:'07:01',review_time:'07:02',render_time:'07:03',scheduled_mode:'low_token'};
await context.saveSchedule({});const saved=calls.pop();assert.equal(saved.scheduled_mode,'low_token');assert.equal(saved.mode,undefined);assert.equal(saved.mcp_auto_apply,undefined);assert.equal(saved.scheduled_apply,false);assert(Object.values(saved.schedules).every(row=>row.enabled===false));
values.scheduled_mode='';await context.saveSchedule({});assert.equal(calls.pop().scheduled_mode,null);
context.state.rows.mcp_applications=[{payload:{summary:'Synthetic applied change',approval:{configuration_revision:4,approved_at:'2026-12-10'}}}];assert.match(context.renderMcpApplications(),/Synthetic applied change/);assert.match(context.renderMcpApplications(),/policy revision 4/);
console.log('ok');})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        source=Path(__file__).resolve().parents[1]/'multisport_coach/web_assets/app.js'
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)
