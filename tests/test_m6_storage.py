"""Synthetic M6 private storage, publication, migration and offline recovery checks."""
import json
import os
import stat
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from multisport_coach.backup import create_backup, restore_backup, validate_backup
from multisport_coach.migration import MigrationConflict
from multisport_coach.storage import Database, StorageError
from multisport_coach.storage.database import MIGRATIONS
from multisport_coach.storage.race_artifacts import PrivateArtifactStore
from multisport_coach.storage.race_repository import RaceRepository


class RaceStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        (self.source / '.synthetic-workspace').touch()
        self.db = Database(self.source / 'database.sqlite')
        self.db.initialize()
        self.lease = self.db.acquire_lease('synthetic-race', now=100, ttl=10000)
        self.repo = RaceRepository(self.db)
        with self.db.transaction(self.lease, now=101) as tx:
            tx.put('event', 'event-a', 'athlete-a', {'sport': 'running'}, 0)
            tx.put('event', 'event-b', 'athlete-b', {'sport': 'running'}, 0)
        self.route = {'points': [{'lat': 0.0, 'lon': 0.0, 'ele': None}, {'lat': 0.001, 'lon': 0.0, 'ele': 0.0}]}

    def add(self, tx, **kwargs):
        values = dict(athlete_id='athlete-a', event_id='event-a', course_id='course-a', version_id='version-a', route=self.route, summary={'elevation_coverage': 0.5})
        values.update(kwargs)
        return self.repo.add_course_version(tx, **values)

    def test_versions_and_selected_pointer_keep_geometry_private(self):
        with self.db.transaction(self.lease, now=102) as tx:
            first = self.add(tx)
            self.assertEqual(first['route'], self.route)
            course = tx.get('course', 'course-a')
            self.assertEqual(set(course['payload']), {'event_id', 'selected_version_id'})
            self.assertNotIn('lat', json.dumps(course))
            self.add(tx, version_id='version-next', parent_version_id='version-a', expected_revision=1, summary={'elevation_coverage': 1.0})
            self.assertEqual(self.repo.selected_course(tx, 'athlete-a', 'event-a')['version_id'], 'version-next')
            self.assertEqual(self.repo.get_course_version(tx, 'athlete-a', 'version-a')['summary']['elevation_coverage'], 0.5)
            with self.assertRaises(sqlite3.IntegrityError):
                tx.connection.execute("UPDATE race_course_versions SET summary='{}'")

    @unittest.skipUnless(os.name == 'posix', 'POSIX artifact permission policy')
    def test_artifact_directories_and_files_are_private(self):
        artifact = self.repo.artifacts.put('athlete-a', b'private synthetic coordinates')
        path = self.repo.artifacts._path('athlete-a', artifact['sha256'])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for directory in (self.repo.artifacts.root, path.parent.parent, path.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_event_has_one_logical_course_and_parent_scope_is_strict(self):
        with self.db.transaction(self.lease, now=102) as tx:
            self.add(tx)
            with self.assertRaises(StorageError):
                self.add(tx, course_id='other-course', version_id='other-version')
            with self.assertRaises(StorageError):
                self.add(tx, athlete_id='athlete-b', event_id='event-b', course_id='course-b', version_id='version-b', parent_version_id='version-a')

    def test_duplicate_identity_and_changed_source_rejected(self):
        with self.db.transaction(self.lease, now=102) as tx:
            self.add(tx)
            self.add(tx)
            with self.assertRaises(StorageError) as caught:
                self.add(tx, summary={'elevation_coverage': 1.0})
            self.assertEqual(caught.exception.code, 'idempotency_conflict')
            self.assertEqual(tx.count('course', 'athlete-a'), 1)

    def test_retrieval_timestamp_only_is_nonmaterial_and_does_not_publish(self):
        with self.db.transaction(self.lease, now=102) as tx:
            first = self.add(tx, route=dict(self.route, elevation_enrichment={'retrieved_at': 'first'}), summary={'elevation_source': {'retrieved_at': 'first'}})
            vector = tx.collection_vector('athlete-a', {'course'})
            repeated = self.add(tx, route=dict(self.route, elevation_enrichment={'retrieved_at': 'later'}), summary={'elevation_source': {'retrieved_at': 'later'}})
            self.assertEqual(first['route_artifact_hash'], repeated['route_artifact_hash'])
            self.assertEqual(tx.collection_vector('athlete-a', {'course'}), vector)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM race_artifacts').fetchone()[0], 1)

    def test_cross_tenant_read_write_and_job_rejected(self):
        with self.db.transaction(self.lease, now=102) as tx:
            self.add(tx)
            self.repo.request_elevation(tx, 'athlete-a', 'version-a', 'job-a')
            for action in (lambda: self.repo.get_course_version(tx, 'athlete-b', 'version-a'), lambda: self.repo.get_elevation_job(tx, 'athlete-b', 'job-a'), lambda: self.add(tx, athlete_id='athlete-b')):
                with self.assertRaises(StorageError) as caught:
                    action()
                self.assertEqual(caught.exception.code, 'forbidden')

    def test_missing_and_corrupt_blob_never_ready(self):
        with self.db.transaction(self.lease, now=102) as tx:
            version = self.add(tx)
        path = self.repo.artifacts._path('athlete-a', version['route_artifact_hash'])
        path.write_bytes(b'corrupt')
        with self.db.read() as tx:
            with self.assertRaises(StorageError) as caught:
                self.repo.get_course_version(tx, 'athlete-a', 'version-a', include_route=False)
            self.assertEqual(caught.exception.code, 'artifact_corrupt')
        path.unlink()
        with self.db.read() as tx:
            with self.assertRaises(StorageError) as caught:
                self.repo.get_course_version(tx, 'athlete-a', 'version-a')
            self.assertEqual(caught.exception.code, 'artifact_unavailable')

    def test_interrupted_publication_has_no_database_reference(self):
        with self.db.transaction(self.lease, now=102) as tx:
            with patch('multisport_coach.storage.race_artifacts.os.link', side_effect=OSError('synthetic interruption')):
                with self.assertRaises(OSError):
                    self.add(tx)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM race_course_versions').fetchone()[0], 0)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM race_artifacts').fetchone()[0], 0)
        self.assertFalse(list(self.repo.artifacts.root.rglob('.stage-*')))

    def test_manifest_requires_published_matching_tenant_blob(self):
        blob = self.repo.artifacts.put('athlete-a', b'synthetic gpx', 'application/gpx+xml')
        with self.db.transaction(self.lease, now=102) as tx:
            with self.assertRaises(StorageError):
                self.repo.register_artifact(tx, 'athlete-b', blob)
            wrong = dict(blob, size_bytes=1)
            with self.assertRaises(StorageError):
                self.repo.register_artifact(tx, 'athlete-a', wrong)
        with self.assertRaises(StorageError):
            self.repo.artifacts.read('athlete-a', '../../escape')

    def test_durable_checkpoint_receipts_and_monotonic_cost(self):
        with self.db.transaction(self.lease, now=102) as tx:
            self.add(tx)
            job = self.repo.request_elevation(tx, 'athlete-a', 'version-a', 'job-a', deadline=500)
            checkpoint = dict(job['checkpoint'], request_count=1, decoded_bytes=123)
            self.repo.update_elevation_job(tx, 'athlete-a', 'job-a', state='running', checkpoint=checkpoint)
            receipt = self.repo.record_elevation_request(tx, 'athlete-a', 'job-a', 'req-a', decoded_bytes=123)
            self.assertEqual(receipt, self.repo.record_elevation_request(tx, 'athlete-a', 'job-a', 'req-a', decoded_bytes=123))
            with self.assertRaises(StorageError):
                self.repo.record_elevation_request(tx, 'athlete-a', 'job-a', 'req-a', decoded_bytes=124)
            with self.assertRaises(StorageError):
                self.repo.update_elevation_job(tx, 'athlete-a', 'job-a', state='retryable', checkpoint=job['checkpoint'])
        with self.db.read() as tx:
            self.assertEqual(self.repo.get_elevation_job(tx, 'athlete-a', 'job-a')['checkpoint']['decoded_bytes'], 123)

    def test_backup_copies_referenced_blobs_excludes_orphans_restores_offline(self):
        with self.db.transaction(self.lease, now=102) as tx:
            self.add(tx)
            self.repo.request_elevation(tx, 'athlete-a', 'version-a', 'job-a')
        orphan = self.repo.artifacts.put('athlete-a', b'orphan blob')
        manifest = create_backup(self.db.path, self.root / 'backup')
        self.assertEqual(len(manifest['race_artifacts']), 1)
        self.assertNotIn(orphan['sha256'], manifest['race_artifacts'].values())
        restore_backup(self.root / 'backup', self.root / 'restore')
        restored = Database(self.root / 'restore' / 'database.sqlite')
        repo = RaceRepository(restored)
        with restored.read() as tx:
            self.assertEqual(repo.get_course_version(tx, 'athlete-a', 'version-a')['route'], self.route)
            self.assertEqual(repo.get_elevation_job(tx, 'athlete-a', 'job-a')['state'], 'offline')
        (self.root / 'backup' / 'artifacts' / next(iter(manifest['race_artifacts']))).write_bytes(b'corrupt')
        with self.assertRaises(MigrationConflict):
            validate_backup(self.root / 'backup')

    def test_populated_schema_four_upgrade_and_historical_restore(self):
        old = self.root / 'old'
        old.mkdir()
        (old / '.synthetic-workspace').touch()
        database = Database(old / 'database.sqlite')
        database.initialize(migrations=MIGRATIONS[:4])
        with closing(sqlite3.connect(database.path)) as conn:
            conn.execute("INSERT INTO entities VALUES('event','historical-event','historical-athlete',1)")
            conn.execute("INSERT INTO revisions VALUES('event','historical-event',1,'{}','preserved-historical-hash',1)")
            conn.execute("INSERT INTO command_receipts VALUES('historical','request','hash','{}',1)")
            conn.commit()
            original = list(conn.execute('SELECT version,checksum FROM schema_migrations'))
            history = list(conn.execute('SELECT * FROM revisions'))
        create_backup(database.path, self.root / 'historical')
        restore_backup(self.root / 'historical', self.root / 'historical-restored')
        database.initialize()
        with closing(sqlite3.connect(database.path)) as conn:
            self.assertEqual(list(conn.execute('SELECT version,checksum FROM schema_migrations WHERE version<5')), original)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM race_course_versions').fetchone()[0], 0)
            self.assertEqual(list(conn.execute('SELECT * FROM revisions')), history)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM command_receipts').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
