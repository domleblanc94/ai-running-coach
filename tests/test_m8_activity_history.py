"""Offline saved activity history, calendar and recording-accounting regression checks."""
import json
from pathlib import Path
import subprocess
import unittest
from tests import test_m5_metrics as fixtures
from multisport_coach.application import CoachService
from multisport_coach.host_queries import recent_activities
from multisport_coach.host_views import dashboard


class ActivityHistoryTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ComparisonTests(); self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service=CoachService(self.fixture.db,self.fixture.lease,clock=lambda:'2026-03-29T12:00:00+00:00')
        self.principal=self.fixture.principal

    def test_unlinked_off_plan_and_old_recordings_are_visible_without_active_plan(self):
        f=self.fixture
        f.put('plan','plan',{'active':False})
        f.activity('off-plan',start_time='2026-03-27T12:00:00Z',sport='cycling',distance_m=23000)
        f.activity('two-years-old',start_time='2024-03-01T12:00:00Z')
        f.activity('unknown-date',start_time=None)
        value=dashboard(self.service,self.principal)['value']
        self.assertEqual(value['plan'],[])
        self.assertEqual({row['id'] for row in value['activity']},{'off-plan','two-years-old','unknown-date'})
        self.assertEqual([row['id'] for row in value['activity_calendar']],['off-plan'])
        self.assertEqual(value['activity_calendar'][0]['local_date'],'2026-03-27')
        self.assertEqual(value['activity'][0]['coaching_review']['status'],'not_reviewed')
        self.assertIsNone(value['activity_history']['from'])
        with f.db.read() as tx:
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM training_outcome_events').fetchone()[0],0)

    def test_all_history_keysets_include_every_recording_once_and_respect_tenant_source(self):
        f=self.fixture
        for n in range(67):f.activity('old-%03d'%n,start_time='2020-01-01T12:00:00Z')
        f.activity('excluded',source='legacy')
        f.put('activity','other',{'source':'garmin_personal','account_scope':'bound','start_time':'2026-03-29T11:00:00Z'},athlete='outsider')
        ids=[];cursor=None
        while True:
            page=recent_activities(self.service,self.principal,limit=13,cursor=cursor,days=None)['value']
            ids.extend(row['id'] for row in page['items']);cursor=page['next_cursor']
            if cursor is None:break
        self.assertEqual(len(ids),67);self.assertEqual(len(set(ids)),67)
        self.assertNotIn('excluded',ids);self.assertNotIn('other',ids)

    def test_suggestions_do_not_confirm_and_actual_totals_do_not_double_count_links(self):
        f=self.fixture
        f.session('planned',distance_m=8000)
        f.activity('matched',distance_m=5000,elapsed_duration_seconds=1800)
        f.activity('extra',sport='cycling',distance_m=12000,elapsed_duration_seconds=2400)
        before=f.metrics.comparison(self.principal,{**f.spec,'sport':'all','metric':'distance'})
        row=next(row for row in recent_activities(self.service,self.principal,days=None)['value']['items'] if row['id']=='matched')
        self.assertEqual(row['suggested_sessions'][0]['id'],'planned')
        self.assertFalse(row['suggested_sessions'][0]['confirmed'])
        self.assertEqual(before['counts']['confirmed_sessions'],0)
        f.confirm('planned',[{'activity_id':'matched','role':'whole','exclusive':True}])
        after=f.metrics.comparison(self.principal,{**f.spec,'sport':'all','metric':'distance'})
        self.assertEqual(before['totals']['recorded']['total'],17)
        self.assertEqual(after['totals']['recorded']['total'],17)
        self.assertEqual(after['totals']['planned']['total'],8)
        self.assertEqual(after['totals']['confirmed']['total'],5)
        self.assertEqual(after['counts']['recordings'],2)

    def test_detail_read_selection_used_by_ui_is_valid_without_zones_component(self):
        self.fixture.activity('recording',elapsed_duration_seconds=1800,avg_heart_rate_bpm=140,elevation_gain_m=50)
        result=self.service.query('activity_details',self.principal,identity={'activity_id':'recording'},components={'laps':{'limit':20},'split_groups':{'limit':10},'samples':{'limit':10}})
        self.assertTrue(result['ok'])
        self.assertEqual(result['value']['activity']['payload']['avg_heart_rate_bpm'],140)
        self.assertEqual(result['value']['components']['laps']['content']['availability'],'not_attempted')

    def test_calendar_week_is_not_limited_by_initial_history_page(self):
        f=self.fixture
        f.activity('older-week',start_time='2025-01-08T12:00:00Z')
        for n in range(35):f.activity('newer-%02d'%n)
        value=dashboard(self.service,self.principal,from_date='2025-01-06',through_date='2025-01-12')['value']
        self.assertNotIn('older-week',[row['id'] for row in value['activity']])
        self.assertEqual([row['id'] for row in value['activity_calendar']],['older-week'])
        self.assertIsNotNone(value['activity_history']['next_cursor'])


class ActivityHistoryUITests(unittest.TestCase):
    def test_history_calendar_detail_and_mobile_rendering_contract(self):
        source=Path(__file__).resolve().parents[1]/'multisport_coach/web_assets/app.js'
        script=r'''
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const s={state:{rows:{activity:[{id:'extra',local_date:'2026-03-25',payload:{name:'Extra run <safe>',sport:'running',distance_m:5000,elapsed_duration_seconds:1800,avg_heart_rate_bpm:143,elevation_gain_m:65},coaching_review:{status:'reviewed',comment:'Steady effort.'}}],activity_history:{next_cursor:{activity_id:'extra'}}}},esc:x=>String(x??'').replaceAll('<','&lt;'),label:x=>String(x||'Unknown'),dateText:x=>x||'Date unknown',displayQuantity:(v,u)=>v==null?'Unknown':v+' '+u,sportTag:x=>x};
vm.createContext(s);vm.runInContext(src.slice(src.indexOf('function recordingButton('),src.indexOf('\ndocument.addEventListener',src.indexOf('function recordingButton('))),s);
const html=vm.runInContext('renderActivityHistory()',s);assert.match(html,/Extra run &lt;safe>/);assert.match(html,/5000|5 km/);assert.match(html,/30 min/);assert.match(html,/143 bpm/);assert.match(html,/65 m/);assert.match(html,/Coach reviewed/);assert.match(html,/Load older activities/);assert.match(html,/No session link is required/);
const calendar=vm.runInContext('recordingButton(state.rows.activity[0])',s);assert.match(calendar,/Recorded/);assert.match(calendar,/data-activity="extra"/);
const detail=vm.runInContext(`renderActivityDetail({components:{laps:{content:{availability:'partial',record_count:2},items:[{index:0,distance_m:1000,duration_seconds:360,avg_heart_rate_bpm:140}]}},last_successful_detail:{zone_snapshots:[{scope:'activity_recorded',source:'garmin',boundaries:[{zone:2,min_bpm:120,max_bpm:140}]}]}})`,s);assert.match(detail,/partial/);assert.match(detail,/140 bpm/);assert.match(detail,/120 bpm/);assert.doesNotMatch(detail,/\[object Object\]/);
let requested,dialog;
s.entity=()=>s.state.rows.activity[0];s.request=async path=>{requested=path;return {value:{activity:s.state.rows.activity[0],components:{}}}};s.showDialog=(title,body)=>{dialog=body};s.sessionTitle=()=>'';
(async()=>{await s.openActivity('extra');const query=new URL('http://local/'+requested).searchParams;assert.deepEqual(Object.keys(JSON.parse(query.get('components'))).sort(),['laps','samples','split_groups']);assert.match(dialog,/Steady effort/);assert.match(dialog,/Elevation gain/);assert.match(dialog,/Average heart rate/);console.log('ok');})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result=subprocess.run(['node','-e',script,str(source)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('ok',result.stdout)
        css=source.with_name('styles.css').read_text(encoding='utf-8')
        self.assertIn('@media(max-width:760px){.activity-row{grid-template-columns:minmax(0,1fr) auto',css)
        text=source.read_text(encoding='utf-8')
        self.assertIn('(state.rows.activity_calendar||[]).filter(row=>row.local_date===day).map(recordingButton)',text)
        self.assertIn("state.chartPrefs.metric==='duration'?60:1",text)
        self.assertIn('Recorded · all recordings in this view',text)

if __name__=='__main__':unittest.main()
