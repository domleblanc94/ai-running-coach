"""Explicit standalone composition setup and lazy request factory checks."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import sqlite3
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from multisport_coach import __main__ as cli
from multisport_coach.storage import Database

class StandaloneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'canonical.sqlite'

    def test_init_is_explicit_new_advanced_and_does_not_construct_transport(self):
        with patch('requests.Session', side_effect=AssertionError('No HTTP during setup')), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['init', '--database', str(self.path)]), 0)
        with Database(self.path).read() as tx:
            self.assertEqual(tx.list('profile')[0]['payload']['mode'], 'advanced')
        original = self.path.read_bytes()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(['init', '--database', str(self.path)]), 2)
        self.assertEqual(self.path.read_bytes(), original)

    def test_serve_missing_workspace_never_initializes(self):
        with redirect_stderr(io.StringIO()), patch('requests.Session', side_effect=AssertionError('No HTTP while opening')):
            self.assertEqual(cli.main(['serve', '--database', str(self.path)]), 2)
        self.assertFalse(self.path.exists())

    def test_readonly_serve_does_not_start_worker_or_resolve_credentials(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['init', '--database', str(self.path)]), 0)
        server = Mock()
        server.serve_forever.side_effect = KeyboardInterrupt()
        with patch.object(cli, 'make_http_server', return_value=server), patch.object(cli.HostJobs, 'start_worker', side_effect=AssertionError('Readonly worker')), patch.object(cli.PrivateSecretStore, 'resolve', side_effect=AssertionError('Readonly secret')), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['serve', '--database', str(self.path), '--readonly']), 0)
        server.server_close.assert_called_once()

    def test_sigterm_unwinds_server_worker_and_writer_then_restores_handler(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['init', '--database', str(self.path)]), 0)
        server, worker = Mock(), Mock()
        previous = signal.getsignal(signal.SIGTERM)
        def terminate(**kwargs):
            handler = signal.getsignal(signal.SIGTERM)
            self.assertTrue(callable(handler))
            self.assertIsNot(handler, previous)
            handler(signal.SIGTERM, None)
        server.serve_forever.side_effect = terminate
        with patch.object(cli, 'make_http_server', return_value=server), patch.object(cli.HostJobs, 'start_worker', return_value=worker), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['serve', '--database', str(self.path)]), 0)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        server.server_close.assert_called_once()
        server.shutdown.assert_not_called()
        worker.join.assert_called_once_with(timeout=6)
        # Reacquisition must work now, without waiting for the 120-second lease.
        with cli.HostRuntime(Database(self.path)) as runtime:
            self.assertIsNotNone(runtime.lease)

    def test_runtime_failure_unwinds_server_worker_and_owner(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['init', '--database', str(self.path)]), 0)
        server, worker = Mock(), Mock()
        original = cli.HostRuntime
        runtimes = []
        tokens = []
        def runtime(*args, **kwargs):
            value = original(*args, **kwargs)
            runtimes.append(value)
            return value
        def serve(**kwargs):
            tokens.append(runtimes[0].lease.token)
            runtimes[0]._mark_failed('lease_check', cli.StorageError('busy'))
            server.service_actions()
        server.serve_forever.side_effect = serve
        with patch.object(cli, 'HostRuntime', side_effect=runtime), patch.object(cli, 'make_http_server', return_value=server), patch.object(cli.HostJobs, 'start_worker', return_value=worker), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(['serve', '--database', str(self.path)]), 2)
        server.server_close.assert_called_once()
        worker.join.assert_called_once_with(timeout=6)
        with original(Database(self.path)) as replacement:
            self.assertGreater(replacement.lease.token, tokens[0])

    def test_sigterm_policy_is_restored_on_startup_failure(self):
        previous = signal.getsignal(signal.SIGTERM)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(['serve', '--database', str(self.path)]), 2)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    @unittest.skipIf(os.name == 'nt', 'Windows terminate() does not deliver POSIX SIGTERM')
    def test_posix_sigterm_subprocess_allows_immediate_same_workspace_restart(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['init', '--database', str(self.path)]), 0)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        command = [sys.executable, '-B', '-m', 'multisport_coach', 'serve', '--database', str(self.path), '--port', str(port)]
        def start():
            process = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(lambda: process.kill() if process.poll() is None else None)
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
            try:
                line = ready.get(timeout=10)
            except queue.Empty:
                process.kill()
                process.communicate(timeout=5)
                self.fail('Synthetic host did not become ready within 10 seconds')
            self.assertTrue(line, 'Synthetic host exited before serving')
            self.assertEqual(json.loads(line)['status'], 'serving')
            return process
        first = start()
        first.terminate()
        _, errors = first.communicate(timeout=10)
        self.assertEqual(first.returncode, 0, errors)
        # Same port and database establish listener closure plus writer release.
        second = start()
        second.terminate()
        _, errors = second.communicate(timeout=10)
        self.assertEqual(second.returncode, 0, errors)

    def test_effect_transport_disables_environment_and_retries(self):
        session = Mock()
        context = Mock()
        with patch('requests.Session', return_value=session):
            self.assertIs(cli.requests_transport('provider', {}, context), session)
        context.check_active.assert_called_once()
        self.assertFalse(session.trust_env)
        self.assertEqual(session.mount.call_count, 2)
        self.assertTrue(all(call.args[1].max_retries.total == 0 for call in session.mount.call_args_list))

    def test_provider_estimator_is_explicit_conservative_not_exact(self):
        estimate = cli.provider_token_bound({'messages': ['synthetic']})
        self.assertEqual(estimate.uncertainty, 'conservative_upper_bound')
        self.assertGreater(estimate.tokens, 1024)

    def test_supported_cli_backup_migrate_review_activate_and_restore(self):
        source = self.path.parent / 'legacy'
        source.mkdir()
        with closing(sqlite3.connect(source / 'production.sqlite')) as connection:
            connection.execute('CREATE TABLE activities(id INTEGER,type TEXT,source TEXT)')
            connection.execute("INSERT INTO activities VALUES(1,'running','garmin_personal')")
            connection.commit()
        (source / 'athlete.md').write_text('# Fictional athlete\n**Training Mode:** running\n**Timezone:** UTC\n**Heart Rate Zones:** Unknown\n')
        (source / 'training_plan.json').write_text(json.dumps({'sessions': []}))
        def invoke(arguments):
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(arguments), 0)
            return json.loads(output.getvalue())
        bundle = self.path.parent / 'bundle'
        invoke(['backup', '--source-database', str(source / 'production.sqlite'), '--destination', str(bundle), '--required-file', 'athlete.md', '--required-file', 'training_plan.json', '--source-stopped'])
        candidate = self.path.parent / 'candidate'
        imported = invoke(['migrate', '--bundle', str(bundle), '--destination', str(candidate)])
        self.assertFalse(imported['external_calls_enabled'])
        database = candidate / 'database.sqlite'
        reviewed = invoke(['review', '--database', str(database)])
        decisions = self.path.parent / 'reviewed-decisions.json'
        decisions.write_text(json.dumps({item['id']: item['payload']['allowed_dispositions'][0] for item in reviewed['blockers']}))
        activated = invoke(['activate', '--database', str(database), '--checkpoint', reviewed['checkpoint'], '--decisions-file', str(decisions), '--old-scheduler-disabled', '--mode', 'advanced'])
        self.assertEqual(activated['status'], 'active')
        rollback = self.path.parent / 'rollback'
        restored = invoke(['restore', '--bundle', str(bundle), '--destination', str(rollback)])
        self.assertFalse(restored['external_calls_enabled'])
        self.assertTrue((rollback / '.offline').exists())


if __name__ == '__main__':
    unittest.main()
