"""Offline saved recording -> one daily batch -> visible commentary workflow."""
from datetime import datetime, timezone, timedelta
import unittest
import requests
import test_m4_review_worker as fixtures
from multisport_coach.activity_coaching import activity_review_summary
from multisport_coach.domain import Principal


class DailyActivityCoachingTests(unittest.TestCase):
    setUp = fixtures.ReviewWorkerTests.setUp

    def activity(self, identity, *, days=0, revision=0, **extra):
        data = {'source': 'local:synthetic', 'account_scope': 'synthetic-account', 'source_activity_id': identity,
                'sport': 'running', 'start_date': (datetime.fromtimestamp(self.now, timezone.utc).date() - timedelta(days=days)).isoformat(),
                'distance_m': 5000, 'duration_seconds': 1800, **extra}
        with self.db.transaction(self.lease, now=self.now) as tx:
            return tx.put('activity', identity, self.principal.athlete_id, data, revision)

    def daily(self, *, day=0):
        self.scheduler = Principal('local', 'synthetic-scheduler', self.principal.athlete_id, role='scheduler')
        snapshot = self.compiler.compile(self.scheduler, 'Review saved training', provider_identity=self.provider.configuration.identity,
            mode='low_token', as_of=datetime.fromtimestamp(self.now + day * 86400, timezone.utc).isoformat())
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.save_snapshot(tx, snapshot)
            job = self.repo.admit(tx, athlete_id=self.principal.athlete_id, operation='coaching_review', question=snapshot['question'],
                snapshot_id=snapshot['snapshot_id'], origin='scheduled', deadline=self.now + 300, run_id='daily-synthetic', now=self.now)
        return job, snapshot

    def response(self, snapshot):
        value = fixtures.review()
        value['activity_reviews'] = [{'activity_id': item['activity_id'], 'comment': 'Recorded 5 km adds load; keep recovery in mind for the next session. Heart-rate zones are unknown.', 'uncertainties': ['No subjective effort reported']} for item in snapshot['mandatory']['new_activity_batch']]
        self.transport.response = fixtures.Response(value)
        return value

    def summary(self, identity):
        with self.db.read() as tx:
            return activity_review_summary(tx, self.principal, identity)

    def test_unlinked_and_old_recordings_get_one_batch_comments_without_plan_apply(self):
        self.activity('off-plan-run')
        self.activity('old-off-plan', days=80, sport='strength')
        job, snapshot = self.daily()
        self.assertEqual({item['activity_id'] for item in snapshot['mandatory']['new_activity_batch']}, {'off-plan-run', 'old-off-plan'})
        self.assertEqual(snapshot['mode'], 'low_token')
        self.response(snapshot)
        result = self.worker.process(self.scheduler, job['job_id'])
        self.assertEqual(result['status'], 'validated', result)
        for identity in ('off-plan-run', 'old-off-plan'):
            self.assertEqual(self.summary(identity)['status'], 'reviewed')
            self.assertIn('recovery', self.summary(identity)['comment'])
        with self.db.read() as tx:
            self.assertEqual(tx.list('proposal'), [])
            self.assertEqual(tx.list('outcome'), [])
        self.assertEqual(len(self.transport.calls), 1)
        again, _ = self.daily(day=1)
        self.assertEqual(again['job_id'], job['job_id'])
        self.worker.process(self.scheduler, again['job_id'])
        self.assertEqual(len(self.transport.calls), 1)

    def test_114_recording_bootstrap_is_bounded_and_latest_recording_visible(self):
        for index in range(114):
            self.activity('history-%03d' % index, days=index)
        job, snapshot = self.daily()
        batch = snapshot['mandatory']['new_activity_batch']
        self.assertEqual(len(batch), 8)
        self.assertEqual(batch[0]['activity_id'], 'history-000')
        self.assertEqual(snapshot['mandatory']['activity_review_coverage']['pending_recordings'], 106)
        self.response(snapshot)
        self.assertEqual(self.worker.process(self.scheduler, job['job_id'])['status'], 'validated')
        self.assertEqual(self.summary('history-000')['status'], 'reviewed')
        self.assertEqual(self.summary('history-113')['status'], 'not_reviewed')
        next_job, next_snapshot = self.daily(day=1)
        self.assertNotEqual(next_job['job_id'], job['job_id'])
        self.assertEqual(next_snapshot['mandatory']['activity_review_coverage']['unreviewed_recordings'], 106)
        self.assertNotIn('history-000', {item['activity_id'] for item in next_snapshot['mandatory']['new_activity_batch']})

    def test_omitted_comment_is_pending_and_retry_is_once_daily_bounded(self):
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.configure_policy(tx, daily_limit=10, run_limit=10, max_attempts=4, expected_revision=1)
        self.activity('needs-comment')
        job, snapshot = self.daily()
        self.transport.response = fixtures.Response(fixtures.review())
        result = self.worker.process(self.scheduler, job['job_id'])
        self.assertEqual(result['status'], 'invalid')
        self.assertEqual(self.summary('needs-comment')['status'], 'invalid_response')
        self.assertIsNone(self.summary('needs-comment')['comment'])
        again, _ = self.daily()
        self.assertEqual(again['job_id'], job['job_id'])
        self.worker.process(self.scheduler, again['job_id'])
        self.assertEqual(len(self.transport.calls), 1)
        next_job, _ = self.daily(day=1)
        self.assertNotEqual(next_job['job_id'], job['job_id'])
        self.worker.process(self.scheduler, next_job['job_id'])
        self.assertEqual(len(self.transport.calls), 2)
        for day in (2, 3):
            next_job, _ = self.daily(day=day)
            self.worker.process(self.scheduler, next_job['job_id'])
        exhausted, _ = self.daily(day=4)
        self.assertEqual(exhausted['job_id'], next_job['job_id'])
        self.worker.process(self.scheduler, exhausted['job_id'])
        self.assertEqual(len(self.transport.calls), 4)

    def test_economical_plan_with_85_sessions_and_phases_fits_without_dropping_new_recordings(self):
        today = datetime.fromtimestamp(self.now, timezone.utc).date()
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put('plan', 'large-plan', self.principal.athlete_id, {'title': 'Fictional plan', 'goal_ids': ['goal-fictional'], 'active': True,
                'phases': [{'name': 'Fixture phase', 'purpose': 'Fictional preparation', 'start_date': (today + timedelta(days=index*7)).isoformat(), 'end_date': (today + timedelta(days=index*7+6)).isoformat()} for index in range(10)]}, 0)
            for index in range(85):
                tx.put('session', 'session-%03d' % index, self.principal.athlete_id, {'plan_id': 'large-plan', 'sport': 'running',
                    'date': (today + timedelta(days=index//3)).isoformat(), 'duration_minutes': 20, 'instructions': 'Synthetic optional coaching prose ' * 60}, 0)
        self.activity('newest-off-plan')
        _, snapshot = self.daily()
        self.assertEqual([item['activity_id'] for item in snapshot['mandatory']['new_activity_batch']], ['newest-off-plan'])
        self.assertEqual(len(snapshot['mandatory']['plans'][0]['payload']['phases']), 10)
        self.assertLessEqual(snapshot['budget']['estimated_input_tokens'], snapshot['budget']['max_input_tokens'])
        self.assertGreater(snapshot['selection']['omitted_session_prescriptions'], 0)

    def test_unknown_submission_holds_only_identical_recordings_and_new_work_proceeds(self):
        self.activity('uncertain')
        job, _ = self.daily()
        self.transport.error = requests.ReadTimeout('synthetic timeout')
        self.assertEqual(self.worker.process(self.scheduler, job['job_id'])['status'], 'provider_result_unknown')
        self.activity('new-unrelated')
        next_job, snapshot = self.daily(day=1)
        self.assertNotEqual(next_job['job_id'], job['job_id'])
        self.assertEqual([item['activity_id'] for item in snapshot['mandatory']['new_activity_batch']], ['new-unrelated'])
        self.assertEqual(snapshot['mandatory']['activity_review_coverage']['held_unknown_submission'], 1)
        self.transport.error = None
        self.response(snapshot)
        self.assertEqual(self.worker.process(self.scheduler, next_job['job_id'])['status'], 'validated')
        self.assertEqual(self.summary('uncertain')['status'], 'provider_result_unknown')
        self.assertTrue(self.summary('uncertain')['action_required'])
        self.assertEqual(self.summary('new-unrelated')['status'], 'reviewed')
        self.assertEqual(len(self.transport.calls), 2)

    def test_changed_recording_is_stale_and_budget_failure_does_not_spend(self):
        self.activity('changed')
        job, snapshot = self.daily()
        self.response(snapshot)
        self.worker.process(self.scheduler, job['job_id'])
        self.activity('changed', revision=1, distance_m=6000)
        self.assertEqual(self.summary('changed')['status'], 'stale')
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.configure_policy(tx, daily_limit=1, run_limit=1, max_attempts=4, expected_revision=1)
        next_job, snapshot = self.daily(day=1)
        self.response(snapshot)
        self.assertEqual(self.worker.process(self.scheduler, next_job['job_id'])['status'], 'budget_exhausted')
        self.assertEqual(self.summary('changed')['status'], 'budget_exhausted')
        self.assertTrue(self.summary('changed')['action_required'])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertIn('recovery', self.summary('changed')['comment'])

    def test_source_scope_and_unknowns_survive_and_late_change_prevents_saved_comment(self):
        self.activity('unknown-date', start_date=None, duration_seconds=None, distance_m=None)
        self.activity('unapproved', source='legacy-unapproved')
        job, snapshot = self.daily()
        batch = snapshot['mandatory']['new_activity_batch']
        self.assertEqual([item['activity_id'] for item in batch], ['unknown-date'])
        self.assertIsNone(batch[0]['recording']['payload']['start_date'])
        self.assertIsNone(batch[0]['recording']['payload']['distance_m'])
        self.assertIn('unknown', batch[0]['missing_fields'])
        self.response(snapshot)
        result = self.worker.process(self.scheduler, job['job_id'],
            after_response=lambda attempt: self.activity('unknown-date', revision=1, distance_m=6000))
        self.assertEqual(result['status'], 'stale')
        saved = self.summary('unknown-date')
        self.assertEqual(saved['status'], 'stale_context')
        self.assertIsNone(saved['comment'])
