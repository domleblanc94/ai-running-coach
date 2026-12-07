"""Synthetic M6 integration through the one canonical M4 ledger and Apply."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch
import test_m4_review_worker as fixture
from multisport_coach.domain import DomainError, validate
from multisport_coach.coaching_contracts import seal_snapshot
from multisport_coach.race_service import RaceService


def gpx(*, missing=False, padding=0):
    points = "".join(f'<trkpt lat="50" lon="{index * .003}">{"" if missing else "<ele>20</ele>"}</trkpt>' for index in range(40))
    return ('<gpx><metadata><desc>' + 'x' * padding + '</desc></metadata><trk><trkseg>' + points + '</trkseg></trk></gpx>').encode()


class RaceIntegrationTests(unittest.TestCase):
    setUp = fixture.ReviewWorkerTests.setUp

    def prepare(self, *, missing=False, past=False):
        today = datetime.fromtimestamp(self.now, timezone.utc).date()
        self.today = today.isoformat()
        self.event_day = (today + timedelta(days=-2 if past else 21)).isoformat()
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put("event", "race", self.principal.athlete_id, validate("event", {"sport": "running", "date": self.event_day}), 0)
            goal = tx.get("goal", "goal-fictional")
            tx.put("goal", goal["id"], self.principal.athlete_id, dict(goal["payload"], event_id="race"), goal["revision"])
            tx.put("plan", "active", self.principal.athlete_id, {"title": "One shared plan", "active": True, "goal_ids": ["goal-fictional"], "dependencies": {}, "phases": [{"start_date": (today-timedelta(days=10)).isoformat(), "end_date": self.today, "name": "Historical", "purpose": "Recorded meaning"}]}, 0)
        artifact = self.service.upload_course(self.principal, gpx(missing=missing, padding=140000))
        expected = self.revisions()
        expected.update({"event:race": 1, "course:course": 0})
        imported = self.command("import_course", {"event_id": "race", "course_id": "course", "artifact_id": artifact["artifact_id"]}, expected=expected)
        self.assertTrue(imported["ok"], imported)
        self.course = imported["value"]["course"]
        self.service.configure_coaching(repository=self.repo, provider_identity=self.provider.configuration.identity, token_counter=lambda value: len(value.encode()), estimator_version="synthetic-byte-bound-1", run_id="m6-run")
        return imported

    def revisions(self):
        return self.service.query("context", self.principal)["revisions"]

    def command(self, operation, payload, *, expected=None):
        counter = getattr(self, "counter", 0) + 1
        self.counter = counter
        return self.service.execute(operation, {"api_version": 1, "request_id": f"race-command-{counter}", "expected_revisions": expected if expected is not None else self.revisions(), "payload": payload}, self.principal)

    def test_saved_retry_authority_excludes_terminal_and_expired_jobs_without_mutation(self):
        imported = self.prepare(missing=True)
        job_id = imported['value']['elevation_job']['job_id']
        def saved():
            return self.service.query('race_workspace', self.principal, event_id='race')['value']['elevation_job']
        self.assertEqual(saved()['job_id'], job_id)
        repo = self.service._race_repo()
        with self.db.transaction(self.lease, now=self.now) as tx:
            repo.update_elevation_job(tx, self.principal.athlete_id, job_id, state='partial')
        self.assertIsNone(saved())
        with self.db.transaction(self.lease, now=self.now) as tx:
            repo.request_elevation(tx, self.principal.athlete_id, self.course['version_id'], 'expired-table', deadline=self.now-1)
            repo.request_elevation(tx, self.principal.athlete_id, self.course['version_id'], 'expired-checkpoint')
            job = repo.get_elevation_job(tx, self.principal.athlete_id, 'expired-checkpoint')
            checkpoint = dict(job['checkpoint'], deadline=self.now-1)
            repo.update_elevation_job(tx, self.principal.athlete_id, 'expired-checkpoint', state='retryable', checkpoint=checkpoint)
        self.assertIsNone(saved())
        with self.db.read() as tx:
            self.assertEqual(repo.get_elevation_job(tx, self.principal.athlete_id, 'expired-checkpoint')['state'], 'retryable')
        with self.db.transaction(self.lease, now=self.now) as tx:
            repo.request_elevation(tx, self.principal.athlete_id, self.course['version_id'], 'fresh-retry', deadline=self.now+60)
        self.assertEqual(saved()['job_id'], 'fresh-retry')

    def candidate(self, *, numerical=False):
        sections = self.course["summary"]["sections"]
        pickup = next(section["start_m"] for section in sections if section["start_m"] >= self.course["summary"]["distance_m"] / 2)
        strategies = [{"id": identifier, "title": identifier, "rationale": "Controlled opening", "conditions": ["Continue only if coping well, otherwise retain conservative effort; never make up lost time"], "pickup_after_m": None if identifier == "conservative" else pickup, "sections": [{"section_id": section["id"], "seconds_low": 100 if numerical else None, "seconds_high": 150 if numerical else None, "effort": "Conversational", "guidance": "Keep controlled effort"} for section in sections]} for identifier in ("conservative", "ambitious")]
        data = {"event_id": "race", "course_version_id": self.course["version_id"], "plan_id": "active", "chosen_scenario": "conservative", "summary": "Finish-oriented conditional guidance", "fitness": {"confidence": "low", "evidence": ["Synthetic captured evidence"], "limitations": ["No timed running predictor established"]}, "strategies": strategies}
        return {"schema_version": 2, "summary": "One integrated preparation proposal", "trajectory": "insufficient_evidence", "uncertainties": ["Terrain and tolerance unknown"], "rationale": ["Shared goal and availability"], "changes": [{"kind": "plan", "id": "active", "data": {"title": "One shared plan", "goal_ids": ["goal-fictional"], "phases": [{"start_date": self.today, "end_date": self.event_day, "name": "Preparation", "purpose": "Race rehearsal and taper"}]}}, {"kind": "session", "id": "rehearsal", "data": {"plan_id": "active", "sport": "running", "date": self.today, "duration_minutes": 30, "instructions": "Easy conversational rehearsal", "event_id": "race", "goal_id": "goal-fictional", "purpose": "rehearsal"}}, {"kind": "strategy", "id": "strategy", "data": data}]}

    def run_candidate(self, candidate):
        admitted = self.command("request_review", {"operation": "race_review", "event_id": "race", "question": "Prepare within shared availability"})
        self.assertTrue(admitted["ok"], admitted)
        self.transport.response = fixture.Response(candidate)
        return self.worker.process(self.principal, admitted["value"]["job_id"]), admitted["value"]

    def test_integrated_pending_apply_provenance_and_stale_timing_export(self):
        self.prepare()
        result, job = self.run_candidate(self.candidate())
        self.assertEqual(result["status"], "validated", result)
        with self.db.read() as tx:
            self.assertIsNone(tx.get("session", "rehearsal"))
            self.assertIsNone(tx.get("strategy", "strategy"))
            snapshot = self.repo.get_snapshot(tx, self.principal.athlete_id, job["snapshot_id"])
            self.assertNotIn('"lat"', json.dumps(snapshot))
            proposal = tx.get("proposal", result["proposal_id"])
            expected = dict(proposal["payload"]["dependencies"], **{f"proposal:{proposal['id']}": proposal["revision"]})
        applied = self.command("apply_proposal", {"proposal_id": proposal["id"]}, expected=expected)
        self.assertTrue(applied["ok"], applied)
        workspace = self.service.query("race_workspace", self.principal, event_id="race")["value"]
        self.assertEqual(workspace["outcome_targets"], {"A": None, "B": None, "C": None})
        self.assertEqual(workspace["strategies"][0]["availability"], "current")
        strategy = workspace["strategies"][0]["payload"]
        self.assertEqual(strategy["source_snapshot_id"], job["snapshot_id"])
        self.assertEqual(workspace["plans"][0]["payload"]["phases"][0]["purpose"], "Recorded meaning")
        exported = self.service.export_course(self.principal, self.course["version_id"])
        self.assertEqual(exported["format"], "gpx")
        with self.db.transaction(self.lease, now=self.now) as tx:
            event = tx.get("event", "race")
            tx.put("event", "race", self.principal.athlete_id, dict(event["payload"], distance_m=12345), event["revision"])
        self.assertEqual(self.service.query("race_workspace", self.principal, event_id="race")["value"]["strategies"][0]["availability"], "stale")
        with self.assertRaises(DomainError):
            self.service.export_course(self.principal, self.course["version_id"], format="fit", strategy_id="strategy")
        self.assertEqual(len(self.transport.calls), 1)

    def test_invalid_scenarios_do_not_partly_apply_and_no_timed_running_invention(self):
        self.prepare(missing=True)
        candidate = self.candidate(numerical=True)
        result, _ = self.run_candidate(candidate)
        self.assertEqual(result["status"], "invalid", result)
        with self.db.read() as tx:
            self.assertIsNone(tx.get("session", "rehearsal"))
            self.assertIsNone(tx.get("strategy", "strategy"))
            self.assertEqual(tx.get("plan", "active")["revision"], 1)
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM race_elevation_jobs").fetchone()[0], 1)

    def test_stale_queued_policy_and_changed_course_cost_zero(self):
        self.prepare()
        admitted = self.command("request_review", {"operation": "race_review", "event_id": "race", "question": "Prepare"})["value"]
        with self.db.transaction(self.lease, now=self.now) as tx:
            event = tx.get("event", "race")
            tx.put("event", "race", self.principal.athlete_id, dict(event["payload"], distance_m=54321), event["revision"])
        self.transport.response = fixture.Response(self.candidate())
        result = self.worker.process(self.principal, admitted["job_id"])
        self.assertEqual(result["status"], "stale_revision", result)
        self.assertEqual(self.transport.calls, [])
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)

    def test_upload_auth_before_artifact_write_and_private_page_bounds(self):
        self.prepare()
        for principal in (replace(self.principal, role="mcp"), replace(self.principal, installation_id="other"), None):
            with self.assertRaises(DomainError), patch.object(self.service._race_repo().artifacts.__class__, "put", side_effect=AssertionError("No unauthorized write")):
                RaceService(self.service).upload(principal, gpx())
        page = self.service.query("course_profile", self.principal, course_version_id=self.course["version_id"], limit=3)
        self.assertEqual(len(page["value"]["items"]), 3)
        self.assertEqual(page["value"]["cursor"], 3)
        self.assertEqual(self.transport.calls, [])

    def test_past_race_is_retrospective_and_execution_strategy_rejected(self):
        self.prepare(past=True)
        self.assertEqual(self.service.query("race_workspace", self.principal, event_id="race")["value"]["perspective"], "retrospective_recovery")
        candidate = self.candidate()
        candidate["changes"] = [candidate["changes"][-1]]
        result, _ = self.run_candidate(candidate)
        self.assertEqual(result["status"], "invalid", result)


    def apply_candidate(self):
        result, job = self.run_candidate(self.candidate())
        self.assertEqual(result["status"], "validated", result)
        with self.db.read() as tx:
            proposal = tx.get("proposal", result["proposal_id"])
        expected = dict(proposal["payload"]["dependencies"], **{f"proposal:{proposal['id']}": proposal["revision"]})
        applied = self.command("apply_proposal", {"proposal_id": proposal["id"]}, expected=expected)
        self.assertTrue(applied["ok"], applied)
        return result, job

    def test_generic_strategy_authority_bypass_rejected_human_and_mcp(self):
        self.prepare()
        candidate = self.candidate()
        strategy = candidate["changes"][-1]
        strategy["data"].update(source_snapshot_id="forged", source_attempt_id="forged", evidence_dependencies={})
        expected = self.revisions()
        expected["strategy:strategy"] = 0
        self.assertEqual(self.command("upsert", strategy, expected=expected)["status"], "forbidden")
        for principal in (self.principal, replace(self.principal, role="mcp")):
            payload = {"id": "bypass", "summary": "Forged strategy", "changes": candidate["changes"]}
            envelope = {"api_version": 1, "request_id": "bypass-"+principal.role, "expected_revisions": expected, "payload": payload}
            rejected = self.service.execute("submit_proposal", envelope, principal)
            self.assertEqual(rejected["status"], "forbidden")
        with self.db.read() as tx:
            self.assertIsNone(tx.get("strategy", "strategy"))
            self.assertIsNone(tx.get("session", "rehearsal"))
            self.assertEqual(tx.get("plan", "active")["revision"], 1)

    def test_geometry_opt_in_human_only_and_mcp_export_denial(self):
        self.prepare()
        plain = self.service.query("course_profile", self.principal, course_version_id=self.course["version_id"], limit=2)["value"]["items"]
        self.assertFalse(any("lat" in row or "lon" in row for row in plain))
        geometry = self.service.query("course_profile", self.principal, course_version_id=self.course["version_id"], limit=2, include_geometry=True)["value"]["items"]
        self.assertIn("lat", geometry[0])
        mcp = replace(self.principal, role="mcp")
        with self.assertRaises(DomainError):
            self.service.query("course_profile", mcp, course_version_id=self.course["version_id"], include_geometry=True)
        with self.assertRaises(DomainError):
            self.service.export_course(mcp, self.course["version_id"])
        with self.assertRaises(DomainError):
            self.service.download_course_artifact(mcp, self.course["route_artifact_hash"])

    def test_later_plan_or_session_edits_stale_post_apply_authority(self):
        for kind, entity_id in (("plan", "active"), ("session", "rehearsal")):
            with self.subTest(kind=kind):
                if not hasattr(self, "course"):
                    self.prepare()
                self.apply_candidate()
                current = self.service.query("race_workspace", self.principal, event_id="race")["value"]["strategies"][0]
                self.assertEqual(current["availability"], "current")
                with self.db.transaction(self.lease, now=self.now) as tx:
                    row = tx.get(kind, entity_id)
                    changed = dict(row["payload"], **({"title": "Explicit plan correction"} if kind == "plan" else {"instructions": "Explicit session correction"}))
                    tx.put(kind, entity_id, self.principal.athlete_id, changed, row["revision"])
                self.assertEqual(self.service.query("race_workspace", self.principal, event_id="race")["value"]["strategies"][0]["availability"], "stale")
                with self.assertRaises(DomainError):
                    self.service.export_course(self.principal, self.course["version_id"], format="fit", strategy_id="strategy")
                # Re-review uses next fresh request and the same single active plan.

    def test_historical_phase_rewrite_rejected_and_omission_preserved(self):
        self.prepare()
        with self.db.read() as tx:
            plan = tx.get("plan", "active")
        expected = dict(self.revisions(), **{"plan:active": plan["revision"]})
        changed = deepcopy(plan["payload"])
        changed["phases"][0]["purpose"] = "Rewritten history"
        rejected = self.command("upsert", {"kind": "plan", "id": "active", "data": changed}, expected=expected)
        self.assertFalse(rejected["ok"], rejected)
        changed = deepcopy(plan["payload"])
        changed.pop("phases")
        # Canonical dependencies are required for any human plan update.
        changed["dependencies"] = self.revisions()
        updated = self.command("upsert", {"kind": "plan", "id": "active", "data": changed}, expected=expected)
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(updated["value"]["payload"]["phases"], plan["payload"]["phases"])


    def test_daily_training_review_captures_active_goal_races_without_geometry(self):
        self.prepare()
        mandatory = []
        for mode in ("advanced", "low_token"):
            snapshot = self.service.evidence_compiler.compile(self.principal, "Review my training", provider_identity=self.provider.configuration.identity, mode=mode)
            races = snapshot["mandatory"]["races"]
            self.assertEqual(len(races), 1)
            self.assertEqual(races[0]["event"]["id"], "race")
            self.assertEqual(races[0]["course"]["version_id"], self.course["version_id"])
            self.assertEqual(races[0]["outcome_targets"], {"A": None, "B": None, "C": None})
            self.assertNotIn('"lat"', json.dumps(races))
            mandatory.append(races)
        self.assertEqual(*mandatory)
        admitted = self.command("request_review", {"question": "Review daily training across all active goals"})
        self.assertTrue(admitted["ok"], admitted)
        self.transport.response = fixture.Response(self.candidate())
        result = self.worker.process(self.principal, admitted["value"]["job_id"])
        self.assertEqual(result["status"], "validated", result)
        self.assertEqual(len(self.transport.calls), 1)
