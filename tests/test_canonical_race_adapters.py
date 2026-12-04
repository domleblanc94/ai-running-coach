"""M6 synthetic adapter boundaries; every transport is mocked and private."""
import copy
from datetime import datetime, timezone
import io
import json
import unittest
from multisport_coach.race_course import parse_course, course_summary, normalized_course_bytes
from multisport_coach.elevation_worker import enrich_course
from multisport_coach.export_service import export_course


def route(heights=(None, None, None), *, split=False):
    points = ['<trkpt lat="0" lon="' + str(i * .002) + '">' +
              ('' if h is None else '<ele>' + str(h) + '</ele>') + '</trkpt>'
              for i, h in enumerate(heights)]
    body = '</trkseg><trkseg>'.join((''.join(points[:2]), ''.join(points[2:]))) if split else ''.join(points)
    return parse_course(('<gpx><trk><trkseg>' + body + '</trkseg></trk></gpx>').encode())


class Response(io.BytesIO):
    def __init__(self, data, status=200, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


class ElevationAdapterTests(unittest.TestCase):
    def run_lookup(self, original, response=None, **kwargs):
        responses = []
        checkpoints = []
        def transport(locations, timeout, *, allow_redirects):
            self.assertFalse(allow_redirects)
            self.assertGreater(timeout, 0)
            self.assertTrue(checkpoints)
            self.assertEqual(checkpoints[-1]['request_state'], 'reserved')
            result = response or Response(json.dumps({'elevation': [100] * len(locations)}).encode())
            responses.append(result)
            return result
        result = enrich_course(original, transport=transport, clock=kwargs.pop('clock', lambda: 1000),
                               save_checkpoint=lambda cp: checkpoints.append(copy.deepcopy(cp)), **kwargs)
        self.assertTrue(all(item.closed for item in responses))
        return result, checkpoints

    def test_complete_offline_and_private_summary(self):
        original = route((0, 12, 0))
        def forbidden(*a, **kw):
            self.fail('Complete upload must remain offline')
        result = enrich_course(original, transport=forbidden, clock=lambda: 1000, save_checkpoint=forbidden)
        self.assertEqual(result['route'], original)
        summary = course_summary(original)
        self.assertNotIn('points', summary)
        self.assertNotIn('preview', summary)
        self.assertNotIn('lat', json.dumps(summary))
        self.assertEqual(json.loads(normalized_course_bytes(original)), original)

    def test_missing_preserves_known_zero_and_provenance(self):
        original = route((0, None, 50))
        before = copy.deepcopy(original)
        result, checkpoints = self.run_lookup(original)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(original, before)
        self.assertEqual([p['elevation_m'] for p in result['route']['points']], [0, 100, 50])
        self.assertEqual(result['route']['elevation_enrichment']['source_route_hash'], original['route_hash'])
        self.assertIn('licence_url', result['route']['summary']['elevation_source'])
        self.assertEqual(result['checkpoint']['request_count'], 1)
        self.assertGreater(result['checkpoint']['decoded_bytes'], 0)
        self.assertNotIn('lat', json.dumps(checkpoints))

    def test_null_dem_partial_and_no_cross_segment_fill(self):
        original = route((None, None, None, None), split=True)
        result, _ = self.run_lookup(original, Response(b'{"elevation":[20,20,null,null]}'))
        self.assertEqual(result['state'], 'partial')
        self.assertEqual([p['elevation_m'] for p in result['route']['points']], [20,20,None,None])
        self.assertIsNone(result['route']['summary']['ascent_m'])
        self.assertTrue(result['route']['summary']['discontinuities'])

    def test_429_pause_restart_and_bounded_cost(self):
        original = route()
        first, _ = self.run_lookup(original, Response(b'', 429, {'Retry-After': '10'}))
        self.assertEqual(first['state'], 'retryable')
        self.assertEqual(first['checkpoint']['not_before'], 1010)
        early, _ = self.run_lookup(original, checkpoint=first['checkpoint'])
        self.assertEqual(early['checkpoint']['request_count'], 1)
        result, _ = self.run_lookup(original, checkpoint=first['checkpoint'], clock=lambda: 1010)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['checkpoint']['request_count'], 2)
        self.assertEqual(result['checkpoint']['retries'], 1)

    def test_body_size_encoding_redirect_and_invalid_json_close(self):
        for response, error in [(Response(b'x' * 40), 'elevation_response_too_large'),
                                (Response(b'', 302), 'elevation_redirect_rejected'),
                                (Response(b'', headers={'Content-Encoding':'gzip'}), 'elevation_encoding_rejected'),
                                (Response(b'{'), 'elevation_invalid_response')]:
            with self.subTest(error=error):
                result, _ = self.run_lookup(route(), response, policy={'max_response_bytes': 32})
                self.assertEqual(result['state'], 'failed')
                self.assertEqual(result['error_code'], error)

    def test_deadline_persists_across_restart_and_blocks_request(self):
        first, _ = self.run_lookup(route(), Response(b'', 503))
        result, _ = self.run_lookup(route(), checkpoint=first['checkpoint'], clock=lambda: 1056)
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['error_code'], 'elevation_deadline')
        self.assertEqual(result['checkpoint']['request_count'], 1)

    def test_checkpoint_write_failure_prevents_network(self):
        calls = []
        def fail(cp):
            raise RuntimeError('synthetic storage failure')
        with self.assertRaises(RuntimeError):
            enrich_course(route(), transport=lambda *a, **kw: calls.append(1), clock=lambda: 1000, save_checkpoint=fail)
        self.assertEqual(calls, [])

    def test_export_deterministic_and_truthful(self):
        original = route((0, 10, 0))
        when = datetime(2026, 12, 4, tzinfo=timezone.utc)
        first = export_course(original, 'fit', created_at=when)
        self.assertEqual(first, export_course(original, 'fit', created_at=when))
        self.assertEqual(first['timing'], 'untimed')
        self.assertIn('native PacePro', first['limitations'])
        self.assertIn(b'<gpx', export_course(original, 'gpx')['data'])
        with self.assertRaises(ValueError):
            export_course(original, 'fit')
        with self.assertRaises(ValueError):
            export_course(route(), 'fit', created_at=when, strategy={'sections': []})
        with self.assertRaises(ValueError):
            export_course(route((0, 0, 0, 0), split=True), 'fit', created_at=when)

class PersistedElevationWorkerTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from multisport_coach.storage import Database
        from multisport_coach.storage.race_repository import RaceRepository
        from multisport_coach.domain import Principal
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / 'db.sqlite')
        self.db.initialize()
        self.lease = self.db.acquire_lease('race-test', now=1000, ttl=1000)
        self.repo = RaceRepository(self.db)
        self.service = SimpleNamespace(database=self.db, lease=self.lease, _race_repo=lambda: self.repo)
        self.principal = Principal('local', 'test', 'athlete')
        self.original = route((0,) + tuple(None for _ in range(249)))
        with self.db.transaction(self.lease, now=1000) as tx:
            tx.put('event', 'event', 'athlete', {'sport': 'running'}, 0)
            self.repo.add_course_version(tx, 'athlete', 'event', 'course', 'original', self.original, course_summary(self.original))
            self.repo.request_elevation(tx, 'athlete', 'original', 'job')

    def test_restart_reuses_saved_batches_and_receipts_balance(self):
        from multisport_coach.elevation_worker import RaceElevationWorker
        batches = []
        def transport(locations, timeout, *, allow_redirects):
            batches.append(copy.deepcopy(locations))
            if len(batches) == 2:
                return Response(b'', 503)
            return Response(json.dumps({'elevation': [23] * len(locations)}).encode())
        first = RaceElevationWorker(self.service, transport=transport, clock=lambda: 1000).process(self.principal, 'job')
        self.assertEqual(first['state'], 'retryable')
        self.assertEqual(len(first['checkpoint']['samples']), 100)
        with self.db.read() as tx:
            self.assertEqual(self.repo.selected_course(tx, 'athlete', 'event')['version_id'], 'original')
        second = RaceElevationWorker(self.service, transport=transport, clock=lambda: 1001).process(self.principal, 'job')
        self.assertEqual(second['state'], 'completed')
        self.assertEqual(second['checkpoint']['request_count'], 4)
        self.assertEqual(len(batches[0]), 100)
        self.assertEqual(batches[1], batches[2])
        self.assertNotEqual(batches[0], batches[2])
        with self.db.read() as tx:
            selected = self.repo.selected_course(tx, 'athlete', 'event', include_route=True)
            self.assertEqual(selected['parent_version_id'], 'original')
            self.assertEqual(selected['route']['summary']['missing_elevation_points'], 0)
            costs = tx.connection.execute('SELECT sum(request_count),sum(decoded_bytes) FROM race_elevation_requests').fetchone()
            self.assertEqual(tuple(costs), (second['checkpoint']['request_count'], second['checkpoint']['decoded_bytes']))
            self.assertEqual(tx.count('coaching_job', 'athlete'), 0)
        terminal = RaceElevationWorker(self.service, transport=lambda *a, **kw: self.fail('terminal request'), clock=lambda: 1002).process(self.principal, 'job')
        self.assertEqual(terminal['state'], 'completed')

    def test_stale_selected_course_blocks_all_network(self):
        from multisport_coach.elevation_worker import RaceElevationWorker
        from multisport_coach.storage import StorageError
        with self.db.transaction(self.lease, now=1000) as tx:
            self.repo.add_course_version(tx, 'athlete', 'event', 'course', 'replacement', route((0,0,0)), course_summary(route((0,0,0))), expected_revision=1)
        with self.assertRaises(StorageError) as caught:
            RaceElevationWorker(self.service, transport=lambda *a, **kw: self.fail('stale request'), clock=lambda: 1000).process(self.principal, 'job')
        self.assertEqual(caught.exception.code, 'stale_revision')


    def test_concurrent_worker_does_not_duplicate_live_admission(self):
        from multisport_coach.elevation_worker import RaceElevationWorker
        calls = []
        def transport(locations, timeout, *, allow_redirects):
            calls.append(1)
            nested = RaceElevationWorker(self.service,
                transport=lambda *a, **kw: self.fail('duplicate live request'), clock=lambda: 1000)
            self.assertEqual(nested.process(self.principal, 'job')['state'], 'running')
            return Response(json.dumps({'elevation': [23] * len(locations)}).encode())
        result = RaceElevationWorker(self.service, transport=transport, clock=lambda: 1000).process(self.principal, 'job')
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(len(calls), 3)


    def test_mcp_principal_cannot_dispatch_enrichment(self):
        from multisport_coach.elevation_worker import RaceElevationWorker
        from multisport_coach.domain import DomainError, Principal
        mcp = Principal('local', 'mcp', 'athlete', role='mcp')
        with self.assertRaises(DomainError) as caught:
            RaceElevationWorker(self.service, transport=lambda *a, **kw: self.fail('MCP request'), clock=lambda: 1000).process(mcp, 'job')
        self.assertEqual(caught.exception.code, 'forbidden')
        with self.db.read() as tx:
            self.assertEqual(self.repo.get_elevation_job(tx, 'athlete', 'job')['checkpoint']['request_count'], 0)

    def test_long_retry_after_never_retries_early(self):
        from multisport_coach.elevation_worker import RaceElevationWorker
        calls = []
        def transport(*a, **kw):
            calls.append(1)
            return Response(b'', 429, {'Retry-After': '9000'})
        result = RaceElevationWorker(self.service, transport=transport, clock=lambda: 1000).process(self.principal, 'job')
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['error_code'], 'elevation_deadline')
        RaceElevationWorker(self.service, transport=transport, clock=lambda: 1010).process(self.principal, 'job')
        self.assertEqual(len(calls), 1)


    def test_explicit_partial_retry_reconstructs_original_and_preserves_prior_heights(self):
        from multisport_coach.elevation_worker import RaceElevationWorker
        calls = []
        def initial(locations, timeout, *, allow_redirects):
            calls.append(1)
            values = [23] * len(locations) if len(calls) < 3 else [None] * len(locations)
            return Response(json.dumps({'elevation': values}).encode())
        first = RaceElevationWorker(self.service, transport=initial, clock=lambda: 1000).process(self.principal, 'job')
        self.assertEqual(first['state'], 'partial')
        with self.db.transaction(self.lease, now=1001) as tx:
            prior = self.repo.selected_course(tx, 'athlete', 'event', include_route=True)
            self.repo.request_elevation(tx, 'athlete', prior['version_id'], 'retry')
        calls.clear()
        def retry(locations, timeout, *, allow_redirects):
            calls.append(1)
            values = [99] * len(locations) if len(calls) < 3 else [44] * len(locations)
            return Response(json.dumps({'elevation': values}).encode())
        second = RaceElevationWorker(self.service, transport=retry, clock=lambda: 1001).process(self.principal, 'retry')
        self.assertEqual(second['state'], 'completed')
        with self.db.read() as tx:
            result = self.repo.selected_course(tx, 'athlete', 'event', include_route=True)
            self.assertEqual(result['parent_version_id'], prior['version_id'])
            self.assertEqual(result['route']['elevation_enrichment']['source_route_hash'], self.original['route_hash'])
            for old, new in zip(prior['route']['points'], result['route']['points']):
                if old['elevation_m'] is not None:
                    self.assertEqual(old['elevation_m'], new['elevation_m'])
            self.assertEqual(result['route']['points'][0]['elevation_m'], 0)
            self.assertEqual(result['route']['summary']['missing_elevation_points'], 0)


if __name__ == '__main__':
    unittest.main()
