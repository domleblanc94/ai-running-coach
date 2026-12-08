"""Explicit, one-attempt model transport; no environment, repository or tools.

Protocol payloads retain the tested 1.7 JSON-object formats. This adapter claims
no native strict-schema or reconciliation capability for a configured model.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import time
from urllib.parse import quote, urlsplit

import requests


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _positive(value, label):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("Invalid " + label)


def _count(value):
    return value if type(value) is int and value >= 0 else None


@dataclass(frozen=True)
class ProviderConfiguration:
    provider: str
    model: str
    base_url: str = field(repr=False)
    context_window_tokens: int
    token_parameter: str = "max_completion_tokens"
    protocol_version: str = ""
    policy_version: str = "explicit-provider-1"
    connect_timeout: float = 10
    request_timeout: float = 180
    max_response_bytes: int = 512 * 1024
    max_request_bytes: int = 512 * 1024
    max_output_tokens: int = 32768
    allow_keyless: bool = False
    allow_insecure_http: bool = False

    def __post_init__(self):
        if self.provider not in {"gemini", "openai", "anthropic"} or not isinstance(self.model, str) or not self.model or len(self.model) > 256:
            raise ValueError("Invalid explicit provider/model")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Invalid explicit provider endpoint")
        if parsed.scheme == "http" and not (self.provider == "openai" and self.allow_insecure_http):
            raise ValueError("Insecure endpoint requires trusted custom OpenAI policy")
        if self.token_parameter not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Unsupported explicit output-token parameter")
        if self.provider == "anthropic" and (not self.protocol_version or len(self.protocol_version) > 64):
            raise ValueError("Explicit Anthropic protocol version required")
        if self.allow_keyless and (self.provider != "openai" or self.base_url.rstrip("/") == "https://api.openai.com/v1"):
            raise ValueError("Keyless access requires a trusted custom OpenAI endpoint")
        for name in ("connect_timeout", "request_timeout", "max_response_bytes", "max_request_bytes", "max_output_tokens", "context_window_tokens"):
            _positive(getattr(self, name), name)
        for name in ("max_response_bytes", "max_request_bytes", "max_output_tokens", "context_window_tokens"):
            if type(getattr(self, name)) is not int:
                raise ValueError("Invalid integer provider limit")
        if self.max_response_bytes > 512 * 1024 or self.max_request_bytes > 512 * 1024:
            raise ValueError("Provider serialized byte ceiling exceeded")
        if type(self.allow_keyless) is not bool or type(self.allow_insecure_http) is not bool:
            raise ValueError("Invalid explicit provider permission")

    @property
    def identity(self):
        settings = {name: getattr(self, name) for name in self.__dataclass_fields__}
        return {"provider": self.provider, "model": self.model,
                "config_hash": hashlib.sha256(_json(settings).encode()).hexdigest(),
                "policy_version": self.policy_version}


@dataclass(frozen=True)
class ProviderMessage:
    role: str
    content: str = field(repr=False)

    def __post_init__(self):
        if self.role not in {"user", "assistant"} or not isinstance(self.content, str):
            raise ValueError("Invalid prepared message")


@dataclass(frozen=True)
class PreparedRequest:
    config_hash: str
    messages: tuple[ProviderMessage, ...] = field(repr=False)
    system_instruction: str = field(repr=False)
    response_schema_json: str = field(repr=False)
    max_output_tokens: int
    deadline: float
    input_character_limit: int
    input_token_count: int
    input_token_limit: int
    encoded_input_token_count: int | None = None
    estimator_method: str = ""
    estimator_version: str = ""
    estimator_uncertainty: str = ""
    encoded_payload_hash: str = ""
    attempt_id: str = "unreserved"

    def for_attempt(self, attempt_id):
        if not isinstance(attempt_id, str) or not 1 <= len(attempt_id) <= 256:
            raise ValueError("Invalid durable attempt ID")
        return replace(self, attempt_id=attempt_id)


@dataclass(frozen=True)
class ProviderOutcome:
    phase: str
    error_code: str | None = None
    http_status: int | None = None
    provider_request_id: str | None = None
    retry_at: float | None = None
    text: str | None = field(default=None, repr=False)
    finish_reason: str | None = None
    usage: dict = field(default_factory=lambda: {"input_tokens": None, "output_tokens": None, "total_tokens": None})
    response_hash: str | None = None
    body_bytes: int = 0
    body_complete: bool = False

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True)
class TokenEstimate:
    tokens: int
    method: str
    version: str
    uncertainty: str

    def __post_init__(self):
        if type(self.tokens) is not int or self.tokens < 0 or any(not isinstance(value, str) or not 1 <= len(value) <= 128 for value in (self.method, self.version, self.uncertainty)):
            raise ValueError("Invalid configured provider token estimate")


class ProviderPreflightError(ValueError):
    """Only fixed reason codes may cross the sanitized worker status boundary."""
    MESSAGES = {
        'encoded_input_budget_exceeded': 'Prepared encoded input token limit exceeded',
        'provider_context_budget_exceeded': 'Prepared model context window exceeded',
        'encoded_request_bytes_exceeded': 'Prepared serialized request byte limit exceeded',
        'input_character_budget_exceeded': 'Prepared input character limit exceeded',
        'provider_configuration_changed': 'Prepared provider configuration changed',
        'captured_policy_stale': 'Captured prompt/schema policy is obsolete',
        'review_deadline_expired': 'Prepared overall deadline expired',
    }
    def __init__(self, code):
        if code not in self.MESSAGES:
            raise ValueError('Unknown provider preflight reason')
        self.code = code
        super().__init__(self.MESSAGES[code])


@dataclass(frozen=True)
class EncodedInputBudget:
    input_chars: int
    input_bytes: int
    estimated_input_tokens: int
    provider_fits: bool

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in (self.input_chars, self.input_bytes, self.estimated_input_tokens)) or type(self.provider_fits) is not bool:
            raise ValueError('Invalid encoded input budget')


def _format_provider_payload(configuration, messages, system_instruction, response_schema_json, max_output_tokens):
    """Pure shared wire formatter; no credentials, clients, clocks or dispatch."""
    system = system_instruction
    json_mode = bool(response_schema_json)
    if json_mode:
        schema = json.loads(response_schema_json)
        if not isinstance(schema, dict):
            raise ValueError("Response schema must be an object")
        system += "\nReturn only a JSON object, without Markdown fences.\nResponse JSON schema:\n" + response_schema_json
    if configuration.provider == "gemini":
        generation = {"maxOutputTokens": max_output_tokens}
        if json_mode:
            generation["responseMimeType"] = "application/json"
        payload = {"contents": [{"role": "model" if message["role"] == "assistant" else "user", "parts": [{"text": message["content"]}]} for message in messages], "generationConfig": generation}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        path = "/models/" + quote(configuration.model.removeprefix("models/"), safe="-._") + ":generateContent"
    elif configuration.provider == "openai":
        payload = {"model": configuration.model, "messages": ([{"role": "system", "content": system}] if system else []) + messages,
                   configuration.token_parameter: max_output_tokens}
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        path = "/chat/completions"
    else:
        payload = {"model": configuration.model, "messages": messages, "max_tokens": max_output_tokens}
        if system:
            payload["system"] = system
        path = "/messages"
    body = _json(payload).encode()
    return path, body, len(system) + sum(len(message["content"]) for message in messages)


def provider_input_budget(configuration, *, messages, system_instruction, response_schema,
                          max_output_tokens, token_counter):
    """Count the actual encoded payload before optional evidence is admitted."""
    _, body, chars = _format_provider_payload(configuration, messages, system_instruction,
        _json(response_schema) if response_schema is not None else '', max_output_tokens)
    estimate = token_counter(json.loads(body))
    if not isinstance(estimate, TokenEstimate):
        raise ValueError('Token counter must return explicit method/version/uncertainty')
    fits = (len(body) <= configuration.max_request_bytes
        and max_output_tokens <= configuration.max_output_tokens
        and estimate.tokens + max_output_tokens <= configuration.context_window_tokens)
    return EncodedInputBudget(chars, len(body), estimate.tokens, fits)


class CoachingProvider:
    def __init__(self, configuration, *, secret, transport, token_counter, clock=time.time):
        if not isinstance(configuration, ProviderConfiguration) or not callable(secret):
            raise ValueError("Explicit provider configuration and secret handle required")
        if not callable(getattr(transport, "request", None)):
            raise ValueError("Injected single-attempt transport required")
        if not callable(token_counter):
            raise ValueError("Explicit provider-aware token counter required")
        # A requests.Session with mounted retries violates one-call accounting.
        if isinstance(transport, requests.Session):
            if transport.trust_env or transport.auth is not None or transport.params:
                raise ValueError("Injected transport must disable environment authentication/proxy state")
            for adapter in transport.adapters.values():
                retries = adapter.max_retries
                if any(getattr(retries, name, 0) not in (None, False, 0) for name in ("total", "connect", "read", "status", "redirect")):
                    raise ValueError("Hidden transport retries must be disabled")
        self.configuration, self._secret, self.transport, self.clock = configuration, secret, transport, clock
        self.token_counter = token_counter

    def prepare(self, *, messages, system_instruction, response_schema, max_output_tokens,
                deadline, input_character_limit, input_token_count, input_token_limit):
        request = PreparedRequest(self.configuration.identity["config_hash"],
                                  tuple(ProviderMessage(item["role"], item["content"]) for item in messages),
                                  system_instruction, _json(response_schema) if response_schema is not None else "",
                                  max_output_tokens, deadline, input_character_limit, input_token_count, input_token_limit)
        _, body = self.encode(request, _uncounted=True)
        try:
            estimate = self.token_counter(json.loads(body))
        except Exception:
            raise ValueError("Provider token estimation failed") from None
        if not isinstance(estimate, TokenEstimate):
            raise ValueError("Token counter must return explicit method/version/uncertainty")
        request = replace(request, encoded_input_token_count=estimate.tokens, estimator_method=estimate.method,
                          estimator_version=estimate.version, estimator_uncertainty=estimate.uncertainty,
                          encoded_payload_hash=hashlib.sha256(body).hexdigest())
        self.encode(request)  # all size/token/policy checks before AI reservation
        return request

    def encode(self, request, *, _uncounted=False):
        cfg = self.configuration
        if not isinstance(request, PreparedRequest) or request.config_hash != cfg.identity["config_hash"]:
            raise ProviderPreflightError('provider_configuration_changed')
        if not isinstance(request.messages, tuple) or not request.messages or not all(isinstance(message, ProviderMessage) for message in request.messages):
            raise ValueError("Invalid immutable prepared conversation")
        if not isinstance(request.system_instruction, str) or not isinstance(request.response_schema_json, str):
            raise ValueError("Invalid prepared instructions/schema")
        for name in ("max_output_tokens", "input_character_limit", "input_token_limit"):
            if type(getattr(request, name)) is not int or getattr(request, name) <= 0:
                raise ValueError("Invalid prepared policy limit")
        if type(request.input_token_count) is not int or request.input_token_count < 0 or request.input_token_count > request.input_token_limit:
            raise ValueError("Prepared model input token limit exceeded")
        if request.max_output_tokens > cfg.max_output_tokens:
            raise ValueError("Prepared output token limit exceeded")
        _positive(request.deadline, "absolute deadline")
        if request.deadline <= self.clock():
            raise ProviderPreflightError('review_deadline_expired')
        path, body, chars = _format_provider_payload(cfg,
            [{"role": message.role, "content": message.content} for message in request.messages],
            request.system_instruction, request.response_schema_json, request.max_output_tokens)
        if chars > request.input_character_limit:
            raise ProviderPreflightError('input_character_budget_exceeded')
        if len(body) > cfg.max_request_bytes:
            raise ProviderPreflightError('encoded_request_bytes_exceeded')
        if not _uncounted:
            if type(request.encoded_input_token_count) is not int or request.encoded_input_token_count < 0:
                raise ValueError("Invalid prepared encoded input count")
            if request.encoded_input_token_count > request.input_token_limit:
                raise ProviderPreflightError('encoded_input_budget_exceeded')
            if request.encoded_input_token_count + request.max_output_tokens > cfg.context_window_tokens:
                raise ProviderPreflightError('provider_context_budget_exceeded')
            if request.encoded_payload_hash != hashlib.sha256(body).hexdigest():
                raise ValueError("Prepared payload changed after token accounting")
            TokenEstimate(request.encoded_input_token_count, request.estimator_method, request.estimator_version, request.estimator_uncertainty)
        return path, body

    def send(self, request, *, dispatch_guard):
        """One transport invocation; local attempt/application receipts live outside."""
        cfg = self.configuration
        try:
            path, body = self.encode(request)
            if request.attempt_id == "unreserved":
                raise ValueError("Durable attempt identity required")
            key = self._secret()
            if key is None:
                key = ""
            if not isinstance(key, str) or not key.strip() and not cfg.allow_keyless:
                raise ValueError("Provider credential unavailable")
            headers = {"Content-Type": "application/json"}
            if cfg.provider == "gemini":
                headers["x-goog-api-key"] = key
            elif cfg.provider == "openai" and key:
                headers["Authorization"] = "Bearer " + key
            elif cfg.provider == "anthropic":
                headers.update({"x-api-key": key, "anthropic-version": cfg.protocol_version})
        except Exception:
            return ProviderOutcome("not_dispatched", "provider_preflight_rejected")
        try:
            dispatch_guard()
        except Exception:
            return ProviderOutcome("not_dispatched", "dispatch_guard_rejected")
        response = None
        digest, size = hashlib.sha256(), 0
        status, request_id, retry_at = None, None, None
        try:
            remaining = request.deadline - self.clock()
            if remaining <= 0:
                return ProviderOutcome("not_dispatched", "provider_deadline_expired")
            response = self.transport.request("POST", cfg.base_url.rstrip("/") + path, data=body, headers=headers,
                                              timeout=requests.adapters.TimeoutSauce(total=remaining, connect=min(cfg.connect_timeout, remaining), read=min(cfg.request_timeout, remaining)),
                                              allow_redirects=False, stream=True)
            status = response.status_code
            request_id = self._request_id(response.headers)
            retry_at = self._retry_at(response.headers.get("Retry-After"))
            chunks = []
            for chunk in response.iter_content(chunk_size=65536):
                size += len(chunk)
                digest.update(chunk)
                if size > cfg.max_response_bytes or len(chunk) > 65536:
                    return ProviderOutcome("response_received", "provider_response_too_large", status, request_id, retry_at,
                                           response_hash=digest.hexdigest(), body_bytes=size)
                if self.clock() >= request.deadline:
                    return ProviderOutcome("dispatched_unknown", "provider_deadline_expired", status, request_id, retry_at,
                                           response_hash=digest.hexdigest(), body_bytes=size)
                chunks.append(chunk)
            common = dict(http_status=status, provider_request_id=request_id, retry_at=retry_at,
                          response_hash=digest.hexdigest(), body_bytes=size, body_complete=True)
            if status != 200:
                return ProviderOutcome("response_received", "provider_redirect_rejected" if 300 <= status < 400 else "provider_http_rejected", **common)
            try:
                data = json.loads(b"".join(chunks), parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
                text, finish, usage = self._decode(data)
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
                return ProviderOutcome("response_received", "provider_response_invalid", **common)
            return ProviderOutcome("response_received", text=text, finish_reason=finish, usage=usage, **common)
        except (requests.RequestException, OSError, TimeoutError):
            return ProviderOutcome("dispatched_unknown", "provider_result_unknown", status, request_id, retry_at,
                                   response_hash=digest.hexdigest() if size else None, body_bytes=size)
        except Exception:
            # An injected transport may fail outside requests' exception types;
            # invocation occurred, so absence of proof cannot release allowance.
            return ProviderOutcome("dispatched_unknown", "provider_result_unknown", status, request_id, retry_at,
                                   response_hash=digest.hexdigest() if size else None, body_bytes=size)
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass  # never expose private transport errors from cleanup

    @staticmethod
    def _request_id(headers):
        headers = {str(key).lower(): value for key, value in headers.items()}
        for name in ("x-request-id", "request-id", "x-goog-request-id"):
            value = headers.get(name)
            if isinstance(value, str) and value and len(value) <= 256 and all(32 <= ord(char) < 127 for char in value):
                return value
        return None

    def _retry_at(self, value):
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > 128:
            return None
        try:
            seconds = float(value)
            if not math.isfinite(seconds) or seconds < 0:
                return None
            result = self.clock() + seconds
        except (ValueError, TypeError):
            try:
                result = parsedate_to_datetime(value).timestamp()
            except (ValueError, TypeError, OverflowError):
                return None
        return result if math.isfinite(result) and result > self.clock() else None

    def _decode(self, data):
        if not isinstance(data, dict):
            raise ValueError("Invalid provider envelope")
        if self.configuration.provider == "gemini":
            candidate = data["candidates"][0]
            parts = candidate["content"]["parts"]
            text = "".join(part["text"] for part in parts if not part.get("thought") and isinstance(part.get("text"), str))
            raw = data.get("usageMetadata") or {}
            counts = (raw.get("promptTokenCount"), raw.get("candidatesTokenCount"), raw.get("totalTokenCount"))
            finish = candidate.get("finishReason")
        elif self.configuration.provider == "openai":
            candidate = data["choices"][0]
            text = candidate["message"]["content"]
            raw = data.get("usage") or {}
            counts = (raw.get("prompt_tokens"), raw.get("completion_tokens"), raw.get("total_tokens"))
            finish = candidate.get("finish_reason")
        else:
            text = "".join(part["text"] for part in data["content"] if part.get("type") == "text" and isinstance(part.get("text"), str))
            raw = data.get("usage") or {}
            first, second = _count(raw.get("input_tokens")), _count(raw.get("output_tokens"))
            counts = (first, second, first + second if first is not None and second is not None else None)
            finish = data.get("stop_reason")
        if not isinstance(text, str) or not text or finish is not None and not isinstance(finish, str):
            raise ValueError("Missing provider text")
        return text, finish[:128] if finish else None, dict(zip(("input_tokens", "output_tokens", "total_tokens"), (_count(value) for value in counts)))
