"""Offline behavioral contracts: real SQLite transactions, no providers or host setup."""
import concurrent.futures
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from multisport_coach.application import CoachService
from multisport_coach.adapters import StandaloneAdapter, HomeAssistantAdapter, MCPAdapter
from multisport_coach.domain import DomainError, Principal
from multisport_coach.storage import Database


class ServiceContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.counter = 0
        self.principal = Principal("local", "human-actor", "fictional-athlete")
        self.db, self.service = self.create_service("main")
        self.human = StandaloneAdapter(self.service, self.principal)
        self.seed(self.human)

    def create_service(self, name):
        db = Database(Path(self.temp.name) / (name + ".sqlite"))
        db.initialize()
        lease = db.acquire_lease("fixture", ttl=300)
        return db, CoachService(db, lease, clock=lambda: "2026-12-01T12:00:00+00:00")

    def envelope(self, adapter, payload, expected=None, request_id=None):
        self.counter += 1
        return {"api_version": 1, "request_id": request_id or f"request-{self.counter}", "expected_revisions": expected if expected is not None else adapter.query("context")["revisions"], "payload": payload}

    def put(self, adapter, kind, entity_id, data):
        revisions = adapter.query("context")["revisions"]
        revisions.setdefault(f"{kind}:{entity_id}", 0)
        result = adapter.command("upsert", self.envelope(adapter, {"kind": kind, "id": entity_id, "data": data}, revisions))
        self.assertTrue(result["ok"], result)
        return result

    def seed(self, adapter):
        self.put(adapter, "profile", "profile", {"timezone": "Europe/London"})
        self.put(adapter, "availability", "availability", {"timezone": "Europe/London", "weekly_minutes": {str(n): 90 for n in range(7)}})
        self.put(adapter, "event", "event", {"sport": "running", "date": "2027-05-02"})
        self.put(adapter, "goal", "goal", {"priority": "B", "sport": "running", "description": "Finish fictional event", "event_id": "event"})
        deps = adapter.query("context")["revisions"]
        self.put(adapter, "plan", "plan", {"title": "Fictional plan", "goal_ids": ["goal"], "dependencies": deps, "active": True})
        self.put(adapter, "session", "session", {"plan_id": "plan", "sport": "running", "date": "2026-12-02", "duration_minutes": 30, "distance_m": None, "instructions": "Easy effort as already prescribed"})

    def candidate(self, adapter, proposal_id="proposal", duration=40):
        data = dict(adapter.query("get", kind="session", entity_id="session")["value"]["payload"], duration_minutes=duration)
        payload = {"id": proposal_id, "summary": "Athlete requested revision", "changes": [{"kind": "session", "id": "session", "data": data}]}
        result = adapter.command("submit_proposal", self.envelope(adapter, payload))
        self.assertTrue(result["ok"], result)
        return result

    def apply_envelope(self, adapter, proposal_id="proposal", request_id="apply"):
        revisions = adapter.query("context")["revisions"]
        revisions[f"proposal:{proposal_id}"] = 1
        return self.envelope(adapter, {"proposal_id": proposal_id}, revisions, request_id)

    def test_three_adapter_results_and_shared_durable_state(self):
        results = []
        for index, adapter_type in enumerate((StandaloneAdapter, HomeAssistantAdapter, MCPAdapter)):
            db, service = self.create_service(f"parity-{index}")
            human = StandaloneAdapter(service, self.principal)
            self.seed(human)
            adapter = adapter_type(service, self.principal)
            envelope = self.envelope(adapter, {"kind": "report", "id": "report", "data": {"date": "2026-12-02", "rpe": None, "comment": "Explicit athlete report", "session_id": "session"}}, {**adapter.query("context")["revisions"], "report:report": 0}, "same-report")
            report = adapter.command("upsert", envelope)
            candidate = self.candidate(adapter)
            self.assertEqual(human.query("get", kind="report", entity_id="report")["value"], report["value"])
            self.assertEqual(adapter.query("get", kind="session", entity_id="session")["value"]["revision"], 1)
            candidate.pop("request_id")
            results.append((report, candidate, adapter.query("context")))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])

    def test_receipt_replay_before_stale_and_conflict(self):
        self.candidate(self.human)
        envelope = self.apply_envelope(self.human)
        result = self.human.command("apply_proposal", envelope)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result, self.human.command("apply_proposal", envelope))
        altered = dict(envelope, payload={"proposal_id": "other"})
        self.assertEqual(self.human.command("apply_proposal", altered)["status"], "idempotency_conflict")
        with self.db.read() as tx:
            self.assertEqual(tx.get("session", "session")["revision"], 2)

    def test_stale_material_change_and_concurrent_apply(self):
        self.candidate(self.human)
        self.put(self.human, "profile", "profile", {"timezone": "Europe/London", "mode": "low_token"})
        result = self.human.command("apply_proposal", self.apply_envelope(self.human))
        self.assertEqual(result["status"], "stale_revision")
        self.assertEqual(self.human.query("get", kind="session", entity_id="session")["value"]["revision"], 1)
        self.candidate(self.human, "fresh")
        envelope = self.apply_envelope(self.human, "fresh", "concurrent")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.human.command("apply_proposal", envelope), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertTrue(results[0]["ok"], results)
        self.assertEqual(self.human.query("get", kind="session", entity_id="session")["value"]["revision"], 2)

    def test_atomic_candidate_validation_no_partial_effects(self):
        prior = self.human.query("get", kind="session", entity_id="session")["value"]
        data = dict(prior["payload"], duration_minutes=100)
        result = self.human.command("submit_proposal", self.envelope(self.human, {"id": "bad", "summary": "Too long", "changes": [{"kind": "session", "id": "session", "data": data}]}))
        self.assertEqual(result["status"], "invalid_input")
        self.assertEqual(self.human.query("get", kind="session", entity_id="session")["value"], prior)
        with self.db.read() as tx:
            self.assertIsNone(tx.get("proposal", "bad"))

    def test_auth_tenant_installation_and_scheduler_policy(self):
        self.candidate(self.human)
        mcp = MCPAdapter(self.service, self.principal)
        envelope = self.apply_envelope(self.human)
        envelope["payload"]["human_approved"] = True
        self.assertEqual(mcp.command("apply_proposal", envelope)["status"], "forbidden")
        scheduler = StandaloneAdapter(self.service, replace(self.principal, role="scheduler", autonomous_apply=True))
        self.assertEqual(scheduler.command("apply_proposal", self.apply_envelope(self.human))["status"], "forbidden")
        outsider = StandaloneAdapter(self.service, replace(self.principal, athlete_id="other"))
        self.assertEqual(outsider.query("context")["value"]["session"], [])
        with self.assertRaises(DomainError):
            outsider.query("get", kind="session", entity_id="session")
        wrong = StandaloneAdapter(self.service, replace(self.principal, installation_id="wrong"))
        self.assertEqual(wrong.command("upsert", self.envelope(self.human, {}))["status"], "forbidden")

    def test_modes_finish_and_priority_remain_independent(self):
        response = self.human.query("context")
        self.assertFalse(response["readiness"]["ai_ready"])
        self.assertFalse(response["readiness"]["cutover_ready"])
        context = response["value"]
        self.assertEqual(context["profile"][0]["payload"]["mode"], "advanced")
        self.assertEqual(context["goal"][0]["payload"]["priority"], "B")
        self.assertEqual(context["event"][0]["payload"]["outcome_targets"], {"A": None, "B": None, "C": None})
        self.put(self.human, "profile", "profile", {"timezone": "Europe/London", "mode": "low_token"})
        self.assertEqual(self.human.query("get", kind="session", entity_id="session")["value"]["revision"], 1)

    def test_typed_import_drift_then_atomic_apply(self):
        payload = {"id": "import", "summary": "Reviewed typed import", "changes": [{"kind": "report", "id": "import-report", "data": {"date": "2026-12-02", "comment": "Imported explicit report"}}]}
        revisions = {**self.human.query("context")["revisions"], "report:import-report": 0}
        result = self.human.command("preview_import", self.envelope(self.human, payload, revisions))
        self.assertTrue(result["ok"], result)
        with self.db.read() as tx:
            self.assertIsNone(tx.get("report", "import-report"))
        result = self.human.command("commit_import", self.apply_envelope(self.human, "import"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.human.query("get", kind="report", entity_id="import-report")["value"]["revision"], 1)

    def test_constraint_edits_and_reports_do_not_revalidate_history(self):
        self.candidate(self.human)
        self.put(self.human, "availability", "availability", {"timezone": "Europe/London", "weekly_minutes": {"2": 0}})
        self.put(self.human, "report", "report-after-edit", {"date": "2026-12-02", "comment": "Saved despite new schedule conflict"})
        self.assertEqual(self.human.command("apply_proposal", self.apply_envelope(self.human))["status"], "stale_revision")
        historical = {"plan_id": "plan", "sport": "running", "date": "2026-11-01", "duration_minutes": 300, "instructions": "Preserved original intent"}
        self.put(self.human, "session", "historical", historical)
        self.put(self.human, "report", "historical-report", {"date": "2026-11-01", "comment": "History remains reportable"})

    def test_rest_distance_unknown_capacity_and_existing_workout_validator(self):
        self.put(self.human, "availability", "availability", {"timezone": "Europe/London", "weekly_minutes": {"2": 0}})
        self.put(self.human, "session", "rest", {"plan_id": "plan", "sport": "rest", "date": "2026-12-02", "duration_minutes": None, "instructions": "Rest"})
        distance = {"plan_id": "plan", "sport": "running", "date": "2026-12-03", "duration_minutes": None, "distance_m": 5000, "instructions": "Distance already prescribed"}
        result = self.put(self.human, "session", "distance", distance)
        self.assertTrue(any(warning["code"] == "capacity_unverified" and warning["session_id"] == "distance" for warning in result["warnings"]))
        workout = {"name": "Explicit intervals", "sport": "running", "steps": [{"intensity": "active", "duration": {"type": "distance", "metres": 400}, "target": {"type": "open"}}, {"intensity": "recovery", "duration": {"type": "time", "seconds": 60}, "target": {"type": "open"}}]}
        self.put(self.human, "session", "workout", dict(distance, workout=workout, date="2026-12-04"))
        saved = self.human.query("get", kind="session", entity_id="workout")["value"]["payload"]
        self.assertEqual(saved["workout"], workout)
        invalid = dict(workout, sport="cycling")
        envelope = self.envelope(self.human, {"kind": "session", "id": "invalid-workout", "data": dict(distance, workout=invalid)}, {**self.human.query("context")["revisions"], "session:invalid-workout": 0})
        self.assertEqual(self.human.command("upsert", envelope)["status"], "invalid_input")
        blocked = dict(distance, date="2026-12-02")
        envelope = self.envelope(self.human, {"kind": "session", "id": "blocked", "data": blocked}, {**self.human.query("context")["revisions"], "session:blocked": 0})
        self.assertEqual(self.human.command("upsert", envelope)["status"], "invalid_input")

    def test_same_actor_cross_athlete_request_cannot_replay_private_receipt(self):
        envelope = self.envelope(self.human, {"kind": "report", "id": "private-report", "data": {"date": "2026-12-02", "comment": "Private reported fact"}}, {"report:private-report": 0}, "same-actor-key")
        original = self.human.command("upsert", envelope)
        self.assertTrue(original["ok"], original)
        outsider = StandaloneAdapter(self.service, replace(self.principal, athlete_id="other"))
        result = outsider.command("upsert", envelope)
        self.assertFalse(result["ok"], result)
        self.assertNotIn("value", result)

    def test_distinct_concurrent_apply_requests_have_one_effect(self):
        self.candidate(self.human)
        first = self.apply_envelope(self.human, request_id="first")
        second = self.apply_envelope(self.human, request_id="second")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda envelope: self.human.command("apply_proposal", envelope), (first, second)))
        self.assertEqual(sum(result["ok"] for result in results), 1)
        self.assertEqual([result["status"] for result in results if not result["ok"]], ["stale_revision"])
        self.assertEqual(self.human.query("get", kind="session", entity_id="session")["value"]["revision"], 2)

    def test_large_history_bounded_watermarks_pagination_and_stale_addition(self):
        with self.db.transaction(self.service.lease) as tx:
            for index in range(1105):
                tx.put("activity", f"activity-{index:04}", self.principal.athlete_id, {"sport": "running", "source": "garmin_personal", "account_scope": "fictional", "training_load": None}, 0)
        context = self.human.query("context")
        self.assertEqual(len(context["value"]["activities"]), 100)
        self.assertLess(len(context["revisions"]), 200)
        page = self.human.query("list", kind="activity", limit=25)
        self.assertEqual(len(page["value"]["items"]), 25)
        second = self.human.query("list", kind="activity", limit=25, cursor=page["value"]["next_cursor"])
        self.assertTrue(set(row["id"] for row in page["value"]["items"]).isdisjoint(row["id"] for row in second["value"]["items"]))
        self.candidate(self.human, "large-history")
        result = self.human.command("apply_proposal", self.apply_envelope(self.human, "large-history"))
        self.assertTrue(result["ok"], result)
        self.candidate(self.human, "before-addition")
        with self.db.transaction(self.service.lease) as tx:
            tx.put("activity", "new-material", self.principal.athlete_id, {"sport": "running", "source": "garmin_personal", "account_scope": "fictional"}, 0)
        result = self.human.command("apply_proposal", self.apply_envelope(self.human, "before-addition", "after-addition"))
        self.assertEqual(result["status"], "stale_revision")
        with self.assertRaises(DomainError) as caught:
            self.human.query("list", kind="activity", limit=25, cursor=page["value"]["next_cursor"])
        self.assertEqual(caught.exception.code, "stale_revision")

    def test_mixed_source_filter_all_reads_and_private_fields(self):
        with self.db.transaction(self.service.lease) as tx:
            for entity_id, source, scope in (("trusted", "garmin_personal", "fictional"), ("unknown", None, "fictional"), ("restricted", "legacy_connector", "fictional"), ("unbound", "garmin_personal", "legacy-unbound")):
                tx.put("activity", entity_id, self.principal.athlete_id, {"sport": "running", "source": source, "account_scope": scope, "training_load": None, "raw_gps": "private"}, 0)
        for adapter in (self.human, HomeAssistantAdapter(self.service, self.principal), MCPAdapter(self.service, self.principal)):
            result = adapter.query("list", kind="activity")
            self.assertEqual([row["id"] for row in result["value"]["items"]], ["trusted"])
            self.assertNotIn("raw_gps", result["value"]["items"][0]["payload"])
            self.assertEqual([row["id"] for row in adapter.query("context")["value"]["activities"]], ["trusted"])
            with self.assertRaises(DomainError):
                adapter.query("get", kind="activity", entity_id="unknown")
        self.assertEqual(self.human.query("audit_activities")["value"]["total"], 4)
        with self.assertRaises(DomainError):
            MCPAdapter(self.service, self.principal).query("audit_activities")


if __name__ == "__main__":
    unittest.main()
