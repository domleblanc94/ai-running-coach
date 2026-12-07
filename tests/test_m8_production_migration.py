"""Streaming preservation, explicit offline migration and reviewed activation fixtures."""
from contextlib import closing
import hashlib
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from multisport_coach.production_migration import (create_preservation, verify_preservation, import_preservation, migration_review, activate_migration, complete_activation, validate_activation, restore_preservation)
from multisport_coach.migration import MigrationConflict
from multisport_coach.storage import Database, StorageError
from multisport_coach.domain import Principal
from multisport_coach.host_runtime import HostRuntime

class ProductionMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.original = self.source / 'legacy.sqlite'
        with closing(sqlite3.connect(self.original)) as connection:
            connection.executescript("CREATE TABLE activities(id INTEGER PRIMARY KEY,type TEXT,source TEXT,source_activity_id TEXT,distance_m REAL,elapsed_time_s REAL,notes TEXT,raw_splits_json TEXT); INSERT INTO activities VALUES(1,'running','garmin_personal','synthetic-1',0,600,'explicit synthetic note','[{\"distance\":0}]'); CREATE TABLE unknown_history(value BLOB); INSERT INTO unknown_history VALUES(X'00FF'); CREATE TABLE athlete_checkins(id TEXT,reported_on TEXT,activity_id INTEGER,comment TEXT,feedback_json TEXT,created_at TEXT); INSERT INTO athlete_checkins VALUES('report-a','2026-12-03',1,'Explicit synthetic athlete report','{\"rpe\":3}','2026-12-03T12:00:00+00:00');")
            connection.commit()
        (self.source / 'athlete.md').write_text('# Fictional athlete\n**Training Mode:** running\n**Timezone:** UTC\n**Heart Rate Zones:** Unknown\n', encoding='utf-8')
        (self.source / 'training_plan.json').write_text(json.dumps({'sessions': [{'id': 'synthetic-session', 'date': '2026-12-20', 'sport': 'running', 'instructions': 'Explicit legacy easy run', 'duration_minutes': 20}]}))
        self.principal = Principal('local', 'synthetic-human', 'synthetic-athlete')

    def preserve(self):
        return create_preservation(self.original, self.root / 'bundle', required_files=('athlete.md', 'training_plan.json'), source_quiesced=True)

    def migrate(self, settings=None):
        self.preserve()
        result = import_preservation(self.root / 'bundle', self.root / 'target', athlete_id=self.principal.athlete_id, legacy_settings=settings)
        return Database(result['database'])

    def decisions(self, review):
        return {item['id']: item['payload']['allowed_dispositions'][0] for item in review['blockers']}

    def test_preservation_keeps_original_types_unknown_tables_and_sources_unchanged(self):
        before = hashlib.sha256(self.original.read_bytes()).hexdigest()
        result = self.preserve()
        manifest = verify_preservation(self.root / 'bundle')
        self.assertEqual(result['rows'], 3)
        self.assertEqual(manifest['inventory']['tables']['unknown_history']['count'], 1)
        self.assertEqual(hashlib.sha256(self.original.read_bytes()).hexdigest(), before)
        with closing(sqlite3.connect(self.root / 'bundle' / 'snapshot.sqlite')) as connection:
            self.assertEqual(connection.execute('SELECT value FROM unknown_history').fetchone()[0], b'\x00\xff')
        with self.assertRaises(MigrationConflict):
            create_preservation(self.original, self.root / 'other')
        with self.assertRaises(MigrationConflict):
            create_preservation(self.original, self.source / 'zz', source_quiesced=True)

    def test_live_wal_bytes_are_captured_without_source_checkpoint_or_write(self):
        connection = sqlite3.connect(self.original)
        try:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('INSERT INTO unknown_history VALUES(?)', (b'committed-wal',))
            connection.commit()
            before = {suffix: Path(str(self.original) + suffix).read_bytes() for suffix in ('', '-wal', '-shm')}
            self.preserve()
            for suffix, data in before.items():
                self.assertEqual(Path(str(self.original) + suffix).read_bytes(), data)
            manifest = verify_preservation(self.root / 'bundle')
            self.assertEqual(manifest['inventory']['tables']['unknown_history']['count'], 2)
            self.assertIn('source.sqlite-wal', manifest['originals'])
        finally:
            connection.close()

    def test_streaming_accepts_database_above_old_synthetic_size_cap(self):
        with closing(sqlite3.connect(self.original)) as connection:
            connection.execute('INSERT INTO unknown_history VALUES(zeroblob(?))', (9 * 1024 * 1024,))
            connection.commit()
        self.assertGreater(self.original.stat().st_size, 8 * 1024 * 1024)
        self.preserve()
        self.assertEqual(verify_preservation(self.root / 'bundle')['inventory']['tables']['unknown_history']['count'], 2)

    def test_offline_import_retains_unknown_mode_unbound_source_and_staged_reports(self):
        database = self.migrate()
        with database.read() as tx:
            self.assertIsNone(tx.get('profile', 'legacy-profile')['payload']['mode'])
            activity = tx.get('activity', 'legacy-activity-1')['payload']
            self.assertEqual(activity['distance_m'], 0)
            self.assertEqual(activity['account_scope'], 'legacy-unbound')
            self.assertNotIn('raw_splits_json', activity)
            self.assertEqual(tx.count('migration_supported_report'), 1)
            self.assertEqual(tx.count('report'), 0)
            self.assertFalse(tx.list('plan')[0]['payload']['active'])
        with HostRuntime(database, provider_factory=lambda *args: self.fail('No private-data external calls')) as runtime:
            with self.assertRaises(StorageError):
                runtime.run_tick('provider', lambda *args: None)
        self.assertTrue((self.root / 'target' / '.migration-pending').exists())

    def test_explicit_low_token_survives_and_activation_is_fenced_reviewed_hashed(self):
        database = self.migrate({'mode': 'economical'})
        review = migration_review(database, self.principal)
        with database.owner('synthetic-reviewer') as lease:
            with self.assertRaises(StorageError):
                activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=False)
            receipt = activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=True)
        self.assertEqual(receipt['mode'], 'low_token')
        self.assertEqual(validate_activation(database), receipt)
        self.assertFalse((self.root / 'target' / '.migration-pending').exists())
        with database.read() as tx:
            self.assertEqual(tx.count('report'), 1)
            self.assertEqual(tx.get('activity', 'legacy-activity-1')['payload']['account_scope'], 'legacy-unbound')
        path = self.root / 'target' / 'canonical-activation.json'
        tampered = dict(receipt, mode='advanced')
        path.write_text(json.dumps(tampered))
        with self.assertRaises(MigrationConflict):
            validate_activation(database)

    def test_stale_checkpoint_and_archive_only_reports_never_become_active_facts(self):
        database = self.migrate({'mode': 'advanced'})
        old = migration_review(database, self.principal)
        with database.owner('synthetic-reviewer') as lease:
            with database.transaction(lease) as tx:
                tx.put('chart', 'synthetic-new-chart', self.principal.athlete_id, {}, 0)
            with self.assertRaises(StorageError):
                activate_migration(database, lease, self.principal, checkpoint=old['checkpoint'], decisions=self.decisions(old), old_scheduler_disabled=True)
            review = migration_review(database, self.principal)
            choices = self.decisions(review)
            for item in review['blockers']:
                if 'archive_only' in item['payload']['allowed_dispositions']:
                    choices[item['id']] = 'archive_only'
            activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=choices, old_scheduler_disabled=True)
        with database.read() as tx:
            self.assertEqual(tx.count('report'), 0)
            self.assertFalse(tx.list('plan')[0]['payload']['active'])

    def test_tamper_and_missing_files_fail_before_import_or_restore_target(self):
        self.preserve()
        (self.root / 'bundle' / 'files' / 'athlete.md').write_text('tampered')
        for action in (lambda: import_preservation(self.root / 'bundle', self.root / 'bad-target'), lambda: restore_preservation(self.root / 'bundle', self.root / 'bad-restore')):
            with self.assertRaises(MigrationConflict):
                action()
        self.assertFalse((self.root / 'bad-target').exists())
        self.assertFalse((self.root / 'bad-restore').exists())

    def test_rollback_is_non_overwriting_and_offline_with_exact_rows(self):
        self.preserve()
        receipt = restore_preservation(self.root / 'bundle', self.root / 'rollback')
        self.assertFalse(receipt['external_calls_enabled'])
        self.assertTrue((self.root / 'rollback' / '.offline').exists())
        with closing(sqlite3.connect(self.root / 'rollback' / 'database.sqlite')) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM activities').fetchone()[0], 1)
        with self.assertRaises(MigrationConflict):
            restore_preservation(self.root / 'bundle', self.root / 'rollback')

    def test_activation_publication_failure_stays_offline_and_recovers_exact_receipt(self):
        database = self.migrate({'mode': 'advanced'})
        review = migration_review(database, self.principal)
        with database.owner('synthetic-reviewer') as lease:
            with patch('multisport_coach.production_migration._json_write', side_effect=OSError('synthetic publication interruption')):
                with self.assertRaises(OSError):
                    activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=True)
            self.assertTrue((self.root / 'target' / '.migration-pending').exists())
            with self.assertRaises(MigrationConflict):
                validate_activation(database)
            with database.read() as tx:
                receipt_hash = tx.get('migration_state', 'migration-state')['payload']['receipt_hash']
            receipt = complete_activation(database, lease, self.principal, receipt_hash=receipt_hash)
        self.assertEqual(validate_activation(database), receipt)

    def test_activation_rechecks_checkpoint_before_publishing_receipt(self):
        from multisport_coach.production_migration import _publish_activation
        database = self.migrate({'mode': 'advanced'})
        review = migration_review(database, self.principal)
        def concurrent_change(database, lease, receipt):
            with database.transaction(lease) as tx:
                tx.put('chart', 'publication-race', self.principal.athlete_id, {}, 0)
            return _publish_activation(database, lease, receipt)
        with database.owner('synthetic-reviewer') as lease:
            with patch('multisport_coach.production_migration._publish_activation', side_effect=concurrent_change):
                with self.assertRaises(StorageError) as caught:
                    activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=True)
            self.assertEqual(caught.exception.code, 'stale_revision')
        self.assertTrue((self.root / 'target' / '.migration-pending').exists())
        self.assertFalse((self.root / 'target' / 'canonical-activation.json').exists())

    def test_activation_rechecks_current_lease_before_publishing_receipt(self):
        from multisport_coach.production_migration import _publish_activation
        database = self.migrate({'mode': 'advanced'})
        review = migration_review(database, self.principal)
        def expire_owner(database, lease, receipt):
            with closing(sqlite3.connect(database.path)) as connection:
                connection.execute('UPDATE workspace_owner SET expires_at=0 WHERE singleton=1')
                connection.commit()
            return _publish_activation(database, lease, receipt)
        with database.owner('synthetic-reviewer') as lease:
            with patch('multisport_coach.production_migration._publish_activation', side_effect=expire_owner):
                with self.assertRaises(StorageError):
                    activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=True)
        self.assertTrue((self.root / 'target' / '.migration-pending').exists())
        self.assertFalse((self.root / 'target' / 'canonical-activation.json').exists())

    def test_archived_settings_and_current_day_spend_survive_with_audited_extra(self):
        from multisport_coach.storage.coaching_repository import CoachingRepository
        now = datetime.now(timezone.utc)
        with closing(sqlite3.connect(self.original)) as connection:
            connection.execute('CREATE TABLE coach_api_requests(started_at TEXT,status TEXT)')
            connection.executemany('INSERT INTO coach_api_requests VALUES(?,?)', [(now.isoformat(), 'complete'), (now.isoformat(), 'submitted'), ((now - timedelta(days=1)).isoformat(), 'complete')])
            connection.commit()
        (self.source / '.env').write_text('COACH_PLANNING_MODE=economical\nCOACH_PROVIDER=openai\nCOACH_MODELS=synthetic-model\nCOACH_MAX_DAILY_REQUESTS=2\nOPENAI_API_KEY=synthetic-private-value\n')
        create_preservation(self.original, self.root / 'bundle', required_files=('athlete.md', 'training_plan.json', '.env'), source_quiesced=True)
        (self.source / '.env').write_text('COACH_PLANNING_MODE=advanced\nCOACH_MAX_DAILY_REQUESTS=100\n')
        imported = import_preservation(self.root / 'bundle', self.root / 'target', athlete_id=self.principal.athlete_id)
        database = Database(imported['database'])
        review = migration_review(database, self.principal)
        self.assertEqual(review['legacy_configuration']['settings']['COACH_MAX_DAILY_REQUESTS'], '2')
        self.assertNotIn('synthetic-private-value', json.dumps(review))
        self.assertEqual(review['budget_reconciliation']['known_request_count'], 2)
        self.assertEqual(review['budget_reconciliation']['uncertain_request_count'], 1)
        repository = CoachingRepository(database)
        with database.owner('budget-review') as lease:
            with database.transaction(lease) as tx:
                self.assertEqual(tx.get('profile', 'legacy-profile')['payload']['mode'], 'low_token')
                budget = repository.budget_status(tx, run_id='new-run')
                self.assertEqual((budget['used'], budget['run_used'], budget['run_limit']), (2, 0, 3))
                repository.configure_policy(tx, daily_limit=3, run_limit=3, expected_revision=1, actor='human')
            granted = repository.grant_extra(lease, utc_day=now.date().isoformat(), amount=1, actor='human', reason='One explicit post-upgrade test', request_id='extra-once')
            self.assertEqual(granted['budget']['used'], 2)
            self.assertEqual(granted['budget']['extra_allowance'], 1)
            with database.read() as tx:
                following = repository.budget_status(tx, utc_day=(now + timedelta(days=1)).date().isoformat())
                self.assertEqual(following['used'], 0)
                self.assertEqual(following['extra_allowance'], 0)

    def test_unknown_legacy_budget_exhausts_only_base_allowance_and_extra_still_works(self):
        from multisport_coach.storage.coaching_repository import CoachingRepository
        database = self.migrate({'mode': 'advanced'})
        repository = CoachingRepository(database)
        with database.owner('budget-review') as lease:
            with database.transaction(lease) as tx:
                repository.configure_policy(tx, daily_limit=5, run_limit=3, expected_revision=1, actor='human')
                status = repository.budget_status(tx, run_id='fresh-run')
                self.assertEqual((status['used'], status['run_used']), (5, 0))
                self.assertEqual(status['legacy_budget']['budget_mode'], 'unknown_day_base_exhausted')
            granted = repository.grant_extra(lease, utc_day=status['utc_day'], amount=1, actor='human', reason='Explicit bounded test', request_id='extra-once')
            self.assertEqual(granted['budget']['daily_limit'] + granted['budget']['extra_allowance'] - granted['budget']['used'], 1)
            with database.transaction(lease) as tx:
                repository.configure_policy(tx, daily_limit=10, run_limit=3, expected_revision=2, actor='human')
                changed = repository.budget_status(tx)
                self.assertEqual(changed['used'], 10)
                self.assertEqual(changed['extra_allowance'], 1)

    def test_human_review_exposes_actual_mapped_values_and_bounded_session_pages(self):
        from multisport_coach.production_migration import migration_session_preview
        sessions = [{'id': 'review-session-%02d' % index, 'date': '2026-12-20', 'sport': 'running', 'instructions': 'Explicit mapped session %d' % index, 'duration_minutes': 20 + index} for index in range(25)]
        (self.source / 'training_plan.json').write_text(json.dumps({'id': 'review-plan', 'title': 'Actual imported plan', 'sessions': sessions}))
        database = self.migrate({'mode': 'advanced'})
        review = migration_review(database, self.principal)
        preview = review['mapped_preview']
        self.assertEqual(preview['profiles'][0]['payload']['timezone'], 'UTC')
        self.assertEqual(preview['profiles'][0]['payload']['mode'], 'advanced')
        self.assertNotIn('original_fields', preview['profiles'][0]['payload']['reconciliation'])
        plan = preview['plans'][0]
        self.assertEqual(plan['payload']['title'], 'Actual imported plan')
        self.assertFalse(plan['payload']['active'])
        self.assertEqual(plan['session_count'], 25)
        self.assertEqual(len(plan['sessions']), 20)
        self.assertEqual(plan['sessions'][0]['payload']['instructions'], 'Explicit mapped session 0')
        following = migration_session_preview(database, self.principal, plan_id='review-plan', offset=plan['next_offset'])
        self.assertEqual(len(following['sessions']), 5)
        self.assertIsNone(following['next_offset'])
        self.assertEqual(following['checkpoint'], review['checkpoint'])
        self.assertEqual(preview['activity_summary']['count'], 1)
        self.assertIn('unbound', preview['activity_summary']['source_eligibility'])
        self.assertLess(len(json.dumps(preview).encode()), 192 * 1024 + 2048)
        with self.assertRaises(StorageError):
            migration_session_preview(database, Principal('local', 'other-human', 'other-athlete'), plan_id='review-plan')

    def test_canonical_backup_discovers_private_blobs_and_restores_offline(self):
        from multisport_coach.storage.race_repository import RaceRepository
        database = Database(self.source / 'canonical.sqlite')
        database.initialize()
        repository = RaceRepository(database)
        with database.owner('synthetic-course-owner') as lease:
            with database.transaction(lease) as tx:
                tx.put('event', 'synthetic-event', 'synthetic-athlete', {'sport': 'running'}, 0)
                version = repository.add_course_version(tx, 'synthetic-athlete', 'synthetic-event', 'synthetic-course', 'synthetic-version', {'points': [{'lat': 0.0, 'lon': 0.0}]}, {'coverage': 'unknown'})
        result = create_preservation(Path(database.path), self.root / 'canonical-backup', source_quiesced=True)
        manifest = verify_preservation(self.root / 'canonical-backup')
        self.assertEqual(len(manifest['files']), 1)
        restore_preservation(self.root / 'canonical-backup', self.root / 'canonical-restore')
        restored = Database(self.root / 'canonical-restore' / 'database.sqlite')
        with restored.read() as tx:
            self.assertEqual(RaceRepository(restored).get_course_version(tx, 'synthetic-athlete', 'synthetic-version')['route'], {'points': [{'lat': 0.0, 'lon': 0.0}]})
        self.assertTrue((self.root / 'canonical-restore' / '.offline').exists())


    def test_lost_pending_marker_and_missing_or_changed_receipt_never_enable_effects(self):
        database = self.migrate({'mode': 'advanced'})
        (self.root / 'target' / '.migration-pending').unlink()
        factory = lambda *args: self.fail('Migration is not activated')
        with HostRuntime(database, provider_factory=factory) as runtime:
            with self.assertRaises(StorageError):
                runtime.run_tick('provider', lambda *args: self.fail('No effect'))
        # Restore the fixed pending guard, then perform an actual reviewed activation.
        (self.root / 'target' / '.migration-pending').touch()
        review = migration_review(database, self.principal)
        with database.owner('synthetic-reviewer') as lease:
            receipt = activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=True)
        path = self.root / 'target' / 'canonical-activation.json'
        original = path.read_bytes()
        with HostRuntime(database, provider_factory=factory) as runtime:
            path.unlink()
            with self.assertRaises(StorageError):
                runtime.run_tick('provider', lambda *args: self.fail('No effect'))
            path.write_bytes(original)
            path.write_text(json.dumps(dict(receipt, mode='changed')))
            with self.assertRaises(StorageError):
                runtime.run_tick('provider', lambda *args: self.fail('No effect'))
            path.write_bytes(original)
            manifest = self.root / 'target' / 'private-preservation' / 'manifest.json'
            manifest.write_text(manifest.read_text() + ' ')
            with self.assertRaises(StorageError):
                runtime.run_tick('provider', lambda *args: self.fail('No effect'))

    def test_multiple_plans_require_selection_and_counts_reflect_committed_rows(self):
        (self.source / 'plan.json').write_text(json.dumps({'id': 'other-plan', 'sessions': [{'id': 'other-good-session', 'date': '2026-12-21', 'sport': 'running', 'instructions': 'Explicit fixture'}, {'id': 'broken-session', 'date': 'bad-date', 'sport': 'running', 'instructions': 'Invalid fixture'}]}))
        # This separate file conflicts with the first plan identity and cannot add rows.
        (self.source / 'zz').mkdir()
        (self.source / 'zz' / 'plan.json').write_text(json.dumps({'id': 'other-plan', 'sessions': [{'id': 'must-not-commit', 'date': '2026-12-22', 'sport': 'running', 'instructions': 'Conflict fixture'}]}))
        create_preservation(self.original, self.root / 'bundle', required_files=('athlete.md', 'training_plan.json', 'plan.json', 'zz/plan.json'), source_quiesced=True)
        result = import_preservation(self.root / 'bundle', self.root / 'target', athlete_id=self.principal.athlete_id, legacy_settings={'mode': 'advanced'})
        database = Database(result['database'])
        with database.read() as tx:
            self.assertEqual(result['counts']['sessions'], tx.count('session', self.principal.athlete_id))
            self.assertEqual(result['counts']['sessions'], 2)
            self.assertIsNone(tx.get('session', 'must-not-commit'))
        review = migration_review(database, self.principal)
        with database.owner('synthetic-reviewer') as lease:
            with self.assertRaises(StorageError) as caught:
                activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=True)
            self.assertEqual(caught.exception.details['reason'], 'select_single_active_plan')
            activate_migration(database, lease, self.principal, checkpoint=review['checkpoint'], decisions=self.decisions(review), old_scheduler_disabled=True, selected_plan_id='other-plan')
        with database.read() as tx:
            self.assertEqual([plan['id'] for plan in tx.list('plan') if plan['payload']['active']], ['other-plan'])


if __name__ == '__main__':
    unittest.main()
