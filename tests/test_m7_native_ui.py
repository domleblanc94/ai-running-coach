"""Local JS checks for native connector key lifecycle without real credentials."""
from pathlib import Path
import subprocess
import unittest

class NativeBridgeUITests(unittest.TestCase):
    def test_once_only_token_is_masked_cleared_and_not_persisted(self):
        script=r'''
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const start=src.indexOf('function nativeBridgeCard()'),end=src.indexOf('async function configureHost',start);
let html='',cleared=false,posted=null,tokenInput={value:'old-synthetic-key'};
const context={state:{nativeBridge:{enabled:true,allowed_origins:['http://192.168.1.2:8100'],peer_networks:['192.168.1.0/24']}},esc:String,textArea:(a,b,c)=>c,$:()=>tokenInput,post:async(path,body)=>{assert.equal(tokenInput.value,'');posted={path,body};return {token:'synthetic-once-only-value'};},loadSettings:async()=>{},render(){},showDialog(title,body){html=body;},toast(){}};
vm.createContext(context);vm.runInContext(src.slice(start,end),context);
assert.match(context.nativeBridgeCard(),/Rotate connector key/);assert.match(context.nativeBridgeCard(),/Revoke connector/);
(async()=>{await context.nativeBridgeAction('rotate');assert.equal(posted.path,'api/native/bridge/rotate');assert.match(html,/type="password"/);assert.match(html,/readonly/);assert.match(html,/synthetic-once-only-value/);assert.match(html,/data-native-token="clear"/);context.clearBridgeToken();assert.equal(tokenInput.value,'');context.state.nativeBridge=null;assert.equal(context.nativeBridgeCard(),'');console.log('ok');})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        source=Path(__file__).parents[1]/'multisport_coach/web_assets/app.js'
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)
        text=source.read_text(encoding='utf-8')
        self.assertIn("addEventListener('close',clearBridgeToken)",text)
        self.assertNotIn("localStorage.setItem('native",text)
        self.assertIn('function navigate(view){clearBridgeToken()',text)

    def test_settings_save_preserves_pairing_and_uses_current_revision(self):
        script=r'''const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8'),start=src.indexOf('function nativeBridgeCard()'),end=src.indexOf('async function configureHost',start);
let posted,dialogs=0;
const context={state:{nativeBridge:{enabled:true,revision:7}},FormData:class{get(name){return name==='allowed_origins'?'http://192.168.1.10:8100':'192.168.1.21/32';}},esc:String,textArea:()=>'', $:()=>null,post:async(path,body)=>{posted={path,body};return {enabled:true,revision:8};},loadSettings:async()=>{},render(){},showDialog(){dialogs++;},toast(){}};
vm.createContext(context);vm.runInContext(src.slice(start,end),context);
(async()=>{let html=context.nativeBridgeCard();assert.match(html,/Save connection settings/);assert.match(html,/Replace settings and rotate key/);assert.match(html,/keeps the existing key and desktop pairing/);await context.saveNativeBridge({});assert.equal(posted.path,'api/native/bridge/settings');assert.equal(posted.body.expected_revision,7);assert.equal(posted.body.peer_networks[0],'192.168.1.21/32');assert.equal(dialogs,0);await context.saveNativeBridge({},true);assert.equal(posted.path,'api/native/bridge/enable');assert.equal(posted.body.expected_revision,undefined);context.state.nativeBridge.enabled=false;html=context.nativeBridgeCard();assert.match(html,/Enable connector/);assert.doesNotMatch(html,/>Save connection settings<|data-native-bridge="replace"/);await context.saveNativeBridge({});assert.equal(posted.path,'api/native/bridge/enable');console.log('ok');})().catch(error=>{console.error(error);process.exitCode=1;});'''
        source=Path(__file__).parents[1]/'multisport_coach/web_assets/app.js'
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)

    def test_training_pending_review_banner_uses_saved_pending_proposals_only(self):
        script=r'''const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8'),start=src.indexOf('function pendingReviewBanner()'),end=src.indexOf('function renderTraining()',start);
const context={state:{rows:{}}};vm.createContext(context);vm.runInContext(src.slice(start,end),context);
assert.equal(context.pendingReviewBanner(),'');context.state.rows.proposal=[{payload:{state:'applied'}}];assert.equal(context.pendingReviewBanner(),'');context.state.rows.proposal.push({payload:{state:'pending'}});const html=context.pendingReviewBanner();assert.match(html,/Plan changes ready for review/);assert.match(html,/data-view="jobs"/);assert.doesNotMatch(html,/data-proposal-action|data-action="review"/);assert.match(src.slice(end,src.indexOf('function render',end+10)),/pendingReviewBanner\(\)/);console.log('ok');'''
        source=Path(__file__).parents[1]/'multisport_coach/web_assets/app.js'
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)

    def test_course_upload_discloses_lookup_and_sends_explicit_choice(self):
        script=r'''const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const start=src.indexOf('async function uploadCourse('),end=src.indexOf('async function enrichCourse(',start);
let posted,notice;
const context={state:{race:{event:{id:'event',revision:1}}},id:()=> 'course',request:async()=>({artifact_id:'synthetic'}),envelope:payload=>({payload}),post:async(path,body)=>{posted=body;return {value:{elevation_admission:{state:'not_queued'}}};},persist(){},toast:value=>notice=value,openRace:async()=>{}};
vm.createContext(context);vm.runInContext(src.slice(start,end),context);
(async()=>{for(const choice of [false,true]){await context.uploadCourse({elements:{gpx:{files:[{size:10}]},lookup_missing_elevation:{checked:choice}}});assert.equal(posted.lookup_missing_elevation,choice);assert.equal(posted.payload.lookup_missing_elevation,undefined);assert.match(notice,/Course saved/);assert.match(notice,/could not be queued/);assert.match(notice,/No AI request/);}console.log('ok');})().catch(error=>{console.error(error);process.exitCode=1;});'''
        source=Path(__file__).parents[1]/'multisport_coach/web_assets/app.js'
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)
        text=source.read_text(encoding='utf-8')
        self.assertIn('name="lookup_missing_elevation" checked',text)
        self.assertIn('sends selected course coordinates to Open-Meteo',text)
        self.assertIn('missing heights remain unknown and the course profile stays available',text)

    def test_elevation_retry_uses_saved_current_course_and_active_job(self):
        script=r'''const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8'),start=src.indexOf('async function enrichCourse('),end=src.indexOf('\n',start);
let active=null,missing=5,created=0,enqueued=[],opened=0;
const context={state:{race:{event:{id:'event'},course:{version_id:'stale-browser-version'}}},request:async()=>({value:{course:{version_id:'current-partial-version',course_id:'course',revision:3,summary:{missing_elevation_points:missing}},elevation_job:active}}),id:()=> 'fresh-retry',envelope:(payload,revisions)=>({payload,revisions}),post:async(path,body)=>{if(path==='api/race/request-elevation'){created++;assert.equal(body.payload.course_version_id,'current-partial-version');assert.equal(body.revisions['course:course'],3);return {value:{job_id:'fresh-retry'}};}enqueued.push(body.job_id);return {job_id:'host-job'};},watchJob(){},toast(){},openRace:async()=>{opened++;}};
vm.createContext(context);vm.runInContext(src.slice(start,end),context);
(async()=>{await context.enrichCourse();assert.equal(created,1);assert.equal(enqueued[0],'fresh-retry');active={job_id:'saved-running'};await context.enrichCourse();assert.equal(created,1);assert.equal(enqueued[1],'saved-running');missing=0;await context.enrichCourse();assert.equal(enqueued.length,2);assert.equal(opened,1);console.log('ok');})().catch(error=>{console.error(error);process.exitCode=1;});'''
        source=Path(__file__).parents[1]/'multisport_coach/web_assets/app.js'
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)
