"""Transport-neutral race commands; binary uploads never enter command envelopes."""
from datetime import datetime
from .domain import Principal, fields, require, text
from .storage import digest, StorageError
from .race_course import parse_course, course_summary


class RaceService:
    def __init__(self, service):
        self.service = service
        self.repository = service._race_repo()

    def upload(self, principal, data):
        require(isinstance(principal, Principal) and principal.installation_id == self.service.database.installation_id and principal.role == "human", "Authenticated human upload required")
        require(isinstance(data, bytes) and 0 < len(data) <= 5 * 1024 * 1024, "GPX upload must be bounded to 5 MiB")
        parse_course(data)  # Reject malformed XML before publication.
        artifact = self.repository.artifacts.put(principal.athlete_id, data, "application/gpx+xml")
        with self.service.database.transaction(self.service.lease) as tx:
            self.repository.register_artifact(tx, principal.athlete_id, artifact)
        return dict(artifact_id=artifact["sha256"], **artifact)

    def dispatch(self, tx, principal, operation, payload, expected):
        if operation == "import_course":
            fields(payload, {"event_id", "artifact_id", "course_id"}, {"event_id", "artifact_id", "course_id"})
            for value in payload.values():
                text(value, "race reference", 128)
            event = self.service._owned(tx, principal, "event", payload["event_id"])
            require(event["payload"]["sport"] == "running", "Course import supports running/trail events")
            require(f"event:{event['id']}" in expected and f"course:{payload['course_id']}" in expected, "Import requires event and course revision tokens")
            artifact = tx.connection.execute("SELECT * FROM race_artifacts WHERE athlete_id=? AND sha256=?", (principal.athlete_id, payload["artifact_id"])).fetchone()
            if artifact is None:
                raise StorageError("not_found")
            route = parse_course(self.repository.artifacts.read(principal.athlete_id, payload["artifact_id"]))
            summary = course_summary(route)
            version_id = "course-version-" + digest([principal.athlete_id, event["id"], payload["course_id"], route["route_hash"], payload["artifact_id"], summary])[:40]
            version = self.repository.add_course_version(tx, principal.athlete_id, event["id"], payload["course_id"], version_id, route, summary, original_artifact=dict(artifact), expected_revision=expected[f"course:{payload['course_id']}"])
            # Logical event/course association is an explicit athlete command.
            if event["payload"].get("course_id") != payload["course_id"]:
                tx.put("event", event["id"], principal.athlete_id, dict(event["payload"], course_id=payload["course_id"]), event["revision"])
            job = None
            if summary["missing_elevation_points"]:
                job = self.repository.request_elevation(tx, principal.athlete_id, version_id, "elevation-" + digest([principal.athlete_id, version_id])[:40])
            version.pop("route", None)
            return {"course": version, "elevation_job": job, "limitations": summary.get("warnings", [])}
        fields(payload, {"course_version_id", "job_id"}, {"course_version_id", "job_id"})
        for value in payload.values():
            text(value, "race reference", 128)
        version = self.repository.get_course_version(tx, principal.athlete_id, payload["course_version_id"], include_route=False)
        require(f"course:{version['course_id']}" in expected, "Elevation requires the selected course revision")
        return self.repository.request_elevation(tx, principal.athlete_id, payload["course_version_id"], payload["job_id"])

    def export(self, principal, version_id, *, format="gpx", strategy_id=None):
        require(isinstance(principal, Principal) and principal.installation_id == self.service.database.installation_id and principal.role == "human", "Authenticated human export required")
        from .export_service import export_course
        with self.service.database.read() as tx:
            version = self.repository.get_course_version(tx, principal.athlete_id, version_id)
            scenario = None
            if strategy_id:
                strategy = self.service._owned(tx, principal, "strategy", strategy_id)["payload"]
                require(strategy.get("evidence_dependencies") is not None, "Strategy evidence authority is unavailable; review before timed export")
                self.service._check(tx, principal, strategy["evidence_dependencies"])
                require(strategy["course_version_id"] == version_id, "Export strategy belongs to another course version")
                selected = self.repository.selected_course(tx, principal.athlete_id, version["event_id"])
                require(selected and selected["version_id"] == version_id, "Stale course strategy cannot export timing")
                scenario = next(item for item in strategy["strategies"] if item["id"] == strategy["chosen_scenario"])
            result = export_course(version["route"], format, created_at=datetime.fromisoformat(self.service.clock()), strategy=scenario)
        artifact = self.repository.artifacts.put(principal.athlete_id, result.pop("data"), result["media_type"])
        with self.service.database.transaction(self.service.lease) as tx:
            self.repository.register_artifact(tx, principal.athlete_id, artifact)
        return dict(result, artifact_id=artifact["sha256"])
