"""M3 facade contracts against real persisted synthetic detail and job records."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
import unittest

from multisport_coach.adapters import StandaloneAdapter, HomeAssistantAdapter, MCPAdapter
from multisport_coach.application import CoachService
from multisport_coach.domain import DomainError, Principal
from multisport_coach.ingestion_contracts import normalize_detail, normalize_summary
from multisport_coach.storage import Database, digest
from multisport_coach.storage.ingestion_repository import IngestionRepository


def normalized(account="account", provider_id="7", version="fixture/1", count=6):
    components = {name: {"availability": "available" if name == "samples" else "not_recorded", "source": "garmin_personal", "parse_complete": True, "capability_supported": True, "field_coverage": {}, "units": {}} for name in ("samples", "laps", "split_groups", "zones")}
    components["samples"]["units"] = {"elapsed_seconds": "seconds", "distance_m": "metres", "heart_rate_bpm": "bpm"}
    components["samples"]["field_coverage"] = {"heart_rate_bpm": {"availability": "partial", "known_count": count - 1, "missing_count": 1}}
    samples = [{"elapsed_seconds": index * 30, "distance_m": index * 50 if index != 1 else None, "heart_rate_bpm": None if index == 0 else 0 if index == 1 else 145, "timer_running_fraction": 0 if index == 1 else 1, "moving_state": "unknown", "gap": False} for index in range(count)]
    return {"schema_version": 1, "source_identity": {"provider": "garmin", "account_scope": account, "source_activity_id": provider_id, "source": "garmin_personal", "metrics_source": "garmin_personal", "stream_source": "garmin_personal"}, "source_hash": "fixture-source-hash", "normalizer_version": version, "components": components, "samples": samples, "laps": [], "split_groups": [], "zone_snapshots": [], "zone_durations": [], "relationships": [], "metadata": {"sport": "running", "bucket_seconds": 30, "time_basis": "elapsed_bucket_start", "distance_basis": "last_observed_cumulative", "source_format": "synthetic", "session_structure": "single_session", "recorded_at": "2026-12-01T12:00:00+00:00"}}


class DetailContracts(unittest.TestCase):
    def test_shared_dto_independent_copy_null_zero_and_known_absence(self):
        original = normalized()
        result = normalize_detail(original)
        result["samples"][1]["heart_rate_bpm"] = 99
        self.assertEqual(original["samples"][1]["heart_rate_bpm"], 0)
        self.assertIsNone(result["samples"][0]["heart_rate_bpm"])
        original["components"]["laps"].pop("parse_complete")
        with self.assertRaises(DomainError):
            normalize_detail(original)

    def test_summary_metrics_preserve_time_bases_and_reject_raw_location(self):
        value = {"source": "garmin_personal", "sport": "triathlon", "source_type": "multi_sport", "distance_m": 10000, "elapsed_duration_seconds": 4000, "timer_duration_seconds": 3500, "moving_duration_seconds": None, "duration_seconds": 4000, "elevation_gain_m": 200, "avg_heart_rate_bpm": 140, "max_heart_rate_bpm": 170, "avg_power_w": 0, "normalized_power_w": None, "training_load": None, "coverage": {"duration_basis": "elapsed"}}
        result = normalize_summary(value)
        self.assertEqual(result["elapsed_duration_seconds"], 4000)
        self.assertEqual(result["timer_duration_seconds"], 3500)
        self.assertIsNone(result["moving_duration_seconds"])
        self.assertEqual(result["avg_power_w"], 0)
        for key, invalid in (("gps", []), ("avg_power_w", -1), ("training_load", True)):
            with self.assertRaises(DomainError):
                normalize_summary(dict(value, **{key: invalid}))

    def test_unassociated_boundary_counters_are_preserved_without_leg_inference(self):
        value = normalized(count=3)
        value["samples"] = [
            {"elapsed_seconds": 0, "session_distance_m": 0, "distance_m": None, "source_session_index": 0, "association": "recorded_session"},
            {"elapsed_seconds": 30, "session_distance_m": 200, "distance_m": None, "source_index": 1, "association": "unassociated_boundary"},
            {"elapsed_seconds": 30, "session_distance_m": 0, "distance_m": None, "source_index": 2, "association": "unassociated_boundary"},
            {"elapsed_seconds": 60, "session_distance_m": 100, "distance_m": None, "source_session_index": 1, "association": "recorded_session"},
        ]
        value["metadata"]["distance_basis"] = "component_local_last_cumulative_no_parent_offset"
        result = normalize_detail(value)
        self.assertEqual([row["session_distance_m"] for row in result["samples"]], [0, 200, 0, 100])
        self.assertIsNone(result["samples"][1].get("source_session_index"))
        value["samples"][1]["source_session_index"] = 0
        with self.assertRaises(DomainError):
            normalize_detail(value)

    def test_reject_unbounded_or_location_or_unknown_vocabulary(self):
        for change in (lambda value: value["samples"][0].update(latitude=51), lambda value: value["components"]["samples"].update(availability="failed"), lambda value: value["metadata"].update(raw_provider_payload={"gps": []}), lambda value: value["samples"].append(value["samples"][0]), lambda value: value["samples"][1].update(heart_rate_bpm=float("nan"))):
            value = normalized()
            change(value)
            with self.assertRaises(DomainError):
                normalize_detail(value)
        value = normalized()
        value["samples"] = [{"elapsed_seconds": index} for index in range(50001)]
        with self.assertRaises(DomainError):
            normalize_detail(value)


class SavedQueryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "fixture.sqlite")
        self.db.initialize()
        self.lease = self.db.acquire_lease("fixture-owner", ttl=600)
        self.repo = IngestionRepository(self.db)
        self.principal = Principal("local", "human", "fictional-athlete")
        self.service = CoachService(self.db, self.lease, clock=lambda: "2026-12-01T12:00:00+00:00", ingestion_repository=self.repo)
        self.adapters = [kind(self.service, self.principal) for kind in (StandaloneAdapter, HomeAssistantAdapter, MCPAdapter)]
        self.human = self.adapters[0]
        self.activity, self.job_id = self.summary("account", "7")

    def summary(self, account, provider_id, source="garmin_personal", athlete=None):
        athlete = athlete or self.principal.athlete_id
        with self.db.transaction(self.lease) as tx:
            self.repo.register_account(tx, athlete, account, "garmin")
        self.repo.create_run(self.lease, account, "fixture-run", deadline=time.time() + 300, activity_limit=100)
        with self.db.transaction(self.lease) as tx:
            result = self.repo.commit_summary_page(tx, account, "fixture-run", "page", [{"source_activity_id": provider_id, "payload": {"sport": "running", "source": source, "metrics_source": source, "stream_source": source, "distance_m": 250, "training_load": None}}], None, normalizer_version="fixture/1")
        return result["activities"][0]["activity_id"], result["activities"][0]["job_id"]

    def commit(self, value=None, account="account", activity=None, version="fixture/1"):
        value = value or normalized(account=account, version=version)
        activity = activity or self.activity
        if version != "fixture/1":
            with self.db.transaction(self.lease) as tx:
                row = tx.get("activity", activity)
                self.repo.enqueue_detail(tx, account, activity, value["source_identity"]["source_activity_id"], row["revision"], normalizer_version=version)
        claim = self.repo.claim_detail(self.lease, account, "fixture-worker", "fixture-run")
        self.assertIsNotNone(claim)
        return self.repo.commit_detail(self.lease, claim, claim.activity_revision, value)

    def durable_state(self):
        with self.db.read() as tx:
            tables = [row[0] for row in tx.connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {name: digest(sorted([list(row) for row in tx.connection.execute('SELECT * FROM "' + name.replace('"', '""') + '"')], key=repr)) for name in tables}

    def query(self, adapter=None, **params):
        return (adapter or self.human).query("activity_details", identity={"activity_id": self.activity}, **params)

    def test_saved_queries_three_adapters_independent_pages_and_no_writes(self):
        value = normalized(count=7)
        value["laps"] = [{"ordinal": index, "duration_seconds": 30, "heart_rate_bpm": None} for index in range(4)]
        value["split_groups"] = [{"ordinal": index, "duration_seconds": 60, "split_count": 2, "split_type": "INTERVAL_ACTIVE"} for index in range(3)]
        value["components"]["laps"]["availability"] = "available"
        value["components"]["split_groups"]["availability"] = "available"
        self.commit(value)
        stored_before = self.durable_state()
        results = [self.query(adapter, components={"samples": {"limit": 2}, "laps": {"limit": 1}}) for adapter in self.adapters]
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])
        first = results[0]["value"]["components"]
        self.assertFalse(first["split_groups"]["requested"])
        self.assertEqual(first["split_groups"]["content"]["availability"], "available")
        self.assertEqual(len(first["samples"]["items"]), 2)
        second = self.query(components={"samples": {"limit": 2, "cursor": first["samples"]["next_cursor"]}, "laps": {"limit": 2, "cursor": first["laps"]["next_cursor"]}})["value"]["components"]
        self.assertEqual([row["index"] for row in second["samples"]["items"]], [2, 3])
        self.assertEqual([row["index"] for row in second["laps"]["items"]], [1, 2])
        self.assertIsNone(first["samples"]["items"][0]["heart_rate_bpm"])
        self.assertEqual(first["samples"]["items"][1]["heart_rate_bpm"], 0)
        self.assertEqual(first["samples"]["items"][1]["timer_running_fraction"], 0)
        self.assertEqual(first["samples"]["items"][1]["moving_state"], "unknown")
        self.assertFalse(results[0]["readiness"]["ai_ready"])
        self.assertEqual(stored_before, self.durable_state())

    def test_identity_scope_alias_and_excluded_sources(self):
        self.commit()
        other_activity, _ = self.summary("second-account", "7")
        direct = self.human.query("activity_details", identity={"provider": "garmin", "account_scope": "account", "source_activity_id": "7"})
        other = self.human.query("activity_details", identity={"provider": "garmin", "account_scope": "second-account", "source_activity_id": "7"})
        self.assertEqual(direct["value"]["activity"]["id"], self.activity)
        self.assertEqual(other["value"]["activity"]["id"], other_activity)
        with self.db.transaction(self.lease) as tx:
            tx.alias("legacy_activity", "legacy-seven", "activity", self.activity)
        alias = self.human.query("activity_details", identity={"legacy_alias": {"namespace": "legacy_activity", "external_id": "legacy-seven", "account_scope": "account"}})
        self.assertEqual(alias["value"]["activity"]["id"], self.activity)
        outsider = StandaloneAdapter(self.service, replace(self.principal, athlete_id="outsider"))
        with self.assertRaises(DomainError):
            self.query(outsider)
        excluded, _ = self.summary("excluded-account", "7", source="legacy_connector")
        for adapter in self.adapters:
            with self.assertRaises(DomainError):
                adapter.query("activity_details", identity={"activity_id": excluded}, components={"samples": {"limit": 1}})
        with self.assertRaises(DomainError):
            self.human.query("activity_details", identity={"source_activity_id": "7"})

    def test_corrected_detail_and_cursor_scope_restart(self):
        self.commit()
        first = self.query(components={"samples": {"limit": 2}})["value"]["components"]["samples"]["next_cursor"]
        altered = dict(first, component="laps")
        with self.assertRaises(DomainError):
            self.query(components={"samples": {"limit": 2, "cursor": altered}})
        corrected = normalized(version="fixture/2")
        corrected["samples"][2]["heart_rate_bpm"] = 146
        self.commit(corrected, version="fixture/2")
        with self.assertRaises(DomainError) as caught:
            self.query(components={"samples": {"limit": 2, "cursor": first}})
        self.assertEqual(caught.exception.code, "stale_revision")
        with self.assertRaises(DomainError):
            self.query(components={"samples": {"limit": 201}})

    def test_historical_detail_reappearance_does_not_revive_old_cursor(self):
        original = normalized()
        first = self.commit(deepcopy(original))
        cursor = self.query(components={"samples": {"limit": 2}})["value"]["components"]["samples"]["next_cursor"]
        self.repo.retry_detail(self.lease, "account", self.job_id)
        changed = deepcopy(original)
        changed["samples"][2]["heart_rate_bpm"] = 146
        self.commit(changed)
        self.repo.retry_detail(self.lease, "account", self.job_id)
        restored = self.commit(deepcopy(original))
        self.assertEqual(first["detail_set_id"], restored["detail_set_id"])
        latest = self.query()["value"]
        self.assertEqual(latest["last_successful_detail"]["revision"], 1)
        self.assertEqual(latest["detail_freshness"]["current_detail_revision"], 3)
        with self.assertRaises(DomainError) as caught:
            self.query(components={"samples": {"limit": 2, "cursor": cursor}})
        self.assertEqual(caught.exception.code, "stale_revision")

    def test_prior_good_detail_and_latest_failed_attempt_are_separate(self):
        good = self.commit()
        with self.db.transaction(self.lease) as tx:
            self.repo.enqueue_detail(tx, "account", self.activity, "7", 1, normalizer_version="fixture/failed")
        claim = self.repo.claim_detail(self.lease, "account", "fixture-worker", "fixture-run")
        self.repo.fail_detail(self.lease, claim, "network_timeout", state="retry_wait", next_at=time.time() + 60)
        result = self.query(components={"samples": {"limit": 1}})["value"]
        self.assertEqual(result["last_successful_detail"]["detail_set_id"], good["detail_set_id"])
        self.assertEqual(result["latest_fetch_job"]["state"], "retry_wait")
        self.assertEqual(len(result["components"]["samples"]["items"]), 1)
        job = self.human.query("get_ingest_job", job_id=claim.job_id)["value"]
        self.assertEqual(job["error_code"], "network_timeout")
        self.assertNotIn("worker", job)
        self.assertNotIn("token", job)

    def test_zone_scopes_and_unmapped_provider_seconds_preserved(self):
        value = normalized()
        value["zone_snapshots"] = [{"scope": "activity_recorded", "source": "garmin_personal", "unit": "bpm", "boundaries": [{"zone": 1, "min_bpm": 80, "max_bpm": 120}], "method": "fit_hr_zone_upper_bounds"}, {"scope": "garmin_current_at_sync", "source": "garmin_personal", "unit": "bpm", "boundaries": [{"zone": 1, "min_bpm": 90, "max_bpm": 130}]}]
        value["zone_durations"] = [{"scope": "provider_recorded", "source": "garmin_personal", "unit": "seconds", "values": {"source_index_0": 0, "source_index_1": None}, "method": "fit_array_index_unmapped", "missing_reason": "zone_index_mapping_unknown"}]
        value["components"]["zones"]["availability"] = "partial"
        self.commit(value)
        with self.db.transaction(self.lease) as tx:
            tx.put("profile", "profile", self.principal.athlete_id, {"timezone": "Europe/London", "mode": "advanced", "sport_zones": {"running": {"unit": "bpm", "bounds": [100, 140], "source": "configured"}}}, 0)
        result = self.query()["value"]
        self.assertEqual(result["last_successful_detail"]["zone_snapshots"][0]["boundaries"][0]["max_bpm"], 120)
        self.assertEqual(result["last_successful_detail"]["zone_snapshots"][1]["boundaries"][0]["max_bpm"], 130)
        self.assertEqual(result["coach_profile_zones"]["zones"]["running"]["bounds"], [100, 140])
        self.assertEqual(result["last_successful_detail"]["zone_durations"][0]["values"]["source_index_0"], 0)
        self.assertIsNone(result["last_successful_detail"]["zone_durations"][0]["values"]["source_index_1"])

    def test_response_cap_and_large_component_page_bound(self):
        value = normalized(count=205)
        huge_finite = 10 ** 300
        for sample in value["samples"]:
            for key in ("distance_m", "heart_rate_bpm", "speed_mps", "elevation_m", "cadence_rpm", "power_w", "coverage_seconds", "session_distance_m"):
                sample[key] = huge_finite
            sample["channel_counts"] = {key: huge_finite for key in ("distance_m", "heart_rate_bpm", "speed_mps", "elevation_m", "cadence_rpm", "power_w", "coverage_seconds")}
        self.commit(value)
        with self.assertRaises(DomainError) as caught:
            self.query(components={"samples": {"limit": 200}})
        self.assertEqual(caught.exception.code, "invalid_input")
        small = self.query(components={"samples": {"limit": 1}})
        self.assertEqual(len(small["value"]["components"]["samples"]["items"]), 1)
        self.assertIsNotNone(small["value"]["components"]["samples"]["next_cursor"])

    def test_real_worker_fixture_saved_reads_do_not_fetch_again(self):
        from multisport_coach.ingestion.worker import IngestionWorker
        from multisport_coach.ingestion.normalizer import normalize_messages
        identity = {"provider": "garmin", "account_scope": "worker-account", "source_activity_id": "opaque-worker", "source": "garmin_personal", "metrics_source": "garmin_personal", "stream_source": "garmin_personal"}
        origin = datetime(2026, 12, 1, tzinfo=timezone.utc)
        messages = [("session", {"start_time": origin, "timestamp": origin + timedelta(seconds=120), "sport": "running", "total_elapsed_time": 120, "total_distance": 400})]
        messages += [("record", {"timestamp": origin + timedelta(seconds=index * 30), "distance": index * 100, "heart_rate": 140 + index, "position_lat": "must_not_escape"}) for index in range(5)]

        class FixtureSource:
            account_scope = "worker-account"
            calls = 0

            def set_meter(inner, meter):
                inner.meter = meter

            def discover(inner, start_date, end_date, cursor, limit):
                inner.calls += 1
                inner.meter.reserve("fixture-discover")
                inner.meter.record("fixture-discover", bytes_received=300, status=200)
                return {"items": [{"source_activity_id": "opaque-worker", "payload": {"source": "garmin_personal", "metrics_source": "garmin_personal", "stream_source": "garmin_personal", "sport": "running", "distance_m": 400, "elapsed_duration_seconds": 120, "timer_duration_seconds": None, "moving_duration_seconds": None, "elevation_gain_m": 0, "avg_heart_rate_bpm": 142, "training_load": None}}], "next_cursor": None}

            def fetch_detail(inner, provider_id):
                inner.calls += 1
                inner.meter.reserve("fixture-detail")
                inner.meter.record("fixture-detail", bytes_received=600, status=200)
                return b"synthetic-parsed-message-seam", identity

        source = FixtureSource()
        with self.db.transaction(self.lease) as tx:
            self.repo.register_account(tx, self.principal.athlete_id, "worker-account", "garmin")
        worker = IngestionWorker(self.db, self.repo, self.lease, source, normalizer=lambda content, source_identity, normalizer_version: normalize_messages(messages, source_identity, source_hash="synthetic-message-fixture", normalizer_version=normalizer_version))
        run_id = worker.start_run("worker-account", run_id="worker-run")
        discovery = worker.discover_page("worker-account", run_id, start_date="2026-12-01", end_date="2026-12-02")
        result = worker.process_one("worker-account", run_id)
        self.assertEqual(result["status"], "succeeded", result)
        calls_after_work = source.calls
        activity_id = discovery["activities"][0]["activity_id"]
        for adapter in self.adapters:
            detail = adapter.query("activity_details", identity={"activity_id": activity_id}, components={"samples": {"limit": 2}})
            self.assertTrue(detail["value"]["components"]["samples"]["items"])
            self.assertEqual(detail["value"]["activity"]["payload"]["elapsed_duration_seconds"], 120)
            self.assertIsNone(detail["value"]["activity"]["payload"]["timer_duration_seconds"])
            self.assertNotIn("position_lat", str(detail))
            status = adapter.query("ingest_status", account_scope="worker-account")["value"]
            self.assertEqual(status["model_dispatches"], 0)
        self.assertEqual(source.calls, calls_after_work)

    def test_actual_tick_retains_three_saved_discovery_phases_across_adapters(self):
        from multisport_coach.ingestion.worker import IngestionWorker

        class EmptySource:
            account_scope = "status-account"
            calls = 0

            def set_meter(inner, meter):
                inner.meter = meter

            def discover(inner, start_date, end_date, cursor, limit):
                inner.calls += 1
                key = "empty-discovery-" + str(inner.calls)
                inner.meter.reserve(key)
                inner.meter.record(key, bytes_received=2, status=200, complete=True)
                return {"items": [], "next_cursor": None}

            def fetch_detail(inner, provider_id):
                raise AssertionError("An empty discovery must not fetch an activity")

        with self.db.transaction(self.lease) as tx:
            self.repo.register_account(tx, self.principal.athlete_id, "status-account", "garmin")
        source = EmptySource()
        worker = IngestionWorker(self.db, self.repo, self.lease, source)
        tick = worker.tick("status-account", start_date="2026-12-01", end_date="2026-12-02", history_start="2026-01-01", history_end="2026-12-01")
        self.assertEqual(tick["status"], "bounded_tick_complete", tick)
        self.assertEqual(source.calls, 3)
        responses = [adapter.ingest_status("status-account") for adapter in self.adapters]
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[1], responses[2])
        value = responses[0]["value"]
        self.assertEqual([row["phase"] for row in value["summary"]["runs"]], ["summary_discovery"])
        self.assertEqual([row["phase"] for row in value["history"]["runs"]], ["history_identity_verification", "history_enumeration"])
        runs = value["summary"]["runs"] + value["history"]["runs"]
        self.assertEqual(len({row["scope_id"] for row in runs}), 3)
        self.assertTrue(all(row["state"] == "succeeded" and row["completed_at"] is not None for row in runs))
        self.assertEqual(source.calls, 3)

    def test_status_saved_only_and_account_scoped(self):
        self.commit()
        responses = [adapter.ingest_status("account") for adapter in self.adapters]
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[1], responses[2])
        self.assertEqual(responses[0]["value"]["model_dispatches"], 0)
        self.assertFalse(responses[0]["value"]["read_side_effects"])
        self.assertIn("summary", responses[0]["value"])
        self.assertIn("history", responses[0]["value"])
        self.assertIn("details", responses[0]["value"])
        outsider = StandaloneAdapter(self.service, replace(self.principal, athlete_id="outsider"))
        with self.assertRaises(DomainError):
            outsider.query("ingest_status", account_scope="account")


if __name__ == "__main__":
    unittest.main()
