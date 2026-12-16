"""One transactional command/query facade for isolated M2 host contract adapters."""
from datetime import datetime, timezone, date, timedelta
import json
from source_policy import approved_activity_source
from .projections import enqueue_canonical_export
from .ingestion_contracts import SUMMARY_FIELDS
from .domain import API_VERSION, KINDS, DomainError, Principal, fields, require, text, validate, vector


MATERIAL_KINDS = (KINDS - {"chart"}) | {"activity", "detail", "course", "strategy"}
ACTIVITY_FIELDS = SUMMARY_FIELDS | {"legacy_id", "duration_seconds"}


class CoachService:
    def __init__(self, database, lease, *, clock=None, ingestion_repository=None):
        self.database, self.lease = database, lease
        self.ingestion_repository = ingestion_repository
        self.clock = clock or (lambda: datetime.now(timezone.utc).isoformat())

    def _bounded(self, result):
        result.setdefault("readiness", {"stage": "m2_foundation", "ai_ready": False, "cutover_ready": False, "requires_reconciliation": True, "reason": "M2 supports a domain subset; resolve migration blockers and later acceptance gates before activation"})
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
        refs = {"event_id": "event", "course_id": "course", "plan_id": "plan", "session_id": "session", "activity_id": "activity", "goal_id": "goal"}
        for name, target in refs.items():
            if data.get(name):
                self._owned(tx, principal, target, data[name])
        for name, target in (("goal_ids", "goal"), ("activity_ids", "activity"), ("report_ids", "report")):
            for entity_id in data.get(name, []):
                self._owned(tx, principal, target, entity_id)
        if kind == "strategy":
            from .race_contracts import normalize_strategy, race_distance_evidence
            version = self._race_repo().get_course_version(tx, principal.athlete_id, data["course_version_id"], include_route=False)
            require(version["event_id"] == data["event_id"], "Strategy/course event differs")
            selected = self._race_repo().selected_course(tx, principal.athlete_id, data["event_id"])
            require(selected is not None and selected["version_id"] == data["course_version_id"], "Strategy must reference selected course version")
            plan = self._owned(tx, principal, "plan", data["plan_id"])
            require(plan["payload"].get("active", True), "Race strategy requires the active plan")
            require(any(self._owned(tx, principal, "goal", gid)["payload"].get("event_id") == data["event_id"] for gid in plan["payload"]["goal_ids"]), "Race strategy must share an event-backed goal in the plan")
            normalize_strategy(data, summary=version["summary"], timed_evidence=race_distance_evidence(self._owned(tx, principal, "event", data["event_id"])["payload"], version["summary"])["full_race_timing_available"])
        if kind == "session" and data.get("purpose"):
            require(data.get("event_id") and data.get("goal_id"), "Race preparation requires explicit event and goal association")
            goal = self._owned(tx, principal, "goal", data["goal_id"])
            plan = self._owned(tx, principal, "plan", data["plan_id"])
            require(goal["payload"].get("event_id") == data["event_id"] and data["goal_id"] in plan["payload"]["goal_ids"], "Race preparation must share the plan event-backed goal")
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
        if kind == "plan" and existing:
            from training_phases import replace_future_phases
            if "phases" not in data:
                if "phases" in existing["payload"]:
                    data["phases"] = existing["payload"]["phases"]
            else:
                boundary = self._today(tx, principal)
                supplied = data["phases"]
                past = [dict(row, end_date=min(row["end_date"], (date.fromisoformat(boundary) - timedelta(days=1)).isoformat())) for row in supplied if row["start_date"] < boundary]
                merged = replace_future_phases(existing["payload"].get("phases", []), [row for row in supplied if row["start_date"] >= boundary], boundary)
                require(not past or past == [row for row in merged if row["start_date"] < boundary], "Historical phase meaning cannot change")
                data["phases"] = merged
        if kind in {"profile", "availability"}:
            require(not any(row["id"] != entity_id for row in tx.list(kind, principal.athlete_id)), "Only one profile and availability per athlete")
        if kind in {"report", "outcome"}:
            require(existing is None, "Reports/outcomes are append-only; create a correction")
            if data.get("supersedes_id"):
                old = self._owned(tx, principal, kind, data["supersedes_id"])
                require(f"{kind}:{old['id']}" in expected, "Correction requires previous revision")
        self._reference_validation(tx, principal, kind, data)
        if kind == "report":
            self._training_repo().append_report(tx, principal.athlete_id, entity_id, data, expected_report_id=data.get("supersedes_id"), actor=principal.actor_id, recorded_at=self.clock())
            return tx.get("report", entity_id)
        if kind == "outcome":
            from .training_outcomes import TrainingOutcomes
            session_key = f"session:{data['session_id']}"
            require(session_key in expected, "Legacy outcome command requires current session revision")
            TrainingOutcomes(self, self._training_repo()).confirm(tx, principal, {"id": entity_id, "reported": True, "session_id": data["session_id"], "session_revision": expected[session_key], "expected_outcome_id": data.get("supersedes_id"), "completion": data["completion"], "links": [{"activity_id": activity_id, "role": "whole", "exclusive": True} for activity_id in data["activity_ids"]], "report_ids": data["report_ids"], "experienced_date": None, "comment": "Explicit legacy-compatible confirmation; experience date was not supplied"}, expected)
            return tx.get("outcome", entity_id)
        return tx.put(kind, entity_id, principal.athlete_id, data, expected[key])

    def mcp_approval_policy(self, tx, principal):
        from .host_config import HostConfiguration
        require(principal.installation_id == self.database.installation_id, "Wrong installation")
        settings = tx.get("host_configuration", HostConfiguration(self.database)._id(principal.athlete_id))
        return {"enabled": bool(settings and settings["payload"].get("mcp_auto_apply") is True),
            "configuration_revision": settings["revision"] if settings else 0,
            "scope": "new_mcp_future_unperformed_plan_session_proposals", "existing_pending": "human_apply"}

    def _mcp_auto_apply_eligible(self, tx, principal, changes):
        # Generic manual proposals can contain athlete facts and historical
        # corrections. Human opt-in only delegates future unperformed training.
        if any(item["kind"] not in {"plan", "session"} for item in changes):
            return False
        if self._training_repo().has_reconciliation_issues(tx, principal.athlete_id):
            return False
        today = self._today(tx, principal)
        for item in changes:
            if item["kind"] == "plan":
                if tx.get("plan", item["id"]) is None and any(phase["start_date"] <= today for phase in item["data"].get("phases", [])):
                    return False
                continue
            existing = tx.get("session", item["id"])
            if item["data"]["date"] <= today:
                return False
            if existing and (existing["payload"]["date"] <= today or existing["payload"]["plan_id"] != item["data"]["plan_id"]):
                return False
            outcome = self._training_repo().effective(tx, principal.athlete_id, item["id"]) if existing else None
            if outcome and outcome["completion"] != "unconfirmed":
                return False
        return True

    def _today(self, tx, principal):
        from zoneinfo import ZoneInfo
        profiles = tx.list("profile", principal.athlete_id, limit=1)
        zone = profiles[0]["payload"]["timezone"] if profiles else "UTC"
        return datetime.fromisoformat(self.clock()).astimezone(ZoneInfo(zone)).date().isoformat()

    def _capacity(self, settings, when, sport=None):
        from .profile_contracts import availability_capacity
        return availability_capacity(settings, when, sport)

    def _validate_schedule(self, tx, principal, changed_ids):
        sessions = [self._owned(tx, principal, "session", entity_id) for entity_id in changed_ids]
        sessions = [row for row in sessions if self._owned(tx, principal, "plan", row["payload"]["plan_id"])["payload"].get("active", True)]
        today = self._today(tx, principal)
        dates = {row["payload"]["date"] for row in sessions if row["id"] in changed_ids and row["payload"]["date"] >= today and row["payload"]["sport"] != "rest"}
        availability = tx.list("availability", principal.athlete_id, limit=1)
        settings = availability[0]["payload"] if availability else {}
        profiles = tx.list("profile", principal.athlete_id, limit=1)
        if dates and profiles and availability:
            require(profiles[0]["payload"]["timezone"] == settings["timezone"], "Availability timezone must match athlete timezone before scheduling")
        for row in sessions:
            data = row["payload"]
            if data["date"] < today or data["sport"] == "rest":
                continue
            sport = data["sport"]
            days = profiles[0]["payload"].get("sport_settings", {}).get(sport, {}).get("available_days") if profiles else None
            require(days is None or date.fromisoformat(data["date"]).weekday() in days, "Session falls outside explicit sport availability")
            cap = self._capacity(settings, data["date"], sport)
            from .profile_contracts import availability_session_capacity
            continuous = availability_session_capacity(settings, data["date"], sport)
            require(continuous is None or data.get("duration_minutes") is None or data["duration_minutes"] <= continuous, "Session cannot span separate availability windows")
            if cap is not None:
                require(cap > 0 and (data.get("duration_minutes") is None or data["duration_minutes"] <= cap), "Session exceeds sport/window availability")
                sport_total = tx.connection.execute("SELECT COALESCE(SUM(json_extract(r.payload,'$.duration_minutes')),0) FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.date')=? AND json_extract(r.payload,'$.sport')=? AND EXISTS(SELECT 1 FROM entities pe JOIN revisions pr USING(kind,id,revision) WHERE pe.kind='plan' AND pe.athlete_id=e.athlete_id AND pe.id=json_extract(r.payload,'$.plan_id') AND COALESCE(json_extract(pr.payload,'$.active'),1)=1)", (principal.athlete_id, data["date"], sport)).fetchone()[0]
                require(sport_total <= cap, "Combined sport sessions exceed sport/window availability")
        for when in dates:
            available = self._capacity(settings, when)
            if available is None:
                continue
            require(available > 0, "Session falls on explicitly unavailable day")
            total = tx.connection.execute("SELECT COALESCE(SUM(json_extract(r.payload, '$.duration_minutes')),0) FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload, '$.date')=? AND json_extract(r.payload, '$.sport') != 'rest' AND EXISTS(SELECT 1 FROM entities pe JOIN revisions pr USING(kind,id,revision) WHERE pe.kind='plan' AND pe.athlete_id=e.athlete_id AND pe.id=json_extract(r.payload,'$.plan_id') AND COALESCE(json_extract(pr.payload,'$.active'),1)=1)", (principal.athlete_id, when)).fetchone()[0]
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
            if operation == "request_review":
                return self._request_review(envelope, principal)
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
        if (operation == "upsert" and payload.get("kind") == "strategy") or (operation in {"submit_proposal", "preview_import"} and any(isinstance(item, dict) and item.get("kind") == "strategy" for item in payload.get("changes", []))):
            raise DomainError("forbidden", "Strategies require a captured coaching review through the shared ledger")
        if operation not in {"upsert", "submit_proposal", "apply_proposal", "reject_proposal", "preview_import", "commit_import", "request_review", "confirm_outcome", "move_session", "swap_sessions", "save_chart", "import_course", "request_elevation"}:
            raise DomainError("invalid_input", "Unsupported operation in M2")
        if principal.role == "mcp" and operation not in {"submit_proposal", "upsert", "confirm_outcome", "move_session", "swap_sessions", "save_chart"}:
            raise DomainError("forbidden", "MCP requires human application")
        if principal.role == "mcp" and operation == "upsert" and payload.get("kind") not in {"report", "outcome", "chart"}:
            raise DomainError("forbidden", "MCP cannot edit canonical training settings")
        if principal.role == "scheduler" and operation not in {"submit_proposal", "apply_proposal", "request_review"}:
            raise DomainError("forbidden", "Scheduler cannot edit athlete reports/settings")
        if operation == "apply_proposal" and principal.role == "scheduler" and not principal.autonomous_apply:
            raise DomainError("forbidden", "Autonomous policy is disabled")

    def _dispatch(self, tx, principal, operation, payload, expected):
        if operation in {"import_course", "request_elevation"}:
            from .race_service import RaceService
            return RaceService(self).dispatch(tx, principal, operation, payload, expected), "updated"
        if operation in {"confirm_outcome", "move_session", "swap_sessions"}:
            from .training_outcomes import TrainingOutcomes
            handler = TrainingOutcomes(self, self._training_repo())
            value = {"confirm_outcome": handler.confirm, "move_session": handler.move, "swap_sessions": handler.swap}[operation](tx, principal, payload, expected)
            return value, "updated"
        if operation == "save_chart":
            fields(payload, {"id", "title", "spec"}, {"id", "title", "spec"})
            value = self._put(tx, principal, {"kind": "chart", "id": payload["id"], "data": {"title": payload["title"], "spec": payload["spec"]}}, expected)
            return value, "chart_saved"
        if operation == "upsert":
            value = self._put(tx, principal, payload, expected)
            self._validate_schedule(tx, principal, {payload["id"]} if payload["kind"] == "session" else set())
            return value, "updated"
        if operation in {"submit_proposal", "preview_import"}:
            fields(payload, {"id", "summary", "changes"}, {"id", "summary", "changes"})
            text(payload["id"], "proposal ID", 128)
            text(payload["summary"], "summary", 6000)
            require(isinstance(payload["changes"], list) and 1 <= len(payload["changes"]) <= 100, "Invalid changes")
            keys = []
            for item in payload["changes"]:
                fields(item, {"kind", "id", "data"}, {"kind", "id", "data"})
                text(item["id"], "entity ID", 128)
                validate(item["kind"], item["data"])
                if operation == "submit_proposal":
                    require(item["kind"] not in {"report", "outcome"}, "Athlete facts use explicit report/confirmation commands, not coaching proposals")
                if principal.role == "scheduler" and item["kind"] not in {"plan", "session", "strategy"}:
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
            # Only this newly submitted, validated MCP training candidate can use
            # human opt-in. Replays return their original receipt; old pending
            # proposals and explicit Apply remain outside this path.
            policy = self.mcp_approval_policy(tx, principal)
            auto_apply = (principal.role == "mcp" and getattr(self, "mcp_auto_apply_capable", False) is True and policy["enabled"]
                and self._mcp_auto_apply_eligible(tx, principal, payload["changes"]))
            if auto_apply:
                candidate["origin"] = "mcp_auto_apply"
                candidate["approval"] = {"policy": "mcp_auto_apply", "configuration_revision": policy["configuration_revision"],
                    "actor_id": principal.actor_id, "approved_at": self.clock()}
            proposal = tx.put("proposal", payload["id"], principal.athlete_id, candidate, 0)
            if auto_apply:
                value, status = self._dispatch(tx, principal, "apply_proposal", {"proposal_id": proposal["id"]},
                    dict(expected, **{"proposal:" + proposal["id"]: proposal["revision"]}))
                value["application"] = "mcp_auto_approved"
                return value, status
            return proposal, "awaiting_review"
        fields(payload, {"proposal_id"}, {"proposal_id"})
        proposal = self._owned(tx, principal, "proposal", payload["proposal_id"])
        require(f"proposal:{proposal['id']}" in expected, "Proposal revision required")
        data = proposal["payload"]
        if data.get("provider_review") and operation in {"apply_proposal", "commit_import"}:
            snapshot = self._coaching_repo().get_snapshot(tx, principal.athlete_id, data["provider_review"]["snapshot_id"])
            self._provider_guard(tx, principal, data["changes"], snapshot)
        require(data["state"] == "pending", "Proposal is no longer pending")
        if operation == "reject_proposal":
            require(principal.role == "human", "Human rejection required")
            updated = dict(data, state="rejected")
            updated = tx.put("proposal", proposal["id"], principal.athlete_id, updated, proposal["revision"])
            self._record_provider_application(tx, principal, updated, "rejected")
            return updated, "rejected"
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
        # Strategy authority follows the complete committed preparation state.
        # Exclude only its own collection to avoid self-invalidation.
        for index, changed in enumerate(changes):
            if changed["kind"] == "strategy":
                dependencies = {key: revision for key, revision in self._vector(tx, principal).items() if key != "collection:strategy"}
                changes[index] = tx.put("strategy", changed["id"], principal.athlete_id, dict(changed["payload"], evidence_dependencies=dependencies), changed["revision"])
        updated = tx.put("proposal", proposal["id"], principal.athlete_id, dict(data, state="applied"), proposal["revision"])
        self._record_provider_application(tx, principal, updated, "applied")
        return {"proposal": updated, "changes": changes}, "applied"

    def _activity(self, row):
        return dict(row, payload={key: value for key, value in row["payload"].items() if key in ACTIVITY_FIELDS})

    def _trusted_activity(self, row):
        data = row["payload"]
        return data.get("account_scope") not in {None, "", "legacy-unbound"} and approved_activity_source(data.get("source")) and all(data.get(name) is None or approved_activity_source(data[name]) for name in ("metrics_source", "stream_source"))

    def query(self, operation, principal, *, kind=None, entity_id=None, limit=100, cursor=None, identity=None, components=None, job_id=None, account_scope=None, session_id=None, plan_id=None, spec=None, from_date=None, through_date=None, chart_id=None, history_cursor=None, report_id=None, event_id=None, course_version_id=None, include_geometry=False):
        require(isinstance(principal, Principal), "Trusted principal required")
        if principal.installation_id != self.database.installation_id:
            raise DomainError("forbidden", "Wrong installation")
        if operation in {"race_workspace", "course_profile", "elevation_job"}:
            from .race_queries import RaceQueries
            return RaceQueries(self).run(operation, principal, event_id=event_id or entity_id, course_version_id=course_version_id or entity_id, job_id=job_id or entity_id, limit=limit, cursor=cursor, include_geometry=include_geometry)
        require(event_id is None and course_version_id is None and include_geometry is False, "Race parameters require an explicit race query")
        if operation in {"session_review", "list_session_reviews", "training_comparison", "evaluate_chart", "list_charts", "training_reconciliation", "report_history"}:
            from .training_queries import TrainingQueries
            return TrainingQueries(self, self._training_repo()).run(operation, principal, session_id=session_id or entity_id, plan_id=plan_id, spec=spec, from_date=from_date, through_date=through_date, chart_id=chart_id, history_cursor=history_cursor, report_id=report_id, limit=limit, cursor=cursor)
        require(all(value is None for value in (session_id, plan_id, spec, from_date, through_date, chart_id, history_cursor, report_id)), "Training parameters require an explicit training query")
        if operation in {"coaching_readiness", "coaching_health", "coaching_job", "coaching_snapshot"}:
            require(kind is None and cursor is None and identity is None and components is None and account_scope is None, "Unexpected coaching query parameters")
            return self._coaching_query(operation, principal, job_id=job_id or entity_id)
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
                value["mcp_approval_policy"] = self.mcp_approval_policy(tx, principal)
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


    def configure_coaching(self, *, repository=None, provider_identity, token_counter, estimator_version, run_id, run_timeout_seconds=300, encoded_budget_counter=None, capture_mode=None):
        """Trusted host dependency injection; never callable through a command payload."""
        from .evidence import EvidenceCompiler
        from .storage.coaching_repository import CoachingRepository
        text(run_id, "trusted run ID", 128)
        require(type(run_timeout_seconds) is int and 0 < run_timeout_seconds <= 3600, "Invalid trusted review deadline")
        require(capture_mode in {None, "advanced", "low_token"}, "Invalid trusted capture mode")
        self.coaching_repository = repository or CoachingRepository(self.database)
        self.coaching_configuration = {"provider_identity": provider_identity, "run_id": run_id, "run_timeout_seconds": run_timeout_seconds, "capture_mode": capture_mode}
        self.evidence_compiler = EvidenceCompiler(self, token_counter=token_counter, estimator_version=estimator_version, encoded_budget_counter=encoded_budget_counter)
        return self

    def _coaching_repo(self):
        from .storage.coaching_repository import CoachingRepository
        return getattr(self, "coaching_repository", None) or CoachingRepository(self.database)

    def _coaching_now(self):
        return datetime.fromisoformat(self.clock()).timestamp()

    def _workspace_readiness(self, tx, principal):
        from .profile_contracts import workspace_readiness
        result = workspace_readiness(tx, principal.athlete_id, provider_configured=bool(getattr(self, "coaching_configuration", None)))
        try:
            self._coaching_repo().budget_status(tx, now=self._coaching_now())
        except Exception as exc:
            if getattr(exc, "code", None) == "not_ready":
                result["ai_ready"] = False
                result["blockers"].append("coaching_policy_required")
            else:
                raise
        issue_page = self._training_repo().reconciliation_issue_page(tx, principal.athlete_id, limit=20)
        if issue_page["total"]:
            result["ai_ready"] = False
            result["requires_reconciliation"] = True
            result["blockers"].append("training_history_reconciliation_required")
            result["training_reconciliation_issues"] = issue_page
        return result

    def _request_review(self, envelope, principal):
        from .storage import digest
        import json
        payload = envelope["payload"]
        fields(payload, {"question", "operation", "event_id"}, {"question"})
        require(payload.get("operation", "coaching_review") in {"coaching_review", "race_review"}, "Unsupported coaching operation")
        require((payload.get("operation") == "race_review") == (payload.get("event_id") is not None), "Race review requires explicit event selection")
        scope = f"{principal.installation_id}:{principal.athlete_id}:{principal.actor_id}:request_review"
        with self.database.read() as tx:
            receipt = tx.connection.execute("SELECT payload_hash,result FROM command_receipts WHERE scope=? AND request_id=?", (scope, envelope["request_id"])).fetchone()
            if receipt:
                if receipt["payload_hash"] != digest(envelope):
                    raise DomainError("idempotency_conflict", "Request key content differs")
                return json.loads(receipt["result"])
        config = getattr(self, "coaching_configuration", None)
        if config is None:
            raise DomainError("not_ready", "Trusted coaching configuration is required")
        snapshot = self.evidence_compiler.compile(principal, payload["question"], provider_identity=config["provider_identity"], event_id=payload.get("event_id"), mode=config.get("capture_mode"))
        repository = self._coaching_repo()
        with self.database.transaction(self.lease) as tx:
            def action():
                self._check(tx, principal, envelope["expected_revisions"])
                self._check(tx, principal, snapshot["dependencies"])
                readiness = self._workspace_readiness(tx, principal)
                if not readiness["ai_ready"]:
                    raise DomainError("not_ready", "Coaching setup is incomplete", readiness)
                repository.save_snapshot(tx, snapshot)
                job = repository.admit(tx, athlete_id=principal.athlete_id, operation="coaching_review", question=snapshot["question"], snapshot_id=snapshot["snapshot_id"], origin="scheduled" if principal.role == "scheduler" else "interactive", deadline=self._coaching_now() + config["run_timeout_seconds"], run_id=config["run_id"], trigger="scheduled" if principal.role == "scheduler" else "manual", restart_expired=principal.role == "human", actor=principal.actor_id, request_id=envelope["request_id"], now=self._coaching_now())
                return self._bounded({"ok": True, "request_id": envelope["request_id"], "status": "accepted", "value": job, "revisions": self._vector(tx, principal), "as_of": self.clock(), "warnings": [], "readiness": readiness})
            return tx.command(scope, envelope["request_id"], envelope, action)

    def _provider_guard(self, tx, principal, changes, snapshot):
        from .evidence import require_current_training_policy
        require_current_training_policy(snapshot)
        self._check(tx, principal, snapshot["dependencies"])
        if self._training_repo().has_reconciliation_issues(tx, principal.athlete_id):
            raise DomainError("not_ready", "Training outcome/report history requires explicit reconciliation before provider Apply")
        today = self._today(tx, principal)
        for item in changes:
            require(item["kind"] in {"plan", "session", "strategy"}, "Provider changes may only affect plan/session intent")
            existing = tx.get(item["kind"], item["id"])
            if existing:
                self._owned(tx, principal, item["kind"], item["id"])
                require(f"{item['kind']}:{item['id']}" in snapshot["dependencies"], "Provider cannot edit uncaptured existing intent")
            if item["kind"] == "strategy":
                from .race_contracts import normalize_strategy, running_timing_available, race_distance_evidence
                race = snapshot["mandatory"].get("race") or next((race for race in snapshot["mandatory"].get("races", []) if race["event"]["id"] == item["data"]["event_id"]), None)
                require(race and race["course"] and race["event"]["id"] == item["data"]["event_id"], "Strategy requires captured selected event/course")
                require(race["perspective"] == "preparation_execution", "Past races allow retrospective and recovery only")
                require(race["course"]["version_id"] == item["data"]["course_version_id"], "Strategy course differs from captured version")
                summary = race["course"]["summary"]
                timing = race_distance_evidence(race["event"]["payload"], summary)["full_race_timing_available"] and running_timing_available(snapshot) and not summary.get("discontinuities", 0) and summary.get("missing_elevation_points", 0) == 0
                item["data"] = normalize_strategy(item["data"], summary=summary, timed_evidence=timing, mode=snapshot["mode"])
            if item["kind"] == "plan":
                race = snapshot["mandatory"].get("race")
                captured_plans = [row["id"] for row in snapshot["mandatory"].get("plans", [])]
                require(not (race or snapshot["mandatory"].get("races")) or not captured_plans or item["id"] in captured_plans, "Race phases must use the captured active plan")
                existing_goals = set(existing["payload"]["goal_ids"]) if existing else set()
                require(existing_goals <= set(item["data"]["goal_ids"]), "Race coaching cannot silently remove competing goals")
            if item["kind"] == "session":
                data = item["data"]
                race = snapshot["mandatory"].get("race") or next((race for race in snapshot["mandatory"].get("races", []) if race["event"]["id"] == data.get("event_id")), None)
                if race:
                    captured_plans = [row["id"] for row in snapshot["mandatory"].get("plans", [])]
                    require(not captured_plans or data["plan_id"] in captured_plans, "Race preparation must use the captured active plan")
                    if race["perspective"] == "retrospective_recovery" and data.get("event_id") == race["event"]["id"]:
                        require(data.get("purpose") == "recovery", "Past races allow future recovery only")
                from session_instructions import validate_quality_session
                validate_quality_session({"sport": data["sport"], "workout_type": str(data.get("workout_type") or data["instructions"]), "amount": str(data.get("amount") or ""), "target": str(data.get("target") or data["instructions"]), "workout": data.get("workout")})
                workout = data.get("workout")
                if workout and workout["sport"] == "swimming":
                    profiles = tx.list("profile", principal.athlete_id, limit=1)
                    swimming = profiles[0]["payload"].get("sport_settings", {}).get("swimming", {}) if profiles else {}
                    pool = swimming.get("pool_length_m", {})
                    require(pool.get("status") == "known", "Unknown pool must remain plan-only; no invented FIT pool configuration")
                    require(abs(pool["value"] - workout["poolLengthMetres"]) < 1e-9 and swimming.get("pool_length_unit") == workout["poolLengthUnit"], "Structured swim pool must match configured pool")
                require(item["data"]["date"] >= today, "Provider cannot add or rewrite past intent")
                if existing:
                    require(existing["payload"]["date"] >= today and existing["payload"]["plan_id"] == item["data"]["plan_id"], "Provider cannot move historical intent or change plan membership")
                    confirmed = self._training_repo().effective(tx, principal.athlete_id, item["id"])
                    require(confirmed is None or confirmed["completion"] == "unconfirmed", "Confirmed intent requires the explicit correction workflow")

    def receive_review(self, principal, attempt_id, review_payload, *, validator_version=None):
        from .coaching_contracts import ModePolicy, normalize_review, VALIDATOR_VERSION
        from .storage import digest
        require(principal.role in {"human", "scheduler"} and principal.installation_id == self.database.installation_id, "Trusted coaching worker principal required")
        require(validator_version in {None, VALIDATOR_VERSION}, "Validator version must be server configured")
        validator_version = VALIDATOR_VERSION
        repository = self._coaching_repo()
        with self.database.transaction(self.lease) as tx:
            attempt = repository.get_attempt(tx, principal.athlete_id, attempt_id, private=True)
            job = repository.get_job(tx, principal.athlete_id, attempt["job_id"])
            snapshot = repository.get_snapshot(tx, principal.athlete_id, job["snapshot_id"])
            require(attempt["phase"] in {"response_received", "validated", "applied"}, "Only a saved provider response may be validated")
            policy = ModePolicy(**{key: snapshot["budget"][key] for key in ModePolicy.__dataclass_fields__})
            tx.connection.execute("SAVEPOINT coaching_candidate")
            try:
                review = normalize_review(review_payload, policy=policy, snapshot=snapshot)
                self._provider_guard(tx, principal, review["changes"], snapshot)
                for item in review["changes"]:
                    if item["kind"] == "strategy":
                        item["data"].update(source_snapshot_id=snapshot["snapshot_id"], source_attempt_id=attempt_id, evidence_dependencies={key: revision for key, revision in snapshot["dependencies"].items() if (key.split(":", 1)[1] if key.startswith("collection:") else key.split(":", 1)[0]) not in {"strategy", "session", "plan"}})
                proposal = None
                if review["changes"]:
                    proposal_id = "review-proposal-" + digest([attempt_id, validator_version])[:32]
                    proposal = tx.get("proposal", proposal_id)
                    if proposal is None:
                        dependencies = dict(snapshot["dependencies"])
                        for item in review["changes"]:
                            dependencies.setdefault(f"{item['kind']}:{item['id']}", 0)
                        proposal, _ = self._dispatch(tx, principal, "submit_proposal", {"id": proposal_id, "summary": review["summary"], "changes": review["changes"]}, dependencies)
                        proposal = tx.put("proposal", proposal_id, principal.athlete_id, dict(proposal["payload"], origin=job["origin"], provider_review={"attempt_id": attempt_id, "snapshot_id": snapshot["snapshot_id"], "validator_version": validator_version}), proposal["revision"])
                result = repository.finish_validation(tx, attempt_id, validator_version=validator_version, outcome="valid", review=review, proposal_id=proposal["id"] if proposal else None, athlete_id=principal.athlete_id, now=self._coaching_now())
                from .activity_coaching import save_activity_reviews
                save_activity_reviews(tx, principal, snapshot, review, result['review_id'], self.clock())
                if proposal and job["origin"] == "scheduled" and principal.role == "scheduler" and principal.autonomous_apply and proposal["payload"]["state"] == "pending":
                    expected = dict(snapshot["dependencies"], **{f"proposal:{proposal['id']}": proposal["revision"]})
                    applied, _ = self._dispatch(tx, principal, "apply_proposal", {"proposal_id": proposal["id"]}, expected)
                    enqueue_canonical_export(tx, principal.athlete_id)
                    result = dict(result, applied=applied)
                tx.connection.execute("RELEASE coaching_candidate")
                return {"status": "validated", "attempt_id": attempt_id, "validation": result, "proposal_id": proposal["id"] if proposal else None}
            except (DomainError, ValueError, TypeError, KeyError, OverflowError) as exc:
                tx.connection.execute("ROLLBACK TO coaching_candidate")
                tx.connection.execute("RELEASE coaching_candidate")
                code = getattr(exc, "code", "invalid_input")
                outcome = "stale" if code == "stale_revision" else "invalid"
                result = repository.finish_validation(tx, attempt_id, validator_version=validator_version, outcome=outcome, error_code=code, athlete_id=principal.athlete_id, now=self._coaching_now())
                return {"status": outcome, "attempt_id": attempt_id, "validation": result, "error_code": code}

    def _coaching_query(self, operation, principal, *, job_id=None):
        repository = self._coaching_repo()
        with self.database.read() as tx:
            readiness = self._workspace_readiness(tx, principal)
            if operation == "coaching_readiness":
                value = readiness
            elif operation == "coaching_job":
                text(job_id, "job ID", 128)
                value = repository.get_job(tx, principal.athlete_id, job_id)
            elif operation == "coaching_snapshot":
                text(job_id, "job ID", 128)
                job = repository.get_job(tx, principal.athlete_id, job_id)
                value = repository.get_snapshot(tx, principal.athlete_id, job["snapshot_id"])
            elif operation == "coaching_health":
                latest = repository.latest_review(tx, principal.athlete_id)
                eligible, policy_current = None, None
                if latest:
                    attempt = repository.get_attempt(tx, principal.athlete_id, latest["attempt_id"])
                    job = repository.get_job(tx, principal.athlete_id, attempt["job_id"])
                    snapshot = repository.get_snapshot(tx, principal.athlete_id, job["snapshot_id"])
                    from .evidence import compiler_policy_eligible
                    policy_current = compiler_policy_eligible(snapshot)
                    try:
                        applied = tx.connection.execute("SELECT revisions FROM coaching_applications WHERE attempt_id=? AND athlete_id=? AND outcome='applied' ORDER BY rowid DESC LIMIT 1", (attempt["attempt_id"], principal.athlete_id)).fetchone()
                        self._check(tx, principal, json.loads(applied["revisions"]) if applied else snapshot["dependencies"])
                        eligible = policy_current and snapshot["local_date"] == self._today(tx, principal)
                    except DomainError:
                        eligible = False
                try:
                    budget = dict(repository.budget_status(tx, now=self._coaching_now()), configured=True)
                except Exception as exc:
                    if getattr(exc, "code", None) != "not_ready":
                        raise
                    budget = {"configured": False, "daily_limit": None, "run_limit": None, "used": None, "reason": "coaching_policy_required"}
                value = {"last_successful_review": latest, "current_dependencies_match": eligible, "current_compiler_policy": policy_current, "eligibility_reason": "stale_compiler_policy" if policy_current is False else "current" if eligible else "stale_material_or_date" if latest else "no_review", "budget": budget, "readiness": readiness}
                recent_job = tx.connection.execute("SELECT * FROM coaching_jobs WHERE installation_id=? AND athlete_id=? ORDER BY rowid DESC LIMIT 1", (principal.installation_id, principal.athlete_id)).fetchone()
                value['latest_job'] = dict(recent_job) if recent_job else None
                from .activity_coaching import activity_evidence
                total, reviewed = 0, 0
                for row in tx.list('activity', principal.athlete_id, limit=10000):
                    if not self._trusted_activity(row):
                        continue
                    total += 1
                    saved = tx.get('activity_coaching_review', row['id'])
                    if saved and all(saved['payload'].get(key) == item for key, item in activity_evidence(tx, row).items()):
                        reviewed += 1
                value['activity_review_coverage'] = {'eligible_recordings': total, 'reviewed_recordings': reviewed, 'pending_recordings': total - reviewed}
                if recent_job:
                    captured = repository.get_snapshot(tx, principal.athlete_id, recent_job['snapshot_id'])
                    value['last_batch_coverage'] = captured['mandatory'].get('activity_review_coverage')
                    state = recent_job['state']
                    value['action_required'] = state in {'provider_result_unknown', 'invalid_response', 'blocked_input', 'stale_context', 'failed', 'expired'} or recent_job['error_code'] == 'budget_exhausted'
                    value['recovery'] = ('Provider submission outcome is unknown. The saved submission is held; automatic replay is disabled. Inspect the job before an explicit retry decision. New unrelated recordings can still receive a daily review.' if state == 'provider_result_unknown' else 'Inspect the saved job and budget, resolve the reported issue, then explicitly request a new review. Previous validated commentary is retained.' if value['action_required'] else None)
            else:
                raise DomainError("invalid_input", "Unsupported coaching query")
            return self._bounded({"ok": True, "status": "read", "value": value, "revisions": self._vector(tx, principal), "as_of": self.clock(), "warnings": [], "readiness": readiness})


    def _record_provider_application(self, tx, principal, proposal, outcome):
        metadata = proposal["payload"].get("provider_review")
        if metadata:
            self._coaching_repo().finish_application(tx, metadata["attempt_id"], proposal_id=proposal["id"], outcome=outcome, applied_revisions=self._vector(tx, principal), athlete_id=principal.athlete_id, now=self._coaching_now())


    def _training_repo(self):
        from .storage.training_repository import TrainingRepository
        return TrainingRepository(self.database)


    def _race_repo(self):
        from .storage.race_repository import RaceRepository
        return getattr(self, "race_repository", None) or RaceRepository(self.database)

    def upload_course(self, principal, data):
        """Authenticated bounded binary host seam; commands receive a manifest hash only."""
        require(isinstance(principal, Principal) and principal.installation_id == self.database.installation_id and principal.role == "human", "Authenticated human upload required")
        from .race_service import RaceService
        return RaceService(self).upload(principal, data)

    def export_course(self, principal, course_version_id, *, format="gpx", strategy_id=None):
        require(isinstance(principal, Principal) and principal.installation_id == self.database.installation_id and principal.role == "human", "Authenticated export required")
        from .race_service import RaceService
        return RaceService(self).export(principal, course_version_id, format=format, strategy_id=strategy_id)


    def download_course_artifact(self, principal, artifact_id):
        """Private host download seam; resolve only tenant manifest IDs, never paths."""
        require(isinstance(principal, Principal) and principal.installation_id == self.database.installation_id and principal.role == "human", "Authenticated human download required")
        text(artifact_id, "artifact ID", 128)
        repository = self._race_repo()
        with self.database.read() as tx:
            manifest = tx.connection.execute("SELECT * FROM race_artifacts WHERE athlete_id=? AND sha256=?", (principal.athlete_id, artifact_id)).fetchone()
            if manifest is None:
                raise DomainError("not_found", "Private artifact not found")
            return {"data": repository.artifacts.read(principal.athlete_id, artifact_id), "media_type": manifest["media_type"], "size_bytes": manifest["size_bytes"]}
