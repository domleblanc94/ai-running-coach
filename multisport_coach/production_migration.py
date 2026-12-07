"""Streaming private preservation for explicit offline legacy migration rehearsals.

Originals are read only. Unsupported semantics remain archived and require an
explicit human disposition; this module never dispatches external work.
"""
from contextlib import closing
from datetime import datetime, timezone, timedelta
import base64
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tempfile
import time

from .migration import MigrationConflict
from .storage import Database, StorageError, canonical, digest

FORMAT = 'multisport-private-preservation/1'
MAX_DATABASE_BYTES = 16 * 1024 ** 3
MAX_FILE_BYTES = 2 * 1024 ** 3
MAX_TOTAL_BYTES = 32 * 1024 ** 3
MAX_FILES = 100000
MAX_ROWS = 10000000
MAX_TABLES = 1024
MAX_ROW_BYTES = 32 * 1024 ** 2


def _private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == 'posix':
        path.chmod(0o700)


def _safe(root, relative):
    if not isinstance(relative, str) or not relative or '\\' in relative or ':' in relative:
        raise MigrationConflict('Invalid private archive reference')
    parts = PurePosixPath(relative)
    if parts.is_absolute() or any(part in {'..', '.'} for part in parts.parts):
        raise MigrationConflict('Invalid private archive reference')
    path = root.joinpath(*parts.parts)
    if not path.absolute().is_relative_to(root.absolute()):
        raise MigrationConflict('Archive path escapes private root')
    for item in (path, *path.parents):
        if item.is_symlink() or (hasattr(item, 'is_junction') and item.is_junction()):
            raise MigrationConflict('Private archive links are unsupported')
    return path


def _hash(path, maximum=MAX_FILE_BYTES):
    result, count = hashlib.sha256(), 0
    with path.open('rb') as stream:
        while block := stream.read(1024 * 1024):
            count += len(block)
            if count > maximum:
                raise MigrationConflict('Private archive byte limit exceeded')
            result.update(block)
    return {'sha256': result.hexdigest(), 'size_bytes': count}


def _copy(source, destination, maximum=MAX_FILE_BYTES):
    _private_directory(destination.parent)
    before = _hash(source, maximum)
    with source.open('rb') as src, destination.open('xb') as dst:
        count = 0
        while block := src.read(1024 * 1024):
            count += len(block)
            if count > maximum:
                raise MigrationConflict('Private archive byte limit exceeded')
            dst.write(block)
        dst.flush()
        os.fsync(dst.fileno())
    os.chmod(destination, 0o600)
    if _hash(destination, maximum) != before or _hash(source, maximum) != before:
        raise MigrationConflict('Source changed during private preservation')
    return before


def _json_write(path, value):
    _private_directory(path.parent)
    descriptor, temporary = tempfile.mkstemp(prefix='.manifest-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(canonical(value) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        if os.name == 'posix':
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_json(path, maximum=16 * 1024 * 1024):
    with path.open('rb') as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise MigrationConflict('Private manifest limit exceeded')
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise MigrationConflict('Invalid private manifest') from None


def _cell(value):
    if isinstance(value, bytes):
        return {'$sqlite_blob': base64.b64encode(value).decode()}
    if isinstance(value, float) and not math.isfinite(value):
        return {'$sqlite_float': str(value)}
    return value


def streaming_inventory(database, *, deadline=None):
    """Constant-table-memory row hash; original SQLite preserves exact SQL types."""
    result, total = {}, 0
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as connection:
        if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise MigrationConflict('Preserved database integrity failed')
        schema = connection.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
        names = [row[1] for row in schema if row[0] == 'table']
        if len(names) > MAX_TABLES:
            raise MigrationConflict('Private archive table limit exceeded')
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            cursor = connection.execute('SELECT * FROM ' + quoted)
            columns = [item[0] for item in cursor.description]
            sha, count = hashlib.sha256(), 0
            for row in cursor:
                encoded = canonical([_cell(item) for item in row]).encode('utf-8')
                if len(encoded) > MAX_ROW_BYTES:
                    raise MigrationConflict('Private archive row limit exceeded')
                sha.update(encoded + b'\n')
                count += 1
                total += 1
                if total > MAX_ROWS or (deadline is not None and time.monotonic() > deadline):
                    raise MigrationConflict('Private archive work limit exceeded')
            result[name] = {'columns': columns, 'count': count, 'rows_sha256': sha.hexdigest()}
        return {'tables': result, 'schema_sha256': digest([list(row) for row in schema]), 'rows': total}


def create_preservation(source_database, destination, *, required_files=(), source_quiesced=False, timeout_seconds=1800):
    """Capture exact originals plus a consistent SQLite snapshot from private copies.

    Caller explicitly confirms old writers/schedulers stopped. DB/WAL/SHM are
    copied byte-for-byte before SQLite opens a disposable clone; originals are
    never opened writable, checkpointed, upgraded or deleted.
    """
    if source_quiesced is not True or type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= 1800:
        raise MigrationConflict('Explicit quiesced-source confirmation required')
    source = Path(source_database).absolute()
    root, target = source.parent, Path(destination).absolute()
    _safe(root, source.name)
    if target.exists() or target.is_relative_to(root):
        raise MigrationConflict('Preservation requires an isolated new destination')
    selected = sorted(set(required_files))
    if len(selected) > MAX_FILES:
        raise MigrationConflict('Private archive file count limit exceeded')
    for relative in selected:
        _safe(root, relative)
    _private_directory(target)
    deadline, original_entries, file_entries, total = time.monotonic() + timeout_seconds, {}, {}, 0
    for suffix in ('', '-wal', '-shm'):
        item = _safe(root, source.name + suffix)
        if item.exists():
            entry = _copy(item, _safe(target / 'originals', 'source.sqlite' + suffix), MAX_DATABASE_BYTES)
            original_entries['source.sqlite' + suffix] = entry
            total += entry['size_bytes']
    if 'source.sqlite' not in original_entries:
        raise MigrationConflict('Selected source database is missing')
    for relative in selected:
        entry = _copy(_safe(root, relative), _safe(target / 'files', relative))
        file_entries[relative] = entry
        total += entry['size_bytes']
        if total > MAX_TOTAL_BYTES:
            raise MigrationConflict('Private archive total byte limit exceeded')
    # Opening the disposable clone can recover WAL/checkpoint without changing
    # either source or the archived original DB/WAL/SHM representations.
    with tempfile.TemporaryDirectory(dir=target, prefix='.sqlite-capture-') as temporary:
        work = Path(temporary)
        for name in original_entries:
            _copy(_safe(target / 'originals', name), work / name, MAX_DATABASE_BYTES)
        with closing(sqlite3.connect(work / 'source.sqlite')) as src, closing(sqlite3.connect(target / 'snapshot.sqlite')) as dst:
            def progress(status, remaining, total_pages):
                if time.monotonic() > deadline:
                    raise MigrationConflict('Private snapshot deadline exceeded')
            src.backup(dst, pages=256, progress=progress, sleep=.01)
    os.chmod(target / 'snapshot.sqlite', 0o600)
    # Canonical backups include every referenced private blob automatically.
    with closing(sqlite3.connect((target / 'snapshot.sqlite').as_uri() + '?mode=ro&immutable=1', uri=True)) as snapshot:
        tables = {row[0] for row in snapshot.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'race_artifacts' in tables:
            from .storage.race_artifacts import PrivateArtifactStore
            for athlete_id, sha, size in snapshot.execute('SELECT athlete_id,sha256,size_bytes FROM race_artifacts'):
                relative = 'private-artifacts/' + PrivateArtifactStore.tenant_key(athlete_id) + '/' + sha[:2] + '/' + sha
                if relative not in file_entries:
                    entry = _copy(_safe(root, relative), _safe(target / 'files', relative))
                    if entry != {'sha256': sha, 'size_bytes': size}:
                        raise MigrationConflict('Canonical private artifact manifest mismatch')
                    file_entries[relative] = entry
                    total += entry['size_bytes']
                    if len(file_entries) > MAX_FILES or total > MAX_TOTAL_BYTES:
                        raise MigrationConflict('Private archive total limit exceeded')
    for suffix in ('', '-wal', '-shm'):
        original = _safe(root, source.name + suffix)
        expected = original_entries.get('source.sqlite' + suffix)
        if (original.exists() != (expected is not None)) or expected is not None and _hash(original, MAX_DATABASE_BYTES) != expected:
            raise MigrationConflict('Source changed during private preservation')
    for relative, entry in file_entries.items():
        if _hash(_safe(root, relative)) != entry:
            raise MigrationConflict('Required file changed during preservation')
    manifest = {'format': FORMAT, 'source_quiesced_confirmed': True, 'originals': original_entries, 'files': file_entries,
        'snapshot': _hash(target / 'snapshot.sqlite', MAX_DATABASE_BYTES), 'inventory': streaming_inventory(target / 'snapshot.sqlite', deadline=deadline),
        'external_calls_enabled': False, 'created_at': datetime.now(timezone.utc).isoformat()}
    _json_write(target / 'manifest.json', manifest)
    return {'manifest_hash': digest(manifest), 'tables': len(manifest['inventory']['tables']), 'rows': manifest['inventory']['rows'], 'status': 'preserved_offline'}


def verify_preservation(bundle):
    root = Path(bundle).absolute()
    manifest = _read_json(root / 'manifest.json')
    if manifest.get('format') != FORMAT or manifest.get('external_calls_enabled') is not False or manifest.get('source_quiesced_confirmed') is not True:
        raise MigrationConflict('Unsupported private preservation manifest')
    if _hash(_safe(root, 'snapshot.sqlite'), MAX_DATABASE_BYTES) != manifest['snapshot']:
        raise MigrationConflict('Private snapshot hash mismatch')
    for directory in ('originals', 'files'):
        entries = manifest[directory]
        if not isinstance(entries, dict) or len(entries) > MAX_FILES:
            raise MigrationConflict('Private archive file limit exceeded')
        total = 0
        for relative, expected in entries.items():
            actual = _hash(_safe(root / directory, relative), MAX_DATABASE_BYTES if directory == 'originals' else MAX_FILE_BYTES)
            total += actual['size_bytes']
            if actual != expected or total > MAX_TOTAL_BYTES:
                raise MigrationConflict('Private archive content mismatch')
    if streaming_inventory(root / 'snapshot.sqlite') != manifest['inventory']:
        raise MigrationConflict('Private snapshot semantic inventory mismatch')
    return manifest


def _issue(tx, athlete_id, code, *, family=None, allowed=('archive_only',), mandatory=False):
    identity = 'migration-blocker-' + digest([athlete_id, code, family])[:40]
    if tx.get('migration_blocker', identity) is None:
        tx.put('migration_blocker', identity, athlete_id, {'code': code, 'family': family, 'allowed_dispositions': list(allowed), 'mandatory': mandatory, 'state': 'unresolved'}, 0)


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _legacy_settings(archive, manifest, supplied):
    # Settings come from the selected immutable archive, never from a source
    # that may have changed after preservation. Secrets stay in private files.
    values = {}
    if '.env' in manifest['files']:
        from dotenv import dotenv_values
        path = _safe(archive / 'files', '.env')
        if path.stat().st_size > 65536:
            raise MigrationConflict('Legacy settings exceed supported review size')
        values.update(dotenv_values(path, interpolate=False))
    if supplied:
        values.update(supplied)
    allowed = {'mode', 'COACH_PLANNING_MODE', 'COACH_PROVIDER', 'COACH_MODELS', 'COACH_ACTIVITY_SOURCE', 'GARMIN_PERSONAL_REGION',
        'COACH_MAX_DAILY_REQUESTS', 'COACH_MAX_ATTEMPTS', 'COACH_MAX_OUTPUT_TOKENS', 'COACH_MAX_INPUT_CHARS', 'COACH_HTTP_TIMEOUT_SECONDS',
        'COACH_ADVANCED_MAX_OUTPUT_TOKENS', 'COACH_ADVANCED_MAX_INPUT_CHARS', 'COACH_ADVANCED_HTTP_TIMEOUT_SECONDS',
        'GARMIN_MAX_REQUESTS_PER_RUN', 'GARMIN_BACKFILL_DAYS', 'GARMIN_HTTP_TIMEOUT_SECONDS'}
    return {key: value for key, value in values.items() if key in allowed and isinstance(value, str) and len(value) <= 1024}


def _preserve_budget_guard(tx, legacy, manifest, athlete_id, settings, database):
    # The old ledger does not prove equivalence to canonical reservations.
    # Retain its evidence and fence external work through the next UTC day.
    now = datetime.now(timezone.utc)
    following = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), timezone.utc)
    known, uncertain, inspected, unparseable = 0, 0, False, 0
    if 'coach_api_requests' in manifest['inventory']['tables']:
        columns = {row[1] for row in legacy.execute('PRAGMA table_info(coach_api_requests)')}
        if {'started_at', 'status'} <= columns:
            inspected = True
            for row in legacy.execute('SELECT started_at,status FROM coach_api_requests'):
                try:
                    instant = datetime.fromisoformat(row['started_at'].replace('Z', '+00:00'))
                    if instant.tzinfo is None:
                        raise ValueError()
                    if instant.astimezone(timezone.utc).date() != now.date():
                        continue
                except (ValueError, TypeError, AttributeError):
                    uncertain += 1
                    unparseable += 1
                    continue
                known += 1
                if row['status'] not in {'complete', 'accepted_after_revalidation', 'received'}:
                    uncertain += 1
    record = {'utc_day': now.date().isoformat(), 'known_request_count': known, 'uncertain_request_count': uncertain,
        'legacy_ledger_inspected': inspected, 'budget_mode': 'counted_legacy_requests' if inspected and not unparseable else 'unknown_day_base_exhausted',
        'hold_until_utc': following.isoformat(), 'hold_until_epoch': following.timestamp(),
        'reason': 'Observed legacy requests count against the same UTC-day AI allowance; incomplete ledgers exhaust its base allowance until UTC rollover. An explicit audited extra allowance remains available. Source and elevation work are independent.',
        'historical_requests_replayed': False}
    tx.put('migration_budget', 'legacy-budget-handoff', athlete_id, record, 0)
    from .storage.coaching_repository import CoachingRepository
    def bounded_int(key, fallback, maximum):
        try:
            value = int(settings.get(key, ''))
            return value if 0 <= value <= maximum else fallback
        except (ValueError, TypeError):
            return fallback
    daily = bounded_int('COACH_MAX_DAILY_REQUESTS', 0, 10000)
    attempts = bounded_int('COACH_MAX_ATTEMPTS', 4, 10)
    CoachingRepository(database).configure_policy(tx, daily_limit=daily, run_limit=3, max_attempts=max(1, attempts),
        actor='offline-migration', reason='Preserve explicit prior limit; absent limit remains zero pending human configuration')
    _issue(tx, athlete_id, 'legacy_same_day_budget_uncertainty', family='legacy-budget', allowed=('acknowledge',), mandatory=True)
    return record


def import_preservation(bundle, target_directory, *, athlete_id='local-athlete', installation_id='local', legacy_settings=None, chunk_size=100):
    """Create a separate offline canonical candidate and copy its full private archive.

    Unknown accounts, performed intent and source eligibility are never inferred.
    Raw legacy streams/splits and unsupported histories remain in the private DB.
    """
    if not isinstance(athlete_id, str) or not athlete_id or type(chunk_size) is not int or not 1 <= chunk_size <= 1000:
        raise MigrationConflict('Invalid migration identity or chunk bound')
    root, target = Path(bundle).absolute(), Path(target_directory).absolute()
    manifest = verify_preservation(root)
    if target.exists() or target.is_relative_to(root):
        raise MigrationConflict('Migration target must be a separate new directory')
    _private_directory(target)
    (target / '.migration-pending').write_text('Human review and scheduler handoff required\n', encoding='utf-8')
    archive = target / 'private-preservation'
    _private_directory(archive)
    for relative in ('manifest.json', 'snapshot.sqlite'):
        _copy(_safe(root, relative), _safe(archive, relative), MAX_DATABASE_BYTES)
    for directory in ('originals', 'files'):
        for relative in manifest[directory]:
            _copy(_safe(root / directory, relative), _safe(archive / directory, relative), MAX_DATABASE_BYTES if directory == 'originals' else MAX_FILE_BYTES)
    database = Database(target / 'database.sqlite', installation_id=installation_id)
    database.initialize()
    legacy_settings = _legacy_settings(archive, manifest, legacy_settings)
    counts = {}
    with database.owner('offline-migration:' + digest([athlete_id, digest(manifest)])[:32], ttl=1800) as lease:
        with database.transaction(lease) as tx:
            tx.put('migration_state', 'migration-state', athlete_id, {'status': 'requires_review', 'manifest_hash': digest(manifest), 'archive': 'private-preservation', 'external_calls_enabled': False, 'source_rows': manifest['inventory']['rows']}, 0)
            _issue(tx, athlete_id, 'profile_facts_mode_timezone_review', allowed=('confirm_supported',), mandatory=True)
            _issue(tx, athlete_id, 'source_eligibility_and_identity_unverified', family='activities', mandatory=True)
            _issue(tx, athlete_id, 'old_scheduler_handoff_required', allowed=('confirm_stopped',), mandatory=True)
            for table in manifest['inventory']['tables']:
                if table != 'activities':
                    _issue(tx, athlete_id, 'private_archived_family_requires_disposition', family=table, allowed=('confirm_supported', 'archive_only') if table == 'athlete_checkins' else ('archive_only',))
        with closing(sqlite3.connect((archive / 'snapshot.sqlite').as_uri() + '?mode=ro&immutable=1', uri=True)) as legacy:
            legacy.row_factory = sqlite3.Row
            with database.transaction(lease) as tx:
                tx.put('migration_legacy_configuration', 'legacy-configuration-review', athlete_id, {'settings': legacy_settings, 'credentials': 'Selected .env remains only in the private preservation archive; explicit human import is required', 'source_binding': 'Unverified; reconnect and confirm the source account before source work'}, 0)
                _issue(tx, athlete_id, 'legacy_configuration_and_credentials_review', family='legacy-configuration', allowed=('acknowledge',), mandatory=True)
                _preserve_budget_guard(tx, legacy, manifest, athlete_id, legacy_settings, database)
            if 'activities' in manifest['inventory']['tables']:
                cursor = legacy.execute('SELECT * FROM activities')
                while rows := cursor.fetchmany(chunk_size):
                    with database.transaction(lease) as tx:
                        for row in rows:
                            original = dict(row)
                            if original.get('id') is None:
                                _issue(tx, athlete_id, 'activity_identity_unresolved', family='activities')
                                continue
                            from sports import activity_sport
                            sport = activity_sport(original.get('normalized_type') or original.get('type'))
                            if sport == 'multisport':
                                sport = 'triathlon'
                            payload = {'legacy_id': original['id'], 'source': original.get('source'), 'source_activity_id': original.get('source_activity_id'),
                                'account_scope': 'legacy-unbound', 'sport': sport, 'start_time': original.get('source_start_date_utc') or original.get('start_date'),
                                'distance_m': _number(original.get('distance_m')), 'duration_seconds': _number(original.get('elapsed_time_s')),
                                'timer_duration_seconds': None, 'moving_duration_seconds': _number(original.get('moving_time_s')),
                                'elevation_gain_m': _number(original.get('elevation_gain_m')), 'training_load': _number(original.get('training_load')),
                                'avg_heart_rate_bpm': _number(original.get('avg_heartrate')), 'max_heart_rate_bpm': _number(original.get('max_heartrate')),
                                'avg_power_w': _number(original.get('avg_watts')), 'notes': original.get('notes'), 'description': original.get('description'),
                                'coverage': {'status': 'legacy_preserved_not_renormalized', 'source_eligibility': 'unverified'}}
                            for key in ('metrics_source', 'stream_source'):
                                if original.get(key) is not None:
                                    payload[key] = original[key]
                            identity = 'legacy-activity-' + str(original['id'])
                            tx.put('activity', identity, athlete_id, payload, 0)
                            tx.alias('legacy_activity', str(original['id']), 'activity', identity)
                            counts['activities'] = counts.get('activities', 0) + 1
            from .domain import validate
            for relative in manifest['files']:
                if PurePosixPath(relative).name in {'profile.md', 'athlete.md'}:
                    path = _safe(archive / 'files', relative)
                    if path.stat().st_size > 64000:
                        with database.transaction(lease) as tx:
                            _issue(tx, athlete_id, 'profile_exceeds_supported_projection', family=relative)
                        continue
                    from .profile_contracts import preview_legacy_profile
                    try:
                        preview = preview_legacy_profile(path.read_text(encoding='utf-8-sig'), settings={key: value for key, value in legacy_settings.items() if key in {'mode', 'COACH_PLANNING_MODE'}})
                        profile = preview['profile']
                        if not legacy_settings or not (legacy_settings.get('mode') or legacy_settings.get('COACH_PLANNING_MODE')):
                            profile['mode'] = None
                        profile = validate('profile', profile)
                        with database.transaction(lease) as tx:
                            tx.put('profile', 'legacy-profile', athlete_id, profile, 0)
                            counts['profiles'] = 1
                    except Exception:
                        with database.transaction(lease) as tx:
                            _issue(tx, athlete_id, 'profile_projection_requires_manual_entry', family=relative)
                if PurePosixPath(relative).name in {'plan.json', 'training_plan.json'}:
                    try:
                        plan = _read_json(_safe(archive / 'files', relative), 32 * 1024 * 1024)
                        sessions = plan.get('sessions', [])
                        if not isinstance(sessions, list) or len(sessions) > 100000:
                            raise ValueError()
                        plan_id = str(plan.get('id') or 'legacy-plan')
                        value = validate('plan', {'title': str(plan.get('title') or 'Imported legacy plan'), 'goal_ids': [], 'dependencies': {}, 'active': False})
                        with database.transaction(lease) as tx:
                            tx.put('plan', plan_id, athlete_id, value, 0)
                            tx.put('migration_plan_mapping', 'plan-file-' + digest(relative)[:32], athlete_id, {'plan_id': plan_id, 'file': relative}, 0)
                            _issue(tx, athlete_id, 'plan_goal_availability_and_intent_review', family=relative, allowed=('confirm_supported', 'archive_only'))
                        from sports import session_sport
                        for index in range(0, len(sessions), chunk_size):
                            with database.transaction(lease) as tx:
                                for original in sessions[index:index + chunk_size]:
                                    try:
                                        identity = original['id']
                                        instructions = original.get('instructions') or ' | '.join(str(original[key]) for key in ('workout_type', 'amount', 'target') if original.get(key) is not None)
                                        payload = {'plan_id': plan_id, 'sport': session_sport(original), 'date': original['date'], 'instructions': instructions}
                                        for key in ('duration_minutes', 'distance_m'):
                                            if original.get(key) is not None:
                                                payload[key] = original[key]
                                        payload = validate('session', payload)
                                        tx.put('session', identity, athlete_id, payload, 0)
                                        tx.alias('legacy_session', identity, 'session', identity)
                                        counts['sessions'] = counts.get('sessions', 0) + 1
                                    except Exception:
                                        _issue(tx, athlete_id, 'session_projection_requires_review', family=relative)
                    except Exception:
                        with database.transaction(lease) as tx:
                            _issue(tx, athlete_id, 'plan_projection_requires_manual_entry', family=relative)
            if 'athlete_checkins' in manifest['inventory']['tables']:
                from .storage.training_repository import TrainingRepository
                repository = TrainingRepository(database)
                for row in legacy.execute('SELECT * FROM athlete_checkins'):
                    original = dict(row)
                    try:
                        payload = {'date': str(original['reported_on'])[:10], 'comment': original.get('comment'), 'provenance': {'source': 'legacy_athlete_checkin'}}
                        if original.get('activity_id') is not None:
                            payload['activity_id'] = 'legacy-activity-' + str(original['activity_id'])
                        feedback = json.loads(original.get('feedback_json') or '{}')
                        if isinstance(feedback, dict) and type(feedback.get('rpe')) in (int, float):
                            payload['rpe'] = feedback['rpe']
                        payload = validate('report', payload)
                        with database.transaction(lease) as tx:
                            tx.put('migration_supported_report', 'legacy-checkin-' + str(original['id']), athlete_id, {'report': payload, 'recorded_at': original.get('created_at')}, 0)
                        counts['reports_staged'] = counts.get('reports_staged', 0) + 1
                    except Exception:
                        with database.transaction(lease) as tx:
                            _issue(tx, athlete_id, 'athlete_report_projection_requires_review', family='athlete_checkins')
        with database.transaction(lease) as tx:
            counts = {key: tx.count(kind, athlete_id) for key, kind in (('activities', 'activity'), ('profiles', 'profile'), ('sessions', 'session'), ('reports_staged', 'migration_supported_report'))}
            state = tx.get('migration_state', 'migration-state')
            tx.put('migration_state', 'migration-state', athlete_id, dict(state['payload'], counts=counts), state['revision'])
    return {'status': 'requires_review', 'database': str(database.path), 'manifest_hash': digest(manifest), 'counts': counts, 'external_calls_enabled': False}


def _migration_session_page(tx, athlete_id, plan_id, offset=0):
    if not isinstance(plan_id, str) or not plan_id or len(plan_id) > 256 or type(offset) is not int or not 0 <= offset <= 100000:
        raise StorageError('invalid_input')
    plan = tx.get('plan', plan_id)
    if not plan or plan['athlete_id'] != athlete_id:
        raise StorageError('not_found')
    query = "FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=?"
    count = tx.connection.execute('SELECT COUNT(*) ' + query, (athlete_id, plan_id)).fetchone()[0]
    sessions, size = [], 0
    for row in tx.connection.execute('SELECT e.id,r.payload ' + query + ' ORDER BY e.id LIMIT 20 OFFSET ?', (athlete_id, plan_id, offset)):
        record = {'id': row['id'], 'payload': json.loads(row['payload'])}
        encoded = canonical(record).encode('utf-8')
        if size + len(encoded) > 65536:
            if not sessions:
                raise StorageError('not_ready', {'reason': 'session_review_projection_exceeds_limit'})
            break
        sessions.append(record)
        size += len(encoded)
    following = offset + len(sessions)
    return {'plan_id': plan_id, 'session_count': count, 'sessions': sessions, 'next_offset': following if following < count else None}


def migration_session_preview(database, principal, *, plan_id, offset=0):
    review = migration_review(database, principal)
    with database.read() as tx:
        page = _migration_session_page(tx, principal.athlete_id, plan_id, offset)
    return dict(page, checkpoint=review['checkpoint'])


def _mapped_review_preview(tx, athlete_id):
    preview = {'profiles': [], 'availability': [], 'goals': [], 'events': [], 'plans': [], 'truncated': {},
        'activity_summary': {'count': tx.count('activity', athlete_id), 'source_eligibility': 'Legacy activity summaries are unbound and excluded from active coaching until separate source identity proof'},
        'exclusions': ['Original profile fields without supported mappings remain in the private archive', 'Raw streams, splits, historical model replies and unsupported families are retained privately and excluded from active coaching', 'Plans stay inactive until the human selects a supported plan; source binding and schedules are never inferred']}
    remaining = 192 * 1024
    for plural, kind in (('profiles', 'profile'), ('availability', 'availability'), ('goals', 'goal'), ('events', 'event'), ('plans', 'plan')):
        records = tx.list(kind, athlete_id, limit=11)
        preview['truncated'][plural] = len(records) > 10
        for record in records[:10]:
            payload = json.loads(canonical(record['payload']))
            if kind == 'profile' and isinstance(payload.get('reconciliation'), dict):
                payload['reconciliation'].pop('original_fields', None)
            row = {'id': record['id'], 'payload': payload}
            if kind == 'plan':
                row.update(_migration_session_page(tx, athlete_id, record['id']))
            size = len(canonical(row).encode('utf-8'))
            if size > remaining and kind == 'plan':
                row['sessions'], row['next_offset'] = [], 0 if row['session_count'] else None
                size = len(canonical(row).encode('utf-8'))
            if size > remaining:
                preview['truncated'][plural] = True
                if kind == 'profile':
                    raise StorageError('not_ready', {'reason': 'profile_review_projection_exceeds_limit'})
                break
            preview[plural].append(row)
            remaining -= size
    preview['truncated']['session_preview_limit'] = 20
    return preview


def migration_review(database, principal):
    from .domain import Principal
    if not isinstance(principal, Principal) or principal.role != 'human' or principal.installation_id != database.installation_id:
        raise StorageError('forbidden')
    with database.read() as tx:
        state = tx.get('migration_state', 'migration-state')
        if not state or state['athlete_id'] != principal.athlete_id:
            raise StorageError('not_found')
        blockers = tx.list('migration_blocker', principal.athlete_id, limit=1001)
        if len(blockers) > 1000:
            raise StorageError('not_ready')
        mapped_preview = _mapped_review_preview(tx, principal.athlete_id)
        budget = tx.get('migration_budget', 'legacy-budget-handoff')
        configuration = tx.get('migration_legacy_configuration', 'legacy-configuration-review')
        vector = {key: value for key, value in tx.vector().items() if not key.startswith('migration_activation:')}
        checkpoint = digest({'vector': vector, 'manifest_hash': state['payload']['manifest_hash']})
    return {'status': state['payload']['status'], 'checkpoint': checkpoint, 'manifest_hash': state['payload']['manifest_hash'], 'blockers': blockers,
        'mapped_preview': mapped_preview, 'budget_reconciliation': budget['payload'] if budget else None, 'legacy_configuration': configuration['payload'] if configuration else None,
        'warnings': ['Archived-only families and unverified legacy source evidence are excluded from active coaching', 'Current HA data and private race suitability are not established by this offline rehearsal']}


def _publish_activation(database, lease, receipt):
    root = Path(database.path).parent
    with database.transaction(lease) as tx:
        state = tx.get('migration_state', 'migration-state')
        stored = tx.get('migration_activation', receipt['receipt_hash'])
        applied = digest({key: value for key, value in tx.vector().items() if not key.startswith(('migration_activation:', 'migration_state:'))})
        if not state or state['payload'].get('status') != 'active' or state['payload'].get('receipt_hash') != receipt['receipt_hash'] or not stored or stored['payload'] != receipt or receipt['applied_checkpoint'] != applied:
            raise StorageError('stale_revision')
        _json_write(root / 'canonical-activation.json', receipt)
        tx.check_lease(lease, time.time())
        (root / '.migration-pending').unlink()
        if os.name == 'posix':
            descriptor = os.open(root, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def activate_migration(database, lease, principal, *, checkpoint, decisions, old_scheduler_disabled, mode=None, selected_plan_id=None):
    """Human-reviewed exact checkpoint activation with a hashed immutable receipt."""
    review = migration_review(database, principal)
    if checkpoint != review['checkpoint'] or old_scheduler_disabled is not True or not isinstance(decisions, dict):
        raise StorageError('stale_revision' if checkpoint != review['checkpoint'] else 'invalid_input')
    required = {item['id']: item for item in review['blockers']}
    if set(decisions) != set(required) or any(decisions[key] not in required[key]['payload']['allowed_dispositions'] for key in decisions):
        raise StorageError('invalid_input')
    root = Path(database.path).parent
    manifest = verify_preservation(root / 'private-preservation')
    if digest(manifest) != review['manifest_hash']:
        raise MigrationConflict('Reviewed private archive changed')
    with database.transaction(lease) as tx:
        state = tx.get('migration_state', 'migration-state')
        current = digest({'vector': {key: value for key, value in tx.vector().items() if not key.startswith('migration_activation:')}, 'manifest_hash': state['payload']['manifest_hash']})
        if current != checkpoint:
            raise StorageError('stale_revision')
        profiles = tx.list('profile', principal.athlete_id)
        if len(profiles) != 1 or (mode is not None and mode not in {'advanced', 'low_token'}):
            raise StorageError('not_ready', {'reason': 'explicit_profile_required'})
        profile = profiles[0]
        chosen_mode = mode if mode is not None else profile['payload'].get('mode')
        if chosen_mode not in {'advanced', 'low_token'}:
            raise StorageError('not_ready', {'reason': 'explicit_mode_confirmation_required'})
        # An unverified migrated activity remains source-ineligible regardless of
        # disposition; no account/key identity is invented by this review.
        rebound = tx.connection.execute("SELECT 1 FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='activity' AND e.athlete_id=? AND json_extract(r.payload,'$.legacy_id') IS NOT NULL AND COALESCE(json_extract(r.payload,'$.account_scope'),'')<>'legacy-unbound' LIMIT 1", (principal.athlete_id,)).fetchone()
        if rebound:
            raise StorageError('not_ready', {'reason': 'legacy_binding_requires_separate_proof'})
        from .domain import validate
        reconciled = dict(profile['payload'], mode=chosen_mode)
        reconciled['reconciliation'] = dict(reconciled.get('reconciliation', {}), status='complete', blockers=[], mode_review_required=False)
        # Keep domain-supported reconciliation fields; review metadata belongs
        # to the hashed receipt rather than becoming athlete/model assertions.
        tx.put('profile', profile['id'], principal.athlete_id, validate('profile', reconciled), profile['revision'])
        for key, decision in decisions.items():
            item = required[key]
            tx.put('migration_blocker', key, principal.athlete_id, dict(item['payload'], state='resolved', disposition=decision), item['revision'])
        disposition_by_family = {item['payload'].get('family'): decisions[item['id']] for item in required.values() if item['payload']['code'] in {'private_archived_family_requires_disposition', 'plan_goal_availability_and_intent_review'}}
        if disposition_by_family.get('athlete_checkins') == 'confirm_supported':
            from .storage.training_repository import TrainingRepository
            for staged in tx.list('migration_supported_report', principal.athlete_id):
                TrainingRepository(database).append_report(tx, principal.athlete_id, staged['id'], staged['payload']['report'], actor=principal.actor_id, recorded_at=staged['payload'].get('recorded_at'))
        mappings = tx.list('migration_plan_mapping', principal.athlete_id)
        confirmed = {item['payload']['plan_id'] for item in mappings if disposition_by_family.get(item['payload']['file']) == 'confirm_supported'}
        if selected_plan_id is None and len(confirmed) == 1:
            selected_plan_id = next(iter(confirmed))
        if len(confirmed) > 1 and selected_plan_id is None:
            raise StorageError('not_ready', {'reason': 'select_single_active_plan'})
        if selected_plan_id is not None and selected_plan_id not in confirmed:
            raise StorageError('invalid_input')
        for plan in tx.list('plan', principal.athlete_id):
            desired = plan['id'] == selected_plan_id
            if plan['payload'].get('active') != desired:
                tx.put('plan', plan['id'], principal.athlete_id, dict(plan['payload'], active=desired), plan['revision'])
        body = {'format': 'multisport-migration-activation/1', 'status': 'active', 'installation_id': database.installation_id, 'athlete_id': principal.athlete_id,
            'actor_id': principal.actor_id, 'reviewed_checkpoint': checkpoint, 'manifest_hash': review['manifest_hash'], 'decisions': decisions,
            'old_scheduler_disabled_confirmed': True, 'mode': chosen_mode, 'selected_plan_id': selected_plan_id, 'activated_at': datetime.now(timezone.utc).isoformat(),
            'archive_only_excluded_from_coaching': True, 'applied_checkpoint': digest({key: value for key, value in tx.vector().items() if not key.startswith(('migration_activation:', 'migration_state:'))})}
        receipt_hash = digest(body)
        receipt = dict(body, receipt_hash=receipt_hash)
        tx.put('migration_activation', receipt_hash, principal.athlete_id, receipt, 0)
        tx.put('migration_state', 'migration-state', principal.athlete_id, dict(state['payload'], status='active', receipt_hash=receipt_hash), state['revision'])
    _publish_activation(database, lease, receipt)
    return receipt


def complete_activation(database, lease, principal, *, receipt_hash):
    """Resume only an already committed reviewed activation after publication loss."""
    from .domain import Principal
    if not isinstance(principal, Principal) or principal.role != 'human' or principal.installation_id != database.installation_id:
        raise StorageError('forbidden')
    root = Path(database.path).parent
    if not (root / '.migration-pending').is_file() or any((root / marker).exists() for marker in ('.offline', 'restore.json', '.synthetic-workspace')):
        raise StorageError('not_ready')
    with database.transaction(lease) as tx:
        state = tx.get('migration_state', 'migration-state')
        stored = tx.get('migration_activation', receipt_hash)
        if not state or not stored or stored['athlete_id'] != principal.athlete_id or state['payload'].get('receipt_hash') != receipt_hash or state['payload'].get('status') != 'active':
            raise StorageError('not_ready')
        receipt = stored['payload']
        body = {key: value for key, value in receipt.items() if key != 'receipt_hash'}
        applied = digest({key: value for key, value in tx.vector().items() if not key.startswith(('migration_activation:', 'migration_state:'))})
        if receipt_hash != digest(body) or receipt.get('applied_checkpoint') != applied:
            raise StorageError('stale_revision')
    if digest(verify_preservation(root / 'private-preservation')) != receipt['manifest_hash']:
        raise MigrationConflict('Reviewed private archive changed')
    _publish_activation(database, lease, receipt)
    return receipt


def validate_activation(database):
    root = Path(database.path).parent
    if any((root / name).exists() for name in ('.migration-pending', '.offline', 'restore.json', '.synthetic-workspace')):
        raise MigrationConflict('Workspace remains offline')
    receipt = _read_json(root / 'canonical-activation.json')
    body = {key: value for key, value in receipt.items() if key != 'receipt_hash'}
    if receipt.get('format') != 'multisport-migration-activation/1' or receipt.get('status') != 'active' or receipt.get('installation_id') != database.installation_id or receipt.get('receipt_hash') != digest(body):
        raise MigrationConflict('Activation receipt mismatch')
    with database.read() as tx:
        record = tx.get('migration_activation', receipt['receipt_hash'])
        state = tx.get('migration_state', 'migration-state')
        if not record or record['payload'] != receipt or not state or state['payload'].get('receipt_hash') != receipt['receipt_hash'] or state['payload'].get('status') != 'active':
            raise MigrationConflict('Activation authority mismatch')
    if digest(verify_preservation(root / 'private-preservation')) != receipt['manifest_hash']:
        raise MigrationConflict('Active preservation archive mismatch')
    return receipt


def restore_preservation(bundle, destination):
    """Non-overwriting offline rollback clone; retains the original full archive."""
    root, target = Path(bundle).absolute(), Path(destination).absolute()
    manifest = verify_preservation(root)
    if target.exists() or target.is_relative_to(root):
        raise MigrationConflict('Rollback requires an isolated new destination')
    _private_directory(target)
    (target / '.offline').write_text('Offline restore in progress\n', encoding='utf-8')
    _copy(root / 'snapshot.sqlite', target / 'database.sqlite', MAX_DATABASE_BYTES)
    for relative in manifest['files']:
        _copy(_safe(root / 'files', relative), _safe(target, relative))
    with closing(sqlite3.connect(target / 'database.sqlite')) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'workspace_owner' in tables:
            connection.execute('UPDATE workspace_owner SET expires_at=0')
        if 'race_elevation_jobs' in tables:
            connection.execute("UPDATE race_elevation_jobs SET state='offline' WHERE state NOT IN ('completed','cancelled','offline')")
        connection.commit()
    (target / '.offline').write_text('Restored clone; external work and scheduler disabled\n', encoding='utf-8')
    receipt = {'format': 'multisport-private-restore/1', 'manifest_hash': digest(manifest), 'external_calls_enabled': False, 'scheduler_enabled': False}
    _json_write(target / 'restore.json', receipt)
    return receipt
