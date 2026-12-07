"""Private credential custody fixtures; never inspect real environment credentials."""
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from multisport_coach.domain import Principal
from multisport_coach.host_secrets import PrivateSecretStore
from multisport_coach.storage import StorageError

class SecretStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = PrivateSecretStore(self.root / 'secrets')
        self.principal = Principal('local', 'human', 'synthetic-athlete')

    def test_fixed_slot_write_resolve_status_and_delete_never_return_values(self):
        result = self.store.write(self.principal, 'provider.openai', 'synthetic-private-key')
        self.assertEqual(self.store.resolve(result['reference']), 'synthetic-private-key')
        self.assertNotIn('synthetic-private-key', json.dumps(result) + json.dumps(self.store.status(self.principal)))
        self.assertTrue(self.store.status(self.principal)['provider.openai']['configured'])
        self.store.delete(self.principal, 'provider.openai')
        self.assertFalse(self.store.status(self.principal)['provider.openai']['configured'])
        with self.assertRaises(StorageError):
            self.store.resolve(result['reference'])

    def test_tenant_references_and_mcp_scheduler_writes_are_denied(self):
        other = Principal('local', 'human', 'other-athlete')
        first = self.store.write(self.principal, 'source.garmin', 'synthetic-source-key')
        second = self.store.write(other, 'source.garmin', 'synthetic-other-key')
        self.assertNotEqual(first['reference'], second['reference'])
        for role in ('mcp', 'scheduler'):
            with self.assertRaises(StorageError):
                self.store.write(Principal('local', role, self.principal.athlete_id, role), 'provider.openai', 'synthetic-key')
        with self.assertRaises(StorageError):
            self.store.write(self.principal, '../../escape', 'synthetic-key')

    def test_filesystem_errors_are_sanitized(self):
        with patch('multisport_coach.host_secrets.tempfile.mkstemp', side_effect=OSError('secret-value-in-private-path')):
            with self.assertRaises(StorageError) as caught:
                self.store.write(self.principal, 'provider.openai', 'synthetic-key')
        self.assertEqual(str(caught.exception), 'secret_store_unavailable')
        self.assertNotIn('secret-value', repr(caught.exception.details))

    def test_explicit_legacy_file_import_uses_only_exact_allowlist(self):
        path = self.root / 'explicit-legacy.env'
        path.write_text('OPENAI_API_KEY="synthetic-openai"\nGARMIN_PERSONAL_API_KEY=synthetic-garmin\nUNRELATED_SECRET=must-not-import\n')
        imported = self.store.import_env(self.principal, path, allowed_names=['OPENAI_API_KEY'])
        self.assertEqual(set(imported), {'provider.openai'})
        self.assertFalse(self.store.status(self.principal)['source.garmin']['configured'])
        self.assertNotIn('synthetic-openai', json.dumps(imported))
        with self.assertRaises(StorageError):
            self.store.import_env(self.principal, path, allowed_names=['UNRELATED_SECRET'])

    @unittest.skipUnless(os.name == 'posix', 'POSIX credential permissions')
    def test_private_file_directory_modes(self):
        result = self.store.write(self.principal, 'provider.openai', 'synthetic-key')
        path = self.store._path(result['reference'])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.store.root.stat().st_mode), 0o700)

if __name__ == '__main__':
    unittest.main()
