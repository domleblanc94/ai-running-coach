"""Synthetic HTTP/FIT ingestion rehearsals; no real account or network access."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import uuid
import unittest
from unittest.mock import patch

from garmin_personal_api import GarminPersonalClient, GarminPersonalError
from multisport_coach.storage import Database, StorageError
from multisport_coach.storage.ingestion_repository import IngestionRepository
from multisport_coach.ingestion.provider import GarminSourceAdapter, MeteredSession, SourcePayloadError
from multisport_coach.ingestion.normalizer import normalize_messages, normalize_archive, NORMALIZER_VERSION
from multisport_coach.ingestion.worker import IngestionWorker, SourcePolicy
from multisport_coach.backup import create_backup, restore_backup
from multisport_coach.storage.database import MIGRATIONS
from test_garmin_detail_backfill import fixture


IDENTITY = {"provider": "garmin", "account_scope": "synthetic-account", "source_activity_id": "7001", "source": "garmin_personal", "metrics_source": "garmin_personal", "stream_source": "garmin_personal"}


def messages():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [("session", {"start_time": start, "total_elapsed_time": 90, "sport": "running", "time_in_hr_zone": [0, 15]}),
            ("record", {"timestamp": start, "distance": 0, "heart_rate": 0, "power": 0, "cadence": 0, "position_lat": 123}),
            ("record", {"timestamp": start + timedelta(seconds=70), "distance": 100, "heart_rate": 130}),
            ("hr_zone", {"message_index": 0, "high_bpm": 140})]


class Response:
    def __init__(self, body=b"", status=200, headers=None):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status_code, self.headers, self.closed = status, headers or {}, False

    @property
    def text(self):
        raise AssertionError("Underlying text bypassed metered bounded body")

    def iter_content(self, chunk_size=65536, **kwargs):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset:offset + chunk_size]

    def close(self):
        self.closed = True


class Transport:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("stream"), kwargs.get("params")))
        if not self.responses:
            raise AssertionError("Unexpected synthetic HTTP request")
        return self.responses.pop(0)

    def close(self):
        pass


class IngestionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".synthetic-workspace").touch()
        self.now = time.time()
        self.db = Database(self.root / "canonical.sqlite")
        self.db.initialize()
        self.lease = self.db.acquire_lease("synthetic-worker", now=self.now, ttl=10000)
        self.repo = IngestionRepository(self.db)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.register_account(tx, "synthetic-athlete", "synthetic-account", "garmin")

    def client_source(self, responses, *, cached=False):
        transport = Transport(responses)
        client = GarminPersonalClient("synthetic-key", self.root / ("synthetic-token-cache-" + uuid.uuid4().hex + ".json"), session=transport, clock=lambda: self.now)
        if cached:
            client.cache = {"fingerprint": client.fingerprint, "access_token": "synthetic-cached-token", "expires_at": self.now + 3600}
        binding = {"source_identity": client.fingerprint, "base_url": client.base_url, "account_scope": "synthetic-account"}
        with self.db.transaction(self.lease, now=self.now) as tx:
            current = tx.connection.execute("SELECT binding_fingerprint,base_url FROM ingest_accounts WHERE account_id='synthetic-account'").fetchone()
            if current["binding_fingerprint"] is None:
                self.repo.reconcile_account_binding(tx, "synthetic-account", expected_fingerprint=None, expected_base_url=None,
                                                    binding_fingerprint=client.fingerprint, base_url=client.base_url)
        return GarminSourceAdapter(client, "synthetic-account", binding=binding), transport

    def jwt(self):
        payload = base64.urlsafe_b64encode(json.dumps({"exp": self.now + 3600}).encode()).decode().rstrip("=")
        return ("synthetic." + payload + ".signature").encode()

    def seed(self, source, *, run="seed"):
        self.repo.create_run(self.lease, "synthetic-account", run, deadline=self.now + 300, now=self.now)
        with self.db.transaction(self.lease, now=self.now) as tx:
            return self.repo.commit_summary_page(tx, "synthetic-account", run, "0", [source.summary({"activityId": 7001, "activityType": {"typeKey": "running"}, "distance": 0})], None,
                                                 normalizer_version=NORMALIZER_VERSION, scope_id="summary:" + run)

    def test_actual_client_token_summary_metadata_archive_all_http_and_bytes_metered(self):
        archive = fixture()[1]
        responses = [Response(self.jwt()), Response([{"activityId": 7001, "activityType": {"typeKey": "trail_running"}, "distance": 1000, "activityTrainingLoad": 0}]),
                     Response({"activityId": 7001, "activityTypeDTO": {"typeKey": "trail_running"}, "summaryDTO": {"distance": 1000, "averageHR": 145, "hrTimeInZone_1": 0},
                               "splitSummaries": [{"splitType": "INTERVAL_ACTIVE", "noOfSplits": 4, "distance": 1000, "duration": 300}]}), Response(archive)]
        expected_bytes = sum(len(response.body) for response in responses)
        source, transport = self.client_source(responses)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        run = worker.start_run("synthetic-account")
        worker.discover_page("synthetic-account", run, start_date="2026-01-01", end_date="2026-01-02")
        result = worker.process_one("synthetic-account", run)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(len(transport.calls), 4)
        self.assertTrue(all(response.closed for response in responses))
        with self.db.read() as tx:
            budget = tx.connection.execute("SELECT * FROM ingest_runs WHERE run_id=?", (run,)).fetchone()
            self.assertEqual(budget["http_used"], 4)
            self.assertEqual(budget["bytes_used"], expected_bytes)
            self.assertEqual(budget["bytes_reserved"], 0)
            activity = tx.list("activity")[0]
            detail = self.repo.current_detail(tx, "synthetic-athlete", activity["id"])
            self.assertEqual(detail["metadata"]["summary_metrics"]["avg_heart_rate_bpm"], 145)
            self.assertEqual(detail["components"]["split_groups"]["record_count"], 1)
            self.assertEqual(detail["zone_durations"][-1]["values"]["1"], 0)
            page = self.repo.page_detail(tx, "synthetic-athlete", detail["detail_set_id"], "samples")
            self.assertTrue(page["items"])
            self.assertNotIn("position", json.dumps(detail) + json.dumps(page))
        self.assertFalse(any(path.suffix.lower() in {".fit", ".zip"} for path in self.root.rglob("*")))

    def test_cached_get401_renews_once_without_early_auth_pause(self):
        responses = [Response(status=401), Response(self.jwt()), Response({"activityId": 7001}), Response(fixture()[1])]
        source, transport = self.client_source(responses, cached=True)
        self.seed(source)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        run = worker.start_run("synthetic-account")
        result = worker.process_one("synthetic-account", run)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual([call[0] for call in transport.calls], ["GET", "POST", "GET", "GET"])
        self.assertTrue(all(response.closed for response in responses))
        with self.db.read() as tx:
            self.assertEqual(self.repo.status(tx, "synthetic-athlete", "synthetic-account")["auth_state"], "ready")

    def test_fresh_token_rejection_and_permission_denial_are_distinct_persistent_pauses(self):
        for status, expected in ((401, "blocked_auth"), (403, "permission_denied")):
            with self.subTest(status=status):
                with self.db.transaction(self.lease, now=self.now) as tx:
                    self.repo.resume_account(tx, "synthetic-account")
                responses = [Response(self.jwt()), Response(status=status)]
                source, transport = self.client_source(responses)
                self.seed(source, run="seed-" + str(status))
                worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
                run = worker.start_run("synthetic-account")
                result = worker.process_one("synthetic-account", run)
                self.assertEqual(result["status"], "blocked_auth" if status == 401 else "failed_terminal", result)
                with self.db.read() as tx:
                    state = self.repo.status(tx, "synthetic-athlete", "synthetic-account")
                    self.assertEqual(state["auth_state"], "paused" if status == 401 else "ready")
                    self.assertEqual(state["source_state"], "ready" if status == 401 else "permission_denied")
                self.assertEqual(len(transport.calls), 2)
                self.assertTrue(all(response.closed for response in responses))

    def test_account_binding_rejects_wrong_key_region_or_scope_before_http(self):
        source, transport = self.client_source([])
        for changed in ({"source_identity": "other-key-fingerprint"}, {"base_url": "https://different-region.invalid"}, {"account_scope": "other-account"}):
            with self.assertRaises(SourcePayloadError):
                GarminSourceAdapter(source.client, "synthetic-account", binding=dict(source.binding, **changed))
        source.client.base_url = "https://different-region.invalid"
        with self.assertRaises(SourcePayloadError):
            source.discover("2026-01-01", "2026-01-02")
        self.assertEqual(transport.calls, [])

    def test_normalizer_null_zero_channels_zones_and_no_gps(self):
        detail = normalize_messages(messages(), IDENTITY, source_hash="synthetic-hash")
        self.assertEqual(detail["samples"][0]["power_w"], 0)
        self.assertEqual(detail["samples"][0]["cadence_rpm"], 0)
        self.assertIsNone(detail["samples"][1]["power_w"])
        self.assertEqual(detail["samples"][1]["channel_counts"]["power_w"], 0)
        self.assertEqual(detail["zone_durations"][0]["values"]["source_index_0"], 0)
        self.assertIsNone(detail["zone_snapshots"][0]["boundaries"][0]["min_bpm"])
        self.assertNotIn("position_lat", json.dumps(detail))

    def test_wellformed_multisession_retains_local_resets_parent_legs_transitions(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        source = [("activity", {"num_sessions": 5, "total_timer_time": 140})]
        for index, (sport, distance) in enumerate((("swimming", 100), ("transition", 0), ("cycling", 500), ("transition", 0), ("running", 200))):
            origin = start + timedelta(seconds=index * 30)
            source.append(("session", {"message_index": index, "start_time": origin, "total_elapsed_time": 30, "total_timer_time": 28, "total_distance": distance, "sport": sport}))
            source.extend([("record", {"timestamp": origin, "distance": 0}), ("record", {"timestamp": origin + timedelta(seconds=10), "distance": distance})])
        detail = normalize_messages(source, IDENTITY, source_hash="synthetic-multi")
        self.assertEqual(detail["metadata"]["session_structure"], "multisession_complete")
        self.assertNotIn("beta_blocker", detail["metadata"]["coverage"])
        self.assertEqual([row["kind"] for row in detail["relationships"]], ["parent", "leg", "transition", "leg", "transition", "leg"])
        self.assertEqual(detail["relationships"][0]["distance_m"], 800)
        self.assertEqual(sum(row["distance_m"] for row in detail["relationships"][1:]), 800)
        self.assertTrue(all(row["distance_m"] is None for row in detail["samples"]))
        self.assertEqual([row["session_distance_m"] for row in detail["samples"]], [100, 0, 500, 0, 200])

    def test_ambiguous_boundary_preserves_distinct_counters_without_assignment(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        source = [("session", {"start_time": start, "total_elapsed_time": 30, "sport": "swimming"}),
                  ("session", {"start_time": start + timedelta(seconds=30), "total_elapsed_time": 30, "sport": "cycling"}),
                  ("record", {"timestamp": start, "distance": 0}),
                  ("record", {"timestamp": start + timedelta(seconds=30), "distance": 100}),
                  ("record", {"timestamp": start + timedelta(seconds=30), "distance": 0}),
                  ("record", {"timestamp": start + timedelta(seconds=40), "distance": 20})]
        detail = normalize_messages(source, IDENTITY, source_hash="synthetic-boundary")
        boundary = [row for row in detail["samples"] if row.get("association") == "unassociated_boundary"]
        self.assertEqual([row["session_distance_m"] for row in boundary], [100, 0])
        self.assertTrue(all(row.get("source_session_index") is None for row in boundary))
        self.assertTrue(detail["metadata"]["coverage"]["beta_blocker"])

    def test_summary_classification_metrics_invalid_values_and_zero(self):
        source, _ = self.client_source([])
        for kind, expected in (("multi_sport", "triathlon"), ("mountain_biking", "cycling"), ("pool_swimming", "swimming"), ("trail_running", "running")):
            payload = source.summary({"activityId": 7001, "activityType": {"typeKey": kind}, "averageHR": 0, "distance": -1, "averagePower": float("inf"), "duration": 50, "elapsedDuration": 70, "movingDuration": 40})["payload"]
            self.assertEqual(payload["sport"], expected)
            self.assertEqual(payload["avg_heart_rate_bpm"], 0)
            self.assertIsNone(payload["distance_m"])
            self.assertIsNone(payload["avg_power_w"])
            self.assertEqual(payload["timer_duration_seconds"], 50)
            self.assertEqual(payload["elapsed_duration_seconds"], 70)
            self.assertEqual(payload["moving_duration_seconds"], 40)

    def test_repeated_transient_failure_terminates_after_three_retries_across_runs(self):
        source, transport = self.client_source([Response(status=500) for _ in range(4)], cached=True)
        self.seed(source)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now, jitter=lambda delay: delay)
        for index, delay in enumerate((60, 300, 1800, None)):
            run = worker.start_run("synthetic-account", run_id="retry-run-" + str(index))
            result = worker.process_one("synthetic-account", run)
            if delay is None:
                self.assertEqual(result["status"], "failed_terminal", result)
            else:
                self.assertEqual(result["status"], "retry_wait", result)
                self.assertEqual(result["next_at"], self.now + delay)
                self.now += delay + 1
        self.assertEqual(len(transport.calls), 4)
        with self.db.read() as tx:
            job = tx.connection.execute("SELECT state,failure_count FROM detail_jobs").fetchone()
            self.assertEqual(tuple(job), ("failed_terminal", 4))

    def test_unchanged_summary_and_detail_do_not_advance_material_clocks(self):
        archive = fixture()[1]
        source, _ = self.client_source([Response({"activityId": 7001}), Response(archive), Response({"activityId": 7001}), Response(archive)], cached=True)
        self.seed(source)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        first = worker.process_one("synthetic-account", worker.start_run("synthetic-account"))
        self.assertEqual(first["status"], "succeeded", first)
        with self.db.read() as tx:
            before = tx.vector()
            job_id = tx.connection.execute("SELECT job_id FROM detail_jobs").fetchone()[0]
        self.seed(source, run="repeated-summary")
        self.repo.retry_detail(self.lease, "synthetic-account", job_id, now=self.now)
        second = worker.process_one("synthetic-account", worker.start_run("synthetic-account"))
        self.assertEqual(second["status"], "succeeded", second)
        self.assertEqual(first["result"]["detail_set_id"], second["result"]["detail_set_id"])
        with self.db.read() as tx:
            self.assertEqual(before, tx.vector())
        self.repo.create_run(self.lease, "synthetic-account", "corrected", deadline=self.now + 300, now=self.now)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.commit_summary_page(tx, "synthetic-account", "corrected", "0", [source.summary({"activityId": 7001, "activityType": {"typeKey": "running"}, "distance": 5})], None,
                                          normalizer_version=NORMALIZER_VERSION, scope_id="summary:corrected")
            self.assertNotEqual(before, tx.vector())

    def test_history_cursor_resumes_in_new_budget_run_without_page_zero(self):
        source, transport = self.client_source([Response([{"activityId": 7001}]), Response([])], cached=True)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        first_run = worker.start_run("synthetic-account")
        first = worker.discover_page("synthetic-account", first_run, start_date="2020-01-01", end_date="2020-12-31", history=True, limit=1)
        self.assertEqual(first["next_cursor"], 1)
        second_run = worker.start_run("synthetic-account")
        second = worker.discover_page("synthetic-account", second_run, start_date="2020-01-01", end_date="2020-12-31", history=True, limit=1)
        self.assertIsNone(second["next_cursor"])
        # Actual Garmin client receives the saved offset, not a reconstructed guess.
        self.assertEqual(transport.calls[1][0], "GET")
        self.assertEqual(transport.calls[1][3]["start"], 1)
        self.assertEqual(len(transport.calls), 2)
        third = worker.discover_page("synthetic-account", second_run, start_date="2020-01-01", end_date="2020-12-31", history=True, limit=1)
        self.assertEqual(third["status"], "enumeration_complete")
        self.assertEqual(len(transport.calls), 2)

    def test_rate_limit_pauses_account_across_new_runs_without_auth_failure(self):
        source, transport = self.client_source([Response(status=429, headers={"Retry-After": "120"})], cached=True)
        self.seed(source)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        result = worker.process_one("synthetic-account", worker.start_run("synthetic-account"))
        self.assertEqual(result["status"], "retry_wait")
        self.assertEqual(result["next_at"], self.now + 120)
        run = worker.start_run("synthetic-account")
        self.assertEqual(worker.process_one("synthetic-account", run)["status"], "retry_wait")
        self.assertEqual(len(transport.calls), 1)
        with self.db.read() as tx:
            self.assertEqual(self.repo.status(tx, "synthetic-athlete", "synthetic-account")["auth_state"], "ready")

    def test_corrupt_archive_quarantines_without_replacing_previous_good_detail(self):
        source, _ = self.client_source([Response({"activityId": 7001}), Response(fixture()[1]), Response({"activityId": 7001}), Response(b"synthetic poison archive")], cached=True)
        self.seed(source)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        good = worker.process_one("synthetic-account", worker.start_run("synthetic-account"))
        with self.db.read() as tx:
            job_id = tx.connection.execute("SELECT job_id FROM detail_jobs").fetchone()[0]
            before = tx.vector()
        self.repo.retry_detail(self.lease, "synthetic-account", job_id, now=self.now)
        failed = worker.process_one("synthetic-account", worker.start_run("synthetic-account"))
        self.assertEqual(failed["status"], "quarantined")
        with self.db.read() as tx:
            self.assertEqual(tx.vector(), before)
            activity = tx.list("activity")[0]
            self.assertEqual(self.repo.current_detail(tx, "synthetic-athlete", activity["id"])["detail_set_id"], good["result"]["detail_set_id"])

    def test_m2_backup_prefix_restores_without_upgrade_then_explicit_upgrade_preserves_rows(self):
        historical = self.root / "historical"
        historical.mkdir()
        (historical / ".synthetic-workspace").touch()
        old = Database(historical / "old.sqlite")
        old.initialize(migrations=MIGRATIONS[:1])
        # Historical fixture is populated offline with its original schema.
        with closing(sqlite3.connect(old.path)) as conn:
            conn.execute("INSERT INTO workspace_owner VALUES(1,'old-owner',7,9999999999)")
            conn.execute("INSERT INTO entities VALUES('profile','historical-profile','synthetic-athlete',1)")
            conn.execute("INSERT INTO revisions VALUES('profile','historical-profile',1,?,?,?)", ('{"timezone":"UTC"}', 'historical-content-hash', self.now))
            conn.commit()
        backup_path = self.root / "historical-backup"
        create_backup(old.path, backup_path)
        restored = self.root / "historical-restored"
        receipt = restore_backup(backup_path, restored)
        self.assertFalse(receipt["external_calls_enabled"])
        with closing(sqlite3.connect(restored / "database.sqlite")) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT expires_at FROM workspace_owner").fetchone()[0], 0)
        upgraded = Database(restored / "database.sqlite")
        upgraded.initialize()
        with upgraded.read() as tx:
            self.assertEqual(tx.get("profile", "historical-profile")["payload"], {"timezone": "UTC"})

    def test_tick_automatically_discovers_and_resumes_detail_under_tight_http_budget(self):
        archive = fixture()[1]
        responses = [Response([{"activityId": 7001}, {"activityId": 7002}]),
                     Response({"activityId": 7001}), Response(archive),
                     Response({"activityId": 7002}), Response(archive)]
        source, transport = self.client_source(responses, cached=True)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        first = worker.tick("synthetic-account", start_date="2026-01-01", end_date="2026-01-02", policy=SourcePolicy(http_requests=3))
        self.assertEqual(first["status"], "budget_limited", first)
        self.assertEqual(len(transport.calls), 3)
        with self.db.read() as tx:
            self.assertEqual(len(tx.list("activity")), 2)
            self.assertEqual(len(tx.list("detail")), 1)
        second = worker.tick("synthetic-account", start_date="2026-01-01", end_date="2026-01-02", policy=SourcePolicy(http_requests=3))
        self.assertEqual(second["status"], "bounded_tick_complete", second)
        self.assertEqual(len(transport.calls), 5)
        with self.db.read() as tx:
            self.assertEqual(len(tx.list("detail")), 2)
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM detail_jobs WHERE state='succeeded'").fetchone()[0], 2)
        self.assertTrue(all(response.closed for response in responses))

    def test_temporarily_missing_original404_uses_capped_retry_not_unsupported(self):
        responses = [Response(status=404) for _ in range(4)]
        source, transport = self.client_source(responses, cached=True)
        self.seed(source)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now, jitter=lambda delay: delay)
        for index, delay in enumerate((60, 300, 1800, None)):
            run = worker.start_run("synthetic-account")
            result = worker.process_one("synthetic-account", run)
            self.assertEqual(result["code"], "source_not_ready_or_not_found")
            self.assertEqual(result["status"], "retry_wait" if delay else "failed_terminal")
            if delay:
                self.now += delay + 1
        self.assertEqual(len(transport.calls), 4)
        self.assertTrue(all(response.closed for response in responses))

    def test_rejected_key_and_rate_limited_error_responses_are_closed(self):
        responses = [Response(status=400)]
        source, transport = self.client_source(responses)
        self.seed(source)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        result = worker.process_one("synthetic-account", worker.start_run("synthetic-account"))
        self.assertEqual(result["status"], "blocked_auth")
        self.assertEqual(result["code"], "key_rejected")
        self.assertTrue(responses[0].closed)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.resume_account(tx, "synthetic-account")
        limited = [Response(status=429, headers={"Retry-After": "60"})]
        source, transport = self.client_source(limited, cached=True)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        result = worker.process_one("synthetic-account", worker.start_run("synthetic-account"))
        self.assertEqual(result["status"], "retry_wait")
        self.assertTrue(limited[0].closed)

    def test_persisted_binding_mismatch_rejects_worker_before_http(self):
        source, transport = self.client_source([], cached=True)
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.reconcile_account_binding(tx, "synthetic-account", expected_fingerprint=source.client.fingerprint,
                                                expected_base_url=source.client.base_url, binding_fingerprint="different-confirmed-key", base_url=source.client.base_url)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        with self.assertRaises(StorageError) as caught:
            worker.start_run("synthetic-account")
        self.assertEqual(caught.exception.code, "forbidden")
        self.assertEqual(transport.calls, [])

    def test_tick_keeps_summary_history_and_identity_verification_jobs_distinct(self):
        archive = fixture()[1]
        source, _ = self.client_source([Response([{"activityId": 7001}]), Response([{"activityId": 7002}]), Response([{"activityId": 7002}]),
                                        Response({"activityId": 7001}), Response(archive), Response({"activityId": 7002}), Response(archive)], cached=True)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        result = worker.tick("synthetic-account", start_date="2026-01-01", end_date="2026-01-02", history_start="2020-01-01", history_end="2020-12-31")
        self.assertEqual(result["status"], "bounded_tick_complete", result)
        with self.db.read() as tx:
            jobs = list(tx.connection.execute("SELECT phase,state,completed_at FROM discovery_jobs WHERE run_id=?", (result["run_id"],)))
            self.assertEqual({job["phase"] for job in jobs}, {"summary_discovery", "history_enumeration", "history_identity_verification"})
            self.assertTrue(all(job["state"] == "succeeded" and job["completed_at"] is not None for job in jobs))

    def test_tick_discovery_error_is_saved_without_complete_checkpoint(self):
        response = Response(status=429, headers={"Retry-After": "60"})
        source, _ = self.client_source([response], cached=True)
        worker = IngestionWorker(self.db, self.repo, self.lease, source, clock=lambda: self.now)
        result = worker.tick("synthetic-account", start_date="2026-01-01", end_date="2026-01-02")
        self.assertEqual(result["status"], "retry_wait")
        with self.db.read() as tx:
            job = tx.connection.execute("SELECT state,error_code FROM discovery_jobs WHERE run_id=?", (result["run_id"],)).fetchone()
            self.assertEqual(tuple(job), ("retry_wait", "rate_limited"))
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM discovery_checkpoints").fetchone()[0], 0)
        self.assertTrue(response.closed)


if __name__ == "__main__":
    unittest.main()
