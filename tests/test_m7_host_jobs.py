"""Actual canonical worker composition through a synthetic shared host runtime."""
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
import base64
import io
from contextlib import redirect_stderr
import hashlib
import json
from pathlib import Path
import tempfile
import time
import threading
import unittest
from unittest.mock import Mock

import requests
from garmin_personal_api import BASE_URLS
from multisport_coach.host_runtime import HostRuntime, initialize_workspace
from multisport_coach.host_jobs import HostJobs
from multisport_coach.host_config import HostConfiguration
from multisport_coach.coaching_provider import ProviderConfiguration, TokenEstimate
from multisport_coach.domain import Principal
from multisport_coach.profile_contracts import new_profile
from multisport_coach.storage import Database, StorageError
from multisport_coach.storage.coaching_repository import CoachingRepository
from multisport_coach.storage.ingestion_repository import IngestionRepository
from test_m3_ingestion_worker import Response as SourceResponse, Transport as SourceTransport
from test_garmin_detail_backfill import fixture
from test_m4_review_worker import Response as ModelResponse, Transport as ModelTransport, review


class HostJobsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = Database(self.root / 'database.sqlite')
        initialize_workspace(self.db)
        self.principal = Principal('local', 'synthetic-human', 'synthetic-athlete')
        self.source_transport = SourceTransport([])
        self.model_transport = ModelTransport()
        self.factories = []
        self.secret_refs = []
        def secret(reference):
            self.secret_refs.append(reference)
            return 'synthetic-source-key' if reference == 'source-secret-ref' else 'synthetic-model-key'
        def transport(kind, config, context):
            self.factories.append((kind, context.run_id))
            return self.source_transport if kind == 'source' else self.model_transport
        self.runtime = HostRuntime(self.db, secret_resolver=secret)
        self.jobs = HostJobs(self.runtime, host_id='synthetic-designated-host', transport_factory=transport,
            provider_token_counter=lambda value: TokenEstimate(1000, 'synthetic-counter', '1', 'exact'),
            evidence_token_counter=lambda value: len(value.encode()), estimator_version='synthetic-bytes-1')
        self.runtime.__enter__()
        self.addCleanup(lambda: self.runtime.__exit__(None, None, None))
        self.configuration = {'timezone': 'Europe/London', 'scheduler_host': 'synthetic-designated-host',
            'provider': {'configuration': asdict(ProviderConfiguration('openai', 'synthetic-model', 'https://model.invalid/v1', 100000)), 'secret_ref': 'model-secret-ref'},
            'source': {'account_id': 'synthetic-account', 'secret_ref': 'source-secret-ref', 'region': 'global',
                'base_url': BASE_URLS['global'], 'binding_fingerprint': hashlib.sha256((BASE_URLS['global'] + '\0synthetic-source-key').encode()).hexdigest(),
                'start_date': '2026-01-01', 'end_date': '2026-12-31', 'policy': {'seconds': 55, 'activities': 2, 'http_requests': 10}},
            'review_seconds': 55}
        self.jobs.configure(self.principal, self.configuration)
        def setup(service):
            with self.db.transaction(service.lease) as tx:
                tx.put('profile', 'synthetic-profile', self.principal.athlete_id, new_profile('UTC'), 0)
                tx.put('availability', 'synthetic-availability', self.principal.athlete_id, {'timezone': 'UTC', 'weekly_minutes': {str(day): 60 for day in range(7)}}, 0)
                tx.put('goal', 'synthetic-goal', self.principal.athlete_id, {'priority': 'A', 'sport': 'running', 'description': 'Finish a synthetic race'}, 0)
                CoachingRepository(self.db).configure_policy(tx, daily_limit=3, run_limit=3)
                source = self.configuration['source']
                IngestionRepository(self.db).register_account(tx, self.principal.athlete_id, source['account_id'], 'garmin', binding_fingerprint=source['binding_fingerprint'], base_url=source['base_url'])
        self.runtime.command(setup)

    def admit(self, question='Review my synthetic training'):
        return self.runtime.command(lambda service: service.execute('request_review', {'api_version': 1, 'request_id': 'request-' + str(time.time_ns()), 'expected_revisions': {}, 'payload': {'question': question}}, self.principal))

    def test_actual_sync_details_review_proposal_and_human_apply(self):
        payload = base64.urlsafe_b64encode(json.dumps({'exp': time.time() + 3600}).encode()).decode().rstrip('=')
        responses = [SourceResponse(('synthetic.' + payload + '.signature').encode()),
            SourceResponse([{'activityId': 7001, 'activityType': {'typeKey': 'running'}, 'distance': 1000}]),
            SourceResponse({'activityId': 7001, 'activityTypeDTO': {'typeKey': 'running'}, 'summaryDTO': {'distance': 1000}}), SourceResponse(fixture()[1])]
        self.source_transport.responses.extend(responses)
        sync = self.jobs.sync(self.principal, 'synthetic-account')
        self.assertEqual(sync['status'], 'summary_complete')
        self.assertEqual(len(self.source_transport.calls), 2)
        details = self.jobs.details(self.principal, 'synthetic-account')
        self.assertEqual(details['details'][0]['status'], 'succeeded', details)
        self.assertNotEqual(sync['run_id'], details['run_id'])
        self.assertEqual(len(self.source_transport.calls), 4)
        self.assertTrue(all(response.closed for response in responses))
        with self.db.read() as tx:
            activity = tx.list('activity', self.principal.athlete_id)[0]
            self.assertIsNotNone(IngestionRepository(self.db).current_detail(tx, self.principal.athlete_id, activity['id']))
        tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
        model_review = review([
            {'kind': 'plan', 'id': 'synthetic-new-plan', 'data': {'title': 'Synthetic integrated plan', 'goal_ids': ['synthetic-goal']}},
            {'kind': 'session', 'id': 'synthetic-new-session', 'data': {'plan_id': 'synthetic-new-plan', 'sport': 'running', 'date': tomorrow, 'duration_minutes': 20, 'instructions': 'Comfortable synthetic run'}}])
        admitted = self.admit()
        self.assertTrue(admitted['ok'], admitted)
        with self.db.read() as tx:
            from multisport_coach.storage.coaching_repository import CoachingRepository
            repository = CoachingRepository(self.db)
            job = repository.get_job(tx, self.principal.athlete_id, admitted['value']['job_id'])
            captured = repository.get_snapshot(tx, self.principal.athlete_id, job['snapshot_id'])
        model_review['activity_reviews'] = [{'activity_id': row['activity_id'], 'comment': 'Recorded running load informs recovery for the next session.', 'uncertainties': ['Subjective effort unknown']} for row in captured['mandatory']['new_activity_batch']]
        self.model_transport.response = ModelResponse(model_review)
        result = self.jobs.review(self.principal, admitted['value']['job_id'])
        self.assertEqual(result['status'], 'validated', result)
        with self.db.read() as tx:
            from multisport_coach.activity_coaching import activity_review_summary
            saved_comment = activity_review_summary(tx, self.principal, activity['id'])
            self.assertEqual(saved_comment['status'], 'reviewed')
            self.assertIn('recovery', saved_comment['comment'])
            self.assertEqual(tx.list('outcome', self.principal.athlete_id), [])
            proposal = tx.list('proposal', self.principal.athlete_id)[0]
            self.assertEqual(tx.list('plan'), [])
            expected = self.runtime.service_factory(self.db, self.runtime.lease)._vector(tx, self.principal)
            expected['proposal:' + proposal['id']] = proposal['revision']
        applied = self.runtime.command(lambda service: service.execute('apply_proposal', {'api_version': 1, 'request_id': 'synthetic-human-apply', 'expected_revisions': expected, 'payload': {'proposal_id': proposal['id']}}, self.principal))
        self.assertTrue(applied['ok'], applied)
        self.assertEqual(len(self.model_transport.calls), 1)
        self.jobs.render(self.principal)
        self.assertEqual(len(self.model_transport.calls), 1)
        statuses = self.jobs.status(self.principal)
        self.assertEqual(statuses['sync']['state'], 'summary_complete')
        self.assertEqual(statuses['details']['state'], 'details_processed')
        self.assertEqual(statuses['render']['state'], 'completed')

    def test_unknown_submission_survives_host_restart_without_redispatch(self):
        self.model_transport.error = requests.ReadTimeout('synthetic timeout')
        admitted = self.admit()
        job_id = admitted['value']['job_id']
        self.assertEqual(self.jobs.review(self.principal, job_id)['status'], 'provider_result_unknown')
        self.runtime.__exit__(None, None, None)
        # Replace the cleanup target too: stopped hosts cannot be re-entered.
        self.runtime = HostRuntime(self.db, secret_resolver=lambda reference: 'synthetic-model-key')
        self.jobs = HostJobs(self.runtime, host_id='synthetic-designated-host', transport_factory=lambda *args: self.model_transport,
            provider_token_counter=lambda value: TokenEstimate(1000, 'synthetic-counter', '1', 'exact'), evidence_token_counter=lambda value: len(value.encode()))
        self.runtime.__enter__()
        self.jobs.review(self.principal, job_id)
        self.assertEqual(len(self.model_transport.calls), 1)

    def test_read_and_render_do_not_resolve_or_dispatch_provider(self):
        self.runtime.query(lambda service: service.query('coaching_readiness', self.principal))
        self.jobs.status(self.principal)
        self.jobs.render(self.principal)
        self.assertEqual(self.factories, [])
        self.assertEqual(self.secret_refs, [])

    def test_timezone_scheduler_admits_once_and_only_designated_host(self):
        saved = self.jobs.configure(self.principal, {'schedules': {'render': {'enabled': True, 'time': '00:00'}}}, 1)
        result = self.jobs.tick(self.principal)
        self.assertIn('render', result['components'])
        self.assertEqual(self.jobs.tick(self.principal)['components'], {})
        self.jobs.host_id = 'other-host'
        self.assertEqual(self.jobs.tick(self.principal)['status'], 'not_designated_host')
        with self.db.read() as tx:
            slots = tx.list('host_schedule_slot', self.principal.athlete_id)
            self.assertEqual(len(slots), 1)
            self.assertEqual(slots[0]['payload']['local_date'], datetime.fromtimestamp(self.runtime.clock(), __import__('zoneinfo').ZoneInfo('Europe/London')).date().isoformat())
        self.assertEqual(self.factories, [])

    def test_configuration_preserves_modes_and_rejects_credentials(self):
        saved = self.jobs.configure(self.principal, {'mode': 'low_token'}, 1)
        updated = self.jobs.configure(self.principal, {'timezone': 'UTC'}, saved['revision'])
        self.assertEqual(updated['payload']['mode'], 'low_token')
        with self.db.read() as tx:
            self.assertEqual(tx.get('profile', 'synthetic-profile')['payload']['mode'], 'low_token')
        with self.assertRaises(StorageError):
            self.jobs.configure(self.principal, {'api_key': 'must-not-persist'}, updated['revision'])
        with self.assertRaises(StorageError):
            self.jobs.configure(Principal('local', 'mcp', self.principal.athlete_id, 'mcp'), {}, updated['revision'])

    def test_budget_zero_blocks_model_before_request_and_offline_before_secret(self):
        with self.db.transaction(self.runtime.lease) as tx:
            CoachingRepository(self.db).configure_policy(tx, daily_limit=0, run_limit=0, expected_revision=1)
        admitted = self.admit()
        if admitted.get('ok'):
            self.jobs.review(self.principal, admitted['value']['job_id'])
        self.assertEqual(self.model_transport.calls, [])
        (self.root / '.offline').touch()
        before = list(self.secret_refs)
        with self.assertRaises(StorageError):
            self.jobs.sync(self.principal, 'synthetic-account')
        self.assertEqual(self.secret_refs, before)

    def test_distinct_manual_reviews_have_fresh_durable_run_budgets(self):
        self.jobs.configure_budget(self.principal, daily_limit=10, run_limit=1, expected_revision=1)
        runs = []
        self.model_transport.response = ModelResponse(review())
        for index in range(3):
            admitted = self.admit('Distinct synthetic review ' + str(index))
            self.assertTrue(admitted['ok'], admitted)
            job_id = admitted['value']['job_id']
            runs.append(admitted['value']['run_id'])
            self.assertEqual(self.jobs.review(self.principal, job_id)['status'], 'validated')
            self.jobs.review(self.principal, job_id)
        self.assertEqual(len(set(runs)), 3)
        self.assertEqual(len(self.model_transport.calls), 3)
        with self.db.read() as tx:
            self.assertEqual(CoachingRepository(self.db).budget_status(tx)['used'], 3)

    def test_human_budget_and_date_allowance_are_audited_idempotent(self):
        policy = self.jobs.configure_budget(self.principal, daily_limit=5, run_limit=2, expected_revision=1)
        self.assertEqual(policy['revision'], 2)
        today = datetime.now(timezone.utc).date().isoformat()
        first = self.jobs.grant_extra(self.principal, utc_day=today, amount=2, reason='Explicit synthetic override', request_id='override-1')
        second = self.jobs.grant_extra(self.principal, utc_day=today, amount=2, reason='Explicit synthetic override', request_id='override-1')
        self.assertEqual(first, second)
        self.assertEqual(first['budget']['extra_allowance'], 2)
        with self.assertRaises(StorageError):
            self.jobs.configure_budget(Principal('local', 'mcp', self.principal.athlete_id, 'mcp'), daily_limit=100, run_limit=100)
        bound = self.jobs.bind_source(self.principal, 'synthetic-account')
        self.assertEqual(bound['state'], 'ready')

    def test_recent_scheduler_window_advances_and_history_stays_explicit(self):
        config = dict(self.configuration, timezone='Europe/London')
        source = dict(config['source'], recent_days=7)
        original = self.runtime.clock
        try:
            self.runtime.clock = lambda: datetime(2026, 3, 28, 12, tzinfo=timezone.utc).timestamp()
            first = self.jobs._source_window(config, source, recent=True)
            self.runtime.clock = lambda: datetime(2026, 3, 29, 12, tzinfo=timezone.utc).timestamp()
            second = self.jobs._source_window(config, source, recent=True)
            self.assertEqual(first, ('2026-03-21', '2026-03-28'))
            self.assertEqual(second, ('2026-03-22', '2026-03-29'))
            self.assertEqual(self.jobs._source_window(config, source), (source['start_date'], source['end_date']))
        finally:
            self.runtime.clock = original

    def test_durable_queue_admission_is_fast_idempotent_and_owned(self):
        queued = self.jobs.enqueue(self.principal, 'render', 'queue-render')
        self.assertEqual(queued, self.jobs.enqueue(self.principal, 'render', 'queue-render'))
        self.assertEqual(self.jobs.get_host_job(self.principal, queued['job_id'])['state'], 'queued')
        self.assertEqual(self.factories, [])
        processed = self.jobs.run_next()
        self.assertEqual(processed['state'], 'succeeded')
        self.assertIsNone(self.jobs.run_next())
        with self.assertRaises(StorageError):
            self.jobs.enqueue(self.principal, 'review', 'queue-render', 'different-target')
        with self.assertRaises(StorageError):
            self.jobs.get_host_job(Principal('local', 'other', 'other-athlete'), queued['job_id'])

    def test_interrupted_queue_job_never_blindly_resubmits(self):
        queued = self.jobs.enqueue(self.principal, 'review', 'queue-interrupted', 'underlying-review')
        with self.db.transaction(self.runtime.lease) as tx:
            item = tx.get('host_effect_job', queued['job_id'])
            tx.put('host_effect_job', item['id'], item['athlete_id'], dict(item['payload'], state='running', owner_id='previous-process'), item['revision'])
        self.assertIsNone(self.jobs.run_next())
        saved = self.jobs.get_host_job(self.principal, queued['job_id'])
        self.assertEqual(saved['state'], 'interrupted')
        self.assertTrue(saved['action_required'])
        self.assertEqual(self.model_transport.calls, [])

    def test_source_auth_rejection_is_durable_action_required(self):
        notices = []
        from multisport_coach.__main__ import source_action_notice
        log = io.StringIO()
        def sink(notice):
            notices.append(notice)
            with redirect_stderr(log):
                source_action_notice(notice)
        self.jobs.status_sink = sink
        self.source_transport.responses.extend([SourceResponse(status=401)])
        with self.assertRaises(Exception):
            self.jobs.sync(self.principal, 'synthetic-account')
        self.assertTrue(self.jobs.status(self.principal)['source_account']['action_required'])
        self.assertEqual(self.jobs.status(self.principal)['source_account']['action_message'], 'Input required: check/update Garmin key in Connections')
        self.assertEqual(notices, [{'component': 'sync', 'code': 'source_authentication_required', 'message': 'Input required: check/update Garmin key in Connections'}])
        self.assertEqual(self.jobs.status(self.principal)['sync']['action_message'], notices[0]['message'])
        self.assertEqual(json.loads(log.getvalue()), notices[0])
        self.assertNotIn('synthetic-source-key', log.getvalue())
        self.assertNotIn(BASE_URLS['global'], log.getvalue())
        calls = len(self.source_transport.calls)
        with self.assertRaises(Exception):
            self.jobs.sync(self.principal, 'synthetic-account')
        self.assertEqual(len(self.source_transport.calls), calls)
        self.assertEqual(len(notices), 1)
        self.jobs.status(self.principal)
        self.assertEqual(len(notices), 1)


    def test_cross_tenant_forged_secret_ref_is_rejected_before_factory(self):
        from multisport_coach.host_secrets import PrivateSecretStore
        store = PrivateSecretStore(self.root / 'private-secrets')
        other = Principal('local', 'other-human', 'other-athlete')
        forged = store.write(other, 'provider.openai', 'other-tenant-private-key')['reference']
        provider = dict(self.configuration['provider'], secret_ref=forged)
        with self.assertRaises(StorageError) as caught:
            self.jobs.configure(self.principal, {'provider': provider}, 1)
        self.assertEqual(caught.exception.code, 'forbidden')
        self.assertEqual(self.factories, [])
        self.assertEqual(self.secret_refs, [])
        with self.assertRaises(StorageError):
            store.resolve_for(self.principal, forged)
        # A historical forged reference is checked again on load/dispatch.
        with self.db.transaction(self.runtime.lease) as tx:
            item = self.jobs.configuration.get(tx, self.principal)
            tx.put('host_configuration', item['id'], item['athlete_id'], dict(item['payload'], provider=provider), item['revision'])
        with self.assertRaises(StorageError):
            self.jobs.review(self.principal, 'never-dispatch')
        self.assertEqual(self.factories, [])
        self.assertEqual(self.secret_refs, [])

    def test_queue_admission_does_not_wait_behind_network_worker(self):
        entered, release = threading.Event(), threading.Event()
        def hold(service):
            entered.set()
            release.wait(2)
        thread = threading.Thread(target=lambda: self.runtime.command(hold))
        thread.start()
        self.assertTrue(entered.wait(1))
        try:
            start = time.monotonic()
            queued = self.jobs.enqueue(self.principal, 'render', 'admit-while-busy')
            self.assertLess(time.monotonic() - start, .5)
            self.assertEqual(queued['state'], 'queued')
        finally:
            release.set()
            thread.join(3)


    def test_command_while_worker_active_returns_busy_without_late_mutation(self):
        entered, release = threading.Event(), threading.Event()
        mutation = []
        def hold(service):
            entered.set()
            release.wait(2)
        thread = threading.Thread(target=lambda: self.runtime.command(hold))
        thread.start()
        self.assertTrue(entered.wait(1))
        try:
            start = time.monotonic()
            with self.assertRaises(StorageError) as caught:
                self.runtime.command(lambda service: mutation.append('must-not-run'))
            self.assertEqual(caught.exception.code, 'busy')
            self.assertLess(time.monotonic() - start, .5)
        finally:
            release.set()
            thread.join(3)
        self.assertEqual(mutation, [])


    def test_connect_source_derives_binding_and_requires_explicit_rotation(self):
        from multisport_coach.host_secrets import PrivateSecretStore
        store = PrivateSecretStore(self.root / 'private-secrets')
        store.write(self.principal, 'source.garmin', 'synthetic-source-key')
        self.runtime.secret_resolver = store.resolve
        connected = self.jobs.connect_source(self.principal, expected_revision=1)
        self.assertEqual(connected['verification'], 'not_performed')
        self.assertEqual(connected['account_id'], 'synthetic-account')
        saved = self.jobs.settings(self.principal)['configuration']
        self.assertEqual(saved['payload']['source']['recent_days'], 84)
        self.assertIn('history_start', saved['payload']['source'])
        store.write(self.principal, 'source.garmin', 'synthetic-rotated-key')
        with self.assertRaises(StorageError) as caught:
            self.jobs.connect_source(self.principal, expected_revision=saved['revision'])
        self.assertEqual(caught.exception.details['reason'], 'explicit_binding_rotation_required')
        result = self.jobs.connect_source(self.principal, expected_revision=saved['revision'], confirm_rotation=True)
        self.assertEqual(result['state'], 'binding_confirmed')
        self.assertEqual(self.source_transport.calls, [])

    def test_bounded_summary_pages_resume_across_fresh_run_ids(self):
        source = dict(self.configuration['source'], policy={'seconds': 55, 'activities': 2, 'http_requests': 10, 'discovery_pages': 1})
        self.jobs.configure(self.principal, {'source': source}, 1)
        payload = base64.urlsafe_b64encode(json.dumps({'exp': time.time() + 3600}).encode()).decode().rstrip('=')
        full_page = [{'activityId': 7100 + index, 'activityType': {'typeKey': 'running'}} for index in range(50)]
        self.source_transport.responses.extend([SourceResponse(('synthetic.' + payload + '.signature').encode()), SourceResponse(full_page), SourceResponse([{'activityId': 7150, 'activityType': {'typeKey': 'running'}}])])
        first = self.jobs.sync(self.principal, 'synthetic-account')
        second = self.jobs.sync(self.principal, 'synthetic-account')
        self.assertEqual(first['status'], 'summary_partial')
        self.assertEqual(second['status'], 'summary_complete')
        self.assertNotEqual(first['run_id'], second['run_id'])
        self.assertEqual(self.source_transport.calls[1][3]['start'], 0)
        self.assertEqual(self.source_transport.calls[2][3]['start'], 50)
        with self.db.read() as tx:
            self.assertEqual(tx.count('activity', self.principal.athlete_id), 51)
            scans = tx.list('host_source_scan', self.principal.athlete_id)
            self.assertEqual(len(scans), 1)
            self.assertTrue(scans[0]['payload']['complete'])


    def test_stale_review_queue_is_attention_with_zero_attempts(self):
        admitted = self.admit('Capture a synthetic stale context')
        job_id = admitted['value']['job_id']
        with self.db.transaction(self.runtime.lease) as tx:
            profile = tx.get('profile', 'synthetic-profile')
            tx.put('profile', profile['id'], profile['athlete_id'], dict(profile['payload'], coach_name='changed synthetic fact'), profile['revision'])
        queued = self.jobs.enqueue(self.principal, 'review', 'stale-review-effect', job_id)
        result = self.jobs.run_next()
        self.assertEqual(result['state'], 'failed')
        self.assertTrue(self.jobs.get_host_job(self.principal, queued['job_id'])['action_required'])
        self.assertEqual(self.model_transport.calls, [])
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_attempts').fetchone()[0], 0)

    def test_auto_batch_cadence_and_daily_count_survive_owner_restart(self):
        # Seed durable missing work without sending source HTTP.
        from multisport_coach.ingestion.provider import GarminSourceAdapter
        with self.db.transaction(self.runtime.lease) as tx:
            repository = IngestionRepository(self.db)
            tx.put('activity', 'pending-auto-activity', self.principal.athlete_id, {'source': 'garmin_personal', 'source_activity_id': '9001', 'account_scope': 'synthetic-account', 'sport': 'running'}, 0)
            repository.enqueue_detail(tx, 'synthetic-account', 'pending-auto-activity', '9001', 1)
        queued = self.jobs._auto_enqueue(self.principal, 'details', 'synthetic-account', 'auto-initial')
        self.assertIsNotNone(queued)
        with self.db.transaction(self.runtime.lease) as tx:
            record = tx.get('host_effect_job', queued['job_id'])
            self.assertTrue(self.jobs._admit_auto(tx, record))
            # Fresh process owner does not change persisted cadence.
            tx.put('host_effect_job', record['id'], record['athlete_id'], dict(record['payload'], state='succeeded'), record['revision'])
        second = self.jobs._auto_enqueue(self.principal, 'details', 'synthetic-account', 'auto-later')
        with self.db.read() as tx:
            record = tx.get('host_effect_job', second['job_id'])
            self.assertGreater(record['payload']['not_before'], self.runtime.clock())
            budget = tx.list('host_auto_budget', self.principal.athlete_id)[0]
        with self.db.transaction(self.runtime.lease) as tx:
            tx.put('host_auto_budget', budget['id'], budget['athlete_id'], dict(budget['payload'], used=4), budget['revision'])
            record = tx.get('host_effect_job', second['job_id'])
            self.assertFalse(self.jobs._admit_auto(tx, record))
        self.assertIsNone(self.jobs._auto_enqueue(self.principal, 'details', 'synthetic-account', 'auto-over-limit'))
        self.assertEqual(self.source_transport.calls, [])

    def test_archive_auth_rejection_preserves_previous_detail_and_exposes_code(self):
        payload = base64.urlsafe_b64encode(json.dumps({'exp': time.time() + 3600}).encode()).decode().rstrip('=')
        token = ('synthetic.' + payload + '.signature').encode()
        self.source_transport.responses.extend([SourceResponse(token), SourceResponse([{'activityId': 7001, 'activityType': {'typeKey': 'running'}}]), SourceResponse({'activityId': 7001, 'activityTypeDTO': {'typeKey': 'running'}, 'summaryDTO': {}}), SourceResponse(fixture()[1])])
        self.jobs.sync(self.principal, 'synthetic-account')
        self.assertEqual(self.jobs.details(self.principal, 'synthetic-account')['details'][0]['status'], 'succeeded')
        with self.db.read() as tx:
            existing = tx.connection.execute('SELECT detail_set_id FROM current_detail_sets').fetchone()[0]
        self.source_transport.responses.extend([SourceResponse([{'activityId': 7002, 'activityType': {'typeKey': 'running'}}]), SourceResponse({'activityId': 7002, 'activityTypeDTO': {'typeKey': 'running'}, 'summaryDTO': {}}), SourceResponse(status=401), SourceResponse(token), SourceResponse(status=401)])
        self.jobs.sync(self.principal, 'synthetic-account')
        result = self.jobs.details(self.principal, 'synthetic-account')
        self.assertEqual(result['status'], 'blocked_auth', result)
        self.assertTrue(result['action_required'])
        self.assertIsNotNone(result['code'])
        status = self.jobs.status(self.principal)
        self.assertTrue(status['details']['action_required'])
        self.assertTrue(status['source_account']['action_required'])
        with self.db.read() as tx:
            self.assertIsNotNone(tx.connection.execute('SELECT 1 FROM current_detail_sets WHERE detail_set_id=?', (existing,)).fetchone())



if __name__ == '__main__':
    unittest.main()
