"""Explicit standalone composition setup and lazy request factory checks."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import sqlite3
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
