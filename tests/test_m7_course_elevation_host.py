"""Explicit GPX import to durable keyless host work, with synthetic HTTP only."""
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from multisport_coach.domain import Principal
from multisport_coach.host_runtime import HostRuntime, initialize_workspace
from multisport_coach.host_jobs import HostJobs
from multisport_coach.host_transport import HTTPRouter, SessionAuthenticator, make_http_server
from multisport_coach.storage import Database
from test_m7_transport import listener_connections


class CourseElevationHostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / 'db.sqlite')
        initialize_workspace(self.db)
        self.principal = Principal('local', 'human', 'synthetic')
        self.calls = []
        self.secrets = []
        self.runtime = HostRuntime(self.db, secret_resolver=lambda ref: self.secrets.append(ref))
        self.runtime.__enter__()
        self.addCleanup(lambda: self.runtime.__exit__(None, None, None))
        self.jobs = HostJobs(self.runtime, host_id='native', elevation_transport_factory=self.factory)
        self.runtime.command(lambda svc: self.seed(svc))
        self.auth = SessionAuthenticator(self.principal)
        self.origin = 'http://127.0.0.1:47100'
        self.router = HTTPRouter(self.runtime, self.auth, origins={self.origin}, jobs=self.jobs)
        self.headers = {'Host': '127.0.0.1:47100', 'Cookie': self.auth.cookie_header(),
            'Origin': self.origin, 'X-CSRF-Token': self.auth.session.csrf_token}
        self.server = make_http_server(self.router)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.gpx = b'<gpx><trk><trkseg><trkpt lat="0" lon="0"/><trkpt lat="0" lon=".001"/><trkpt lat="0" lon=".002"/></trkseg></trk></gpx>'

    def seed(self, svc):
        with self.db.transaction(svc.lease) as tx:
            tx.put('event', 'event', self.principal.athlete_id, {'sport': 'running', 'date': '2027-05-01'}, 0)

    def factory(self, secret, context):
        self.assertIsNone(secret)
        def send(locations, timeout, allow_redirects=False):
            self.calls.append((locations, timeout, allow_redirects))
            response = io.BytesIO(json.dumps({'elevation': [100 + n for n in range(len(locations))]}).encode())
            response.status = 200
            response.headers = {}
            return response
        return send

    def request(self, method, path, data=None, media='application/json'):
        body = json.dumps(data).encode() if isinstance(data, dict) else data
        with listener_connections(self.server):
            conn = HTTPConnection(*self.server.server_address, timeout=5)
            try:
                conn.request(method, path, body=body, headers=dict(self.headers, **{'Content-Type': media}))
                response = conn.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, 200, result)
                return result
            finally:
                conn.close()

    def upload_import(self, *, lookup=True):
        artifact = self.request('POST', '/api/race/upload', self.gpx, 'application/gpx+xml')
        self.assertEqual(self.calls, [])
        envelope = {'api_version': 1, 'request_id': 'course-import',
            'expected_revisions': {'event:event': 1, 'course:course': 0},
            'payload': {'event_id': 'event', 'course_id': 'course', 'artifact_id': artifact['artifact_id']},
            'lookup_missing_elevation': lookup}
        result = self.request('POST', '/api/race/import', envelope)
        self.assertTrue(result['ok'], result)
        return envelope, result

    def effects(self):
        with self.db.read() as tx:
            return tx.list('host_effect_job', self.principal.athlete_id)

    def test_http_import_restart_worker_saved_profile_and_replay(self):
        envelope, imported = self.upload_import()
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.effects()), 1)
        self.request('GET', '/api/host/status')
        self.request('GET', '/api/context')
        self.assertEqual(self.calls, [])
        self.request('POST', '/api/race/import', envelope)
        self.assertEqual(len(self.effects()), 1)
        self.runtime.__exit__(None, None, None)
        self.runtime = HostRuntime(self.db, secret_resolver=lambda ref: self.secrets.append(ref))
        self.runtime.__enter__()
        self.jobs = HostJobs(self.runtime, host_id='native', elevation_transport_factory=self.factory)
        self.router.runtime, self.router.jobs = self.runtime, self.jobs
        self.assertEqual(self.jobs.run_next()['state'], 'succeeded')
        self.assertIsNone(self.jobs.run_next())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.secrets, [])
        with self.db.read() as tx:
            service = self.runtime.service_factory(self.db, self.runtime.lease)
            selected = service._race_repo().selected_course(tx, self.principal.athlete_id, 'event')
            self.assertEqual(selected['summary']['missing_elevation_points'], 0)
            config = self.jobs.configuration.get(tx, self.principal)['payload']
            self.assertTrue(config['elevation']['enabled'])
            self.assertNotIn('provider', config)
            self.assertNotIn('source', config)
        self.request('POST', '/api/race/import', envelope)
        self.assertEqual(len(self.effects()), 1)
        self.assertIsNone(self.jobs.run_next())
        self.assertEqual(len(self.calls), 1)

    def test_complete_gpx_never_queues_or_creates_host_configuration(self):
        self.gpx = self.gpx.replace(b'/>', b'><ele>100</ele></trkpt>')
        self.upload_import()
        self.assertEqual(self.effects(), [])
        self.assertIsNone(self.jobs.run_next())
        with self.db.read() as tx:
            self.assertIsNone(self.jobs.configuration.get(tx, self.principal))
        self.assertEqual(self.calls, [])

    def test_saved_disabled_lookup_is_respected(self):
        self.jobs.configure(self.principal, {'elevation': {'enabled': False}})
        self.upload_import()
        self.assertEqual(self.effects(), [])
        self.assertIsNone(self.jobs.run_next())
        self.assertEqual(self.calls, [])

    def test_explicit_upload_opt_out_is_respected(self):
        self.upload_import(lookup=False)
        self.assertEqual(self.effects(), [])
        self.assertIsNone(self.jobs.run_next())
        self.assertEqual(self.calls, [])

    def test_offline_import_saves_course_without_dispatch(self):
        (Path(self.temp.name) / '.offline').touch()
        self.upload_import()
        self.assertEqual(self.effects(), [])
        self.assertEqual(self.calls, [])

    def test_queue_admission_failure_preserves_import_success(self):
        with patch.object(self.jobs, 'enqueue_course_elevation', side_effect=RuntimeError('synthetic-private-response')):
            _, result = self.upload_import()
        self.assertEqual(result['value']['elevation_admission'], {'state': 'not_queued', 'code': 'unavailable'})
        self.assertNotIn('synthetic-private-response', json.dumps(result))
        with self.db.read() as tx:
            self.assertIsNotNone(self.runtime.service_factory(self.db, self.runtime.lease)._race_repo().selected_course(tx, self.principal.athlete_id, 'event'))

    def test_invalid_lookup_option_rejected_before_import(self):
        artifact = self.request('POST', '/api/race/upload', self.gpx, 'application/gpx+xml')
        envelope = {'api_version': 1, 'request_id': 'invalid-lookup', 'expected_revisions': {'event:event': 1, 'course:course': 0},
            'payload': {'event_id': 'event', 'course_id': 'course', 'artifact_id': artifact['artifact_id']}, 'lookup_missing_elevation': 'false'}
        response = self.router.handle('POST', '/api/race/import', dict(self.headers, **{'Content-Type': 'application/json'}), json.dumps(envelope).encode())
        self.assertEqual(response.status, 400)
        self.assertEqual(self.effects(), [])
