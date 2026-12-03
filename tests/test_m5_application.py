"""Real SQLite shared command contracts for M5 reported facts and dispositions."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from multisport_coach.adapters import StandaloneAdapter, HomeAssistantAdapter, MCPAdapter
from multisport_coach.application import CoachService
from multisport_coach.domain import Principal
from multisport_coach.profile_contracts import new_profile
from multisport_coach.storage import Database, digest
from multisport_coach.storage.training_repository import TrainingRepository


class M5Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "synthetic.sqlite")
        self.db.initialize()
        self.lease = self.db.acquire_lease("m5-fixture", ttl=1200)
        self.principal = Principal("local", "human-actor", "fictional-athlete")
        self.service = CoachService(self.db, self.lease, clock=lambda: "2026-12-03T12:00:00+00:00")
        self.repo = TrainingRepository(self.db)
        self.adapters = [kind(self.service, self.principal) for kind in (StandaloneAdapter, HomeAssistantAdapter, MCPAdapter)]
        self.counter = 0
        with self.db.transaction(self.lease) as tx:
            tx.put("profile", "profile", self.principal.athlete_id, new_profile("UTC"), 0)
            tx.put("availability", "availability", self.principal.athlete_id, {"timezone": "UTC", "weekly_minutes": {str(index): 120 for index in range(7)}}, 0)
            tx.put("plan", "plan", self.principal.athlete_id, {"title": "Fictional current plan", "active": True, "goal_ids": [], "dependencies": {}}, 0)
            for session_id, when in (("s1", "2026-12-04"), ("s2", "2026-12-05")):
                tx.put("session", session_id, self.principal.athlete_id, {"plan_id": "plan", "sport": "running", "date": when, "duration_minutes": 60, "distance_m": 5000, "instructions": "Already prescribed easy effort"}, 0)
            tx.put("activity", "activity", self.principal.athlete_id, {"source": "garmin_personal", "account_scope": "fictional-bound", "sport": "running", "start_time": "2026-12-03T10:00:00Z", "distance_m": 4800, "elapsed_duration_seconds": 3300, "training_load": None}, 0)

    def state(self):
        with self.db.read() as tx:
            tables = [row[0] for row in tx.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            return {table: digest(sorted([list(row) for row in tx.connection.execute('SELECT * FROM "' + table.replace('"','""') + '"')], key=repr)) for table in tables}

    def envelope(self, payload, *, request_id=None, expected=None):
        self.counter += 1
        revisions = self.service.query("context", self.principal)["revisions"] if expected is None else expected
        return {"api_version": 1, "request_id": request_id or f"request-{self.counter}", "expected_revisions": revisions, "payload": payload}

    def confirm_payload(self, session_id="s1", *, event_id="outcome", completion="completed", links=None, **extra):
        with self.db.read() as tx:
            session = tx.get("session", session_id)
            head = self.repo.effective(tx, self.principal.athlete_id, session_id)
        return {"id": event_id, "reported": True, "session_id": session_id, "session_revision": session["revision"], "expected_outcome_id": head["id"] if head else None, "completion": completion, "links": links or [], "report_ids": [], "experienced_date": "2026-12-03", **extra}

    def command(self, operation, payload, **kwargs):
        return self.service.execute(operation, self.envelope(payload, **kwargs), self.principal)

    def report(self, report_id="report", supersedes=None):
        data = {"date": "2026-12-03", "comment": "Explicit athlete report", "session_id": "s1", "rpe": None}
        if supersedes:
            data["supersedes_id"] = supersedes
        expected = self.service.query("context", self.principal)["revisions"]
        expected[f"report:{report_id}"] = 0
        result = self.command("upsert", {"kind": "report", "id": report_id, "data": data}, expected=expected)
        self.assertTrue(result["ok"], result)
        return result


class OutcomeCommands(M5Fixture):
    def test_three_adapters_confirm_replay_and_no_model_or_source_calls(self):
        for index, adapter in enumerate(self.adapters):
            payload = self.confirm_payload(event_id="event-" + str(index), comment="Explicit correction" if index else None)
            envelope = self.envelope(payload, request_id="adapter-" + str(index))
            result = adapter.command("confirm_outcome", envelope)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result, adapter.command("confirm_outcome", envelope))
        with self.db.read() as tx:
            self.assertEqual(self.repo.effective(tx, self.principal.athlete_id, "s1")["head_revision"], 3)
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM ingest_requests").fetchone()[0], 0)

    def test_move_then_complete_preserves_stable_original_and_confirmation_intent(self):
        moved = self.command("move_session", {"id": "move", "reported": True, "session_id": "s1", "session_revision": 1, "expected_outcome_id": None, "from_date": "2026-12-04", "to_date": "2026-12-06", "experienced_date": "2026-12-03"})
        self.assertTrue(moved["ok"], moved)
        self.assertEqual(moved["value"]["completion"], "unconfirmed")
        completed = self.command("confirm_outcome", self.confirm_payload(event_id="complete"))
        self.assertTrue(completed["ok"], completed)
        self.assertEqual(completed["value"]["disposition"], "moved")
        self.assertEqual(completed["value"]["original_intent"]["payload"]["date"], "2026-12-04")
        self.assertEqual(completed["value"]["confirmation_intent"]["payload"]["date"], "2026-12-06")
        with self.db.read() as tx:
            self.assertEqual(tx.get("session", "s1")["id"], "s1")
            self.assertEqual(len(self.repo.history(tx, self.principal.athlete_id, "s1")["items"]), 2)

    def test_swap_validates_final_state_and_fault_rolls_back_every_effect(self):
        with self.db.transaction(self.lease) as tx:
            tx.put("availability", "availability", self.principal.athlete_id, {"timezone": "UTC", "weekly_minutes": {str(index): 60 for index in range(7)}}, 1)
        payload = {"id": "swap", "reported": True, "experienced_date": "2026-12-03", "left": {"session_id": "s1", "session_revision": 1, "expected_outcome_id": None, "from_date": "2026-12-04", "to_date": "2026-12-05"}, "right": {"session_id": "s2", "session_revision": 1, "expected_outcome_id": None, "from_date": "2026-12-05", "to_date": "2026-12-04"}}
        envelope = self.envelope(payload, request_id="swap-retry")
        before = self.state()
        original, calls = TrainingRepository.append, [0]
        def fault(repo, *args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("Synthetic crash after first event")
            return original(repo, *args, **kwargs)
        with patch.object(TrainingRepository, "append", fault):
            with self.assertRaises(RuntimeError):
                self.service.execute("swap_sessions", envelope, self.principal)
        self.assertEqual(before, self.state())
        result = self.service.execute("swap_sessions", envelope, self.principal)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["value"]["events"]), 2)
        with self.db.read() as tx:
            self.assertEqual(tx.get("session", "s1")["payload"]["date"], "2026-12-05")
            self.assertEqual(tx.get("session", "s2")["payload"]["date"], "2026-12-04")

    def test_unconfirmation_releases_claim_and_comment_correction_keeps_pinned_observation(self):
        links = [{"activity_id": "activity", "role": "whole", "exclusive": True}]
        first = self.command("confirm_outcome", self.confirm_payload(links=links))
        self.assertTrue(first["ok"], first)
        with self.db.transaction(self.lease) as tx:
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], distance_m=4900), 1)
            session = tx.get("session", "s1")
            tx.put("session", "s1", self.principal.athlete_id, dict(session["payload"], duration_minutes=30), 1)
        correction = self.command("confirm_outcome", self.confirm_payload(event_id="comment-correction", links=links, comment="Correction of note only"))
        self.assertTrue(correction["ok"], correction)
        self.assertEqual(correction["value"]["links"][0]["activity_revision"], 1)
        self.assertEqual(correction["value"]["confirmation_intent"]["payload"]["duration_minutes"], 60)
        self.assertEqual(correction["value"]["before_intent"]["payload"]["duration_minutes"], 30)
        blocked = self.command("confirm_outcome", self.confirm_payload("s2", event_id="exclusive-conflict", links=links))
        self.assertFalse(blocked["ok"])
        unconfirm = self.command("confirm_outcome", self.confirm_payload(event_id="retraction", completion="unconfirmed", correction_reason="Earlier match was wrong"))
        self.assertTrue(unconfirm["ok"], unconfirm)
        second = self.command("confirm_outcome", self.confirm_payload("s2", event_id="now-available", links=links))
        self.assertTrue(second["ok"], second)

    def test_concurrent_correction_cas_and_report_branch_prevention(self):
        self.command("confirm_outcome", self.confirm_payload())
        payloads = [self.confirm_payload(event_id="correction-" + str(index), completion="shortened", comment="Explicit correction") for index in range(2)]
        envelopes = [self.envelope(payload, expected={"session:s1": 1}) for payload in payloads]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda envelope: self.service.execute("confirm_outcome", envelope, self.principal), envelopes))
        self.assertEqual(sum(result["ok"] for result in results), 1)
        self.assertEqual([result["status"] for result in results if not result["ok"]], ["stale_revision"])
        self.report("report")
        self.report("report-current", "report")
        stale = self.command("upsert", {"kind": "report", "id": "report-branch", "data": {"date": "2026-12-03", "comment": "Competing correction", "supersedes_id": "report"}}, expected={"report:report": 1, "report:report-branch": 0})
        self.assertEqual(stale["status"], "stale_revision")

    def test_confirmation_authority_skip_rules_and_modified_actual_sport(self):
        payload = self.confirm_payload()
        scheduler = replace(self.principal, role="scheduler", autonomous_apply=True)
        self.assertEqual(self.service.execute("confirm_outcome", self.envelope(payload), scheduler)["status"], "forbidden")
        self.assertFalse(self.command("confirm_outcome", dict(payload, reported=False))["ok"])
        self.assertFalse(self.command("confirm_outcome", dict(payload, completion="skipped"))["ok"])
        self.report()
        skipped = self.command("confirm_outcome", dict(payload, id="skip", completion="skipped", report_ids=["report"]))
        self.assertTrue(skipped["ok"], skipped)
        with self.db.transaction(self.lease) as tx:
            activity = tx.get("activity", "activity")
            tx.put("activity", "activity", self.principal.athlete_id, dict(activity["payload"], sport="cycling"), 1)
        links = [{"activity_id": "activity", "role": "whole", "exclusive": True}]
        self.assertFalse(self.command("confirm_outcome", self.confirm_payload("s2", event_id="wrong-sport", links=links))["ok"])
        modified = self.command("confirm_outcome", self.confirm_payload("s2", event_id="explicit-bike", completion="modified", actual_sport="cycling", links=links))
        self.assertTrue(modified["ok"], modified)

    def test_archived_future_intent_does_not_block_active_plan_schedule(self):
        with self.db.transaction(self.lease) as tx:
            tx.put("plan", "archive", self.principal.athlete_id, {"title": "Preserved superseded plan", "goal_ids": [], "dependencies": {}, "active": False}, 0)
            tx.put("session", "archived-future", self.principal.athlete_id, {"plan_id": "archive", "sport": "running", "date": "2026-12-06", "duration_minutes": 999, "instructions": "Preserved old future intent"}, 0)
        result = self.command("move_session", {"id": "active-move", "reported": True, "session_id": "s1", "session_revision": 1, "expected_outcome_id": None, "from_date": "2026-12-04", "to_date": "2026-12-06", "experienced_date": None})
        self.assertTrue(result["ok"], result)


if __name__ == "__main__":
    unittest.main()
