"""One transactional command/query facade for isolated M2 host contract adapters."""
from datetime import datetime, timezone, date
import json
from source_policy import approved_activity_source
from .projections import enqueue_canonical_export
from .ingestion_contracts import SUMMARY_FIELDS
from .domain import API_VERSION, KINDS, DomainError, Principal, fields, require, text, validate, vector


MATERIAL_KINDS = KINDS | {"activity", "detail", "course", "strategy"}
ACTIVITY_FIELDS = SUMMARY_FIELDS | {"legacy_id", "duration_seconds"}


class CoachService:
    def __init__(self, database, lease, *, clock=None, ingestion_repository=None):
        self.database, self.lease = database, lease
        self.ingestion_repository = ingestion_repository
        self.clock = clock or (lambda: datetime.now(timezone.utc).isoformat())

    def _bounded(self, result):
        result["readiness"] = {"stage": "m2_foundation", "ai_ready": False, "cutover_ready": False, "requires_reconciliation": True, "reason": "M2 supports a domain subset; resolve migration blockers and later acceptance gates before activation"}
        require(len(json.dumps(result, allow_nan=False).encode()) <= 524288, "Response exceeds byte limit; use a smaller bounded selection")
        return result

    def _owned(self, tx, principal, kind, entity_id):
        record = tx.get(kind, entity_id)
        if record is None or record["athlete_id"] != principal.athlete_id:
            raise DomainError("not_found", "Entity not found")
        return record

    def _vector(self, tx, principal):
        # Per-kind clocks include material additions/corrections without enumerating history.
        return tx.collection_vector(principal.athlete_id, sorted(MATERIAL_KINDS))

    def _result_vector(self, tx, principal, value, expected=None):
        result = self._vector(tx, principal)
        for key in expected or {}:
            if not key.startswith("collection:"):
                kind, entity_id = key.split(":", 1)
                row = tx.get(kind, entity_id)
                if row and row["athlete_id"] == principal.athlete_id:
                    result[key] = row["revision"]
        def collect(item):
            if isinstance(item, dict):
                if {"kind", "id", "athlete_id", "revision", "payload"} <= set(item):
                    if item["athlete_id"] == principal.athlete_id:
                        result[f"{item['kind']}:{item['id']}"] = item["revision"]
                    return
                for child in item.values():
                    collect(child)
            elif isinstance(item, list):
                for child in item:
                    collect(child)
        collect(value)
        return result

    def _check(self, tx, principal, expected):
        changed = {}
        for key, revision in vector(expected).items():
            kind, entity_id = key.split(":", 1)
            if kind == "collection":
                require(entity_id in MATERIAL_KINDS, "Invalid collection revision")
                current = tx.collection_vector(principal.athlete_id, [entity_id])[key]
                if current != revision:
                    changed[key] = current
                continue
            row = tx.get(kind, entity_id)
            if row is not None and row["athlete_id"] != principal.athlete_id:
                raise DomainError("not_found", "Entity not found")
            current = 0 if row is None else row["revision"]
            if current != revision:
                changed[key] = current
        if changed:
            raise DomainError("stale_revision", "State changed; refresh before resubmitting", {"current_revisions": changed})

    def _reference_validation(self, tx, principal, kind, data):
        refs = {"event_id": "event", "course_id": "course", "plan_id": "plan", "session_id": "session", "activity_id": "activity"}
        for name, target in refs.items():
            if data.get(name):
                self._owned(tx, principal, target, data[name])
        for name, target in (("goal_ids", "goal"), ("activity_ids", "activity"), ("report_ids", "report")):
            for entity_id in data.get(name, []):
                self._owned(tx, principal, target, entity_id)
        if kind == "plan":
            self._check(tx, principal, data["dependencies"])
            current = self._vector(tx, principal)
            mandatory = {key for key in current if key.split(":", 1)[1] in {"profile", "availability", "goal", "event"}}
            require(mandatory <= set(data["dependencies"]), "Plan must capture current profile, availability, goal and event dependencies")
        if kind == "goal" and data.get("event_id"):
            require(self._owned(tx, principal, "event", data["event_id"])["payload"]["sport"] == data["sport"], "Goal and event sports differ")

    def _put(self, tx, principal, item, expected):
        fields(item, {"kind", "id", "data"}, {"kind", "id", "data"})
        kind, entity_id = item["kind"], item["id"]
        text(entity_id, "entity ID", 128)
        data = validate(kind, item["data"])
        key = f"{kind}:{entity_id}"
        require(key in expected, "Expected entity revision is required")
        existing = tx.get(kind, entity_id)
        if existing is not None:
            self._owned(tx, principal, kind, entity_id)
        if kind in {"profile", "availability"}:
            require(not any(row["id"] != entity_id for row in tx.list(kind, principal.athlete_id)), "Only one profile and availability per athlete")
        if kind in {"report", "outcome"}:
            require(existing is None, "Reports/outcomes are append-only; create a correction")
            if data.get("supersedes_id"):
                old = self._owned(tx, principal, kind, data["supersedes_id"])
                require(f"{kind}:{old['id']}" in expected, "Correction requires previous revision")
        self._reference_validation(tx, principal, kind, data)
        return tx.put(kind, entity_id, principal.athlete_id, data, expected[key])

    def _today(self, tx, principal):
        from zoneinfo import ZoneInfo
        profiles = tx.list("profile", principal.athlete_id, limit=1)
        zone = profiles[0]["payload"]["timezone"] if profiles else "UTC"
        return datetime.fromisoformat(self.clock()).astimezone(ZoneInfo(zone)).date().isoformat()

    def _capacity(self, settings, when):
        return settings.get("exceptions", {}).get(when, settings.get("weekly_minutes", {}).get(str(date.fromisoformat(when).weekday())))

    def _validate_schedule(self, tx, principal, changed_ids):
        sessions = [self._owned(tx, principal, "session", entity_id) for entity_id in changed_ids]
        today = self._today(tx, principal)
        dates = {row["payload"]["date"] for row in sessions if row["id"] in changed_ids and row["payload"]["date"] >= today and row["payload"]["sport"] != "rest"}
        availability = tx.list("availability", principal.athlete_id, limit=1)
        settings = availability[0]["payload"] if availability else {}
        for when in dates:
            available = self._capacity(settings, when)
            if available is None:
                continue
            require(available > 0, "Session falls on explicitly unavailable day")
            total = tx.connection.execute("SELECT COALESCE(SUM(json_extract(r.payload, '$.duration_minutes')),0) FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload, '$.date')=? AND json_extract(r.payload, '$.sport') != 'rest'", (principal.athlete_id, when)).fetchone()[0]
            require(total <= available, "Combined sessions exceed daily availability")

    def _schedule_warnings(self, tx, principal):
        warnings = []
        availability = tx.list("availability", principal.athlete_id, limit=1)
        settings = availability[0]["payload"] if availability else {}
        today = self._today(tx, principal)
        for row in tx.list("session", principal.athlete_id, limit=100):
            data = row["payload"]
            if data["date"] >= today and data["sport"] != "rest":
                capacity = self._capacity(settings, data["date"])
                if capacity is None or data.get("duration_minutes") is None:
                    warnings.append({"code": "capacity_unverified", "session_id": row["id"], "reason": "Availability or duration is unknown; no estimate was invented"})
                elif capacity == 0:
                    warnings.append({"code": "schedule_conflict", "session_id": row["id"], "reason": "Saved availability changed; review schedule"})
        return warnings

    def execute(self, operation, envelope, principal):
        """Validate auth before receipt lookup; replay before stale checks; commit once."""
        request_id = envelope.get("request_id") if isinstance(envelope, dict) else None
        try:
            require(isinstance(principal, Principal), "Trusted principal required")
            if principal.installation_id != self.database.installation_id:
                raise DomainError("forbidden", "Wrong installation")
            fields(envelope, {"api_version", "request_id", "expected_revisions", "payload"}, {"api_version", "request_id", "expected_revisions", "payload"})
            if envelope["api_version"] != API_VERSION:
                raise DomainError("unsupported_version", "Unsupported API version")
            text(request_id, "request ID", 128)
            require(len(json.dumps(envelope, allow_nan=False).encode()) <= 131072, "Command exceeds byte limit")
            expected = vector(envelope["expected_revisions"])
            payload = envelope["payload"]
            require(isinstance(payload, dict), "Expected payload object")
            self._authorize(operation, principal, payload)
            with self.database.transaction(self.lease) as tx:
                def action():
                    self._check(tx, principal, expected)
                    value, status = self._dispatch(tx, principal, operation, payload, expected)
                    if status in {"updated", "applied"}:
                        enqueue_canonical_export(tx, principal.athlete_id)
                    return self._bounded({"ok": True, "request_id": request_id, "status": status, "value": value, "revisions": self._result_vector(tx, principal, value, expected), "as_of": self.clock(), "warnings": self._schedule_warnings(tx, principal)})
                scope = f"{principal.installation_id}:{principal.athlete_id}:{principal.actor_id}:{operation}"
                return tx.command(scope, request_id, envelope, action)
        except Exception as exc:
            if isinstance(exc, DomainError):
                code, message, details = exc.code, exc.message, exc.details
            elif hasattr(exc, "code"):
                code, message, details = exc.code, "Storage command rejected", {}
            elif isinstance(exc, (ValueError, TypeError, KeyError, OverflowError)):
                code, message, details = "invalid_input", "Malformed command", {}
            else:
                raise
            return {"ok": False, "request_id": request_id, "status": code, "error": {"code": code, "message": message, "details": details}, "revisions": {}, "as_of": self.clock(), "warnings": []}

    def _authorize(self, operation, principal, payload):
        if operation not in {"upsert", "submit_proposal", "apply_proposal", "reject_proposal", "preview_import", "commit_import"}:
            raise DomainError("invalid_input", "Unsupported operation in M2")
        if principal.role == "mcp" and operation not in {"submit_proposal", "upsert"}:
            raise DomainError("forbidden", "MCP requires human application")
        if principal.role == "mcp" and operation == "upsert" and payload.get("kind") not in {"report", "outcome"}:
            raise DomainError("forbidden", "MCP cannot edit canonical training settings")
        if principal.role == "scheduler" and operation not in {"submit_proposal", "apply_proposal"}:
            raise DomainError("forbidden", "Scheduler cannot edit athlete reports/settings")
        if operation == "apply_proposal" and principal.role == "scheduler" and not principal.autonomous_apply:
            raise DomainError("forbidden", "Autonomous policy is disabled")

    def _dispatch(self, tx, principal, operation, payload, expected):
        if operation == "upsert":
            value = self._put(tx, principal, payload, expected)
            self._validate_schedule(tx, principal, {payload["id"]} if payload["kind"] == "session" else set())
            return value, "updated"
        if operation in {"submit_proposal", "preview_import"}:
            fields(payload, {"id", "summary", "changes"}, {"id", "summary", "changes"})
            text(payload["id"], "proposal ID", 128)
            text(payload["summary"], "summary")
            require(isinstance(payload["changes"], list) and 1 <= len(payload["changes"]) <= 100, "Invalid changes")
            keys = []
            for item in payload["changes"]:
                fields(item, {"kind", "id", "data"}, {"kind", "id", "data"})
                text(item["id"], "entity ID", 128)
                validate(item["kind"], item["data"])
                if principal.role == "scheduler" and item["kind"] not in {"plan", "session"}:
                    raise DomainError("forbidden", "Scheduler candidates can only change plans/sessions")
                keys.append(f"{item['kind']}:{item['id']}")
            require(len(keys) == len(set(keys)), "Duplicate changes")
            base = self._vector(tx, principal)
            require(set(base) <= set(expected), "Capture full dependency vector before proposing/importing")
            require(set(keys) <= set(expected), "Each changed entity needs a revision token")
            origin = "scheduled" if principal.role == "scheduler" else "interactive"
            candidate = {"summary": payload["summary"], "changes": payload["changes"], "dependencies": expected, "origin": origin, "state": "pending", "type": "import" if operation == "preview_import" else "proposal"}
            # Validate the complete preview in a savepoint and discard all effects.
            tx.connection.execute("SAVEPOINT candidate_preview")
            try:
                for item in payload["changes"]:
                    self._put(tx, principal, item, expected)
                self._validate_schedule(tx, principal, {item["id"] for item in payload["changes"] if item["kind"] == "session"})
            finally:
                tx.connection.execute("ROLLBACK TO candidate_preview")
                tx.connection.execute("RELEASE candidate_preview")
            return tx.put("proposal", payload["id"], principal.athlete_id, candidate, 0), "awaiting_review"
        fields(payload, {"proposal_id"}, {"proposal_id"})
        proposal = self._owned(tx, principal, "proposal", payload["proposal_id"])
        require(f"proposal:{proposal['id']}" in expected, "Proposal revision required")
        data = proposal["payload"]
        require(data["state"] == "pending", "Proposal is no longer pending")
        if operation == "reject_proposal":
            require(principal.role == "human", "Human rejection required")
            updated = dict(data, state="rejected")
            return tx.put("proposal", proposal["id"], principal.athlete_id, updated, proposal["revision"]), "rejected"
        require(operation in {"apply_proposal", "commit_import"}, "Unsupported proposal action")
        require((operation == "commit_import") == (data["type"] == "import"), "Wrong proposal action")
        if principal.role == "scheduler" and data["origin"] != "scheduled":
            raise DomainError("forbidden", "Interactive proposals require human Apply")
        self._check(tx, principal, data["dependencies"])
        # New material entities must also invalidate a captured dependency vector.
        current = self._vector(tx, principal)
        additions = {key: value for key, value in current.items() if key not in data["dependencies"]}
        if additions:
            raise DomainError("stale_revision", "New material state requires refreshed proposal", {"current_revisions": additions})
        changes = [self._put(tx, principal, item, data["dependencies"]) for item in data["changes"]]
        self._validate_schedule(tx, principal, {item["id"] for item in data["changes"] if item["kind"] == "session"})
        updated = tx.put("proposal", proposal["id"], principal.athlete_id, dict(data, state="applied"), proposal["revision"])
        return {"proposal": updated, "changes": changes}, "applied"

    def _activity(self, row):
        return dict(row, payload={key: value for key, value in row["payload"].items() if key in ACTIVITY_FIELDS})

    def _trusted_activity(self, row):
        data = row["payload"]
        return data.get("account_scope") not in {None, "", "legacy-unbound"} and approved_activity_source(data.get("source")) and all(data.get(name) is None or approved_activity_source(data[name]) for name in ("metrics_source", "stream_source"))

    def query(self, operation, principal, *, kind=None, entity_id=None, limit=100, cursor=None, identity=None, components=None, job_id=None, account_scope=None):
        require(isinstance(principal, Principal), "Trusted principal required")
        if principal.installation_id != self.database.installation_id:
            raise DomainError("forbidden", "Wrong installation")
        if operation in {"activity_details", "get_ingest_job", "ingest_status"}:
            require(kind is None and cursor is None and limit == 100, "Use independent component selections for detail queries")
            if entity_id is not None:
                require(operation == "activity_details" and identity is None, "Conflicting ingestion query identity")
                identity = {"activity_id": entity_id}
            from .detail_queries import SavedIngestionQueries
            repository = self.ingestion_repository
            if repository is None:
                from .storage.ingestion_repository import IngestionRepository
                repository = IngestionRepository(self.database)
            return SavedIngestionQueries(self, repository).run(operation, principal, identity=identity, components=components, job_id=job_id, account_scope=account_scope)
        require(identity is None and components is None and job_id is None and account_scope is None, "Ingestion parameters require a saved ingestion query")
        require(type(limit) is int and 1 <= limit <= 100, "Query limit must be 1..100")
        with self.database.read() as tx:
            offset = 0
            if cursor is not None:
                require(operation in {"list", "audit_activities"}, "Cursor only supports collection queries")
                fields(cursor, {"offset", "watermark"}, {"offset", "watermark"})
                require(type(cursor["offset"]) is int and 0 <= cursor["offset"] <= 10000000, "Invalid cursor offset")
                self._check(tx, principal, cursor["watermark"])
                require(set(cursor["watermark"]) == set(self._vector(tx, principal)), "Invalid cursor watermark; restart query")
                offset = cursor["offset"]
            if operation == "context":
                value = {name: tx.list(name, principal.athlete_id, limit=limit) for name in ("profile", "availability", "goal", "event", "plan", "session", "report", "outcome")}
                value["activities"] = [self._activity(row) for row in tx.list("activity", principal.athlete_id, limit=limit) if self._trusted_activity(row)]
            elif operation == "get":
                require(kind in KINDS | {"proposal", "activity"}, "Unsupported query kind")
                value = self._owned(tx, principal, kind, entity_id)
                if kind == "activity":
                    if not self._trusted_activity(value):
                        raise DomainError("not_found", "Activity unavailable for coaching; see labelled audit")
                    value = self._activity(value)
            elif operation == "list":
                require(kind in KINDS | {"proposal", "activity"}, "Unsupported query kind")
                rows = tx.list(kind, principal.athlete_id, limit=limit, offset=offset)
                scanned = len(rows)
                if kind == "activity":
                    rows = [self._activity(row) for row in rows if self._trusted_activity(row)]
                value = {"items": rows[:limit], "total_candidates": tx.count(kind, principal.athlete_id), "truncated": tx.count(kind, principal.athlete_id) > offset + scanned, "next_cursor": {"offset": offset + scanned, "watermark": self._vector(tx, principal)} if tx.count(kind, principal.athlete_id) > offset + scanned else None}
            elif operation == "audit_activities":
                if principal.role != "human":
                    raise DomainError("forbidden", "Human audit permission required")
                rows = tx.list("activity", principal.athlete_id, limit=limit, offset=offset)
                value = {"items": [dict(self._activity(row), coaching_eligible=self._trusted_activity(row)) for row in rows[:limit]], "total": tx.count("activity", principal.athlete_id), "truncated": tx.count("activity", principal.athlete_id) > offset + len(rows), "next_cursor": {"offset": offset + len(rows), "watermark": self._vector(tx, principal)} if tx.count("activity", principal.athlete_id) > offset + len(rows) else None, "label": "Source audit; excluded records are not coaching evidence"}
            else:
                raise DomainError("invalid_input", "Unsupported query")
            return self._bounded({"ok": True, "status": "read", "value": value, "revisions": self._result_vector(tx, principal, value), "as_of": self.clock(), "coverage": {"limit_per_kind": limit, "counts": {name: tx.count(name, principal.athlete_id) for name in sorted(MATERIAL_KINDS)}}, "warnings": self._schedule_warnings(tx, principal)})
