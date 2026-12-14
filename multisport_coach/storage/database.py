"""SQLite authority with immutable revisions, receipts and shared-database fencing."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import time


class StorageError(Exception):
    def __init__(self, code, details=None):
        super().__init__(code)
        self.code = code
        self.details = details or {}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Lease:
    owner: str
    token: int
    expires_at: float


_SCHEMA = (
    "CREATE TABLE installation(singleton INTEGER PRIMARY KEY CHECK(singleton=1),id TEXT NOT NULL)",
    "CREATE TABLE entities(kind TEXT NOT NULL,id TEXT NOT NULL,athlete_id TEXT NOT NULL,revision INTEGER NOT NULL CHECK(revision>0),PRIMARY KEY(kind,id))",
    "CREATE INDEX entities_athlete_kind ON entities(athlete_id,kind,id)",
    "CREATE TABLE collection_revisions(athlete_id TEXT NOT NULL,kind TEXT NOT NULL,revision INTEGER NOT NULL CHECK(revision>0),PRIMARY KEY(athlete_id,kind))",
    "CREATE TABLE revisions(kind TEXT NOT NULL,id TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,content_hash TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(kind,id,revision),FOREIGN KEY(kind,id) REFERENCES entities(kind,id))",
    "CREATE TRIGGER revisions_immutable_update BEFORE UPDATE ON revisions BEGIN SELECT RAISE(ABORT,'immutable revision'); END",
    "CREATE TRIGGER revisions_immutable_delete BEFORE DELETE ON revisions BEGIN SELECT RAISE(ABORT,'immutable revision'); END",
    "CREATE TABLE aliases(namespace TEXT NOT NULL,external_id TEXT NOT NULL,kind TEXT NOT NULL,id TEXT NOT NULL,PRIMARY KEY(namespace,external_id),FOREIGN KEY(kind,id) REFERENCES entities(kind,id))",
    "CREATE TABLE command_receipts(scope TEXT NOT NULL,request_id TEXT NOT NULL,payload_hash TEXT NOT NULL,result TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(scope,request_id))",
    "CREATE TABLE workspace_owner(singleton INTEGER PRIMARY KEY CHECK(singleton=1),owner TEXT NOT NULL,token INTEGER NOT NULL,expires_at REAL NOT NULL)",
    "CREATE TABLE outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,projection_key TEXT NOT NULL,watermark TEXT NOT NULL,payload TEXT NOT NULL,content_hash TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('pending','published','failed')),artifact_hash TEXT,error_code TEXT,UNIQUE(projection_key,watermark))",
)
from .schema_v2 import SCHEMA_V2
from .schema_v3 import SCHEMA_V3
from .schema_v4 import SCHEMA_V4
from .schema_v5 import SCHEMA_V5

MIGRATIONS = ((1, _SCHEMA), (2, SCHEMA_V2), (3, SCHEMA_V3), (4, SCHEMA_V4), (5, SCHEMA_V5))


class Database:
    def __init__(self, path, installation_id='local'):
        self.path = str(Path(path))
        self.installation_id = installation_id

    def _connect(self, readonly=False):
        target = Path(self.path).resolve().as_uri() + '?mode=ro' if readonly else self.path
        connection = sqlite3.connect(target, timeout=5, isolation_level=None, uri=readonly)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def initialize(self, migrations=None):
        """All pending versions and ledger entries commit together or all roll back."""
        migrations = MIGRATIONS if migrations is None else migrations
        versions = [version for version, _ in migrations]
        if versions != list(range(1, len(versions) + 1)):
            raise StorageError("unsupported_version")
        connection = self._connect()
        try:
            connection.execute("BEGIN EXCLUSIVE")
            connection.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY,checksum TEXT NOT NULL,applied_at REAL NOT NULL)")
            installed = list(connection.execute("SELECT version,checksum FROM schema_migrations ORDER BY version"))
            if [row['version'] for row in installed] != list(range(1, len(installed) + 1)) or len(installed) > len(migrations):
                raise StorageError("unsupported_version")
            for version, statements in migrations:
                checksum = digest(list(statements))
                if version <= len(installed):
                    if installed[version - 1]['checksum'] != checksum:
                        raise StorageError("migration_checksum_mismatch")
                    continue
                for statement in statements:
                    connection.execute(statement)
                connection.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (version, checksum, time.time()))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _validate(self, connection):
        try:
            rows = list(connection.execute('SELECT version,checksum FROM schema_migrations ORDER BY version'))
            expected = [(version, digest(list(statements))) for version, statements in MIGRATIONS]
            if [(row['version'], row['checksum']) for row in rows] != expected:
                raise StorageError('unsupported_version')
            identity = connection.execute('SELECT id FROM installation WHERE singleton=1').fetchone()
            if identity and identity['id'] != self.installation_id:
                raise StorageError('forbidden')
        except sqlite3.DatabaseError as error:
            raise StorageError('unsupported_version') from error

    def acquire_lease(self, owner, now=None, ttl=60):
        if not owner or not isinstance(owner, str) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0 or (now is not None and (not isinstance(now, (int, float)) or not math.isfinite(now))):
            raise StorageError("invalid_input")
        instant = time.time() if now is None else now
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._validate(connection)
            connection.execute('INSERT OR IGNORE INTO installation VALUES(1,?)', (self.installation_id,))
            row = connection.execute("SELECT * FROM workspace_owner WHERE singleton=1").fetchone()
            if row and row['expires_at'] > instant and row['owner'] != owner:
                raise StorageError("busy")
            # Renewals retain fencing token; takeover (including expired same owner) advances it.
            token = row['token'] if row and row['owner'] == owner and row['expires_at'] > instant else (row['token'] + 1 if row else 1)
            connection.execute("INSERT INTO workspace_owner VALUES(1,?,?,?) ON CONFLICT(singleton) DO UPDATE SET owner=excluded.owner,token=excluded.token,expires_at=excluded.expires_at", (owner, token, instant + ttl))
            connection.commit()
            return Lease(owner, token, instant + ttl)
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def owner(self, owner, ttl=60):
        """Hold OS workspace ownership, then acquire durable fencing in that order.

        Use a unique worker identity and renew the lease before expiry for long work.
        Lock files stay in place to avoid inode replacement races. This coordinates
        one shared DB path only; disconnected database clones need offline cutover.
        Direct acquire_lease is a low-level internal primitive for tests/recovery.
        """
        lock = open(str(Path(self.path).resolve()) + '.owner.lock', 'a+b')
        locked = False
        lease = None
        try:
            lock.seek(0, 2)
            if lock.tell() == 0:
                lock.write(b'0')
                lock.flush()
            lock.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise StorageError('busy', {'reason': 'workspace_owned'}) from error
            locked = True
            lease = self.acquire_lease(owner, ttl=ttl)
            yield lease
        finally:
            try:
                if lease is not None:
                    connection = self._connect()
                    try:
                        connection.execute('BEGIN IMMEDIATE')
                        self._validate(connection)
                        connection.execute('UPDATE workspace_owner SET expires_at=0 WHERE singleton=1 AND owner=? AND token=?', (lease.owner, lease.token))
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        raise
                    finally:
                        connection.close()
            finally:
                if locked:
                    lock.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                lock.close()

    @contextmanager
    def read(self):
        connection = self._connect(readonly=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            self._validate(connection)
            yield Transaction(connection, readonly=True)
        finally:
            connection.rollback()
            connection.close()

    @contextmanager
    def transaction(self, lease, now=None):
        if now is not None and (not isinstance(now, (int, float)) or not math.isfinite(now)):
            raise StorageError('invalid_input')
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._validate(connection)
            tx = Transaction(connection)
            tx.check_lease(lease, time.time() if now is None else now)
            yield tx
            tx.check_lease(lease, time.time() if now is None else now)
            self._validate(connection)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


class Transaction:
    def __init__(self, connection, readonly=False):
        self.connection = connection
        self.readonly = readonly

    def check_lease(self, lease, now):
        row = self.connection.execute("SELECT * FROM workspace_owner WHERE singleton=1").fetchone()
        state = ('missing' if not row else 'owner_changed' if row['owner'] != lease.owner else
                 'token_changed' if row['token'] != lease.token else 'expired' if row['expires_at'] <= now else None)
        if state:
            raise StorageError("busy", {"reason": "stale_lease", "lease_state": state})

    def get(self, kind, id):
        row = self.connection.execute("SELECT e.*,r.payload FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind=? AND e.id=?", (kind, id)).fetchone()
        if row is None:
            return None
        return {"kind": row['kind'], "id": row['id'], "athlete_id": row['athlete_id'], "revision": row['revision'], "payload": json.loads(row['payload'])}

    def list(self, kind, athlete_id=None, *, limit=None, offset=0):
        sql = "SELECT id FROM entities WHERE kind=?"
        args = [kind]
        if athlete_id is not None:
            sql += " AND athlete_id=?"
            args.append(athlete_id)
        sql += ' ORDER BY id'
        if limit is not None:
            if type(limit) is not int or limit < 0 or type(offset) is not int or offset < 0:
                raise StorageError('invalid_input')
            sql += ' LIMIT ? OFFSET ?'
            args.extend([limit, offset])
        return [self.get(kind, row['id']) for row in self.connection.execute(sql, args)]

    def count(self, kind, athlete_id=None):
        sql, args = 'SELECT COUNT(*) FROM entities WHERE kind=?', [kind]
        if athlete_id is not None:
            sql += ' AND athlete_id=?'
            args.append(athlete_id)
        return self.connection.execute(sql, args).fetchone()[0]

    def vector(self, keys=None):
        vector = {f"{row['kind']}:{row['id']}": row['revision'] for row in self.connection.execute("SELECT kind,id,revision FROM entities ORDER BY kind,id")}
        return vector if keys is None else {key: vector.get(key, 0) for key in keys}

    def collection_vector(self, athlete_id, kinds):
        """Bounded monotonic material watermarks; no full-history scan or clock ties."""
        return {f'collection:{kind}': (row['revision'] if (row := self.connection.execute('SELECT revision FROM collection_revisions WHERE athlete_id=? AND kind=?', (athlete_id, kind)).fetchone()) else 0) for kind in sorted(set(kinds))}

    def put(self, kind, id, athlete_id, payload, expected_revision):
        if not all(isinstance(value, str) and value for value in (kind, id, athlete_id)) or type(expected_revision) is not int or expected_revision < 0:
            raise StorageError("invalid_input")
        encoded = canonical(payload)
        old = self.get(kind, id)
        current = old['revision'] if old else 0
        if current != expected_revision:
            raise StorageError("stale_revision", {"revisions": {f"{kind}:{id}": current}})
        if old and old['athlete_id'] != athlete_id:
            raise StorageError("forbidden")
        revision = current + 1
        if not old:
            self.connection.execute("INSERT INTO entities VALUES(?,?,?,?)", (kind, id, athlete_id, revision))
        else:
            self.connection.execute("UPDATE entities SET revision=? WHERE kind=? AND id=? AND revision=?", (revision, kind, id, current))
        self.connection.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?)", (kind, id, revision, encoded, digest(payload), time.time()))
        self.connection.execute('INSERT INTO collection_revisions VALUES(?,?,1) ON CONFLICT(athlete_id,kind) DO UPDATE SET revision=revision+1', (athlete_id, kind))
        return self.get(kind, id)

    def alias(self, namespace, external_id, kind, id):
        target = self.resolve_alias(namespace, external_id)
        if target and target != {"kind": kind, "id": id}:
            raise StorageError("idempotency_conflict")
        self.connection.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)", (namespace, str(external_id), kind, id))

    def resolve_alias(self, namespace, external_id):
        row = self.connection.execute("SELECT kind,id FROM aliases WHERE namespace=? AND external_id=?", (namespace, str(external_id))).fetchone()
        return dict(row) if row else None

    def command(self, scope, request_id, payload, callback):
        fingerprint = digest(payload)
        receipt = self.connection.execute("SELECT * FROM command_receipts WHERE scope=? AND request_id=?", (scope, request_id)).fetchone()
        if receipt:
            if receipt['payload_hash'] != fingerprint:
                raise StorageError("idempotency_conflict")
            return json.loads(receipt['result'])
        # Savepoint ensures a caller catching validation errors cannot commit partial effects.
        self.connection.execute("SAVEPOINT command_effects")
        try:
            result = callback()
            self.connection.execute("INSERT INTO command_receipts VALUES(?,?,?,?,?)", (scope, request_id, fingerprint, canonical(result), time.time()))
            self.connection.execute("RELEASE command_effects")
            return result
        except BaseException:
            self.connection.execute("ROLLBACK TO command_effects")
            self.connection.execute("RELEASE command_effects")
            raise

    def enqueue_projection(self, projection_key, watermark, payload):
        """Only validated JSON data, never paths/SQL or executable projection templates."""
        encoded = canonical(payload)
        mark = canonical(watermark)
        prior = self.connection.execute("SELECT id,content_hash FROM outbox WHERE projection_key=? AND watermark=?", (projection_key, mark)).fetchone()
        if prior:
            if prior['content_hash'] != digest(payload):
                raise StorageError("idempotency_conflict")
            return prior['id']
        cursor = self.connection.execute("INSERT INTO outbox(projection_key,watermark,payload,content_hash,state) VALUES(?,?,?,?,'pending')", (projection_key, mark, encoded, digest(payload)))
        return cursor.lastrowid
