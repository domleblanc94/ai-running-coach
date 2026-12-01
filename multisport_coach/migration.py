"""Offline, synthetic-only legacy preservation and reconciliation tooling.

This does not cut over an installation. Original representations are retained;
unimplemented semantic conversions are explicit blockers, never fabricated data.
"""
from __future__ import annotations

from contextlib import closing
import base64
import hashlib
import json
import sqlite3
import re
from pathlib import Path

FORMAT = "multisport-legacy-preservation/1"
# Deliberately small M2 rehearsal bounds. Streaming production tooling is a
# separate gate; raw bytes, base64 and row archives multiply resident memory.
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_ROWS = 10_000
MAX_TABLES = 128
MAX_EXPORT_BYTES = 64 * 1024 * 1024
TABLE_KINDS = {
    "activities": "legacy_activity", "activity_sources": "legacy_identity",
    "activity_feedback_history": "legacy_note_history",
    "athlete_checkins": "legacy_report", "coach_session_links": "legacy_session_link",
    "daily_coach_reviews": "legacy_review", "coach_review_jobs": "legacy_review_job",
    "coach_plan_versions": "legacy_plan_revision", "coach_api_requests": "legacy_request",
    "coach_response_revalidations": "legacy_revalidation",
    "coach_chat_requests": "legacy_command", "coach_chat_proposals": "legacy_proposal",
    "race_plans": "legacy_race_strategy",
}


class MigrationConflict(ValueError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _cell(value):
    return {"$sqlite_blob": base64.b64encode(value).decode()} if isinstance(value, bytes) else value


def _within(root, relative):
    path = root / relative
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise MigrationConflict("Source paths must remain inside the synthetic workspace")
    return path


def bounded_read(path, maximum=MAX_FILE_BYTES):
    path = Path(path)
    if path.stat().st_size > maximum:
        raise MigrationConflict("Synthetic input size limit exceeded")
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise MigrationConflict("Synthetic input grew beyond size limit")
    return data


def bounded_hash(path, maximum=MAX_FILE_BYTES):
    path = Path(path)
    if path.stat().st_size > maximum:
        raise MigrationConflict("Synthetic input size limit exceeded")
    result, count = hashlib.sha256(), 0
    with path.open("rb") as stream:
        while block := stream.read(64 * 1024):
            count += len(block)
            if count > maximum:
                raise MigrationConflict("Synthetic input grew beyond size limit")
            result.update(block)
    return result.hexdigest()


def preview(source, *, database="legacy.sqlite", files=("profile.md", "plan.json"), artifacts=()):
    """Read an explicitly selected synthetic snapshot; never create source files.

    artifacts is an explicit private allowlist; credentials/config are not scanned.
    All source SQL tables (including unknown families) are retained without coercion.
    """
    root = Path(source).resolve()
    if not (root / ".synthetic-workspace").is_file():
        raise MigrationConflict("Only marked synthetic/reconstructed workspaces are supported")
    db_path = _within(root, database)
    if Path(str(db_path) + "-wal").exists() and Path(str(db_path) + "-wal").stat().st_size:
        raise MigrationConflict("Preview requires an offline checkpointed SQLite snapshot; active WAL is unsupported")
    watch = [db_path, Path(str(db_path) + "-wal")]
    selected = sorted(set(files) | set(artifacts))
    all_paths = watch + [_within(root, relative) for relative in selected]
    def fingerprints():
        if len(all_paths) > MAX_TABLES or sum(p.stat().st_size for p in all_paths if p.exists()) > MAX_TOTAL_BYTES:
            raise MigrationConflict("Synthetic snapshot aggregate size/file limit exceeded")
        return {str(p.relative_to(root)): bounded_hash(_within(root, p.relative_to(root))) if p.exists() else None
                for p in all_paths}
    before = fingerprints()
    tables = {}
    if db_path.exists():
        uri = db_path.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("BEGIN")
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise MigrationConflict("Legacy SQLite integrity check failed")
            schema = conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
            if len(schema) > MAX_TABLES:
                raise MigrationConflict("Synthetic snapshot table limit exceeded")
            total_rows = 0
            for name, sql in schema:
                quoted = '"' + name.replace('"', '""') + '"'
                total_rows += conn.execute("SELECT COUNT(*) FROM " + quoted).fetchone()[0]
                if total_rows > MAX_ROWS:
                    raise MigrationConflict("Synthetic snapshot row limit exceeded")
                cursor = conn.execute("SELECT * FROM " + quoted)
                columns = [d[0] for d in cursor.description]
                rows = [[_cell(v) for v in row] for row in cursor]
                rows.sort(key=canonical)
                tables[name] = {"sql": sql, "columns": columns, "rows": rows,
                                "count": len(rows), "hash": digest(rows)}
            conn.rollback()
    file_records = {}
    conflicts = []
    for relative in selected:
        path = _within(root, relative)
        if not path.is_file():
            conflicts.append({"code": "missing_file", "path": relative})
            continue
        data = bounded_read(path)
        file_records[relative] = {"sha256": hashlib.sha256(data).hexdigest(),
                                  "bytes": base64.b64encode(data).decode(),
                                  "private_artifact": relative in artifacts}
        if relative.endswith(".json"):
            try:
                json.loads(data)
            except (ValueError, UnicodeDecodeError):
                conflicts.append({"code": "invalid_json_preserved", "path": relative})
    if fingerprints() != before:
        raise MigrationConflict("Source changed while inventory was read")
    original_databases = {str(path.relative_to(root)): {"sha256": _hash,
                          "bytes": base64.b64encode(bounded_read(path)).decode()}
                          for path in watch if path.exists()
                          for _hash in [before[str(path.relative_to(root))]]}
    if fingerprints() != before:
        raise MigrationConflict("Source changed while original database representations were captured")
    inventory = {"format": FORMAT, "tables": tables, "files": file_records,
                 "database_files": original_databases,
                 "source_fingerprints": before}
    blockers = [{"code": "normalization_required", "family": name,
                 "retained_as": TABLE_KINDS.get(name, "legacy_unknown")}
                for name in tables]
    changes, mapping_conflicts = normalized_changes(inventory)
    conflicts += mapping_conflicts
    return {"inventory": inventory, "snapshot_hash": digest(inventory), "changes": changes,
            "source_root": str(root),
            "conflicts": conflicts, "blockers": blockers, "cutover_ready": False,
            "status": "preservation_preview_only"}


def normalized_changes(inventory):
    """Conservative supported 1.7 projection, retaining every original separately.

    No identity, race date, account binding, availability minutes or zone boundary
    is guessed. Unsupported content stays in the archive with a visible blocker.
    """
    from .domain import validate
    from planning_engine import parse_profile, _profile_field
    from sports import session_sport
    changes, conflicts = [], []
    def add(kind, identity, payload, aliases=()):
        try:
            value = payload if kind == "activity" else validate(kind, payload)
            changes.append({"kind": kind, "id": identity, "payload": value, "aliases": [list(alias) for alias in aliases]})
        except Exception as error:
            conflicts.append({"code": "unsupported_normalized_record", "kind": kind, "id": str(identity), "reason": str(error)})
    for name, item in inventory["files"].items():
        if name in {"profile.md", "athlete.md"}:
            try:
                text = base64.b64decode(item["bytes"]).decode("utf-8")
                parsed = parse_profile(text)
                timezone = _profile_field(text, "Timezone")
                if not timezone:
                    raise ValueError("Snapshot requires explicit Timezone; original profile retained")
                add("profile", "legacy-profile", {"timezone": timezone, "mode": "advanced", "sport_zones": {}}, [("legacy_file", name)])
                if parsed["zones"]:
                    conflicts.append({"code": "legacy_zone_semantics_require_reconciliation", "path": name})
                if parsed["goals"] or parsed["preferences"]:
                    conflicts.append({"code": "legacy_goals_availability_require_reconciliation", "path": name})
            except (ValueError, UnicodeError) as error:
                conflicts.append({"code": "unsupported_profile", "reason": str(error)})
        if name in {"plan.json", "training_plan.json"}:
            try:
                plan = json.loads(base64.b64decode(item["bytes"]))
                plan_id = str(plan.get("id", "legacy-plan"))
                add("plan", plan_id, {"goal_ids": [], "title": plan.get("title", "Imported legacy training plan"), "dependencies": {}}, [("legacy_file", name)])
                for session in plan.get("sessions", []):
                    identity = session["id"]
                    sport = session_sport(session)
                    instructions = session.get("instructions") or " | ".join(str(session[k]) for k in ("workout_type", "amount", "target") if session.get(k) is not None)
                    payload = {"plan_id": plan_id, "sport": sport, "date": session["date"], "instructions": instructions}
                    for key in ("duration_minutes", "distance_m"):
                        if key in session:
                            payload[key] = session[key]
                    add("session", identity, payload, [("legacy_session", identity)])
            except (ValueError, TypeError, KeyError) as error:
                conflicts.append({"code": "unsupported_plan", "reason": str(error)})
    activities = inventory["tables"].get("activities", {})
    sport_map = {"run": "running", "running": "running", "ride": "cycling", "cycling": "cycling", "swim": "swimming", "swimming": "swimming", "multisport": "triathlon", "strength": "strength"}
    for row in activities.get("rows", []):
        original = dict(zip(activities["columns"], row))
        if "id" not in original:
            conflicts.append({"code": "activity_missing_legacy_id"})
            continue
        identity = "legacy-activity-" + str(original["id"])
        payload = {"legacy_id": original["id"], "source": original.get("source"),
                   "source_activity_id": original.get("source_activity_id"),
                   "account_scope": original.get("account_scope") or "legacy-unbound",
                   "sport": sport_map.get(str(original.get("normalized_type") or original.get("type")).lower(), "other"),
                   "start_time": original.get("source_start_date_utc") or original.get("start_date"),
                   "distance_m": original.get("distance_m"), "duration_seconds": original.get("elapsed_time_s"),
                   "training_load": original.get("training_load"), "notes": original.get("notes"),
                   "description": original.get("description"), "coverage": {"status": "legacy_preserved_not_renormalized"}}
        for key in ("metrics_source", "stream_source"):
            if key in original:
                payload[key] = original[key]
        add("activity", identity, payload, [("legacy_activity", str(original["id"]))])
        if payload["account_scope"] == "legacy-unbound":
            conflicts.append({"code": "provider_account_binding_required", "activity_id": identity})
    return changes, conflicts


def _records(report):
    for table, item in report["inventory"]["tables"].items():
        for ordinal, values in enumerate(item["rows"]):
            row = dict(zip(item["columns"], values))
            # Ordinal distinguishes even duplicate rows in tables without keys.
            identity = digest([report["snapshot_hash"], table, ordinal])
            yield identity, {"table": table, "ordinal": ordinal, "values": row,
                             "record_type": TABLE_KINDS.get(table, "legacy_unknown"),
                             "normalization_status": "requires_reconciliation"}


def import_preview(db, lease, report, *, athlete_id="synthetic-athlete", run_id=None,
                   source_check=None, chunk_size=100, after_commit=None):
    """Idempotent preservation import; receipt, rows and cursor share one commit.

    source_check must re-run preview against the original workspace before every
    chunk, including resume. A reviewed report alone cannot authorize source drift.
    after_commit is an offline crash-injection hook used by recovery tests.
    """
    if source_check is None:
        raise MigrationConflict("A fresh source verification callback is required")
    if digest(report["inventory"]) != report["snapshot_hash"]:
        raise MigrationConflict("Preview content hash mismatch")
    if report.get("changes") != normalized_changes(report["inventory"])[0]:
        raise MigrationConflict("Normalized preview differs from source inventory")
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    run_id = run_id or "legacy-" + report["snapshot_hash"]
    records = list(_records(report))
    while True:
        current_source = source_check()
        target_path = Path(db.path).resolve()
        source_root = Path(current_source["source_root"]).resolve()
        if target_path.is_relative_to(source_root):
            raise MigrationConflict("Import target must be outside the source snapshot")
        if target_path.exists() and any((source_root / name).exists() and target_path.samefile(source_root / name)
                                        for name in current_source["inventory"]["source_fingerprints"]):
            raise MigrationConflict("Import target aliases a source snapshot file")
        if current_source["snapshot_hash"] != report["snapshot_hash"]:
            raise MigrationConflict("Source changed; create a new preview and run")
        with db.transaction(lease) as tx:
            previous = tx.get("migration_run", run_id)
            if previous is None and tx.vector():
                raise MigrationConflict("Import target is not empty or a matching resumable migration")
            if previous is not None and previous["athlete_id"] != athlete_id:
                raise MigrationConflict("Migration resume athlete identity mismatch")
            if previous and previous["payload"]["snapshot_hash"] != report["snapshot_hash"]:
                raise MigrationConflict("Run ID belongs to a different source snapshot")
            cursor = previous["payload"]["cursor"] if previous else 0
            end = min(cursor + chunk_size, len(records))
            payload = {"snapshot_hash": report["snapshot_hash"], "cursor": cursor, "end": end}
            def commit_chunk():
                for identity, record in records[cursor:end]:
                    tx.put("legacy_record", identity, athlete_id, record, expected_revision=0)
                if previous is None:
                    tx.put("legacy_snapshot", run_id, athlete_id, report, expected_revision=0)
                    for change in report.get("changes", []):
                        tx.put(change["kind"], change["id"], athlete_id, change["payload"], expected_revision=0)
                        for namespace, external_id in change["aliases"]:
                            tx.alias(namespace, external_id, change["kind"], change["id"])
                result = {"snapshot_hash": report["snapshot_hash"], "cursor": end,
                          "total": len(records), "status": "preserved_requires_reconciliation",
                          "cutover_ready": False}
                tx.put("migration_run", run_id, athlete_id, result,
                       expected_revision=previous["revision"] if previous else 0)
                return result
            if previous and cursor == len(records):
                return previous["payload"]
            tx.command("legacy-import:" + run_id, str(cursor), payload, commit_chunk)
        if after_commit:
            after_commit(end)
        if end == len(records):
            return {"snapshot_hash": report["snapshot_hash"], "cursor": end,
                    "total": len(records), "status": "preserved_requires_reconciliation",
                    "cutover_ready": False}


def export_preservation(report, destination):
    """Versioned JSON plus readable Markdown; create a new output directory only."""
    if digest(report["inventory"]) != report["snapshot_hash"]:
        raise MigrationConflict("Preview content hash mismatch")
    output = Path(destination)
    if output.resolve().is_relative_to(Path(report["source_root"]).resolve()):
        raise MigrationConflict("Exports must be outside the unchanged source snapshot")
    output.mkdir(parents=True, exist_ok=False)
    (output / "preservation.v1.json").write_text(canonical(report) + "\n", encoding="utf-8")
    lines = ["# Legacy preservation export v1", "", "Snapshot: " + report["snapshot_hash"],
             "", "Status: preserved representations; semantic reconciliation required.",
             "Production cutover: blocked.", "", "| Table | Rows | Hash |", "| --- | ---: | --- |"]
    for name, table in report["inventory"]["tables"].items():
        lines.append(f"| {name} | {table['count']} | {table['hash']} |")
    for name, item in report["inventory"]["files"].items():
        lines += ["", "## " + name, "", "SHA256: " + item["sha256"]]
        if name.endswith(".md"):
            lines += ["", base64.b64decode(item["bytes"]).decode("utf-8", errors="replace")]
    (output / "preservation.v1.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output


def read_export(path):
    report = json.loads(bounded_read(path, MAX_EXPORT_BYTES))
    if report["inventory"]["format"] != FORMAT or digest(report["inventory"]) != report["snapshot_hash"]:
        raise MigrationConflict("Invalid preservation export")
    for item in list(report["inventory"]["files"].values()) + list(report["inventory"].get("database_files", {}).values()):
        if hashlib.sha256(base64.b64decode(item["bytes"], validate=True)).hexdigest() != item["sha256"]:
            raise MigrationConflict("Artifact content hash mismatch")
    return report

