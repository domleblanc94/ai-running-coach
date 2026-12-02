"""Explicit bounded source work; every saved read remains free of fetch effects."""
from __future__ import annotations

import time
import uuid
import random
from dataclasses import dataclass
from datetime import datetime, timezone

from garmin_personal_api import GarminPersonalError
from ..storage import StorageError
from ..domain import DomainError
from .normalizer import NORMALIZER_VERSION, normalize_archive
from .provider import MeteredSession, SourcePayloadError, SourceDetailBundle


@dataclass(frozen=True)
class SourcePolicy:
    """Application limits, not assertions about Garmin account quotas."""
    activities: int = 10
    http_requests: int = 30
    bytes: int = 50 * 1024 * 1024
    seconds: int = 300
    discovery_pages: int = 3


class RepositoryMeter:
    def __init__(self, repository, lease, account_id, run_id, clock, binding=None):
        self.repository, self.lease, self.account_id, self.run_id, self.clock = repository, lease, account_id, run_id, clock
        self.totals, self.last_key = {}, None
        self.binding = binding

    def reserve(self, request_key):
        binding_args = {"binding_fingerprint": self.binding["source_identity"], "base_url": self.binding["base_url"]} if self.binding else {}
        receipt = self.repository.reserve_request(self.lease, self.account_id, self.run_id, request_key,
                                                  byte_estimate=65536, now=self.clock(), **binding_args)
        self.last_key = request_key
        return receipt

    def record(self, request_key, **values):
        self.totals[request_key] = values.setdefault("bytes_received", self.totals.get(request_key, 0))
        return self.repository.record_request(self.lease, self.account_id, self.run_id, request_key, now=self.clock(), **values)

    def pause_auth(self):
        if self.last_key is not None:
            self.record(self.last_key, auth_failed=True)


class IngestionWorker:
    def __init__(self, database, repository, lease, source, *, clock=time.time,
                 normalizer=normalize_archive, jitter=None):
        self.database, self.repository, self.lease, self.source = database, repository, lease, source
        self.clock, self.normalizer = clock, normalizer
        self.jitter = jitter or (lambda delay: random.uniform(delay * .8, delay * 1.2))

    def start_run(self, account_id, *, run_id=None, policy=SourcePolicy()):
        run_id = run_id or uuid.uuid4().hex
        now = self.clock()
        client = getattr(self.source, "client", None)
        binding = getattr(self.source, "binding", None)
        if client is not None:
            with self.database.read() as tx:
                self.repository.verify_binding(tx, account_id, client.fingerprint, client.base_url)
        self.repository.create_run(self.lease, account_id, run_id, http_limit=policy.http_requests,
                                   byte_limit=policy.bytes, activity_limit=policy.activities,
                                   deadline=now + policy.seconds, now=now)
        meter = RepositoryMeter(self.repository, self.lease, account_id, run_id, self.clock, binding)
        if client is not None:
            if isinstance(client.session, MeteredSession):
                client.session.meter = meter
            else:
                client.session = MeteredSession(client.session, meter, clock=self.clock)
        elif hasattr(self.source, "set_meter"):
            self.source.set_meter(meter)
        return run_id

    def discover_page(self, account_id, run_id, *, start_date, end_date, cursor=None,
                      history=False, limit=50, scope_id=None):
        """Fetch outside writes, then atomically summaries, jobs, cursor, receipt."""
        if account_id != self.source.account_scope:
            raise ValueError("Source account binding mismatch")
        scope_id = scope_id or (("history:" + str(start_date) + ":" + str(end_date)) if history else "summary:" + run_id)
        with self.database.read() as tx:
            checkpoint = self.repository.discovery_checkpoint(tx, account_id, scope_id)
        expected_cursor = checkpoint["cursor"] if checkpoint else None
        if cursor is None:
            if checkpoint and checkpoint["cursor"] is None:
                return {"status": "enumeration_complete", "next_cursor": None, "scope_id": scope_id}
            cursor = checkpoint["cursor"] if checkpoint else 0
        self.repository.begin_discovery(self.lease, account_id, run_id, scope_id, history=history, now=self.clock())
        try:
            page = self.source.discover(start_date, end_date, cursor, limit=limit)
            page_key = str(cursor)
            with self.database.transaction(self.lease) as tx:
                return self.repository.commit_summary_page(tx, account_id, run_id, page_key,
                                                           page["items"], page["next_cursor"], history=history,
                                                           normalizer_version=NORMALIZER_VERSION,
                                                           scope_id=scope_id, expected_cursor=expected_cursor)
        except (GarminPersonalError, StorageError, SourcePayloadError, DomainError, ValueError) as error:
            if isinstance(error, StorageError) and error.code in {"busy", "lease_lost"}:
                raise  # stale workspace ownership cannot record any new outcome
            code = error.code if isinstance(error, (GarminPersonalError, StorageError)) and error.code else "invalid_source_payload"
            state = "blocked_auth" if code in {"key_rejected", "access_token_rejected", "blocked_auth"} else "failed_terminal" if code == "permission_denied" else "quarantined" if isinstance(error, (SourcePayloadError, DomainError, ValueError)) else "retry_wait"
            self.repository.fail_discovery(self.lease, account_id, run_id, scope_id, code,
                                           state=state, history=history, now=self.clock())
            raise

    def process_one(self, account_id, run_id, *, worker="source-worker", after_fetch=None):
        if account_id != self.source.account_scope:
            raise ValueError("Source account binding mismatch")
        try:
            claim = self.repository.claim_detail(self.lease, account_id, worker, run_id, now=self.clock())
        except StorageError as error:
            if error.code == "forbidden" and error.details.get("reason") == "permission_denied":
                return {"status": "blocked_auth", "code": "permission_denied"}
            if error.code in {"budget_exhausted", "blocked_auth", "retry_wait"}:
                return {"status": error.code, "next_at": error.details.get("next_at")}
            raise
        if claim is None:
            return {"status": "idle_or_budget_limited"}
        try:
            # Download/parse are bounded and run with no SQLite write transaction.
            if self.normalizer is normalize_archive:
                import fitdecode  # preflight local dependency before source HTTP
            bundle = self.source.fetch_detail(claim.provider_id)
            if isinstance(bundle, SourceDetailBundle):
                archive, identity = bundle.archive, bundle.source_identity
            else:
                archive, identity = bundle
            if identity.get("account_scope") != account_id or identity.get("source_activity_id") != claim.provider_id:
                raise SourcePayloadError("Fetched detail identity/account mismatch")
            normalized = self.normalizer(archive, identity, normalizer_version=claim.normalizer_version)
            if isinstance(bundle, SourceDetailBundle):
                from ..ingestion_contracts import normalize_detail
                normalized["metadata"]["summary_metrics"] = bundle.summary_payload
                if bundle.split_groups:
                    normalized["split_groups"] = bundle.split_groups
                    normalized["components"]["split_groups"] = {"availability": "available", "source": self.source.source,
                                                                "parse_complete": True, "capability_supported": True,
                                                                "units": {}, "field_coverage": {}}
                normalized["zone_durations"].extend(bundle.zone_durations)
                normalized["zone_snapshots"].extend(bundle.current_zone_snapshots)
                if normalized["zone_durations"] or normalized["zone_snapshots"]:
                    normalized["components"]["zones"]["availability"] = "available"
                normalized = normalize_detail(normalized)
            if after_fetch:
                after_fetch(claim, normalized)
            claim = self.repository.heartbeat_detail(self.lease, claim, now=self.clock())
            result = self.repository.commit_detail(self.lease, claim, claim.activity_revision, normalized, now=self.clock())
            return {"status": "succeeded", "result": result,
                    "beta_blocker": normalized.get("metadata", {}).get("coverage", {}).get("beta_blocker")}
        except (KeyboardInterrupt, SystemExit):
            # Simulated/process loss leaves durable running lease to expire.
            raise
        except Exception as error:
            state, code, next_at = self._failure(error, claim)
            if state == "blocked_auth" and getattr(error, "status_code", None) != 403:
                client = getattr(self.source, "client", None)
                if client is not None and isinstance(client.session, MeteredSession):
                    client.session.meter.pause_auth()
            transient = (state in {"retry_wait", "failed_terminal"}
                         and not isinstance(error, StorageError)
                         and code not in {"rate_limited", "source_endpoint_unsupported", "source_not_found", "permission_denied", "normalizer_dependency_missing"})
            self.repository.fail_detail(self.lease, claim, code, state=state, next_at=next_at,
                                        transient_failure=transient, now=self.clock())
            return {"status": state, "code": code, "next_at": next_at}

    def run_detail_batch(self, account_id, run_id, *, worker="source-worker"):
        results = []
        # Repository admissions remain authoritative across repeated batches.
        for _ in range(100):
            result = self.process_one(account_id, run_id, worker=worker)
            results.append(result)
            if result["status"] in {"idle_or_budget_limited", "budget_exhausted", "blocked_auth"}:
                break
            if result.get("code") in {"budget_exhausted", "batch_limit", "budget_limit", "rate_limited"} or result["status"] == "retry_wait" and not result.get("code"):
                break
        return results

    def tick(self, account_id, *, start_date, end_date, history_start=None,
             history_end=None, policy=SourcePolicy(), summary_scan_id=None):
        """One bounded scheduled tick: discover, checkpoint history, fetch detail.

        Daily summary scopes and history scopes survive a new run/process. A
        completed history enumeration gets one distinct fresh identity pass;
        neither pass claims that queued detail is complete. No per-activity
        manual download opt-in or coaching/model side effect is involved.

        The default summary scan is a bounded daily snapshot. A host offering
        an explicit fresh refresh must provide a new summary_scan_id; reusing a
        completed day's scope intentionally performs no additional source poll.
        """
        run = self.start_run(account_id, policy=policy)
        scan = summary_scan_id or datetime.fromtimestamp(self.clock(), timezone.utc).date().isoformat()
        summary_scope = "summary:" + str(start_date) + ":" + str(end_date) + ":" + scan
        result = {"run_id": run, "summary": [], "history": None, "details": []}
        try:
            for _ in range(policy.discovery_pages):
                page = self.discover_page(account_id, run, start_date=start_date, end_date=end_date, scope_id=summary_scope)
                result["summary"].append(page)
                if page.get("next_cursor") is None:
                    break
            if history_start is not None:
                history_end = history_end or end_date
                page = self.discover_page(account_id, run, start_date=history_start, end_date=history_end, history=True)
                result["history"] = {"enumeration": page, "identity_verification": "pending"}
                if page.get("next_cursor") is None:
                    verify = self.discover_page(account_id, run, start_date=history_start, end_date=history_end,
                                                history=True, scope_id="history-verify:" + str(history_start) + ":" + str(history_end))
                    result["history"]["identity_verification"] = verify
            result["details"] = self.run_detail_batch(account_id, run)
            result["status"] = "budget_limited" if any(item.get("code") == "budget_exhausted" or item["status"] == "budget_exhausted" for item in result["details"]) else "paused" if any(item["status"] == "blocked_auth" or item.get("code") == "rate_limited" or item["status"] == "retry_wait" and not item.get("code") for item in result["details"]) else "bounded_tick_complete"
        except StorageError as error:
            if error.code == "forbidden" and error.details.get("reason") == "permission_denied":
                result.update(status="paused", code="permission_denied")
                return result
            if error.code not in {"budget_exhausted", "blocked_auth", "retry_wait"}:
                raise
            result.update(status="budget_limited" if error.code == "budget_exhausted" else "paused", code=error.code)
        except GarminPersonalError as error:
            if error.action_required and error.status_code != 403:
                client = getattr(self.source, "client", None)
                if client is not None and isinstance(client.session, MeteredSession):
                    client.session.meter.pause_auth()
            result.update(status="retry_wait" if error.status_code == 429 else "paused" if error.status_code == 403 else "blocked_auth" if error.action_required else "source_fetch_failed",
                          code=error.code)
        return result

    def _failure(self, error, claim):
        if isinstance(error, ModuleNotFoundError):
            return "failed_terminal", "normalizer_dependency_missing", None
        if isinstance(error, GarminPersonalError):
            if error.status_code == 403:
                return "failed_terminal", "permission_denied", None
            if error.status_code in (400, 401) and (error.action_required or error.status_code == 401):
                return "blocked_auth", error.code, None
            if error.status_code == 429:
                return "retry_wait", "rate_limited", max(self.clock(), error.retry_at or self.clock() + 60)
            if error.status_code == 404:
                code = "source_not_ready_or_not_found"
            elif error.status_code in (405, 501):
                return "unsupported", "source_endpoint_unsupported", None
            else:
                code = error.code
        elif isinstance(error, (ValueError, SourcePayloadError, DomainError)):
            # Safe code/hash only: exception text, source bodies/FIT are not saved.
            return "quarantined", "invalid_source_payload", None
        elif isinstance(error, StorageError):
            code = error.code
            if code in {"blocked_auth", "account_blocked_auth"}:
                return "blocked_auth", code, None
            if code in {"lease_lost", "busy", "stale_revision", "conflict"}:
                return "retry_wait", code, self.clock() + 60
            if code in {"budget_exhausted", "batch_limit", "budget_limit", "account_retry_wait", "rate_limited"}:
                return "retry_wait", code, self.clock() if code in {"budget_exhausted", "batch_limit", "budget_limit"} else self.clock() + 60
        else:
            code = "source_worker_error"
        attempt = claim.failure_count + 1
        if attempt > 3:
            return "failed_terminal", code, None
        delay = (60, 300, 1800)[min(attempt - 1, 2)]
        return "retry_wait", code, self.clock() + max(0, self.jitter(delay))
