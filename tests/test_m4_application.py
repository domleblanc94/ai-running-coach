"""M4 facts/evidence/application contracts; all data and provider calls are synthetic."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import unittest
import test_m4_review_worker as worker_fixtures
Response, review = worker_fixtures.Response, worker_fixtures.review
from multisport_coach.adapters import MCPAdapter
from multisport_coach.coaching_contracts import ModePolicy, canonical, validate_snapshot
from multisport_coach.domain import DomainError, validate
from multisport_coach.profile_contracts import new_profile, preview_legacy_profile, availability_capacity
from multisport_coach.projections import _files
from multisport_coach.storage.ingestion_repository import IngestionRepository


def observation(value=None, *, status="unknown", unit=None, basis=None):
    result = {"status": status, "value": value, "unit": unit, "provenance": {"source": "explicit_synthetic_report"}}
    if basis:
        result["basis"] = basis
    return result


class FactContracts(unittest.TestCase):
    def test_optional_learning_preferences_and_intake_basis(self):
        profile = new_profile("UTC")
        profile["baseline_learning"] = {"requested": True, "learn_hr_zones": True, "assessment_state": "provisional", "notes": "Observe baseline; no configured physiological estimate", "evidence_refs": [], "review_triggers": ["More saved observations"]}
        saved = validate("profile", profile)
        self.assertNotIn("age", saved.get("athlete_facts", {}))
        self.assertEqual(saved["active_injuries"]["status"], "unknown")
        report = {"date": "2026-12-02", "rpe": None, "fuel": observation(0, status="known", unit="grams_carbohydrate", basis="total")}
        self.assertEqual(validate("report", report)["fuel"]["value"], 0)
        self.assertIsNone(validate("report", report)["rpe"])
        report["fuel"].pop("basis")
        with self.assertRaises(DomainError):
            validate("report", report)

    def test_windows_do_not_overlap_or_double_count_and_preferences_are_unique(self):
        base = {"timezone": "UTC", "weekly_minutes": {"2": 120}, "windows": [{"weekday": 2, "start": "09:00", "end": "10:00"}, {"weekday": 2, "start": "11:00", "end": "12:00"}], "sport_windows": {"running": [{"weekday": 2, "start": "09:30", "end": "11:30"}]}}
        validate("availability", base)
        self.assertEqual(availability_capacity(base, "2026-12-02", "running"), 60)
        overlap = deepcopy(base)
        overlap["windows"].append({"weekday": 2, "start": "09:30", "end": "10:30"})
        with self.assertRaises(DomainError):
            validate("availability", overlap)
        with self.assertRaises(DomainError):
            validate("availability", dict(base, preferred_long_days={"running": [2, 2]}))

    def test_legacy_settings_are_secret_free_and_modes_never_silently_reset(self):
        markdown = "# Fictional profile\n**Timezone:** UTC\n**Heart Rate Zones:** unknown\n**Age:** 50\n**Weight:** 70 kg\n**Active Injuries:** unknown\n**Sporting Background:** Fictional history\n"
        low = preview_legacy_profile(markdown, settings={"mode": "economical", "provider": "openai", "models": ["synthetic-model"], "budgets": {"daily_limit": 2}})
        self.assertEqual(low["profile"]["mode"], "low_token")
        self.assertEqual(low["original"], markdown)
        self.assertEqual(low["profile"]["athlete_facts"]["weight"]["value"], 70)
        self.assertEqual(low["profile"]["reconciliation"]["status"], "blocked")
        invalid = preview_legacy_profile(markdown, settings={"mode": "invalid-explicit"})
        self.assertIsNone(invalid["profile"]["mode"])
        self.assertEqual(invalid["profile"]["reconciliation"]["legacy_settings"]["mode"], "invalid-explicit")
        self.assertIn("invalid_legacy_mode", [row["code"] for row in invalid["blockers"]])
        for settings in ({"OPENAI_API_KEY": "synthetic-secret"}, {"token": "synthetic-secret"}, {"provider": "synthetic-secret"}):
            with self.assertRaises(DomainError):
                preview_legacy_profile(markdown, settings=settings)

    def test_typed_profile_and_availability_export_preserve_unknowns(self):
        profile = new_profile("UTC")
        profile["athlete_facts"] = {"weight": observation(None, unit="kg")}
        profile["baseline_learning"] = {"requested": True, "learn_hr_zones": True, "assessment_state": "unknown"}
        availability = {"timezone": "UTC", "weekly_minutes": {"0": None, "1": 0}, "sport_weekly_minutes": {"cycling": {"2": 40}}}
        files = _files({"profile": {"payload": profile, "revision": 1, "id": "fictional-profile"}, "availability": {"payload": availability}, "plan": None, "sessions": [], "watermark": {"collection:profile": 1}})
        exported = files["athlete.md"].decode()
        self.assertIn("M4 typed canonical facts", exported)
        self.assertIn("not 1.7 parser input", exported)
        blocks = exported.split("```json\n")
        canonical_profile = json.loads(blocks[2].split("\n```", 1)[0])
        canonical_availability = json.loads(blocks[3].split("\n```", 1)[0])
        self.assertEqual(canonical_profile, profile)
        self.assertEqual(canonical_availability, availability)


class ApplicationEvidenceTests(unittest.TestCase):
    setUp = worker_fixtures.ReviewWorkerTests.setUp
    admit = worker_fixtures.ReviewWorkerTests.admit

    def changes(self, *, when=None, sessions=1, sport="running", duration=30):
        when = when or (datetime.fromtimestamp(self.now, timezone.utc).date() + timedelta(days=1)).isoformat()
        return [{"kind": "plan", "id": "new-fictional-plan", "data": {"title": "Synthetic plan", "goal_ids": ["goal-fictional"]}}] + [{"kind": "session", "id": f"new-fictional-session-{index}", "data": {"plan_id": "new-fictional-plan", "sport": sport, "date": when, "duration_minutes": duration, "instructions": "Easy conversational effort; unknown HR remains unknown"}} for index in range(sessions)]

    def run_review(self, payload, question="Synthetic review"):
        self.transport.response = Response(payload)
        job = self.admit(question)
        result = self.worker.process(self.principal, job["job_id"])
        with self.db.read() as tx:
            saved = self.repo.get_job(tx, self.principal.athlete_id, job["job_id"])
        return result, saved

    def test_modes_keep_mandatory_facts_and_long_term_history_is_bounded(self):
        today = datetime.fromtimestamp(self.now, timezone.utc).date()
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put("plan", "active", self.principal.athlete_id, {"title": "Active", "goal_ids": [], "dependencies": {}, "active": True}, 0)
            for index in range(30):
                tx.put("plan", f"archive-{index}", self.principal.athlete_id, {"title": "Archive", "goal_ids": [], "dependencies": {}, "active": False}, 0)
            for index in range(365):
                tx.put("session", f"future-{index}", self.principal.athlete_id, {"plan_id": "active", "sport": "running", "date": (today + timedelta(days=index)).isoformat(), "duration_minutes": 30, "instructions": "Fictional future prescription " * 35}, 0)
            tx.put("session", "historical", self.principal.athlete_id, {"plan_id": "active", "sport": "running", "date": (today - timedelta(days=400)).isoformat(), "instructions": "Historical"}, 0)
            for index in range(150):
                tx.put("outcome", f"old-{index}", self.principal.athlete_id, {"session_id": "historical", "completion": "completed", "disposition": "scheduled", "activity_ids": [], "report_ids": []}, 0)
            before = tx.collection_vector(self.principal.athlete_id, {"activity", "detail", "session", "outcome"})
        advanced = self.compiler.compile(self.principal, "Review", provider_identity=self.provider.configuration.identity, mode="advanced")
        low = self.compiler.compile(self.principal, "Review", provider_identity=self.provider.configuration.identity, mode="low_token")
        self.assertEqual(advanced["mandatory"], low["mandatory"])
        self.assertEqual(advanced["coverage"]["archived_plan_count"], 30)
        self.assertEqual(low["coverage"]["historical_outcomes_not_selected"], 150)
        self.assertEqual(advanced["mandatory"]["future_intent_summary"][0]["session_count"], 365)
        self.assertLessEqual(len(low["optional"]["session_prescriptions"]), 8)
        with self.db.read() as tx:
            self.assertEqual(before, tx.collection_vector(self.principal.athlete_id, {"activity", "detail", "session", "outcome"}))

    def test_mandatory_facts_cannot_be_truncated_to_fit(self):
        tiny = replace(ModePolicy.for_mode("advanced"), max_input_chars=500)
        with self.assertRaises(DomainError) as caught:
            self.compiler.compile(self.principal, "Review", provider_identity=self.provider.configuration.identity, policy=tiny)
        self.assertEqual(caught.exception.code, "not_ready")
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)

    def test_source_filter_timezone_and_weekly_maxima_preserve_zero(self):
        with self.db.transaction(self.lease, now=self.now) as tx:
            profile = new_profile("America/New_York")
            tx.put("profile", "profile-fictional", self.principal.athlete_id, profile, 1)
            tx.put("availability", "availability-fictional", self.principal.athlete_id, {"timezone": "America/New_York", "weekly_minutes": {}}, 1)
            for index in range(50):
                tx.put("activity", f"bad-{index}", self.principal.athlete_id, {"source": "LOCAL:unapproved", "account_scope": "fixture", "sport": "running", "start_time": "2026-12-02T00:30:00Z", "distance_m": 99999}, 0)
            tx.put("activity", "good", self.principal.athlete_id, {"source": "local:fixture", "account_scope": "fixture", "sport": "running", "start_time": "2026-12-02T00:30:00Z", "distance_m": 0, "elapsed_duration_seconds": 0, "duration_seconds": 999, "training_load": None}, 0)
        snapshot = self.compiler.compile(self.principal, "Review", provider_identity=self.provider.configuration.identity, as_of="2026-12-02T02:00:00+00:00")
        self.assertEqual(snapshot["local_date"], "2026-12-01")
        self.assertEqual([row["id"] for row in snapshot["optional"]["activities"]], ["good"])
        self.assertEqual(snapshot["selection"]["eligible_recent_activities"], 1)
        metrics = snapshot["optional"]["weekly_summaries"][0]["metrics"]
        self.assertEqual(metrics["max_elapsed_seconds"]["value"], 0)
        self.assertEqual(metrics["distance_m"]["value"], 0)
        self.assertIsNone(metrics["provider_load"]["value"])

    def test_schema_valid_past_addition_and_plan_history_change_are_rejected(self):
        yesterday = (datetime.fromtimestamp(self.now, timezone.utc).date() - timedelta(days=1)).isoformat()
        result, saved = self.run_review(review(self.changes(when=yesterday)))
        self.assertEqual(result["status"], "invalid")
        with self.db.read() as tx:
            self.assertEqual(tx.list("plan", self.principal.athlete_id), [])
            self.assertEqual(saved["state"], "invalid_response")

    def test_combined_sport_duration_cannot_bypass_day_cap(self):
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put("availability", "availability-fictional", self.principal.athlete_id, {"timezone": "UTC", "weekly_minutes": {str(index): 120 for index in range(7)}, "sport_weekly_minutes": {"running": {str(index): 60 for index in range(7)}}}, 1)
        result, _ = self.run_review(review(self.changes(sessions=2, duration=40)))
        self.assertEqual(result["status"], "invalid")
        with self.db.read() as tx:
            self.assertEqual(tx.list("session", self.principal.athlete_id), [])

    def test_pool_unknown_plan_only_and_known_pool_mismatch(self):
        with self.db.transaction(self.lease, now=self.now) as tx:
            profile = new_profile("UTC")
            profile["sport_settings"] = {"swimming": {"pool_length_m": observation(50, status="known", unit="metres"), "pool_length_unit": "m"}}
            tx.put("profile", "profile-fictional", self.principal.athlete_id, profile, 1)
        changes = self.changes(sport="swimming")
        changes[1]["data"]["workout"] = {"name": "Synthetic swim", "sport": "swimming", "subSport": "lap_swimming", "poolLengthMetres": 25, "poolLengthUnit": "m", "steps": [{"intensity": "active", "duration": {"type": "time", "seconds": 60}, "target": {"type": "stroke", "stroke": "freestyle"}}]}
        result, _ = self.run_review(review(changes), "Mismatched pool")
        self.assertEqual(result["status"], "invalid")
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put("profile", "profile-fictional", self.principal.athlete_id, new_profile("UTC"), 2)
        result, saved = self.run_review(review(self.changes(sport="swimming")), "Unknown pool plan-only")
        self.assertEqual(result["status"], "validated")
        self.assertEqual(saved["state"], "awaiting_review")

    def test_admission_receipt_mcp_denial_and_no_model_reservation(self):
        self.service.configure_coaching(repository=self.repo, provider_identity=self.provider.configuration.identity, token_counter=lambda value: len(value.encode()), estimator_version="synthetic-byte-bound-1", run_id="synthetic-run")
        envelope = {"api_version": 1, "request_id": "review-admit", "expected_revisions": {}, "payload": {"question": "Review my week"}}
        first = self.service.execute("request_review", envelope, self.principal)
        self.assertTrue(first["ok"], first)
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put("profile", "profile-fictional", self.principal.athlete_id, new_profile("UTC", mode="low_token"), 1)
        self.assertEqual(first, self.service.execute("request_review", envelope, self.principal))
        self.assertEqual(MCPAdapter(self.service, self.principal).command("request_review", envelope)["status"], "forbidden")
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)
        self.assertEqual(self.transport.calls, [])

    def test_timezone_mismatch_blocks_coaching_without_blocking_fact_save(self):
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put("availability", "availability-fictional", self.principal.athlete_id, {"timezone": "Europe/London", "weekly_minutes": {"0": 30}}, 1)
        response = self.service.query("coaching_readiness", self.principal)
        self.assertIn("availability_timezone_mismatch", response["value"]["blockers"])
        with self.assertRaises(DomainError):
            self.compiler.compile(self.principal, "Review", provider_identity=self.provider.configuration.identity)

    def test_new_human_receipt_can_succeed_expired_unattempted_job_without_rewriting_history(self):
        self.now = int(self.now // 86400) * 86400 + 36000
        self.service.configure_coaching(repository=self.repo, provider_identity=self.provider.configuration.identity, token_counter=lambda value: len(value.encode()), estimator_version="synthetic-byte-bound-1", run_id="synthetic-run", run_timeout_seconds=5)
        envelope = {"api_version": 1, "request_id": "first-request", "expected_revisions": {}, "payload": {"question": "Review unchanged facts"}}
        first = self.service.execute("request_review", envelope, self.principal)
        self.assertTrue(first["ok"], first)
        self.now += 6
        successor = self.service.execute("request_review", dict(envelope, request_id="deliberate-new-request"), self.principal)
        self.assertTrue(successor["ok"], successor)
        self.assertNotEqual(first["value"]["job_id"], successor["value"]["job_id"])
        self.assertEqual(successor["value"]["predecessor_job_id"], first["value"]["job_id"])
        self.assertEqual(self.service.execute("request_review", envelope, self.principal), first)
        with self.db.read() as tx:
            old = self.repo.get_job(tx, self.principal.athlete_id, first["value"]["job_id"])
            self.assertEqual(old["deadline"], first["value"]["deadline"])
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)
        self.assertEqual(self.transport.calls, [])

    def test_empty_workspace_health_is_truthful_and_does_not_dispatch(self):
        from multisport_coach.storage import Database
        from multisport_coach.application import CoachService
        from pathlib import Path
        db = Database(Path(self.temp.name) / "empty.sqlite")
        db.initialize()
        lease = db.acquire_lease("empty-health", ttl=300)
        service = CoachService(db, lease, clock=self.service.clock)
        health = service.query("coaching_health", self.principal)
        self.assertFalse(health["value"]["budget"]["configured"])
        self.assertIsNone(health["value"]["budget"]["used"])
        self.assertIn("coaching_policy_required", health["readiness"]["blockers"])
        self.assertIn("profile_required", health["readiness"]["blockers"])
        self.assertEqual(self.transport.calls, [])

    def test_detail_evidence_samples_the_full_span_and_preserves_versions(self):
        from test_m3_queries import normalized
        repository = IngestionRepository(self.db)
        self.service.ingestion_repository = repository
        when = datetime.fromtimestamp(self.now, timezone.utc).isoformat()
        with self.db.transaction(self.lease, now=self.now) as tx:
            repository.register_account(tx, self.principal.athlete_id, "detail-fixture", "garmin")
        repository.create_run(self.lease, "detail-fixture", "detail-run", deadline=self.now + 300, activity_limit=20, now=self.now)
        with self.db.transaction(self.lease, now=self.now) as tx:
            repository.commit_summary_page(tx, "detail-fixture", "detail-run", "page", [{"source_activity_id": str(index), "payload": {"source": "garmin_personal", "metrics_source": "garmin_personal", "stream_source": "garmin_personal", "sport": "running", "start_time": when, "distance_m": 10000 + index, "elapsed_duration_seconds": 18000 + index}} for index in range(5)], None, normalizer_version="fixture/1")
        for _ in range(5):
            claim = repository.claim_detail(self.lease, "detail-fixture", "fixture-worker", "detail-run", now=self.now)
            value = normalized(account="detail-fixture", provider_id=claim.provider_id, count=600)
            repository.commit_detail(self.lease, claim, claim.activity_revision, value, now=self.now)
        advanced = self.compiler.compile(self.principal, "Review long-session evidence", provider_identity=self.provider.configuration.identity, mode="advanced")
        low = self.compiler.compile(self.principal, "Review long-session evidence", provider_identity=self.provider.configuration.identity, mode="low_token")
        self.assertEqual(advanced["mandatory"], low["mandatory"])
        self.assertGreater(len(advanced["optional"]["details"]), len(low["optional"]["details"]))
        for detail in advanced["optional"]["details"]:
            self.assertEqual(detail["samples"][0]["index"], 0)
            self.assertEqual(detail["samples"][-1]["index"], 599)
            self.assertEqual(detail["selection"]["samples"]["omitted"], 600 - len(detail["samples"]))
            self.assertTrue(detail["selection"]["samples"]["covers_first_and_last_observation"])
            self.assertEqual(detail["current_detail_revision"], 1)
        with self.db.read() as tx:
            self.assertEqual(tx.count("detail", self.principal.athlete_id), 5)

    def test_rejected_provider_proposal_cannot_be_revived_by_replay(self):
        result, saved = self.run_review(review(self.changes()))
        proposal_id = result["proposal_id"]
        current = self.service.query("get", self.principal, kind="proposal", entity_id=proposal_id)
        rejected = self.service.execute("reject_proposal", {"api_version": 1, "request_id": "reject", "expected_revisions": current["revisions"], "payload": {"proposal_id": proposal_id}}, self.principal)
        self.assertTrue(rejected["ok"], rejected)
        calls = len(self.transport.calls)
        self.worker.replay(self.principal, saved["last_attempt_id"])
        with self.db.read() as tx:
            self.assertEqual(self.repo.get_job(tx, self.principal.athlete_id, saved["job_id"])["state"], "rejected")
            self.assertEqual(tx.get("proposal", proposal_id)["payload"]["state"], "rejected")
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_applications WHERE outcome='rejected'").fetchone()[0], 1)
        self.assertEqual(len(self.transport.calls), calls)


if __name__ == "__main__":
    unittest.main()
