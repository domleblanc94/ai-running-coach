from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from multisport_coach.coaching_contracts import ModePolicy, seal_snapshot
from multisport_coach.storage import Database, StorageError, Transaction, canonical, digest
from multisport_coach.storage.database import MIGRATIONS
from multisport_coach.storage.coaching_repository import CoachingRepository, ReconciliationProof


def response(*, text='{}', usage=None, status=200, error=None, complete=True, retry_at=None):
    return {'phase': 'response_received', 'text': text, 'usage': usage, 'http_status': status, 'provider_request_id': 'synthetic-request', 'error_code': error, 'body_complete': complete, 'body_bytes': len(text.encode()) if text else 0, 'response_hash': 'source-response-hash', 'retry_at': retry_at, 'finish_reason': None}


def review(summary='Saved synthetic review'):
    return {'schema_version': 1, 'summary': summary, 'trajectory': 'insufficient_evidence', 'uncertainties': ['Fixture only'], 'changes': [], 'rationale': []}


class CoachingStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'canonical.sqlite'
        self.db = Database(self.path)
        self.db.initialize()
        self.now = datetime(2026, 12, 2, 12, tzinfo=timezone.utc).timestamp()
        self.lease = self.db.acquire_lease('writer', now=self.now, ttl=48 * 3600)
        self.repo = CoachingRepository(self.db)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.configure_policy(tx, daily_limit=5, run_limit=5)

    def snapshot(self, *, athlete='athlete', question='Review saved evidence', variant='base', as_of=None):
        return seal_snapshot({'schema_version': 1, 'installation_id': 'local', 'athlete_id': athlete, 'as_of': as_of or '2026-12-02T12:00:00Z', 'local_date': '2026-12-02', 'timezone': 'Europe/London', 'mode': 'advanced', 'versions': {key:'fixture-1' for key in ('compiler','prompt','review_schema','validator','model_policy')}, 'provider_identity': {'provider': 'openai', 'model': 'offline-model', 'config_hash': 'fixture-config', 'policy_version': 'fixture-policy'}, 'question': question, 'dependencies': {}, 'mandatory': {'fixture': variant, 'unknown': None, 'zero': 0}, 'optional': {}, 'selection': {}, 'coverage': {}, 'uncertainties': [], 'budget': dict(ModePolicy.for_mode('advanced').to_dict(), input_chars=10, input_bytes=10, estimated_input_tokens=10)})

    def job(self, *, variant='base', athlete='athlete', run='run', origin='interactive', trigger='manual', now=None, deadline=None):
        snapshot = self.snapshot(athlete=athlete, variant=variant)
        instant = self.now if now is None else now
        with self.db.transaction(self.lease, now=instant) as tx:
            self.repo.save_snapshot(tx, snapshot)
            return self.repo.admit(tx, athlete_id=athlete, operation='coaching_review', question=snapshot['question'], snapshot_id=snapshot['snapshot_id'], origin=origin, deadline=deadline or instant + 600, run_id=run, trigger=trigger, now=instant)

    def prepared(self, attempt, *, now=None):
        with self.db.read() as tx:
            job = self.repo.get_job(tx, attempt['athlete_id'], attempt['job_id'])
        body = '{"fixture":true}'
        value = {'codec_version': 'fixture-codec-1', 'config_hash': 'fixture-config', 'provider': 'openai', 'model': 'offline-model', 'body_json': body, 'body_hash': hashlib.sha256(body.encode()).hexdigest(), 'estimated_input_tokens': 10, 'estimator_method': 'fixture', 'estimator_version': '1', 'estimator_uncertainty': 'exact fixture', 'output_token_limit': 100, 'deadline': job['deadline']}
        self.repo.save_prepared(self.lease, attempt['attempt_id'], attempt['dispatch_token'], value, now=self.now if now is None else now)
        return value

    def dispatch(self, job=None, *, now=None):
        instant = self.now if now is None else now
        job = self.job() if job is None else job
        attempt = self.repo.reserve_attempt(self.lease, job['job_id'], now=instant)
        self.prepared(attempt, now=instant)
        self.repo.mark_dispatched(self.lease, attempt['attempt_id'], attempt['dispatch_token'], now=instant)
        return attempt

    def test_frozen_historical_schemas_upgrade_with_m3_evidence_preserved(self):
        self.assertEqual(digest(list(MIGRATIONS[0][1])), '71e880692c9804183dc1fea66b3203ea78fd12dbdc570f59a33fd49856c9ef31')
        self.assertEqual(digest(list(MIGRATIONS[1][1])), 'c8dcb20e43eee94f09891333307cd70ccf55439787bbec88a93b608a63b39759')
        old = Path(self.temp.name) / 'm3.sqlite'
        Database(old).initialize(MIGRATIONS[:2])
        with closing(sqlite3.connect(old, isolation_level=None)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('BEGIN')
            tx = Transaction(connection)
            tx.put('activity', 'activity', 'athlete', {'source': 'garmin_personal', 'distance_m': None}, 0)
            tx.alias('legacy_activity', 'legacy', 'activity', 'activity')
            tx.command('fixture', 'receipt', {}, lambda: {'preserved': True})
            tx.enqueue_projection('fixture', {'activity:activity': 1}, {'zero': 0})
            connection.execute("INSERT INTO ingest_accounts(account_id,athlete_id,provider) VALUES('account','athlete','garmin')")
            connection.execute("INSERT INTO detail_sets VALUES('detail','account','activity',1,1,'v1','source','content','{}',0)")
            connection.execute("INSERT INTO detail_samples VALUES('detail',0,0,'{\"distance_m\":0}')")
            connection.execute("INSERT INTO current_detail_sets VALUES('account','activity','detail')")
            connection.execute("INSERT INTO workspace_owner VALUES(1,'old-owner',7,9999999999)")
            connection.commit()
            before = {name: [tuple(row) for row in connection.execute('SELECT * FROM ' + name)] for name in ('entities', 'revisions', 'aliases', 'command_receipts', 'outbox', 'detail_sets', 'detail_samples', 'current_detail_sets', 'workspace_owner')}
        Database(old).initialize()
        Database(old).initialize()
        with Database(old).read() as tx:
            for table, expected in before.items():
                self.assertEqual([tuple(row) for row in tx.connection.execute('SELECT * FROM ' + table)], expected)

    def test_concurrent_daily_manual_race_share_installation_cap_and_coalesce(self):
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.configure_policy(tx, daily_limit=1, run_limit=5, expected_revision=1)
        jobs = [self.job(variant=trigger, trigger=trigger, run=trigger, origin='scheduled' if trigger == 'daily' else 'interactive') for trigger in ('daily', 'manual', 'race')]
        def reserve(job):
            try:
                return CoachingRepository(Database(self.path)).reserve_attempt(self.lease, job['job_id'], now=self.now)['phase']
            except StorageError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(reserve, jobs))
        self.assertEqual(results.count('reserved'), 1)
        self.assertEqual(results.count('budget_exhausted'), 2)
        first = self.job(variant='identical', run='first')
        second = self.job(variant='identical', run='second', trigger='race')
        self.assertEqual(first['job_id'], second['job_id'])
        with self.db.read() as tx:
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['used'], 1)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_attempts').fetchone()[0], 1)

    def test_utc_midnight_and_policy_change_reject_and_release_before_dispatch(self):
        midnight = datetime(2026, 12, 3, tzinfo=timezone.utc).timestamp()
        job = self.job(variant='midnight', now=midnight - 1, deadline=midnight + 120)
        attempt = self.repo.reserve_attempt(self.lease, job['job_id'], now=midnight - 1)
        self.prepared(attempt, now=midnight - 1)
        with self.assertRaises(StorageError) as raised:
            self.repo.mark_dispatched(self.lease, attempt['attempt_id'], attempt['dispatch_token'], now=midnight)
        self.assertEqual(raised.exception.details['reason'], 'dispatch_day_changed')
        with self.db.read() as tx:
            self.assertEqual(self.repo.budget_status(tx, utc_day='2026-12-02')['used'], 0)
        other = self.job(variant='policy')
        pending = self.repo.reserve_attempt(self.lease, other['job_id'], now=self.now)
        self.prepared(pending)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.configure_policy(tx, daily_limit=2, run_limit=2, expected_revision=1)
        with self.assertRaises(StorageError) as raised:
            self.repo.mark_dispatched(self.lease, pending['attempt_id'], pending['dispatch_token'], now=self.now)
        self.assertEqual(raised.exception.code, 'stale_revision')
        with self.db.read() as tx:
            self.assertEqual(self.repo.get_attempt(tx, 'athlete', pending['attempt_id'])['budget_state'], 'released')

    def test_fresh_dispatch_marker_and_exact_prepared_wire_are_single_use(self):
        job = self.job()
        attempt = self.repo.reserve_attempt(self.lease, job['job_id'], now=self.now)
        exact = self.prepared(attempt)
        self.repo.mark_dispatched(self.lease, attempt['attempt_id'], attempt['dispatch_token'], now=self.now)
        with self.assertRaises(StorageError):
            self.repo.mark_dispatched(self.lease, attempt['attempt_id'], attempt['dispatch_token'], now=self.now)
        with self.db.read() as tx:
            private = self.repo.get_attempt(tx, 'athlete', attempt['attempt_id'], private=True)
            public = self.repo.get_attempt(tx, 'athlete', attempt['attempt_id'])
            self.assertEqual(private['prepared'], exact)
            self.assertNotIn('prepared', public)
            self.assertNotIn('dispatch_token', public)

    def test_crash_recovery_releases_only_unmarked_and_fences_old_writer(self):
        before = self.repo.reserve_attempt(self.lease, self.job(variant='before')['job_id'], now=self.now)
        after = self.dispatch(self.job(variant='after'))
        self.assertEqual(self.repo.recover(self.lease, now=self.now), [])
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.connection.execute('UPDATE workspace_owner SET expires_at=?', (self.now + 1,))
        new = self.db.acquire_lease('replacement', now=self.now + 2, ttl=1000)
        recovered = self.repo.recover(new, now=self.now + 2)
        self.assertEqual(set(recovered), {before['attempt_id'], after['attempt_id']})
        with self.db.read() as tx:
            self.assertEqual(self.repo.get_attempt(tx, 'athlete', before['attempt_id'])['budget_state'], 'released')
            self.assertEqual(self.repo.get_attempt(tx, 'athlete', after['attempt_id'])['phase'], 'unknown')
        with self.assertRaises(StorageError):
            self.repo.record_response(self.lease, after['attempt_id'], after['dispatch_token'], response(), now=self.now + 2)
        with self.assertRaises(StorageError):
            self.repo.reserve_attempt(new, after['job_id'], now=self.now + 2)

    def test_late_response_preserves_nullable_and_reported_zero_usage(self):
        first = self.dispatch(self.job(variant='unknown-usage'))
        received = self.repo.record_response(self.lease, first['attempt_id'], first['dispatch_token'], response(), now=self.now + 700)
        self.assertIsNone(received['usage']['input_tokens'])
        second = self.dispatch(self.job(variant='zero-usage'))
        zero = self.repo.record_response(self.lease, second['attempt_id'], second['dispatch_token'], response(usage={'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0}), now=self.now)
        self.assertEqual(zero['usage']['total_tokens'], 0)
        with self.assertRaises(StorageError):
            self.repo.record_response(self.lease, second['attempt_id'], second['dispatch_token'], response(text='changed'), now=self.now)

    def test_partial_known_response_is_spent_and_429_default_cooldown_shared(self):
        first = self.dispatch(self.job(variant='partial'))
        result = self.repo.record_response(self.lease, first['attempt_id'], first['dispatch_token'], response(text=None, complete=False, error='provider_response_too_large'), now=self.now)
        self.assertEqual(result['budget_state'], 'spent')
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.finish_validation(tx, first['attempt_id'], validator_version='v1', outcome='invalid', error_code='provider_response_too_large', now=self.now)
        limited = self.dispatch(self.job(variant='rate-limit'))
        self.repo.record_response(self.lease, limited['attempt_id'], limited['dispatch_token'], response(status=429, error='provider_http_rejected'), now=self.now)
        with self.db.read() as tx:
            budget = self.repo.budget_status(tx, now=self.now)
            self.assertEqual(budget['cooldown_until'], self.now + 60)
            self.assertEqual(budget['cooldown_method'], 'default_60_seconds')
        third = self.job(variant='other-trigger', trigger='race')
        with self.assertRaises(StorageError):
            self.repo.reserve_attempt(self.lease, third['job_id'], now=self.now + 1)

    def test_unknown_requires_audited_decision_and_extra_does_not_reset_spend(self):
        attempt = self.dispatch()
        self.repo.fail_attempt(self.lease, attempt['attempt_id'], attempt['dispatch_token'], error_code='transport_timeout', retryable=True, now=self.now)
        with self.assertRaises(StorageError):
            self.repo.reserve_attempt(self.lease, attempt['job_id'], now=self.now + 1)
        with self.assertRaises(StorageError):
            self.repo.permit_retry(self.lease, 'athlete', attempt['job_id'], actor='human', reason='Review unknown result', request_id='retry-no', now=self.now)
        permitted = self.repo.permit_retry(self.lease, 'athlete', attempt['job_id'], actor='human', reason='Explicit permitted retry despite uncertainty', request_id='retry', allow_unknown=True, now=self.now)
        self.assertEqual(self.repo.permit_retry(self.lease, 'athlete', attempt['job_id'], actor='human', reason='Explicit permitted retry despite uncertainty', request_id='retry', allow_unknown=True, now=self.now), permitted)
        extra = self.repo.grant_extra(self.lease, utc_day='2026-12-02', amount=1, actor='human', reason='Explicit one-day allowance', request_id='extra', now=self.now)
        self.assertEqual(extra['budget']['used'], 1)
        self.assertEqual(extra['budget']['extra_allowance'], 1)
        self.assertEqual(self.repo.grant_extra(self.lease, utc_day='2026-12-02', amount=1, actor='human', reason='Explicit one-day allowance', request_id='extra', now=self.now), extra)
        next_attempt = self.repo.reserve_attempt(self.lease, attempt['job_id'], now=self.now)
        self.assertNotEqual(next_attempt['request_key'], attempt['request_key'])

    def test_validation_application_are_atomic_and_invalid_refresh_keeps_success(self):
        first = self.dispatch()
        self.repo.record_response(self.lease, first['attempt_id'], first['dispatch_token'], response(), now=self.now)
        with self.db.transaction(self.lease, now=self.now) as tx:
            saved = self.repo.finish_validation(tx, first['attempt_id'], validator_version='v1', outcome='valid', review=review(), now=self.now)
        invalid = self.dispatch(self.job(variant='invalid-refresh'))
        self.repo.record_response(self.lease, invalid['attempt_id'], invalid['dispatch_token'], response(text='invalid'), now=self.now)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.finish_validation(tx, invalid['attempt_id'], validator_version='v1', outcome='invalid', error_code='invalid_output', now=self.now)
            self.assertEqual(self.repo.latest_review(tx, 'athlete')['review_id'], saved['review_id'])
            tx.put('proposal', 'proposal', 'athlete', {'state': 'pending'}, 0)
            self.repo.finish_validation(tx, first['attempt_id'], validator_version='v2', outcome='valid', review=review(), proposal_id='proposal', now=self.now)
        with self.assertRaises(RuntimeError):
            with self.db.transaction(self.lease, now=self.now) as tx:
                tx.put('proposal', 'proposal', 'athlete', {'state': 'applied'}, 1)
                self.repo.finish_application(tx, first['attempt_id'], proposal_id='proposal', outcome='applied', now=self.now)
                raise RuntimeError('crash before combined commit')
        with self.db.read() as tx:
            self.assertEqual(tx.get('proposal', 'proposal')['payload']['state'], 'pending')
            self.assertEqual(self.repo.get_attempt(tx, 'athlete', first['attempt_id'])['application_status'], 'not_applied')
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put('proposal', 'proposal', 'athlete', {'state': 'applied'}, 1)
            self.repo.finish_application(tx, first['attempt_id'], proposal_id='proposal', outcome='applied', now=self.now)
            self.assertEqual(self.repo.get_attempt(tx, 'athlete', first['attempt_id'])['phase'], 'applied')
            with self.assertRaises(sqlite3.IntegrityError):
                tx.connection.execute('DELETE FROM coaching_reviews')

    def test_human_reconciliation_cannot_release_unknown_without_provider_proof(self):
        attempt = self.dispatch()
        self.repo.fail_attempt(self.lease, attempt['attempt_id'], attempt['dispatch_token'], error_code='transport_timeout', now=self.now)
        with self.assertRaises(StorageError) as raised:
            self.repo.reconcile(self.lease, 'athlete', attempt['attempt_id'], decision='not_submitted', actor='human', reason='I think no call happened', request_id='unverified', now=self.now)
        self.assertEqual(raised.exception.code, 'unavailable')
        with self.db.read() as tx:
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['used'], 1)
        # Synthetic capability proof exercises an internal seam; current adapters expose none.
        proof = ReconciliationProof('provider_request_status_v1', 'openai', attempt['request_key'], 'verified-fixture-response-hash', self.now)
        result = self.repo.reconcile(self.lease, 'athlete', attempt['attempt_id'], decision='not_submitted', actor='trusted_fixture_reconciler', reason='Provider capability confirms no submission', request_id='verified', verification=proof, now=self.now)
        self.assertEqual(result['attempt']['budget_state'], 'released')
        self.assertEqual(self.repo.reconcile(self.lease, 'athlete', attempt['attempt_id'], decision='not_submitted', actor='trusted_fixture_reconciler', reason='Provider capability confirms no submission', request_id='verified', verification=proof, now=self.now), result)

    def test_paid_retry_caps_and_cooldown_survive_explicit_policy_configuration(self):
        job = self.job()
        for index in range(4):
            now = self.now + index * 61
            attempt = self.dispatch(job, now=now)
            self.repo.record_response(self.lease, attempt['attempt_id'], attempt['dispatch_token'], response(status=429, error='provider_http_rejected'), now=now)
            self.repo.fail_attempt(self.lease, attempt['attempt_id'], attempt['dispatch_token'], error_code='provider_http_rejected', retryable=True, retry_at=now+60, now=now)
        with self.assertRaises(StorageError):
            self.repo.reserve_attempt(self.lease, job['job_id'], now=self.now+4*61)
        with self.db.transaction(self.lease, now=self.now) as tx:
            before = self.repo.budget_status(tx, now=self.now)['cooldown_until']
            self.repo.configure_policy(tx, daily_limit=10, run_limit=10, expected_revision=1)
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['cooldown_until'], before)
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['used'], 4)

    def test_cancelled_late_response_is_recorded_without_approval_or_budget_release(self):
        job = self.job()
        attempt = self.dispatch(job)
        self.repo.cancel(self.lease, 'athlete', job['job_id'], actor='human', reason='Cancel pending generation', request_id='cancel', now=self.now)
        received = self.repo.record_response(self.lease, attempt['attempt_id'], attempt['dispatch_token'], response(), now=self.now+700)
        self.assertEqual(received['budget_state'], 'spent')
        with self.db.transaction(self.lease, now=self.now+700) as tx:
            self.assertEqual(self.repo.get_job(tx, 'athlete', job['job_id'])['state'], 'cancelled')
            with self.assertRaises(StorageError):
                self.repo.finish_validation(tx, attempt['attempt_id'], validator_version='v1', outcome='valid', review=review(), now=self.now+700)
            self.assertIsNone(self.repo.latest_review(tx, 'athlete'))

    def test_new_detail_addition_invalidates_reserved_snapshot_without_dispatch(self):
        captured = self.snapshot(variant='dependency')
        captured['dependencies'] = {'collection:detail': 0}
        captured = seal_snapshot(captured)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.save_snapshot(tx, captured)
            job = self.repo.admit(tx, athlete_id='athlete', operation='coaching_review', question=captured['question'], snapshot_id=captured['snapshot_id'], origin='interactive', deadline=self.now+600, run_id='run', now=self.now)
        attempt = self.repo.reserve_attempt(self.lease, job['job_id'], now=self.now)
        self.prepared(attempt)
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put('detail','new','athlete',{'measured':None},0)
        with self.assertRaises(StorageError) as raised:
            self.repo.mark_dispatched(self.lease, attempt['attempt_id'], attempt['dispatch_token'], now=self.now)
        self.assertEqual(raised.exception.code, 'stale_revision')
        with self.db.read() as tx:
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['used'], 0)

    def test_safe_pre_submission_proof_does_not_generalize_to_transport_errors(self):
        safe = self.dispatch(self.job(variant='safe'))
        released = self.repo.fail_attempt(self.lease, safe['attempt_id'], safe['dispatch_token'], error_code='provider_deadline_expired', proven_not_submitted=True, now=self.now)
        self.assertEqual(released['budget_state'], 'released')
        unsafe = self.dispatch(self.job(variant='unsafe'))
        uncertain = self.repo.fail_attempt(self.lease, unsafe['attempt_id'], unsafe['dispatch_token'], error_code='transport_timeout', proven_not_submitted=True, now=self.now)
        self.assertEqual(uncertain['budget_state'], 'uncertain')

    def test_extra_allowance_is_date_scoped_and_never_resets_recorded_spend(self):
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.configure_policy(tx, daily_limit=1, run_limit=5, expected_revision=1)
        first = self.dispatch(self.job(variant='first'))
        self.repo.fail_attempt(self.lease, first['attempt_id'], first['dispatch_token'], error_code='transport_timeout', now=self.now)
        second = self.job(variant='second')
        with self.assertRaises(StorageError):
            self.repo.reserve_attempt(self.lease, second['job_id'], now=self.now)
        self.repo.grant_extra(self.lease, utc_day='2026-12-03', amount=1, actor='human', reason='Allowance for tomorrow only', request_id='tomorrow', now=self.now)
        with self.assertRaises(StorageError):
            self.repo.reserve_attempt(self.lease, second['job_id'], now=self.now)
        self.repo.grant_extra(self.lease, utc_day='2026-12-02', amount=1, actor='human', reason='Explicit additional request today', request_id='today', now=self.now)
        self.repo.reserve_attempt(self.lease, second['job_id'], now=self.now)
        with self.db.read() as tx:
            budget = self.repo.budget_status(tx, now=self.now)
            self.assertEqual((budget['daily_limit'], budget['extra_allowance'], budget['used']), (1, 1, 2))
            self.assertEqual(self.repo.get_attempt(tx, 'athlete', first['attempt_id'])['budget_state'], 'uncertain')
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_decisions WHERE kind='grant_extra'").fetchone()[0], 2)

    def test_rejected_application_remains_terminal_during_offline_revalidation(self):
        attempt = self.dispatch()
        self.repo.record_response(self.lease, attempt['attempt_id'], attempt['dispatch_token'], response(), now=self.now)
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put('proposal', 'declined', 'athlete', {'state':'pending'}, 0)
            self.repo.finish_validation(tx, attempt['attempt_id'], validator_version='v1', outcome='valid', review=review(), proposal_id='declined', now=self.now)
            tx.put('proposal', 'declined', 'athlete', {'state':'rejected'}, 1)
            self.repo.finish_application(tx, attempt['attempt_id'], proposal_id='declined', outcome='rejected', now=self.now)
            before = tx.connection.execute('SELECT COUNT(*) FROM coaching_validations').fetchone()[0]
            self.repo.finish_validation(tx, attempt['attempt_id'], validator_version='v1', outcome='valid', review=review(), proposal_id='declined', now=self.now+1)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_validations').fetchone()[0], before+1)
            self.assertEqual(self.repo.get_attempt(tx, 'athlete', attempt['attempt_id'])['application_status'], 'rejected')
            self.assertEqual(self.repo.get_job(tx, 'athlete', attempt['job_id'])['state'], 'rejected')
            self.assertEqual(tx.get('proposal','declined')['payload']['state'], 'rejected')
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['used'], 1)
            with self.assertRaises(StorageError):
                self.repo.finish_application(tx, attempt['attempt_id'], proposal_id='declined', outcome='applied', now=self.now+1)

    def test_short_host_lease_rejects_before_budget_reservation(self):
        job = self.job()
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.connection.execute('UPDATE workspace_owner SET expires_at=?', (self.now+60,))
        with self.assertRaises(StorageError) as raised:
            self.repo.reserve_attempt(self.lease, job['job_id'], now=self.now)
        self.assertEqual(raised.exception.details['reason'], 'workspace_lease_too_short')
        with self.db.read() as tx:
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['used'], 0)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_attempts').fetchone()[0], 0)

    def test_expired_unused_job_has_bounded_audited_human_successor(self):
        first = self.job(deadline=self.now+1)
        captured = self.snapshot(as_of='2026-12-02T12:00:02Z')
        with self.db.transaction(self.lease, now=self.now+2) as tx:
            self.repo.save_snapshot(tx, captured)
            new = self.repo.admit(tx, athlete_id='athlete', operation='coaching_review', question=captured['question'], snapshot_id=captured['snapshot_id'], origin='interactive', deadline=self.now+120, run_id='new-run', restart_expired=True, actor='human', request_id='new-request', now=self.now+2)
            self.assertNotEqual(new['job_id'], first['job_id'])
            self.assertEqual((new['generation'],new['predecessor_job_id']), (1,first['job_id']))
            self.assertEqual(self.repo.get_job(tx,'athlete',first['job_id'])['deadline'],self.now+1)
            self.assertEqual(self.repo.budget_status(tx,now=self.now)['used'],0)
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_decisions WHERE kind='expired_job_successor'").fetchone()[0],1)
        # A still-active successor coalesces, even under another deliberate request.
        with self.db.transaction(self.lease, now=self.now+3) as tx:
            reused = self.repo.admit(tx, athlete_id='athlete', operation='coaching_review', question=captured['question'], snapshot_id=captured['snapshot_id'], origin='interactive', deadline=self.now+121, run_id='next-run', restart_expired=True, actor='human', request_id='another', now=self.now+3)
            self.assertEqual(reused['job_id'],new['job_id'])
        attempt = self.dispatch(new, now=self.now+4)
        self.repo.fail_attempt(self.lease,attempt['attempt_id'],attempt['dispatch_token'],error_code='transport_timeout',now=self.now+4)
        with self.db.transaction(self.lease,now=self.now+121) as tx:
            blocked = self.repo.admit(tx, athlete_id='athlete', operation='coaching_review', question=captured['question'], snapshot_id=captured['snapshot_id'], origin='interactive', deadline=self.now+240, run_id='cannot-bypass', restart_expired=True, actor='human', request_id='unknown-cannot-reopen', now=self.now+121)
            self.assertEqual(blocked['job_id'],new['job_id'])
            self.assertEqual(blocked['state'],'provider_result_unknown')

    def test_scoped_reads_and_preflight_failure_have_zero_dispatch(self):
        job = self.job()
        blocked = self.repo.mark_preflight_failure(self.lease, job['job_id'], 'mandatory_context_too_large', now=self.now)
        self.assertEqual(blocked['state'], 'blocked_input')
        with self.db.read() as tx:
            self.assertEqual(self.repo.budget_status(tx, now=self.now)['used'], 0)
            with self.assertRaises(StorageError):
                self.repo.get_job(tx, 'another-athlete', job['job_id'])
            with self.assertRaises(StorageError):
                self.repo.get_snapshot(tx, 'another-athlete', job['snapshot_id'])


if __name__ == '__main__':
    unittest.main()
