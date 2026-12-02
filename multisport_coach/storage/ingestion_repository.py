"""Fenced offline ingestion persistence. No HTTP, secrets, AI or scheduler wiring."""
from dataclasses import dataclass, replace
import json
import math
import time

from .database import StorageError, canonical, digest


@dataclass(frozen=True)
class JobClaim:
    job_id: str
    token: int
    account_id: str
    activity_id: str
    activity_revision: int
    provider_id: str
    component: str
    normalizer_version: str
    worker: str
    run_id: str
    expires_at: float
    failure_count: int = 0

    @property
    def attempt_count(self):
        return self.failure_count + 1


def _now(value):
    value = time.time() if value is None else value
    if type(value) not in (int, float) or not math.isfinite(value):
        raise StorageError('invalid_input')
    return value


def _integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise StorageError('invalid_input')


def _text(value):
    if not isinstance(value, str) or not value or len(value) > 256:
        raise StorageError('invalid_input')


_RETRIEVAL = {'fetched_at', 'recorded_at', 'captured_at', 'ingested_at', 'synced_at', 'last_synced_at'}
_UNSET = object()


def _evidence(payload):
    result = dict(payload)
    result.pop('source_hash', None)
    result['metadata'] = {key: value for key, value in result.get('metadata', {}).items() if key != 'recorded_at'}
    for key in _RETRIEVAL:
        result.pop(key, None)
    return result


class IngestionRepository:
    """All public writes require a workspace lease or an existing fenced tx.

    `now` is a trusted worker/test clock, never a transport payload. Deadlines,
    account pauses, request receipts and activity admissions survive restarts.
    """
    def __init__(self, database):
        self.database = database

    def _account(self, tx, account_id, athlete_id=None):
        row = tx.connection.execute('SELECT * FROM ingest_accounts WHERE account_id=?', (account_id,)).fetchone()
        if row is None or (athlete_id is not None and row['athlete_id'] != athlete_id):
            raise StorageError('not_found')
        return dict(row)

    def register_account(self, tx, athlete_id, account_id, provider, *, binding_fingerprint=None, base_url=None):
        for value in (athlete_id, account_id, provider):
            _text(value)
        old = tx.connection.execute('SELECT * FROM ingest_accounts WHERE account_id=?', (account_id,)).fetchone()
        if old and (old['athlete_id'] != athlete_id or old['provider'] != provider):
            raise StorageError('idempotency_conflict')
        if (binding_fingerprint is None) != (base_url is None):
            raise StorageError('invalid_input')
        if binding_fingerprint is not None:
            _text(binding_fingerprint)
            _text(base_url)
            if old and (old['binding_fingerprint'], old['base_url']) != (binding_fingerprint, base_url):
                raise StorageError('idempotency_conflict', {'reason': 'source_binding_changed'})
        tx.connection.execute('INSERT OR IGNORE INTO ingest_accounts(account_id,athlete_id,provider,binding_fingerprint,base_url) VALUES(?,?,?,?,?)', (account_id, athlete_id, provider, binding_fingerprint, base_url))
        return self._account(tx, account_id)

    def verify_binding(self, tx, account_id, binding_fingerprint, base_url):
        account = self._account(tx, account_id)
        if not account['binding_fingerprint'] or (account['binding_fingerprint'], account['base_url']) != (binding_fingerprint, base_url):
            raise StorageError('forbidden', {'reason': 'source_binding_unverified'})
        return True

    def reconcile_account_binding(self, tx, account_id, *, expected_fingerprint, expected_base_url, binding_fingerprint, base_url):
        """Trusted host's explicit same-account verification, never a provider read."""
        account = self._account(tx, account_id)
        if (account['binding_fingerprint'], account['base_url']) != (expected_fingerprint, expected_base_url):
            raise StorageError('stale_revision')
        _text(binding_fingerprint)
        _text(base_url)
        tx.connection.execute('UPDATE ingest_accounts SET binding_fingerprint=?,base_url=? WHERE account_id=?', (binding_fingerprint, base_url, account_id))

    def create_run(self, lease, account_id, run_id, *, deadline, http_limit=30, byte_limit=50 * 1024 * 1024, activity_limit=10, now=None):
        """activity_limit counts distinct detail activities, not summary-page rows."""
        instant = _now(now)
        _text(run_id)
        for limit in (http_limit, byte_limit, activity_limit):
            _integer(limit, 1)
        deadline = _now(deadline)
        if deadline <= instant:
            raise StorageError('budget_exhausted')
        with self.database.transaction(lease, now=now) as tx:
            self._account(tx, account_id)
            old = tx.connection.execute('SELECT * FROM ingest_runs WHERE account_id=? AND run_id=?', (account_id, run_id)).fetchone()
            config = (http_limit, byte_limit, activity_limit, deadline)
            if old and tuple(old[key] for key in ('http_limit', 'byte_limit', 'activity_limit', 'deadline')) != config:
                raise StorageError('idempotency_conflict')
            tx.connection.execute('INSERT OR IGNORE INTO ingest_runs(account_id,run_id,http_limit,byte_limit,activity_limit,deadline) VALUES(?,?,?,?,?,?)', (account_id, run_id, *config))
            return dict(tx.connection.execute('SELECT * FROM ingest_runs WHERE account_id=? AND run_id=?', (account_id, run_id)).fetchone())

    def _admit(self, tx, account_id, run_id, instant):
        account = self._account(tx, account_id)
        if account['pause_code'] == 'permission_denied':
            raise StorageError('forbidden', {'reason': 'permission_denied'})
        if account['auth_paused']:
            raise StorageError('blocked_auth')
        if account['not_before'] > instant:
            raise StorageError('retry_wait', {'next_at': account['not_before']})
        run = tx.connection.execute('SELECT * FROM ingest_runs WHERE account_id=? AND run_id=?', (account_id, run_id)).fetchone()
        if not run:
            raise StorageError('not_found')
        if run['deadline'] <= instant:
            raise StorageError('budget_exhausted', {'reason': 'deadline'})
        if run['bytes_used'] + run['bytes_reserved'] >= run['byte_limit']:
            raise StorageError('budget_exhausted', {'reason': 'bytes'})
        return run

    def reserve_request(self, lease, account_id, run_id, request_key, *, now=None, byte_estimate=0, binding_fingerprint=None, base_url=None):
        instant = _now(now)
        _text(request_key)
        _integer(byte_estimate)
        with self.database.transaction(lease, now=now) as tx:
            account = self._account(tx, account_id)
            if account['binding_fingerprint'] or binding_fingerprint is not None or base_url is not None:
                self.verify_binding(tx, account_id, binding_fingerprint, base_url)
            prior = tx.connection.execute('SELECT * FROM ingest_requests WHERE account_id=? AND run_id=? AND request_key=?', (account_id, run_id, request_key)).fetchone()
            if prior:
                if prior['byte_estimate'] != byte_estimate:
                    raise StorageError('idempotency_conflict')
                return dict(prior, replayed=True)
            run = self._admit(tx, account_id, run_id, instant)
            if run['http_used'] >= run['http_limit'] or run['bytes_used'] + run['bytes_reserved'] + byte_estimate > run['byte_limit']:
                raise StorageError('budget_exhausted')
            tx.connection.execute("INSERT INTO ingest_requests(account_id,run_id,request_key,byte_estimate,state,created_at) VALUES(?,?,?,?,'reserved',?)", (account_id, run_id, request_key, byte_estimate, instant))
            tx.connection.execute('UPDATE ingest_runs SET http_used=http_used+1,bytes_reserved=bytes_reserved+? WHERE account_id=? AND run_id=?', (byte_estimate, account_id, run_id))
            return {'request_key': request_key, 'state': 'reserved', 'replayed': False}

    def record_request(self, lease, account_id, run_id, request_key, *, bytes_received=0, status=None, retry_after=None, auth_failed=False, complete=False, aborted=False, now=None):
        instant = _now(now)
        _integer(bytes_received)
        if status is not None:
            _integer(status, 100)
        if retry_after is not None:
            retry_after = _now(retry_after)
        exceeded = False
        with self.database.transaction(lease, now=now) as tx:
            self._account(tx, account_id)
            prior = tx.connection.execute('SELECT * FROM ingest_requests WHERE account_id=? AND run_id=? AND request_key=?', (account_id, run_id, request_key)).fetchone()
            if not prior:
                raise StorageError('not_found')
            if bytes_received < prior['bytes_received']:
                raise StorageError('invalid_input')
            delta = bytes_received - prior['bytes_received']
            terminal = prior['state'] in {'completed', 'aborted'}
            reserved_before = 0 if terminal else max(0, prior['byte_estimate'] - prior['bytes_received'])
            reserved_after = 0 if terminal or complete or aborted else max(0, prior['byte_estimate'] - bytes_received)
            reserved_release = reserved_before - reserved_after
            tx.connection.execute('UPDATE ingest_runs SET bytes_used=bytes_used+?,bytes_reserved=bytes_reserved-? WHERE account_id=? AND run_id=?', (delta, reserved_release, account_id, run_id))
            state = prior['state'] if terminal else ('aborted' if aborted else 'completed' if complete else 'receiving')
            tx.connection.execute('UPDATE ingest_requests SET bytes_received=?,status=COALESCE(?,status),state=? WHERE account_id=? AND run_id=? AND request_key=?', (bytes_received, status, state, account_id, run_id, request_key))
            if status == 429:
                tx.connection.execute('UPDATE ingest_accounts SET not_before=MAX(not_before,?) WHERE account_id=?', (retry_after if retry_after is not None else instant + 60, account_id))
            if status == 403:
                tx.connection.execute("UPDATE ingest_accounts SET pause_code='permission_denied' WHERE account_id=?", (account_id,))
            elif auth_failed:
                tx.connection.execute('UPDATE ingest_accounts SET auth_paused=1 WHERE account_id=?', (account_id,))
            run = tx.connection.execute('SELECT * FROM ingest_runs WHERE account_id=? AND run_id=?', (account_id, run_id)).fetchone()
            exceeded = run['bytes_used'] > run['byte_limit'] or run['deadline'] <= instant
            result = dict(run)
        # Persist observed costs even when stopping a stream for its limit.
        if exceeded:
            raise StorageError('budget_exhausted')
        return result

    def resume_account(self, tx, account_id):
        """Explicit confirmed recovery; never invoked by a read/new run."""
        self._account(tx, account_id)
        tx.connection.execute('UPDATE ingest_accounts SET auth_paused=0,pause_code=NULL WHERE account_id=?', (account_id,))
        tx.connection.execute("UPDATE detail_jobs SET state='queued',next_at=0,error_code=NULL WHERE account_id=? AND state='blocked_auth'", (account_id,))

    def enqueue_detail(self, tx, account_id, activity_id, provider_id, activity_revision, *, component='detail', normalizer_version='1', history=False, priority=0):
        account = self._account(tx, account_id)
        activity = tx.get('activity', activity_id)
        if not activity or activity['athlete_id'] != account['athlete_id']:
            raise StorageError('not_found')
        _text(provider_id)
        _text(normalizer_version)
        _integer(activity_revision, 1)
        _integer(priority)
        key = [account_id, provider_id, component, normalizer_version, activity_revision]
        job_id = 'ingest-' + digest(key)
        tx.connection.execute("INSERT OR IGNORE INTO detail_jobs(job_id,account_id,activity_id,provider_id,activity_revision,component,normalizer_version,history,priority,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,'queued',?)", (job_id, account_id, activity_id, provider_id, activity_revision, component, normalizer_version, int(history), priority, time.time()))
        return job_id

    def commit_summary_page(self, tx, account_id, run_id, page_key, items, next_cursor, *, history=False, normalizer_version='1', scope_id=None, expected_cursor=_UNSET):
        from ..ingestion_contracts import normalize_summary
        account = self._account(tx, account_id)
        scope_id = scope_id or ('history' if history else 'summary:' + run_id)
        _text(scope_id)
        _text(page_key)
        if not isinstance(items, list) or len(items) > 1000:
            raise StorageError('invalid_input')
        payload = {'items': items, 'next_cursor': next_cursor, 'history': history, 'normalizer_version': normalizer_version}
        def apply():
            checkpoint = self.discovery_checkpoint(tx, account_id, scope_id)
            current_cursor = checkpoint['cursor'] if checkpoint else None
            if expected_cursor is not _UNSET and canonical(current_cursor) != canonical(expected_cursor):
                raise StorageError('stale_revision', {'reason': 'discovery_cursor_changed'})
            results = []
            for item in items:
                provider_id = item['source_activity_id']
                _text(provider_id)
                summary = normalize_summary({key: value for key, value in item['payload'].items() if key not in _RETRIEVAL})
                # Trusted acquisition provenance is retained, never inferred from IDs.
                summary.update({'provider': account['provider'], 'account_scope': account_id, 'source_activity_id': provider_id})
                activity_id = 'activity-' + digest([account['provider'], account_id, provider_id])
                old = tx.get('activity', activity_id)
                if old and old['athlete_id'] != account['athlete_id']:
                    raise StorageError('forbidden')
                record = old if old and digest(old['payload']) == digest(summary) else tx.put('activity', activity_id, account['athlete_id'], summary, old['revision'] if old else 0)
                tx.alias('provider:' + digest([account['provider'], account_id]), provider_id, 'activity', activity_id)
                tx.connection.execute('INSERT INTO ingest_identities VALUES(?,?,?,?,?) ON CONFLICT(account_id,provider_id) DO UPDATE SET activity_revision=excluded.activity_revision,payload_hash=excluded.payload_hash', (account_id, provider_id, activity_id, record['revision'], digest(summary)))
                tx.connection.execute("UPDATE detail_jobs SET state='cancelled',error_code='superseded_observation' WHERE account_id=? AND activity_id=? AND activity_revision<? AND state IN ('queued','retry_wait')", (account_id, activity_id, record['revision']))
                priority = item.get('priority', 0 if history else 50)
                job_id = self.enqueue_detail(tx, account_id, activity_id, provider_id, record['revision'], normalizer_version=normalizer_version, history=history, priority=priority)
                results.append({'activity_id': activity_id, 'revision': record['revision'], 'job_id': job_id})
            tx.connection.execute('INSERT INTO discovery_checkpoints VALUES(?,?,?,?,?) ON CONFLICT(account_id,scope_id) DO UPDATE SET cursor=excluded.cursor,last_page=excluded.last_page,last_run_id=excluded.last_run_id', (account_id, scope_id, canonical(next_cursor), page_key, run_id))
            self._discovery_job(tx, account_id, run_id, scope_id, history, 'succeeded' if next_cursor is None else 'running')
            watermark = tx.collection_vector(account['athlete_id'], {'activity'})
            tx.enqueue_projection('activity_summary:' + account_id, watermark, {'account_id': account_id, 'watermark': watermark})
            return {'activities': results, 'next_cursor': next_cursor}
        return tx.command('discovery:' + digest([account_id, scope_id]), page_key, payload, apply)

    def _discovery_job(self, tx, account_id, run_id, scope_id, history, state, code=None, now=None):
        instant = _now(now)
        _text(scope_id)
        job_id = 'discovery-' + digest([account_id, run_id, scope_id])
        phase = 'history_identity_verification' if scope_id.startswith('history-verify:') else 'history_enumeration' if history else 'summary_discovery'
        tx.connection.execute('INSERT INTO discovery_jobs(job_id,account_id,run_id,kind,state,error_code,scope_id,phase,created_at,updated_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id,run_id,scope_id) DO UPDATE SET state=excluded.state,error_code=excluded.error_code,updated_at=excluded.updated_at,completed_at=excluded.completed_at', (job_id, account_id, run_id, 'history_backfill' if history else 'summary_sync', state, code, scope_id, phase, instant, instant, instant if state == 'succeeded' else None))
        return job_id

    def begin_discovery(self, lease, account_id, run_id, scope_id, *, history=False, now=None):
        with self.database.transaction(lease, now=now) as tx:
            self._account(tx, account_id)
            return self._discovery_job(tx, account_id, run_id, scope_id, history, 'running', now=now)

    def fail_discovery(self, lease, account_id, run_id, scope_id, code, *, state='retry_wait', history=False, now=None):
        from ..ingestion_contracts import JOB_STATES
        if state not in JOB_STATES or state in {'queued', 'running', 'succeeded'} or not isinstance(code, str) or not code or not all(ch.isalnum() or ch == '_' for ch in code):
            raise StorageError('invalid_input')
        with self.database.transaction(lease, now=now) as tx:
            self._account(tx, account_id)
            return self._discovery_job(tx, account_id, run_id, scope_id, history, state, code=code, now=now)

    def discovery_checkpoint(self, tx, account_id, scope_id):
        self._account(tx, account_id)
        row = tx.connection.execute('SELECT * FROM discovery_checkpoints WHERE account_id=? AND scope_id=?', (account_id, scope_id)).fetchone()
        return dict(row, cursor=json.loads(row['cursor'])) if row else None

    def claim_detail(self, lease, account_id, worker, run_id, *, now=None, ttl=300):
        instant = _now(now)
        _text(worker)
        if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
            raise StorageError('invalid_input')
        with self.database.transaction(lease, now=now) as tx:
            run = self._admit(tx, account_id, run_id, instant)
            account = self._account(tx, account_id)
            if tx.connection.execute("SELECT 1 FROM detail_jobs WHERE account_id=? AND state='running' AND expires_at>? LIMIT 1", (account_id, instant)).fetchone():
                return None
            args = [account_id, instant, instant]
            eligible = "account_id=? AND next_at<=? AND (state IN ('queued','retry_wait') OR (state='running' AND expires_at<=?))"
            # Every fifth dispatch advances waiting oldest history when eligible.
            history = (account['selection_count'] + 1) % 5 == 0
            row = tx.connection.execute('SELECT * FROM detail_jobs WHERE ' + eligible + (' AND history=1' if history else '') + (' ORDER BY created_at,job_id' if history else ' ORDER BY priority DESC,created_at,job_id') + ' LIMIT 1', args).fetchone()
            if row is None and history:
                row = tx.connection.execute('SELECT * FROM detail_jobs WHERE ' + eligible + ' ORDER BY priority DESC,created_at,job_id LIMIT 1', args).fetchone()
            if row is None:
                return None
            admitted = tx.connection.execute('SELECT 1 FROM ingest_run_activities WHERE account_id=? AND run_id=? AND activity_id=?', (account_id, run_id, row['activity_id'])).fetchone()
            count = tx.connection.execute('SELECT COUNT(*) FROM ingest_run_activities WHERE account_id=? AND run_id=?', (account_id, run_id)).fetchone()[0]
            if not admitted and count >= run['activity_limit']:
                raise StorageError('budget_exhausted', {'reason': 'activity_limit'})
            tx.connection.execute('INSERT OR IGNORE INTO ingest_run_activities VALUES(?,?,?)', (account_id, run_id, row['activity_id']))
            token = row['token'] + 1
            tx.connection.execute("UPDATE detail_attempts SET state='retry_wait',error_code='lease_expired',finished_at=? WHERE job_id=? AND state='running'", (instant, row['job_id']))
            tx.connection.execute("INSERT INTO detail_attempts VALUES(?,?,?,?,?,?,NULL,'running',NULL)", (row['job_id'], token, worker, run_id, instant, instant + ttl))
            tx.connection.execute("UPDATE detail_jobs SET state='running',worker=?,run_id=?,token=?,expires_at=?,error_code=NULL WHERE job_id=?", (worker, run_id, token, instant + ttl, row['job_id']))
            tx.connection.execute('UPDATE ingest_accounts SET selection_count=selection_count+1 WHERE account_id=?', (account_id,))
            return JobClaim(row['job_id'], token, account_id, row['activity_id'], row['activity_revision'], row['provider_id'], row['component'], row['normalizer_version'], worker, run_id, instant + ttl, row['failure_count'])

    def _claim(self, tx, claim, instant):
        row = tx.connection.execute('SELECT * FROM detail_jobs WHERE job_id=?', (claim.job_id,)).fetchone()
        if not row or row['account_id'] != claim.account_id or row['token'] != claim.token or row['worker'] != claim.worker or row['run_id'] != claim.run_id or row['state'] != 'running' or row['expires_at'] <= instant:
            raise StorageError('busy', {'reason': 'stale_job_lease'})
        return row

    def heartbeat_detail(self, lease, claim, *, now=None, ttl=300):
        instant = _now(now)
        if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
            raise StorageError('invalid_input')
        with self.database.transaction(lease, now=now) as tx:
            self._claim(tx, claim, instant)
            tx.connection.execute('UPDATE detail_jobs SET expires_at=? WHERE job_id=?', (instant + ttl, claim.job_id))
            tx.connection.execute('UPDATE detail_attempts SET expires_at=? WHERE job_id=? AND token=?', (instant + ttl, claim.job_id, claim.token))
        return replace(claim, expires_at=instant + ttl)

    def fail_detail(self, lease, claim, code, *, state='retry_wait', next_at=None, transient_failure=False, now=None):
        from ..ingestion_contracts import JOB_STATES
        instant = _now(now)
        if state not in JOB_STATES or state in {'running', 'queued', 'succeeded'}:
            raise StorageError('invalid_input')
        _text(code)
        if not all(ch.isalnum() or ch == '_' for ch in code):
            raise StorageError('invalid_input')
        with self.database.transaction(lease, now=now) as tx:
            job = self._claim(tx, claim, instant)
            failures = job['failure_count'] + int(transient_failure)
            current = tx.get('activity', job['activity_id'])
            if current is not None and current['revision'] != job['activity_revision']:
                state, code = 'cancelled', 'superseded_observation'
            if transient_failure and failures > 3 and state == 'retry_wait':
                state = 'failed_terminal'
            tx.connection.execute('UPDATE detail_jobs SET state=?,next_at=?,error_code=?,expires_at=0,failure_count=? WHERE job_id=?', (state, instant if next_at is None else _now(next_at), code, failures, claim.job_id))
            tx.connection.execute('UPDATE detail_attempts SET state=?,error_code=?,finished_at=? WHERE job_id=? AND token=?', (state, code, instant, claim.job_id, claim.token))

    def retry_detail(self, lease, account_id, job_id, *, now=None):
        """Explicit trusted retry policy; ordinary discovery never resets history."""
        instant = _now(now)
        with self.database.transaction(lease, now=now) as tx:
            self._account(tx, account_id)
            row = tx.connection.execute('SELECT state FROM detail_jobs WHERE job_id=? AND account_id=?', (job_id, account_id)).fetchone()
            if not row:
                raise StorageError('not_found')
            if row['state'] == 'running':
                raise StorageError('busy')
            tx.connection.execute("UPDATE detail_jobs SET state='queued',next_at=?,error_code=NULL WHERE job_id=?", (instant, job_id))

    def resolve_activity(self, tx, athlete_id, activity_id=None, source_identity=None):
        if (activity_id is None) == (source_identity is None):
            raise StorageError('invalid_input')
        if source_identity is not None:
            account_id = source_identity['account_scope']
            account = self._account(tx, account_id, athlete_id)
            if account['provider'] != source_identity['provider']:
                raise StorageError('not_found')
            row = tx.connection.execute('SELECT activity_id FROM ingest_identities WHERE account_id=? AND provider_id=?', (account_id, source_identity['source_activity_id'])).fetchone()
            activity_id = row['activity_id'] if row else None
        record = tx.get('activity', activity_id)
        if not record or record['athlete_id'] != athlete_id:
            raise StorageError('not_found')
        return record

    def current_detail(self, tx, athlete_id, activity_id):
        self.resolve_activity(tx, athlete_id, activity_id=activity_id)
        row = tx.connection.execute('SELECT d.* FROM current_detail_sets c JOIN detail_sets d USING(detail_set_id) JOIN ingest_accounts a ON a.account_id=d.account_id WHERE c.activity_id=? AND a.athlete_id=?', (activity_id, athlete_id)).fetchone()
        return json.loads(row['metadata']) if row else None

    def page_detail(self, tx, athlete_id, detail_set_id, component, after_index=-1, limit=200):
        if component not in {'samples', 'laps', 'split_groups'} or type(after_index) is not int or after_index < -1 or type(limit) is not int or not 1 <= limit <= 200:
            raise StorageError('invalid_input')
        owned = tx.connection.execute('SELECT 1 FROM detail_sets d JOIN ingest_accounts a USING(account_id) WHERE d.detail_set_id=? AND a.athlete_id=?', (detail_set_id, athlete_id)).fetchone()
        if not owned:
            raise StorageError('not_found')
        table = 'detail_' + component
        rows = list(tx.connection.execute(f'SELECT ordinal,payload FROM {table} WHERE detail_set_id=? AND ordinal>? ORDER BY ordinal LIMIT ?', (detail_set_id, after_index, limit + 1)))
        total = tx.connection.execute(f'SELECT COUNT(*) FROM {table} WHERE detail_set_id=?', (detail_set_id,)).fetchone()[0]
        return {'detail_set_id': detail_set_id, 'items': [dict(json.loads(row['payload']), index=row['ordinal']) for row in rows[:limit]], 'total': total, 'next_index': rows[limit - 1]['ordinal'] if len(rows) > limit else None}

    def get_job(self, tx, athlete_id, job_id):
        row = tx.connection.execute('SELECT j.* FROM detail_jobs j JOIN ingest_accounts a USING(account_id) WHERE j.job_id=? AND a.athlete_id=?', (job_id, athlete_id)).fetchone()
        if row:
            return dict(row, kind='detail_import')
        row = tx.connection.execute('SELECT j.* FROM discovery_jobs j JOIN ingest_accounts a USING(account_id) WHERE j.job_id=? AND a.athlete_id=?', (job_id, athlete_id)).fetchone()
        if not row:
            raise StorageError('not_found')
        return dict(row)

    def latest_activity_job(self, tx, athlete_id, activity_id):
        self.resolve_activity(tx, athlete_id, activity_id=activity_id)
        row = tx.connection.execute('SELECT j.* FROM detail_jobs j JOIN ingest_accounts a USING(account_id) WHERE j.activity_id=? AND a.athlete_id=? ORDER BY j.created_at DESC,j.activity_revision DESC LIMIT 1', (activity_id, athlete_id)).fetchone()
        return dict(row, kind='detail_import') if row else None

    def status(self, tx, athlete_id, account_id):
        account = self._account(tx, account_id, athlete_id)
        counts = {row['state']: row['count'] for row in tx.connection.execute('SELECT state,COUNT(*) AS count FROM detail_jobs WHERE account_id=? GROUP BY state', (account_id,))}
        discovery = [dict(row) for row in tx.connection.execute('SELECT j.run_id,j.kind,j.state,j.scope_id,j.phase,j.created_at,j.updated_at,j.completed_at,c.cursor FROM discovery_jobs j LEFT JOIN discovery_checkpoints c ON c.account_id=j.account_id AND c.scope_id=j.scope_id AND c.last_run_id=j.run_id WHERE j.account_id=? ORDER BY j.rowid DESC LIMIT 100', (account_id,))]
        def discovery_state(kind):
            rows = [{'run_id': row['run_id'], 'scope_id': row['scope_id'], 'state': row['state'], 'phase': row['phase'], 'created_at': row['created_at'], 'updated_at': row['updated_at'], 'completed_at': row['completed_at'], 'cursor': json.loads(row['cursor']) if row['cursor'] else None} for row in discovery if row['kind'] == kind]
            return {'runs': rows, 'total_known': False, 'freshness': 'unknown'}
        detail_count = tx.connection.execute('SELECT COUNT(*) FROM current_detail_sets WHERE account_id=?', (account_id,)).fetchone()[0]
        budgets = [dict(row) for row in tx.connection.execute('SELECT run_id,http_limit,http_used,byte_limit,bytes_used,bytes_reserved,activity_limit,deadline FROM ingest_runs WHERE account_id=? ORDER BY rowid DESC LIMIT 100', (account_id,))]
        return {'account_id': account_id, 'provider': account['provider'], 'job_counts': counts, 'auth_state': 'paused' if account['auth_paused'] else 'ready', 'source_state': account['pause_code'] or 'ready', 'retry_at': account['not_before'], 'summary': discovery_state('summary_sync'), 'history': discovery_state('history_backfill'), 'details': {'current_detail_count': detail_count, 'eligible_total': None}, 'budgets': budgets, 'readiness': {'ai_ready': False, 'cutover_ready': False}}

    def commit_detail(self, lease, claim, expected_activity_revision, normalized, *, now=None):
        from ..ingestion_contracts import normalize_detail
        normalized = normalize_detail(normalized)
        instant = _now(now)
        content_hash = digest(_evidence(normalized))
        with self.database.transaction(lease, now=now) as tx:
            def apply():
                self._claim(tx, claim, instant)
                account = self._account(tx, claim.account_id)
                identity = normalized['source_identity']
                if identity['account_scope'] != claim.account_id or identity['provider'] != account['provider'] or identity['source_activity_id'] != claim.provider_id or normalized['normalizer_version'] != claim.normalizer_version:
                    raise StorageError('invalid_input', {'reason': 'source_identity_mismatch'})
                activity = self.resolve_activity(tx, account['athlete_id'], activity_id=claim.activity_id)
                if activity['revision'] != expected_activity_revision or claim.activity_revision != expected_activity_revision:
                    raise StorageError('stale_revision')
                current = self.current_detail(tx, account['athlete_id'], claim.activity_id)
                if current and current['content_hash'] == content_hash and current['activity_observation_revision'] == expected_activity_revision:
                    metadata = current
                else:
                    detail_set_id = 'detail-' + digest([claim.account_id, claim.activity_id, expected_activity_revision, content_hash])
                    old = tx.get('detail', claim.activity_id)
                    revision = old['revision'] + 1 if old else 1
                    historical = tx.connection.execute('SELECT metadata FROM detail_sets WHERE detail_set_id=?', (detail_set_id,)).fetchone()
                    metadata = json.loads(historical['metadata']) if historical else self._insert_detail(tx, claim, normalized, detail_set_id, content_hash, revision, expected_activity_revision, instant)
                    tx.connection.execute('INSERT INTO current_detail_sets VALUES(?,?,?) ON CONFLICT(account_id,activity_id) DO UPDATE SET detail_set_id=excluded.detail_set_id', (claim.account_id, claim.activity_id, detail_set_id))
                    tx.put('detail', claim.activity_id, account['athlete_id'], {'detail_set_id': detail_set_id, 'content_hash': content_hash, 'activity_observation_revision': expected_activity_revision}, old['revision'] if old else 0)
                    tx.enqueue_projection('activity_detail:' + claim.activity_id, {'detail_revision': revision}, {'detail_set_id': detail_set_id, 'content_hash': content_hash})
                tx.connection.execute("UPDATE detail_jobs SET state='succeeded',detail_set_id=?,expires_at=0,error_code=NULL WHERE job_id=?", (metadata['detail_set_id'], claim.job_id))
                tx.connection.execute("UPDATE detail_attempts SET state='succeeded',finished_at=? WHERE job_id=? AND token=?", (instant, claim.job_id, claim.token))
                return metadata
            return tx.command('detail:' + claim.job_id, str(claim.token), {'activity_revision': expected_activity_revision, 'content_hash': content_hash}, apply)

    def _insert_detail(self, tx, claim, normalized, detail_set_id, content_hash, revision, activity_revision, instant):
        metadata = {key: value for key, value in normalized.items() if key not in {'samples', 'laps', 'split_groups'}}
        metadata.update({'detail_set_id': detail_set_id, 'revision': revision, 'content_hash': content_hash, 'activity_id': claim.activity_id, 'activity_observation_revision': activity_revision})
        for component in ('samples', 'laps', 'split_groups'):
            metadata['components'][component]['record_count'] = len(normalized[component])
        metadata['components']['zones']['record_count'] = len(normalized['zone_snapshots']) + len(normalized['zone_durations'])
        tx.connection.execute('INSERT INTO detail_sets VALUES(?,?,?,?,?,?,?,?,?,?)', (detail_set_id, claim.account_id, claim.activity_id, activity_revision, revision, claim.normalizer_version, normalized['source_hash'], content_hash, canonical(metadata), instant))
        for component in ('samples', 'laps', 'split_groups', 'zone_snapshots', 'zone_durations', 'relationships'):
            rows = normalized[component]
            if component == 'samples':
                tx.connection.executemany('INSERT INTO detail_samples VALUES(?,?,?,?)', [(detail_set_id, index, item['elapsed_seconds'], canonical(item)) for index, item in enumerate(rows)])
            else:
                tx.connection.executemany('INSERT INTO detail_' + component + ' VALUES(?,?,?)', [(detail_set_id, index, canonical(item)) for index, item in enumerate(rows)])
        for component, coverage in metadata['components'].items():
            tx.connection.execute('INSERT INTO detail_coverage VALUES(?,?,?)', (detail_set_id, component, canonical(coverage)))
        return metadata

    def link_activities(self, tx, athlete_id, parent_id, child_id, role, ordinal, detail_set_id):
        """Explicit known identity links only; FIT session partitions create no IDs."""
        if role not in {'leg', 'transition', 'equivalent'} or parent_id == child_id:
            raise StorageError('invalid_input')
        _integer(ordinal)
        for activity_id in (parent_id, child_id):
            self.resolve_activity(tx, athlete_id, activity_id=activity_id)
        cycle = tx.connection.execute('WITH RECURSIVE descendants(id) AS (SELECT child_id FROM activity_relationships WHERE parent_id=? UNION SELECT r.child_id FROM activity_relationships r JOIN descendants d ON r.parent_id=d.id) SELECT 1 FROM descendants WHERE id=? LIMIT 1', (child_id, parent_id)).fetchone()
        if cycle:
            raise StorageError('invalid_input', {'reason': 'cyclic_activity_relationship'})
        owned = tx.connection.execute('SELECT 1 FROM detail_sets d JOIN ingest_accounts a USING(account_id) WHERE d.detail_set_id=? AND a.athlete_id=?', (detail_set_id, athlete_id)).fetchone()
        if not owned:
            raise StorageError('not_found')
        tx.connection.execute('INSERT OR IGNORE INTO activity_relationships VALUES(?,?,?,?,?)', (parent_id, child_id, role, ordinal, detail_set_id))
