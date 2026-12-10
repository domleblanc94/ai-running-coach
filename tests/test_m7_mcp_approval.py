"""Synthetic human opt-in and atomic fresh-only MCP application contracts."""
from copy import deepcopy
from dataclasses import replace
import json
import unittest
from unittest.mock import patch
import test_m2_service as service_fixture
import test_m7_host_jobs as jobs_fixture
from multisport_coach.adapters import MCPAdapter
from multisport_coach.application import CoachService
from multisport_coach.canonical_relay import dispatch_bridge
from multisport_coach.domain import DomainError
from multisport_coach.host_config import HostConfiguration, validate_configuration
from multisport_coach.host_transport import HTTPRouter, SessionAuthenticator
from multisport_coach.host_views import dashboard
from multisport_coach.storage import StorageError


class McpApprovalTests(unittest.TestCase):
    def setUp(self):
        service_fixture.ServiceContracts.setUp(self)
        self.service.mcp_auto_apply_capable = True
    create_service = service_fixture.ServiceContracts.create_service
    envelope = service_fixture.ServiceContracts.envelope
    put = service_fixture.ServiceContracts.put
    seed = service_fixture.ServiceContracts.seed

    def policy(self, enabled):
        config = HostConfiguration(self.db)
        with self.db.transaction(self.service.lease) as tx:
            old = config.get(tx, self.principal)
            return config.save(tx, self.principal, {'mcp_auto_apply':enabled}, old['revision'] if old else 0)

    def candidate(self, identity='proposal', *, kind='session', data=None, session_id='session'):
        if data is None:
            data = dict(self.human.query('get', kind='session', entity_id='session')['value']['payload'], duration_minutes=40)
        revisions = self.human.query('context')['revisions']
        revisions.setdefault(kind+':'+session_id, 0)
        return self.envelope(self.human, {'id':identity, 'summary':'Synthetic requested coaching change',
            'changes':[{'kind':kind,'id':session_id,'data':data}]}, revisions)

    def submit(self, envelope, actor=None):
        return (actor or MCPAdapter(self.service,self.principal)).command('submit_proposal',envelope)

    def test_default_manual_and_no_retroactive_or_replay_application(self):
        pending_envelope=self.candidate()
        pending=self.submit(pending_envelope)
        self.assertEqual(pending['status'],'awaiting_review')
        policy=self.policy(True)
        self.assertEqual(self.submit(pending_envelope),pending)
        result=self.submit(self.candidate('new-after-optin'))
        self.assertEqual(result['status'],'applied',result)
        self.assertEqual(result['value']['application'],'mcp_auto_approved')
        proposal=result['value']['proposal']
        self.assertEqual(proposal['payload']['origin'],'mcp_auto_apply')
        self.assertEqual(proposal['payload']['approval']['configuration_revision'],policy['revision'])
        with self.db.read() as tx:
            self.assertEqual(tx.get('proposal','proposal')['payload']['state'],'pending')
            self.assertEqual(tx.get('session','session')['revision'],2)
        view=dashboard(self.service,self.principal)
        self.assertEqual([row['id'] for row in view['value']['mcp_applications']],['new-after-optin'])
        self.assertEqual([row['id'] for row in view['value']['proposal']],['proposal'])

    def test_receipt_replay_after_disable_and_new_manual_candidate(self):
        self.policy(True)
        envelope=self.candidate()
        result=self.submit(envelope)
        self.policy(False)
        self.assertEqual(self.submit(envelope),result)
        self.assertEqual(self.submit(self.candidate('later'))['status'],'awaiting_review')
        with self.db.read() as tx:self.assertEqual(tx.get('session','session')['revision'],2)

    def test_human_and_fact_proposals_stay_manual_and_cannot_self_authorize(self):
        self.policy(True)
        self.assertEqual(self.submit(self.candidate('human'),self.human)['status'],'awaiting_review')
        event=self.human.query('get',kind='event',entity_id='event')['value']['payload']
        self.assertEqual(self.submit(self.candidate('fact',kind='event',session_id='event',data=event))['status'],'awaiting_review')
        mcp=MCPAdapter(self.service,self.principal)
        denied=mcp.command('apply_proposal',self.envelope(mcp,{'proposal_id':'human'}))
        self.assertEqual(denied['status'],'forbidden')
        denied=mcp.command('upsert',self.envelope(mcp,{'kind':'profile','id':'profile','data':{'timezone':'UTC'}}))
        self.assertEqual(denied['status'],'forbidden')
        with self.db.transaction(self.service.lease) as tx:
            with self.assertRaises(StorageError):HostConfiguration(self.db).save(tx,mcp.principal,{'mcp_auto_apply':True},1)

    def test_stale_availability_and_apply_failure_leave_no_effects(self):
        self.policy(True)
        stale=self.candidate('stale')
        self.put(self.human,'report','new-report',{'date':'2026-12-01','comment':'Explicit synthetic observation'})
        self.assertEqual(self.submit(stale)['status'],'stale_revision')
        too_long=self.candidate('too-long');too_long['payload']['changes'][0]['data']['duration_minutes']=100
        self.assertFalse(self.submit(too_long)['ok'])
        envelope=self.candidate('atomic')
        original=self.service._put
        calls=[]
        def fail_on_apply(*args):
            calls.append(1)
            if len(calls)==2:raise DomainError('invalid_input','Synthetic apply failure')
            return original(*args)
        with patch.object(self.service,'_put',side_effect=fail_on_apply):self.assertFalse(self.submit(envelope)['ok'])
        with self.db.read() as tx:
            self.assertIsNone(tx.get('proposal','atomic'))
            self.assertEqual(tx.get('session','session')['revision'],1)

    def test_past_today_confirmed_and_new_historical_phase_stay_manual(self):
        self.policy(True)
        for when in ('2026-11-30','2026-12-01'):
            data={'plan_id':'plan','sport':'running','date':when,'instructions':'Explicit historical candidate'}
            self.assertEqual(self.submit(self.candidate('past-'+when,data=data,session_id='new-'+when))['status'],'awaiting_review')
        repository=self.service._training_repo()
        with patch.object(self.service,'_training_repo',return_value=repository),patch.object(repository,'effective',return_value={'completion':'completed'}):
            self.assertEqual(self.submit(self.candidate('performed'))['status'],'awaiting_review')
        deps=self.human.query('context')['revisions']
        data={'title':'Historical candidate','goal_ids':['goal'],'dependencies':deps,
              'phases':[{'start_date':'2026-11-01','end_date':'2026-12-20','name':'History','purpose':'Retain manual review'}]}
        self.assertEqual(self.submit(self.candidate('historic-plan',kind='plan',session_id='new-plan',data=data))['status'],'awaiting_review')

    def test_new_future_session_and_shared_revision_cas(self):
        self.policy(True)
        data={'plan_id':'plan','sport':'running','date':'2026-12-03','duration_minutes':30,'instructions':'Synthetic future run'}
        first=self.candidate('first',data=data,session_id='new-session')
        second=self.candidate('second')
        self.assertEqual(self.submit(first)['status'],'applied')
        self.assertEqual(self.submit(second)['status'],'stale_revision')

    def test_legacy_client_never_auto_applies_and_capability_is_not_permission(self):
        self.policy(True)
        class Runtime:
            def command(_, callback): return callback(self.service)
        principal=replace(self.principal, role='mcp')
        def bridge(envelope, capable):
            data={'kind':'command','operation':'submit_proposal','data':envelope}
            if capable:data['client_capabilities']=['mcp_scoped_auto_apply_v1']
            return dispatch_bridge(Runtime(),principal,data)
        self.assertEqual(bridge(self.candidate('legacy'),False)['status'],'awaiting_review')
        self.assertEqual(bridge(self.candidate('capable'),True)['status'],'applied')
        self.policy(False)
        self.assertEqual(bridge(self.candidate('off'),True)['status'],'awaiting_review')

    def test_relay_negotiates_capability_without_breaking_older_hosts(self):
        from multisport_coach.canonical_relay import CanonicalRelay
        class Response:
            status_code=200
            headers={}
            def __init__(self,value):self.value=value
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def iter_content(self,size):yield json.dumps(self.value).encode()
        class Session:
            def __init__(self,capable):self.capable=capable;self.calls=[]
            def post(self,url,**kwargs):
                request=json.loads(kwargs['data']);self.calls.append(request)
                return Response({'ok':True,'protocol':'canonical-coach','protocol_version':2,
                    'supported_client_capabilities':['mcp_scoped_auto_apply_v1'] if self.capable else []})
        for capable in (False,True):
            session=Session(capable)
            relay=CanonicalRelay('https://synthetic.invalid','x'*48,session=session)
            relay.check_protocol()
            relay.canonical_command('submit_proposal',self.candidate('negotiated'))
            self.assertNotIn('client_capabilities',session.calls[0])
            self.assertEqual('client_capabilities' in session.calls[1],capable)
        for malformed in ([1],['unknown'],True,'mcp_scoped_auto_apply_v1'):
            with self.assertRaises(DomainError):dispatch_bridge(None,replace(self.principal,role='mcp'),
                {'kind':'command','operation':'submit_proposal','data':{},'client_capabilities':malformed})

    def test_secret_free_policy_context_defaults_and_validation(self):
        for value in (1,'true',None,[],{}):
            with self.assertRaises(StorageError):validate_configuration({'mcp_auto_apply':value})
        self.assertFalse(validate_configuration({})['mcp_auto_apply'])
        self.assertIsNone(validate_configuration({})['scheduled_mode'])
        self.assertFalse(self.human.query('context')['value']['mcp_approval_policy']['enabled'])
        self.policy(True)
        self.assertTrue(self.human.query('context')['value']['mcp_approval_policy']['enabled'])
        class Runtime:
            def query(_,callback):return callback(self.service)
        protocol=dispatch_bridge(Runtime(),replace(self.principal,role='mcp'),{'kind':'protocol','operation':'negotiate','data':{'version':2}})
        self.assertFalse(protocol['human_apply_required'])
        self.assertTrue(protocol['human_apply_required_for_other_changes'])
        self.assertEqual(set(protocol['mcp_approval_policy']),{'enabled','configuration_revision','scope','existing_pending'})


class ScheduledCaptureModeTests(unittest.TestCase):
    setUp = jobs_fixture.HostJobsTests.setUp

    def test_economical_capture_bounds_a_rich_twenty_two_week_calendar(self):
        from datetime import datetime, timedelta, timezone
        from multisport_coach.__main__ import provider_token_bound
        from multisport_coach.storage.coaching_repository import CoachingRepository
        from multisport_coach.coaching_provider import CoachingProvider, ProviderConfiguration
        from multisport_coach.coaching_service import ReviewWorker
        self.jobs.provider_token_counter=provider_token_bound
        self.jobs.configure(self.principal,{'scheduled_mode':'low_token'},1)
        today=datetime.now(timezone.utc).date()
        phases=[{'start_date':(today+timedelta(days=14*n)).isoformat(),
                 'end_date':(today+timedelta(days=14*n+13)).isoformat(),
                 'name':'Synthetic phase '+str(n),'purpose':'Explicit synthetic calendar purpose'} for n in range(11)]
        with self.db.transaction(self.runtime.lease) as tx:
            dependencies=CoachService(self.db,self.runtime.lease)._vector(tx,self.principal)
            tx.put('plan','long-plan',self.principal.athlete_id,{'title':'Synthetic full calendar',
                   'goal_ids':['synthetic-goal'],'active':True,'dependencies':dependencies,'phases':phases},0)
            for n in range(87):
                tx.put('session','long-session-'+str(n),self.principal.athlete_id,{'plan_id':'long-plan','sport':'running',
                    'date':(today+timedelta(days=1+n*154//87)).isoformat(),'duration_minutes':30,
                    'instructions':'Synthetic effort guidance; no invented measured limits. '*12,
                    'workout':{'name':'Synthetic easy workout','sport':'running','steps':[
                        {'intensity':'active','duration':{'type':'time','seconds':1800},'target':{'type':'open'},
                         'notes':'Comfortable conversational effort; synthetic prescription.'}]}},0)
        scheduler=replace(self.principal,role='scheduler')
        envelope={'api_version':1,'request_id':'long-calendar','expected_revisions':{},'payload':{'question':'Review this synthetic calendar'}}
        result=self.runtime.command(lambda service:service.execute('request_review',envelope,scheduler))
        self.assertTrue(result['ok'],result)
        with self.db.read() as tx:
            snapshot=CoachingRepository(self.db).get_snapshot(tx,self.principal.athlete_id,result['value']['snapshot_id'])
        self.assertEqual(snapshot['mode'],'low_token')
        self.assertEqual(len(snapshot['mandatory']['plans'][0]['payload']['phases']),11)
        self.assertLessEqual(len(snapshot['mandatory']['sessions']),7)
        self.assertEqual(snapshot['mandatory']['future_intent_summary'][0]['session_count'],87)
        self.assertLessEqual(snapshot['budget']['max_input_tokens'],24000)
        service=CoachService(self.db,self.runtime.lease)
        self.jobs.configure_service(service,scheduler)
        configuration=ProviderConfiguration(**self.configuration['provider']['configuration'])
        provider=CoachingProvider(configuration,secret=lambda:self.fail('No credential resolution at preflight'),
            transport=self.model_transport,token_counter=provider_token_bound)
        worker=ReviewWorker(self.db,CoachingRepository(self.db),provider,self.runtime.lease,
            receive_review=service.receive_review,prompt_builder=service.evidence_compiler.prompt)
        prepared=worker._prepare(snapshot,self.runtime.clock()+55)
        self.assertLessEqual(prepared.encoded_input_token_count,24000)
        self.assertEqual(self.secret_refs,[])
        self.assertEqual(self.model_transport.calls,[])

    def test_scheduled_mode_is_trusted_separate_capture_not_global_or_network(self):
        saved=self.jobs.configure(self.principal,{'scheduled_mode':'low_token'},1)
        self.assertEqual(saved['payload']['mode'],'advanced')
        self.assertEqual(saved['payload']['schedules'],{})
        self.assertFalse(saved['payload']['scheduled_apply'])
        snapshots=[]
        for role in ('human','scheduler'):
            principal=replace(self.principal,role=role)
            envelope={'api_version':1,'request_id':'capture-'+role,'expected_revisions':{},'payload':{'question':'Synthetic mode capture'}}
            result=self.runtime.command(lambda service:service.execute('request_review',envelope,principal))
            self.assertTrue(result['ok'],result)
            with self.db.read() as tx:
                from multisport_coach.storage.coaching_repository import CoachingRepository
                snapshots.append(CoachingRepository(self.db).get_snapshot(tx,principal.athlete_id,result['value']['snapshot_id']))
                self.assertEqual(tx.get('profile','synthetic-profile')['payload']['mode'],'advanced')
        self.assertEqual([row['mode'] for row in snapshots],['advanced','low_token'])
        self.assertEqual(self.secret_refs,[])
        self.assertEqual(self.model_transport.calls,[])
        self.assertEqual(self.source_transport.calls,[])

    def test_human_csrf_policy_route_and_mcp_denials(self):
        auth=SessionAuthenticator(self.principal)
        origin='http://127.0.0.1:47100'
        router=HTTPRouter(self.runtime,auth,origins={origin},jobs=self.jobs)
        headers={'Host':'127.0.0.1:47100','Origin':origin,'Cookie':auth.cookie_header(),'X-CSRF-Token':auth.session.csrf_token,'Content-Type':'application/json'}
        body=json.dumps({'value':{'mcp_auto_apply':True},'expected_revision':1}).encode()
        for key,value in [('Cookie',''),('Origin','https://other.invalid'),('X-CSRF-Token','wrong')]:
            response=router.handle('POST','/api/host/configure',dict(headers,**{key:value}),body)
            self.assertIn(response.status,(401,403))
        response=router.handle('POST','/api/host/configure',headers,body)
        self.assertEqual(response.status,200,response.body)
        self.assertTrue(self.jobs.settings(self.principal)['configuration']['payload']['mcp_auto_apply'])
        with self.assertRaises(StorageError):self.jobs.configure(replace(self.principal,role='mcp'),{'mcp_auto_apply':False},2)
        self.assertEqual(self.secret_refs,[])
