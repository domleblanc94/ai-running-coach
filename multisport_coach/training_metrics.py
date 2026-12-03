"""Saved, unit-aware training measures; no provider, model or mutable state."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
from zoneinfo import ZoneInfo

from source_policy import approved_activity_source
from sports import activity_sport
from .domain import DomainError, Principal
from .training_contracts import normalize_chart_spec, activity_is_eligible, activity_local_date, source_sql
from .storage import digest

MAX_ACTIVITIES = 10000
MAX_SESSIONS = 2000
MAX_RELATIONSHIPS = 25000
MAX_RESPONSE_BYTES = 512 * 1024
_SUMMARY_KEYS = ("sport", "source_type", "type", "normalized_type", "source", "metrics_source", "stream_source", "account_scope", "start_time", "source_start_date_utc", "start_date", "distance_m", "elapsed_duration_seconds", "elapsed_time_s", "timer_duration_seconds", "timer_duration_s", "moving_duration_seconds", "moving_time_s", "duration_seconds", "elevation_gain_m", "training_load")


def _summary_sql(alias="r"):
    return "json_object(" + ",".join("'" + key + "',json_extract(" + alias + ".payload,'$." + key + "')" for key in _SUMMARY_KEYS) + ",'coverage',json_object('duration_basis',json_extract(" + alias + ".payload,'$.coverage.duration_basis')))"


def _trusted_sql(alias="r"):
    return "(" + source_sql(alias) + ")"


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def first_non_none(*values):
    return next((value for value in values if value is not None), None)


def trusted_activity(payload):
    return activity_is_eligible(payload)


def _quantity(value=None, *, subtotal=None, complete=None, applicable=True, basis="unknown", diagnostics=(), sources=(), derivation_bases=()):
    value = _number(value)
    subtotal = value if subtotal is None else _number(subtotal)
    complete = value is not None if complete is None else complete
    return {"value": value if complete else None, "known_subtotal": subtotal,
            "complete": bool(complete), "applicable": applicable,
            "basis": basis, "diagnostics": list(diagnostics), "sources": sorted(set(sources)), "derivation_bases": sorted(set(derivation_bases))}


def _legacy_amount(payload):
    # Reuse the tested 1.7 pure conversion seam, never its DB/file render path.
    from dashboard_panels import training_chart_data
    if not isinstance(payload.get("amount"), str):
        return {}
    fixture = {"date": "2000-01-01", "sport": "running", "amount": payload["amount"]}
    result = training_chart_data({}, [fixture], date(2000, 1, 1))["planned"][0]
    return {"distance": result.get("km") * 1000 if result.get("km") is not None else None,
            "duration": result.get("minutes") * 60 if result.get("minutes") is not None else None}


def planned_measure(payload, metric):
    sport = payload.get("sport", "other")
    if sport == "rest" or metric == "distance" and sport == "strength":
        return _quantity(applicable=False, basis="not_applicable")
    if metric == "garmin_load":
        return _quantity(basis="no_comparable_planned_garmin_load")
    key, step_kind, step_key = ("distance_m", "distance", "metres") if metric == "distance" else ("duration_minutes", "time", "seconds")
    explicit = _number(payload.get(key))
    if explicit is not None and metric == "duration":
        explicit *= 60
    legacy = _legacy_amount(payload).get(metric)
    steps = (payload.get("workout") or {}).get("steps", [])
    amounts = [_number(step.get("duration", {}).get(step_key)) if step.get("duration", {}).get("type") == step_kind else None for step in steps]
    known = [value for value in amounts if value is not None]
    subtotal = sum(known) if known else None
    fully_known = bool(amounts) and len(known) == len(amounts)
    totals = [value for value in (explicit, legacy, subtotal if fully_known else None) if value is not None]
    if totals and (any(not math.isclose(value, totals[0], rel_tol=1e-7, abs_tol=1e-6) for value in totals[1:])
                   or subtotal is not None and subtotal > totals[0] + 1e-6):
        return _quantity(basis="conflicting_planned_representations", diagnostics=("explicit_legacy_or_workout_total_conflict",))
    if totals:
        return _quantity(totals[0], basis="explicit_or_complete_prescription")
    return _quantity(subtotal=subtotal, complete=False, basis="known_step_subtotal" if known else "unknown_prescription_quantity")


def recorded_measure(payload, metric, time_basis="elapsed"):
    sources = [payload[key] for key in ("source", "metrics_source") if isinstance(payload.get(key), str)]
    if metric == "distance":
        if payload.get("sport") in {"rest", "strength"}:
            return _quantity(applicable=False, basis="not_applicable")
        return _quantity(payload.get("distance_m"), basis="source_recorded_distance", sources=sources)
    if metric == "ascent":
        return _quantity(payload.get("elevation_gain_m"), basis="source_recorded_ascent", sources=sources)
    if metric == "garmin_load":
        if payload.get("source") != "garmin_personal" and payload.get("metrics_source") != "garmin_personal":
            return _quantity(basis="not_garmin_reported")
        return _quantity(payload.get("training_load"), basis="garmin_reported_unestablished_scale", sources=sources)
    keys = {"elapsed": ("elapsed_duration_seconds", "elapsed_time_s"), "timer": ("timer_duration_seconds", "timer_duration_s"), "moving": ("moving_duration_seconds", "moving_time_s")}[time_basis]
    values = [payload.get(key) for key in keys]
    if time_basis == "elapsed" and payload.get("coverage", {}).get("duration_basis") == "elapsed":
        values.append(payload.get("duration_seconds"))
    return _quantity(first_non_none(*values), basis="source_recorded_" + time_basis, sources=sources)


def aggregate_measures(items, unit):
    eligible = [item for item in items if item["applicable"]]
    known = [item["known_subtotal"] for item in eligible if item["known_subtotal"] is not None]
    unknown = sum(not item["complete"] for item in eligible)
    return {"unit": unit, "known_subtotal": sum(known) if known else None,
            "total": sum(known) if known and not unknown else None,
            "eligible_count": len(eligible), "known_count": len(known), "unknown_count": unknown,
            "complete_count": len(eligible) - unknown, "with_known_subtotal_count": len(known), "incomplete_count": unknown,
            "not_applicable_count": len(items) - len(eligible), "partial": bool(unknown),
            "bases": sorted({item["basis"] for item in items}),
            "sources": sorted({source for item in items for source in item.get("sources", [])}),
            "derivation_bases": sorted({basis for item in items for basis in item.get("derivation_bases", [])}),
            "diagnostics": sorted({code for item in items for code in item["diagnostics"]})}


def _sport(payload):
    value = payload.get("sport")
    if value in {"running", "cycling", "swimming", "strength", "triathlon", "other", "rest"}:
        return value
    value = activity_sport(first_non_none(payload.get("source_type"), payload.get("type"), payload.get("normalized_type")))
    return "triathlon" if value == "multisport" else value


def _partition_complete(detail, relations):
    metadata = detail.get("metadata", {})
    parents = [item for item in relations if item.get("kind") == "parent"]
    return (metadata.get("session_structure") == "multisession_complete"
            and not metadata.get("coverage", {}).get("beta_blocker")
            and len(parents) == 1 and parents[0].get("availability") == "available")


def _detail_is_eligible(identity, parent, stored_account):
    return (isinstance(identity, dict) and activity_is_eligible(identity)
            and identity.get("account_scope") == stored_account
            and identity.get("account_scope") == parent.get("account_scope"))


def _activity_date(payload, zone):
    for value in (payload.get("start_time"), payload.get("source_start_date_utc"), payload.get("start_date")):
        observed = activity_local_date(value, None, str(zone))
        if observed is not None:
            return observed
    return activity_local_date(None, payload.get("start_date"), str(zone))


class TrainingMetrics:
    def __init__(self, database, training_repository=None):
        self.database = database
        if training_repository is None:
            from .storage.training_repository import TrainingRepository
            training_repository = TrainingRepository(database)
        self.repository = training_repository

    @staticmethod
    def _bounded(tx, sql, args, maximum, reason):
        count = tx.connection.execute("SELECT COUNT(*) FROM (" + sql + ")", args).fetchone()[0]
        if count > maximum:
            raise DomainError("not_ready", "Narrow the bounded comparison scope", {"reason": reason, "count": count, "limit": maximum})
        return list(tx.connection.execute(sql, args))

    def comparison(self, principal, spec):
        if not isinstance(principal, Principal) or principal.installation_id != self.database.installation_id:
            raise DomainError("forbidden", "Trusted scoped principal required")
        spec = normalize_chart_spec(spec)
        with self.database.read() as tx:
            return self._comparison(tx, principal, spec)

    def _load_activities(self, tx, athlete, zone, start, end):
        joins = " FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.athlete_id=? AND e.kind=?"
        broad_start = (date.fromisoformat(start) - timedelta(days=2)).isoformat()
        broad_end = (date.fromisoformat(end) + timedelta(days=2)).isoformat()
        window = " AND (" + " OR ".join("substr(json_extract(r.payload,'$." + key + "'),1,10) BETWEEN ? AND ?" for key in ("start_time", "source_start_date_utc", "start_date")) + ")"
        window_args = (athlete, "activity", *((broad_start, broad_end) * 3))
        activity_sql = "SELECT e.id,e.revision," + _summary_sql() + " AS payload" + joins + window + " AND " + _trusted_sql() + " ORDER BY e.id"
        candidates = self._bounded(tx, activity_sql, window_args, MAX_ACTIVITIES, "activity_limit")
        excluded = tx.connection.execute("SELECT COUNT(*)" + joins + window + " AND NOT COALESCE(" + _trusted_sql() + ",0)", window_args).fetchone()[0]
        activities = {}
        for row in candidates:
            payload = json.loads(row["payload"])
            if not trusted_activity(payload):
                continue
            day = _activity_date(payload, zone)
            if day and start <= day <= end:
                activities[row["id"]] = {"id": row["id"], "revision": row["revision"], "payload": payload, "date": day}
        return activities, excluded

    def _recording_roots(self, tx, athlete, activities):
        roots = []
        for item in activities.values():
            parents = {row["parent_id"] for row in tx.connection.execute("SELECT parent_id FROM activity_relationships WHERE child_id=? AND role IN ('leg','transition','equivalent')", (item["id"],))}
            owned_parents = []
            for parent_id in parents:
                parent = tx.get("activity", parent_id)
                if parent and parent["athlete_id"] == athlete and trusted_activity(parent["payload"]):
                    owned_parents.append(parent_id)
            if len(owned_parents) > 1:
                raise DomainError("not_ready", "Ambiguous recording parent relationships require reconciliation")
            if not owned_parents:
                roots.append(item)
        return roots

    def weekly_context(self, tx, principal, start, through):
        """Relationship-aware saved weekly observations in the caller's read transaction.

        Overall workout and sport rows are separate views, never additive scopes.
        Value remains the known subtotal for legacy evidence consumers; total and
        complete counts disclose whether that subtotal covers the selected scope.
        """
        if not isinstance(principal, Principal) or principal.installation_id != self.database.installation_id:
            raise DomainError("forbidden", "Trusted scoped principal required")
        if not 0 <= (date.fromisoformat(through) - date.fromisoformat(start)).days < 366:
            raise DomainError("not_ready", "Weekly context exceeds bounded date policy")
        profiles = tx.list("profile", principal.athlete_id, limit=2)
        if len(profiles) != 1:
            raise DomainError("not_ready", "One saved athlete timezone is required")
        zone = ZoneInfo(profiles[0]["payload"]["timezone"])
        activities, excluded = self._load_activities(tx, principal.athlete_id, zone, start, through)
        roots = self._recording_roots(tx, principal.athlete_id, activities)
        fields = {"distance_m": ("distance", "elapsed", "metres"), "elapsed_seconds": ("duration", "elapsed", "seconds"),
                  "timer_seconds": ("duration", "timer", "seconds"), "moving_seconds": ("duration", "moving", "seconds"),
                  "ascent_m": ("ascent", "elapsed", "metres"), "provider_load": ("garmin_load", "elapsed", "provider load; scale not established")}
        groups = {}
        for name, (metric, basis, unit) in fields.items():
            for root in roots:
                for row in self._recording_rows(tx, principal.athlete_id, root, metric, basis):
                    day = date.fromisoformat(row["date"])
                    week = (day - timedelta(days=day.weekday())).isoformat()
                    scopes = ([] if row.get("sport_only") else [("overall_workout", "all")])
                    if not row.get("overall_only"):
                        scopes.append(("sport", row["sport"]))
                    for scope, sport in scopes:
                        group = groups.setdefault((week, scope, sport), {"quantities": {}, "roots": set()})
                        group["roots"].add(root["id"])
                        group["quantities"].setdefault(name, []).append(row["quantity"])
        result = []
        for (week, scope, sport), group in sorted(groups.items()):
            metrics = {}
            for name, (_, _, unit) in fields.items():
                quantities = group["quantities"].get(name, [_quantity(basis="not_available_for_recording_partition") for _ in group["roots"]])
                value = aggregate_measures(quantities, unit)
                value["value"] = value["known_subtotal"]
                metrics[name] = value
            for name, base in (("max_distance_m", "distance_m"), ("max_elapsed_seconds", "elapsed_seconds")):
                quantities = group["quantities"].get(base, [])
                known = [q["value"] for q in quantities if q["value"] is not None]
                metrics[name] = {**aggregate_measures(quantities, fields[base][2]), "value": max(known) if known else None,
                                 "known_subtotal": max(known) if known else None,
                                 "total": max(known) if known and all(q["complete"] for q in quantities) else None,
                                 "basis": "maximum_complete_observation_in_scope_not_composite_activity"}
            result.append({"week_start": week, "sport": sport, "scope": scope, "activity_count": len(group["roots"]),
                           "metrics": metrics, "excluded_source_records": excluded,
                           "accounting_basis": "canonical_parent_once; sport_partitions_separate; current_eligible_detail_only"})
        return result

    def _comparison(self, tx, principal, spec):
        athlete = principal.athlete_id
        profiles = tx.list("profile", athlete, limit=2)
        if len(profiles) != 1:
            raise DomainError("not_ready", "One saved athlete timezone is required")
        zone = ZoneInfo(profiles[0]["payload"]["timezone"])
        plan_id = spec.get("plan_id")
        no_active_plan = False
        if spec["scope"] == "week":
            active = list(tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='plan' AND e.athlete_id=? AND COALESCE(json_extract(r.payload,'$.active'),1)=1 LIMIT 2", (athlete,)))
            if len(active) > 1:
                raise DomainError("not_ready", "Multiple current active plans require reconciliation")
            plan_id = active[0]["id"] if active else None
            no_active_plan = not active
        plan = tx.get("plan", plan_id) if plan_id else None
        if plan_id and (plan is None or plan["athlete_id"] != athlete):
            raise DomainError("not_found", "Plan not found")
        if plan and spec.get("plan_revision") is not None and spec["plan_revision"] != plan["revision"]:
            raise DomainError("stale_revision", "Plan changed; restart comparison")
        joins = " FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.athlete_id=? AND e.kind=?"
        args = [athlete, "session"]
        condition = ""
        if plan_id:
            condition = " AND json_extract(r.payload,'$.plan_id')=?"
            args.append(plan_id)
        elif no_active_plan:
            condition = " AND 0"
        if spec["scope"] == "plan":
            extent = tx.connection.execute("SELECT MIN(json_extract(r.payload,'$.date')),MAX(json_extract(r.payload,'$.date'))" + joins + condition, args).fetchone()
            if extent[0] is None:
                raise DomainError("not_ready", "Plan has no dated sessions")
            start, end = extent[0], extent[1]
        else:
            start, end = spec["from"], spec["through"]
        if not 0 <= (date.fromisoformat(end) - date.fromisoformat(start)).days < 366:
            raise DomainError("not_ready", "Full-plan date range exceeds bounded policy; use an explicit week scope")
        sessions = self._bounded(tx, "SELECT e.id,e.revision,r.payload" + joins + condition + " AND json_extract(r.payload,'$.date') BETWEEN ? AND ? ORDER BY e.id", (*args, start, end), MAX_SESSIONS, "session_limit")
        activities, excluded = self._load_activities(tx, athlete, zone, start, end)
        metric = spec["metric"]
        unit = {"km": "km", "m": "metres", "mi": "miles"}[spec["distance_unit"]] if metric == "distance" else "seconds" if metric == "duration" else "garmin_reported_load_unestablished_scale"
        divisor = {"km": 1000, "m": 1, "mi": 1609.344}[spec["distance_unit"]] if metric == "distance" else 1
        planned, recorded, confirmed, unmatched, outside_selection = [], [], [], [], []
        for row in sessions:
            payload = json.loads(row["payload"])
            planned.append({"date": payload["date"], "sport": _sport(payload), "quantity": planned_measure(payload, metric)})
        links = self.repository.active_links(tx, athlete, session_ids=[row["id"] for row in sessions]) if sessions else []
        if len(links) > MAX_RELATIONSHIPS:
            raise DomainError("not_ready", "Active links exceed bounded comparison")
        session_dates = {row["id"]: json.loads(row["payload"])["date"] for row in sessions}
        linked_ids = set()
        confirmed_sessions = set()
        for link in links:
            value = self._confirmed_link(tx, athlete, link, metric, spec["time_basis"])
            if value is None:
                continue
            linked_ids.add(link["activity_id"])
            confirmed_sessions.add(link["session_id"])
            confirmed.append({"date": session_dates[link["session_id"]], "sport": value["sport"], "quantity": value["quantity"], "overall_only": bool(value.get("parts"))})
            confirmed.extend({"date": session_dates[link["session_id"]], **part, "sport_only": True} for part in value.get("parts", []))
        completion_counts = {key: 0 for key in ("unconfirmed", "completed", "shortened", "modified", "skipped")}
        for row in sessions:
            event = self.repository.effective(tx, athlete, row["id"])
            event = event.get("payload", event) if event else {}
            completion = event.get("completion", "unconfirmed")
            completion_counts[completion] += 1
            if completion in {"completed", "shortened", "modified"} and row["id"] not in confirmed_sessions:
                confirmed_sessions.add(row["id"])
                confirmed.append({"date": session_dates[row["id"]], "sport": event.get("actual_sport") or _sport(json.loads(row["payload"])),
                                  "quantity": _quantity(basis="reported_completion_without_recorded_measure")})
        global_links = []
        activity_ids = list(activities)
        for offset in range(0, len(activity_ids), 2000):
            global_links.extend(self.repository.active_links(tx, athlete, activity_ids=activity_ids[offset:offset + 2000]))
        if len(global_links) > MAX_RELATIONSHIPS:
            raise DomainError("not_ready", "Global active links exceed bounded comparison")
        globally_linked = {link["activity_id"] for link in global_links}
        roots = self._recording_roots(tx, athlete, activities)
        for item in roots:
            rows = self._recording_rows(tx, athlete, item, metric, spec["time_basis"])
            recorded.extend(rows)
            family = {item["id"]} | {row["child_id"] for row in tx.connection.execute("SELECT child_id FROM activity_relationships WHERE parent_id=?", (item["id"],))}
            if not family & globally_linked:
                unmatched.extend(rows)
            elif not family & linked_ids:
                outside_selection.extend(rows)
        series = {"planned": planned, "recorded": recorded, "confirmed": confirmed, "unmatched": unmatched, "linked_outside_selection": outside_selection}
        def summarize(rows, sport=None):
            selected_sport = sport or spec["sport"]
            quantities = [dict(row["quantity"], value=row["quantity"]["value"] / divisor if row["quantity"]["value"] is not None else None,
                               known_subtotal=row["quantity"]["known_subtotal"] / divisor if row["quantity"]["known_subtotal"] is not None else None)
                          for row in rows if (selected_sport == "all" and not row.get("sport_only") or selected_sport != "all" and row["sport"] == selected_sport and not row.get("overall_only"))]
            return aggregate_measures(quantities, unit)
        buckets = []
        cursor = date.fromisoformat(start)
        while cursor.isoformat() <= end:
            begin = cursor if spec["grouping"] == "day" else cursor - timedelta(days=cursor.weekday())
            finish = begin if spec["grouping"] == "day" else begin + timedelta(days=6)
            buckets.append({"from": max(begin.isoformat(), start), "through": min(finish.isoformat(), end),
                            **{name: summarize([row for row in rows if begin.isoformat() <= row["date"] <= finish.isoformat()]) for name, rows in series.items()}})
            cursor = finish + timedelta(days=1)
        sports = sorted({row["sport"] for rows in series.values() for row in rows})
        revisions = tx.collection_vector(athlete, {"session", "plan", "profile", "activity", "detail", "outcome", "report"})
        result = {"schema_version": 1, "spec": spec, "range": {"from": start, "through": end}, "timezone": str(zone),
                  "watermark": digest(revisions), "revisions": revisions, "totals": {name: summarize(rows) for name, rows in series.items()},
                  "by_sport": {sport: {name: summarize(rows, sport) for name, rows in series.items()} for sport in sports if spec["sport"] in {"all", sport}},
                  "buckets": buckets, "counts": {"sessions": len(sessions), "recordings": len(activities), "workout_groups": len(roots), "confirmed_sessions": len(confirmed_sessions), "completion": completion_counts, "linked_recordings": len(linked_ids), "excluded_source_records": excluded},
                  "coverage": {"truncated": False, "unmatched_basis": "recordings_without_any_active_confirmed_link; outside-selection links separate", "date_basis": "aware activity start in athlete timezone, otherwise saved local date fallback; planned/confirmed use session date",
                               "planned_scope": "explicit_plan" if spec["scope"] == "plan" else "current_active_plan_no_historical_activation_inferred", "plan_id": plan_id,
                               "confirmed_basis": "immutable captured activity/detail reference; never current refresh substitution"},
                  "limitations": ["No recording never means skipped; confirmations do not invent recorded quantities", "Garmin load scale is unestablished; planned Garmin load is unavailable", "Cross-sport distance is not comparable training stress"]}
        if len(json.dumps(result, allow_nan=False).encode()) > MAX_RESPONSE_BYTES:
            raise DomainError("not_ready", "Comparison exceeds response bound; narrow range or choose weekly grouping")
        return result

    def confirmed_link_context(self, tx, principal, link):
        """Pinned, allocation-aware quantities in the caller's read snapshot.

        Effort is deliberately not scaled or copied from a parent recording.
        The service's pinned observation query owns measured HR/power context.
        """
        if not isinstance(principal, Principal) or principal.installation_id != self.database.installation_id:
            raise DomainError("forbidden", "Trusted scoped principal required")
        result = {"session_id": link["session_id"], "activity_id": link["activity_id"],
                  "activity_revision": link.get("activity_revision"),
                  "detail_set_id": link.get("detail_set_id") or link.get("captured_detail_set_id"),
                  "role": link["role"], "source_session_index": link.get("source_session_index"),
                  "basis": "immutable_confirmed_observation_and_explicit_allocation", "metrics": {}}
        for name, metric, time_basis, unit in (("distance_m", "distance", "elapsed", "metres"),
                                             ("elapsed_seconds", "duration", "elapsed", "seconds"),
                                             ("timer_seconds", "duration", "timer", "seconds"),
                                             ("moving_seconds", "duration", "moving", "seconds")):
            value = self._confirmed_link(tx, principal.athlete_id, link, metric, time_basis)
            if value is None:
                result["metrics"][name] = {**_quantity(basis="confirmed_observation_unavailable"), "unit": unit}
            else:
                result["sport"] = value["sport"]
                result["metrics"][name] = {**value["quantity"], "unit": unit}
        return result

    def _confirmed_link(self, tx, athlete, link, metric, time_basis):
        event = self.repository.effective(tx, athlete, link["session_id"])
        if not event or event.get("payload", event).get("completion") not in {"completed", "shortened", "modified"}:
            return None
        activity = tx.get("activity", link["activity_id"])
        if activity is None or activity["athlete_id"] != athlete or not trusted_activity(activity["payload"]):
            return None
        payload = None
        if link.get("activity_revision") is not None:
            row = tx.connection.execute("SELECT payload FROM revisions WHERE kind='activity' AND id=? AND revision=?", (activity["id"], link["activity_revision"])).fetchone()
            payload = json.loads(row["payload"]) if row else None
        detail = None
        detail_ref = link.get("detail_set_id") or link.get("captured_detail_set_id")
        if detail_ref:
            row = tx.connection.execute("SELECT d.metadata,d.account_id FROM detail_sets d JOIN ingest_accounts a USING(account_id) WHERE d.detail_set_id=? AND d.activity_id=? AND a.athlete_id=?", (detail_ref, activity["id"], athlete)).fetchone()
            detail = json.loads(row["metadata"]) if row else None
            if detail and not _detail_is_eligible(detail.get("source_identity"), activity["payload"], row["account_id"]):
                detail = None
            if detail is None and link["role"] != "whole":
                return {"sport": event.get("payload", event).get("actual_sport", _sport(payload or activity["payload"])),
                        "quantity": _quantity(basis="captured_detail_unavailable_or_source_excluded", diagnostics=("detail_source_or_reference_excluded",)), "parts": []}
        if payload is None and detail:
            row = tx.connection.execute("SELECT payload FROM revisions WHERE kind='activity' AND id=? AND revision=?", (activity["id"], detail["activity_observation_revision"])).fetchone()
            payload = json.loads(row["payload"]) if row else None
        sport = _sport(payload) if payload else event.get("payload", event).get("actual_sport", "other")
        quantity = (recorded_measure(payload, metric, time_basis) if payload and activity_is_eligible(payload)
                    else _quantity(basis="confirmation_measurements_unpinned_or_source_excluded"))
        if detail_ref and detail is None:
            quantity["diagnostics"].append("detail_source_or_reference_excluded")
        component = None
        if detail and link.get("source_session_index") is not None:
            for relation in detail.get("relationships", []):
                if relation.get("kind") in {"leg", "transition"} and relation.get("source_session_index") == link["source_session_index"]:
                    component = relation
                    mapped = {"distance_m": relation.get("distance_m"), "elapsed_duration_seconds": relation.get("duration_seconds"), "timer_duration_seconds": relation.get("timer_duration_seconds"), "source": (payload or {}).get("source")}
                    sport = relation.get("sport", "other")
                    quantity = recorded_measure(mapped, metric, time_basis)
                    quantity["basis"] = "recorded_immutable_component_" + time_basis if metric == "duration" else "recorded_immutable_component_distance"
                    break
        if link.get("source_session_index") is not None and component is None:
            quantity = _quantity(basis="captured_component_unavailable")
        if link["role"] == "shared" and (link.get("allocation_basis") == "unallocated_intent_association" or not link.get("allocation") and not link.get("elapsed_range")):
            return {"sport": sport, "quantity": _quantity(basis="shared_association_without_measured_allocation", sources=quantity.get("sources", [])), "parts": []}
        if link.get("elapsed_range"):
            interval = link["elapsed_range"]
            exact_component = (component is not None and component.get("start_elapsed_seconds") == interval["start_seconds"] and component.get("end_elapsed_seconds") == interval["end_seconds"])
            if not exact_component:
                quantity = (_quantity(interval["end_seconds"] - interval["start_seconds"], basis="explicit_elapsed_range_v1", sources=quantity.get("sources", []), derivation_bases=[quantity["basis"]])
                            if metric == "duration" and time_basis == "elapsed" else _quantity(basis="range_quantity_not_measured"))
        if link.get("allocation"):
            fraction = link["allocation"]["fraction"]
            quantity = (_quantity(quantity["value"] * fraction, basis="athlete_allocated_fraction_v1_derived_uncertain", sources=quantity.get("sources", []), derivation_bases=[quantity["basis"]])
                        if quantity["value"] is not None and metric != "garmin_load" else _quantity(basis="fraction_not_measured_or_load_not_allocatable"))
        parts = []
        if link["role"] == "whole" and detail and metric != "garmin_load":
            for relation in detail.get("relationships", []):
                if relation.get("kind") in {"leg", "transition"}:
                    mapped = {"distance_m": relation.get("distance_m"), "elapsed_duration_seconds": relation.get("duration_seconds"), "timer_duration_seconds": relation.get("timer_duration_seconds"), "source": (payload or {}).get("source")}
                    parts.append({"sport": relation.get("sport", "other"), "quantity": recorded_measure(mapped, metric, time_basis)})
            if parts and quantity["value"] is None:
                aggregate = aggregate_measures([part["quantity"] for part in parts], "canonical")
                complete = _partition_complete(detail, detail.get("relationships", [])) and aggregate["total"] is not None
                quantity = _quantity(aggregate["total"] if complete else None, subtotal=aggregate["known_subtotal"], complete=complete,
                                     basis="sum_captured_immutable_legs_and_transitions", diagnostics=() if complete else ("partition_coverage_incomplete",), sources=aggregate["sources"], derivation_bases=aggregate["bases"])
            if parts and not _partition_complete(detail, detail.get("relationships", [])):
                for part in parts:
                    part["quantity"]["value"] = None
                    part["quantity"]["complete"] = False
                    part["quantity"]["diagnostics"].append("partition_coverage_incomplete")
        return {"sport": sport, "quantity": quantity, "parts": parts}

    def _recording_rows(self, tx, athlete, item, metric, time_basis):
        base = {"date": item["date"], "sport": _sport(item["payload"]), "quantity": recorded_measure(item["payload"], metric, time_basis)}
        if metric == "garmin_load":
            return [base]  # no invented additive or fractional Garmin load
        details = tx.connection.execute("SELECT c.detail_set_id,d.account_id,json_extract(d.metadata,'$.metadata') AS metadata,json_extract(d.metadata,'$.source_identity') AS source_identity FROM current_detail_sets c JOIN detail_sets d USING(detail_set_id) JOIN ingest_accounts a ON a.account_id=d.account_id WHERE c.activity_id=? AND a.athlete_id=?", (item["id"], athlete)).fetchone()
        if details and not _detail_is_eligible(json.loads(details["source_identity"]) if details["source_identity"] else {}, item["payload"], details["account_id"]):
            base["quantity"]["diagnostics"].append("detail_source_excluded")
            details = None  # rejected detail cannot suppress independently trusted canonical children
        partitions = []
        if details:
            partitions = [json.loads(row["payload"]) for row in tx.connection.execute("SELECT payload FROM detail_relationships WHERE detail_set_id=? ORDER BY ordinal", (details["detail_set_id"],))]
        legs = [part for part in partitions if part.get("kind") in {"leg", "transition"}]
        children = []
        if not legs:
            child_ids = {row["child_id"] for row in tx.connection.execute("SELECT child_id FROM activity_relationships WHERE parent_id=? AND role IN ('leg','transition')", (item["id"],))}
            if len(child_ids) > 100:
                raise DomainError("not_ready", "Recording relationship bound exceeded")
            for child_id in child_ids:
                child = tx.get("activity", child_id)
                if child and child["athlete_id"] == athlete and trusted_activity(child["payload"]):
                    children.append({"date": item["date"], "sport": _sport(child["payload"]), "quantity": recorded_measure(child["payload"], metric, time_basis), "sport_only": True})
        else:
            for part in legs:
                payload = {"distance_m": part.get("distance_m"), "elapsed_duration_seconds": part.get("duration_seconds"), "timer_duration_seconds": part.get("timer_duration_seconds"), "source": item["payload"].get("source")}
                children.append({"date": item["date"], "sport": part.get("sport", "other"), "quantity": recorded_measure(payload, metric, time_basis), "sport_only": True})
        if not children:
            return [base]
        partition_complete = bool(details) and _partition_complete({"metadata": json.loads(details["metadata"]) if details["metadata"] else {}}, partitions)
        base["overall_only"] = True
        if base["quantity"]["value"] is None:
            measures = [child["quantity"] for child in children]
            known = [measure["known_subtotal"] for measure in measures if measure["known_subtotal"] is not None]
            complete = partition_complete and all(measure["complete"] for measure in measures)
            base["quantity"] = _quantity(sum(known) if known and complete else None, subtotal=sum(known) if known else None,
                                          complete=bool(known) and complete, basis="sum_known_recorded_legs_and_transitions",
                                          diagnostics=base["quantity"]["diagnostics"] + ([] if complete else ["partition_coverage_incomplete"]), sources={source for measure in measures for source in measure.get("sources", [])}, derivation_bases={measure["basis"] for measure in measures})
        if not partition_complete:
            for child in children:
                child["quantity"]["value"] = None
                child["quantity"]["complete"] = False
                child["quantity"]["diagnostics"].append("partition_coverage_incomplete")
        return [base, *children]
