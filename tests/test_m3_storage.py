from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import copy
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest

from multisport_coach.storage import Database, StorageError, Transaction, digest
from multisport_coach.storage.database import MIGRATIONS
from multisport_coach.storage.ingestion_repository import IngestionRepository


def detail(provider_id='opaque-1', account='account', *, sample_count=3, version='v1', source_hash='fixture-hash'):
    components = {name: {'availability': 'unknown', 'source': 'garmin_activity_fit', 'missing_reason': 'not supplied', 'units': {}, 'field_coverage': {}} for name in ('samples', 'laps', 'split_groups', 'zones')}
    if sample_count:
        components['samples'] = {'availability': 'available', 'source': 'garmin_activity_fit', 'units': {'elapsed_seconds': 'seconds', 'distance_m': 'metres', 'heart_rate_bpm': 'bpm'}, 'field_coverage': {}}
    return {'schema_version': 1, 'source_identity': {'provider': 'garmin', 'account_scope': account, 'source_activity_id': provider_id, 'source': 'garmin_personal', 'metrics_source': 'garmin_personal', 'stream_source': 'garmin_activity_fit'}, 'source_hash': source_hash, 'normalizer_version': version, 'components': components, 'samples': [{'elapsed_seconds': index * 30, 'distance_m': 0 if index == 0 else None, 'heart_rate_bpm': None} for index in range(sample_count)], 'laps': [], 'split_groups': [], 'zone_snapshots': [], 'zone_durations': [], 'relationships': [{'kind': 'parent', 'index': 0, 'availability': 'partial'}], 'metadata': {'bucket_seconds': 30, 'recorded_at': '2026-12-01T00:00:00Z', 'source_format': 'FIT'}}


class IngestionStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'canonical.sqlite'
        self.db = Database(self.path)
        self.db.initialize()
        self.lease = self.db.acquire_lease('worker', now=1000, ttl=10000)
        self.repo = IngestionRepository(self.db)
        with self.db.transaction(self.lease, now=1000) as tx:
            self.repo.register_account(tx, 'athlete', 'account', 'garmin')
        self.repo.create_run(self.lease, 'account', 'run', deadline=5000, now=1000)

    def tearDown(self):
        self.temp.cleanup()

    def summary(self, provider_id='opaque-1', *, page='page-1', changed=False, history=False, version='v1'):
        with self.db.transaction(self.lease, now=1001) as tx:
            result = self.repo.commit_summary_page(tx, 'account', 'run', page, [{'source_activity_id': provider_id, 'payload': {'source': 'garmin_personal', 'metrics_source': 'garmin_personal', 'sport': 'running', 'distance_m': 1200 if changed else None}}], None, history=history, normalizer_version=version)
            return result['activities'][0]

    def claim(self, *, now=1002):
        return self.repo.claim_detail(self.lease, 'account', 'fetcher', 'run', now=now)

    def test_frozen_m2_schema_upgrade_preserves_actual_state_and_rejects_newer(self):
        self.assertEqual(digest(list(MIGRATIONS[0][1])), '71e880692c9804183dc1fea66b3203ea78fd12dbdc570f59a33fd49856c9ef31')
        old = Path(self.temp.name) / 'm2.sqlite'
        Database(old).initialize(MIGRATIONS[:1])
        with closing(sqlite3.connect(old, isolation_level=None)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('BEGIN IMMEDIATE')
            tx = Transaction(connection)
            tx.put('profile', 'p', 'a', {'unknown': None, 'zero': 0}, 0)
            tx.put('profile', 'p', 'a', {'unknown': None, 'zero': 0, 'corrected': True}, 1)
            tx.alias('legacy', 'old', 'profile', 'p')
            tx.command('scope', 'request', {'v': 1}, lambda: {'ok': True})
            tx.enqueue_projection('fixture', {'profile:p': 2}, {'preserved': True})
            connection.execute("INSERT INTO workspace_owner VALUES(1,'m2-owner',7,2000)")
            connection.commit()
            before = {table: [tuple(row) for row in connection.execute('SELECT * FROM ' + table)] for table in ('entities', 'revisions', 'aliases', 'command_receipts', 'outbox', 'workspace_owner')}
        with self.assertRaises(StorageError):
            Database(old).acquire_lease('new', now=1000)
        Database(old).initialize()
        with Database(old).read() as tx:
            for table, expected in before.items():
                self.assertEqual([tuple(row) for row in tx.connection.execute('SELECT * FROM ' + table)], expected)
        with self.assertRaises(StorageError):
            Database(old).acquire_lease('new', now=1000)
        takeover = Database(old).acquire_lease('new', now=2001)
        self.assertEqual(takeover.token, 8)
        Database(old).initialize()

    def test_summary_checkpoint_replay_collision_rollback_and_material_noop(self):
        first = self.summary()
        with self.db.read() as tx:
            before = tx.collection_vector('athlete', {'activity', 'detail'})
        self.assertEqual(self.summary(), first)
        self.assertEqual(self.summary(page='new-poll'), first)
        with self.db.read() as tx:
            self.assertEqual(tx.collection_vector('athlete', {'activity', 'detail'}), before)
            self.assertEqual(tx.count('activity', 'athlete'), 1)
        with self.assertRaises(StorageError):
            self.summary(changed=True)
        with self.assertRaises(RuntimeError):
            with self.db.transaction(self.lease, now=1001) as tx:
                self.repo.commit_summary_page(tx, 'account', 'run', 'rollback', [{'source_activity_id': 'new', 'payload': {'source':'garmin_personal'}}], 'cursor')
                raise RuntimeError('crash before commit')
        with self.db.read() as tx:
            self.assertEqual(tx.count('activity', 'athlete'), 1)
            self.assertIsNone(tx.connection.execute("SELECT 1 FROM command_receipts WHERE request_id='rollback'").fetchone())

    def test_requests_count_auth_headers_hold_reservation_and_persist_pause_and_overrun(self):
        self.repo.reserve_request(self.lease, 'account', 'run', 'auth', now=1001, byte_estimate=100)
        replay = self.repo.reserve_request(self.lease, 'account', 'run', 'auth', now=1001, byte_estimate=100)
        self.assertTrue(replay['replayed'])
        self.repo.record_request(self.lease, 'account', 'run', 'auth', status=200, now=1002)
        with self.db.read() as tx:
            status = self.repo.status(tx, 'athlete', 'account')
            self.assertEqual(status['budgets'][0]['bytes_reserved'], 100)
            self.assertEqual(status['budgets'][0]['http_used'], 1)
        self.repo.record_request(self.lease, 'account', 'run', 'auth', bytes_received=20, status=429, retry_after=1500, complete=True, now=1003)
        self.repo.create_run(self.lease, 'account', 'new-run', deadline=5000, now=1004)
        with self.assertRaises(StorageError) as raised:
            self.repo.reserve_request(self.lease, 'account', 'new-run', 'retry', now=1004)
        self.assertEqual(raised.exception.code, 'retry_wait')
        with self.db.transaction(self.lease, now=1004) as tx:
            self.repo.resume_account(tx, 'account')
        self.repo.create_run(self.lease, 'account', 'tiny', deadline=1600, byte_limit=10, now=1505)
        self.repo.reserve_request(self.lease, 'account', 'tiny', 'body', now=1505, byte_estimate=5)
        with self.assertRaises(StorageError):
            self.repo.record_request(self.lease, 'account', 'tiny', 'body', bytes_received=12, status=401, auth_failed=True, aborted=True, now=1700)
        with self.db.read() as tx:
            status = self.repo.status(tx, 'athlete', 'account')
            self.assertEqual(status['auth_state'], 'paused')
            tiny = next(run for run in status['budgets'] if run['run_id'] == 'tiny')
            self.assertEqual(tiny['bytes_used'], 12)
            self.assertEqual(tiny['bytes_reserved'], 0)

    def test_job_heartbeat_takeover_stale_commit_and_run_activity_limit(self):
        self.summary()
        old = self.claim()
        self.assertEqual(self.repo.heartbeat_detail(self.lease, old, now=1100).token, old.token)
        self.assertIsNone(self.claim(now=1200))
        new = self.claim(now=1500)
        self.assertGreater(new.token, old.token)
        with self.assertRaises(StorageError):
            self.repo.commit_detail(self.lease, old, 1, detail(), now=1501)
        self.repo.fail_detail(self.lease, new, 'retryable', next_at=1700, now=1501)
        self.assertIsNone(self.claim(now=1600))
        resumed = self.claim(now=1701)
        self.assertEqual(resumed.token, 3)
        self.assertEqual(resumed.attempt_count, 1)

    def test_detail_idempotence_immutable_indexed_pages_and_old_good_after_failure(self):
        activity = self.summary()
        claim = self.claim()
        normalized = detail(sample_count=401)
        stored = self.repo.commit_detail(self.lease, claim, 1, normalized, now=1003)
        self.assertEqual(self.repo.commit_detail(self.lease, claim, 1, normalized, now=1004), stored)
        with self.db.read() as tx:
            before = tx.collection_vector('athlete', {'activity', 'detail'})
            first = self.repo.page_detail(tx, 'athlete', stored['detail_set_id'], 'samples', limit=200)
            second = self.repo.page_detail(tx, 'athlete', stored['detail_set_id'], 'samples', first['next_index'], 200)
            third = self.repo.page_detail(tx, 'athlete', stored['detail_set_id'], 'samples', second['next_index'], 200)
            self.assertEqual(first['total'], 401)
            self.assertEqual([row['index'] for row in first['items'] + second['items'] + third['items']], list(range(401)))
            self.assertEqual(first['items'][0]['distance_m'], 0)
            self.assertIsNone(first['items'][1]['distance_m'])
        self.repo.retry_detail(self.lease, 'account', claim.job_id, now=1004)
        refreshed = self.claim(now=1005)
        again = copy.deepcopy(normalized)
        again['metadata']['recorded_at'] = '2026-12-02T00:00:00Z'
        again['source_hash'] = 'new-transport-container-hash'
        self.assertEqual(self.repo.commit_detail(self.lease, refreshed, 1, again, now=1006)['detail_set_id'], stored['detail_set_id'])
        with self.db.read() as tx:
            self.assertEqual(tx.collection_vector('athlete', {'activity', 'detail'}), before)
        corrected = self.summary(page='correction', changed=True)
        next_claim = self.claim(now=1010)
        self.repo.fail_detail(self.lease, next_claim, 'invalid_payload', state='quarantined', now=1011)
        with self.db.read() as tx:
            self.assertEqual(self.repo.current_detail(tx, 'athlete', activity['activity_id'])['detail_set_id'], stored['detail_set_id'])
            self.assertEqual(self.repo.latest_activity_job(tx, 'athlete', activity['activity_id'])['state'], 'quarantined')
        with self.db.transaction(self.lease, now=1012) as tx:
            with self.assertRaises(sqlite3.IntegrityError):
                tx.connection.execute('DELETE FROM detail_samples')

    def test_history_cursor_resumes_across_run_attempts_and_rejects_stale_page(self):
        scope = 'history:2026-01-01:2026-12-01'
        with self.db.transaction(self.lease, now=1001) as tx:
            self.repo.commit_summary_page(tx, 'account', 'run', 'page-0', [{'source_activity_id':'first','payload':{'source':'garmin_personal'}}], 'next-1', history=True, scope_id=scope, expected_cursor=None)
        self.repo.create_run(self.lease, 'account', 'run-2', deadline=5000, now=1002)
        with self.db.transaction(self.lease, now=1002) as tx:
            checkpoint = self.repo.discovery_checkpoint(tx, 'account', scope)
            self.assertEqual(checkpoint['cursor'], 'next-1')
            self.repo.commit_summary_page(tx, 'account', 'run-2', 'page-1', [{'source_activity_id':'second','payload':{'source':'garmin_personal'}}], None, history=True, scope_id=scope, expected_cursor='next-1')
            self.assertEqual(self.repo.discovery_checkpoint(tx, 'account', scope)['last_run_id'], 'run-2')
            with self.assertRaises(StorageError):
                self.repo.commit_summary_page(tx, 'account', 'run-2', 'stale', [], 'wrong', history=True, scope_id=scope, expected_cursor='next-1')
            self.assertIsNone(self.repo.discovery_checkpoint(tx, 'account', scope)['cursor'])
            self.assertEqual(tx.count('activity', 'athlete'), 2)

    def test_request_caps_distinct_activity_budget_and_permission_pause(self):
        self.repo.create_run(self.lease, 'account', 'small', deadline=5000, http_limit=1, byte_limit=100, activity_limit=1, now=1001)
        self.repo.reserve_request(self.lease, 'account', 'small', 'request', byte_estimate=100, now=1001)
        with self.assertRaises(StorageError):
            self.repo.reserve_request(self.lease, 'account', 'small', 'competing', now=1002)
        self.repo.record_request(self.lease, 'account', 'small', 'request', status=401, complete=True, now=1002)
        with self.db.read() as tx:
            self.assertEqual(self.repo.status(tx, 'athlete', 'account')['auth_state'], 'ready')
        self.summary()
        self.summary(provider_id='second', page='second')
        claim = self.repo.claim_detail(self.lease, 'account', 'small-worker', 'small', now=1003)
        self.repo.fail_detail(self.lease, claim, 'finished', state='cancelled', now=1004)
        with self.assertRaises(StorageError) as raised:
            self.repo.claim_detail(self.lease, 'account', 'small-worker', 'small', now=1005)
        self.assertEqual(raised.exception.code, 'budget_exhausted')
        self.repo.reserve_request(self.lease, 'account', 'run', 'forbidden', now=1006)
        self.repo.record_request(self.lease, 'account', 'run', 'forbidden', status=403, complete=True, now=1007)
        with self.db.read() as tx:
            status = self.repo.status(tx, 'athlete', 'account')
            self.assertEqual(status['source_state'], 'permission_denied')
            self.assertEqual(status['auth_state'], 'ready')
        with self.assertRaises(StorageError) as raised:
            self.repo.reserve_request(self.lease, 'account', 'run', 'cannot-dispatch', now=1008)
        self.assertEqual(raised.exception.details['reason'], 'permission_denied')

    def test_parser_version_and_true_correction_advance_evidence_but_old_page_stays_fixed(self):
        activity = self.summary()
        claim = self.claim()
        original = self.repo.commit_detail(self.lease, claim, 1, detail(), now=1003)
        with self.db.transaction(self.lease, now=1004) as tx:
            self.repo.enqueue_detail(tx, 'account', activity['activity_id'], 'opaque-1', 1, normalizer_version='v2')
        next_claim = self.claim(now=1005)
        revised = detail(version='v2', source_hash='corrected')
        revised['samples'][1]['distance_m'] = 100
        revised['zone_snapshots'] = [{'scope':'activity_recorded','source':'garmin_activity_fit','unit':'bpm','boundaries':[{'zone':1,'min_bpm':90,'max_bpm':130}]}]
        revised['components']['zones']['availability'] = 'available'
        new = self.repo.commit_detail(self.lease, next_claim, 1, revised, now=1006)
        self.assertNotEqual(new['detail_set_id'], original['detail_set_id'])
        self.assertEqual(new['revision'], 2)
        with self.db.read() as tx:
            old_page = self.repo.page_detail(tx, 'athlete', original['detail_set_id'], 'samples')
            self.assertIsNone(old_page['items'][1]['distance_m'])
            self.assertEqual(self.repo.current_detail(tx, 'athlete', activity['activity_id'])['zone_snapshots'][0]['scope'], 'activity_recorded')
            self.assertEqual(tx.collection_vector('athlete', {'detail'})['collection:detail'], 2)

    def test_transient_failure_cap_survives_restart_and_auth_recovery_preserves_history(self):
        activity = self.summary()
        claim = self.claim()
        self.repo.fail_detail(self.lease, claim, 'budget_exhausted', next_at=1003, now=1002)
        for failure in range(4):
            self.repo = IngestionRepository(Database(self.path))
            claim = self.claim(now=1010 + failure * 2)
            self.assertEqual(claim.failure_count, failure)
            self.assertEqual(claim.attempt_count, failure + 1)
            self.repo.fail_detail(self.lease, claim, 'source_timeout', next_at=1011 + failure * 2, transient_failure=True, now=1010 + failure * 2)
        with self.db.read() as tx:
            job = self.repo.get_job(tx, 'athlete', activity['job_id'])
            self.assertEqual(job['state'], 'failed_terminal')
            self.assertEqual(job['failure_count'], 4)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM detail_attempts WHERE job_id=?', (activity['job_id'],)).fetchone()[0], 5)
        self.repo.retry_detail(self.lease, 'account', activity['job_id'], now=1100)
        claim = self.claim(now=1101)
        self.repo.fail_detail(self.lease, claim, 'key_rejected', state='blocked_auth', now=1102)
        self.summary(provider_id='cooldown', page='cooldown')
        with self.db.transaction(self.lease, now=1103) as tx:
            tx.connection.execute("UPDATE detail_jobs SET state='retry_wait',next_at=4000 WHERE provider_id='cooldown'")
            tx.connection.execute('UPDATE ingest_accounts SET auth_paused=1 WHERE account_id=?', ('account',))
        self.repo.create_run(self.lease, 'account', 'after-auth-failure', deadline=5000, now=1104)
        with self.assertRaises(StorageError):
            self.repo.claim_detail(self.lease, 'account', 'new', 'after-auth-failure', now=1105)
        with self.db.transaction(self.lease, now=1106) as tx:
            self.repo.resume_account(tx, 'account')
            job = self.repo.get_job(tx, 'athlete', activity['job_id'])
            self.assertEqual(job['state'], 'queued')
            self.assertEqual(job['failure_count'], 4)
            cooldown = tx.connection.execute("SELECT state,next_at FROM detail_jobs WHERE provider_id='cooldown'").fetchone()
            self.assertEqual(tuple(cooldown), ('retry_wait', 4000))
        self.assertEqual(self.claim(now=1107).failure_count, 4)

    def test_duplicate_boundary_samples_and_same_fit_corrected_context_are_indexed(self):
        activity = self.summary()
        normalized = detail(sample_count=0)
        normalized['samples'] = [{'elapsed_seconds':30,'source_index':index,'association':'unassociated_boundary','source_session_index':None,'heart_rate_bpm':130+index} for index in (2,3)]
        normalized['components']['samples']['availability'] = 'partial'
        stored = self.repo.commit_detail(self.lease, self.claim(), 1, normalized, now=1003)
        with self.db.read() as tx:
            page = self.repo.page_detail(tx, 'athlete', stored['detail_set_id'], 'samples', limit=1)
            next_page = self.repo.page_detail(tx, 'athlete', stored['detail_set_id'], 'samples', after_index=page['next_index'], limit=1)
            self.assertEqual([page['items'][0]['source_index'], next_page['items'][0]['source_index']], [2,3])
        self.repo.retry_detail(self.lease, 'account', activity['job_id'], now=1004)
        corrected = copy.deepcopy(normalized)
        corrected['zone_snapshots'] = [{'scope':'garmin_current_at_sync','source':'garmin_current','unit':'bpm','captured_at':'2026-12-01T10:00:00Z','boundaries':[{'zone':1,'min_bpm':90,'max_bpm':140}]}]
        corrected['components']['zones']['availability'] = 'available'
        newer = self.repo.commit_detail(self.lease, self.claim(now=1005), 1, corrected, now=1006)
        self.assertEqual(newer['source_hash'], stored['source_hash'])
        self.assertNotEqual(newer['detail_set_id'], stored['detail_set_id'])
        self.repo.retry_detail(self.lease, 'account', activity['job_id'], now=1007)
        # Reverting to historical normalized content reuses its immutable identity safely.
        reverted = self.repo.commit_detail(self.lease, self.claim(now=1008), 1, normalized, now=1009)
        self.assertEqual(reverted['detail_set_id'], stored['detail_set_id'])
        with self.db.read() as tx:
            self.assertEqual(tx.collection_vector('athlete', {'detail'})['collection:detail'], 3)

    def test_verified_binding_is_private_and_never_automatically_replaced(self):
        with self.db.transaction(self.lease, now=1001) as tx:
            self.repo.reconcile_account_binding(tx, 'account', expected_fingerprint=None, expected_base_url=None, binding_fingerprint='private-host-fingerprint', base_url='https://source.invalid/region-a')
            self.assertTrue(self.repo.verify_binding(tx, 'account', 'private-host-fingerprint', 'https://source.invalid/region-a'))
            with self.assertRaises(StorageError):
                self.repo.verify_binding(tx, 'account', 'different-key', 'https://source.invalid/region-a')
            with self.assertRaises(StorageError):
                self.repo.verify_binding(tx, 'account', 'private-host-fingerprint', 'https://source.invalid/region-b')
            with self.assertRaises(StorageError):
                self.repo.register_account(tx, 'athlete', 'account', 'garmin', binding_fingerprint='different-key', base_url='https://source.invalid/region-b')
            status = self.repo.status(tx, 'athlete', 'account')
            self.assertNotIn('private-host-fingerprint', str(status))
            self.assertNotIn('binding_fingerprint', str(status))

    def test_independent_connections_admit_one_request_and_one_live_account_claim(self):
        self.repo.create_run(self.lease, 'account', 'racing', deadline=5000, http_limit=1, now=1001)
        def reserve(index):
            repository = IngestionRepository(Database(self.path))
            try:
                repository.reserve_request(self.lease, 'account', 'racing', 'race-' + str(index), now=1002)
                return 'admitted'
            except StorageError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, range(2)))
        self.assertEqual(sorted(results), ['admitted', 'budget_exhausted'])
        self.summary()
        self.summary(provider_id='other', page='other')
        def claim(index):
            return IngestionRepository(Database(self.path)).claim_detail(self.lease, 'account', 'worker-' + str(index), 'run', now=1003)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(claim, range(2)))
        self.assertEqual(sum(value is not None for value in claims), 1)
        with self.db.read() as tx:
            row = tx.connection.execute("SELECT http_used FROM ingest_runs WHERE run_id='racing'").fetchone()
            self.assertEqual(row['http_used'], 1)
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM detail_attempts WHERE state='running'").fetchone()[0], 1)

    def test_auth_recovery_does_not_clear_independent_account_retry_after(self):
        self.summary()
        claim = self.claim()
        self.repo.fail_detail(self.lease, claim, 'key_rejected', state='blocked_auth', now=1003)
        with self.db.transaction(self.lease, now=1004) as tx:
            tx.connection.execute('UPDATE ingest_accounts SET auth_paused=1,not_before=2000 WHERE account_id=?', ('account',))
            self.repo.resume_account(tx, 'account')
            status = self.repo.status(tx, 'athlete', 'account')
            self.assertEqual(status['auth_state'], 'ready')
            self.assertEqual(status['retry_at'], 2000)
        with self.assertRaises(StorageError) as raised:
            self.repo.reserve_request(self.lease, 'account', 'run', 'early-after-recovery', now=1005)
        self.assertEqual(raised.exception.code, 'retry_wait')

    def test_discovery_jobs_are_independent_by_scope_and_no_placeholder_for_unused_run(self):
        scopes = [('summary:fixture', False), ('history:2026-01-01:2026-12-01', True), ('history-verify:2026-01-01:2026-12-01', True)]
        with self.db.transaction(self.lease, now=1001) as tx:
            for index, (scope, history) in enumerate(scopes):
                self.repo.commit_summary_page(tx, 'account', 'run', str(index), [], None, history=history, scope_id=scope)
            status = self.repo.status(tx, 'athlete', 'account')
            self.assertEqual([row['phase'] for row in status['summary']['runs']], ['summary_discovery'])
            self.assertEqual({row['phase'] for row in status['history']['runs']}, {'history_enumeration', 'history_identity_verification'})
            self.assertTrue(all(row['state'] == 'succeeded' for row in status['summary']['runs'] + status['history']['runs']))
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM discovery_jobs').fetchone()[0], 3)
        self.repo.create_run(self.lease, 'account', 'unused-run', deadline=5000, now=1002)
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM discovery_jobs').fetchone()[0], 3)
        job_id = self.repo.begin_discovery(self.lease, 'account', 'unused-run', 'summary:new', now=1003)
        self.repo.fail_discovery(self.lease, 'account', 'unused-run', 'summary:new', 'source_timeout', now=1004)
        with self.db.read() as tx:
            self.assertEqual(self.repo.get_job(tx, 'athlete', job_id)['state'], 'retry_wait')
            self.assertEqual(self.repo.status(tx, 'athlete', 'account')['summary']['runs'][0]['scope_id'], 'summary:new')

    def test_tenant_source_collision_and_fair_old_history_selection(self):
        self.summary(provider_id='old', page='old', history=True)
        with self.db.transaction(self.lease, now=1001) as tx:
            tx.connection.execute("UPDATE detail_jobs SET created_at=1 WHERE provider_id='old'")
        for index in range(5):
            self.summary(provider_id='new-' + str(index), page='new-' + str(index))
        with self.db.transaction(self.lease, now=1001) as tx:
            tx.connection.execute('UPDATE detail_jobs SET priority=10 WHERE history=0')
            self.repo.register_account(tx, 'another-athlete', 'another-account', 'garmin')
        self.repo.create_run(self.lease, 'another-account', 'run', deadline=5000, now=1001)
        with self.db.transaction(self.lease, now=1001) as tx:
            second = self.repo.commit_summary_page(tx, 'another-account', 'run', 'page', [{'source_activity_id': 'old', 'payload': {'source':'garmin_personal'}}], None)['activities'][0]
            with self.assertRaises(StorageError):
                self.repo.resolve_activity(tx, 'athlete', activity_id=second['activity_id'])
        selected = []
        for index in range(5):
            claim = self.claim(now=1010 + index)
            selected.append(claim.provider_id)
            self.repo.fail_detail(self.lease, claim, 'done', state='cancelled', now=1010 + index)
        self.assertEqual(selected[-1], 'old')


if __name__ == '__main__':
    unittest.main()
