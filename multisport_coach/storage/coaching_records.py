"""Private prepared input and immutable review records for CoachingRepository."""
import hashlib
import json
import uuid
from .database import StorageError, canonical, digest


def save_prepared(repo, lease, attempt_id, token, prepared, now):
    from .coaching_repository import _now, _text
    instant = _now(now)
    required = {'codec_version', 'config_hash', 'provider', 'model', 'body_json', 'body_hash', 'estimated_input_tokens', 'estimator_method', 'estimator_version', 'estimator_uncertainty', 'output_token_limit', 'deadline'}
    if not isinstance(prepared, dict) or set(prepared) != required or len(canonical(prepared).encode()) > 768 * 1024:
        raise StorageError('invalid_input')
    body = prepared['body_json']
    if not isinstance(body, str) or len(body.encode()) > 512 * 1024 or hashlib.sha256(body.encode()).hexdigest() != prepared['body_hash']:
        raise StorageError('invalid_input')
    try:
        canonical(json.loads(body))
    except (ValueError, TypeError):
        raise StorageError('invalid_input') from None
    for field in required - {'body_json', 'estimated_input_tokens', 'output_token_limit', 'deadline'}:
        _text(prepared[field], 1000)
    for field in ('estimated_input_tokens', 'output_token_limit'):
        if type(prepared[field]) is not int or prepared[field] < 0:
            raise StorageError('invalid_input')
    with repo.database.transaction(lease, now=now) as tx:
        attempt = repo._attempt(tx, attempt_id, token, lease)
        if attempt['phase'] != 'reserved':
            raise StorageError('not_ready')
        encoded = canonical(prepared)
        if attempt['prepared'] and attempt['prepared'] != encoded:
            raise StorageError('idempotency_conflict')
        job = repo._job(tx, attempt['job_id'])
        snapshot = repo.get_snapshot(tx, job['athlete_id'], job['snapshot_id'])
        identity = snapshot['provider_identity']
        if any(prepared[field] != identity[field] for field in ('provider', 'model', 'config_hash')) or _now(prepared['deadline']) > job['deadline'] or prepared['deadline'] <= instant:
            raise StorageError('invalid_input')
        if prepared['estimated_input_tokens'] > snapshot['budget']['max_input_tokens'] or not 1 <= prepared['output_token_limit'] <= snapshot['budget']['max_output_tokens']:
            raise StorageError('invalid_input', {'reason': 'prepared_request_exceeds_captured_policy'})
        tx.connection.execute('UPDATE coaching_attempts SET prepared=? WHERE attempt_id=?', (encoded, attempt_id))
        return prepared


def finish_validation(repo, tx, attempt_id, *, validator_version, outcome, review=None, proposal_id=None, error_code=None, athlete_id=None, now=None):
    from .coaching_repository import _now, _text, _code
    from ..coaching_contracts import ModePolicy, normalize_review
    instant = _now(now)
    _text(validator_version, 128)
    _code(error_code)
    if outcome not in {'valid', 'invalid', 'stale'}:
        raise StorageError('invalid_input')
    attempt = repo._attempt(tx, attempt_id)
    if athlete_id is not None and attempt['athlete_id'] != athlete_id:
        raise StorageError('not_found')
    if attempt['phase'] not in {'response_received', 'validated', 'applied'}:
        raise StorageError('not_ready')
    job = repo._job(tx, attempt['job_id'])
    snapshot = repo.get_snapshot(tx, job['athlete_id'], job['snapshot_id'])
    if review is not None:
        policy = ModePolicy(**{key: snapshot['budget'][key] for key in ModePolicy.__dataclass_fields__})
        review = normalize_review(review, policy=policy, snapshot=snapshot, trusted=True)
    if outcome == 'valid':
        if review is None:
            raise StorageError('invalid_input')
        response = json.loads(attempt['response']) if attempt['response'] else {}
        if response.get('body_complete') is not True or response.get('error_code') is not None:
            raise StorageError('not_ready', {'reason': 'incomplete_or_rejected_provider_response'})
        repo._dependencies(tx, snapshot)
        if job['state'] == 'cancelled':
            raise StorageError('not_ready', {'reason': 'cancelled'})
        if proposal_id is not None:
            proposal = tx.get('proposal', proposal_id)
            if not proposal or proposal['athlete_id'] != job['athlete_id']:
                raise StorageError('not_found')
    elif proposal_id is not None:
        raise StorageError('invalid_input')
    terminal = attempt['application_status'] in {'applied', 'rejected', 'stale'}
    if terminal and proposal_id not in (None, attempt['proposal_id']):
        raise StorageError('not_ready', {'reason': 'terminal_application'})
    review_id = None
    if review is not None:
        review_id = 'review-' + digest([attempt_id, review])
        tx.connection.execute('INSERT OR IGNORE INTO coaching_reviews VALUES(?,?,?,?,?,?,?)', (review_id, repo.installation_id, job['athlete_id'], attempt_id, job['snapshot_id'], canonical(review), instant))
    validation_id = 'validation-' + uuid.uuid4().hex
    tx.connection.execute('INSERT OR IGNORE INTO coaching_validations VALUES(?,?,?,?,?,?,?,?,?,?)', (validation_id, repo.installation_id, job['athlete_id'], attempt_id, validator_version, outcome, review_id, proposal_id, error_code, instant))
    if not terminal:
        tx.connection.execute("UPDATE coaching_attempts SET phase='validated',validation_status=?,proposal_id=?,completed_at=? WHERE attempt_id=?", (outcome, proposal_id, instant, attempt_id))
        state = ('awaiting_review' if proposal_id else 'succeeded') if outcome == 'valid' else 'invalid_response' if outcome == 'invalid' else 'stale_context'
        tx.connection.execute('UPDATE coaching_jobs SET state=?,successful_review_id=CASE WHEN ? IS NOT NULL AND ?=\'valid\' THEN ? ELSE successful_review_id END,error_code=?,updated_at=? WHERE job_id=?', (state, review_id, outcome, review_id, error_code, instant, job['job_id']))
    if review_id is not None:
        tx.enqueue_projection('coaching_review:' + job['athlete_id'], {'validation_id': validation_id}, {'review_id': review_id, 'outcome': outcome, 'proposal_id': proposal_id})
    return {'validation_id': validation_id, 'review_id': review_id, 'outcome': outcome, 'proposal_id': proposal_id}


def finish_application(repo, tx, attempt_id, *, proposal_id, outcome, applied_revisions=None, athlete_id=None, now=None):
    from .coaching_repository import _now
    instant = _now(now)
    attempt = repo._attempt(tx, attempt_id)
    if athlete_id is not None and attempt['athlete_id'] != athlete_id:
        raise StorageError('not_found')
    if outcome not in {'applied', 'rejected', 'stale'} or attempt['validation_status'] != 'valid' or attempt['proposal_id'] != proposal_id:
        raise StorageError('not_ready')
    revisions = {} if applied_revisions is None else applied_revisions
    if not isinstance(revisions, dict) or len(canonical(revisions).encode()) > 131072:
        raise StorageError('invalid_input')
    if attempt['application_status'] in {'applied', 'rejected', 'stale'} and outcome != attempt['application_status']:
        raise StorageError('not_ready')
    proposal = tx.get('proposal', proposal_id)
    if not proposal or proposal['athlete_id'] != attempt['athlete_id']:
        raise StorageError('not_found')
    if outcome in {'applied', 'rejected'} and proposal['payload'].get('state') != outcome:
        raise StorageError('not_ready', {'reason': 'proposal_transition_not_committed'})
    previous = tx.connection.execute('SELECT * FROM coaching_applications WHERE attempt_id=? AND proposal_id=? ORDER BY rowid DESC LIMIT 1', (attempt_id, proposal_id)).fetchone()
    if previous:
        if previous['outcome'] != outcome or previous['revisions'] != canonical(revisions):
            raise StorageError('idempotency_conflict')
        return {'application_id': previous['application_id'], 'outcome': outcome, 'proposal_id': proposal_id, 'revisions': json.loads(previous['revisions'])}
    application_id = 'application-' + digest([attempt_id, proposal_id, outcome, revisions])
    tx.connection.execute('INSERT OR IGNORE INTO coaching_applications VALUES(?,?,?,?,?,?,?,?)', (application_id, repo.installation_id, attempt['athlete_id'], attempt_id, proposal_id, outcome, canonical(revisions), instant))
    tx.connection.execute('UPDATE coaching_attempts SET application_status=?,phase=CASE WHEN ?=\'applied\' THEN \'applied\' ELSE phase END WHERE attempt_id=?', (outcome, outcome, attempt_id))
    tx.connection.execute('UPDATE coaching_jobs SET state=?,updated_at=? WHERE job_id=?', (outcome, instant, attempt['job_id']))
    return {'application_id': application_id, 'outcome': outcome, 'proposal_id': proposal_id, 'revisions': revisions}
