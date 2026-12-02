from contextlib import closing
import concurrent.futures
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from multisport_coach.storage import Database, StorageError
from multisport_coach.storage.database import MIGRATIONS


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'canonical.sqlite'
        self.db = Database(self.path)
        self.db.initialize()
        self.lease = self.db.acquire_lease('worker', now=100, ttl=100)

    def tearDown(self):
        self.temp.cleanup()

    def test_migrations_noop_checksum_newer_and_atomic_rollback(self):
        self.db.initialize()
        with self.assertRaises(StorageError) as raised:
            self.db.initialize(((1, ('CREATE TABLE wrong(x)',)),) + MIGRATIONS[1:])
        self.assertEqual(raised.exception.code, 'migration_checksum_mismatch')
        with self.assertRaises(sqlite3.OperationalError):
            self.db.initialize(MIGRATIONS + ((len(MIGRATIONS)+1, ('CREATE TABLE partial(x)', 'INVALID SQL')),))
        with self.db.read() as tx:
            self.assertIsNone(tx.connection.execute("SELECT name FROM sqlite_master WHERE name='partial'").fetchone())
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("INSERT INTO schema_migrations VALUES(99,'future',0)")
            connection.commit()
        with self.assertRaises(StorageError) as raised:
            self.db.initialize()
        self.assertEqual(raised.exception.code, 'unsupported_version')

    def test_lease_takeover_and_independent_connection_fencing(self):
        other = Database(self.path)
        with self.assertRaises(StorageError):
            other.acquire_lease('other', now=101)
        newer = other.acquire_lease('other', now=201, ttl=50)
        self.assertGreater(newer.token, self.lease.token)
        with self.assertRaises(StorageError):
            with self.db.transaction(self.lease, now=202) as tx:
                tx.put('profile', 'p', 'a', {}, 0)
        with other.transaction(newer, now=202) as tx:
            tx.put('profile', 'p', 'a', {'load': None, 'reason': 'unknown'}, 0)

    def test_receipt_atomicity_retry_conflict_and_immutable_history(self):
        with self.db.transaction(self.lease, now=101) as tx:
            def fail():
                tx.put('profile', 'p', 'a', {}, 0)
                raise ValueError('invalid')
            with self.assertRaises(ValueError):
                tx.command('a:update', 'r', {}, fail)
            self.assertIsNone(tx.get('profile', 'p'))
            result = tx.command('a:update', 'r', {}, lambda: tx.put('profile', 'p', 'a', {'load': 0}, 0))
        with self.db.transaction(self.lease, now=102) as tx:
            replay = tx.command('a:update', 'r', {}, lambda: self.fail('replayed callback'))
            self.assertEqual(result, replay)
            with self.assertRaises(StorageError):
                tx.command('a:update', 'r', {'different': True}, lambda: {})
            tx.put('profile', 'p', 'a', {'load': None}, 1)
            with self.assertRaises(sqlite3.IntegrityError):
                tx.connection.execute("DELETE FROM revisions")
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM revisions').fetchone()[0], 2)

    def test_two_concurrent_commands_replay_one_effect(self):
        def write():
            db = Database(self.path)
            with db.transaction(self.lease, now=101) as tx:
                return tx.command('scope', 'same', {'v': 1}, lambda: tx.put('report', 'r', 'a', {'rpe': 5}, 0))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: write(), range(2)))
        self.assertEqual(results[0], results[1])
        with self.db.read() as tx:
            self.assertEqual(len(tx.list('report')), 1)

    def test_read_missing_never_creates_and_live_schema_change_rejects_writes(self):
        missing = self.path.parent / 'missing.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            with Database(missing).read():
                pass
        self.assertFalse(missing.exists())
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("INSERT INTO schema_migrations VALUES(99,'future',0)")
            connection.commit()
        with self.assertRaises(StorageError):
            self.db.acquire_lease('worker', now=101)
        with self.assertRaises(StorageError):
            with self.db.transaction(self.lease, now=101):
                pass

    def test_os_owner_excludes_same_name_subprocess_and_releases_after_error(self):
        # The owner string is deliberately identical; the OS lock must still exclude it.
        script = "from multisport_coach.storage import Database,StorageError; import sys; db=Database(sys.argv[1]);\ntry:\n with db.owner('same'):\n  sys.exit(4)\nexcept StorageError as error:\n sys.exit(0 if error.code=='busy' else 5)"
        with self.assertRaises(RuntimeError):
            with self.db.owner('same') as old:
                result = subprocess.run([sys.executable, '-c', script, str(self.path)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                with self.assertRaises(StorageError):
                    with Database(self.path).owner('same'):
                        pass
                raise RuntimeError('worker fails')
        with self.db.owner('same') as new:
            self.assertGreater(new.token, old.token)
            with self.assertRaises(StorageError):
                with self.db.transaction(old):
                    pass
            with self.db.transaction(new) as tx:
                tx.put('report', 'after-handover', 'a', {}, 0)

    def test_invalid_lease_times_and_installation_rebinding_rejected(self):
        for value in [float('nan'), float('inf'), -1, 0]:
            with self.assertRaises(StorageError):
                self.db.acquire_lease('worker', ttl=value)
        with self.assertRaises(StorageError):
            Database(self.path, installation_id='another').acquire_lease('worker', now=101)

    def test_aliases_and_outbox_commit_with_state(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction(self.lease, now=101) as tx:
                tx.put('activity', 'a', 'athlete', {'distance_m': None}, 0)
                tx.alias('garmin:account', '123', 'activity', 'a')
                tx.enqueue_projection('plan', {'plan:p': 1}, {'sessions': []})
                raise RuntimeError('crash before commit')
        with self.db.read() as tx:
            self.assertIsNone(tx.get('activity', 'a'))
            self.assertIsNone(tx.resolve_alias('garmin:account', '123'))
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
