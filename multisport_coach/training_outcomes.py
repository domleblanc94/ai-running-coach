"""Explicit athlete-reported completion and atomic schedule disposition commands."""
from copy import deepcopy
import json
from .domain import DomainError, require
from .training_contracts import normalize_confirmation, normalize_move, normalize_swap
from .storage import digest


class TrainingOutcomes:
    def __init__(self, service, repository):
        self.service, self.repository = service, repository

    def intent(self, tx, principal, session, revision=None):
        revision = session["revision"] if revision is None else revision
        row = tx.connection.execute("SELECT payload,content_hash FROM revisions WHERE kind='session' AND id=? AND revision=?", (session["id"], revision)).fetchone()
        require(row is not None, "Referenced immutable session intent is unavailable")
        return {"session_id": session["id"], "revision": revision, "payload": json.loads(row["payload"]), "content_hash": row["content_hash"]}

    def _session(self, tx, principal, payload, expected):
        session = self.service._owned(tx, principal, "session", payload["session_id"])
        key = f"session:{session['id']}"
        require(key in expected and expected[key] == payload["session_revision"], "Explicit session revision token is required")
        self.service._check(tx, principal, {key: payload["session_revision"]})
        if self.repository.has_reconciliation_issues(tx, principal.athlete_id, session_id=session["id"]):
            raise DomainError("not_ready", "Training history requires explicit reconciliation before changing its effective facts")
        head = self.repository.effective(tx, principal.athlete_id, session["id"])
        current = head["id"] if head else None
        if current != payload["expected_outcome_id"]:
            raise DomainError("stale_revision", "Effective outcome changed; reread before correcting", {"session_id": session["id"], "current_outcome_id": current})
        return session, head

    def _source_links(self, tx, principal, session, payload, expected, head):
        result = []
        for original in payload["links"]:
            link = deepcopy(original)
            activity = self.service._owned(tx, principal, "activity", link["activity_id"])
            if not self.service._trusted_activity(activity):
                raise DomainError("not_found", "Activity is unavailable for confirmed coaching evidence; inspect labelled source audit")
            comparable = {key: value for key, value in link.items() if key in {"activity_id", "role", "exclusive", "detail_set_id", "source_session_index", "elapsed_range", "allocation"}}
            unchanged = any({key: value for key, value in old.items() if key in comparable or key in {"activity_id", "role", "exclusive", "detail_set_id", "source_session_index", "elapsed_range", "allocation"}} == comparable for old in head.get("links", [])) if head else False
            if not unchanged or payload.get("refresh_observations"):
                require(expected.get(f"activity:{activity['id']}") == activity["revision"], "New/refreshed observation requires its current activity revision token")
            actual_sport = activity["payload"].get("sport")
            if link.get("detail_set_id"):
                row = tx.connection.execute("SELECT d.metadata,d.activity_id FROM detail_sets d JOIN ingest_accounts a USING(account_id) WHERE d.detail_set_id=? AND a.athlete_id=?", (link["detail_set_id"], principal.athlete_id)).fetchone()
                require(row is not None and row["activity_id"] == activity["id"], "Detail component does not belong to linked activity")
                metadata = json.loads(row["metadata"])
                require(self.service._trusted_activity({"payload": metadata["source_identity"]}), "Detail provenance is not eligible")
                component = None
                if link.get("source_session_index") is not None:
                    matches = [item for item in metadata.get("relationships", []) if item.get("source_session_index") == link["source_session_index"] and item.get("kind") in {"leg", "transition"}]
                    require(len(matches) == 1, "Recorded source session component is unavailable or ambiguous")
                    component = matches[0]
                    actual_sport = component.get("sport")
                    start, end = component.get("start_elapsed_seconds"), component.get("end_elapsed_seconds")
                    if start is not None and end is not None and end > start:
                        if link.get("elapsed_range"):
                            require(start <= link["elapsed_range"]["start_seconds"] < link["elapsed_range"]["end_seconds"] <= end, "Elapsed range belongs outside the named source component")
                        elif link["role"] == "component":
                            link["elapsed_range"] = {"start_seconds": start, "end_seconds": end}
                    elif link["exclusive"]:
                        require(False, "Unknown component boundaries cannot assert verified exclusive nonoverlap")
                if link.get("elapsed_range") and component is None:
                    bounds = tx.connection.execute("SELECT MIN(elapsed_seconds),MAX(elapsed_seconds) FROM detail_samples WHERE detail_set_id=?", (link["detail_set_id"],)).fetchone()
                    require(bounds[0] is not None and bounds[0] <= link["elapsed_range"]["start_seconds"] < link["elapsed_range"]["end_seconds"] <= bounds[1], "Elapsed range exceeds immutable observed sample coverage")
            association_only = link["role"] == "shared" and not link.get("allocation") and not link.get("elapsed_range")
            if actual_sport and actual_sport != session["payload"]["sport"] and session["payload"]["sport"] != "triathlon" and not association_only:
                require(payload["completion"] == "modified" and payload.get("actual_sport") == actual_sport, "Cross-sport actual evidence needs an explicit modified outcome and actual sport label")
            result.append(link)
        return result

    def _event(self, tx, principal, payload, session, head, *, after=None, disposition=None, group_id=None):
        before = self.intent(tx, principal, session)
        current = after or before
        completion = payload.get("completion", head["completion"] if head else "unconfirmed")
        original = deepcopy(head["original_intent"]) if head else self.intent(tx, principal, session, 1)
        profiles = tx.list("profile", principal.athlete_id, limit=1)
        return {"schema_version": 1, "session_id": session["id"], "completion": completion, "disposition": disposition or (head["disposition"] if head else "scheduled"), "links": payload.get("links", []), "activity_ids": sorted({link["activity_id"] for link in payload.get("links", [])}), "report_ids": payload.get("report_ids", []), "experienced_date": payload["experienced_date"], "actual_sport": payload.get("actual_sport"), "supersedes_id": payload["expected_outcome_id"], "actor": principal.actor_id, "actor_role": principal.role, "recorded_at": self.service.clock(), "timezone": profiles[0]["payload"]["timezone"] if profiles else "UTC", "original_intent": original, "before_intent": before, "intent_at_event": current, "confirmation_intent": (deepcopy(head["confirmation_intent"]) if head and head.get("completion") != "unconfirmed" and head.get("confirmation_intent") is not None else current) if completion != "unconfirmed" else None, "after_intent": after, "group_id": group_id, "comment": payload.get("comment"), "correction_reason": payload.get("correction_reason"), "refresh_observations": payload.get("refresh_observations", False)}

    def confirm(self, tx, principal, payload, expected):
        payload = normalize_confirmation(payload)
        session, head = self._session(tx, principal, payload, expected)
        if payload["experienced_date"] is not None:
            require(payload["experienced_date"] <= self.service._today(tx, principal), "Reported experience cannot be a future assertion")
        if payload.get("actual_sport") is not None and payload["completion"] != "modified":
            require(payload["actual_sport"] == session["payload"]["sport"], "Changed actual sport requires modified completion")
        payload["links"] = self._source_links(tx, principal, session, payload, expected, head)
        for report_id in payload["report_ids"]:
            report = self.service._owned(tx, principal, "report", report_id)
            current_report = self.repository.effective_report(tx, principal.athlete_id, report_id)
            if current_report is None or current_report["id"] != report_id:
                raise DomainError("stale_revision", "Reported feedback was corrected; reread its current head")
            require(expected.get(f"report:{report_id}") == report["revision"], "Confirmed report reference requires its current revision token")
            require(report["payload"].get("session_id") in {None, session["id"]}, "Linked report belongs to a different session")
            require(report["payload"].get("activity_id") is None or report["payload"]["activity_id"] in {item["activity_id"] for item in payload["links"]}, "Linked report activity differs from confirmed evidence")
        event = self._event(tx, principal, payload, session, head)
        return self.repository.append(tx, principal.athlete_id, payload["id"], event, payload["expected_outcome_id"])

    def _movable(self, tx, principal, payload, expected):
        session, head = self._session(tx, principal, payload, expected)
        require(session["payload"]["date"] == payload["from_date"], "Move source date differs from current intended date")
        today = self.service._today(tx, principal)
        require(payload["from_date"] >= today and payload["to_date"] >= today, "Historical intent cannot be rescheduled")
        plan = self.service._owned(tx, principal, "plan", session["payload"]["plan_id"])
        require(plan["payload"].get("active", True), "Archived plan intent is read-only for schedule disposition")
        require(head is None or head["completion"] == "unconfirmed", "Performed/skipped intent requires explicit correction before a future move")
        return session, head

    def move(self, tx, principal, payload, expected):
        payload = normalize_move(payload)
        session, head = self._movable(tx, principal, payload, expected)
        moved = tx.put("session", session["id"], principal.athlete_id, dict(session["payload"], date=payload["to_date"]), session["revision"])
        self.service._validate_schedule(tx, principal, {session["id"]})
        event = self._event(tx, principal, payload, session, head, after=self.intent(tx, principal, moved), disposition="moved", group_id=payload["id"])
        return self.repository.append(tx, principal.athlete_id, payload["id"], event, payload["expected_outcome_id"])

    def swap(self, tx, principal, payload, expected):
        payload = normalize_swap(payload)
        sessions = [self._movable(tx, principal, payload[side], expected) for side in ("left", "right")]
        moved = []
        for (session, head), side in zip(sessions, ("left", "right")):
            moved.append(tx.put("session", session["id"], principal.athlete_id, dict(session["payload"], date=payload[side]["to_date"]), session["revision"]))
        # Validate only the final combined state, never an intermediate half swap.
        self.service._validate_schedule(tx, principal, {session["id"] for session, _ in sessions})
        events = []
        for (session, head), updated, side in zip(sessions, moved, ("left", "right")):
            details = dict(payload[side], experienced_date=payload["experienced_date"], comment=payload.get("comment"), correction_reason=payload.get("correction_reason"))
            event = self._event(tx, principal, details, session, head, after=self.intent(tx, principal, updated), disposition="swapped", group_id=payload["id"])
            event_id = "swap-event-" + digest([payload["id"], side])[:40]
            events.append(self.repository.append(tx, principal.athlete_id, event_id, event, payload[side]["expected_outcome_id"]))
        return {"group_id": payload["id"], "events": events}
