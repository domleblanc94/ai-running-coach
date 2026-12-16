"""Durable coaching admission and uncertainty. No provider, secret or env access."""
from datetime import date, datetime, timezone
from dataclasses import asdict, dataclass
import json
import math
import time
import uuid

from .database import StorageError, canonical, digest


def _now(value):
    value = time.time() if value is None else value
    if type(value) not in (int, float) or not math.isfinite(value):
        raise StorageError('invalid_input')
    return value


def _text(value, maximum=256):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise StorageError('invalid_input')


def _code(value):
    if value is not None and (not isinstance(value, str) or not value or len(value) > 128 or not all(ch.isalnum() or ch == '_' for ch in value)):
        raise StorageError('invalid_input')


def _day(value):
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError()
    except (TypeError, ValueError):
        raise StorageError('invalid_input') from None
    return value


@dataclass(frozen=True)
class ReconciliationProof:
    """Trusted provider reconciler evidence, never deserialized from client JSON.

    Current explicit adapters advertise no such capability and cannot create a
    proof. A future adapter must establish its guarantee before using this seam.
    """
    capability: str
    provider: str
    request_key: str
    evidence_hash: str
    verified_at: float


class CoachingRepository:
    def __init__(self, database):
        self.database = database
        self.installation_id = database.installation_id

    def _policy(self, tx):
        row = tx.connection.execute('SELECT * FROM coaching_policy WHERE installation_id=?', (self.installation_id,)).fetchone()
        if row is None:
            raise StorageError('not_ready', {'reason': 'coaching_policy_missing'})
        return dict(row)

    def _decision(self, tx, kind, actor, reason, payload, *, athlete_id=None, job_id=None, attempt_id=None, now=None, decision_id=None):
        _text(actor)
        _text(reason, 1000)
        decision_id = decision_id or 'decision-' + uuid.uuid4().hex
        tx.connection.execute('INSERT INTO coaching_decisions VALUES(?,?,?,?,?,?,?,?,?,?)', (decision_id, self.installation_id, athlete_id, job_id, attempt_id, kind, actor, reason, canonical(payload), _now(now)))
        return decision_id

    def configure_policy(self, tx, *, daily_limit, run_limit, max_attempts=4, expected_revision=0, actor='trusted_configuration', reason='Explicit trusted coaching configuration'):
        _text(actor)
        _text(reason, 1000)
        for value in (daily_limit, run_limit, expected_revision):
            if type(value) is not int or value < 0:
                raise StorageError('invalid_input')
        if type(max_attempts) is not int or not 1 <= max_attempts <= 10:
            raise StorageError('invalid_input')
        old = tx.connection.execute('SELECT * FROM coaching_policy WHERE installation_id=?', (self.installation_id,)).fetchone()
        if (old['revision'] if old else 0) != expected_revision:
            raise StorageError('stale_revision')
        tx.connection.execute('INSERT INTO coaching_policy(installation_id,revision,daily_limit,run_limit,max_attempts) VALUES(?,?,?,?,?) ON CONFLICT(installation_id) DO UPDATE SET revision=excluded.revision,daily_limit=excluded.daily_limit,run_limit=excluded.run_limit,max_attempts=excluded.max_attempts', (self.installation_id, expected_revision + 1, daily_limit, run_limit, max_attempts))
        result = self._policy(tx)
        self._decision(tx, 'configure_policy', actor, reason, result)
        return result

    def save_snapshot(self, tx, snapshot):
        from ..coaching_contracts import validate_snapshot
        snapshot = validate_snapshot(snapshot)
        if snapshot['installation_id'] != self.installation_id:
            raise StorageError('forbidden')
        old = tx.connection.execute('SELECT * FROM coaching_snapshots WHERE snapshot_id=?', (snapshot['snapshot_id'],)).fetchone()
        encoded = canonical(snapshot)
        if old and old['payload'] != encoded:
            raise StorageError('idempotency_conflict')
        tx.connection.execute('INSERT OR IGNORE INTO coaching_snapshots VALUES(?,?,?,?,?,?)', (snapshot['snapshot_id'], self.installation_id, snapshot['athlete_id'], snapshot['content_hash'], encoded, time.time()))
        return snapshot

    def get_snapshot(self, tx, athlete_id, snapshot_id):
        row = tx.connection.execute('SELECT payload FROM coaching_snapshots WHERE snapshot_id=? AND installation_id=? AND athlete_id=?', (snapshot_id, self.installation_id, athlete_id)).fetchone()
        if row is None:
            raise StorageError('not_found')
        return json.loads(row['payload'])

    def _dependencies(self, tx, snapshot):
        changed = {}
        for key, expected in snapshot['dependencies'].items():
            kind, entity_id = key.split(':', 1)
            if kind == 'collection':
                current = tx.collection_vector(snapshot['athlete_id'], {entity_id})[key]
            else:
                row = tx.get(kind, entity_id)
                if row and row['athlete_id'] != snapshot['athlete_id']:
                    raise StorageError('not_found')
                current = row['revision'] if row else 0
            if current != expected:
                changed[key] = current
        if changed:
            raise StorageError('stale_revision', {'revisions': changed})

    def admit(self, tx, *, athlete_id, operation, question, snapshot_id, origin, deadline, run_id, trigger='manual', restart_expired=False, actor=None, request_id=None, now=None):
        _text(athlete_id)
        _text(operation, 128)
        _text(question, 4000)
        _text(run_id)
        _text(trigger, 128)
        if origin not in {'interactive', 'scheduled'}:
            raise StorageError('invalid_input')
        snapshot = self.get_snapshot(tx, athlete_id, snapshot_id)
        question = ' '.join(question.split())
        if question != ' '.join(snapshot['question'].split()):
            raise StorageError('invalid_input', {'reason': 'snapshot_question_mismatch'})
        policy = self._policy(tx)
        instant = _now(now)
        if origin == 'scheduled':
            # Schedule slots prevent duplicate ticks. This gate also prevents
            # unchanged failed/unknown evidence being repaid on a later day.
            previous = tx.connection.execute("SELECT j.* FROM coaching_jobs j WHERE j.installation_id=? AND j.athlete_id=? AND j.origin='scheduled' AND j.operation=? ORDER BY j.rowid DESC LIMIT 1", (self.installation_id, athlete_id, operation)).fetchone()
            if previous:
                prior = self.get_snapshot(tx, athlete_id, previous['snapshot_id'])
                material = lambda value: {key: revision for key, revision in value['dependencies'].items() if key.startswith('collection:')}
                same = previous['policy_revision'] == policy['revision'] and material(prior) == material(snapshot) and all(prior.get(key) == snapshot.get(key) for key in ('provider_identity', 'question', 'mode', 'versions'))
                batch = snapshot['mandatory'].get('new_activity_batch', [])
                prior_batch = prior['mandatory'].get('new_activity_batch', [])
                if same and (batch == prior_batch or not batch):
                    retry_invalid = previous['state'] == 'invalid_response' and prior['local_date'] != snapshot['local_date']
                    if retry_invalid:
                        attempts = 0
                        for historical in tx.connection.execute("SELECT j.snapshot_id,COUNT(a.attempt_id) AS attempts FROM coaching_jobs j LEFT JOIN coaching_attempts a USING(job_id) WHERE j.installation_id=? AND j.athlete_id=? AND j.origin='scheduled' AND j.operation=? AND j.policy_revision=? GROUP BY j.job_id ORDER BY j.rowid DESC LIMIT 1000", (self.installation_id, athlete_id, operation, policy['revision'])):
                            captured = self.get_snapshot(tx, athlete_id, historical['snapshot_id'])
                            if material(captured) == material(snapshot) and all(captured.get(key) == snapshot.get(key) for key in ('provider_identity', 'question', 'mode', 'versions')):
                                attempts += historical['attempts']
                        retry_invalid = attempts < policy['max_attempts']
                    if not retry_invalid:
                        return dict(previous)
                if prior['local_date'] == snapshot['local_date']:
                    return dict(previous)
        fingerprint = digest([athlete_id, operation, question, snapshot['content_hash'], origin, policy['revision']])
        old = tx.connection.execute('SELECT * FROM coaching_jobs WHERE installation_id=? AND athlete_id=? AND fingerprint=? ORDER BY generation DESC LIMIT 1', (self.installation_id, athlete_id, fingerprint)).fetchone()
        generation, predecessor = 0, None
        if old:
            safe_states = {'queued', 'retry_wait', 'blocked_input', 'failed', 'expired', 'stale_context', 'invalid_response'}
            unsafe = tx.connection.execute("SELECT 1 FROM coaching_attempts a JOIN coaching_jobs j USING(job_id) WHERE j.installation_id=? AND j.athlete_id=? AND j.fingerprint=? AND (a.phase IN ('reserved','dispatched','unknown','response_received') OR a.budget_state='uncertain') LIMIT 1", (self.installation_id, athlete_id, fingerprint)).fetchone()
            if restart_expired is not True or origin != 'interactive' or old['deadline'] > instant or old['state'] not in safe_states or old['successful_review_id'] is not None or unsafe:
                return dict(old)
            _text(actor)
            _text(request_id)
            generation, predecessor = old['generation'] + 1, old['job_id']
            if generation >= policy['max_attempts']:
                raise StorageError('not_ready', {'reason': 'successor_generation_limit'})
        self._dependencies(tx, snapshot)
        deadline = _now(deadline)
        if deadline <= instant:
            raise StorageError('not_ready', {'reason': 'deadline'})
        job_id = 'coaching-' + uuid.uuid4().hex
        tx.connection.execute("INSERT INTO coaching_jobs(job_id,installation_id,athlete_id,snapshot_id,fingerprint,operation,question,origin,trigger,run_id,policy_revision,state,ready_at,deadline,created_at,updated_at,generation,predecessor_job_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',0,?,?,?,?,?)", (job_id, self.installation_id, athlete_id, snapshot_id, fingerprint, operation, question, origin, trigger, run_id, policy['revision'], deadline, instant, instant, generation, predecessor))
        if predecessor is not None:
            tx.connection.execute("UPDATE coaching_jobs SET state='expired',updated_at=? WHERE job_id=?", (instant, predecessor))
            self._decision(tx, 'expired_job_successor', actor, 'Explicit new human review request after an expired inactive job', {'request_id': request_id, 'predecessor_job_id': predecessor, 'successor_job_id': job_id, 'generation': generation, 'old_deadline': old['deadline'], 'new_deadline': deadline, 'run_id': run_id}, athlete_id=athlete_id, job_id=job_id, now=instant)
        return self.get_job(tx, athlete_id, job_id)

    def get_job(self, tx, athlete_id, job_id):
        row = tx.connection.execute('SELECT * FROM coaching_jobs WHERE installation_id=? AND athlete_id=? AND job_id=?', (self.installation_id, athlete_id, job_id)).fetchone()
        if row is None:
            raise StorageError('not_found')
        return dict(row)

    def _job(self, tx, job_id):
        row = tx.connection.execute('SELECT * FROM coaching_jobs WHERE installation_id=? AND job_id=?', (self.installation_id, job_id)).fetchone()
        if row is None:
            raise StorageError('not_found')
        return dict(row)

    def get_attempt(self, tx, athlete_id, attempt_id, *, private=False):
        row = tx.connection.execute('SELECT * FROM coaching_attempts WHERE installation_id=? AND athlete_id=? AND attempt_id=?', (self.installation_id, athlete_id, attempt_id)).fetchone()
        if row is None:
            raise StorageError('not_found')
        result = dict(row)
        result['usage'] = json.loads(result['usage']) if result['usage'] is not None else None
        if private:
            for key in ('response', 'prepared', 'transport_result'):
                result[key] = json.loads(result[key]) if result[key] else None
        else:
            for key in ('dispatch_token', 'writer_owner', 'writer_fence', 'response', 'prepared', 'transport_result'):
                result.pop(key, None)
        return result

    def _attempt(self, tx, attempt_id, token=None, lease=None):
        row = tx.connection.execute('SELECT * FROM coaching_attempts WHERE installation_id=? AND attempt_id=?', (self.installation_id, attempt_id)).fetchone()
        if row is None:
            raise StorageError('not_found')
        if token is not None and row['dispatch_token'] != token:
            raise StorageError('forbidden')
        if lease is not None and (row['writer_owner'] != lease.owner or row['writer_fence'] != lease.token):
            raise StorageError('busy', {'reason': 'stale_attempt_fence'})
        return dict(row)

    def budget_status(self, tx, *, utc_day=None, run_id=None, now=None):
        utc_day = _day(utc_day) if utc_day is not None else datetime.fromtimestamp(_now(now), timezone.utc).date().isoformat()
        policy = self._policy(tx)
        extra = tx.connection.execute('SELECT amount FROM coaching_extra_allowances WHERE installation_id=? AND utc_day=?', (self.installation_id, utc_day)).fetchone()
        used = tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts WHERE installation_id=? AND utc_day=? AND budget_state!='released'", (self.installation_id, utc_day)).fetchone()[0]
        legacy = tx.get('migration_budget', 'legacy-budget-handoff')
        legacy_used = 0
        if legacy and legacy['payload'].get('utc_day') == utc_day:
            saved = legacy['payload']
            legacy_used = saved.get('known_request_count', 0) if saved.get('budget_mode') == 'counted_legacy_requests' else policy['daily_limit']
        used += legacy_used
        run_used = tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts WHERE installation_id=? AND run_id=? AND budget_state!='released'", (self.installation_id, run_id)).fetchone()[0] if run_id is not None else None
        return {'utc_day': utc_day, 'daily_limit': policy['daily_limit'], 'extra_allowance': extra['amount'] if extra else 0, 'used': used, 'legacy_used': legacy_used, 'legacy_budget': legacy['payload'] if legacy and legacy['payload'].get('utc_day') == utc_day else None, 'run_limit': policy['run_limit'], 'run_used': run_used, 'cooldown_until': policy['cooldown_until'], 'cooldown_reason': policy['cooldown_reason'], 'cooldown_method': policy['cooldown_method']}

    def check_lease_coverage(self, tx, lease, deadline, grace=5):
        """Host owns renewal; refuse paid I/O without room to persist its outcome."""
        deadline = _now(deadline)
        if type(grace) not in (int, float) or not math.isfinite(grace) or grace < 0:
            raise StorageError('invalid_input')
        owner = tx.connection.execute('SELECT * FROM workspace_owner WHERE singleton=1').fetchone()
        if owner is None or owner['owner'] != lease.owner or owner['token'] != lease.token or owner['expires_at'] <= deadline + grace:
            raise StorageError('not_ready', {'reason': 'workspace_lease_too_short'})
        return True

    def reserve_attempt(self, lease, job_id, *, now=None):
        instant = _now(now)
        with self.database.transaction(lease, now=now) as tx:
            job = self._job(tx, job_id)
            policy = self._policy(tx)
            if job['state'] not in {'queued', 'retry_wait'}:
                raise StorageError('not_ready', {'reason': job['state']})
            self.check_lease_coverage(tx, lease, job['deadline'])
            if job['deadline'] <= instant or job['ready_at'] > instant or policy['cooldown_until'] > instant:
                raise StorageError('not_ready', {'reason': 'deadline_or_cooldown'})
            if job['policy_revision'] != policy['revision']:
                raise StorageError('stale_revision', {'reason': 'policy_changed'})
            self._dependencies(tx, self.get_snapshot(tx, job['athlete_id'], job['snapshot_id']))
            budgets = self.budget_status(tx, run_id=job['run_id'], now=instant)
            attempts = tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts WHERE job_id=? AND budget_state!='released'", (job_id,)).fetchone()[0]
            if budgets['used'] >= budgets['daily_limit'] + budgets['extra_allowance'] or budgets['run_used'] >= budgets['run_limit'] or attempts >= policy['max_attempts']:
                raise StorageError('budget_exhausted')
            attempt_no = tx.connection.execute('SELECT COALESCE(MAX(attempt_no),0)+1 FROM coaching_attempts WHERE job_id=?', (job_id,)).fetchone()[0]
            attempt_id, request_key, dispatch_token = ('attempt-' + uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex)
            tx.connection.execute("INSERT INTO coaching_attempts(attempt_id,installation_id,athlete_id,job_id,attempt_no,request_key,dispatch_token,writer_owner,writer_fence,phase,budget_state,utc_day,run_id,reserved_at) VALUES(?,?,?,?,?,?,?,?,?,'reserved','reserved',?,?,?)", (attempt_id, self.installation_id, job['athlete_id'], job_id, attempt_no, request_key, dispatch_token, lease.owner, lease.token, budgets['utc_day'], job['run_id'], instant))
            tx.connection.execute("UPDATE coaching_jobs SET state='running',last_attempt_id=?,updated_at=? WHERE job_id=?", (attempt_id, instant, job_id))
            result = self.get_attempt(tx, job['athlete_id'], attempt_id, private=True)
            result['snapshot_id'] = job['snapshot_id']
            return result

    def mark_dispatched(self, lease, attempt_id, dispatch_token, *, now=None):
        instant = _now(now)
        rejected = None
        with self.database.transaction(lease, now=now) as tx:
            attempt = self._attempt(tx, attempt_id, dispatch_token, lease)
            if attempt['phase'] != 'reserved':
                raise StorageError('not_ready', {'reason': 'dispatch_marker_already_consumed'})
            job = self._job(tx, attempt['job_id'])
            policy = self._policy(tx)
            current_day = datetime.fromtimestamp(instant, timezone.utc).date().isoformat()
            try:
                self.check_lease_coverage(tx, lease, job['deadline'])
                if job['policy_revision'] != policy['revision']:
                    raise StorageError('stale_revision', {'reason': 'policy_changed'})
                if current_day != attempt['utc_day']:
                    raise StorageError('not_ready', {'reason': 'dispatch_day_changed'})
                if job['deadline'] <= instant or job['state'] != 'running':
                    raise StorageError('not_ready', {'reason': 'deadline_or_cancelled'})
                if policy['cooldown_until'] > instant:
                    raise StorageError('not_ready', {'reason': 'cooldown'})
                if attempt['prepared'] is None:
                    raise StorageError('not_ready', {'reason': 'prepared_request_missing'})
                if json.loads(attempt['prepared'])['deadline'] <= instant:
                    raise StorageError('not_ready', {'reason': 'prepared_deadline'})
                budgets = self.budget_status(tx, run_id=job['run_id'], now=instant)
                if budgets['used'] > budgets['daily_limit'] + budgets['extra_allowance'] or budgets['run_used'] > budgets['run_limit']:
                    raise StorageError('budget_exhausted')
                self._dependencies(tx, self.get_snapshot(tx, job['athlete_id'], job['snapshot_id']))
            except StorageError as error:
                # A reserved marker proves transport has not been authorized yet.
                self._failed(tx, attempt, 'dispatch_precondition_changed', 'released', instant)
                state = 'stale_context' if error.code == 'stale_revision' else 'expired' if job['deadline'] <= instant else 'queued'
                tx.connection.execute('UPDATE coaching_jobs SET state=?,updated_at=? WHERE job_id=?', (state, instant, job['job_id']))
                rejected = error
            else:
                tx.connection.execute("UPDATE coaching_attempts SET phase='dispatched',budget_state='spent',dispatched_at=? WHERE attempt_id=?", (instant, attempt_id))
                result = {'attempt_id': attempt_id, 'request_key': attempt['request_key'], 'dispatch': True}
        if rejected:
            raise rejected
        return result

    def _result(self, result, phases=('response_received',)):
        allowed = {'phase', 'error_code', 'http_status', 'provider_request_id', 'retry_at', 'text', 'finish_reason', 'usage', 'response_hash', 'body_bytes', 'body_complete'}
        if not isinstance(result, dict) or set(result) - allowed or result.get('phase') not in phases or type(result.get('body_complete')) is not bool or (not result['body_complete'] and not result.get('error_code')):
            raise StorageError('invalid_input')
        if result.get('phase') != 'response_received' and result.get('text') not in (None, ''):
            raise StorageError('invalid_input')
        encoded = canonical(result)
        if len(encoded.encode('utf-8')) > 1024 * 1024 or (result.get('text') is not None and not isinstance(result['text'], str)):
            raise StorageError('invalid_input')
        if type(result.get('body_bytes', 0)) is not int or result.get('body_bytes', 0) < 0 or (result.get('http_status') is not None and (type(result['http_status']) is not int or not 100 <= result['http_status'] <= 599)):
            raise StorageError('invalid_input')
        for field in ('finish_reason', 'response_hash'):
            if result.get(field) is not None:
                _text(result[field])
        usage = result.get('usage') if result.get('usage') is not None else {}
        if not isinstance(usage, dict) or set(usage) - {'input_tokens', 'output_tokens', 'total_tokens'}:
            raise StorageError('invalid_input')
        usage = {key: usage.get(key) for key in ('input_tokens', 'output_tokens', 'total_tokens')}
        if any(value is not None and (type(value) is not int or value < 0) for value in usage.values()):
            raise StorageError('invalid_input')
        _code(result.get('error_code'))
        if result.get('provider_request_id') is not None:
            _text(result['provider_request_id'])
        if result.get('retry_at') is not None:
            _now(result['retry_at'])
        return encoded, canonical(usage)

    def _received(self, tx, attempt, result, instant):
        encoded, usage = self._result(result)
        tx.connection.execute("UPDATE coaching_attempts SET phase='response_received',budget_state='spent',response_at=?,provider_request_id=?,response=?,response_hash=?,usage=?,transport_outcome='response_received',error_code=?,retry_at=? WHERE attempt_id=?", (instant, result.get('provider_request_id'), encoded, digest(result), usage, result.get('error_code'), result.get('retry_at'), attempt['attempt_id']))
        tx.connection.execute("UPDATE coaching_jobs SET state=CASE WHEN state='cancelled' THEN state ELSE 'awaiting_validation' END,updated_at=? WHERE job_id=?", (instant, attempt['job_id']))
        if result.get('http_status') == 429:
            until = result.get('retry_at')
            method = 'retry_after'
            if until is None or until <= instant:
                until, method = instant + 60, 'default_60_seconds'
            tx.connection.execute("UPDATE coaching_policy SET cooldown_until=MAX(cooldown_until,?),cooldown_reason=CASE WHEN ? >= cooldown_until THEN 'rate_limited' ELSE cooldown_reason END,cooldown_method=CASE WHEN ? >= cooldown_until THEN ? ELSE cooldown_method END WHERE installation_id=?", (until, until, until, method, self.installation_id))

    def record_response(self, lease, attempt_id, dispatch_token, result, *, now=None):
        instant = _now(now)
        self._result(result)
        with self.database.transaction(lease, now=now) as tx:
            attempt = self._attempt(tx, attempt_id, dispatch_token, lease)
            if attempt['response_hash'] is not None:
                if attempt['response_hash'] != digest(result):
                    raise StorageError('idempotency_conflict')
                return self.get_attempt(tx, attempt['athlete_id'], attempt_id, private=True)
            if attempt['phase'] != 'dispatched' and not (attempt['phase'] == 'unknown' and attempt['error_code'] == 'cancelled_after_dispatch'):
                raise StorageError('not_ready')
            self._received(tx, attempt, result, instant)
            return self.get_attempt(tx, attempt['athlete_id'], attempt_id, private=True)

    def _failed(self, tx, attempt, code, budget_state, instant, retry_at=None):
        tx.connection.execute("UPDATE coaching_attempts SET phase='failed',budget_state=?,transport_outcome=?,error_code=?,retry_at=?,completed_at=? WHERE attempt_id=?", (budget_state, 'not_dispatched' if budget_state == 'released' else 'rejected_response', code, retry_at, instant, attempt['attempt_id']))

    def fail_attempt(self, lease, attempt_id, dispatch_token, *, error_code, proven_not_submitted=False, retryable=False, retry_at=None, transport_result=None, now=None):
        instant = _now(now)
        _code(error_code)
        retry_at = _now(retry_at) if retry_at is not None else instant + 60
        with self.database.transaction(lease, now=now) as tx:
            attempt = self._attempt(tx, attempt_id, dispatch_token, lease)
            if transport_result is not None:
                encoded, usage = self._result(transport_result, phases=('not_dispatched', 'dispatched_unknown'))
                if attempt['transport_result'] is not None and attempt['transport_result'] != encoded:
                    raise StorageError('idempotency_conflict')
                tx.connection.execute('UPDATE coaching_attempts SET transport_result=?,provider_request_id=?,usage=? WHERE attempt_id=?', (encoded, transport_result.get('provider_request_id'), usage, attempt_id))
            if attempt['phase'] == 'failed':
                return self.get_attempt(tx, attempt['athlete_id'], attempt_id, private=True)
            safe_after_marker = error_code in {'provider_preflight_rejected', 'dispatch_guard_rejected', 'provider_deadline_expired'}
            if proven_not_submitted and (attempt['phase'] == 'reserved' or attempt['phase'] == 'dispatched' and safe_after_marker):
                self._failed(tx, attempt, error_code, 'released', instant, retry_at if retryable else None)
                state = 'retry_wait' if retryable else 'failed'
            elif attempt['phase'] in {'reserved', 'dispatched', 'unknown'}:
                tx.connection.execute("UPDATE coaching_attempts SET phase='unknown',budget_state='uncertain',transport_outcome='dispatched_unknown',error_code='provider_result_unknown',completed_at=? WHERE attempt_id=?", (instant, attempt_id))
                state = 'provider_result_unknown'
            elif attempt['phase'] == 'response_received':
                self._failed(tx, attempt, error_code, 'spent', instant, retry_at if retryable else None)
                state = 'retry_wait' if retryable else 'failed'
            else:
                raise StorageError('not_ready')
            tx.connection.execute("UPDATE coaching_jobs SET state=CASE WHEN state='cancelled' THEN state ELSE ? END,ready_at=?,updated_at=? WHERE job_id=?", (state, retry_at if state == 'retry_wait' else 0, instant, attempt['job_id']))
            return self.get_attempt(tx, attempt['athlete_id'], attempt_id, private=True)

    def recover(self, lease, *, now=None):
        """Recover only attempts belonging to a superseded writer, never live work."""
        instant = _now(now)
        with self.database.transaction(lease, now=now) as tx:
            rows = list(tx.connection.execute("SELECT * FROM coaching_attempts WHERE installation_id=? AND phase IN ('reserved','dispatched') AND (writer_owner!=? OR writer_fence!=?)", (self.installation_id, lease.owner, lease.token)))
            for row in rows:
                attempt = dict(row)
                job = self._job(tx, row['job_id'])
                if row['phase'] == 'reserved':
                    self._failed(tx, attempt, 'recovered_before_dispatch', 'released', instant)
                    state = 'queued' if job['deadline'] > instant else 'expired'
                else:
                    tx.connection.execute("UPDATE coaching_attempts SET phase='unknown',budget_state='uncertain',transport_outcome='dispatched_unknown',error_code='provider_result_unknown',completed_at=? WHERE attempt_id=?", (instant, row['attempt_id']))
                    state = 'provider_result_unknown'
                tx.connection.execute('UPDATE coaching_jobs SET state=?,updated_at=? WHERE job_id=?', (state, instant, row['job_id']))
                self._decision(tx, 'recover_attempt', lease.owner, 'Superseded workspace writer fenced before recovery', {'previous_phase': row['phase'], 'new_state': state}, athlete_id=row['athlete_id'], job_id=row['job_id'], attempt_id=row['attempt_id'], now=instant)
            return [row['attempt_id'] for row in rows]

    def save_prepared(self, lease, attempt_id, dispatch_token, prepared, *, now=None):
        from .coaching_records import save_prepared
        return save_prepared(self, lease, attempt_id, dispatch_token, prepared, now)

    def mark_preflight_failure(self, lease, job_id, error_code, *, now=None):
        _code(error_code)
        instant = _now(now)
        with self.database.transaction(lease, now=now) as tx:
            job = self._job(tx, job_id)
            if job['state'] not in {'queued', 'retry_wait'}:
                raise StorageError('not_ready')
            tx.connection.execute("UPDATE coaching_jobs SET state='blocked_input',error_code=?,updated_at=? WHERE job_id=?", (error_code, instant, job_id))
            return self.get_job(tx, job['athlete_id'], job_id)

    def finish_validation(self, tx, attempt_id, **values):
        from .coaching_records import finish_validation
        return finish_validation(self, tx, attempt_id, **values)

    def finish_application(self, tx, attempt_id, **values):
        from .coaching_records import finish_application
        return finish_application(self, tx, attempt_id, **values)

    def latest_review(self, tx, athlete_id):
        row = tx.connection.execute("SELECT r.* FROM coaching_reviews r WHERE r.installation_id=? AND r.athlete_id=? AND EXISTS(SELECT 1 FROM coaching_validations v WHERE v.review_id=r.review_id AND v.outcome='valid') ORDER BY r.rowid DESC LIMIT 1", (self.installation_id, athlete_id)).fetchone()
        return dict(row, payload=json.loads(row['payload'])) if row else None

    def grant_extra(self, lease, *, utc_day, amount, actor, reason, request_id, now=None):
        utc_day = _day(utc_day)
        if type(amount) is not int or not 1 <= amount <= 100:
            raise StorageError('invalid_input')
        _text(actor)
        _text(reason, 1000)
        _text(request_id)
        with self.database.transaction(lease, now=now) as tx:
            def apply():
                tx.connection.execute('INSERT INTO coaching_extra_allowances VALUES(?,?,?) ON CONFLICT(installation_id,utc_day) DO UPDATE SET amount=amount+excluded.amount', (self.installation_id, utc_day, amount))
                decision_id = self._decision(tx, 'grant_extra', actor, reason, {'utc_day': utc_day, 'amount': amount}, now=now)
                return {'decision_id': decision_id, 'budget': self.budget_status(tx, utc_day=utc_day)}
            return tx.command('coaching_extra:' + digest([self.installation_id, actor]), request_id, {'utc_day': utc_day, 'amount': amount, 'reason': reason}, apply)

    def permit_retry(self, lease, athlete_id, job_id, *, actor, reason, request_id, allow_unknown=False, retry_at=None, now=None):
        instant = _now(now)
        _text(actor)
        _text(reason, 1000)
        _text(request_id)
        with self.database.transaction(lease, now=now) as tx:
            def apply():
                job = self.get_job(tx, athlete_id, job_id)
                if job['deadline'] <= instant or job['state'] not in {'provider_result_unknown', 'failed', 'retry_wait', 'blocked_input'}:
                    raise StorageError('not_ready')
                if job['state'] == 'provider_result_unknown' and allow_unknown is not True:
                    raise StorageError('not_ready', {'reason': 'explicit_unknown_retry_decision_required'})
                ready = max(instant, job['ready_at'], _now(retry_at) if retry_at is not None else instant)
                decision_id = self._decision(tx, 'retry_unknown' if job['state'] == 'provider_result_unknown' else 'permit_retry', actor, reason, {'allow_unknown': allow_unknown, 'retry_at': ready}, athlete_id=athlete_id, job_id=job_id, attempt_id=job['last_attempt_id'], now=instant)
                tx.connection.execute("UPDATE coaching_jobs SET state='retry_wait',ready_at=?,error_code=NULL,updated_at=? WHERE job_id=?", (ready, instant, job_id))
                return {'decision_id': decision_id, 'job': self.get_job(tx, athlete_id, job_id)}
            return tx.command('coaching_retry:' + digest([self.installation_id, athlete_id, actor]), request_id, {'job_id': job_id, 'reason': reason, 'allow_unknown': allow_unknown, 'retry_at': retry_at}, apply)

    def reconcile(self, lease, athlete_id, attempt_id, *, decision, actor, reason, request_id, result=None, verification=None, now=None):
        instant = _now(now)
        _text(actor)
        _text(reason, 1000)
        _text(request_id)
        if decision not in {'not_submitted', 'response_received', 'still_unknown'}:
            raise StorageError('invalid_input')
        if verification is not None and not isinstance(verification, ReconciliationProof):
            raise StorageError('invalid_input')
        if decision != 'still_unknown' and not isinstance(verification, ReconciliationProof):
            raise StorageError('unavailable', {'reason': 'verified_provider_reconciliation_required'})
        with self.database.transaction(lease, now=now) as tx:
            def apply():
                attempt = self._attempt(tx, attempt_id)
                if attempt['athlete_id'] != athlete_id:
                    raise StorageError('not_found')
                if attempt['phase'] != 'unknown':
                    raise StorageError('not_ready')
                proof = None
                if verification is not None:
                    snapshot = self.get_snapshot(tx, athlete_id, self._job(tx, attempt['job_id'])['snapshot_id'])
                    if verification.capability not in {'provider_request_status_v1', 'provider_idempotency_result_v1'} or verification.provider != snapshot['provider_identity']['provider'] or verification.request_key != attempt['request_key'] or not attempt['reserved_at'] <= _now(verification.verified_at) <= instant:
                        raise StorageError('unavailable', {'reason': 'reconciliation_proof_mismatch'})
                    _text(verification.evidence_hash, 256)
                    proof = asdict(verification)
                decision_id = self._decision(tx, 'reconcile_' + decision, actor, reason, {'result_hash': digest(result) if result is not None else None, 'verification': proof}, athlete_id=athlete_id, job_id=attempt['job_id'], attempt_id=attempt_id, now=instant)
                if decision == 'not_submitted':
                    self._failed(tx, attempt, 'reconciled_not_submitted', 'released', instant)
                    tx.connection.execute("UPDATE coaching_jobs SET state='retry_wait',ready_at=?,updated_at=? WHERE job_id=?", (instant, instant, attempt['job_id']))
                elif decision == 'response_received':
                    self._received(tx, attempt, result, instant)
                return {'decision_id': decision_id, 'attempt': self.get_attempt(tx, athlete_id, attempt_id)}
            return tx.command('coaching_reconcile:' + digest([self.installation_id, athlete_id, actor]), request_id, {'attempt_id': attempt_id, 'decision': decision, 'reason': reason, 'result': result, 'verification': asdict(verification) if verification is not None else None}, apply)

    def cancel(self, lease, athlete_id, job_id, *, actor, reason, request_id, now=None):
        instant = _now(now)
        _text(actor)
        _text(reason, 1000)
        _text(request_id)
        with self.database.transaction(lease, now=now) as tx:
            def apply():
                job = self.get_job(tx, athlete_id, job_id)
                if job['last_attempt_id']:
                    attempt = self._attempt(tx, job['last_attempt_id'])
                    if attempt['phase'] == 'reserved':
                        self._failed(tx, attempt, 'cancelled_before_dispatch', 'released', instant)
                    elif attempt['phase'] == 'dispatched':
                        tx.connection.execute("UPDATE coaching_attempts SET phase='unknown',budget_state='uncertain',error_code='cancelled_after_dispatch',completed_at=? WHERE attempt_id=?", (instant, attempt['attempt_id']))
                tx.connection.execute("UPDATE coaching_jobs SET state='cancelled',updated_at=? WHERE job_id=?", (instant, job_id))
                decision_id = self._decision(tx, 'cancel_job', actor, reason, {}, athlete_id=athlete_id, job_id=job_id, now=instant)
                return {'decision_id': decision_id, 'job': self.get_job(tx, athlete_id, job_id)}
            return tx.command('coaching_cancel:' + digest([self.installation_id, athlete_id, actor]), request_id, {'job_id': job_id, 'reason': reason}, apply)
