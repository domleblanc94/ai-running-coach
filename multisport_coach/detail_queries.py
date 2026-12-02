"""Saved-only M3 queries shared by every host contract adapter.

Cursor positions are bounded hints, never authorization: every read rechecks the
trusted athlete, current source policy and immutable current-detail watermark.
"""
from copy import deepcopy
from .domain import DomainError, fields, require, text
from .ingestion_contracts import CONTENT_STATES, DETAIL_COMPONENTS, JOB_STATES, PAGE_LIMIT

DETAIL_META_FIELDS = {"detail_set_id", "revision", "content_hash", "source_hash", "activity_id", "activity_observation_revision", "current_detail_revision", "normalizer_version", "source_identity", "components", "metadata", "zone_snapshots", "zone_durations", "relationships", "created_at", "recorded_at"}
JOB_PUBLIC_FIELDS = {"job_id", "id", "kind", "job_type", "type", "activity_id", "account_id", "account_scope", "state", "phase", "attempt_count", "failure_count", "latest_attempt_id", "created_at", "started_at", "completed_at", "next_at", "retry_at", "last_success_at", "detail_set_id", "error_code", "action_required", "progress", "attempts"}
STATUS_PUBLIC_FIELDS = {"account_id", "account_scope", "provider", "summary", "history", "details", "source_state", "budgets", "job_counts", "as_of", "summary_freshness", "history_enumeration", "detail_coverage", "auth_state", "retry_at", "readiness"}


class SavedIngestionQueries:
    def __init__(self, service, repository):
        self.service, self.repository = service, repository

    def _job(self, value):
        if value is None:
            return None
        result = {key: deepcopy(item) for key, item in value.items() if key in JOB_PUBLIC_FIELDS}
        if "state" in result:
            require(result["state"] in JOB_STATES, "Stored job has unsupported state")
        if isinstance(result.get("progress"), dict):
            result["progress"] = {key: item for key, item in result["progress"].items() if key in {"completed", "total", "unit", "component"}}
        # Attempts expose durable status/counters, never provider response bodies.
        if "attempts" in result:
            require(isinstance(result["attempts"], list) and len(result["attempts"]) <= 100, "Stored attempt history exceeds response bound")
            result["attempts"] = [{key: item for key, item in attempt.items() if key in {"attempt_id", "state", "started_at", "completed_at", "error_code", "retry_at", "http_requests", "response_bytes"}} for attempt in result["attempts"]]
        return result

    def _resolve(self, tx, principal, identity):
        require(isinstance(identity, dict), "Activity identity is required")
        if set(identity) == {"activity_id"}:
            text(identity["activity_id"], "activity ID", 128)
            row = self.repository.resolve_activity(tx, principal.athlete_id, activity_id=identity["activity_id"])
        elif set(identity) == {"provider", "account_scope", "source_activity_id"}:
            for key, value in identity.items():
                text(value, key, 256)
            row = self.repository.resolve_activity(tx, principal.athlete_id, source_identity=identity)
        elif set(identity) == {"legacy_alias"}:
            alias = identity["legacy_alias"]
            fields(alias, {"namespace", "external_id", "account_scope"}, {"namespace", "external_id"})
            require(alias["namespace"] == "legacy_activity", "Unsupported activity alias namespace")
            text(alias["external_id"], "legacy external ID", 256)
            target = tx.resolve_alias(alias["namespace"], alias["external_id"])
            if target is None or target["kind"] != "activity":
                raise DomainError("not_found", "Activity not found")
            row = self.repository.resolve_activity(tx, principal.athlete_id, activity_id=target["id"])
            if alias.get("account_scope") is not None:
                text(alias["account_scope"], "account scope", 256)
                if row["payload"].get("account_scope") != alias["account_scope"]:
                    raise DomainError("not_found", "Activity not found")
        else:
            raise DomainError("invalid_input", "Use canonical activity ID, a full provider/account/source identity or a scoped legacy alias")
        if row is None or row["athlete_id"] != principal.athlete_id or not self.service._trusted_activity(row):
            raise DomainError("not_found", "Saved activity unavailable for coaching; see labelled source audit")
        return row

    def _cursor(self, value, principal, activity, detail, component):
        if value is None:
            return -1
        fields(value, {"schema_version", "athlete_id", "activity_id", "detail_set_id", "detail_revision", "current_detail_revision", "content_hash", "component", "after_index"}, {"schema_version", "athlete_id", "activity_id", "detail_set_id", "detail_revision", "current_detail_revision", "content_hash", "component", "after_index"})
        require(type(value["schema_version"]) is int and value["schema_version"] == 1, "Unsupported detail cursor version")
        require(value["athlete_id"] == principal.athlete_id and value["activity_id"] == activity["id"] and value["component"] == component, "Cursor scope differs from requested component")
        require(type(value["detail_revision"]) is int and value["detail_revision"] > 0 and type(value["current_detail_revision"]) is int and value["current_detail_revision"] > 0, "Invalid detail cursor revision")
        require(type(value["after_index"]) is int and -1 <= value["after_index"] < 50000, "Invalid detail cursor position")
        if detail is None or value["detail_set_id"] != detail["detail_set_id"] or value["detail_revision"] != detail["revision"] or value["content_hash"] != detail["content_hash"] or value["current_detail_revision"] != detail["current_detail_revision"]:
            raise DomainError("stale_revision", "Saved detail changed; restart the affected component page")
        record_count = detail["components"][component].get("record_count")
        require(value["after_index"] == -1 or (type(record_count) is int and value["after_index"] < record_count), "Cursor position exceeds saved component")
        return value["after_index"]

    def _next_cursor(self, principal, activity, detail, component, index):
        if index is None:
            return None
        return {"schema_version": 1, "athlete_id": principal.athlete_id, "activity_id": activity["id"], "detail_set_id": detail["detail_set_id"], "detail_revision": detail["revision"], "current_detail_revision": detail["current_detail_revision"], "content_hash": detail["content_hash"], "component": component, "after_index": index}

    def details(self, tx, principal, identity, requested):
        activity = self._resolve(tx, principal, identity)
        requested = {} if requested is None else requested
        fields(requested, set(DETAIL_COMPONENTS))
        detail = self.repository.current_detail(tx, principal.athlete_id, activity["id"])
        latest = self._job(self.repository.latest_activity_job(tx, principal.athlete_id, activity["id"]))
        if detail is not None:
            current = self.service._owned(tx, principal, "detail", activity["id"])
            if current["payload"].get("detail_set_id") != detail["detail_set_id"]:
                raise DomainError("not_ready", "Saved detail watermark is inconsistent; retry after recovery")
            detail = dict(detail, current_detail_revision=current["revision"])
            require(self.service._trusted_activity({"payload": detail["source_identity"]}), "Saved detail source is not eligible")
            if detail["source_identity"]["account_scope"] != activity["payload"]["account_scope"]:
                raise DomainError("not_found", "Detail account does not match activity")
            metadata = {key: deepcopy(item) for key, item in detail.items() if key in DETAIL_META_FIELDS}
        else:
            metadata = None
        projections = {}
        for component in DETAIL_COMPONENTS:
            saved = detail["components"][component] if detail is not None else {"availability": "not_attempted" if latest is None or latest.get("state") == "queued" else "unknown", "record_count": None, "missing_reason": "No successful normalized detail is saved; inspect the separate fetch job", "field_coverage": {}, "units": {}}
            require(saved["availability"] in CONTENT_STATES, "Unsupported saved content availability")
            value = {"requested": component in requested, "content": deepcopy(saved), "items": [], "next_cursor": None}
            if component in requested:
                selection = requested[component]
                fields(selection, {"limit", "cursor"})
                limit = selection.get("limit", 50)
                require(type(limit) is int and 1 <= limit <= PAGE_LIMIT, "Detail page limit must be 1..200")
                after = self._cursor(selection.get("cursor"), principal, activity, detail, component)
                if detail is not None:
                    page = self.repository.page_detail(tx, principal.athlete_id, detail["detail_set_id"], component, after_index=after, limit=limit)
                    value["items"] = page["items"]
                    value["total"] = page["total"]
                    value["next_cursor"] = self._next_cursor(principal, activity, detail, component, page["next_index"])
            projections[component] = value
        profiles = tx.list("profile", principal.athlete_id, limit=1)
        coach_zones = profiles[0]["payload"].get("sport_zones", {}) if profiles else {}
        return {"activity": self.service._activity(activity), "last_successful_detail": metadata, "detail_freshness": {"current_detail_revision": detail["current_detail_revision"] if detail else None, "current_activity_revision": activity["revision"], "detail_activity_revision": detail["activity_observation_revision"] if detail else None, "matches_current_activity": detail["activity_observation_revision"] == activity["revision"] if detail else None}, "latest_fetch_job": latest, "components": projections, "coach_profile_zones": {"scope": "current_coach_profile", "source": "configured_profile", "zones": coach_zones, "historical_substitution": False}, "limitations": ["Saved evidence only; no source refresh, job start or model call was made", "Current coach and Garmin-at-sync zones are separate from activity-recorded historical bounds", "Timer state and observed physical motion are different channels"]}

    def run(self, operation, principal, *, identity=None, components=None, job_id=None, account_scope=None):
        try:
            with self.service.database.read() as tx:
                if operation == "activity_details":
                    require(job_id is None and account_scope is None, "Unexpected detail query parameters")
                    value = self.details(tx, principal, identity, components)
                elif operation == "get_ingest_job":
                    require(identity is None and components is None and account_scope is None, "Unexpected job query parameters")
                    text(job_id, "job ID", 128)
                    job = self.repository.get_job(tx, principal.athlete_id, job_id)
                    if job is None:
                        raise DomainError("not_found", "Job not found")
                    value = self._job(job)
                elif operation == "ingest_status":
                    require(identity is None and components is None and job_id is None, "Unexpected status query parameters")
                    text(account_scope, "account scope", 256)
                    status = self.repository.status(tx, principal.athlete_id, account_scope)
                    if status is None:
                        raise DomainError("not_found", "Source account not found")
                    value = {key: deepcopy(item) for key, item in status.items() if key in STATUS_PUBLIC_FIELDS}
                    value["model_dispatches"] = 0
                    value["read_side_effects"] = False
                else:
                    raise DomainError("invalid_input", "Unsupported ingestion query")
                return self.service._bounded({"ok": True, "status": "read", "value": value, "revisions": self.service._vector(tx, principal), "as_of": self.service.clock(), "warnings": []})
        except Exception as exc:
            if isinstance(exc, DomainError):
                raise
            if hasattr(exc, "code"):
                raise DomainError(exc.code, "Saved ingestion query rejected") from None
            raise
