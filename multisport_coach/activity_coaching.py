"""Saved per-recording commentary from the shared daily review, never model I/O."""
from .storage import digest


def activity_evidence(tx, activity):
    detail = tx.get('detail', activity['id'])
    return {'activity_id': activity['id'], 'activity_revision': activity['revision'],
            'detail_revision': detail['revision'] if detail else 0}


def activity_review_summary(tx, principal, activity_id):
    activity = tx.get('activity', activity_id)
    if activity is None or activity['athlete_id'] != principal.athlete_id:
        return {'status': 'not_reviewed', 'comment': None, 'action_required': False}
    evidence = activity_evidence(tx, activity)
    saved = tx.get('activity_coaching_review', activity_id)
    result = dict(saved['payload']) if saved and saved['athlete_id'] == principal.athlete_id else {}
    stale = bool(result) and any(result.get(key) != value for key, value in evidence.items())
    result.update(status='stale' if stale else 'reviewed' if result else 'not_reviewed',
                  stale=stale, action_required=False)
    result.setdefault('comment', None)
    # Read the newest job that actually captured this recording, rather than
    # attaching an unrelated failure to every activity in the history.
    row = tx.connection.execute("SELECT j.job_id,j.state,j.error_code,s.payload FROM coaching_jobs j JOIN coaching_snapshots s USING(snapshot_id) WHERE j.athlete_id=? AND j.installation_id=? AND EXISTS(SELECT 1 FROM json_each(s.payload,'$.mandatory.new_activity_batch') b WHERE json_extract(b.value,'$.activity_id')=?) ORDER BY j.rowid DESC LIMIT 1",
        (principal.athlete_id, principal.installation_id, activity_id)).fetchone()
    if row and row['state'] not in {'succeeded', 'awaiting_review', 'applied', 'rejected'}:
        state = 'budget_exhausted' if row['error_code'] == 'budget_exhausted' and row['state'] in {'queued', 'retry_wait'} else row['state']
        result.update(status=state, job_id=row['job_id'], code=row['error_code'])
        result['action_required'] = state not in {'queued', 'running', 'retry_wait'}
        result['recovery'] = ('Provider submission outcome is unknown. Inspect the saved job and make an explicit retry decision; automatic replay is disabled.'
            if row['state'] == 'provider_result_unknown' else
            'Review the saved job and budget. A new explicit review can be requested after resolving the reported issue; previous commentary is retained.')
    return result


def save_activity_reviews(tx, principal, snapshot, review, review_id, reviewed_at):
    captured = {item['activity_id']: item for item in snapshot['mandatory'].get('new_activity_batch', [])}
    for item in review.get('activity_reviews', []):
        evidence = captured[item['activity_id']]['evidence']
        old = tx.get('activity_coaching_review', item['activity_id'])
        value = dict(evidence, comment=item['comment'], uncertainties=item['uncertainties'],
                     review_id=review_id, reviewed_at=reviewed_at, snapshot_id=snapshot['snapshot_id'],
                     evidence_fingerprint=digest(evidence), source=captured[item['activity_id']]['recording']['payload'].get('source'))
        if old and old['payload'].get('review_id') == review_id:
            continue
        tx.put('activity_coaching_review', item['activity_id'], principal.athlete_id, value, old['revision'] if old else 0)
