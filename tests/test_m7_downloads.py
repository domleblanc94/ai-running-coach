"""Synthetic private downloads and full-race distance policy regressions."""
from dataclasses import replace
import io
import unittest
from tests.test_m6_application import RaceIntegrationTests
from multisport_coach.canonical_exports import export_download, workout_fit
from multisport_coach.host_views import course_outline
from multisport_coach.race_contracts import race_distance_evidence
from multisport_coach.domain import DomainError

class CanonicalDownloadTests(RaceIntegrationTests):
    def test_named_exports_and_tenant_guards(self):
        self.prepare()
        for format, signature in [('athlete',b'# Athlete'),('plan',b'# One shared'),('pdf',b'%PDF-1.4'),('calendar',b'BEGIN:VCALENDAR')]:
            result=export_download(self.service,self.principal,format=format)
            self.assertTrue(result['data'].startswith(signature),result)
        with self.assertRaises(DomainError):export_download(self.service,self.principal,format='../../private')
        with self.assertRaises(DomainError):export_download(self.service,replace(self.principal,athlete_id='another'),format='plan',plan_id='active')
        with self.assertRaises(DomainError):export_download(self.service,replace(self.principal,role='mcp'),format='athlete')
        outline=course_outline(self.service,self.principal,course_version_id=self.course['version_id'])
        self.assertTrue(outline['value']['paths']);self.assertNotIn('lat',str(outline))
        with self.assertRaises(DomainError):course_outline(self.service,replace(self.principal,role='mcp'),course_version_id=self.course['version_id'])

    def test_workout_fit_explicit_steps_decode_and_text_only_rejected(self):
        self.prepare()
        workout={'name':'Controlled easy run','sport':'running','steps':[{'intensity':'active','duration':{'type':'time','seconds':600},'target':{'type':'open'}}]}
        with self.db.transaction(self.lease,now=self.now) as tx:
            tx.put('session','explicit',self.principal.athlete_id,{'plan_id':'active','sport':'running','date':self.today,'instructions':'Explicit saved steps','workout':workout},0)
            tx.put('session','text-only',self.principal.athlete_id,{'plan_id':'active','sport':'running','date':self.today,'instructions':'6 x 1 min intervals'},0)
        with self.assertRaises(DomainError):workout_fit(self.service,self.principal,session_id='text-only')
        raw=workout_fit(self.service,self.principal,session_id='explicit')['data']
        import fitdecode
        with fitdecode.FitReader(io.BytesIO(raw),check_crc=fitdecode.CrcCheck.RAISE) as stream:
            steps=[frame for frame in stream if frame.frame_type==fitdecode.FIT_FRAME_DATA and frame.name=='workout_step']
        self.assertEqual(len(steps),1)
        self.assertEqual(steps[0].get_value('duration_value'),600)

    def _fit_fixture(self, workout):
        with self.db.transaction(self.lease,now=self.now) as tx:
            row=tx.get('session','fit-fixture')
            tx.put('session','fit-fixture',self.principal.athlete_id,{'plan_id':'active','sport':workout['sport'],'date':self.today,'instructions':'Saved explicit structured workout','workout':workout},row['revision'] if row else 0)
        return workout_fit(self.service,self.principal,session_id='fit-fixture')['data']

    def test_workout_wire_parity_all_supported_sports_and_length_guards(self):
        from copy import deepcopy
        import base64
        from test_workout_fit import FIXTURE, run_encoder, decode_raw
        from test_multisport_workout_fit import CYCLE, POOL, yard_pool
        self.prepare()
        recovery=deepcopy(FIXTURE);recovery['steps'][0]['intensity']='recovery'
        strokes=deepcopy(POOL);strokes['steps']=[{'intensity':'active','duration':{'type':'distance','metres':112.37},'target':{'type':'stroke','stroke':stroke}} for stroke in ('freestyle','backstroke','breaststroke','butterfly','drill','mixed','im')]
        for workout in (FIXTURE,CYCLE,POOL,yard_pool(),recovery,strokes):
            with self.subTest(sport=workout['sport']):
                actual=decode_raw(self._fit_fixture(workout))
                reference=decode_raw(base64.b64decode(run_encoder(workout)['bytes']))
                self.assertEqual(actual[1:],reference[1:]) # file serial/time intentionally host-generated
        for change in ('name','notes','steps'):
            invalid=deepcopy(FIXTURE)
            if change=='name':invalid['name']='x'*64
            if change=='notes':invalid['steps'][0]['notes']='x'*201
            if change=='steps':invalid['steps']*=26
            with self.assertRaises((ValueError,DomainError)):self._fit_fixture(invalid)

    @unittest.skipUnless(__import__('os').getenv('COACH_FIT_SDK_MODULE'),'Official Garmin SDK module not configured')
    def test_official_sdk_reads_python_workout_bytes(self):
        import base64,json,os,subprocess
        from test_workout_fit import FIXTURE,NODE
        from test_multisport_workout_fit import CYCLE,POOL,yard_pool
        self.prepare()
        fixtures=[FIXTURE,CYCLE,POOL,yard_pool()]
        payload=[base64.b64encode(self._fit_fixture(workout)).decode() for workout in fixtures]
        script="""const fs=require('node:fs'),{pathToFileURL}=require('node:url');(async()=>{const sdk=await import(pathToFileURL(process.argv[1]).href);console.log(JSON.stringify(JSON.parse(fs.readFileSync(0,'utf8')).map(raw=>{const decoder=new sdk.Decoder(sdk.Stream.fromByteArray(Array.from(Buffer.from(raw,'base64'))));return {valid:decoder.checkIntegrity(),...decoder.read()};})));})();"""
        result=subprocess.run([NODE,'-e',script,os.environ['COACH_FIT_SDK_MODULE']],input=json.dumps(payload),capture_output=True,text=True,check=True)
        decoded=json.loads(result.stdout)
        for workout,item in zip(fixtures,decoded):
            self.assertTrue(item['valid']);self.assertEqual(item['errors'],[])
            self.assertEqual(item['messages']['workoutMesgs'][0]['sport'],workout['sport'])
            self.assertEqual(item['messages']['workoutMesgs'][0]['numValidSteps'],len(workout['steps']))
        self.assertEqual(decoded[1]['messages']['workoutStepMesgs'][1]['customTargetPowerLow'],1180)
        self.assertEqual(decoded[1]['messages']['workoutStepMesgs'][2]['customTargetCadenceHigh'],95)
        self.assertEqual(decoded[3]['messages']['workoutMesgs'][0]['poolLengthUnit'],'statute')
        self.assertEqual(decoded[3]['messages']['workoutMesgs'][0]['poolLength'],22.86)

    def test_first_plan_ordinary_review_includes_saved_goal_course(self):
        self.prepare()
        with self.db.transaction(self.lease,now=self.now) as tx:
            old=tx.get('plan','active');tx.put('plan','active',self.principal.athlete_id,dict(old['payload'],active=False),old['revision'])
        admitted=self.command('request_review',{'operation':'coaching_review','question':'Create my first integrated plan'})
        self.assertTrue(admitted['ok'],admitted)
        with self.db.read() as tx:
            snapshot=self.repo.get_snapshot(tx,self.principal.athlete_id,admitted['value']['snapshot_id'])
            self.assertEqual(snapshot['mandatory']['plans'],[])
            self.assertEqual(snapshot['mandatory']['races'][0]['course']['version_id'],self.course['version_id'])
        candidate=self.candidate()
        candidate['changes'][0]['id']='first-plan'
        for item in candidate['changes'][1:]:item['data']['plan_id']='first-plan'
        from test_m4_review_worker import Response
        self.transport.response=Response(candidate)
        result=self.worker.process(self.principal,admitted['value']['job_id'])
        self.assertEqual(result['status'],'validated',result)
        with self.db.read() as tx:
            proposal=tx.get('proposal',result['proposal_id']);expected=dict(proposal['payload']['dependencies'],**{'proposal:'+proposal['id']:proposal['revision']})
        applied=self.command('apply_proposal',{'proposal_id':proposal['id']},expected=expected)
        self.assertTrue(applied['ok'],applied)
        with self.db.read() as tx:
            self.assertEqual(tx.get('strategy','strategy')['payload']['plan_id'],'first-plan')
            self.assertEqual(tx.get('session','rehearsal')['payload']['plan_id'],'first-plan')

    def test_distance_policy_blocks_mismatch_unknown_and_obsolete_queue(self):
        self.prepare()
        for event in ({},{'distance_m':25000}):
            evidence=race_distance_evidence(event,self.course['summary'])
            self.assertFalse(evidence['full_race_timing_available']);self.assertTrue(evidence['limitation'])
        measured=self.course['summary']['distance_m']
        self.assertTrue(race_distance_evidence({'distance_m':measured},self.course['summary'])['full_race_timing_available'])
        with self.db.transaction(self.lease,now=self.now) as tx:
            event=tx.get('event','race');tx.put('event','race',self.principal.athlete_id,dict(event['payload'],distance_m=25000),event['revision'])
        result,_=self.run_candidate(self.candidate(numerical=True));self.assertEqual(result['status'],'invalid')
        with self.db.read() as tx:self.assertIsNone(tx.get('strategy','strategy'))

# Inherited M6 tests deliberately run against the new common distance policy too.
