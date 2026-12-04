"""Verified SQLite backups and non-overwriting restore for isolated M2 rehearsals."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

from .migration import (MigrationConflict, canonical, digest, _cell, _within,
                        bounded_read, bounded_hash, MAX_FILE_BYTES, MAX_TOTAL_BYTES,
                        MAX_TABLES, MAX_ROWS)
from .storage.database import MIGRATIONS, StorageError
from .storage.race_artifacts import PrivateArtifactStore, MAX_ARTIFACT_BYTES


MAX_BACKUP_DB_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_RACE_BACKUP_BYTES = 128 * 1024 * 1024


def _sha(path):
    return bounded_hash(path, MAX_BACKUP_DB_BYTES)


def database_inventory(path):
    if Path(path).stat().st_size > MAX_BACKUP_DB_BYTES:
        raise MigrationConflict("Synthetic backup database size limit exceeded")
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationConflict("Backup database integrity failed")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise MigrationConflict("Backup database relationships failed")
        tables, total_rows = {}, 0
        names = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchmany(MAX_TABLES + 1)
        if len(names) > MAX_TABLES:
            raise MigrationConflict("Synthetic backup table limit exceeded")
        for (name,) in names:
            quoted = '"' + name.replace('"', '""') + '"'
            total_rows += conn.execute("SELECT COUNT(*) FROM " + quoted).fetchone()[0]
            if total_rows > MAX_ROWS * 5:
                raise MigrationConflict("Synthetic backup row limit exceeded")
            rows = [[_cell(v) for v in row] for row in conn.execute("SELECT * FROM " + quoted)]
            rows.sort(key=canonical)
            tables[name] = {"count": len(rows), "hash": digest(rows)}
        schema = [list(row) for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]
        return {"tables": tables, "schema_hash": digest(schema),
                "user_version": conn.execute("PRAGMA user_version").fetchone()[0]}


def _race_artifact_entries(database, store):
    """Only database-manifest references are copied; crash orphans remain private."""
    entries = {}
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'race_artifacts' not in names:
            return entries
        rows = conn.execute('SELECT athlete_id,sha256,size_bytes FROM race_artifacts').fetchall()
        if len(rows) > MAX_TABLES:
            raise MigrationConflict('Synthetic backup artifact count limit exceeded')
        total = 0
        for athlete_id, sha, size in rows:
            try:
                verified = store.verify(athlete_id, sha)
            except StorageError as error:
                raise MigrationConflict('Race artifact missing or corrupt') from error
            if size != verified['size_bytes']:
                raise MigrationConflict('Race artifact manifest size mismatch')
            total += size
            if size > MAX_ARTIFACT_BYTES or total > MAX_RACE_BACKUP_BYTES:
                raise MigrationConflict('Synthetic backup artifact size limit exceeded')
            relative = store.tenant_key(athlete_id) + '/' + sha[:2] + '/' + sha
            entries[relative] = sha
    return entries


def create_backup(database, destination, *, required_files=(), artifact_store=None):
    """Snapshot SQLite with its backup API, including committed WAL state.

    Source must be a synthetic target. Explicit required files are copied and
    checked before/after the database snapshot; missing/changing files fail closed.
    A failed directory lacks a completion manifest and cannot be restored.
    """
    database = Path(database).resolve()
    root = database.parent
    if not (root / ".synthetic-workspace").is_file():
        raise MigrationConflict("Backup rehearsal requires a marked synthetic workspace")
    destination = Path(destination).resolve()
    if destination == root or destination.is_relative_to(root):
        raise MigrationConflict("Backup must be outside the source workspace")
    entries = {}
    if len(required_files) > MAX_TABLES:
        raise MigrationConflict("Synthetic backup file count limit exceeded")
    if database.stat().st_size > MAX_BACKUP_DB_BYTES:
        raise MigrationConflict("Synthetic backup database size limit exceeded")
    total_bytes = 0
    for relative in required_files:
        source = _within(root, relative)
        if not source.is_file():
            raise MigrationConflict("Required backup file is missing: " + relative)
        total_bytes += source.stat().st_size
        if source.stat().st_size > MAX_FILE_BYTES or total_bytes > MAX_TOTAL_BYTES:
            raise MigrationConflict("Synthetic backup artifact size limit exceeded")
        entries[relative] = _sha(source)
    destination.mkdir(parents=True, exist_ok=False)
    db_copy = destination / "database.sqlite"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(db_copy)) as dst:
            src.backup(dst)
    store = artifact_store or PrivateArtifactStore(root / 'private-artifacts')
    race_entries = _race_artifact_entries(db_copy, store)
    for relative, sha in race_entries.items():
        source = _within(store.root, relative)
        target = _within(destination / 'artifacts', relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if _sha(target) != sha or _sha(source) != sha:
            raise MigrationConflict('Race artifact changed during backup')
    for relative, sha in entries.items():
        target = _within(destination / "files", relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_within(root, relative), target)
        if _sha(target) != sha or _sha(_within(root, relative)) != sha:
            raise MigrationConflict("Required file changed during backup")
    manifest = {"format": "multisport-backup/1", "database_sha256": _sha(db_copy),
                "database_inventory": database_inventory(db_copy), "files": entries, "race_artifacts": race_entries,
                "scope": "synthetic-isolated-rehearsal", "external_calls_enabled": False}
    (destination / "manifest.json").write_text(canonical(manifest) + "\n", encoding="utf-8")
    return manifest


def validate_backup(backup):
    root = Path(backup).resolve()
    manifest = json.loads(bounded_read(root / "manifest.json", MAX_MANIFEST_BYTES))
    if manifest.get("format") != "multisport-backup/1" or manifest.get("external_calls_enabled") is not False:
        raise MigrationConflict("Unsupported backup manifest")
    if _sha(root / "database.sqlite") != manifest["database_sha256"]:
        raise MigrationConflict("Backup database hash mismatch")
    if database_inventory(root / "database.sqlite") != manifest["database_inventory"]:
        raise MigrationConflict("Backup row/hash/schema comparison failed")
    with closing(sqlite3.connect((root / "database.sqlite").as_uri() + "?mode=ro", uri=True)) as conn:
        try:
            ledger = [tuple(row) for row in conn.execute("SELECT version,checksum FROM schema_migrations ORDER BY version")]
            expected = [(version, digest(list(statements))) for version, statements in MIGRATIONS]
            columns = {row[1] for row in conn.execute("PRAGMA table_info(workspace_owner)")}
            # A verified older prefix is a valid offline recovery point. Restore
            # never upgrades or activates it; an explicit later initialize does.
            if not ledger or len(ledger) > len(expected) or ledger != expected[:len(ledger)] or columns != {"singleton", "owner", "token", "expires_at"}:
                raise MigrationConflict("Unsupported backup schema or ownership format")
        except sqlite3.DatabaseError as error:
            raise MigrationConflict("Unsupported backup schema") from error
    if len(manifest["files"]) > MAX_TABLES:
        raise MigrationConflict("Synthetic backup file count limit exceeded")
    total_bytes = 0
    for relative, sha in manifest["files"].items():
        path = _within(root / "files", relative)
        total_bytes += path.stat().st_size
        if path.stat().st_size > MAX_FILE_BYTES or total_bytes > MAX_TOTAL_BYTES:
            raise MigrationConflict("Synthetic backup artifact size limit exceeded")
        if _sha(_within(root / "files", relative)) != sha:
            raise MigrationConflict("Required backup artifact hash mismatch")
    race_entries = _race_artifact_entries(root / 'database.sqlite', PrivateArtifactStore(root / 'artifacts'))
    if race_entries != manifest.get('race_artifacts', {}):
        raise MigrationConflict('Race artifact backup manifest mismatch')
    return manifest


def restore_backup(backup, destination):
    """Validate completely, then create an isolated new destination; never overwrite.

    The copied DB's workspace lease is cleared. Restored clones have no scheduler
    or provider wiring; the durable marker explicitly prohibits external calls.
    """
    manifest = validate_backup(backup)
    root, target = Path(backup).resolve(), Path(destination).resolve()
    if target.exists() or target.is_relative_to(root):
        raise MigrationConflict("Restore requires an isolated new destination")
    target.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(root / "database.sqlite", target / "database.sqlite")
    # Storage schema is M2's versioned, offline-only schema. Unknown schema is
    # rejected rather than guessing how to deactivate its worker ownership.
    with closing(sqlite3.connect(target / "database.sqlite")) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "workspace_owner" not in names:
            raise MigrationConflict("Unknown ownership schema; restore cannot activate")
        conn.execute("UPDATE workspace_owner SET expires_at=0")
        if 'race_elevation_jobs' in names:
            conn.execute("UPDATE race_elevation_jobs SET state='offline' WHERE state NOT IN ('completed','cancelled','offline')")
        conn.commit()
    for relative in manifest["files"]:
        output = _within(target / "files", relative)
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_within(root / "files", relative), output)
    for relative in manifest.get('race_artifacts', {}):
        output = _within(target / 'private-artifacts', relative)
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_within(root / 'artifacts', relative), output)
    _race_artifact_entries(target / 'database.sqlite', PrivateArtifactStore(target / 'private-artifacts'))
    (target / ".synthetic-workspace").write_text("isolated restore rehearsal\n", encoding="utf-8")
    restored_inventory = database_inventory(target / "database.sqlite")
    for name, expected in manifest["database_inventory"]["tables"].items():
        if name not in {"workspace_owner", "race_elevation_jobs"} and restored_inventory["tables"].get(name) != expected:
            raise MigrationConflict("Restored semantic data differs from backup")
    receipt = {"format": "multisport-restore/1", "backup_sha256": digest(manifest),
               "external_calls_enabled": False, "scheduler_enabled": False,
               "ownership_reset": True, "elevation_jobs_disabled": True, "original_inventory": manifest["database_inventory"],
               "restored_inventory": restored_inventory}
    (target / "restore.json").write_text(canonical(receipt) + "\n", encoding="utf-8")
    return receipt

