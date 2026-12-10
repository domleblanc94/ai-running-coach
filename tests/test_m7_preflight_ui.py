"""Jobs shows fixed actionable preflight reasons, never arbitrary error text."""
from pathlib import Path
import subprocess
import unittest

class PreflightUITests(unittest.TestCase):
    def test_known_reason_is_actionable_and_unknown_reason_is_not_rendered(self):
        script=r'''const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const helperStart=src.indexOf('function reviewPreflightMessage('),helperEnd=src.indexOf('\n',helperStart);
const jobsStart=src.indexOf('function renderJobs('),jobsEnd=src.indexOf('\n',jobsStart);
const auditStart=src.indexOf('function renderMcpApplications('),auditEnd=src.indexOf('\n',auditStart);
assert(auditStart>=0);
const context={state:{rows:{},health:{},host:{review:{state:'blocked_input',code:'encoded_input_budget_exceeded'}}},pageHead:()=>'',esc:String,label:String};
vm.createContext(context);vm.runInContext(src.slice(helperStart,helperEnd)+'\n'+src.slice(auditStart,auditEnd)+'\n'+src.slice(jobsStart,jobsEnd),context);
assert.match(context.renderJobs(),/No AI request was sent/);assert.match(context.renderJobs(),/encoded input allowance/);
for(const code of ['provider_configuration_changed','review_deadline_expired','stale_compiler_policy','review_mandatory_input_exceeded','provider_preflight_rejected'])assert.match(context.reviewPreflightMessage(code),/No AI request was sent/);
context.state.host.review.code='synthetic-private-key-or-prompt';assert.equal(context.reviewPreflightMessage(context.state.host.review.code),'');assert.equal(context.renderJobs().includes('synthetic-private-key-or-prompt'),false);
assert.equal(context.reviewPreflightMessage('__proto__'),'');console.log('ok');'''
        source=Path(__file__).resolve().parents[1]/'multisport_coach/web_assets/app.js'
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)
