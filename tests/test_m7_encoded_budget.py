"""Actual wire budgets prune optional evidence before any paid attempt."""
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import test_m4_review_worker as fixtures
from multisport_coach.__main__ import provider_token_bound
from multisport_coach.coaching_contracts import ModePolicy, SYSTEM_INSTRUCTION, REVIEW_JSON_SCHEMA, canonical, seal_snapshot
from multisport_coach.coaching_provider import CoachingProvider, ProviderConfiguration, ProviderPreflightError, TokenEstimate, provider_input_budget
from multisport_coach.coaching_service import ReviewWorker
from multisport_coach.evidence import EvidenceCompiler, TRAINING_COMPILER_VERSION
from multisport_coach.host_jobs import HostJobs
from multisport_coach.domain import DomainError

class EncodedEvidenceBudgetTests(unittest.TestCase):
    setUp = fixtures.ReviewWorkerTests.setUp

    def config(self, name='openai', **changes):
        endpoints={'openai':'https://api.openai.com/v1','gemini':'https://generativelanguage.googleapis.com/v1beta','anthropic':'https://api.anthropic.com'}
        cfg=ProviderConfiguration(name,'synthetic-model',endpoints[name],1050000,protocol_version='2023-06-01' if name=='anthropic' else '')
        return replace(cfg,**changes)

    def counter(self,cfg):
        return lambda prompt,policy:provider_input_budget(cfg,messages=[{'role':'user','content':prompt}],
            system_instruction=SYSTEM_INSTRUCTION,response_schema=REVIEW_JSON_SCHEMA,
            max_output_tokens=policy.max_output_tokens,token_counter=provider_token_bound)

    def build_compiler(self,cfg,wire=True):
        return EvidenceCompiler(self.service,token_counter=lambda s:len(s.encode()),
            estimator_version='utf8_byte_upper_bound_v1',encoded_budget_counter=self.counter(cfg) if wire else None)

    def build_worker(self,cfg):
        self.secret=Mock(side_effect=AssertionError('No secret read during preflight'))
        self.wire_transport=Mock();self.wire_transport.request.side_effect=AssertionError('No HTTP during preflight')
        provider=CoachingProvider(cfg,secret=self.secret,transport=self.wire_transport,token_counter=provider_token_bound,clock=lambda:self.now)
        return ReviewWorker(self.db,self.repo,provider,self.lease,receive_review=self.service.receive_review,prompt_builder=EvidenceCompiler.prompt,clock=lambda:self.now)

    def seed_realistic(self):
        today=datetime.fromtimestamp(self.now,timezone.utc).date()
        with self.db.transaction(self.lease,now=self.now) as tx:
            tx.put('plan','synthetic-active-plan',self.principal.athlete_id,{'title':'Synthetic preparation','goal_ids':['goal-fictional'],'dependencies':{},'active':True},0)
            for n in range(28):
                tx.put('session','session-'+str(n),self.principal.athlete_id,{'plan_id':'synthetic-active-plan','sport':'running','date':(today+timedelta(days=n+1)).isoformat(),'duration_minutes':40,'instructions':'Easy conversational run. Record limitations and keep effort comfortable. '*3},0)
            for n in range(40):
                tx.put('activity','activity-'+str(n),self.principal.athlete_id,{'source':'garmin_personal','account_scope':'synthetic-account','sport':'running','start_time':(datetime.fromtimestamp(self.now,timezone.utc)-timedelta(days=n%14)).isoformat(),'distance_m':5000+n*20,'duration_seconds':1800+n*10,'elapsed_duration_seconds':1850+n*10,'elevation_gain_m':50,'training_load':75,'metrics_source':'garmin_personal','stream_source':'garmin_personal'},0)
        for n in range(10):
            result=self.service.execute('upsert',{'api_version':1,'request_id':'report-'+str(n),'expected_revisions':{'report:report-'+str(n):0},'payload':{'kind':'report','id':'report-'+str(n),'data':{'date':(today-timedelta(days=10+n)).isoformat(),'comment':'Synthetic historical feedback: comfortable effort; other subjective measures unknown. '*3}}},self.principal)
            self.assertTrue(result['ok'],result)

    def compile(self,compiler,cfg,question,mode='advanced'):
        return compiler.compile(self.principal,question,provider_identity=cfg.identity,mode=mode)

    def test_three_codecs_both_modes_realistic_boundary_prunes_deterministically(self):
        self.seed_realistic()
        for name in ('openai','gemini','anthropic'):
            for mode in ('advanced','low_token'):
                with self.subTest(provider=name,mode=mode):
                    cfg=self.config(name);policy=ModePolicy.for_mode(mode);old=self.build_compiler(cfg,wire=False)
                    for repeats in range(1,90,8):
                        question=('Review "easy effort" and the saved training. '*repeats).strip()
                        raw=self.compile(old,cfg,question,mode)
                        encoded=self.counter(cfg)(old.prompt(raw),policy)
                        if encoded.estimated_input_tokens>policy.max_input_tokens:break
                    else:self.fail('Synthetic evidence did not reach the wire boundary')
                    worker=self.build_worker(cfg)
                    with self.assertRaises(ProviderPreflightError) as caught:worker._prepare(raw,self.now+55)
                    self.assertEqual(caught.exception.code,'encoded_input_budget_exceeded')
                    compiler=self.build_compiler(cfg);snapshot=self.compile(compiler,cfg,question,mode)
                    self.assertEqual(snapshot,self.compile(compiler,cfg,question,mode))
                    self.assertEqual(canonical(snapshot['mandatory']),canonical(raw['mandatory']))
                    self.assertEqual(snapshot['versions']['compiler'],TRAINING_COMPILER_VERSION)
                    prepared=worker._prepare(snapshot,self.now+55);encoded=self.counter(cfg)(compiler.prompt(snapshot),policy)
                    self.assertEqual(prepared.encoded_input_token_count,encoded.estimated_input_tokens)
                    self.assertLessEqual(prepared.encoded_input_token_count,policy.max_input_tokens)
                    self.assertLessEqual(prepared.encoded_input_token_count+policy.max_output_tokens,cfg.context_window_tokens)
                    self.assertLessEqual(encoded.input_bytes,min(policy.max_request_bytes,cfg.max_request_bytes))
                    self.assertLessEqual(encoded.input_chars,policy.max_input_chars)
                    for kind in ('activities','session_prescriptions','report_history','detail_pages','weekly_rows'):
                        self.assertGreaterEqual(snapshot['selection'].get('omitted_'+kind,0),raw['selection'].get('omitted_'+kind,0))
                    self.secret.assert_not_called();self.wire_transport.request.assert_not_called()

    def test_mandatory_overflow_and_unknown_counter_do_not_admit_jobs(self):
        cfg=self.config();compiler=self.build_compiler(cfg)
        with self.db.transaction(self.lease,now=self.now) as tx:
            for n in range(20):tx.put('goal','large-goal-'+str(n),self.principal.athlete_id,{'priority':'B','sport':'running','description':'Synthetic mandatory constraint. '*100},0)
        self.service.configure_coaching(provider_identity=cfg.identity,token_counter=lambda s:len(s.encode()),estimator_version='utf8_byte_upper_bound_v1',encoded_budget_counter=self.counter(cfg),run_id='no-attempt')
        with self.db.read() as tx:before=tx.list('goal',self.principal.athlete_id)
        result=self.service.execute('request_review',{'api_version':1,'request_id':'mandatory-overflow','expected_revisions':{},'payload':{'question':'Review saved mandatory facts'}},self.principal)
        self.assertFalse(result['ok']);self.assertEqual(result['error']['code'],'not_ready')
        self.assertEqual(result['error']['details']['reason'],'review_mandatory_input_exceeded')
        with self.db.read() as tx:
            self.assertEqual(before,tx.list('goal',self.principal.athlete_id))
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_jobs').fetchone()[0],0)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_attempts').fetchone()[0],0)
        compiler.encoded_budget_counter=Mock(side_effect=RuntimeError('synthetic-private-counter-text'))
        with self.assertRaises(DomainError) as caught:self.compile(compiler,cfg,'Review')
        self.assertEqual(caught.exception.details['reason'],'provider_preflight_rejected')
        self.assertNotIn('synthetic-private',str(caught.exception)+repr(caught.exception.details))

    def test_production_host_injects_pure_budget_without_clients_or_secrets(self):
        self.seed_realistic()
        cfg=self.config();runtime=SimpleNamespace(database=self.db)
        factory=Mock(side_effect=AssertionError('Capture must not construct a client'))
        jobs=HostJobs(runtime,host_id='synthetic',transport_factory=factory,provider_token_counter=provider_token_bound,evidence_token_counter=lambda s:len(s.encode()))
        jobs._config=Mock(return_value={'payload':{'provider':{'configuration':asdict(cfg),'secret_ref':'synthetic-private-ref'},'review_seconds':55}})
        jobs.configure_service(self.service,self.principal);compiler=self.service.evidence_compiler
        self.assertTrue(callable(compiler.encoded_budget_counter))
        result=self.service.execute('request_review',{'api_version':1,'request_id':'real-production-capture',
            'expected_revisions':{},'payload':{'question':'Review quoted Unicode: \u00e9\u754c safely'}},self.principal)
        self.assertTrue(result['ok'],result)
        with self.db.read() as tx:
            snapshot=self.repo.get_snapshot(tx,self.principal.athlete_id,result['value']['snapshot_id'])
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_attempts').fetchone()[0],0)
        self.build_worker(cfg)._prepare(snapshot,self.now+55)
        factory.assert_not_called();self.secret.assert_not_called();self.wire_transport.request.assert_not_called()

    def test_configuration_deadline_and_unknown_counter_remain_fail_closed(self):
        cfg=self.config();snapshot=self.compile(self.build_compiler(cfg),cfg,'Review safely')
        worker=self.build_worker(replace(cfg,model='changed-model'))
        with self.assertRaises(ProviderPreflightError) as caught:worker._prepare(snapshot,self.now+55)
        self.assertEqual(caught.exception.code,'provider_configuration_changed')
        worker=self.build_worker(cfg)
        with self.assertRaises(ProviderPreflightError) as caught:worker._prepare(snapshot,self.now-1)
        self.assertEqual(caught.exception.code,'review_deadline_expired')
        worker.provider.token_counter=Mock(side_effect=RuntimeError('synthetic-private-counter-text'))
        with self.assertRaises(ValueError) as caught:worker._prepare(snapshot,self.now+55)
        self.assertNotIn('synthetic-private',str(caught.exception))
        self.secret.assert_not_called();self.wire_transport.request.assert_not_called()

    def test_provider_context_and_request_byte_limits_are_not_increased(self):
        self.seed_realistic()
        for cfg in (self.config(context_window_tokens=50000),self.config(max_request_bytes=30000)):
            with self.subTest(context=cfg.context_window_tokens,bytes=cfg.max_request_bytes):
                compiler=self.build_compiler(cfg);snapshot=self.compile(compiler,cfg,'Review the saved preparation')
                prepared=self.build_worker(cfg)._prepare(snapshot,self.now+55)
                wire=self.counter(cfg)(compiler.prompt(snapshot),ModePolicy.for_mode('advanced'))
                self.assertLessEqual(wire.input_bytes,cfg.max_request_bytes)
                self.assertLessEqual(prepared.encoded_input_token_count+prepared.max_output_tokens,cfg.context_window_tokens)
                coverage=snapshot['mandatory']['activity_review_coverage']
                self.assertGreaterEqual(len(snapshot['mandatory']['new_activity_batch']),1)
                self.assertEqual(coverage['selected_recordings'],len(snapshot['mandatory']['new_activity_batch']))
                self.assertEqual(coverage['selected_recordings']+coverage['pending_recordings'],40)
                self.assertGreater(coverage.get('provider_budget_deferred_recordings',0),0)
                self.secret.assert_not_called();self.wire_transport.request.assert_not_called()

    def test_worker_persists_only_safe_preflight_codes_before_any_attempt(self):
        cfg=self.config();compiler=self.build_compiler(cfg)
        for n,reason in enumerate(('encoded_input_budget_exceeded','provider_configuration_changed','review_deadline_expired','stale_compiler_policy','provider_preflight_rejected')):
            snapshot=self.compile(compiler,cfg,'Review safely '+str(n));worker=self.build_worker(cfg)
            if reason=='encoded_input_budget_exceeded':worker.provider.token_counter=lambda _:TokenEstimate(48001,'synthetic-bound','1','conservative_upper_bound')
            elif reason=='provider_configuration_changed':worker.provider.configuration=replace(cfg,model='changed')
            elif reason=='review_deadline_expired':worker.clock=lambda:self.now+60;worker.provider.clock=worker.clock
            elif reason=='stale_compiler_policy':
                snapshot['versions']['compiler']='evidence-5-race-distance-scope'
                snapshot['selection']['policy_version']='evidence-5-race-distance-scope';snapshot=seal_snapshot(snapshot)
            else:worker.provider.token_counter=Mock(side_effect=RuntimeError('synthetic-private-counter-text'))
            with self.db.transaction(self.lease,now=self.now) as tx:
                self.repo.save_snapshot(tx,snapshot)
                job=self.repo.admit(tx,athlete_id=self.principal.athlete_id,operation='review',question=snapshot['question'],snapshot_id=snapshot['snapshot_id'],origin='interactive',deadline=self.now+55,run_id='safe-preflight-'+str(n),now=self.now)
            result=worker.process(self.principal,job['job_id'])
            self.assertEqual(result['status'],'blocked_input');self.assertEqual(result['code'],reason)
            with self.db.read() as tx:
                saved=self.repo.get_job(tx,self.principal.athlete_id,job['job_id'])
                self.assertEqual(saved['error_code'],reason)
                self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_attempts').fetchone()[0],0)
            self.assertNotIn('synthetic-private',str(result))
            self.secret.assert_not_called();self.wire_transport.request.assert_not_called()
