"""Local revision-labelled M2 canonical exports; no network/provider side effects.

Canonical DB records remain authoritative. Each immutable bundle has familiar
readable filenames; its format is not the 1.7 parser contract. Consumers resolve
the pointer, rather than reading a pair of independently replaced mutable files.
Raw legacy imports are preserved separately by migration.export_preservation.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from .storage import StorageError, canonical, digest


def enqueue_canonical_export(tx, athlete_id):
    profiles = tx.list('profile', athlete_id, limit=2)
    availability = tx.list('availability', athlete_id, limit=2)
    if tx.count('plan', athlete_id) > 1000:
        raise StorageError('invalid_input', {'reason': 'projection_plan_limit'})
    plans = [row for row in tx.list('plan', athlete_id, limit=1000) if row['payload'].get('active', True)]
    if len(profiles) > 1 or len(plans) > 1:
        raise StorageError('invalid_input', {'reason': 'ambiguous_current_projection'})
    plan = plans[0] if plans else None
    sessions = []
    if plan:
        rows = tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT 10001", (athlete_id, plan['id']))
        sessions = [tx.get('session', row['id']) for row in rows]
        if len(sessions) > 10000:
            raise StorageError('invalid_input', {'reason': 'projection_session_limit'})
    watermark = tx.collection_vector(athlete_id, {'profile', 'availability', 'plan', 'session'})
    snapshot = {'format': 1, 'athlete_id': athlete_id, 'profile': profiles[0] if profiles else None, 'availability': availability[0] if availability else None, 'plan': plan, 'sessions': sessions, 'watermark': watermark}
    return tx.enqueue_projection('canonical_export:' + athlete_id, watermark, snapshot)


def _files(snapshot):
    # Omitted/null canonical measurements remain omitted/null. Never fill a target.
    profile = snapshot['profile']
    lines = ['# Athlete profile â€” M2 canonical subset', '', '> Format: multisport-coach.canonical-profile-markdown v1. Edit through the application.', '', '**Source revisions:** ' + canonical(snapshot['watermark']), '', 'Supported subset: timezone, selected coaching mode and sport zone configurations. Other profile facts remain in the separate original 1.7 preservation archive. This partial export does not activate coaching or assert a complete athlete profile. Migration blockers are recorded in the separate reconciliation report; this renderer does not clear them.', '']
    if profile is None:
        lines.append('Profile not configured.')
    else:
        data = profile['payload']
        lines += ['**Timezone:** ' + str(data['timezone']), '**Coaching Mode:** ' + str(data.get('mode', 'unknown')), '', '## Sport zones', '', '```json', json.dumps(data.get('sport_zones'), indent=2, ensure_ascii=False), '```']
    if profile and profile['payload'].get('schema_version') == 2:
        lines[0] = '# Athlete profile — M4 typed canonical facts'
        lines[6] = 'Supported typed profile schema 2 with optional unknowns, provenance and reconciliation preserved. This is not 1.7 parser input and does not clear migration blockers or activate production coaching.'
        lines += ['', '## Typed canonical profile (lossless JSON)', '', '```json', json.dumps(profile['payload'], indent=2, ensure_ascii=False, allow_nan=False), '```']
    if snapshot.get('availability'):
        lines += ['', '## Typed canonical availability (lossless JSON)', '', '```json', json.dumps(snapshot['availability']['payload'], indent=2, ensure_ascii=False, allow_nan=False), '```']
    plan = snapshot['plan']
    payload = dict(plan['payload']) if plan else {}
    payload.update({'format': 'multisport-coach.canonical-plan', 'format_version': 1, 'revision': plan['revision'] if plan else None, 'sessions': [dict(row['payload'], id=row['id']) for row in snapshot['sessions']], '_canonical': {'format': 1, 'plan_id': plan['id'] if plan else None, 'source_revisions': snapshot['watermark'], 'snapshot_hash': digest(snapshot), 'status': 'current' if plan else 'not_configured', 'scope': 'M2 supported canonical subset; not 1.7 parser input or coaching activation'}})
    plan_lines = ['# Training plan â€” M2 canonical export', '', '> Format: multisport-coach.canonical-plan-markdown v1. This supported subset is not 1.7 parser input and does not activate coaching.', '', '**Source revisions:** ' + canonical(snapshot['watermark']), '', 'Title: ' + str(payload.get('title', 'Not configured')), '']
    for session in payload['sessions']:
        plan_lines += ['## ' + session['date'] + ' â€” ' + session['sport'] + ' (' + session['id'] + ')', '', session['instructions'], '', 'Duration minutes: ' + ('unknown' if session.get('duration_minutes') is None else str(session['duration_minutes'])), 'Distance metres: ' + ('unknown' if session.get('distance_m') is None else str(session['distance_m'])), '']
    if not payload['sessions']:
        plan_lines.append('No canonical sessions configured.')
    return {'athlete.md': ('\n'.join(lines) + '\n').encode('utf-8'), 'training_plan.json': (json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8'), 'training_plan.md': ('\n'.join(plan_lines) + '\n').encode('utf-8')}


def read_plan_export(path):
    """Read the explicit M2 format; legacy/newer schemas require another reader."""
    try:
        payload = json.loads(Path(path).read_text(encoding='utf-8'))
        if payload.get('format') != 'multisport-coach.canonical-plan' or payload.get('format_version') != 1 or not isinstance(payload.get('sessions'), list) or not isinstance(payload.get('_canonical', {}).get('source_revisions'), dict):
            raise ValueError('unsupported canonical export')
        canonical(payload)
        return payload
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise StorageError('unsupported_version') from error


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _verify_current(root):
    pointer = root / 'current.json'
    if not pointer.exists():
        return None
    if pointer.is_symlink():
        raise StorageError('projection_conflict')
    try:
        manifest = json.loads(pointer.read_text(encoding='utf-8'))
        if set(manifest) != {'format', 'bundle', 'outbox_id', 'source_revisions', 'files'} or manifest['format'] != 1 or type(manifest['outbox_id']) is not int or set(manifest['files']) != {'athlete.md', 'training_plan.json', 'training_plan.md'}:
            raise ValueError('invalid manifest')
        bundle = manifest['bundle']
        if not isinstance(bundle, str) or len(bundle) != 64 or any(ch not in '0123456789abcdef' for ch in bundle):
            raise ValueError('invalid bundle')
        directory = root / bundle
        if directory.is_symlink():
            raise ValueError('symlink bundle')
        for name, expected in manifest['files'].items():
            if name not in {'athlete.md', 'training_plan.json', 'training_plan.md'}:
                raise ValueError('invalid filename')
            path = directory / name
            if path.is_symlink() or _hash(path.read_bytes()) != expected:
                raise ValueError('changed projection')
        return manifest
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise StorageError('projection_conflict') from error


def publish_next(database, lease, output, *, _fault=None):
    """Publish one pending/failed bundle; crash after pointer is safely replayable.

    Output is a trusted operator-selected private directory. A caller supplies a
    live owner lease; all DB state transitions retain transaction fencing. Files
    may exist after a crash, but success is recorded only after hash verification.
    """
    root = Path(output).resolve()
    if Path(output).is_symlink():
        raise StorageError('invalid_input')
    root.mkdir(parents=True, exist_ok=True)
    with database.read() as tx:
        row = tx.connection.execute("SELECT * FROM outbox WHERE projection_key LIKE 'canonical_export:%' AND state IN ('pending','failed') ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        row = dict(row)
    try:
        snapshot = json.loads(row['payload'])
        if snapshot.get('format') != 1 or digest(snapshot) != row['content_hash'] or canonical(snapshot['watermark']) != row['watermark']:
            raise StorageError('invalid_input')
        # One trusted root can host multiple athletes without pointer collisions.
        root = root / digest(snapshot['athlete_id'])
        if root.is_symlink():
            raise StorageError('invalid_input')
        root.mkdir(exist_ok=True)
        files = _files(snapshot)
        bundle = digest(snapshot)
        manifest = {'format': 1, 'bundle': bundle, 'outbox_id': row['id'], 'source_revisions': snapshot['watermark'], 'files': {name: _hash(data) for name, data in files.items()}}
        prior = _verify_current(root)
        # Older recovered work cannot overwrite a newer published watermark.
        if prior and prior['outbox_id'] > row['id']:
            raise StorageError('stale_revision')
        directory = root / bundle
        if not directory.exists():
            temporary = Path(tempfile.mkdtemp(prefix='.projection-', dir=root))
            try:
                for name, data in files.items():
                    with open(temporary / name, 'wb') as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                os.replace(temporary, directory)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
        elif directory.is_symlink() or any((directory / name).is_symlink() or (directory / name).read_bytes() != data for name, data in files.items()):
            raise StorageError('projection_conflict')
        if _fault:
            _fault('after_bundle')
        # Fence before publication; one live owner publishes to this trusted root.
        with database.transaction(lease) as tx:
            latest = _verify_current(root)
            if latest and latest['outbox_id'] > row['id']:
                raise StorageError('stale_revision')
            pointer = root / 'current.json'
            handle, pending = tempfile.mkstemp(prefix='.current-', suffix='.json', dir=root)
            try:
                with os.fdopen(handle, 'w', encoding='utf-8') as stream:
                    stream.write(canonical(manifest) + '\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(pending, pointer)
            finally:
                if Path(pending).exists():
                    Path(pending).unlink()
            if _fault:
                _fault('after_pointer')
            _verify_current(root)
            tx.connection.execute("UPDATE outbox SET state='published',artifact_hash=?,error_code=NULL WHERE id=?", (digest(manifest), row['id']))
        return manifest
    except Exception as error:
        code = error.code if isinstance(error, StorageError) else 'projection_failed'
        # Safe code only; paths/raw errors never enter durable public status.
        with database.transaction(lease) as tx:
            tx.connection.execute("UPDATE outbox SET state='failed',error_code=? WHERE id=? AND state!='published'", (code, row['id']))
        raise
