"""Imported provider keys bind through human settings without reading secrets."""
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from multisport_coach.coaching_provider import ProviderConfiguration
from multisport_coach.domain import Principal
from multisport_coach.host_jobs import HostJobs
from multisport_coach.host_runtime import HostRuntime
from multisport_coach.host_secrets import PrivateSecretStore
from multisport_coach.host_transport import AuthSession, HTTPRouter, SessionAuthenticator
from multisport_coach.storage import Database

class ProviderConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.principal = Principal('local', 'synthetic-human', 'synthetic-athlete')
        self.database = Database(self.root / 'database.sqlite')
        self.database.initialize()
        self.secret_resolver = Mock(side_effect=AssertionError('Saving settings must not resolve a key'))
        self.transport = Mock(side_effect=AssertionError('Saving settings must not construct a client'))
        self.runtime = HostRuntime(self.database, secret_resolver=self.secret_resolver)
        self.runtime.__enter__()
        self.addCleanup(self.runtime.__exit__, None, None, None)
        self.jobs = HostJobs(self.runtime, host_id='synthetic', transport_factory=self.transport)
        self.store = PrivateSecretStore(self.root / 'private-secrets')
        self.store.resolve = Mock(side_effect=AssertionError('Saving settings must not read a key'))
        self.auth = SessionAuthenticator(self.principal)
        self.origin = 'http://127.0.0.1:47100'
        self.router = HTTPRouter(self.runtime, self.auth, origins={self.origin}, jobs=self.jobs, secret_store=self.store)
        self.headers = {'Host': '127.0.0.1:47100', 'Origin': self.origin,
                        'Cookie': self.auth.cookie_header(), 'X-CSRF-Token': self.auth.session.csrf_token,
                        'Content-Type': 'application/json'}

    def payload(self, provider='openai', revision=0):
        endpoints = {'openai': 'https://api.openai.com/v1', 'gemini': 'https://generativelanguage.googleapis.com/v1beta'}
        return {'configuration': asdict(ProviderConfiguration(provider, 'synthetic-model', endpoints[provider], 100000)),
                'mode': 'advanced', 'expected_revision': revision}

    def post(self, payload=None, headers=None):
        response = self.router.handle('POST', '/api/provider/connect', headers or self.headers,
                                     json.dumps(payload if payload is not None else self.payload()).encode())
        self.secret_resolver.assert_not_called()
        self.store.resolve.assert_not_called()
        self.transport.assert_not_called()
        return response.status, json.loads(response.body)

    def saved(self):
        with self.database.read() as tx:
            return self.jobs.configuration.get(tx, self.principal)

    def import_key(self, name='OPENAI_API_KEY', value='synthetic-private-imported-openai', principal=None):
        path = self.root / 'synthetic-legacy.env'
        path.write_text(name + '=' + value + '\n')
        return self.store.import_env(principal or self.principal, path, allowed_names=[name])

    def test_imported_openai_key_binds_without_resolving_or_returning_it(self):
        key = 'synthetic-private-imported-openai'
        self.import_key(value=key)
        self.assertIsNone(self.saved())
        status, result = self.post()
        self.assertEqual(status, 200, result)
        self.assertEqual(result, {'ok': True, 'value': {'provider': 'openai', 'configured': True, 'revision': 1}})
        saved = self.saved()
        self.assertEqual(saved['payload']['provider']['secret_ref'], self.store.reference(self.principal, 'provider.openai'))
        self.assertEqual(saved['payload']['provider']['configuration']['model'], 'synthetic-model')
        self.assertEqual(saved['payload']['mode'], 'advanced')
        self.assertNotIn('secret:', json.dumps(result))
        self.assertNotIn(str(self.root), json.dumps(result))
        with self.database.read() as tx:
            evidence = repr([tuple(row) for row in tx.connection.execute('SELECT payload FROM revisions')])
            evidence += repr([tuple(row) for row in tx.connection.execute('SELECT result FROM command_receipts')])
        self.assertNotIn(key, evidence + json.dumps(result))

    def test_missing_deleted_or_other_provider_key_cannot_fallback(self):
        for provider in ('openai', 'gemini'):
            status, result = self.post(self.payload(provider))
            self.assertEqual(status, 409)
            self.assertEqual(result['error']['code'], 'provider_credential_required')
            self.assertIn('selected provider', result['error']['message'])
            self.assertIsNone(self.saved())
        self.import_key()
        self.assertEqual(self.post()[0], 200)
        before = self.saved()
        self.assertEqual(self.post(self.payload('gemini', 1))[1]['error']['code'], 'provider_credential_required')
        self.assertEqual(self.saved(), before)
        self.store.delete(self.principal, 'provider.openai')
        self.assertEqual(self.post(self.payload(revision=1))[1]['error']['code'], 'provider_credential_required')
        self.assertEqual(self.saved(), before)

    def test_switch_derives_selected_slot_and_stale_save_cannot_replace_it(self):
        self.import_key()
        self.import_key('GEMINI_API_KEY', 'synthetic-private-gemini')
        self.assertEqual(self.post()[0], 200)
        change = self.payload('gemini', 1)
        change['mode'] = 'low_token'
        self.assertEqual(self.post(change)[0], 200)
        saved = self.saved()
        self.assertEqual(saved['payload']['provider']['secret_ref'], self.store.reference(self.principal, 'provider.gemini'))
        self.assertEqual(saved['payload']['mode'], 'low_token')
        self.assertEqual(self.post(self.payload(revision=1))[1]['error']['code'], 'stale_revision')
        self.assertEqual(self.saved(), saved)

    def test_foreign_tenant_key_and_forged_routing_fields_are_rejected(self):
        other = Principal('local', 'other-human', 'other-athlete')
        self.import_key(principal=other)
        self.assertEqual(self.post()[1]['error']['code'], 'provider_credential_required')
        self.import_key()
        for name, value in [('secret_ref', self.store.reference(other, 'provider.openai')), ('slot', 'provider.gemini'),
                            ('athlete_id', other.athlete_id), ('installation_id', 'other-installation')]:
            payload = self.payload()
            payload[name] = value
            self.assertEqual(self.post(payload)[0], 400)
            self.assertIsNone(self.saved())
        payload = self.payload()
        payload['configuration']['secret_ref'] = self.store.reference(other, 'provider.openai')
        self.assertEqual(self.post(payload)[0], 400)
        payload = self.payload()
        payload['configuration']['provider'] = 'source.garmin'
        self.assertEqual(self.post(payload)[0], 400)
        payload = self.payload()
        payload['expected_revision'] = False
        self.assertEqual(self.post(payload)[0], 400)
        self.assertIsNone(self.saved())

    def test_missing_csrf_wrong_origin_and_mcp_identity_cannot_bind(self):
        self.import_key()
        for changes in ({'X-CSRF-Token': ''}, {'Origin': 'https://other.invalid'}, {'Cookie': ''}):
            status, _ = self.post(headers=dict(self.headers, **changes))
            self.assertIn(status, (401, 403))
            self.assertIsNone(self.saved())
        self.router.authenticate = lambda *_args: AuthSession(Principal('local', 'connector', 'synthetic-athlete', role='mcp'), 'session', 'csrf')
        self.assertEqual(self.post()[0], 401)
        self.assertIsNone(self.saved())

    def test_exact_payload_and_configuration_validation_do_not_create_settings(self):
        self.import_key()
        for value in ({}, [], {'configuration': {}}, dict(self.payload(), mode='unknown'),
                      dict(self.payload(), mode=[]), dict(self.payload(), expected_revision=-1),
                      dict(self.payload(), expected_revision='0'), dict(self.payload(), configuration=None)):
            self.assertEqual(self.post(value)[0], 400)
            self.assertIsNone(self.saved())
        for field, value in (('model', ''), ('base_url', 'http://untrusted.invalid'),
                             ('context_window_tokens', 0), ('unexpected', True)):
            payload = self.payload()
            payload['configuration'][field] = value
            self.assertEqual(self.post(payload)[0], 400)
            self.assertIsNone(self.saved())

    def test_private_mcp_bridge_cannot_dispatch_provider_binding(self):
        self.import_key()
        token = 'synthetic-dedicated-connector-' + 'x' * 32
        router = HTTPRouter(self.runtime, self.auth, origins={self.origin}, jobs=self.jobs,
                            secret_store=self.store, mcp_token=token,
                            mcp_principal=Principal('local', 'connector', 'synthetic-athlete'))
        response = router.handle('POST', '/coach-chat/v2', {'Host': '127.0.0.1:47100',
            'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
            json.dumps({'kind': 'command', 'operation': 'provider_connect', 'data': self.payload()}).encode())
        self.assertEqual(response.status, 403)
        self.assertIsNone(self.saved())
        self.secret_resolver.assert_not_called()
        self.store.resolve.assert_not_called()
        self.transport.assert_not_called()
