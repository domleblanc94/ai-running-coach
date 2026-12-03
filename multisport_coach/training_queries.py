"""Saved M5 session comparison and explicitly saved presentation artifact queries."""
from copy import deepcopy
from datetime import date, timedelta
import json
from .domain import DomainError, day, fields, require, text
from .training_contracts import TRAINING_QUERY_LIMIT, CANDIDATE_VERSION, activity_local_date, activity_is_eligible, normalize_chart_spec, source_sql, report_applies_to
from .training_outcomes import TrainingOutcomes


class TrainingQueries:
    def __init__(self, service, repository):
        self.service, self.repository = service, repository

    def _summary(self, event):
        if event is None:
            return None
        return {key: deepcopy(value) for key, value in event.items() if key not in {"original_intent", "before_intent", "intent_at_event", "confirmation_intent", "after_intent"}} | {"intent_references": {name: {"session_id": event[name]["session_id"], "revision": event[name]["revision"], "content_hash": event[name]["content_hash"]} if event.get(name) else None for name in ("original_intent", "before_intent", "intent_at_event", "confirmation_intent", "after_intent")}}

    def _profile_zone(self, tx, principal):
        rows = tx.list("profile", principal.athlete_id, limit=1)
        return rows[0]["payload"]["timezone"] if rows else "UTC"

    def _observations(self, tx, principal, event, session):
        values, excluded = [], 0
        for link in event.get("links", []) if event else []:
            current = self.service._owned(tx, principal, "activity", link["activity_id"])
            revision = link.get("activity_revision")
            if revision is None:
                values.append({"link": deepcopy(link), "observation": None, "status": "unpinned_legacy_observation", "observation_scope": "unknown", "measurement_scope": "unknown", "session_effort": {"avg_heart_rate_bpm": None, "avg_power_w": None, "reason": "No immutable confirmation observation was captured"}})
                continue
            row = tx.connection.execute("SELECT payload FROM revisions WHERE kind='activity' AND id=? AND revision=?", (current["id"], revision)).fetchone()
            if row is None:
                values.append({"link": link, "observation": None, "status": "unavailable_revision"})
                continue
            captured = dict(current, revision=revision, payload=json.loads(row["payload"]))
            if not activity_is_eligible(current) or not activity_is_eligible(captured):
                excluded += 1
                continue
            component = None
            if link.get("detail_set_id"):
                detail = tx.connection.execute("SELECT metadata FROM detail_sets WHERE detail_set_id=? AND activity_id=?", (link["detail_set_id"], current["id"])).fetchone()
                if detail:
                    metadata = json.loads(detail["metadata"])
                    if not activity_is_eligible(metadata["source_identity"]):
                        excluded += 1
                        continue
                    component = {"detail_set_id": link["detail_set_id"], "source_session_index": link.get("source_session_index"), "elapsed_range": link.get("elapsed_range"), "source_components": [item for item in metadata.get("relationships", []) if item.get("source_session_index") == link.get("source_session_index")] if link.get("source_session_index") is not None else [], "coverage": metadata["components"]}
            payload = captured["payload"]
            recorded_date = activity_local_date(payload.get("start_time"), payload.get("start_date"), self._profile_zone(tx, principal))
            outside = abs((date.fromisoformat(recorded_date) - date.fromisoformat(session["payload"]["date"])).days) > 2 if recorded_date is not None else None
            whole = link["role"] == "whole" and link["exclusive"]
            effort = {"avg_heart_rate_bpm": next((payload[name] for name in ("avg_heart_rate_bpm", "avg_heartrate") if payload.get(name) is not None), None) if whole else None, "avg_power_w": next((payload[name] for name in ("avg_power_w", "avg_watts") if payload.get(name) is not None), None) if whole else None, "reason": "Selected whole-recording observation" if whole else "Whole-recording HR/power are context; selected component/session effort is not separately recorded"}
            if not whole and component and link.get("source_session_index") is not None and not link.get("allocation"):
                components = component["source_components"]
                selected = components[0] if len(components) == 1 else None
                interval = link.get("elapsed_range")
                exact = selected and (not interval or (selected.get("start_elapsed_seconds") == interval["start_seconds"] and selected.get("end_elapsed_seconds") == interval["end_seconds"]))
                if exact and (link["role"] != "shared" or interval is not None):
                    effort = {"avg_heart_rate_bpm": selected.get("avg_heart_rate_bpm", selected.get("heart_rate_bpm")), "avg_power_w": selected.get("avg_power_w", selected.get("power_w")), "reason": "Recorded immutable component effort; absent fields remain unknown"}
            values.append({"recorded_local_date": recorded_date, "outside_candidate_window": outside, "observation_scope": "whole_recording" if whole else "whole_recording_context", "measurement_scope": "whole_recording_for_session" if whole else "component_or_shared_quantities_only" if link.get("elapsed_range") or link.get("allocation") else "unallocated_intent_association", "session_effort": effort, "link": deepcopy(link), "observation": self.service._activity(captured), "current_activity_revision": current["revision"], "observation_changed_since_confirmation": revision != current["revision"], "component": component, "basis": "Pinned confirmation observation; current recorded totals are queried separately"})
        return values, excluded

    def _candidates(self, tx, principal, session, limit=20):
        timezone = self._profile_zone(tx, principal)
        tx.connection.create_function("training_day", 2, lambda start, source_date: activity_local_date(start, source_date, timezone), deterministic=True)
        when = date.fromisoformat(session["payload"]["date"])
        start, end = (when - timedelta(days=2)).isoformat(), (when + timedelta(days=2)).isoformat()
        date_expr = "training_day(json_extract(r.payload,'$.start_time'),json_extract(r.payload,'$.start_date'))"
        where = f"e.kind='activity' AND e.athlete_id=? AND {date_expr}>=? AND {date_expr}<=? AND {source_sql()}"
        args = (principal.athlete_id, start, end)
        total = tx.connection.execute(f"SELECT COUNT(*) FROM entities e JOIN revisions r USING(kind,id,revision) WHERE {where}", args).fetchone()[0]
        values = []
        for result in tx.connection.execute(f"SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE {where} ORDER BY (CASE WHEN {date_expr}=? THEN 50 ELSE 20 END + CASE WHEN json_extract(r.payload,'$.sport')=? THEN 40 ELSE 0 END) DESC,e.id LIMIT 200", (*args, session["payload"]["date"], session["payload"]["sport"])):
            activity = tx.get("activity", result[0])
            payload = activity["payload"]
            recorded_date = activity_local_date(payload.get("start_time"), payload.get("start_date"), timezone)
            same_date, same_sport = recorded_date == session["payload"]["date"], payload.get("sport") == session["payload"]["sport"]
            reasons = ["same athlete-local date" if same_date else "within two calendar days", "same saved sport" if same_sport else "different/unknown sport; explicit modified/component association may be needed"]
            values.append({"activity": self.service._activity(activity), "score": (50 if same_date else 20) + (40 if same_sport else 0), "basis": reasons, "confirmed": False, "uncertainties": ["Date/sport proximity cannot confirm completion or distinguish multiple sessions"]})
        values.sort(key=lambda item: (-item["score"], item["activity"]["id"]))
        return {"version": CANDIDATE_VERSION, "items": values[:limit], "eligible_count": total, "scanned_count": len(values), "omitted_count": max(0, total - min(limit, len(values))), "read_only": True}

    def session_review(self, tx, principal, session_id, *, limit=30, history_cursor=None):
        session = self.service._owned(tx, principal, "session", session_id)
        head = self.repository.effective(tx, principal.athlete_id, session_id)
        helper = TrainingOutcomes(self.service, self.repository)
        current = helper.intent(tx, principal, session)
        first_preserved = helper.intent(tx, principal, session, 1)
        original = deepcopy(head.get("original_intent")) if head else None
        observations, excluded = self._observations(tx, principal, head, session)
        history = self.repository.history(tx, principal.athlete_id, session_id, limit=limit, cursor=history_cursor)
        reports = self.repository.effective_reports(tx, principal.athlete_id, session_ids=[session_id], limit=200)
        by_id = {row["id"]: row for row in reports}
        historical_reports = []
        for report_id in head.get("report_ids", []) if head else []:
            report = self.repository.effective_report(tx, principal.athlete_id, report_id)
            if report and report_applies_to(report["payload"], session_id, [link["activity_id"] for link in head.get("links", [])]):
                by_id[report["id"]] = report
            else:
                original_report = self.service._owned(tx, principal, "report", report_id)
                historical_reports.append({"report_id": report_id, "effective_report_id": report["id"] if report else None, "attribution_changed": report is not None, "historical_report": original_report, "current_association": {key: report["payload"].get(key) for key in ("session_id", "activity_id")} if report else None, "scope": "Historical confirmation reference; not current feedback for this session"})
        confirmation = head.get("confirmation_intent") if head else None
        return {"session_id": session_id, "original_intent": original, "first_preserved_canonical_intent": first_preserved, "original_intent_basis": "captured_outcome_reference" if original else "unknown_historical_original; first_preserved_canonical_intent is separately labelled", "historical_report_references": historical_reports, "current_intent": current, "confirmation_intent": confirmation, "effective_outcome": head, "intent_changed_since_confirmation": confirmation["content_hash"] != current["content_hash"] if confirmation else None, "completion": head["completion"] if head else "unconfirmed", "disposition": head["disposition"] if head else "scheduled", "observations": observations, "excluded_linked_source_count": excluded, "reports": sorted(by_id.values(), key=lambda row: (row["payload"]["date"], row["id"])), "history": {**history, "items": [self._summary(event) for event in history["items"]]}, "candidates": self._candidates(tx, principal, session), "reconciliation_issues": self.repository.reconciliation_issue_page(tx, principal.athlete_id, limit=20, session_id=session_id), "limitations": ["Unconfirmed is not skipped; candidates never save confirmations", "Confirmed without recording has no invented recorded distance/load", "Planned date, experienced date and recorded activity date remain independent"]}

    def run(self, operation, principal, *, session_id=None, plan_id=None, spec=None, from_date=None, through_date=None, chart_id=None, history_cursor=None, report_id=None, limit=100, cursor=None):
        require(type(limit) is int and 1 <= limit <= TRAINING_QUERY_LIMIT, "Training page limit must be 1..200")
        if operation in {"training_comparison", "evaluate_chart"}:
            if operation == "evaluate_chart":
                text(chart_id, "chart ID", 128)
                with self.service.database.read() as tx:
                    chart = self.service._owned(tx, principal, "chart", chart_id)
                    spec = chart["payload"]["spec"]
            from .training_metrics import TrainingMetrics
            value = TrainingMetrics(self.service.database, training_repository=self.repository).comparison(principal, normalize_chart_spec(spec))
            if operation == "evaluate_chart":
                value = {**value, "chart_id": chart_id, "chart_revision": chart["revision"]}
            return self.service._bounded({"ok": True, "status": "read", "value": value, "revisions": value["revisions"], "as_of": self.service.clock(), "warnings": []})
        with self.service.database.read() as tx:
            if operation == "session_review":
                text(session_id, "session ID", 128)
                value = self.session_review(tx, principal, session_id, limit=limit, history_cursor=history_cursor)
            elif operation == "report_history":
                text(report_id, "report ID", 128)
                self.service._owned(tx, principal, "report", report_id)
                value = self.repository.report_history(tx, principal.athlete_id, report_id, limit=limit, cursor=cursor)
            elif operation == "training_reconciliation":
                value = {**self.repository.reconciliation_issue_page(tx, principal.athlete_id, limit=limit, cursor=cursor), "cutover_ready": False}
            elif operation == "list_charts":
                revision = tx.collection_vector(principal.athlete_id, {"chart"})["collection:chart"]
                after = ""
                if cursor:
                    fields(cursor, {"athlete_id", "after_id", "chart_revision"}, {"athlete_id", "after_id", "chart_revision"})
                    require(cursor["athlete_id"] == principal.athlete_id, "Chart cursor athlete differs")
                    if cursor["chart_revision"] != revision:
                        raise DomainError("stale_revision", "Saved chart definitions changed; restart list")
                    text(cursor["after_id"], "chart cursor ID", 128)
                    after = cursor["after_id"]
                ids = [row[0] for row in tx.connection.execute("SELECT id FROM entities WHERE kind='chart' AND athlete_id=? AND id>? ORDER BY id LIMIT ?", (principal.athlete_id, after, limit + 1))]
                value = {"items": [tx.get("chart", entity_id) for entity_id in ids[:limit]], "next_cursor": {"athlete_id": principal.athlete_id, "after_id": ids[limit - 1], "chart_revision": revision} if len(ids) > limit else None}
            elif operation == "list_session_reviews":
                text(plan_id, "plan ID", 128)
                self.service._owned(tx, principal, "plan", plan_id)
                from_date, through_date = from_date or "0001-01-01", through_date or "9999-12-31"
                after_date, after_id = "", ""
                if cursor:
                    fields(cursor, {"athlete_id", "plan_id", "from", "through", "after_date", "after_id", "watermark"}, {"athlete_id", "plan_id", "from", "through", "after_date", "after_id", "watermark"})
                    require(cursor["athlete_id"] == principal.athlete_id and cursor["plan_id"] == plan_id and cursor["from"] == from_date and cursor["through"] == through_date, "Session cursor scope differs")
                    if cursor["watermark"] != self.service._vector(tx, principal):
                        raise DomainError("stale_revision", "Training state changed; restart session page")
                    day(cursor["after_date"])
                    text(cursor["after_id"], "session cursor ID", 128)
                    after_date, after_id = cursor["after_date"], cursor["after_id"]
                from_date, through_date = from_date or "0001-01-01", through_date or "9999-12-31"
                day(from_date)
                day(through_date)
                require(from_date <= through_date, "Session range is reversed")
                rows = list(tx.connection.execute("SELECT e.id,json_extract(r.payload,'$.date') AS day FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? AND json_extract(r.payload,'$.date') BETWEEN ? AND ? AND (json_extract(r.payload,'$.date')>? OR (json_extract(r.payload,'$.date')=? AND e.id>?)) ORDER BY day,e.id LIMIT ?", (principal.athlete_id, plan_id, from_date, through_date, after_date, after_date, after_id, limit + 1)))
                items = []
                for row in rows[:limit]:
                    session = tx.get("session", row["id"])
                    event = self.repository.effective(tx, principal.athlete_id, row["id"])
                    items.append({"session": session, "effective_outcome": self._summary(event), "completion": event["completion"] if event else "unconfirmed", "disposition": event["disposition"] if event else "scheduled"})
                value = {"items": items, "next_cursor": {"athlete_id": principal.athlete_id, "plan_id": plan_id, "from": from_date, "through": through_date, "after_date": rows[limit - 1]["day"], "after_id": rows[limit - 1]["id"], "watermark": self.service._vector(tx, principal)} if len(rows) > limit else None}
            else:
                raise DomainError("invalid_input", "Unsupported training query")
            return self.service._bounded({"ok": True, "status": "read", "value": value, "revisions": self.service._result_vector(tx, principal, value), "as_of": self.service.clock(), "warnings": []})
