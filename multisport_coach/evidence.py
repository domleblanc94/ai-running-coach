"""Deterministic bounded compilation of one canonical saved-data read snapshot."""
from copy import deepcopy
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from .domain import DomainError, require, text
from .profile_contracts import workspace_readiness
from .coaching_provider import EncodedInputBudget
from .coaching_contracts import (ModePolicy, canonical, seal_snapshot, validate_snapshot, COMPILER_VERSION, PROMPT_VERSION, REVIEW_SCHEMA_VERSION, VALIDATOR_VERSION, POLICY_VERSION, SYSTEM_INSTRUCTION, REVIEW_JSON_SCHEMA)


TRAINING_COMPILER_VERSION = "evidence-7-daily-activity-batch"


def compiler_policy_eligible(snapshot):
    return snapshot.get("versions", {}).get("compiler") == TRAINING_COMPILER_VERSION and snapshot.get("selection", {}).get("policy_version") == TRAINING_COMPILER_VERSION


def require_current_training_policy(snapshot):
    if not compiler_policy_eligible(snapshot):
        raise DomainError("stale_revision", "Captured coaching policy is obsolete; refresh evidence and request a new review", {"reason": "stale_compiler_policy", "required": TRAINING_COMPILER_VERSION})


class EvidenceCompiler:
    def __init__(self, service, *, token_counter, estimator_version, encoded_budget_counter=None):
        self.service = service
        require(callable(token_counter), "Trusted token estimator is required")
        text(estimator_version, "estimator version", 128)
        self.token_counter, self.estimator_version = token_counter, estimator_version
        require(encoded_budget_counter is None or callable(encoded_budget_counter), "Trusted encoded budget counter is required")
        self.encoded_budget_counter = encoded_budget_counter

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

    def compile(self, principal, question, *, provider_identity, mode=None, policy=None, as_of=None, event_id=None):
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
            training = self.service._training_repo()
            if training.has_reconciliation_issues(tx, principal.athlete_id):
                raise DomainError("not_ready", "Training history requires explicit reconciliation", {"training_reconciliation": training.reconciliation_issue_page(tx, principal.athlete_id, limit=20)})
            profiles = self._bounded_rows(tx, principal.athlete_id, "profile", 1)
            profile = profiles[0]
            zone = profile["payload"]["timezone"]
            today = instant.astimezone(ZoneInfo(zone)).date()
            selected_mode = mode or profile["payload"].get("mode", "advanced")
            policy = policy or ModePolicy.for_mode(selected_mode)
            require(policy.mode == selected_mode, "Trusted policy mode differs from selected mode")
            policy = replace(policy, estimator_version=self.estimator_version)
            mandatory = {"profile": deepcopy(profile), "availability": self._bounded_rows(tx, principal.athlete_id, "availability", 1), "goals": self._bounded_rows(tx, principal.athlete_id, "goal", 100), "events": self._bounded_rows(tx, principal.athlete_id, "event", 100), "plans": [tx.get("plan", row[0]) for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='plan' AND e.athlete_id=? AND COALESCE(json_extract(r.payload,'$.active'),1)=1 ORDER BY e.id LIMIT 2", (principal.athlete_id,))]}
            if event_id is not None:
                event = self.service._owned(tx, principal, "event", event_id)
                require(event["payload"]["sport"] == "running", "Race review supports running/trail events only")
                course = self.service._race_repo().selected_course(tx, principal.athlete_id, event_id, include_route=False)
                strategies = self._bounded_rows(tx, principal.athlete_id, "strategy", 100)
                mandatory["race"] = {"event": event, "course": course, "strategies": [row for row in strategies if row["payload"].get("event_id") == event_id], "perspective": "retrospective_recovery" if event["payload"]["date"] < today.isoformat() else "preparation_execution", "outcome_targets": event["payload"].get("outcome_targets", {"A": None, "B": None, "C": None}), "blank_targets_mean": "finish"}
            mandatory["profile"]["payload"].pop("mode", None)
            reconciliation = mandatory["profile"]["payload"].get("reconciliation", {})
            reconciliation.pop("original_fields", None)
            reconciliation.pop("legacy_settings", None)
            active = [row for row in mandatory["plans"] if row["payload"].get("active", True)]
            require(len(active) <= 1, "Multiple active plans require reconciliation")
            plan_id = active[0]["id"] if active else None
            # Daily training reviews see the same race constraints as an explicit
            # race review; course geometry never enters captured model evidence.
            race_event_ids = {row["payload"]["event_id"] for row in mandatory["goals"] if not row["payload"].get("archived", False) and row["payload"].get("event_id")}
            if race_event_ids:
                strategies = self._bounded_rows(tx, principal.athlete_id, "strategy", 100)
                mandatory["races"] = []
                for event in mandatory["events"]:
                    if event["id"] not in race_event_ids or event["payload"]["sport"] != "running":
                        continue
                    course = self.service._race_repo().selected_course(tx, principal.athlete_id, event["id"], include_route=False)
                    mandatory["races"].append({"event": event, "course": course, "strategies": [row for row in strategies if row["payload"].get("event_id") == event["id"]], "perspective": "retrospective_recovery" if event["payload"]["date"] < today.isoformat() else "preparation_execution", "outcome_targets": event["payload"].get("outcome_targets", {"A": None, "B": None, "C": None}), "blank_targets_mean": "finish"})
            from .race_contracts import race_distance_evidence
            for captured_race in ([mandatory["race"]] if mandatory.get("race") else []) + mandatory.get("races", []):
                captured_race["distance_evidence"] = race_distance_evidence(captured_race["event"]["payload"], captured_race["course"]["summary"] if captured_race.get("course") else None)
            since = (today - timedelta(days=30)).isoformat()
            session_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? AND json_extract(r.payload,'$.date')>=? AND json_extract(r.payload,'$.date')<=? ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT 301", (principal.athlete_id, plan_id, (today - timedelta(days=14)).isoformat(), (today + timedelta(days=28)).isoformat()))]
            require(len(session_ids) <= 300, "Mandatory plan intent exceeds bounded review scope")
            intent = [tx.get("session", entity_id) for entity_id in session_ids]
            # Common compact intent is mode-independent; detailed prescriptions are optional.
            mandatory["sessions"] = [dict(row, payload={key: value for key, value in row["payload"].items() if key in {"plan_id", "sport", "date", "duration_minutes", "distance_m", "event_id"}}) for row in intent if row["payload"]["date"] <= (today + timedelta(days=7)).isoformat()]
            mandatory["future_intent_summary"] = [dict(row) for row in tx.connection.execute("SELECT json_extract(r.payload,'$.sport') AS sport,COUNT(*) AS session_count,MIN(json_extract(r.payload,'$.date')) AS first_date,MAX(json_extract(r.payload,'$.date')) AS last_date,SUM(json_extract(r.payload,'$.duration_minutes')) AS known_duration_minutes,SUM(CASE WHEN json_extract(r.payload,'$.duration_minutes') IS NULL THEN 1 ELSE 0 END) AS unknown_duration_count FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? AND json_extract(r.payload,'$.date')>=? GROUP BY sport ORDER BY sport", (principal.athlete_id, plan_id, today.isoformat()))]
            reports, older_reports, outcomes, next_session, prescriptions = self._training_facts(tx, principal, training, intent, plan_id, today, policy)
            mandatory["reports"], mandatory["outcomes"] = reports, outcomes
            mandatory["next_session_intent"] = next_session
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
            references(prescriptions)
            references(older_reports)
            # Mandatory recordings do not depend on plan links or calendar age.
            from .activity_coaching import activity_evidence
            batch = []
            unreviewed_count = 0
            held_count = 0
            held = []
            for item in tx.connection.execute("SELECT s.payload FROM coaching_jobs j JOIN coaching_snapshots s USING(snapshot_id) WHERE j.athlete_id=? AND j.state='provider_result_unknown'", (principal.athlete_id,)):
                held.extend(row['evidence'] for row in json.loads(item[0])['mandatory'].get('new_activity_batch', []))
            batch_limit = 20 if selected_mode == 'advanced' else 8
            for identity in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='activity' AND e.athlete_id=? ORDER BY COALESCE(json_extract(r.payload,'$.start_time'),json_extract(r.payload,'$.start_date'),'') DESC,r.created_at DESC,e.id", (principal.athlete_id,)):
                recorded = tx.get('activity', identity[0])
                if not self.service._trusted_activity(recorded):
                    continue
                evidence = activity_evidence(tx, recorded)
                previous = tx.get('activity_coaching_review', recorded['id'])
                if previous and all(previous['payload'].get(key) == value for key, value in evidence.items()):
                    continue
                unreviewed_count += 1
                if evidence in held:
                    held_count += 1
                    continue
                if len(batch) >= batch_limit:
                    continue
                batch.append({'activity_id': recorded['id'], 'evidence': evidence,
                              'recording': self.service._activity(recorded),
                              'completion': 'unknown unless explicitly confirmed in mandatory outcomes',
                              'missing_fields': 'unknown; never zero or inferred'})
                dependencies[f"activity:{recorded['id']}"] = recorded['revision']
                if evidence['detail_revision']:
                    dependencies[f"detail:{recorded['id']}"] = evidence['detail_revision']
            mandatory['new_activity_batch'] = batch
            mandatory['activity_review_coverage'] = {'unreviewed_recordings': unreviewed_count, 'selected_recordings': len(batch), 'pending_recordings': unreviewed_count - len(batch), 'held_unknown_submission': held_count, 'selection': 'Newest source date first; missing dates unknown. Older records pending. Unknown submissions held for explicit recovery.'}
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
            from .training_metrics import TrainingMetrics
            weekly = TrainingMetrics(self.service.database, training).weekly_context(tx, principal, week_start, today.isoformat())
            snapshot = {"schema_version": 1, "installation_id": principal.installation_id, "athlete_id": principal.athlete_id, "as_of": captured, "local_date": today.isoformat(), "timezone": zone, "mode": selected_mode, "versions": {"compiler": TRAINING_COMPILER_VERSION, "prompt": PROMPT_VERSION, "review_schema": REVIEW_SCHEMA_VERSION, "validator": VALIDATOR_VERSION, "model_policy": POLICY_VERSION}, "provider_identity": deepcopy(provider_identity), "question": question, "dependencies": dependencies, "mandatory": mandatory, "optional": {"weekly_summaries": weekly, "activities": activities, "details": details, "session_prescriptions": prescriptions, "report_history": older_reports}, "selection": {"policy_version": TRAINING_COMPILER_VERSION, "mandatory_current_reports": len(reports), "mandatory_effective_outcomes": len(outcomes), "candidate_session_prescriptions": len(prescriptions), "selected_session_prescriptions": len(prescriptions), "omitted_session_prescriptions": 0, "candidate_report_history": len(older_reports), "selected_report_history": len(older_reports), "omitted_report_history": 0, "eligible_recent_activities": eligible, "selected_activities": len(activities), "omitted_activities": max(0, eligible - len(activities)), "selected_details": len(details), "omitted_detail_pages": 0, "planning_days": policy.planning_days, "review_days": policy.review_days}, "coverage": {"activity_window_start": recent, "activity_window_end": today.isoformat(), "source_policy": "approved acquisition and bound account only", "detail_pages_bounded": True, "outcomes": "Explicit confirmation events; no inferred completion", "archived_plan_count": tx.count("plan", principal.athlete_id) - len(active), "historical_outcomes_not_selected": tx.count("outcome", principal.athlete_id) - len(mandatory["outcomes"]), "date_basis": "Athlete timezone when timestamp offset is known; saved source calendar date otherwise", "interactive_additional_evidence_loop": "unsupported; return insufficient_evidence with uncertainties", "detailed_session_horizon_days": policy.planning_days, "weekly_summary": "12 calendar weeks including current partial week; relationship-aware overall_workout and sport views are separate, never additive scopes; independent distance/elapsed maxima need not describe one activity. Weeks without records are unknown coverage, not confirmed zero training"}, "uncertainties": ["Absent subjective/physiological values are unknown, never zero or a diagnosis", "Activity recorded HR bounds, source-at-sync settings and configured coach zones are separate", "Timer state is not physical movement", "Only explicitly saved confirmed outcome events establish completion"], "budget": policy.to_dict()}
            while True:
                body = self.prompt(snapshot)
                overhead = SYSTEM_INSTRUCTION + canonical(REVIEW_JSON_SCHEMA)
                estimate = self.token_counter(body) + self.token_counter(overhead) + policy.overhead_tokens
                require(type(estimate) is int and estimate >= 0, "Trusted estimator returned invalid count")
                chars, size = len(body) + len(overhead), len(body.encode()) + len(overhead.encode())
                provider_fits = True
                if self.encoded_budget_counter is not None:
                    try:
                        encoded = self.encoded_budget_counter(body, policy)
                        if not isinstance(encoded, EncodedInputBudget):
                            raise ValueError('Invalid encoded budget result')
                    except Exception:
                        raise DomainError('not_ready', 'Review input could not be budgeted safely; no AI request was sent',
                            {'reason': 'provider_preflight_rejected'}) from None
                    chars, size = max(chars, encoded.input_chars), max(size, encoded.input_bytes)
                    estimate = max(estimate, encoded.estimated_input_tokens)
                    provider_fits = encoded.provider_fits
                if provider_fits and chars <= policy.max_input_chars and size <= policy.max_request_bytes and estimate <= policy.max_input_tokens:
                    snapshot["budget"].update(input_chars=chars, input_bytes=size, estimated_input_tokens=estimate)
                    break
                prescriptions = snapshot["optional"]["session_prescriptions"]
                past = [index for index, row in enumerate(prescriptions) if row["payload"]["date"] < today.isoformat()]
                if past:
                    prescriptions.pop(past[-1])
                    snapshot["selection"]["omitted_session_prescriptions"] += 1
                elif snapshot["optional"]["report_history"]:
                    snapshot["optional"]["report_history"].pop()
                    snapshot["selection"]["omitted_report_history"] += 1
                elif snapshot["optional"]["details"]:
                    snapshot["optional"]["details"].pop()
                    snapshot["selection"]["omitted_detail_pages"] += 1
                elif snapshot["optional"]["activities"]:
                    snapshot["optional"]["activities"].pop()
                    snapshot["selection"]["omitted_activities"] += 1
                elif snapshot["optional"]["weekly_summaries"]:
                    snapshot["optional"]["weekly_summaries"].pop(0)
                    snapshot["selection"]["omitted_weekly_rows"] = snapshot["selection"].get("omitted_weekly_rows", 0) + 1
                elif prescriptions:
                    prescriptions.pop()
                    snapshot["selection"]["omitted_session_prescriptions"] += 1
                elif len(snapshot['mandatory']['new_activity_batch']) > 1:
                    # The batch is a bounded selection, not a claim that the
                    # backlog was reviewed. Preserve the newest recording and
                    # defer older ones when the actual provider wire is tighter.
                    snapshot['mandatory']['new_activity_batch'].pop()
                    coverage = snapshot['mandatory']['activity_review_coverage']
                    coverage['selected_recordings'] -= 1
                    coverage['pending_recordings'] += 1
                    coverage['provider_budget_deferred_recordings'] = coverage.get('provider_budget_deferred_recordings', 0) + 1
                else:
                    raise DomainError("not_ready", "Mandatory current intent/reports/constraints exceed configured input bounds; no dispatch admitted", {"reason": "review_mandatory_input_exceeded"})
                snapshot["selection"]["selected_session_prescriptions"] = len(prescriptions)
                snapshot["selection"]["selected_report_history"] = len(snapshot["optional"]["report_history"])
                snapshot["selection"]["selected_activities"] = len(snapshot["optional"]["activities"])
                snapshot["selection"]["selected_details"] = len(snapshot["optional"]["details"])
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


    def _training_facts(self, tx, principal, training, intent, plan_id, today, policy):
        since = (today - timedelta(days=30)).isoformat()
        events = [training.effective(tx, principal.athlete_id, row[0]) for row in tx.connection.execute("SELECT h.session_id FROM training_outcome_heads h JOIN training_outcome_events oe ON oe.event_id=h.event_id JOIN entities se ON se.kind='session' AND se.id=h.session_id AND se.athlete_id=h.athlete_id JOIN revisions sr ON sr.kind=se.kind AND sr.id=se.id AND sr.revision=se.revision WHERE h.athlete_id=? AND json_extract(sr.payload,'$.plan_id')=? AND ((json_extract(sr.payload,'$.date') BETWEEN ? AND ?) OR json_extract(oe.payload,'$.experienced_date') BETWEEN ? AND ?) ORDER BY h.session_id LIMIT 101", (principal.athlete_id, plan_id, (today-timedelta(days=14)).isoformat(), (today+timedelta(days=7)).isoformat(), (today-timedelta(days=14)).isoformat(), today.isoformat()))]
        require(len(events) <= 100, "Current effective outcomes exceed bounded scope")
        report_ids = {report_id for event in events for report_id in event.get("report_ids", [])}
        require(len(report_ids) <= 100, "Confirmed report references exceed bounded scope")
        resolved_reports = {report_id: training.effective_report(tx, principal.athlete_id, report_id) for report_id in report_ids}
        linked_reports = {report["id"]: report for event in events for report_id in event.get("report_ids", []) if (report := resolved_reports[report_id]) is not None and report_applies_to(report["payload"], event["session_id"], [link["activity_id"] for link in event.get("links", [])])}
        rows = [tx.get("report", row[0]) for row in tx.connection.execute("SELECT h.report_id FROM training_report_heads h JOIN training_report_events re ON re.report_id=h.report_id WHERE h.athlete_id=? AND (json_extract(re.payload,'$.date')>=? OR json_extract(re.payload,'$.status')='active') ORDER BY json_extract(re.payload,'$.date') DESC,h.report_id LIMIT 201", (principal.athlete_id,since))]
        require(len(rows) <= 200, "Current report scope exceeds bounded compilation")
        report_map = {row["id"]: row for row in rows}
        report_map.update(linked_reports)
        reports, older = [], []
        for report in report_map.values():
            age = (today-date.fromisoformat(report["payload"]["date"])).days
            active = report["payload"].get("status") == "active"
            report["freshness"] = {"age_days":age,"current_report":0<=age<=6,"historical_report_is_not_permanent_constraint":age>6 and not active,"explicit_active_until_resolution":active}
            (reports if active or 0<=age<=6 or report["id"] in linked_reports else older).append(report)
        for values in (reports,older):
            values.sort(key=lambda row:(row["payload"]["date"],row["id"]),reverse=True)
        require(len(reports)<=100,"Mandatory current/safety reports exceed bounded scope")
        from .training_metrics import TrainingMetrics
        from .training_queries import TrainingQueries
        metrics = TrainingMetrics(self.service.database, training)
        queries = TrainingQueries(self.service, training)
        outcomes=[]
        for event in events:
            links,excluded=[],0
            for link in event.get("links",[]):
                activity=tx.get("activity",link["activity_id"])
                revision=link.get("activity_revision")
                observation=tx.connection.execute("SELECT payload FROM revisions WHERE kind='activity' AND id=? AND revision=?",(link["activity_id"],revision)).fetchone() if revision is not None else None
                if activity is None or observation is None or not self.service._trusted_activity(activity) or not self.service._trusted_activity({"payload":json.loads(observation["payload"])}):
                    excluded+=1
                else:
                    links.append(deepcopy(link))
            compact={name:deepcopy(event.get(name)) for name in ("session_id","completion","disposition","experienced_date","actual_sport","head_revision","recorded_at","report_ids")}
            observations, _ = queries._observations(tx, principal, dict(event, links=links), {"payload": (event.get("confirmation_intent") or event["intent_at_event"])["payload"]})
            actual = []
            for observed in observations:
                link = observed["link"]
                measured = metrics.confirmed_link_context(tx, principal, dict(link, session_id=event["session_id"]))
                measured.update({key: deepcopy(observed.get(key)) for key in ("recorded_local_date", "outside_candidate_window", "observation_scope", "measurement_scope", "session_effort", "current_activity_revision", "observation_changed_since_confirmation")})
                actual.append(measured)
            compact["confirmed_actual"] = actual
            compact["confirmed_actual_coverage"] = "Pinned recorded observations only; no linked measurement means unknown, never planned quantity"
            compact.update(links=links,excluded_linked_source_count=excluded,effective_report_ids=[resolved_reports[value]["id"] for value in event.get("report_ids",[]) if resolved_reports[value] is not None and report_applies_to(resolved_reports[value]["payload"], event["session_id"], [link["activity_id"] for link in event.get("links", [])])])
            confirmation=event.get("confirmation_intent")
            compact["confirmation_intent"]={"session_id":confirmation["session_id"],"revision":confirmation["revision"],"content_hash":confirmation["content_hash"],"payload":{name:value for name,value in confirmation["payload"].items() if name in {"sport","date","duration_minutes","distance_m","plan_id","workout_type","amount","target","instructions","workout"}}} if confirmation else None
            compact["confirmation_intent_basis"] = "Immutable performed-target reference; never reconstructed from current intent" if confirmation else "unknown_historical_target"
            outcomes.append({"kind":"outcome","id":event["id"],"revision":event["canonical_revision"],"athlete_id":principal.athlete_id,"payload":compact})
        future=[row for row in intent if row["payload"]["date"]>=today.isoformat() and (training.effective(tx,principal.athlete_id,row["id"]) or {}).get("completion","unconfirmed")=="unconfirmed"]
        future.sort(key=lambda row:(row["payload"]["date"],row["id"]))
        next_session=future[0] if future else None
        upcoming=[row for row in intent if today.isoformat()<=row["payload"]["date"]<=(today+timedelta(days=policy.planning_days)).isoformat() and (next_session is None or row["id"]!=next_session["id"])]
        upcoming.sort(key=lambda row:(row["payload"]["date"],row["id"]))
        past=sorted([row for row in intent if row["payload"]["date"]<today.isoformat()],key=lambda row:(row["payload"]["date"],row["id"]),reverse=True)
        return reports,older,outcomes,next_session,upcoming+past
