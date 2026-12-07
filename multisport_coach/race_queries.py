"""Saved race workspace and bounded private profile reads; no refresh or model."""
from training_phases import phase_for_date
from .domain import DomainError, require, text
from .storage import StorageError


class RaceQueries:
    def __init__(self, service):
        self.service, self.repository = service, service._race_repo()

    def run(self, operation, principal, *, event_id=None, course_version_id=None, job_id=None, limit=100, cursor=None, include_geometry=False):
        require(type(include_geometry) is bool and (not include_geometry or principal.role == "human"), "Private map geometry requires a human host")
        require(type(limit) is int and 1 <= limit <= 200, "Race page limit must be 1..200")
        with self.service.database.read() as tx:
            if operation == "elevation_job":
                text(job_id, "elevation job ID", 128)
                value = self.repository.get_elevation_job(tx, principal.athlete_id, job_id)
            elif operation == "course_profile":
                text(course_version_id, "course version", 128)
                require(cursor is None or (type(cursor) is int and cursor >= 0), "Invalid profile cursor")
                version = self.repository.get_course_version(tx, principal.athlete_id, course_version_id)
                points, start = version.pop("route")["points"], cursor or 0
                require(start <= len(points), "Invalid profile cursor")
                page = points[start:start+limit]
                if not include_geometry:
                    page = [{key: value for key, value in point.items() if key in {"distance_m", "elevation_m", "segment"}} for point in page]
                value = dict(version, items=page, cursor=start+limit if start+limit < len(points) else None, total=len(points), privacy="Private course geometry; never model context")
            else:
                text(event_id, "event ID", 128)
                event = self.service._owned(tx, principal, "event", event_id)
                try:
                    course = self.repository.selected_course(tx, principal.athlete_id, event_id)
                    availability = "ready" if course else "missing"
                except StorageError as error:
                    course, availability = None, error.code
                def event_rows(kind, maximum):
                    identities = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind=? AND e.athlete_id=? AND json_extract(r.payload,'$.event_id')=? ORDER BY e.id LIMIT ?", (kind, principal.athlete_id, event_id, maximum+1))]
                    require(len(identities) <= maximum, "Race scope exceeds bounded workspace")
                    return [tx.get(kind, identity) for identity in identities]
                goals = event_rows("goal", 100)
                plan_rows = tx.list("plan", principal.athlete_id, limit=101)
                require(len(plan_rows) <= 100, "Plan scope exceeds bounded workspace; reconcile archived plans")
                plans = [row for row in plan_rows if set(row["payload"]["goal_ids"]) & {goal["id"] for goal in goals}]
                session_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.event_id')=? ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT 1001", (principal.athlete_id, event_id))]
                require(len(session_ids) <= 1000, "Race session scope exceeds bounded workspace; select a narrower plan")
                sessions = [tx.get("session", identity) for identity in session_ids]
                strategies = [dict(row, current_course=bool(course and row["payload"]["course_version_id"] == course["version_id"])) for row in event_rows("strategy", 100)]
                for strategy in strategies:
                    dependencies = strategy["payload"].get("evidence_dependencies")
                    try:
                        require(dependencies is not None, "Missing strategy evidence authority")
                        self.service._check(tx, principal, dependencies)
                        strategy["evidence_current"] = strategy["current_course"]
                    except DomainError:
                        strategy["evidence_current"] = False
                    strategy["availability"] = "current" if strategy["evidence_current"] else "stale"
                elevation_job = None
                if course:
                    active_job = tx.connection.execute("SELECT job_id FROM race_elevation_jobs WHERE athlete_id=? AND version_id=? AND state IN ('pending','running','retryable') AND (deadline IS NULL OR deadline>?) AND (json_extract(checkpoint,'$.deadline') IS NULL OR json_extract(checkpoint,'$.deadline')>?) ORDER BY rowid DESC LIMIT 1", (principal.athlete_id, course['version_id'], self.service._coaching_now(), self.service._coaching_now())).fetchone()
                    if active_job:
                        saved_job = self.repository.get_elevation_job(tx, principal.athlete_id, active_job['job_id'])
                        elevation_job = {key: saved_job[key] for key in ('job_id', 'version_id', 'state')}
                today = self.service._today(tx, principal)
                value = {"event": event, "course": course, "course_availability": availability, "elevation_job": elevation_job, "goals": goals, "plans": plans, "sessions": sessions, "strategies": strategies, "current_phases": [{"plan_id": row["id"], "phase": phase_for_date(row["payload"], today)} for row in plans], "perspective": "retrospective_recovery" if event["payload"]["date"] < today else "preparation_execution", "outcome_targets": event["payload"].get("outcome_targets", {"A": None, "B": None, "C": None}), "blank_targets_mean": "finish"}
            return self.service._bounded({"ok": True, "status": "read", "value": value, "revisions": self.service._vector(tx, principal), "as_of": self.service.clock(), "warnings": []})
