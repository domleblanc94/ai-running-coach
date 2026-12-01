"""Synthetic-only migration/restore acceptance rehearsals (no integrations)."""
from contextlib import closing
import json
import sqlite3
import tempfile
import os
import unittest
from unittest.mock import patch
from pathlib import Path

from multisport_coach.storage import Database
from multisport_coach.migration import (MigrationConflict, preview, import_preview,
                                        export_preservation, read_export)
from multisport_coach.backup import create_backup, restore_backup, validate_backup
from multisport_coach.application import CoachService
from multisport_coach.domain import Principal
from multisport_coach.storage.database import Transaction
from multisport_coach.adapters import StandaloneAdapter, HomeAssistantAdapter, MCPAdapter
from multisport_coach import migration, backup as backup_module


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / ".synthetic-workspace").touch()
        (self.source / "profile.md").write_text("# Fictional athlete\n**Training Mode:** running\n**Heart Rate Zones:** Not configured\n**Timezone:** Europe/London\nUnknown custom section retained.\n", encoding="utf-8")
        (self.source / "plan.json").write_text(json.dumps({"sessions": [{"id": "session-fictional", "date": "2026-02-03", "sport": "running", "workout_type": "Easy run", "amount": "5 km", "target": "comfortable", "notes": "keep intent"}]}))
        (self.source / "course.bin").write_bytes(b"synthetic private course artifact\x00\xff")
        with closing(sqlite3.connect(self.source / "legacy.sqlite")) as conn:
            conn.executescript('''
                CREATE TABLE activities(id INTEGER PRIMARY KEY,source TEXT,source_activity_id TEXT,notes TEXT,training_load REAL,account_scope TEXT);
                INSERT INTO activities VALUES(101,'garmin_personal','same','original description',0,'synthetic-bound');
                INSERT INTO activities VALUES(102,'unknown','same',NULL,NULL,NULL);
                CREATE TABLE activity_sources(source TEXT,source_activity_id TEXT,activity_id INTEGER REFERENCES activities(id));
                INSERT INTO activity_sources VALUES('garmin_personal','same',101);
                INSERT INTO activity_sources VALUES('unknown','same',102);
                CREATE TABLE coach_session_links(session_id TEXT,activity_id INTEGER REFERENCES activities(id),intent TEXT);
                INSERT INTO coach_session_links VALUES('session-fictional',101,'confirmed then corrected history');
                CREATE TABLE athlete_checkins(id TEXT,activity_id INTEGER,notes TEXT);
                INSERT INTO athlete_checkins VALUES('report-fictional',101,'athlete verbatim');
                CREATE TABLE activity_feedback_history(id INTEGER,activity_id INTEGER,description TEXT);
                INSERT INTO activity_feedback_history VALUES(1,101,'first description');
                INSERT INTO activity_feedback_history VALUES(2,101,'second description');
                CREATE TABLE daily_coach_reviews(id TEXT,evidence_json TEXT);
                INSERT INTO daily_coach_reviews VALUES('review-fictional','{"activity_ids":[101]}');
                CREATE TABLE coach_chat_proposals(id TEXT,status TEXT,base_revision INTEGER);
                INSERT INTO coach_chat_proposals VALUES('proposal-fictional','pending',4);
                CREATE TABLE race_plans(route_hash TEXT,payload TEXT);
                INSERT INTO race_plans VALUES('synthetic-route-hash','{"artifact":"course.bin"}');
                CREATE TABLE unknown_budget(requests_used INTEGER,extra BLOB);
                INSERT INTO unknown_budget VALUES(0,X'00FF');
            ''')
        self.target = self.root / "target"
        self.target.mkdir()
        (self.target / ".synthetic-workspace").touch()
        self.db = Database(self.target / "canonical.sqlite")
        self.db.initialize()
        self.lease = self.db.acquire_lease("synthetic-migrator")

    def check(self):
        return preview(self.source, artifacts=("course.bin",))

    def run_import(self, report=None, **kwargs):
        return import_preview(self.db, self.lease, report or self.check(), source_check=self.check, **kwargs)

    def test_lossless_rows_relationships_original_files_and_exports(self):
        report = self.check()
        before = {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()}
        self.assertFalse(report["cutover_ready"])
        self.assertTrue(any(b.get("family") == "unknown_budget" for b in report["blockers"]))
        self.run_import(report, chunk_size=2)
        with self.db.read() as tx:
            records = [r["payload"] for r in tx.list("legacy_record")]
            archived = tx.get("legacy_snapshot", "legacy-" + report["snapshot_hash"])["payload"]
        self.assertEqual(archived, report)
        self.assertEqual(len(records), sum(t["count"] for t in report["inventory"]["tables"].values()))
        activities = {r["values"]["id"]: r["values"] for r in records if r["table"] == "activities"}
        self.assertEqual(activities[101]["training_load"], 0)
        self.assertIsNone(activities[102]["training_load"])
        identities = [r["values"] for r in records if r["table"] == "activity_sources"]
        self.assertEqual({r["activity_id"] for r in identities}, {101, 102})
        links = [r["values"] for r in records if r["table"] == "coach_session_links"]
        self.assertEqual(links[0]["activity_id"], 101)
        self.assertEqual(links[0]["session_id"], "session-fictional")
        out = export_preservation(report, self.root / "export")
        self.assertEqual(read_export(out / "preservation.v1.json"), report)
        self.assertIn("Unknown custom section retained.", (out / "preservation.v1.md").read_text())
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()})

    def test_interruption_after_commit_resume_no_duplicates(self):
        report = self.check()
        def crash(cursor):
            raise RuntimeError("simulated process loss after committed chunk")
        with self.assertRaises(RuntimeError):
            self.run_import(report, chunk_size=2, after_commit=crash)
        result = self.run_import(report, chunk_size=2)
        self.assertEqual(result, self.run_import(report, chunk_size=2))
        with self.db.read() as tx:
            self.assertEqual(len(tx.list("legacy_record")), result["total"])
            self.assertEqual(tx.get("migration_run", "legacy-" + report["snapshot_hash"])["payload"]["cursor"], result["total"])

    def test_failed_chunk_rolls_back_receipt_rows_and_cursor(self):
        original = Transaction.put
        def fail_checkpoint(tx, kind, *args, **kwargs):
            if kind == "migration_run":
                raise RuntimeError("simulated crash before checkpoint commit")
            return original(tx, kind, *args, **kwargs)
        with patch.object(Transaction, "put", fail_checkpoint):
            with self.assertRaises(RuntimeError):
                self.run_import(chunk_size=2)
        with self.db.read() as tx:
            self.assertEqual(tx.list("legacy_record"), [])
            self.assertEqual(tx.list("migration_run"), [])
        self.run_import(chunk_size=1)

    def test_shared_service_reads_supported_migrated_profile_plan_sessions(self):
        self.run_import()
        service = CoachService(self.db, self.lease, clock=lambda: "2026-02-01T12:00:00+00:00")
        principal = Principal("local", "synthetic-human", "synthetic-athlete")
        context = service.query("context", principal)["value"]
        self.assertEqual(context["profile"][0]["payload"]["timezone"], "Europe/London")
        self.assertEqual(context["plan"][0]["id"], "legacy-plan")
        session = context["session"][0]
        self.assertEqual(session["id"], "session-fictional")
        self.assertEqual(session["payload"]["plan_id"], "legacy-plan")
        self.assertIn("5 km", session["payload"]["instructions"])
        expected_context = service.query("context", principal)
        for adapter_type in (StandaloneAdapter, HomeAssistantAdapter, MCPAdapter):
            adapter = adapter_type(service, principal)
            self.assertEqual(adapter.query("context"), expected_context)
            activities = adapter.query("list", kind="activity")["value"]["items"]
            self.assertEqual([row["id"] for row in activities], ["legacy-activity-101"])
            self.assertEqual(activities[0]["payload"]["training_load"], 0)
        with self.db.read() as tx:
            self.assertEqual(tx.resolve_alias("legacy_activity", "101")["id"], "legacy-activity-101")

    def test_changed_source_rejected_on_resume(self):
        report = self.check()
        def crash(cursor):
            raise RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):
            self.run_import(report, chunk_size=1, after_commit=crash)
        (self.source / "profile.md").write_text("changed source")
        with self.assertRaises(MigrationConflict):
            self.run_import(report)

    def test_backup_restore_integrity_counts_hashes_artifact_and_owner(self):
        self.run_import()
        (self.target / "required.json").write_text('{"synthetic_setting":true}')
        backup = self.root / "backup"
        manifest = create_backup(self.target / "canonical.sqlite", backup, required_files=("required.json",))
        self.assertEqual(validate_backup(backup), manifest)
        restored = self.root / "restored"
        receipt = restore_backup(backup, restored)
        self.assertFalse(receipt["external_calls_enabled"])
        self.assertFalse(receipt["scheduler_enabled"])
        with closing(sqlite3.connect(restored / "database.sqlite")) as conn:
            self.assertEqual(conn.execute("SELECT expires_at FROM workspace_owner").fetchone()[0], 0)
        self.assertEqual((restored / "files" / "required.json").read_bytes(), (self.target / "required.json").read_bytes())
        with self.assertRaises(MigrationConflict):
            restore_backup(backup, restored)

    def test_tampered_backup_rejected_before_destination_exists(self):
        self.run_import()
        backup = self.root / "backup"
        create_backup(self.target / "canonical.sqlite", backup)
        with (backup / "database.sqlite").open("ab") as f:
            f.write(b"tampering")
        with self.assertRaises(MigrationConflict):
            restore_backup(backup, self.root / "not-created")
        self.assertFalse((self.root / "not-created").exists())

    def test_backup_includes_committed_wal_and_rejects_incomplete_snapshot_preview(self):
        self.run_import()
        with closing(sqlite3.connect(self.target / "canonical.sqlite")) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE synthetic_wal_evidence(note TEXT)")
            conn.execute("INSERT INTO synthetic_wal_evidence VALUES('committed WAL content')")
            conn.commit()
            backup = self.root / "wal-backup"
            manifest = create_backup(self.target / "canonical.sqlite", backup)
            self.assertEqual(manifest["database_inventory"]["tables"]["synthetic_wal_evidence"]["count"], 1)
        with closing(sqlite3.connect(self.source / "legacy.sqlite")) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("UPDATE activities SET notes='changed WAL content' WHERE id=101")
            conn.commit()
            with self.assertRaises(MigrationConflict):
                self.check()

    def test_unmarked_source_and_escaping_artifact_rejected(self):
        (self.source / ".synthetic-workspace").unlink()
        with self.assertRaises(MigrationConflict):
            self.check()
        (self.source / ".synthetic-workspace").touch()
        with self.assertRaises(MigrationConflict):
            preview(self.source, artifacts=("../outside",))

    def test_concurrent_selected_file_changes_reject_mixed_snapshot(self):
        original = migration.bounded_read
        def change_another_file(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            if Path(path).name == "plan.json":
                (self.source / "profile.md").write_text("concurrent profile change")
                (self.source / "course.bin").write_bytes(b"concurrent artifact change")
            return value
        with patch.object(migration, "bounded_read", change_another_file):
            with self.assertRaisesRegex(MigrationConflict, "Source changed"):
                self.check()

    def test_size_row_and_manifest_limits_fail_closed(self):
        with (self.source / "course.bin").open("wb") as stream:
            stream.truncate(migration.MAX_FILE_BYTES + 1)
        with self.assertRaisesRegex(MigrationConflict, "size limit"):
            self.check()
        (self.source / "course.bin").write_bytes(b"small synthetic artifact")
        with patch.object(migration, "MAX_ROWS", 1):
            with self.assertRaisesRegex(MigrationConflict, "row limit"):
                self.check()
        directory = self.root / "oversized-manifest"
        directory.mkdir()
        with (directory / "manifest.json").open("wb") as stream:
            stream.truncate(backup_module.MAX_MANIFEST_BYTES + 1)
        with self.assertRaisesRegex(MigrationConflict, "size limit"):
            validate_backup(directory)
        with (self.target / "huge-artifact").open("wb") as stream:
            stream.truncate(migration.MAX_FILE_BYTES + 1)
        with self.assertRaisesRegex(MigrationConflict, "artifact size"):
            create_backup(self.target / "canonical.sqlite", self.root / "no-backup", required_files=("huge-artifact",))
        self.assertFalse((self.root / "no-backup").exists())

    def test_source_hardlink_target_and_unrelated_target_are_rejected(self):
        report = self.check()
        alias = self.root / "source-alias.sqlite"
        os.link(self.source / "legacy.sqlite", alias)
        with self.assertRaisesRegex(MigrationConflict, "aliases a source"):
            import_preview(Database(alias), self.lease, report, source_check=self.check)
        with self.db.transaction(self.lease) as tx:
            tx.put("profile", "unrelated", "synthetic-athlete", {"timezone": "UTC"}, expected_revision=0)
        with self.assertRaisesRegex(MigrationConflict, "not empty"):
            self.run_import(report)


if __name__ == "__main__":
    unittest.main()


