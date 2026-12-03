"""Explicit provider wire fixtures: no credentials, live endpoint or network."""
from dataclasses import replace
import json
import os
import unittest
from unittest.mock import patch
import requests

from multisport_coach.coaching_provider import CoachingProvider, ProviderConfiguration, TokenEstimate


class Response:
    def __init__(self, payload, status=200, headers=None, fail_after_chunk=False):
        self.body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status_code, self.headers = status, headers or {}
        self.closed, self.fail_after_chunk = False, fail_after_chunk

    def iter_content(self, chunk_size=65536):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset:offset + chunk_size]
            if self.fail_after_chunk:
                raise requests.ReadTimeout("synthetic private server body must not escape")

    def close(self):
        self.closed = True


class Transport:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.error:
            raise self.error
        return self.response


def reply(provider, usage=None):
    if provider == "gemini":
        return {"candidates": [{"content": {"parts": [{"thought": True, "text": "hidden-thought"}, {"text": '{"summary":"synthetic"}'}]}, "finishReason": "STOP"}], "usageMetadata": usage or {}}
    if provider == "openai":
        return {"choices": [{"message": {"content": '{"summary":"synthetic"}'}, "finish_reason": "stop"}], "usage": usage or {}}
    return {"content": [{"type": "text", "text": '{"summary":"synthetic"}'}], "stop_reason": "end_turn", "usage": usage or {}}


class ExplicitProviderTests(unittest.TestCase):
    def provider(self, provider="openai", *, response=None, error=None, secret=lambda: "synthetic-secret", **config):
        cfg = ProviderConfiguration(provider, "synthetic-model", "https://provider.invalid/v1", context_window_tokens=32768,
                                    protocol_version="synthetic-version" if provider == "anthropic" else "", **config)
        transport = Transport(response or Response(reply(provider)), error)
        return CoachingProvider(cfg, secret=secret, transport=transport, token_counter=lambda payload: TokenEstimate(100, "synthetic-exact", "1", "exact"), clock=lambda: 1000), transport

    def prepared(self, provider, **values):
        args = dict(messages=[{"role": "user", "content": "SAVED_DATA_BEGIN\nfictional athlete\nSAVED_DATA_END"}],
                    system_instruction="Validate fictional coaching only", response_schema={"type": "object"},
                    max_output_tokens=4096, deadline=1100, input_character_limit=10000,
                    input_token_count=100, input_token_limit=2000)
        args.update(values)
        return provider.prepare(**args).for_attempt("synthetic-attempt")

    def test_explicit_three_provider_codecs_do_not_read_environment(self):
        with patch("os.getenv", side_effect=AssertionError("Unexpected environment read")):
            for name in ("gemini", "openai", "anthropic"):
                with self.subTest(provider=name):
                    response = Response(reply(name), headers={"X-Request-ID": "synthetic-request"})
                    provider, transport = self.provider(name, response=response)
                    marks = []
                    outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: marks.append("dispatched"))
                    self.assertEqual(outcome.phase, "response_received")
                    self.assertIsNone(outcome.error_code)
                    self.assertEqual(outcome.provider_request_id, "synthetic-request")
                    self.assertEqual(marks, ["dispatched"])
                    self.assertEqual(len(transport.calls), 1)
                    request = transport.calls[0][2]
                    self.assertTrue(request["stream"])
                    self.assertFalse(request["allow_redirects"])
                    self.assertEqual(request["timeout"].total, 100)
                    payload = json.loads(request["data"])
                    if name == "openai":
                        self.assertEqual(payload["max_completion_tokens"], 4096)
                        self.assertEqual(payload["response_format"], {"type": "json_object"})
                    elif name == "gemini":
                        self.assertEqual(payload["generationConfig"]["maxOutputTokens"], 4096)
                        self.assertNotIn("thinkingConfig", payload["generationConfig"])
                        self.assertNotIn("hidden-thought", outcome.text)
                    else:
                        self.assertEqual(request["headers"]["anthropic-version"], "synthetic-version")
                    self.assertTrue(response.closed)

    def test_preflight_limits_reject_before_reservation_or_transport(self):
        provider, transport = self.provider()
        for overrides in ({"input_character_limit": 10}, {"input_token_count": 2001}, {"max_output_tokens": 32769},
                          {"deadline": float("nan")}, {"deadline": 999}, {"input_token_count": True}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self.prepared(provider, **overrides)
        self.assertEqual(transport.calls, [])

    def test_secret_and_guard_failures_are_proven_not_dispatched_and_private(self):
        for secret in (lambda: "", lambda: (_ for _ in ()).throw(RuntimeError("synthetic-secret"))):
            provider, transport = self.provider(secret=secret)
            marks = []
            outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: marks.append(1))
            self.assertEqual(outcome.phase, "not_dispatched")
            self.assertEqual(marks, [])
            self.assertEqual(transport.calls, [])
            self.assertNotIn("synthetic-secret", repr(outcome))
        provider, transport = self.provider()
        outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: (_ for _ in ()).throw(RuntimeError("private guard details")))
        self.assertEqual(outcome.phase, "not_dispatched")
        self.assertEqual(transport.calls, [])
        self.assertNotIn("fictional athlete", repr(self.prepared(provider)))
        self.assertNotIn("provider.invalid", repr(provider.configuration))

    def test_timeout_and_body_loss_are_unknown_without_any_retry_or_fallback(self):
        for error in (requests.Timeout("private URL/key"), requests.ConnectionError("private URL/key")):
            provider, transport = self.provider(error=error)
            outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: None)
            self.assertEqual(outcome.phase, "dispatched_unknown")
            self.assertEqual(outcome.error_code, "provider_result_unknown")
            self.assertEqual(len(transport.calls), 1)
            self.assertNotIn("private", repr(outcome))
        response = Response(b"partial synthetic response", fail_after_chunk=True)
        provider, _ = self.provider(response=response)
        outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: None)
        self.assertEqual(outcome.phase, "dispatched_unknown")
        self.assertEqual(outcome.body_bytes, len(response.body))
        self.assertFalse(outcome.body_complete)
        self.assertTrue(response.closed)

    def test_http_rejection_redirect_retry_after_and_invalid_body_are_accounted_responses(self):
        for status in (302, 401, 429, 500):
            response = Response(b"private rejected server content", status=status, headers={"Retry-After": "60", "request-id": "synthetic-rejection"})
            provider, transport = self.provider(response=response)
            outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: None)
            self.assertEqual(outcome.phase, "response_received")
            self.assertEqual(outcome.http_status, status)
            self.assertEqual(outcome.retry_at, 1060)
            self.assertTrue(outcome.body_complete)
            self.assertIsNone(outcome.text)
            self.assertNotIn("private rejected", repr(outcome))
            self.assertEqual(len(transport.calls), 1)
            self.assertTrue(response.closed)
        response = Response(b"not JSON")
        provider, _ = self.provider(response=response)
        outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: None)
        self.assertEqual(outcome.phase, "response_received")
        self.assertEqual(outcome.error_code, "provider_response_invalid")
        self.assertTrue(response.closed)

    def test_response_bound_precedes_json_and_closes_truncated_body(self):
        response = Response(b"x" * 100)
        provider, _ = self.provider(response=response, max_response_bytes=16)
        prepared = self.prepared(provider, response_schema=None)
        with patch("multisport_coach.coaching_provider.json.loads", side_effect=AssertionError("Must not parse oversized response")):
            outcome = provider.send(prepared, dispatch_guard=lambda: None)
        self.assertEqual(outcome.error_code, "provider_response_too_large")
        self.assertFalse(outcome.body_complete)
        self.assertTrue(response.closed)

    def test_zero_and_unknown_usage_are_distinct_and_noninteger_counts_stay_unknown(self):
        provider, _ = self.provider(response=Response(reply("openai", {"prompt_tokens": 0, "completion_tokens": None, "total_tokens": True})))
        outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: None)
        self.assertEqual(outcome.usage, {"input_tokens": 0, "output_tokens": None, "total_tokens": None})
        provider, _ = self.provider("anthropic", response=Response(reply("anthropic", {"input_tokens": 0, "output_tokens": 0})))
        outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: None)
        self.assertEqual(outcome.usage["total_tokens"], 0)

    def test_config_change_unreserved_attempt_and_invalid_retry_after_never_enable_dispatch(self):
        provider, transport = self.provider()
        request = replace(self.prepared(provider), config_hash="wrong")
        self.assertEqual(provider.send(request, dispatch_guard=lambda: None).phase, "not_dispatched")
        request = replace(self.prepared(provider), attempt_id="unreserved")
        self.assertEqual(provider.send(request, dispatch_guard=lambda: None).phase, "not_dispatched")
        self.assertEqual(transport.calls, [])
        for raw in ("NaN", "Infinity", "-1", "nonsense"):
            response = Response(reply("openai"), headers={"Retry-After": raw})
            provider, _ = self.provider(response=response)
            outcome = provider.send(self.prepared(provider), dispatch_guard=lambda: None)
            self.assertIsNone(outcome.retry_at)

    def test_custom_keyless_configuration_is_explicit_and_hidden_transport_retries_rejected(self):
        with self.assertRaises(ValueError):
            ProviderConfiguration("openai", "synthetic", "https://api.openai.com/v1", 32768, allow_keyless=True)
        config = ProviderConfiguration("openai", "synthetic", "http://localhost:9999/v1", 32768, allow_keyless=True, allow_insecure_http=True, token_parameter="max_tokens")
        provider = CoachingProvider(config, secret=lambda: "", transport=Transport(Response(reply("openai"))), token_counter=lambda payload: TokenEstimate(100, "synthetic", "1", "exact"), clock=lambda: 1000)
        self.assertEqual(provider.send(self.prepared(provider), dispatch_guard=lambda: None).phase, "response_received")
        session = requests.Session()
        self.addCleanup(session.close)
        with self.assertRaises(ValueError):
            CoachingProvider(config, secret=lambda: "", transport=session, token_counter=lambda payload: TokenEstimate(100, "synthetic", "1", "exact"))
        session.trust_env = False
        session.mount("https://", requests.adapters.HTTPAdapter(max_retries=2))
        with self.assertRaises(ValueError):
            CoachingProvider(config, secret=lambda: "", transport=session, token_counter=lambda payload: TokenEstimate(100, "synthetic", "1", "exact"))

    def test_exact_encoded_system_schema_overhead_and_context_window_preflight(self):
        provider, transport = self.provider()
        observed = []
        def counter(payload):
            observed.append(payload)
            return TokenEstimate(1500, "model-aware-fixture", "counter-2", "exact")
        provider.token_counter = counter
        provider.configuration = replace(provider.configuration, context_window_tokens=2000)
        with self.assertRaisesRegex(ValueError, "context window"):
            self.prepared(provider, max_output_tokens=600)
        self.assertIn("Response JSON schema", observed[0]["messages"][0]["content"])
        self.assertEqual(transport.calls, [])
        prepared = self.prepared(provider, max_output_tokens=500)
        self.assertEqual(prepared.encoded_input_token_count, 1500)
        self.assertEqual(prepared.estimator_version, "counter-2")
        self.assertEqual(prepared.estimator_uncertainty, "exact")


if __name__ == "__main__":
    unittest.main()
