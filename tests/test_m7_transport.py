"""Native local HTTP/MCP parity using only synthetic saved canonical data."""
import asyncio
from contextlib import contextmanager
import importlib.util
import socket
from unittest.mock import patch
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlencode
from multisport_coach.application import CoachService
from multisport_coach.canonical_mcp import CanonicalMCPTools, build_mcp_server, READ_TOOLS, WRITE_TOOLS
from multisport_coach.domain import Principal
from multisport_coach.host_runtime import HostRuntime
from multisport_coach.host_transport import HTTPRouter, SessionAuthenticator, TrustedHAIngress, make_http_server, MAX_BODY
from multisport_coach.storage import Database


NOW = '2026-12-04T10:00:00+00:00'
SDK_AVAILABLE = importlib.util.find_spec('mcp') is not None


@contextmanager
def listener_connections(server):
    """Open only this test's exact listener under the outbound-blocked harness."""
    host,port=server.server_address
    harness=sys.modules.get('run_offline_tests')
    native=getattr(harness,'_socket_connect',socket.socket.connect)
    def connect(sock,address):
        if address[0]!=host or address[1]!=port:
            raise RuntimeError('Only the exact synthetic listener is allowed')
        return native(sock,address)
    def create(address,timeout=socket._GLOBAL_DEFAULT_TIMEOUT,source_address=None,**kwargs):
        if address!=(host,port):
            raise RuntimeError('Only the exact synthetic listener is allowed')
        sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            connect(sock,address)
            return sock
        except BaseException:
            sock.close()
            raise
    with patch.object(socket.socket,'connect',connect),patch.object(socket,'create_connection',create):
        yield



def populate_runtime(runtime, principal):
    from dataclasses import asdict
    from multisport_coach.host_jobs import HostJobs
    from multisport_coach.coaching_provider import ProviderConfiguration
    from multisport_coach.profile_contracts import new_profile
    from multisport_coach.storage.coaching_repository import CoachingRepository
    from multisport_coach.storage.ingestion_repository import IngestionRepository
    from multisport_coach.storage.race_repository import RaceRepository
    from multisport_coach.race_course import parse_course, course_summary
    from tests.test_m3_queries import normalized
    jobs=HostJobs(runtime,host_id='native',evidence_token_counter=lambda value:len(value.encode()),estimator_version='synthetic-bytes')
    jobs.configure(principal,{'timezone':'UTC','provider':{'configuration':asdict(ProviderConfiguration('openai','fixture-model','https://model.invalid/v1',100000)),'secret_ref':'synthetic-ref'}})
    repo=IngestionRepository(runtime.database)
    def seed(service):
        with runtime.database.transaction(service.lease) as tx:
            tx.put('profile','profile',principal.athlete_id,new_profile('UTC'),0)
            tx.put('event','event',principal.athlete_id,{'sport':'running','date':'2027-05-01'},0)
            route=parse_course(b'<gpx><trk><trkseg><trkpt lat="0" lon="0"><ele>0</ele></trkpt><trkpt lat="0" lon=".001"><ele>10</ele></trkpt><trkpt lat="0" lon=".002"><ele>0</ele></trkpt></trkseg></trk></gpx>')
            RaceRepository(runtime.database).add_course_version(tx,principal.athlete_id,'event','course','native-course',route,course_summary(route))
            CoachingRepository(runtime.database).configure_policy(tx,daily_limit=3,run_limit=3)
            repo.register_account(tx,principal.athlete_id,'account','garmin')
    runtime.command(seed)
    repo.create_run(runtime.lease,'account','fixture-run',deadline=runtime.clock()+300,activity_limit=10)
    with runtime.database.transaction(runtime.lease) as tx:
        result=repo.commit_summary_page(tx,'account','fixture-run','page',[{'source_activity_id':'7','payload':{'sport':'running','source':'garmin_personal','metrics_source':'garmin_personal','stream_source':'garmin_personal','start_time':'2026-12-04T09:00:00Z','distance_m':1000,'duration_seconds':120,'elevation_gain_m':0}}],None,normalizer_version='fixture/1')
    activity=result['activities'][0]['activity_id']
    claim=repo.claim_detail(runtime.lease,'account','fixture-worker','fixture-run')
    repo.commit_detail(runtime.lease,claim,claim.activity_revision,normalized(count=5))
    return jobs,activity


def run_fixture_server(path):
    """Real SDK stdio child lifecycle; never configures external clients."""
    db = Database(path)
    with HostRuntime(db) as runtime:
        from multisport_coach.host_jobs import HostJobs
        HostJobs(runtime,host_id='native',evidence_token_counter=lambda value:len(value.encode()),estimator_version='synthetic-bytes')
        build_mcp_server(runtime, Principal('local','native-mcp','synthetic')).run(transport='stdio')


class CanonicalTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / 'db.sqlite')
        self.db.initialize()
        self.principal = Principal('local','athlete','synthetic')
        self.runtime = HostRuntime(self.db, service_factory=lambda db,lease: CoachService(db,lease,clock=lambda:NOW))
        self.runtime.__enter__()
        self.addCleanup(self.runtime.__exit__, None,None,None)
        self.auth = SessionAuthenticator(self.principal)
        self.origin = 'http://127.0.0.1:47100'
        self.router = HTTPRouter(self.runtime,self.auth,origins={self.origin})
        self.headers = {'Host':'127.0.0.1:47100','Cookie':self.auth.cookie_header(),
                        'Origin':self.origin,'X-CSRF-Token':self.auth.session.csrf_token,'Content-Type':'application/json'}
        self.tools = CanonicalMCPTools(self.runtime, self.principal)

    def request(self, method,path,body=b'',headers=None,peer='127.0.0.1'):
        result=self.router.handle(method,path,self.headers if headers is None else headers,body,peer=peer)
        return result,json.loads(result.body)

    def envelope(self, payload, expected=None):
        return {'api_version':1,'request_id':'synthetic-feedback','expected_revisions':expected or {},'payload':payload}

    def test_http_and_mcp_saved_context_and_feedback_receipt_parity(self):
        direct = self.runtime.query(lambda svc:svc.query('context',self.principal))
        response,http = self.request('GET','/api/context')
        self.assertEqual(response.status,200)
        self.assertEqual(http,direct)
        self.assertEqual(self.tools.get_coach_context(),direct)
        envelope = self.envelope({'kind':'report','id':'report','data':{'date':'2026-12-04','comment':'Explicit synthetic report'}}, {'report:report':0})
        response,http = self.request('POST','/api/feedback',json.dumps(envelope).encode())
        self.assertTrue(http['ok'],http)
        self.assertEqual(self.tools.save_athlete_feedback(envelope),http)
        self.assertEqual(self.tools.get_coach_context(), self.request('GET','/api/context')[1])

    def test_auth_csrf_origin_host_and_forwarded_header_boundaries(self):
        for overrides in ({'Cookie':''},{'X-CSRF-Token':'wrong'},{'Origin':'https://other.invalid'},
                          {'Host':'rebinding.invalid'},{'X-HA-User-Id':'admin'}, {'X-Forwarded-For':'127.0.0.1'}):
            with self.subTest(overrides=overrides):
                headers=dict(self.headers,**overrides)
                response,_=self.request('POST','/api/feedback',b'{}',headers=headers)
                self.assertIn(response.status,(401,403))
        response,_=self.request('GET','/api/context',peer='192.0.2.1')
        self.assertEqual(response.status,403)
        response,_=self.request('GET','/api/session')
        self.assertEqual(response.status,200)

    def test_get_cannot_mutate_and_inputs_are_bounded(self):
        for method,path,body in [('GET','/api/proposal/apply',b''),('GET','/api/context',b'{}'),
                                 ('POST','/api/command',b'{"operation":"apply_proposal"}'),
                                 ('POST','/api/feedback',b'x'*(MAX_BODY+1)),
                                 ('POST','/api/feedback',b'{"payload":{},"payload":{}}'),
                                 ('GET','/api/context?principal=admin',b'')]:
            with self.subTest(path=path):
                response,value=self.request(method,path,body)
                self.assertGreaterEqual(response.status,400)
                self.assertFalse(value['ok'])
        self.assertEqual(self.tools.get_coach_context()['value']['report'],[])
        for name in ('apply_proposal','request_review','import_course','request_elevation','export_course','run_tick'):
            self.assertFalse(hasattr(self.tools,name))
        spoof=self.envelope({'kind':'profile','id':'profile','data':{'timezone':'UTC'}})
        with self.assertRaises(Exception):
            self.tools.save_athlete_feedback(spoof)

    def test_named_optional_map_assets_do_not_open_arbitrary_static_paths(self):
        for path,media in (('/course-map.js','text/javascript'),('/leaflet/leaflet.js','text/javascript'),('/leaflet/leaflet.css','text/css'),('/leaflet/LICENSE','text/plain'),('/leaflet/sources.json','application/json')):
            response=self.router.handle('GET',path,{'Host':'127.0.0.1:47100'})
            self.assertEqual(response.status,200,path)
            self.assertTrue(response.headers['Content-Type'].startswith(media))
            self.assertNotIn('Set-Cookie',response.headers)
            self.assertIn('https://tile.openstreetmap.org',response.headers['Content-Security-Policy'])
        for path in ('/leaflet/.env','/leaflet/../host_secrets.py','/leaflet/private-settings.js','/leaflet/leaflet.js?x=1'):
            self.assertGreaterEqual(self.router.handle('GET',path,{'Host':'127.0.0.1:47100'}).status,400)

    def test_private_lan_bridge_is_explicit_bearer_only_and_bridge_only(self):
        from multisport_coach.host_transport import PrivateLANBridge
        token='synthetic-lan-token-'+'x'*40
        bridge=PrivateLANBridge(self.runtime,origins={'http://192.168.1.8:8100'},token=token,
            principal=self.principal,peer_networks=['192.168.1.0/24','127.0.0.1/32'])
        headers={'Host':'192.168.1.8:8100','Authorization':'Bearer '+token,'Content-Type':'application/json'}
        body=json.dumps({'kind':'protocol','operation':'negotiate','data':{'version':2}}).encode()
        self.assertEqual(bridge.handle('POST','/coach-chat/v2',headers,body,peer='192.168.1.20').status,200)
        for peer in ('8.8.8.8','192.168.2.20','172.30.32.2'):
            self.assertEqual(bridge.handle('POST','/coach-chat/v2',headers,body,peer=peer).status,403)
        for extra in ({'Authorization':'Bearer invalid'},{'Authorization':''},{'Cookie':'coach_session=anything'},{'Origin':'http://192.168.1.8:8100'},{'X-Forwarded-For':'192.168.1.20'}):
            self.assertIn(bridge.handle('POST','/coach-chat/v2',{**headers,**extra},body,peer='192.168.1.20').status,(401,403))
        for target in ('/','/api/session','/api/setup','/api/download?format=athlete','/coach-chat/v2?x=1'):
            self.assertEqual(bridge.handle('POST',target,headers,body,peer='192.168.1.20').status,404)
        for operation in ('apply_proposal','import_course','request_review','request_elevation','export_course'):
            denied=json.dumps({'kind':'command','operation':operation,'data':{}}).encode()
            self.assertFalse(json.loads(bridge.handle('POST','/coach-chat/v2',headers,denied,peer='192.168.1.20').body)['ok'])
        for networks in ([],['0.0.0.0/0'],['8.8.8.0/24'],['192.168.1.1/24']):
            with self.assertRaises(ValueError):
                PrivateLANBridge(self.runtime,origins={self.origin},token=token,principal=self.principal,peer_networks=networks)
        current=[token]
        rotating=PrivateLANBridge(self.runtime,origins={'http://192.168.1.8:8100'},principal=self.principal,
            peer_networks=['192.168.1.0/24'],token_resolver=lambda:current[0])
        self.assertEqual(rotating.handle('POST','/coach-chat/v2',headers,body,peer='192.168.1.20').status,200)
        current[0]='rotated-synthetic-token-'+'y'*40
        self.assertEqual(rotating.handle('POST','/coach-chat/v2',headers,body,peer='192.168.1.20').status,401)
        fresh={**headers,'Authorization':'Bearer '+current[0]}
        self.assertEqual(rotating.handle('POST','/coach-chat/v2',fresh,body,peer='192.168.1.20').status,200)
        current[0]=None
        self.assertEqual(rotating.handle('POST','/coach-chat/v2',fresh,body,peer='192.168.1.20').status,401)
        server=make_http_server(bridge,host='0.0.0.0')
        server.server_close()

    def test_trusted_ha_ingress_requires_known_peer_secret_and_configured_user(self):
        ingress=TrustedHAIngress(peers={'192.0.2.7'},token='x'*40,users={'ha-user':self.principal},csrf_tokens={'ha-user':'y'*40})
        router=HTTPRouter(self.runtime,ingress,origins={self.origin})
        headers={'Host':'127.0.0.1:47100','X-HA-User-Id':'ha-user','X-Coach-Ingress-Token':'x'*40}
        self.assertEqual(router.handle('GET','/api/context',headers,peer='192.0.2.8').status,403)
        self.assertEqual(router.handle('GET','/api/context',headers,peer='192.0.2.7').status,200)
        headers['X-HA-User-Id']='unconfigured'
        self.assertEqual(router.handle('GET','/api/context',headers,peer='192.0.2.7').status,401)

    def test_real_local_http_socket_auth_and_get_write_denial(self):
        server=make_http_server(self.router)
        worker=threading.Thread(target=server.serve_forever,daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with listener_connections(server):
            connection=HTTPConnection(*server.server_address,timeout=5)
            self.addCleanup(connection.close)
            connection.request('GET','/api/context',headers=self.headers)
            response=connection.getresponse()
            self.assertEqual(response.status,200)
            self.assertEqual(json.loads(response.read()),self.tools.get_coach_context())
            connection.request('GET','/api/proposal/apply',headers=self.headers)
            response=connection.getresponse()
            self.assertEqual(response.status,404)
            self.assertFalse(json.loads(response.read())['ok'])
        with self.assertRaises(ValueError):
            make_http_server(self.router,host='0.0.0.0')

    @unittest.skipUnless(SDK_AVAILABLE,'Optional official MCP SDK required')
    def test_sdk_catalog_excludes_dispatch_and_geometry_permissions(self):
        async def check():
            server=build_mcp_server(self.runtime,self.principal)
            catalog=await server.list_tools()
            self.assertEqual({tool.name for tool in catalog},set(READ_TOOLS+WRITE_TOOLS))
            schema=next(tool for tool in catalog if tool.name=='get_course_profile').input_schema
            self.assertNotIn('include_geometry',json.dumps(schema))
        asyncio.run(check())

    @unittest.skipUnless(SDK_AVAILABLE,'Optional official MCP SDK required')
    def test_native_sdk_stdio_subprocess_reads_and_feedback(self):
        from mcp import Client, StdioServerParameters
        path=Path(self.temp.name)/'native.sqlite'
        native=Database(path)
        native.initialize()
        with HostRuntime(native) as host:
            _,activity=populate_runtime(host,Principal('local','native-mcp','synthetic'))
        async def check():
            params=StdioServerParameters(command=sys.executable,args=['-B','-c',
                'from tests.test_m7_transport import run_fixture_server; import sys; run_fixture_server(sys.argv[1])',str(path)],
                cwd=str(Path(__file__).resolve().parents[1]))
            async with Client(params,read_timeout_seconds=10) as client:
                catalog=await client.list_tools()
                self.assertEqual({tool.name for tool in catalog.tools},set(READ_TOOLS+WRITE_TOOLS))
                result=await client.call_tool('get_coach_context',{'limit':5})
                self.assertFalse(result.is_error)
                self.assertTrue(result.structured_content['ok'])
                envelope=self.envelope({'kind':'report','id':'native-report','data':{'date':'2026-12-04','comment':'Explicit native synthetic report'}},{'report:native-report':0})
                result=await client.call_tool('save_athlete_feedback',{'envelope':envelope})
                self.assertFalse(result.is_error)
                self.assertTrue(result.structured_content['ok'])
                first=await client.call_tool('get_course_profile',{'course_version_id':'native-course','limit':2})
                cursor=first.structured_content['value']['cursor']
                self.assertIsInstance(cursor,int)
                following=await client.call_tool('get_course_profile',{'course_version_id':'native-course','limit':2,'cursor':cursor})
                self.assertEqual(len(following.structured_content['value']['items']),1)
                self.assertNotIn('"lat"',json.dumps(following.structured_content))
                first=await client.call_tool('get_activity_details',{'identity':{'activity_id':activity},'components':{'samples':{'limit':2}}})
                cursor=first.structured_content['value']['components']['samples']['next_cursor']
                following=await client.call_tool('get_activity_details',{'identity':{'activity_id':activity},'components':{'samples':{'limit':2,'cursor':cursor}}})
                self.assertEqual([row['index'] for row in following.structured_content['value']['components']['samples']['items']],[2,3])
                weekly=await client.call_tool('get_weekly_summary',{'weeks':8})
                self.assertTrue(weekly.structured_content['ok'])
                self.assertTrue(weekly.structured_content['value']['items'])
                health=await client.call_tool('get_coaching_health',{})
                self.assertTrue(health.structured_content['value']['budget']['configured'])
                self.assertEqual(health.structured_content['value']['budget']['daily_limit'],3)
                rejected=await client.call_tool('apply_proposal',{})
                self.assertTrue(rejected.is_error)
        asyncio.run(check())


    @unittest.skipUnless(SDK_AVAILABLE,'Optional official MCP SDK required')
    def test_native_stdio_relay_uses_active_http_writer(self):
        from mcp import Client, StdioServerParameters
        jobs,activity=populate_runtime(self.runtime,self.principal)
        token='synthetic-private-connector-'+'x'*32
        router=HTTPRouter(self.runtime,self.auth,origins={self.origin},jobs=jobs,mcp_token=token,
            mcp_principal=Principal('local','desktop-connector','synthetic'))
        server=make_http_server(router)
        origin='http://127.0.0.1:'+str(server.server_address[1])
        router.origins=frozenset({origin})
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        token_file=Path(self.temp.name)/'connector-token'
        token_file.write_text(token,encoding='utf-8')
        async def check():
            params=StdioServerParameters(command=sys.executable,args=['-B','-m','multisport_coach.canonical_mcp',
                '--url',origin,'--token-file',str(token_file)],cwd=str(Path(__file__).resolve().parents[1]))
            async with Client(params,read_timeout_seconds=10) as client:
                saved=await client.call_tool('get_coach_context',{'limit':10})
                self.assertTrue(saved.structured_content['ok'])
                envelope=self.envelope({'kind':'report','id':'relay-report','data':{'date':'2026-12-04','comment':'Explicit relay feedback'}},{'report:relay-report':0})
                result=await client.call_tool('save_athlete_feedback',{'envelope':envelope})
                self.assertTrue(result.structured_content['ok'])
                again=await client.call_tool('save_athlete_feedback',{'envelope':envelope})
                self.assertEqual(again.structured_content,result.structured_content)
                profile=await client.call_tool('get_course_profile',{'course_version_id':'native-course','limit':1,'cursor':1})
                self.assertNotIn('"lat"',json.dumps(profile.structured_content))
                health=await client.call_tool('get_coaching_health',{})
                self.assertTrue(health.structured_content['value']['budget']['configured'])
                denied=await client.call_tool('apply_proposal',{})
                self.assertTrue(denied.is_error)
        asyncio.run(check())
        visible=self.runtime.query(lambda svc:svc.query('get',self.principal,kind='report',entity_id='relay-report'))
        self.assertEqual(visible['value']['payload']['comment'],'Explicit relay feedback')
        for operation in ('apply_proposal','request_review','import_course','request_elevation'):
            body=json.dumps({'kind':'command','operation':operation,'data':{}}).encode()
            result=router.handle('POST','/coach-chat/v2',{'Host':origin.split('//')[1],
                'Authorization':'Bearer '+token,'Content-Type':'application/json'},body)
            self.assertEqual(result.status,403)
        reused=router.handle('POST','/coach-chat/v2',{'Host':origin.split('//')[1],
            'Authorization':'Bearer '+self.auth.session.session_id,'Content-Type':'application/json'},b'{}')
        self.assertEqual(reused.status,401)

    def test_http_long_work_is_durably_admitted_and_idempotent(self):
        from multisport_coach.host_jobs import HostJobs
        jobs=HostJobs(self.runtime,host_id='queue-test')
        self.router.jobs=jobs
        jobs.sync=lambda *a,**kw:self.fail('HTTP must not execute a source worker')
        body=json.dumps({'request_id':'explicit-sync','account_id':'account'}).encode()
        response,first=self.request('POST','/api/source/sync',body)
        self.assertEqual(response.status,202)
        self.assertEqual(first['state'],'queued')
        response,replay=self.request('POST','/api/source/sync',body)
        self.assertEqual(first,replay)
        _,saved=self.request('GET','/api/host/job?job_id='+first['job_id'])
        self.assertEqual(saved['state'],'queued')
        response,_=self.request('POST','/api/source/sync',json.dumps({'request_id':'explicit-sync','account_id':'changed'}).encode())
        self.assertEqual(response.status,409)

    def test_private_credentials_never_enter_receipts_or_saved_reads(self):
        from multisport_coach.host_secrets import PrivateSecretStore
        self.router.secret_store=PrivateSecretStore(Path(self.temp.name)/'secrets')
        secret='synthetic-private-key-should-never-be-returned'
        response,written=self.request('POST','/api/settings/credential',json.dumps({'slot':'provider.openai','value':secret}).encode())
        self.assertEqual(response.status,200)
        self.assertNotIn(secret,json.dumps(written))
        _,status=self.request('GET','/api/settings/credentials')
        self.assertTrue(status['value']['provider.openai']['configured'])
        with self.db.read() as tx:
            rows=tx.connection.execute('SELECT payload FROM revisions').fetchall()
            receipts=tx.connection.execute('SELECT result FROM command_receipts').fetchall()
        self.assertNotIn(secret,repr([tuple(row) for row in rows+receipts]))


    def test_offline_listener_exemption_rejects_other_ports_and_addresses(self):
        server=make_http_server(self.router)
        self.addCleanup(server.server_close)
        original=socket.create_connection
        with listener_connections(server):
            for address in (('127.0.0.1',server.server_address[1]+1),('192.0.2.1',server.server_address[1])):
                with self.assertRaises(RuntimeError):
                    socket.create_connection(address,timeout=.1)
        self.assertIs(socket.create_connection,original)


    def test_connector_reports_legacy_or_missing_v2_bridge_without_secret_leak(self):
        from multisport_coach.canonical_relay import CanonicalRelay
        from multisport_coach.domain import DomainError
        from unittest.mock import Mock
        class LegacyResponse:
            status_code=404
            headers={}
            closed=False
            def __enter__(self):
                return self
            def __exit__(self,*args):
                self.closed=True
        response=LegacyResponse()
        session=Mock()
        session.post.return_value=response
        token='private-connector-token-'+'z'*40
        relay=CanonicalRelay('http://127.0.0.1:1',token,session=session)
        with self.assertRaises(DomainError) as caught:
            relay.check_protocol()
        self.assertEqual(caught.exception.code,'unsupported_version')
        self.assertIn('coach-mcp-v2',caught.exception.message)
        self.assertNotIn(token,caught.exception.message)
        self.assertTrue(response.closed)
        self.assertFalse(session.post.call_args.kwargs['allow_redirects'])
        self.assertFalse(session.trust_env)


    def test_browser_bootstrap_and_native_header_bounds(self):
        server=make_http_server(self.router)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with listener_connections(server):
            connection=HTTPConnection(*server.server_address,timeout=5)
            self.addCleanup(connection.close)
            headers={'Host':'127.0.0.1:47100','Sec-Fetch-Mode':'navigate','Sec-Fetch-Dest':'document','Sec-Fetch-Site':'none'}
            connection.request('GET','/',headers=headers)
            response=connection.getresponse()
            self.assertEqual(response.status,200)
            cookie=response.getheader('Set-Cookie')
            self.assertIn('HttpOnly',cookie)
            self.assertIn('SameSite=Strict',cookie)
            self.assertIn('script-src',response.getheader('Content-Security-Policy'))
            self.assertIn(b'<html',response.read().lower())
            connection.request('GET','/api/session',headers={'Host':headers['Host'],'Cookie':cookie.split(';')[0]})
            response=connection.getresponse()
            self.assertEqual(response.status,200)
            self.assertEqual(json.loads(response.read())['csrf_token'],self.auth.session.csrf_token)
            connection.request('GET','/api/context',headers={**self.headers,'X-Oversized':'x'*17000})
            response=connection.getresponse()
            self.assertEqual(response.status,431)
            self.assertNotIn(b'xxxxx',response.read())
        rejected=self.router.handle('GET','/',{'Host':headers['Host'],'Origin':'https://other.invalid'})
        self.assertEqual(rejected.status,403)


if __name__=='__main__':
    unittest.main()
