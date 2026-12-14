"""Shared explicit host lifecycle; saved reads never construct external clients."""
from __future__ import annotations
from dataclasses import dataclass
import math
import logging
import sqlite3
import hashlib
import os
from pathlib import Path
import threading
import time
import uuid

from .application import CoachService
from .storage.database import Database, Lease, StorageError, digest


def initialize_workspace(database):
    """Explicit setup/upgrade only. Opening a host never initializes a database."""
    path = Path(database.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    database.initialize()


@dataclass(frozen=True)
class WorkContext:
    runtime: object
    run_id: str
    deadline: float

    @property
    def lease(self):
        self.check_active()
        return self.runtime.lease

    def check_active(self, external=True):
        self.runtime.check_active(external=external)
        if self.runtime.clock() >= self.deadline:
            raise StorageError('not_ready', {'reason': 'host_work_deadline'})


class HostRuntime:
    """One OS owner, one renewable fence, serialized explicit command/worker work.

    Factories take (secret, WorkContext); worker callbacks take (client, context).
    A factory must wire context.check_active into each external request boundary.
    No transport, provider, source, secret or scheduling defaults are installed.
    """
    def __init__(self, database, *, readonly=False, lease_ttl=120, renew_interval=20,
                 provider_factory=None, source_factory=None, elevation_factory=None,
                 secret_resolver=None, clock=time.time, service_factory=CoachService):
        if type(readonly) is not bool or any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0 for value in (lease_ttl, renew_interval)) or renew_interval >= lease_ttl / 2:
            raise StorageError('invalid_input')
        self.database = database
        self.readonly = readonly
        self.lease_ttl, self.renew_interval = lease_ttl, renew_interval
        self.factories = {'provider': provider_factory, 'source': source_factory, 'elevation': elevation_factory}
        self.secret_resolver = secret_resolver
        self.clock, self.service_factory = clock, service_factory
        self.owner_id = 'host:' + str(os.getpid()) + ':' + uuid.uuid4().hex
        self.lease = None
        self._owner_context = None
        self._thread = None
        self._stop = threading.Event()
        self._failed = threading.Event()
        self.failure_code = None
        self.failure_reason = None
        self._state_lock = threading.RLock()
        self._work_lock = threading.RLock()
        self._active = False
        self._migration_cache = None

    def __enter__(self):
        with self._state_lock:
            if self._active or self._stop.is_set():
                raise StorageError('not_ready')
            if not Path(self.database.path).is_file():
                raise StorageError('not_ready', {'reason': 'explicit_workspace_setup_required'})
            # Validates current schema/installation without mutations.
            with self.database.read():
                pass
            self.refresh_migration()
            if not self.readonly:
                self._owner_context = self.database.owner(self.owner_id, ttl=self.lease_ttl)
                self.lease = self._owner_context.__enter__()
            self._active = True
            if not self.readonly:
                self._thread = threading.Thread(target=self._renew_loop, name='coach-host-lease', daemon=True)
                self._thread.start()
            return self

    def __exit__(self, exc_type, exc, traceback):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=6)
        with self._work_lock:
            with self._state_lock:
                self._active = False
                if self._owner_context is not None:
                    self._owner_context.__exit__(exc_type, exc, traceback)
                    self._owner_context = None
                self.lease = None

    def _mark_failed(self, stage, error):
        # Whitelisted type/category only: exception messages, paths, SQL and
        # adapter details must never reach logs or status.
        code = getattr(error, 'code', None)
        category = 'storage_' + code if isinstance(error, StorageError) and code in {'busy', 'not_ready', 'stale_revision', 'forbidden', 'unavailable'} else 'database_error' if isinstance(error, sqlite3.Error) else 'os_error' if isinstance(error, OSError) else 'runtime_error'
        first_failure = not self._failed.is_set()
        if first_failure:
            self.failure_code = stage + '_' + category
            reason = getattr(error, 'details', {}).get('lease_state') if isinstance(error, StorageError) else None
            self.failure_reason = reason if reason in {'missing', 'owner_changed', 'token_changed', 'expired'} else 'unspecified'
        self._failed.set()
        self._stop.set()
        if first_failure:
            try:
                logging.getLogger(__name__).error('Workspace runtime stopped: %s (%s). Check prior ownership and restart the app; no automatic reacquisition.', self.failure_code, self.failure_reason)
            except Exception:
                pass  # A broken log handler must never prevent fail-closed flags.

    def _renew_loop(self):
        while not self._stop.wait(self.renew_interval):
            try:
                self.renew()
            except Exception as error:
                self._mark_failed('lease_renewal', error)
                return

    def renew(self):
        """Same-token CAS under writer transaction; expired ownership never revives."""
        with self._state_lock:
            if self.readonly or not self._active or self._failed.is_set() or self._stop.is_set():
                raise StorageError('not_ready', {'reason': 'host_inactive'})
            old = self.lease
            now = self.clock()
            try:
                with self.database.transaction(old, now=now) as tx:
                    changed = tx.connection.execute('UPDATE workspace_owner SET expires_at=? WHERE singleton=1 AND owner=? AND token=? AND expires_at>?', (now + self.lease_ttl, old.owner, old.token, now)).rowcount
                    if changed != 1:
                        raise StorageError('busy', {'reason': 'host_ownership_lost'})
                self.lease = Lease(old.owner, old.token, now + self.lease_ttl)
                return self.lease
            except Exception as error:
                self._mark_failed('lease_renewal', error)
                raise

    @staticmethod
    def _small_file_hash(path, maximum=16 * 1024 * 1024):
        sha, size = hashlib.sha256(), 0
        with path.open('rb') as stream:
            while block := stream.read(65536):
                size += len(block)
                if size > maximum:
                    raise StorageError('not_ready')
                sha.update(block)
        return sha.hexdigest()

    def refresh_migration(self):
        """Full archive validation once at startup or after explicit activation."""
        self._migration_cache = None
        with self.database.read() as tx:
            state = tx.get('migration_state', 'migration-state')
        if state is None:
            return
        root = Path(self.database.path).parent
        if state['payload'].get('status') != 'active' or (root / '.migration-pending').exists():
            return
        try:
            from .production_migration import validate_activation
            receipt = validate_activation(self.database)
            self._migration_cache = {'receipt_hash': receipt['receipt_hash'], 'record_hash': digest(receipt), 'manifest_hash': receipt['manifest_hash'],
                'receipt_file_hash': self._small_file_hash(root / 'canonical-activation.json'),
                'manifest_file_hash': self._small_file_hash(root / 'private-preservation' / 'manifest.json')}
        except Exception:
            # A failed activation proof still permits saved-state/wizard reads.
            self._migration_cache = None

    def _offline(self):
        root = Path(self.database.path).parent
        if any((root / marker).exists() for marker in ('restore.json', '.offline', '.restored-workspace', '.synthetic-workspace', '.migration-pending')):
            return True
        # Marker removal is never authority. Migrated DBs require the immutable
        # DB receipt plus unchanged published receipt/manifest identity.
        try:
            with self.database.read() as tx:
                state = tx.get('migration_state', 'migration-state')
                if state is None:
                    return False
                cache = self._migration_cache
                if not cache or state['payload'].get('status') != 'active' or state['payload'].get('receipt_hash') != cache['receipt_hash']:
                    return True
                record = tx.get('migration_activation', cache['receipt_hash'])
                if not record or digest(record['payload']) != cache['record_hash'] or state['payload'].get('manifest_hash') != cache['manifest_hash']:
                    return True
            return (self._small_file_hash(root / 'canonical-activation.json') != cache['receipt_file_hash'] or
                self._small_file_hash(root / 'private-preservation' / 'manifest.json') != cache['manifest_file_hash'])
        except Exception:
            return True

    def raise_if_failed(self):
        """Called by the serving thread so normal cleanup releases ownership."""
        if self._failed.is_set():
            raise StorageError('not_ready', {'reason': self.failure_code})

    def _check_running(self):
        if not self._active or self._failed.is_set() or self._stop.is_set():
            raise StorageError('not_ready', {'reason': self.failure_code or 'host_inactive'})

    def check_active(self, *, external=False):
        # Archive reads and hashing can block on storage. They must not hold the
        # renewal mutex; recheck lifecycle and the durable fence after the proof.
        with self._state_lock:
            self._check_running()
            if external and self.readonly:
                raise StorageError('forbidden', {'reason': 'host_external_effects_disabled'})
        offline = self._offline() if external else False
        with self._state_lock:
            self._check_running()
            if offline:
                raise StorageError('forbidden', {'reason': 'host_external_effects_disabled'})
            if not self.readonly:
                try:
                    with self.database.read() as tx:
                        tx.check_lease(self.lease, self.clock())
                except Exception as error:
                    self._mark_failed('lease_check', error)
                    raise

    def query(self, callback):
        self.check_active()
        # Lease-free query facade prevents accidentally using the query path as
        # a command authority. Its query methods read current saved state only.
        return callback(self.service_factory(self.database, None))

    def command(self, callback):
        if not self._work_lock.acquire(blocking=False):
            raise StorageError('busy', {'reason': 'host_worker_active'})
        try:
            self.check_active()
            if self.readonly:
                raise StorageError('forbidden', {'reason': 'host_readonly'})
            result = callback(self.service_factory(self.database, self.lease))
            self.check_active()
            return result
        finally:
            self._work_lock.release()

    def admit(self, callback):
        """Short durable admission only; never wait behind network worker work.

        Trusted callers restrict this seam to bounded database transactions.
        External effects continue to use the serialized run_tick boundary.
        """
        self.check_active()
        if self.readonly:
            raise StorageError('forbidden', {'reason': 'host_readonly'})
        result = callback(self.service_factory(self.database, self.lease))
        self.check_active()
        return result

    def run_tick(self, kind, callback, *, secret_ref=None, max_seconds=55, factory=None):
        if kind not in self.factories or type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or not 0 < max_seconds < self.lease_ttl - 5:
            raise StorageError('invalid_input')
        with self._work_lock:
            self.check_active(external=True)
            factory = factory or self.factories[kind]
            if factory is None:
                raise StorageError('not_ready', {'reason': 'host_factory_unconfigured'})
            # New ID on every tick, including retries and distinct source runs.
            context = WorkContext(self, kind + ':' + uuid.uuid4().hex, self.clock() + max_seconds)
            secret = None
            if secret_ref is not None:
                if self.secret_resolver is None:
                    raise StorageError('not_ready', {'reason': 'host_secret_resolver_unconfigured'})
                secret = self.secret_resolver(secret_ref)
            context.check_active()
            client = factory(secret, context)
            try:
                context.check_active()
                result = callback(client, context)
                context.check_active()
                return result
            finally:
                close = getattr(client, 'close', None)
                if callable(close):
                    close()
