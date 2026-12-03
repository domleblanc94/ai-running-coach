"""End-to-end synthetic coaching worker and durable replay; no live model."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import requests
from multisport_coach.application import CoachService
from multisport_coach.coaching_contracts import VALIDATOR_VERSION
from multisport_coach.coaching_provider import CoachingProvider, ProviderConfiguration, TokenEstimate
from multisport_coach.coaching_service import ReviewWorker
from multisport_coach.domain import Principal, DomainError
from multisport_coach.evidence import EvidenceCompiler
from multisport_coach.profile_contracts import new_profile
from multisport_coach.storage import Database
from multisport_coach.storage.coaching_repository import CoachingRepository


class Response:
    def __init__(self, review, *, finish="stop"):
        self.body = json.dumps({"choices": [{"message": {"content": json.dumps(review)}, "finish_reason": finish}],
                                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}).encode()
        self.status_code, self.headers, self.closed = 200, {"x-request-id": "synthetic-model-request"}, False

    def iter_content(self, chunk_size=65536):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset:offset + chunk_size]

    def close(self):
        self.closed = True


class Transport:
    def __init__(self):
        self.calls, self.response, self.error = [], None, None

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error:
            raise self.error
        return self.response


def review(changes=None):
    return {"schema_version": 1, "summary": "Synthetic review; all unknown facts remain unknown", "trajectory": "insufficient_evidence",
            "uncertainties": ["Fictional evidence only"], "changes": changes or [], "rationale": ["Explicit fixture recommendation"]}


class ReviewWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = time.time()
        self.db = Database(Path(self.temp.name) / "synthetic.sqlite")
        self.db.initialize()
        self.lease = self.db.acquire_lease("synthetic-worker", now=self.now, ttl=1000)
        self.principal = Principal("local", "synthetic-human", "synthetic-athlete")
        self.repo = CoachingRepository(self.db)
        self.service = CoachService(self.db, self.lease, clock=lambda: datetime.fromtimestamp(self.now, timezone.utc).isoformat())
        self.service.coaching_repository = self.repo
        self.transport = Transport()
        config = ProviderConfiguration("openai", "synthetic-model", "https://model.invalid/v1", 100000)
        self.provider = CoachingProvider(config, secret=lambda: "synthetic-key", transport=self.transport,
                                         token_counter=lambda payload: TokenEstimate(1000, "synthetic-model-counter", "1", "exact"), clock=lambda: self.now)
        self.compiler = EvidenceCompiler(self.service, token_counter=lambda value: len(value.encode()), estimator_version="synthetic-byte-bound-1")
        with self.db.transaction(self.lease, now=self.now) as tx:
            tx.put("profile", "profile-fictional", self.principal.athlete_id, new_profile("UTC"), 0)
            tx.put("availability", "availability-fictional", self.principal.athlete_id,
                   {"timezone": "UTC", "weekly_minutes": {str(index): 60 for index in range(7)}}, 0)
            tx.put("goal", "goal-fictional", self.principal.athlete_id,
                   {"priority": "A", "sport": "running", "description": "Finish a fictional event"}, 0)
            self.repo.configure_policy(tx, daily_limit=3, run_limit=3, max_attempts=4)
        self.worker = ReviewWorker(self.db, self.repo, self.provider, self.lease,
                                   receive_review=lambda *args, **kwargs: self.service.receive_review(*args, **kwargs),
                                   prompt_builder=self.compiler.prompt, clock=lambda: self.now)

    def admit(self, question="Review my fictional week", *, origin="interactive"):
        snapshot = self.compiler.compile(self.principal, question, provider_identity=self.provider.configuration.identity)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.save_snapshot(tx, snapshot)
            job = self.repo.admit(tx, athlete_id=self.principal.athlete_id, operation="review", question=question,
                                  snapshot_id=snapshot["snapshot_id"], origin=origin, deadline=self.now + 300,
                                  run_id="synthetic-run", now=self.now)
        return job

    def test_no_change_review_succeeds_and_repeated_process_or_replay_make_zero_extra_calls(self):
        self.transport.response = Response(review())
        job = self.admit()
        result = self.worker.process(self.principal, job["job_id"])
        with self.db.read() as tx:
            saved = self.repo.get_job(tx, self.principal.athlete_id, job["job_id"])
            self.assertIsNotNone(saved["successful_review_id"], result)
            self.assertEqual(tx.list("proposal"), [])
            attempt = self.repo.get_attempt(tx, self.principal.athlete_id, saved["last_attempt_id"], private=True)
            self.assertEqual(attempt["usage"]["total_tokens"], 0)
            self.assertIsNotNone(attempt["prepared"])
        self.worker.process(self.principal, job["job_id"])
        self.worker.replay(self.principal, attempt["attempt_id"], validator_version=VALIDATOR_VERSION)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertTrue(self.transport.response.closed)

    def test_new_setup_first_plan_candidate_requires_human_apply(self):
        self.transport.response = Response(review([
            {"kind": "plan", "id": "first-plan-fictional", "data": {"goal_ids": ["goal-fictional"], "title": "First fictional plan"}},
            {"kind": "session", "id": "first-session-fictional", "data": {"plan_id": "first-plan-fictional", "sport": "running", "date": datetime.fromtimestamp(self.now + 86400, timezone.utc).date().isoformat(), "duration_minutes": 20, "instructions": "Model-authored fixture instructions"}}]))
        job = self.admit()
        result = self.worker.process(self.principal, job["job_id"])
        with self.db.read() as tx:
            proposals = tx.list("proposal", self.principal.athlete_id)
            self.assertEqual(len(proposals), 1, result)
            self.assertEqual(tx.list("plan"), [])
            expected = self.service._vector(tx, self.principal)
            expected["proposal:" + proposals[0]["id"]] = proposals[0]["revision"]
        applied = self.service.execute("apply_proposal", {"api_version": 1, "request_id": "apply-first-fictional", "expected_revisions": expected,
                                                         "payload": {"proposal_id": proposals[0]["id"]}}, self.principal)
        self.assertTrue(applied["ok"], applied)
        with self.db.read() as tx:
            self.assertEqual(tx.get("plan", "first-plan-fictional")["payload"]["title"], "First fictional plan")
            self.assertGreater(tx.connection.execute("SELECT COUNT(*) FROM outbox WHERE projection_key LIKE 'canonical_export:%'").fetchone()[0], 0)
            self.assertEqual(self.repo.get_job(tx, self.principal.athlete_id, job["job_id"])["state"], "applied")
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_applications WHERE outcome='applied'").fetchone()[0], 1)
        health = self.service.query("coaching_health", self.principal)
        self.assertTrue(health["value"]["current_dependencies_match"], health)
        with self.db.read() as tx:
            expected = self.service._vector(tx, self.principal)
        expected["report:after-review-report"] = 0
        reported = self.service.execute("upsert", {"api_version": 1, "request_id": "report-after-review", "expected_revisions": expected,
                                                    "payload": {"kind": "report", "id": "after-review-report", "data": {"date": datetime.fromtimestamp(self.now, timezone.utc).date().isoformat(), "comment": "New fictional recovery report"}}}, self.principal)
        self.assertTrue(reported["ok"], reported)
        self.assertFalse(self.service.query("coaching_health", self.principal)["value"]["current_dependencies_match"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_timeout_is_unknown_and_never_automatically_redispatched(self):
        self.transport.error = requests.ReadTimeout("private source error")
        job = self.admit()
        result = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(result["status"], "provider_result_unknown")
        self.worker.process(self.principal, job["job_id"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_truncated_or_model_supplied_authority_is_invalid_and_preserves_old_success(self):
        self.transport.response = Response(review())
        first = self.admit()
        self.worker.process(self.principal, first["job_id"])
        with self.db.read() as tx:
            old_review = self.repo.get_job(tx, self.principal.athlete_id, first["job_id"])["successful_review_id"]
        self.transport.response = Response(review(), finish="length")
        second = self.admit("Review another fictional question")
        self.assertEqual(self.worker.process(self.principal, second["job_id"])["status"], "invalid_response")
        self.transport.response = Response(dict(review(), autonomous=True))
        third = self.admit("Review a third fictional question")
        self.worker.process(self.principal, third["job_id"])
        with self.db.read() as tx:
            self.assertEqual(tx.list("proposal"), [])
            self.assertEqual(self.repo.get_job(tx, self.principal.athlete_id, first["job_id"])["successful_review_id"], old_review)

    def test_wire_context_preflight_rejects_without_any_ai_attempt(self):
        self.provider.configuration = replace(self.provider.configuration, context_window_tokens=100)
        job = self.admit()
        result = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(result["status"], "blocked_input")
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)
        self.assertEqual(self.transport.calls, [])

    def test_crash_after_response_resumes_saved_validation_without_model(self):
        self.transport.response = Response(review())
        job = self.admit()
        def crash(attempt):
            raise SystemExit("simulated loss after durable response")
        with self.assertRaises(SystemExit):
            self.worker.process(self.principal, job["job_id"], after_response=crash)
        self.worker.process(self.principal, job["job_id"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_mcp_worker_dispatch_is_forbidden(self):
        job = self.admit()
        with self.assertRaises(DomainError) as caught:
            self.worker.process(replace(self.principal, role="mcp"), job["job_id"])
        self.assertEqual(caught.exception.code, "forbidden")
        self.assertEqual(self.transport.calls, [])

    def test_deadline_expiring_after_reservation_releases_proven_unused_attempt(self):
        job = self.admit()
        reserve = self.repo.reserve_attempt
        def advance_after_reservation(*args, **kwargs):
            result = reserve(*args, **kwargs)
            self.now += 301
            return result
        with patch.object(self.repo, "reserve_attempt", advance_after_reservation):
            result = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.transport.calls, [])
        with self.db.read() as tx:
            attempt = tx.connection.execute("SELECT budget_state FROM coaching_attempts").fetchone()
            self.assertEqual(attempt["budget_state"], "released")

    def test_interactive_origin_cannot_gain_scheduled_apply_via_worker_principal(self):
        self.transport.response = Response(review([{"kind": "plan", "id": "first-plan-fictional", "data": {"goal_ids": ["goal-fictional"], "title": "Needs human review"}}]))
        job = self.admit()
        scheduler = replace(self.principal, role="scheduler", autonomous_apply=True)
        self.worker.process(scheduler, job["job_id"])
        with self.db.read() as tx:
            self.assertEqual(tx.list("plan"), [])
            self.assertEqual(len(tx.list("proposal")), 1)

    def test_crash_after_dispatch_marker_recovers_unknown_without_sending_model(self):
        job = self.admit()
        def crash(attempt):
            raise SystemExit("simulated marker-call gap")
        with self.assertRaises(SystemExit):
            self.worker.process(self.principal, job["job_id"], after_dispatch=crash)
        self.now += 1001
        lease = self.db.acquire_lease("replacement-worker", now=self.now, ttl=1000)
        self.repo.recover(lease, now=self.now)
        self.worker.lease = self.service.lease = lease
        result = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(result["status"], "provider_result_unknown")
        self.assertEqual(self.transport.calls, [])

    def test_unknown_validator_version_cannot_be_claimed_by_replay(self):
        self.transport.response = Response(review())
        job = self.admit()
        self.worker.process(self.principal, job["job_id"])
        with self.db.read() as tx:
            attempt_id = self.repo.get_job(tx, self.principal.athlete_id, job["job_id"])["last_attempt_id"]
        with self.assertRaises(DomainError) as caught:
            self.worker.replay(self.principal, attempt_id, validator_version="not-configured-version")
        self.assertEqual(caught.exception.code, "unsupported_version")
        self.assertEqual(len(self.transport.calls), 1)

    def test_deadline_after_guard_has_explicit_no_http_proof_and_releases_charge(self):
        job = self.admit()
        def expire_after_marker(attempt):
            self.now += 301
        result = self.worker.process(self.principal, job["job_id"], after_dispatch=expire_after_marker)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "provider_deadline_expired")
        self.assertEqual(self.transport.calls, [])
        with self.db.read() as tx:
            attempt = tx.connection.execute("SELECT budget_state,phase FROM coaching_attempts").fetchone()
            self.assertEqual(tuple(attempt), ("released", "failed"))

    def test_late_valid_response_after_profile_change_is_stale_and_keeps_previous_success(self):
        self.transport.response = Response(review())
        original = self.admit()
        self.worker.process(self.principal, original["job_id"])
        with self.db.read() as tx:
            previous_id = self.repo.latest_review(tx, self.principal.athlete_id)["review_id"]
        late = self.admit("Review a later fictional question")
        def change_profile(attempt):
            with self.db.transaction(self.lease, now=self.now) as tx:
                profile = tx.get("profile", "profile-fictional")
                tx.put("profile", profile["id"], self.principal.athlete_id, dict(profile["payload"], mode="low_token"), profile["revision"])
        result = self.worker.process(self.principal, late["job_id"], after_response=change_profile)
        self.assertEqual(result["status"], "stale", result)
        with self.db.read() as tx:
            self.assertEqual(tx.list("proposal"), [])
            self.assertEqual(self.repo.latest_review(tx, self.principal.athlete_id)["review_id"], previous_id)

    def test_vague_intervals_rejected_complete_flattened_workout_accepted(self):
        when = datetime.fromtimestamp(self.now + 86400, timezone.utc).date().isoformat()
        plan = {"kind": "plan", "id": "quality-plan-fictional", "data": {"goal_ids": ["goal-fictional"], "title": "Fictional quality plan"}}
        data = {"plan_id": plan["id"], "sport": "running", "date": when, "duration_minutes": 45,
                "instructions": "Intervals hard", "workout_type": "Intervals", "amount": "6 x 400 m", "target": "hard"}
        session = {"kind": "session", "id": "quality-session-fictional", "data": data}
        self.transport.response = Response(review([plan, session]))
        first = self.worker.process(self.principal, self.admit("Review vague fictional intervals")["job_id"])
        self.assertEqual(first["status"], "invalid", first)
        steps = [{"intensity": "warmup", "duration": {"type": "time", "seconds": 600}, "target": {"type": "open"}, "notes": "easy"}]
        for _ in range(6):
            steps += [{"intensity": "active", "duration": {"type": "distance", "metres": 400}, "target": {"type": "speed", "lowMps": 3, "highMps": 3.5}},
                      {"intensity": "recovery", "duration": {"type": "time", "seconds": 90}, "target": {"type": "open"}, "notes": "easy"}]
        steps.append({"intensity": "cooldown", "duration": {"type": "time", "seconds": 600}, "target": {"type": "open"}, "notes": "easy"})
        complete = dict(data, instructions="Follow the complete coach-authored workout steps", workout={"name": "Six fictional intervals", "sport": "running", "steps": steps})
        self.transport.response = Response(review([plan, dict(session, data=complete)]))
        second = self.worker.process(self.principal, self.admit("Review complete fictional intervals")["job_id"])
        self.assertEqual(second["status"], "validated", second)
        with self.db.read() as tx:
            self.assertEqual(tx.list("plan"), [])
            self.assertEqual(len(tx.list("proposal")), 1)

    def test_advanced_narrative_above_low_token_limit_is_preserved(self):
        payload = dict(review(), summary="Fictional advanced detail. " * 120)
        self.assertGreater(len(payload["summary"]), 2000)
        self.transport.response = Response(payload)
        result = self.worker.process(self.principal, self.admit()["job_id"])
        self.assertEqual(result["status"], "validated", result)
        with self.db.read() as tx:
            self.assertEqual(self.repo.latest_review(tx, self.principal.athlete_id)["payload"]["summary"], payload["summary"])

    def test_scheduled_trusted_policy_applies_its_candidate_and_records_freshness(self):
        self.transport.response = Response(review([{"kind": "plan", "id": "scheduled-plan-fictional", "data": {"goal_ids": ["goal-fictional"], "title": "Scheduled fictional candidate"}}]))
        job = self.admit(origin="scheduled")
        scheduler = replace(self.principal, role="scheduler", autonomous_apply=True)
        result = self.worker.process(scheduler, job["job_id"])
        with self.db.read() as tx:
            self.assertIsNotNone(tx.get("plan", "scheduled-plan-fictional"), result)
            self.assertEqual(self.repo.get_job(tx, self.principal.athlete_id, job["job_id"])["state"], "applied")
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_applications WHERE outcome='applied'").fetchone()[0], 1)
        self.assertTrue(self.service.query("coaching_health", self.principal)["value"]["current_dependencies_match"])

    def test_short_persisted_writer_lease_defers_before_reserving_ai_allowance(self):
        job = self.admit()
        # The worker's old Lease value still says 1000 seconds; persisted truth
        # is now the normal 60-second ownership, shorter than this 300s job.
        self.db.acquire_lease(self.lease.owner, now=self.now, ttl=60)
        result = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(result["status"], "not_ready")
        self.assertEqual(result["code"], "workspace_lease_coverage")
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)
        self.assertEqual(self.transport.calls, [])
        # Trusted host renewal permits the same still-queued job; no schema or
        # legacy host lifecycle behavior is changed by the worker.
        self.db.acquire_lease(self.lease.owner, now=self.now, ttl=1000)
        self.transport.response = Response(review())
        resumed = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(resumed["status"], "validated", resumed)
        self.assertEqual(len(self.transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
