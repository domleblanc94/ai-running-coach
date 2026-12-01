import json
from pathlib import Path
import tempfile
import unittest

from multisport_coach.projections import enqueue_canonical_export, publish_next, read_plan_export
from multisport_coach.storage import Database, StorageError, digest


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = Database(self.root / 'canonical.sqlite')
        self.db.initialize()
        self.owner = self.db.owner('renderer')
        self.lease = self.owner.__enter__()
        self.output = self.root / 'private-exports'
        with self.db.transaction(self.lease) as tx:
            tx.put('profile', 'p', 'athlete', {'timezone': 'UTC', 'mode': 'advanced'}, 0)
            tx.put('plan', 'plan', 'athlete', {'title': 'Fictional block', 'goal_ids': [], 'dependencies': {}}, 0)
            tx.put('session', 's', 'athlete', {'plan_id': 'plan', 'sport': 'running', 'date': '2026-12-02', 'instructions': 'Easy effort', 'duration_minutes': 0, 'distance_m': None}, 0)
            self.outbox_id = enqueue_canonical_export(tx, 'athlete')

    def tearDown(self):
        self.owner.__exit__(None, None, None)
        self.temp.cleanup()

    def _current(self):
        root = self.output / digest('athlete')
        manifest = json.loads((root / 'current.json').read_text(encoding='utf-8'))
        return manifest, root / manifest['bundle']

    def test_current_plan_profile_revision_labels_and_null_zero_roundtrip(self):
        manifest = publish_next(self.db, self.lease, self.output)
        current, bundle = self._current()
        self.assertEqual(manifest, current)
        plan = json.loads((bundle / 'training_plan.json').read_text(encoding='utf-8'))
        self.assertEqual(plan['sessions'][0]['duration_minutes'], 0)
        self.assertIsNone(plan['sessions'][0]['distance_m'])
        self.assertEqual(plan['_canonical']['source_revisions'], manifest['source_revisions'])
        self.assertIn('**Timezone:** UTC', (bundle / 'athlete.md').read_text(encoding='utf-8'))
        self.assertIsNone(publish_next(self.db, self.lease, self.output))

    def test_explicit_m2_format_roundtrip_readable_markdown_and_reject_legacy_newer(self):
        publish_next(self.db, self.lease, self.output)
        _, bundle = self._current()
        payload = read_plan_export(bundle / 'training_plan.json')
        self.assertEqual(payload['format'], 'multisport-coach.canonical-plan')
        self.assertNotIn('schema_version', payload)
        markdown = (bundle / 'training_plan.md').read_text(encoding='utf-8')
        self.assertIn('Duration minutes: 0', markdown)
        self.assertIn('Distance metres: unknown', markdown)
        self.assertIn('Easy effort', markdown)
        self.assertIn('partial export does not activate coaching', (bundle / 'athlete.md').read_text(encoding='utf-8'))
        for invalid in [{'schema_version': 1, 'sessions': []}, dict(payload, format_version=2)]:
            path = self.root / 'unsupported.json'
            path.write_text(json.dumps(invalid), encoding='utf-8')
            with self.assertRaises(StorageError) as raised:
                read_plan_export(path)
            self.assertEqual(raised.exception.code, 'unsupported_version')

    def test_interruption_before_and_after_pointer_recovers_same_outbox(self):
        for stage in ['after_bundle', 'after_pointer']:
            with self.subTest(stage=stage):
                def crash(point):
                    if point == stage:
                        raise RuntimeError('simulated worker crash')
                with self.assertRaises(RuntimeError):
                    publish_next(self.db, self.lease, self.output, _fault=crash)
                with self.db.read() as tx:
                    row = tx.connection.execute('SELECT * FROM outbox WHERE id=?', (self.outbox_id,)).fetchone()
                    self.assertEqual(row['state'], 'failed')
                    self.assertEqual(tx.get('plan', 'plan')['revision'], 1)
        manifest = publish_next(self.db, self.lease, self.output)
        self.assertEqual(manifest['outbox_id'], self.outbox_id)
        self.assertEqual(len(list((self.output / digest('athlete')).glob('[0-9a-f]' * 64))), 1)

    def test_external_edit_detected_without_overwrite_or_authority_change(self):
        publish_next(self.db, self.lease, self.output)
        _, bundle = self._current()
        path = bundle / 'athlete.md'
        path.write_text('manual changed export', encoding='utf-8')
        with self.db.transaction(self.lease) as tx:
            tx.put('profile', 'p', 'athlete', {'timezone': 'UTC', 'mode': 'low_token'}, 1)
            enqueue_canonical_export(tx, 'athlete')
        with self.assertRaises(StorageError) as raised:
            publish_next(self.db, self.lease, self.output)
        self.assertEqual(raised.exception.code, 'projection_conflict')
        self.assertEqual(path.read_text(encoding='utf-8'), 'manual changed export')
        with self.db.read() as tx:
            self.assertEqual(tx.get('profile', 'p')['payload']['mode'], 'low_token')

    def test_delayed_old_worker_cannot_replace_newer_published_pointer(self):
        def interleave(stage):
            if stage != 'after_bundle':
                return
            publish_next(self.db, self.lease, self.output)
            with self.db.transaction(self.lease) as tx:
                tx.put('profile', 'p', 'athlete', {'timezone': 'UTC', 'mode': 'low_token'}, 1)
                enqueue_canonical_export(tx, 'athlete')
            publish_next(self.db, self.lease, self.output)
        with self.assertRaises(StorageError) as raised:
            publish_next(self.db, self.lease, self.output, _fault=interleave)
        self.assertEqual(raised.exception.code, 'stale_revision')
        manifest, bundle = self._current()
        self.assertGreater(manifest['outbox_id'], self.outbox_id)
        self.assertIn('low_token', (bundle / 'athlete.md').read_text(encoding='utf-8'))

    def test_material_watermarks_are_scoped_monotonic_and_rollback_atomically(self):
        with self.db.read() as tx:
            original = tx.collection_vector('athlete', {'profile', 'session'})
        with self.assertRaises(RuntimeError):
            with self.db.transaction(self.lease) as tx:
                tx.put('profile', 'p', 'athlete', {'timezone': 'Europe/London'}, 1)
                raise RuntimeError('rollback')
        with self.db.transaction(self.lease) as tx:
            self.assertEqual(tx.collection_vector('athlete', {'profile', 'session'}), original)
            tx.put('proposal', 'proposal', 'athlete', {}, 0)
            tx.put('profile', 'another', 'other-athlete', {}, 0)
            self.assertEqual(tx.collection_vector('athlete', {'profile', 'session'}), original)
            self.assertEqual(tx.count('session', 'athlete'), 1)
            self.assertEqual(tx.list('session', 'athlete', limit=0), [])


if __name__ == '__main__':
    unittest.main()
