"""Saved M5 views are bounded, scoped and leave every durable table unchanged."""
from copy import deepcopy
from dataclasses import replace
import unittest
import test_m5_application as fixtures
from multisport_coach.domain import DomainError


class TrainingQueryTests(fixtures.M5Fixture):
    def test_candidates_are_not_confirmations_and_three_adapters_do_not_write(self):
        before = self.state()
        results = [adapter.session_review("s1") for adapter in self.adapters]
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])
        value = results[0]["value"]
        self.assertEqual(value["completion"], "unconfirmed")
        self.assertIsNone(value["effective_outcome"])
        self.assertTrue(value["candidates"]["items"])
        self.assertTrue(all(not row["confirmed"] for row in value["candidates"]["items"]))
        self.assertEqual(value["observations"], [])
        self.assertEqual(before, self.state())

    def test_saved_observation_and_confirmation_target_survive_current_edits(self):
        with self.db.transaction(self.lease) as tx:
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], start_time="2026-01-01T10:00:00Z"), 1)
        links = [{"activity_id": "activity", "role": "whole", "exclusive": True}]
        result = self.command("confirm_outcome", self.confirm_payload(links=links))
        self.assertTrue(result["ok"], result)
        with self.db.transaction(self.lease) as tx:
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], distance_m=9999), 2)
            session = tx.get("session", "s1")
            tx.put("session", "s1", self.principal.athlete_id, dict(session["payload"], duration_minutes=30), 1)
        value = self.adapters[0].session_review("s1")["value"]
        self.assertEqual(value["confirmation_intent"]["payload"]["duration_minutes"], 60)
        self.assertEqual(value["current_intent"]["payload"]["duration_minutes"], 30)
        self.assertTrue(value["intent_changed_since_confirmation"])
        self.assertEqual(value["observations"][0]["observation"]["payload"]["distance_m"], 4800)
        self.assertTrue(value["observations"][0]["outside_candidate_window"])
        self.assertTrue(value["observations"][0]["observation_changed_since_confirmation"])

    def test_unallocated_shared_recording_never_becomes_session_effort(self):
        with self.db.transaction(self.lease) as tx:
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], avg_heart_rate_bpm=150, avg_power_w=200), 1)
        links = [{"activity_id": "activity", "role": "shared", "exclusive": False}]
        self.assertTrue(self.command("confirm_outcome", self.confirm_payload(links=links))["ok"])
        self.assertTrue(self.command("confirm_outcome", self.confirm_payload("s2", event_id="shared-2", links=links))["ok"])
        value = self.adapters[0].session_review("s1")["value"]
        observed = value["observations"][0]
        self.assertEqual(observed["observation"]["payload"]["avg_heart_rate_bpm"], 150)
        self.assertEqual(observed["observation_scope"], "whole_recording_context")
        self.assertEqual(observed["measurement_scope"], "unallocated_intent_association")
        self.assertIsNone(observed["session_effort"]["avg_heart_rate_bpm"])
        self.assertIsNone(observed["session_effort"]["avg_power_w"])

    def test_candidate_ranking_happens_before_bounded_scan(self):
        with self.db.transaction(self.lease) as tx:
            for index in range(250):
                tx.put("activity", f"earlier-{index:03}", self.principal.athlete_id, {"source": "local:fixture", "account_scope": "bound", "sport": "running", "start_time": "2026-12-03T10:00:00Z"}, 0)
            tx.put("activity", "best-same-day", self.principal.athlete_id, {"source": "local:fixture", "account_scope": "bound", "sport": "running", "start_time": "2026-12-04T10:00:00Z"}, 0)
        candidates = self.adapters[0].session_review("s1")["value"]["candidates"]
        self.assertEqual(candidates["items"][0]["activity"]["id"], "best-same-day")
        self.assertEqual(candidates["scanned_count"], 200)
        self.assertEqual(candidates["eligible_count"], 252)

    def test_session_and_chart_cursors_are_scope_bound_and_complete(self):
        with self.db.transaction(self.lease) as tx:
            tx.put("plan", "archive", self.principal.athlete_id, {"title": "Archive", "active": False, "goal_ids": [], "dependencies": {}}, 0)
        page = self.service.query("list_session_reviews", self.principal, plan_id="plan", limit=1)["value"]
        cursor = page["next_cursor"]
        self.assertIsNotNone(cursor)
        for changed in (dict(cursor, plan_id="archive"), dict(cursor, watermark={}), dict(cursor, athlete_id="other"), dict(cursor, **{"from": "2026-01-01"})):
            with self.assertRaises(DomainError):
                self.service.query("list_session_reviews", self.principal, plan_id="plan", limit=1, cursor=changed)
        following = self.service.query("list_session_reviews", self.principal, plan_id="plan", limit=1, cursor=cursor)
        self.assertEqual(following["value"]["items"][0]["session"]["id"], "s2")
        spec = {"scope": "week", "from": "2026-12-01", "through": "2026-12-07"}
        for chart_id in ("chart-a", "chart-b"):
            expected = {f"chart:{chart_id}": 0}
            self.assertTrue(self.command("save_chart", {"id": chart_id, "title": "Explicit saved chart", "spec": spec}, expected=expected)["ok"])
        chart_page = self.service.query("list_charts", self.principal, limit=1)["value"]
        with self.assertRaises(DomainError):
            self.service.query("list_charts", self.principal, limit=1, cursor=dict(chart_page["next_cursor"], athlete_id="other"))

    def test_comparison_and_saved_chart_keep_real_revision_vector_and_no_io(self):
        spec = {"scope": "week", "from": "2026-12-01", "through": "2026-12-07", "metric": "distance", "distance_unit": "km"}
        self.assertTrue(self.command("save_chart", {"id": "chart", "title": "Saved training distance", "spec": spec}, expected={"chart:chart": 0})["ok"])
        before = self.state()
        values = [adapter.training_comparison(spec) for adapter in self.adapters]
        self.assertEqual(values[0], values[1])
        self.assertEqual(values[1], values[2])
        self.assertIsInstance(values[0]["revisions"], dict)
        self.assertIsInstance(values[0]["value"]["watermark"], str)
        evaluated = self.adapters[2].evaluate_chart("chart")
        self.assertEqual(evaluated["value"]["chart_revision"], 1)
        self.assertEqual(before, self.state())

    def test_report_reassignment_is_historical_for_old_session_not_current_feedback(self):
        self.report("report")
        payload = self.confirm_payload(report_ids=["report"])
        self.assertTrue(self.command("confirm_outcome", payload)["ok"])
        expected = self.service.query("context", self.principal)["revisions"]
        expected["report:reattributed"] = 0
        changed = self.command("upsert", {"kind": "report", "id": "reattributed", "data": {"date": "2026-12-03", "comment": "This RPE belongs to the other session", "rpe": 8, "session_id": "s2", "supersedes_id": "report"}}, expected=expected)
        self.assertTrue(changed["ok"], changed)
        old = self.adapters[0].session_review("s1")["value"]
        current = self.adapters[0].session_review("s2")["value"]
        self.assertEqual(old["reports"], [])
        self.assertEqual(old["historical_report_references"][0]["historical_report"]["id"], "report")
        self.assertTrue(old["historical_report_references"][0]["attribution_changed"])
        self.assertEqual([report["id"] for report in current["reports"]], ["reattributed"])
        history = self.adapters[0].report_history("report", limit=1)["value"]
        self.assertEqual(history["order_basis"], "supersession_sequence")
        self.assertFalse(history["chronology_unknown"])
        self.assertIsNotNone(history["next_cursor"])

    def test_unknown_legacy_original_does_not_become_first_canonical_intent(self):
        import sqlite3
        from pathlib import Path
        from multisport_coach.storage import Database, Transaction
        from multisport_coach.storage.database import MIGRATIONS
        from multisport_coach.application import CoachService
        from multisport_coach.profile_contracts import new_profile
        path = Path(self.temp.name) / "legacy-m4.sqlite"
        db = Database(path)
        db.initialize(MIGRATIONS[:3])
        connection = sqlite3.connect(path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            tx = Transaction(connection)
            tx.put("profile", "profile", self.principal.athlete_id, new_profile("UTC"), 0)
            tx.put("plan", "plan", self.principal.athlete_id, {"title": "Preserved plan", "goal_ids": [], "dependencies": {}}, 0)
            tx.put("session", "legacy-session", self.principal.athlete_id, {"plan_id": "plan", "sport": "running", "date": "2026-12-01", "instructions": "First preserved canonical intent"}, 0)
            tx.put("outcome", "legacy-outcome", self.principal.athlete_id, {"session_id": "legacy-session", "completion": "completed", "disposition": "scheduled", "activity_ids": [], "report_ids": []}, 0)
            connection.commit()
        finally:
            connection.close()
        db.initialize()
        service = CoachService(db, db.acquire_lease("legacy-fixture", ttl=300), clock=self.service.clock)
        value = service.query("session_review", self.principal, session_id="legacy-session")["value"]
        self.assertIsNone(value["original_intent"])
        self.assertIsNone(value["confirmation_intent"])
        self.assertEqual(value["first_preserved_canonical_intent"]["revision"], 1)
        self.assertIsNone(value["intent_changed_since_confirmation"])
        self.assertGreater(value["reconciliation_issues"]["total"], 0)

    def test_source_exclusion_and_cross_tenant_reads_do_not_leak_metrics(self):
        self.command("confirm_outcome", self.confirm_payload(links=[{"activity_id": "activity", "role": "whole", "exclusive": True}]))
        with self.db.transaction(self.lease) as tx:
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], source="legacy_connector"), 1)
        value = self.adapters[0].session_review("s1")["value"]
        self.assertEqual(value["observations"], [])
        self.assertEqual(value["excluded_linked_source_count"], 1)
        self.assertEqual(value["completion"], "completed")
        with self.assertRaises(DomainError):
            self.service.query("session_review", replace(self.principal, athlete_id="other"), session_id="s1")


if __name__ == "__main__":
    unittest.main()
