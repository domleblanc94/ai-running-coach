"""Synthetic M7 ownership, renewal, dependency and offline/read-only checks."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock

from multisport_coach.host_runtime import HostRuntime, initialize_workspace
from multisport_coach.storage import Database, StorageError


class HostRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = Database(self.root / 'database.sqlite')
        initialize_workspace(self.db)

    def owner(self):
        with self.db.read() as tx:
            row = tx.connection.execute('SELECT * FROM workspace_owner').fetchone()
            return dict(row) if row else None

    def test_open_requires_explicit_setup_and_readonly_never_initializes(self):
        database = Database(self.root / 'missing.sqlite')
        for readonly in (False, True):
            with self.assertRaises(StorageError):
                with HostRuntime(database, readonly=readonly):
                    pass
        self.assertFalse(Path(database.path).exists())
        self.assertFalse(Path(database.path + '.owner.lock').exists())

    def test_readonly_has_no_lease_owner_file_or_client_construction(self):
        factory = Mock()
        resolver = Mock()
        with HostRuntime(self.db, readonly=True, provider_factory=factory, secret_resolver=resolver) as host:
            self.assertEqual(host.query(lambda service: service.lease), None)
            self.assertIsNone(self.owner())
            self.assertFalse(Path(self.db.path + '.owner.lock').exists())
            with self.assertRaises(StorageError):
                host.command(lambda service: None)
            with self.assertRaises(StorageError):
                host.run_tick('provider', lambda client, context: None, secret_ref='opaque-reference')
        factory.assert_not_called()
        resolver.assert_not_called()
        self.assertIsNone(self.owner())

    def test_single_os_owner_unique_process_ids_and_release(self):
        first, second = HostRuntime(self.db), HostRuntime(self.db)
        self.assertNotEqual(first.owner_id, second.owner_id)
        with first:
            with self.assertRaises(StorageError):
                with second:
                    pass
            self.assertEqual(first.lease.owner, self.owner()['owner'])
        self.assertEqual(self.owner()['expires_at'], 0)
        with HostRuntime(self.db) as replacement:
            self.assertNotEqual(first.owner_id, replacement.owner_id)

    def test_renewal_retains_token_across_commands(self):
        with HostRuntime(self.db) as host:
            previous = host.lease
            now = time.time() + 1
            host.clock = lambda: now
            renewed = host.renew()
            self.assertEqual((renewed.owner, renewed.token), (previous.owner, previous.token))
            self.assertGreater(renewed.expires_at, previous.expires_at)
            self.assertEqual(host.command(lambda service: service.lease), renewed)

    def test_expired_lease_does_not_resurrect_or_change_token(self):
        with HostRuntime(self.db) as host:
            initial = self.owner()
            host.clock = lambda: initial['expires_at'] + 1
            with self.assertRaises(StorageError):
                host.renew()
            self.assertEqual(self.owner(), initial)
            with self.assertRaises(StorageError):
                host.command(lambda service: self.fail('must not execute'))

    def test_lost_renewal_stops_factory_and_work(self):
        factory = Mock()
        with HostRuntime(self.db, source_factory=factory) as host:
            with closing(sqlite3.connect(self.db.path)) as conn:
                conn.execute("UPDATE workspace_owner SET owner='synthetic-other',token=token+1")
                conn.commit()
            with self.assertRaises(StorageError):
                host.renew()
            with self.assertRaises(StorageError):
                host.run_tick('source', lambda client, context: None)
        factory.assert_not_called()
        self.assertEqual(self.owner()['owner'], 'synthetic-other')

    def test_periodic_renewal_runs_during_bounded_command(self):
        renewed = threading.Event()
        host = HostRuntime(self.db, lease_ttl=1, renew_interval=.05)
        original = host.renew
        def signal_renewal():
            result = original()
            renewed.set()
            return result
        host.renew = signal_renewal
        with host:
            token = host.lease.token
            self.assertTrue(host.command(lambda service: renewed.wait(2)))
            self.assertEqual(host.lease.token, token)

    def test_slow_offline_proof_does_not_starve_periodic_renewal(self):
        entered, renewed = threading.Event(), threading.Event()
        with HostRuntime(self.db, lease_ttl=1, renew_interval=.05) as host:
            original = host.renew
            def renewal():
                result = original()
                if entered.is_set():
                    renewed.set()
                return result
            host.renew = renewal
            def proof():
                entered.set()
                self.assertTrue(renewed.wait(2), 'archive proof blocked lease renewal')
                return False
            host._offline = proof
            host.check_active(external=True)
            self.assertFalse(host._failed.is_set())

    def test_external_proof_rechecks_failure_before_client_creation(self):
        factory = Mock()
        with HostRuntime(self.db, source_factory=factory) as host:
            def proof():
                host._mark_failed('lease_check', StorageError('busy'))
                return False
            host._offline = proof
            with self.assertRaises(StorageError):
                host.run_tick('source', lambda client, context: self.fail('must not run'))
            factory.assert_not_called()

    def test_source_tick_uses_new_run_ids_factory_and_secret_injection(self):
        client = Mock()
        contexts = []
        def factory(secret, context):
            self.assertEqual(secret, 'synthetic-secret')
            context.check_active()
            contexts.append(context)
            return client
        resolver = Mock(return_value='synthetic-secret')
        with HostRuntime(self.db, source_factory=factory, secret_resolver=resolver) as host:
            first = host.run_tick('source', lambda source, context: context.run_id, secret_ref='account-ref')
            second = host.run_tick('source', lambda source, context: context.run_id, secret_ref='account-ref')
            self.assertNotEqual(first, second)
            self.assertEqual(contexts[0].lease.token, contexts[1].lease.token)
            self.assertEqual(resolver.call_count, 2)
            self.assertEqual(client.close.call_count, 2)

    def test_offline_markers_block_before_resolving_secrets_and_each_request(self):
        factory, resolver = Mock(), Mock()
        with HostRuntime(self.db, elevation_factory=factory, secret_resolver=resolver) as host:
            for marker in ('restore.json', '.offline', '.restored-workspace', '.synthetic-workspace'):
                path = self.root / marker
                path.write_text('offline synthetic marker')
                with self.assertRaises(StorageError):
                    host.run_tick('elevation', lambda client, context: None, secret_ref='opaque')
                path.unlink()
            factory.assert_not_called()
            resolver.assert_not_called()
        def dynamic_factory(secret, context):
            (self.root / '.offline').touch()
            context.check_active()
            self.fail('request boundary must reject')
        with HostRuntime(self.db, provider_factory=dynamic_factory) as host:
            with self.assertRaises(StorageError):
                host.run_tick('provider', lambda client, context: self.fail('callback must not run'))

    def test_reads_do_not_construct_clients_or_resolve_secrets(self):
        factory, resolver = Mock(), Mock()
        with HostRuntime(self.db, provider_factory=factory, source_factory=factory, elevation_factory=factory, secret_resolver=resolver) as host:
            self.assertEqual(host.query(lambda service: service.database.path), self.db.path)
        factory.assert_not_called()
        resolver.assert_not_called()

    def test_work_deadline_and_unconfigured_effects_fail_closed(self):
        with HostRuntime(self.db) as host:
            with self.assertRaises(StorageError):
                host.run_tick('provider', lambda client, context: None)
            with self.assertRaises(StorageError):
                host.run_tick('source', lambda client, context: None, max_seconds=1000)
        clock = [time.time()]
        def factory(secret, context):
            clock[0] += 60
            return Mock()
        with HostRuntime(self.db, clock=lambda: clock[0], provider_factory=factory) as host:
            with self.assertRaises(StorageError):
                host.run_tick('provider', lambda client, context: self.fail('deadline expired'))


if __name__ == '__main__':
    unittest.main()
