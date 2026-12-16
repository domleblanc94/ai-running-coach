"""M5 compiler priority, effective corrections and migration Apply safety."""
from dataclasses import replace
from copy import deepcopy
import json
import unittest
import test_m5_application as fixtures
from multisport_coach.coaching_contracts import ModePolicy, SYSTEM_INSTRUCTION, REVIEW_JSON_SCHEMA, canonical
from multisport_coach.domain import DomainError
from multisport_coach.evidence import EvidenceCompiler, TRAINING_COMPILER_VERSION

PROVIDER = {"provider": "openai", "model": "synthetic-model", "config_hash": "synthetic-config-1", "policy_version": "synthetic-model-policy-1"}


class TrainingEvidenceTests(fixtures.M5Fixture):
    def setUp(self):
        super().setUp()
        self.compiler = EvidenceCompiler(self.service, token_counter=lambda value: len(value.encode()), estimator_version="synthetic-byte-bound-1")

    def test_imminent_intent_and_effective_facts_survive_before_old_optional_prose(self):
        with self.db.transaction(self.lease) as tx:
            current = tx.get("session", "s1")
            tx.put("session", "s1", self.principal.athlete_id, dict(current["payload"], instructions="IMMINENT_TARGET " + "easy effort " * 80), 1)
            for index in range(10):
                tx.put("session", f"old-prose-{index}", self.principal.athlete_id, {"plan_id": "plan", "sport": "running", "date": "2026-11-25", "duration_minutes": 20, "instructions": "Historical optional prose " * 70}, 0)
        self.report("current-report")
        first = self.command("confirm_outcome", self.confirm_payload("s2", event_id="original-completion"))
        self.assertTrue(first["ok"], first)
        corrected = self.command("confirm_outcome", self.confirm_payload("s2", event_id="effective-shortened", completion="shortened", comment="Explicit correction"))
        self.assertTrue(corrected["ok"], corrected)
        results = []
        for mode in ("advanced", "low_token"):
            # Includes the mandatory per-recording commentary schema/batch.
            policy = replace(ModePolicy.for_mode(mode), max_input_chars=18000, max_input_tokens=50000)
            snapshot = self.compiler.compile(self.principal, "Review current intent", provider_identity=PROVIDER, mode=mode, policy=policy)
            self.assertEqual(snapshot["versions"]["compiler"], TRAINING_COMPILER_VERSION)
            self.assertEqual(snapshot["mandatory"]["next_session_intent"]["id"], "s1")
            self.assertIn("IMMINENT_TARGET", snapshot["mandatory"]["next_session_intent"]["payload"]["instructions"])
            self.assertEqual([row["id"] for row in snapshot["mandatory"]["reports"]], ["current-report"])
            self.assertEqual([row["id"] for row in snapshot["mandatory"]["outcomes"]], ["effective-shortened"])
            self.assertGreater(snapshot["selection"]["omitted_session_prescriptions"], 0)
            self.assertEqual(snapshot["selection"]["selected_session_prescriptions"] + snapshot["selection"]["omitted_session_prescriptions"], snapshot["selection"]["candidate_session_prescriptions"])
            self.assertLessEqual(len(self.compiler.prompt(snapshot)) + len(SYSTEM_INSTRUCTION + canonical(REVIEW_JSON_SCHEMA)), policy.max_input_chars)
            results.append(snapshot)
        self.assertEqual(results[0]["mandatory"], results[1]["mandatory"])

    def test_pinned_actual_and_prescribed_effort_survive_current_refresh_outside_window(self):
        with self.db.transaction(self.lease) as tx:
            session = tx.get("session", "s1")
            tx.put("session", "s1", self.principal.athlete_id, dict(session["payload"], workout_type="easy", target="RPE 3, conversational", instructions="Original easy target"), 1)
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], start_time="2010-01-01T10:00:00Z", timer_duration_seconds=3200, moving_duration_seconds=3100, avg_heart_rate_bpm=137, avg_power_w=190), 1)
        self.assertTrue(self.command("confirm_outcome", self.confirm_payload(links=[{"activity_id":"activity", "role":"whole", "exclusive":True}]))["ok"])
        with self.db.transaction(self.lease) as tx:
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], distance_m=9999, elapsed_duration_seconds=9000, avg_heart_rate_bpm=180), 2)
            session = tx.get("session", "s1")
            tx.put("session", "s1", self.principal.athlete_id, dict(session["payload"], target="Current different effort", instructions="Current changed target"), 2)
        snapshot = self.compiler.compile(self.principal, "Compare confirmed session", provider_identity=PROVIDER)
        event = snapshot["mandatory"]["outcomes"][0]["payload"]
        self.assertEqual(event["confirmation_intent"]["payload"]["target"], "RPE 3, conversational")
        self.assertEqual(event["confirmation_intent"]["payload"]["workout_type"], "easy")
        actual = event["confirmed_actual"][0]
        self.assertEqual(actual["activity_revision"], 2)
        self.assertEqual(actual["recorded_local_date"], "2010-01-01")
        self.assertTrue(actual["outside_candidate_window"])
        for key, value in (("distance_m",4800),("elapsed_seconds",3300),("timer_seconds",3200),("moving_seconds",3100)):
            self.assertEqual(actual["metrics"][key]["value"], value)
        self.assertEqual(actual["session_effort"]["avg_heart_rate_bpm"],137)
        self.assertTrue(actual["observation_changed_since_confirmation"])
        self.assertEqual(snapshot["optional"]["activities"], [])

    def test_weekly_context_uses_same_parent_accounting_as_comparison(self):
        from multisport_coach.storage.ingestion_repository import IngestionRepository
        from multisport_coach.training_metrics import TrainingMetrics
        with self.db.transaction(self.lease) as tx:
            IngestionRepository(self.db).register_account(tx, self.principal.athlete_id, "fictional-bound", "garmin")
            base = dict(tx.get("activity", "activity")["payload"], start_time="2026-11-01T12:00:00Z")
            tx.put("activity", "activity", self.principal.athlete_id, dict(base, sport="triathlon", distance_m=10000, elevation_gain_m=100, training_load=50),1)
            tx.put("activity", "child", self.principal.athlete_id, dict(base, distance_m=5000, elevation_gain_m=100, training_load=50),0)
            metadata = {"activity_observation_revision":2,"relationships":[],"source_identity":{"provider":"garmin","account_scope":"fictional-bound","source_activity_id":"activity","source":"garmin_personal","metrics_source":"garmin_personal","stream_source":"garmin_personal"},"metadata":{}}
            tx.connection.execute("INSERT INTO detail_sets VALUES(?,?,?,?,?,?,?,?,?,?)", ("parent-detail","fictional-bound","activity",2,1,"synthetic","source-hash","hash",json.dumps(metadata),1))
            tx.connection.execute("INSERT INTO current_detail_sets VALUES(?,?,?)",("fictional-bound","activity","parent-detail"))
            tx.connection.execute("INSERT INTO activity_relationships VALUES(?,?,?,?,?)",("activity","child","leg",0,"parent-detail"))
        snapshot = self.compiler.compile(self.principal,"Weekly accounting",provider_identity=PROVIDER)
        overall = next(row for row in snapshot["optional"]["weekly_summaries"] if row["scope"]=="overall_workout")
        comparison = TrainingMetrics(self.db,self.repo).comparison(self.principal,{"scope":"week","from":"2026-11-01","through":"2026-12-03","distance_unit":"m"})
        self.assertEqual(overall["metrics"]["distance_m"]["total"],comparison["totals"]["recorded"]["total"])
        self.assertEqual(overall["activity_count"],1)
        self.assertEqual(overall["metrics"]["ascent_m"]["total"],100)
        self.assertEqual(overall["metrics"]["provider_load"]["total"],50)

    def test_unconfirmation_unlocks_effective_guard_without_deleting_history(self):
        completed = self.command("confirm_outcome", self.confirm_payload())
        self.assertTrue(completed["ok"], completed)
        snapshot = self.compiler.compile(self.principal, "Review confirmed", provider_identity=PROVIDER)
        with self.db.read() as tx:
            changed = {"kind": "session", "id": "s1", "data": dict(tx.get("session", "s1")["payload"], duration_minutes=30)}
            with self.assertRaises(DomainError):
                self.service._provider_guard(tx, self.principal, [changed], snapshot)
        retracted = self.command("confirm_outcome", self.confirm_payload(event_id="unconfirmed", completion="unconfirmed", correction_reason="Earlier completion report was wrong"))
        self.assertTrue(retracted["ok"], retracted)
        refreshed = self.compiler.compile(self.principal, "Review corrected", provider_identity=PROVIDER)
        with self.db.read() as tx:
            self.service._provider_guard(tx, self.principal, [changed], refreshed)
            self.assertEqual(len(self.repo.history(tx, self.principal.athlete_id, "s1")["items"]), 2)
        self.assertEqual(refreshed["mandatory"]["outcomes"][0]["payload"]["completion"], "unconfirmed")

    def test_ambiguous_migration_blocks_pending_proposal_apply_even_without_clock_change(self):
        snapshot = self.compiler.compile(self.principal, "Old captured review", provider_identity=PROVIDER)
        changes = [{"kind": "session", "id": "s1", "data": {"plan_id": "plan", "sport": "running", "date": "2026-12-04", "duration_minutes": 30, "distance_m": 2500, "instructions": "Explicit candidate"}}]
        proposal = self.command("submit_proposal", {"id": "pre-upgrade-proposal", "summary": "Existing pending review", "changes": changes})
        self.assertTrue(proposal["ok"], proposal)
        with self.db.transaction(self.lease) as tx:
            record = tx.get("proposal", "pre-upgrade-proposal")
            tx.put("proposal", record["id"], self.principal.athlete_id, dict(record["payload"], provider_review={"snapshot_id": snapshot["snapshot_id"], "attempt_id": "never-applied", "validator_version": "validator-1"}), record["revision"])
            self.service._coaching_repo().save_snapshot(tx, snapshot)
            before = self.service._vector(tx, self.principal)
            tx.connection.execute("INSERT INTO training_reconciliation_issues VALUES(?,?,?,?,?,?,?,0)", ("synthetic-ambiguous", self.principal.athlete_id, "outcome", "legacy-chain", "s1", "ambiguous_outcome_chain", json.dumps({"source": "preserved legacy facts"})))
            self.assertEqual(before, self.service._vector(tx, self.principal))
        expected = self.service.query("get", self.principal, kind="proposal", entity_id="pre-upgrade-proposal")["revisions"]
        applied = self.command("apply_proposal", {"proposal_id": "pre-upgrade-proposal"}, expected=expected)
        self.assertEqual(applied["status"], "not_ready")
        with self.db.read() as tx:
            self.assertEqual(tx.get("session", "s1")["payload"]["duration_minutes"], 60)
            self.assertEqual(tx.get("proposal", "pre-upgrade-proposal")["payload"]["state"], "pending")
        with self.assertRaises(DomainError):
            self.compiler.compile(self.principal, "New review", provider_identity=PROVIDER)
        readiness = self.service.query("coaching_readiness", self.principal)["value"]
        self.assertIn("training_history_reconciliation_required", readiness["blockers"])

    def test_chart_definition_is_not_coaching_material_and_report_correction_is(self):
        before = self.compiler.compile(self.principal, "Same review", provider_identity=PROVIDER)
        chart = self.command("save_chart", {"id": "chart", "title": "Saved distance", "spec": {"scope": "week", "from": "2026-12-01", "through": "2026-12-07", "distance_unit": "mi"}}, expected={"chart:chart": 0})
        self.assertTrue(chart["ok"], chart)
        after = self.compiler.compile(self.principal, "Same review", provider_identity=PROVIDER)
        self.assertEqual(before["content_hash"], after["content_hash"])
        self.report("reported")
        first = self.compiler.compile(self.principal, "Same review", provider_identity=PROVIDER)
        self.report("corrected", "reported")
        corrected = self.compiler.compile(self.principal, "Same review", provider_identity=PROVIDER)
        self.assertNotEqual(first["content_hash"], corrected["content_hash"])
        self.assertEqual([row["id"] for row in corrected["mandatory"]["reports"]], ["corrected"])
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
