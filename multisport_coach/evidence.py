"""Deterministic bounded compilation of one canonical saved-data read snapshot."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from .domain import DomainError, require, text
from .profile_contracts import workspace_readiness
from .coaching_contracts import (ModePolicy, canonical, seal_snapshot, validate_snapshot, COMPILER_VERSION, PROMPT_VERSION, REVIEW_SCHEMA_VERSION, VALIDATOR_VERSION, POLICY_VERSION, SYSTEM_INSTRUCTION, REVIEW_JSON_SCHEMA)


class EvidenceCompiler:
    def __init__(self, service, *, token_counter, estimator_version):
        self.service = service
        require(callable(token_counter), "Trusted token estimator is required")
        text(estimator_version, "estimator version", 128)
        self.token_counter, self.estimator_version = token_counter, estimator_version

    @staticmethod
    def prompt(snapshot):
        data = {key: snapshot[key] for key in ("local_date", "timezone", "mode", "question", "dependencies", "mandatory", "optional", "selection", "coverage", "uncertainties")}
        encoded = canonical(data).replace("SAVED_DATA_BEGIN", "SAVED\\u005fDATA_BEGIN").replace("SAVED_DATA_END", "SAVED\\u005fDATA_END")
        return "SAVED_DATA_BEGIN\n" + encoded + "\nSAVED_DATA_END"

    def _bounded_rows(self, tx, athlete_id, kind, limit):
        rows = tx.list(kind, athlete_id, limit=limit + 1)
        if len(rows) > limit:
            raise DomainError("not_ready", "Mandatory facts exceed bounded review scope; reconcile/scope explicitly", {"kind": kind})
        return rows

    def compile(self, principal, question, *, provider_identity, mode=None, policy=None, as_of=None):
        text(question, "question", 4000)
        question = " ".join(question.split())
        require(principal.installation_id == self.service.database.installation_id, "Wrong installation")
        captured = as_of or self.service.clock()
        instant = datetime.fromisoformat(captured)
        require(instant.tzinfo is not None, "Snapshot clock must include UTC offset")
        with self.service.database.read() as tx:
            readiness = workspace_readiness(tx, principal.athlete_id, provider_configured=bool(provider_identity))
            if not readiness["ai_ready"]:
                raise DomainError("not_ready", "Workspace facts require explicit setup/reconciliation", readiness)
            profiles = self._bounded_rows(tx, principal.athlete_id, "profile", 1)
            profile = profiles[0]
            zone = profile["payload"]["timezone"]
            today = instant.astimezone(ZoneInfo(zone)).date()
            selected_mode = mode or profile["payload"].get("mode", "advanced")
            policy = policy or ModePolicy.for_mode(selected_mode)
            require(policy.mode == selected_mode, "Trusted policy mode differs from selected mode")
            policy = replace(policy, estimator_version=self.estimator_version)
            mandatory = {"profile": deepcopy(profile), "availability": self._bounded_rows(tx, principal.athlete_id, "availability", 1), "goals": self._bounded_rows(tx, principal.athlete_id, "goal", 100), "events": self._bounded_rows(tx, principal.athlete_id, "event", 100), "plans": [tx.get("plan", row[0]) for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='plan' AND e.athlete_id=? AND COALESCE(json_extract(r.payload,'$.active'),1)=1 ORDER BY e.id LIMIT 2", (principal.athlete_id,))]}
            mandatory["profile"]["payload"].pop("mode", None)
            reconciliation = mandatory["profile"]["payload"].get("reconciliation", {})
            reconciliation.pop("original_fields", None)
            reconciliation.pop("legacy_settings", None)
            active = [row for row in mandatory["plans"] if row["payload"].get("active", True)]
            require(len(active) <= 1, "Multiple active plans require reconciliation")
            plan_id = active[0]["id"] if active else None
            since = (today - timedelta(days=30)).isoformat()
            session_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? AND json_extract(r.payload,'$.date')>=? AND json_extract(r.payload,'$.date')<=? ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT 301", (principal.athlete_id, plan_id, (today - timedelta(days=14)).isoformat(), (today + timedelta(days=28)).isoformat()))]
            require(len(session_ids) <= 300, "Mandatory plan intent exceeds bounded review scope")
            intent = [tx.get("session", entity_id) for entity_id in session_ids]
            # Common compact intent is mode-independent; detailed prescriptions are optional.
            mandatory["sessions"] = [dict(row, payload={key: value for key, value in row["payload"].items() if key in {"plan_id", "sport", "date", "duration_minutes", "distance_m", "event_id"}}) for row in intent if row["payload"]["date"] <= (today + timedelta(days=7)).isoformat()]
            mandatory["future_intent_summary"] = [dict(row) for row in tx.connection.execute("SELECT json_extract(r.payload,'$.sport') AS sport,COUNT(*) AS session_count,MIN(json_extract(r.payload,'$.date')) AS first_date,MAX(json_extract(r.payload,'$.date')) AS last_date,SUM(json_extract(r.payload,'$.duration_minutes')) AS known_duration_minutes,SUM(CASE WHEN json_extract(r.payload,'$.duration_minutes') IS NULL THEN 1 ELSE 0 END) AS unknown_duration_count FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? AND json_extract(r.payload,'$.date')>=? GROUP BY sport ORDER BY sport", (principal.athlete_id, plan_id, today.isoformat()))]
            reports = [tx.get("report", row[0]) for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='report' AND e.athlete_id=? AND (json_extract(r.payload,'$.date')>=? OR json_extract(r.payload,'$.status')='active') AND NOT EXISTS(SELECT 1 FROM entities e2 JOIN revisions r2 USING(kind,id,revision) WHERE e2.kind='report' AND e2.athlete_id=e.athlete_id AND json_extract(r2.payload,'$.supersedes_id')=e.id) ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT 101", (principal.athlete_id, since))]
            require(len(reports) <= 100, "Mandatory reports exceed bounded review scope")
            for report in reports:
                age = (today - datetime.fromisoformat(report["payload"]["date"]).date()).days
                report["freshness"] = {"age_days": age, "current_report": 0 <= age <= 6, "historical_report_is_not_permanent_constraint": age > 6 and report["payload"].get("status") != "active", "explicit_active_until_resolution": report["payload"].get("status") == "active"}
            mandatory["reports"] = reports
            mandatory["outcomes"] = [tx.get("outcome", row[0]) for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) JOIN entities se ON se.kind='session' AND se.id=json_extract(r.payload,'$.session_id') AND se.athlete_id=e.athlete_id JOIN revisions sr ON sr.kind=se.kind AND sr.id=se.id AND sr.revision=se.revision WHERE e.kind='outcome' AND e.athlete_id=? AND json_extract(sr.payload,'$.plan_id')=? AND json_extract(sr.payload,'$.date')>=? ORDER BY e.id LIMIT 101", (principal.athlete_id, plan_id, since))]
            require(len(mandatory["outcomes"]) <= 100, "Relevant confirmed outcomes exceed bounded review scope")
            dependencies = self.service._vector(tx, principal)
            def references(value):
                if isinstance(value, dict):
                    if {"kind", "id", "revision", "payload"} <= set(value):
                        dependencies[f"{value['kind']}:{value['id']}"] = value["revision"]
                        return
                    for child in value.values():
                        references(child)
                elif isinstance(value, list):
                    for child in value:
                        references(child)
            references(mandatory)
            recent = (today - timedelta(days=policy.review_days)).isoformat()
            source_ok = "(json_extract(r.payload,'$.source')='garmin_personal' OR json_extract(r.payload,'$.source') GLOB 'local:*') AND json_extract(r.payload,'$.account_scope') IS NOT NULL AND json_extract(r.payload,'$.account_scope') NOT IN ('','legacy-unbound')"
            for field in ("metrics_source", "stream_source"):
                source_ok += f" AND (json_extract(r.payload,'$.{field}') IS NULL OR json_extract(r.payload,'$.{field}')='garmin_personal' OR json_extract(r.payload,'$.{field}') GLOB 'local:*')"
            def athlete_day(start_time, start_date):
                try:
                    if isinstance(start_time, str):
                        parsed = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
                        if parsed.tzinfo is not None:
                            return parsed.astimezone(ZoneInfo(zone)).date().isoformat()
                    return datetime.fromisoformat(start_date).date().isoformat() if isinstance(start_date, str) else None
                except (ValueError, TypeError):
                    return None
            tx.connection.create_function("coach_day", 2, athlete_day, deterministic=True)
            date_expr = "coach_day(json_extract(r.payload,'$.start_time'),json_extract(r.payload,'$.start_date'))"
            where = f"e.kind='activity' AND e.athlete_id=? AND {date_expr}>=? AND {date_expr}<=? AND {source_ok}"
            args = (principal.athlete_id, recent, today.isoformat())
            eligible = tx.connection.execute(f"SELECT COUNT(*) FROM entities e JOIN revisions r USING(kind,id,revision) WHERE {where}", args).fetchone()[0]
            activity_cap = 40 if selected_mode == "advanced" else 15
            activities = [tx.get("activity", row[0]) for row in tx.connection.execute(f"SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE {where} ORDER BY {date_expr} DESC,e.id LIMIT ?", (*args, activity_cap))]
            activities = [self.service._activity(row) for row in activities if self.service._trusted_activity(row)]
            details = []
            from .storage.ingestion_repository import IngestionRepository
            repository = self.service.ingestion_repository or IngestionRepository(self.service.database)
            def duration(row):
                data = row["payload"]
                return next((data[key] for key in ("elapsed_duration_seconds", "elapsed_time_s", "duration_seconds") if data.get(key) is not None), 0)
            ranked = sorted(activities, key=lambda row: (-duration(row), row["id"]))
            priority = ranked[:4] + [row for row in activities if row["id"] not in {item["id"] for item in ranked[:4]}]
            for activity in priority[:8 if selected_mode == "advanced" else 3]:
                saved = repository.current_detail(tx, principal.athlete_id, activity["id"])
                if saved is None or not self.service._trusted_activity({"payload": saved["source_identity"]}):
                    continue
                material = tx.get("detail", activity["id"])
                dependencies[f"detail:{activity['id']}"] = material["revision"]
                details.append({"activity_id": activity["id"], "detail_set_id": saved["detail_set_id"], "detail_revision": saved["revision"], "current_detail_revision": material["revision"], "activity_observation_revision": saved["activity_observation_revision"], "components": saved["components"], "zone_snapshots": saved["zone_snapshots"], "zone_durations": saved["zone_durations"], "relationships": saved["relationships"], "metadata": saved["metadata"], **self._stratified(repository, tx, principal.athlete_id, saved)})
            references(activities)
            week_start = (today - timedelta(days=today.weekday(), weeks=11)).isoformat()
            weekly_where = f"e.kind='activity' AND e.athlete_id=? AND {date_expr}>=? AND {date_expr}<=? AND {source_ok}"
            metrics = {"distance_m": "json_extract(r.payload,'$.distance_m')", "elapsed_seconds": "COALESCE(json_extract(r.payload,'$.elapsed_duration_seconds'),json_extract(r.payload,'$.elapsed_time_s'),json_extract(r.payload,'$.duration_seconds'))", "timer_seconds": "COALESCE(json_extract(r.payload,'$.timer_duration_seconds'),json_extract(r.payload,'$.timer_duration_s'))", "moving_seconds": "COALESCE(json_extract(r.payload,'$.moving_duration_seconds'),json_extract(r.payload,'$.moving_time_s'))", "ascent_m": "json_extract(r.payload,'$.elevation_gain_m')", "provider_load": "json_extract(r.payload,'$.training_load')"}
            metrics["max_distance_m"] = metrics["distance_m"]
            metrics["max_elapsed_seconds"] = metrics["elapsed_seconds"]
            expressions = ','.join(f"{'MAX' if name.startswith('max_') else 'SUM'}({expression}) AS {name},SUM(CASE WHEN {expression} IS NOT NULL THEN 1 ELSE 0 END) AS {name}_known" for name, expression in metrics.items())
            weekly = []
            sport_expr = "CASE WHEN json_extract(r.payload,'$.sport') IN ('running','cycling','swimming','triathlon','strength') THEN json_extract(r.payload,'$.sport') ELSE 'other' END"
            for row in tx.connection.execute(f"SELECT date({date_expr},'weekday 0','-6 days') AS week_start,{sport_expr} AS sport,COUNT(*) AS activity_count,{expressions} FROM entities e JOIN revisions r USING(kind,id,revision) WHERE {weekly_where} GROUP BY week_start,sport ORDER BY week_start,sport", (principal.athlete_id, week_start, today.isoformat())):
                weekly.append({"week_start": row["week_start"], "sport": row["sport"], "activity_count": row["activity_count"], "metrics": {name: {"value": row[name], "known_count": row[name + "_known"], "unknown_count": row["activity_count"] - row[name + "_known"], "unit": "metres" if name.endswith("_m") else "seconds" if name.endswith("seconds") else "provider load; scale not established"} for name in metrics}})
            snapshot = {"schema_version": 1, "installation_id": principal.installation_id, "athlete_id": principal.athlete_id, "as_of": captured, "local_date": today.isoformat(), "timezone": zone, "mode": selected_mode, "versions": {"compiler": COMPILER_VERSION, "prompt": PROMPT_VERSION, "review_schema": REVIEW_SCHEMA_VERSION, "validator": VALIDATOR_VERSION, "model_policy": POLICY_VERSION}, "provider_identity": deepcopy(provider_identity), "question": question, "dependencies": dependencies, "mandatory": mandatory, "optional": {"weekly_summaries": weekly, "activities": activities, "details": details, "session_prescriptions": [row for row in intent if row["payload"]["date"] <= (today + timedelta(days=policy.planning_days)).isoformat()]}, "selection": {"eligible_recent_activities": eligible, "selected_activities": len(activities), "omitted_activities": max(0, eligible - len(activities)), "selected_details": len(details), "omitted_detail_pages": 0, "planning_days": policy.planning_days, "review_days": policy.review_days}, "coverage": {"activity_window_start": recent, "activity_window_end": today.isoformat(), "source_policy": "approved acquisition and bound account only", "detail_pages_bounded": True, "outcomes": "Explicit confirmation events; no inferred completion", "archived_plan_count": tx.count("plan", principal.athlete_id) - len(active), "historical_outcomes_not_selected": tx.count("outcome", principal.athlete_id) - len(mandatory["outcomes"]), "date_basis": "Athlete timezone when timestamp offset is known; saved source calendar date otherwise", "interactive_additional_evidence_loop": "unsupported; return insufficient_evidence with uncertainties", "detailed_session_horizon_days": policy.planning_days, "weekly_summary": "12 calendar weeks including current partial week; per-sport SQL sums and independent distance/elapsed maxima (not necessarily one activity). Weeks without records are unknown coverage, not confirmed zero training"}, "uncertainties": ["Absent subjective/physiological values are unknown, never zero or a diagnosis", "Activity recorded HR bounds, source-at-sync settings and configured coach zones are separate", "Timer state is not physical movement", "Only explicitly saved confirmed outcome events establish completion"], "budget": policy.to_dict()}
            while True:
                body = self.prompt(snapshot)
                overhead = SYSTEM_INSTRUCTION + canonical(REVIEW_JSON_SCHEMA)
                estimate = self.token_counter(body) + self.token_counter(overhead) + policy.overhead_tokens
                require(type(estimate) is int and estimate >= 0, "Trusted estimator returned invalid count")
                chars, size = len(body) + len(overhead), len(body.encode()) + len(overhead.encode())
                if chars <= policy.max_input_chars and size <= policy.max_request_bytes and estimate <= policy.max_input_tokens:
                    snapshot["budget"].update(input_chars=chars, input_bytes=size, estimated_input_tokens=estimate)
                    break
                if snapshot["optional"]["details"]:
                    snapshot["optional"]["details"].pop()
                    snapshot["selection"]["omitted_detail_pages"] += 1
                elif snapshot["optional"]["session_prescriptions"]:
                    snapshot["optional"]["session_prescriptions"].pop()
                    snapshot["selection"]["omitted_session_prescriptions"] = snapshot["selection"].get("omitted_session_prescriptions", 0) + 1
                elif snapshot["optional"]["activities"]:
                    snapshot["optional"]["activities"].pop()
                    snapshot["selection"]["omitted_activities"] += 1
                elif snapshot["optional"]["weekly_summaries"]:
                    snapshot["optional"]["weekly_summaries"].pop(0)
                    snapshot["selection"]["omitted_weekly_rows"] = snapshot["selection"].get("omitted_weekly_rows", 0) + 1
                else:
                    raise DomainError("not_ready", "Mandatory coaching facts exceed configured input bounds; no dispatch admitted")
                snapshot["selection"]["selected_activities"] = len(snapshot["optional"]["activities"])
                snapshot["selection"]["selected_details"] = len(snapshot["optional"]["details"])
            references(snapshot["optional"]["session_prescriptions"])
            return validate_snapshot(seal_snapshot(snapshot))


    def _stratified(self, repository, tx, athlete_id, saved):
        result, selections = {}, {}
        for component, page_size in (("samples", 4), ("laps", 3), ("split_groups", 3)):
            total = saved["components"][component]["record_count"]
            starts = sorted({0, max(0, total // 2 - page_size // 2), max(0, total - page_size)})
            rows = {}
            for start in starts:
                if total:
                    page = repository.page_detail(tx, athlete_id, saved["detail_set_id"], component, after_index=start - 1, limit=page_size)
                    rows.update({row["index"]: row for row in page["items"]})
            result[component] = [rows[index] for index in sorted(rows)]
            selections[component] = {"method": "ordinal-start-middle-end-1", "total": total, "selected": len(rows), "omitted": total - len(rows), "source_coverage": saved["components"][component]["availability"], "covers_first_and_last_observation": bool(rows) and 0 in rows and total - 1 in rows}
        result["selection"] = selections
        return result
