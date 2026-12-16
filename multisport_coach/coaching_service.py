"""One durable coaching attempt per worker step; saved replay never dispatches."""
from __future__ import annotations

import hashlib
import json
import time

from .coaching_contracts import (ModePolicy, REVIEW_JSON_SCHEMA, SYSTEM_INSTRUCTION,
                                 VALIDATOR_VERSION, PROMPT_VERSION, REVIEW_SCHEMA_VERSION, validate_snapshot)
from .domain import Principal, DomainError
from .storage import StorageError
from .coaching_provider import ProviderOutcome, ProviderPreflightError


class ReviewWorker:
    def __init__(self, database, repository, provider, lease, *, receive_review,
                 prompt_builder, clock=time.time):
        self.database, self.repository, self.provider, self.lease = database, repository, provider, lease
        self.receive_review, self.prompt_builder, self.clock = receive_review, prompt_builder, clock

    def _lease_covers(self, deadline):
        # Check persisted ownership, not the possibly stale expiry carried by a
        # Lease value. Host M7 owns its OS lock and renewal across provider I/O.
        with self.database.read() as tx:
            owner = tx.connection.execute("SELECT owner,token,expires_at FROM workspace_owner WHERE singleton=1").fetchone()
            if owner is None or owner["owner"] != self.lease.owner or owner["token"] != self.lease.token:
                raise StorageError("busy", {"reason": "workspace_owner_changed"})
            return owner["expires_at"] > deadline + 5

    def _principal(self, principal):
        if (not isinstance(principal, Principal) or principal.installation_id != self.database.installation_id
                or principal.role == "mcp"):
            raise DomainError("forbidden", "Only a trusted application worker may dispatch coaching")

    def _prepare(self, snapshot, deadline):
        snapshot = validate_snapshot(snapshot)
        if snapshot["provider_identity"] != self.provider.configuration.identity:
            raise ProviderPreflightError('provider_configuration_changed')
        if snapshot["versions"].get("prompt") != PROMPT_VERSION or snapshot["versions"].get("review_schema") != REVIEW_SCHEMA_VERSION:
            raise ProviderPreflightError('captured_policy_stale')
        budget = snapshot["budget"]
        policy_values = budget.get("policy", budget)
        policy = ModePolicy(**{key: policy_values[key] for key in ModePolicy.__dataclass_fields__})
        return self.provider.prepare(messages=[{"role": "user", "content": self.prompt_builder(snapshot)}],
                                     system_instruction=SYSTEM_INSTRUCTION, response_schema=REVIEW_JSON_SCHEMA,
                                     max_output_tokens=policy.max_output_tokens, deadline=deadline,
                                     input_character_limit=policy.max_input_chars,
                                     input_token_count=budget["estimated_input_tokens"],
                                     input_token_limit=policy.max_input_tokens)

    def process(self, principal, job_id, *, after_reservation=None, after_dispatch=None,
                after_response=None):
        """Process or resume saved validation. Unknown dispatches never resend.

        Fault hooks are trusted offline test seams, never model/request fields.
        Provider I/O is outside all SQLite write transactions.
        """
        self._principal(principal)
        with self.database.read() as tx:
            job = self.repository.get_job(tx, principal.athlete_id, job_id)
            snapshot = self.repository.get_snapshot(tx, principal.athlete_id, job["snapshot_id"])
            previous = (self.repository.get_attempt(tx, principal.athlete_id, job["last_attempt_id"], private=True)
                        if job.get("last_attempt_id") else None)
        if previous and previous["phase"] == "response_received":
            return self._validate(principal, previous)
        if job["state"] not in {"queued", "retry_wait"}:
            return {"status": job["state"], "job_id": job_id, "attempt_id": job.get("last_attempt_id"),
                    **({"code": job["error_code"]} if job.get("error_code") else {})}
        from .storage.training_repository import TrainingRepository
        with self.database.read() as tx:
            if TrainingRepository(self.database).has_reconciliation_issues(tx, principal.athlete_id):
                return {"status": "not_ready", "job_id": job_id, "code": "training_history_reconciliation"}
        from .evidence import require_current_training_policy
        try:
            require_current_training_policy(snapshot)
        except DomainError as error:
            code = error.details["reason"]
            self.repository.mark_preflight_failure(self.lease, job_id, code, now=self.clock())
            return {"status": "blocked_input", "job_id": job_id, "code": code}
        if not self._lease_covers(job["deadline"]):
            return {"status": "not_ready", "job_id": job_id, "code": "workspace_lease_coverage"}
        try:
            prepared = self._prepare(snapshot, job["deadline"])
        except (ValueError, TypeError, KeyError, DomainError) as error:
            code = error.code if isinstance(error, ProviderPreflightError) and error.code in ProviderPreflightError.MESSAGES else "provider_preflight_rejected"
            self.repository.mark_preflight_failure(self.lease, job_id, code, now=self.clock())
            return {"status": "blocked_input", "job_id": job_id, "code": code}
        try:
            attempt = self.repository.reserve_attempt(self.lease, job_id, now=self.clock())
        except StorageError as error:
            if error.code in {"budget_exhausted", "not_ready", "stale_revision"}:
                if error.code == 'budget_exhausted':
                    with self.database.transaction(self.lease, now=self.clock()) as tx:
                        tx.connection.execute("UPDATE coaching_jobs SET error_code='budget_exhausted',updated_at=? WHERE job_id=? AND state IN ('queued','retry_wait')", (self.clock(), job_id))
                return {"status": error.code, "job_id": job_id}
            raise
        prepared = prepared.for_attempt(attempt["attempt_id"])
        try:
            _, body = self.provider.encode(prepared)
            self.repository.save_prepared(self.lease, attempt["attempt_id"], attempt["dispatch_token"],
                                      {"codec_version": self.provider.configuration.policy_version,
                                       "config_hash": prepared.config_hash,
                                       "provider": self.provider.configuration.provider,
                                       "model": self.provider.configuration.model,
                                       "body_json": body.decode("utf-8"), "body_hash": hashlib.sha256(body).hexdigest(),
                                       "estimated_input_tokens": prepared.encoded_input_token_count,
                                       "estimator_method": prepared.estimator_method,
                                       "estimator_version": prepared.estimator_version,
                                       "estimator_uncertainty": prepared.estimator_uncertainty,
                                       "output_token_limit": prepared.max_output_tokens, "deadline": prepared.deadline},
                                          now=self.clock())
        except (ValueError, TypeError, KeyError, StorageError) as error:
            if isinstance(error, StorageError) and error.code not in {"invalid_input", "not_ready"}:
                raise  # ownership/DB failures cannot grant or release authority
            outcome = ProviderOutcome("not_dispatched", "provider_preflight_rejected")
            self.repository.fail_attempt(self.lease, attempt["attempt_id"], attempt["dispatch_token"],
                                         error_code=outcome.error_code, proven_not_submitted=True,
                                         transport_result=outcome.as_dict(), now=self.clock())
            return {"status": "failed", "job_id": job_id, "attempt_id": attempt["attempt_id"], "code": outcome.error_code}
        if after_reservation:
            after_reservation(attempt)
        def dispatch():
            if not self._lease_covers(job["deadline"]):
                raise StorageError("not_ready", {"reason": "workspace_lease_coverage"})
            grant = self.repository.mark_dispatched(self.lease, attempt["attempt_id"], attempt["dispatch_token"], now=self.clock())
            if not grant.get("dispatch"):
                raise StorageError("not_ready")
            if after_dispatch:
                after_dispatch(attempt)
        outcome = self.provider.send(prepared, dispatch_guard=dispatch)
        if outcome.phase != "response_received":
            result = self.repository.fail_attempt(self.lease, attempt["attempt_id"], attempt["dispatch_token"],
                                                   error_code=outcome.error_code or "provider_result_unknown",
                                                   proven_not_submitted=outcome.phase == "not_dispatched",
                                                   transport_result=outcome.as_dict(), now=self.clock())
            return {"status": "provider_result_unknown" if result["phase"] == "unknown" else "failed",
                    "job_id": job_id, "attempt_id": attempt["attempt_id"], "code": outcome.error_code}
        recorded = self.repository.record_response(self.lease, attempt["attempt_id"], attempt["dispatch_token"], outcome.as_dict(), now=self.clock())
        if after_response:
            after_response(recorded)
        return self._validate(principal, recorded)

    def _invalid(self, principal, attempt, code, validator_version):
        with self.database.transaction(self.lease, now=self.clock()) as tx:
            self.repository.finish_validation(tx, attempt["attempt_id"], validator_version=validator_version,
                                               outcome="invalid", error_code=code,
                                               athlete_id=principal.athlete_id, now=self.clock())
        return {"status": "invalid_response", "attempt_id": attempt["attempt_id"], "code": code}

    def _validate(self, principal, attempt, *, validator_version=VALIDATOR_VERSION):
        if validator_version != VALIDATOR_VERSION:
            raise DomainError("unsupported_version", "Requested validator is not configured in this worker")
        result = attempt.get("response")
        if not isinstance(result, dict) or result.get("phase") != "response_received":
            raise DomainError("not_ready", "No saved provider response is available for validation")
        if result.get("error_code") or not result.get("body_complete"):
            if result.get("http_status") == 429:
                failed = self.repository.fail_attempt(self.lease, attempt["attempt_id"], attempt["dispatch_token"],
                                                      error_code="provider_rate_limited", retryable=True,
                                                      retry_at=result.get("retry_at"), now=self.clock())
                return {"status": "retry_wait", "attempt_id": attempt["attempt_id"], "code": failed.get("error_code")}
            return self._invalid(principal, attempt, result.get("error_code") or "provider_response_incomplete", validator_version)
        finish = result.get("finish_reason")
        if finish not in {"STOP", "stop", "end_turn", "stop_sequence"}:
            return self._invalid(principal, attempt, "provider_finish_not_successful", validator_version)
        try:
            value = json.loads(result.get("text") or "", parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        except (ValueError, TypeError, RecursionError):
            return self._invalid(principal, attempt, "provider_review_json_invalid", validator_version)
        # Application callback validates strict schema/current dependencies and
        # persists the review/candidate in one fenced transaction. It derives
        # authority from the trusted job/principal, never provider flags.
        return self.receive_review(principal, attempt["attempt_id"], value, validator_version=validator_version)

    def replay(self, principal, attempt_id, *, validator_version=VALIDATOR_VERSION):
        self._principal(principal)
        with self.database.read() as tx:
            attempt = self.repository.get_attempt(tx, principal.athlete_id, attempt_id, private=True)
        return self._validate(principal, attempt, validator_version=validator_version)
