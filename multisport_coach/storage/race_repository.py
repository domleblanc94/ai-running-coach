"""Tenant-scoped immutable course versions and durable elevation job receipts."""
from copy import deepcopy
import json
import math
from pathlib import Path
from .database import StorageError, canonical, digest
from .race_artifacts import PrivateArtifactStore
from .training_repository import _atomic

def _material(value):
    # Retrieval time is freshness metadata, never changed course evidence.
    if isinstance(value, dict):
        return {key: _material(item) for key, item in value.items() if key not in {'retrieved_at', 'retrieval_time'}}
    if isinstance(value, list):
        return [_material(item) for item in value]
    return value


_STATES = {'pending', 'running', 'completed', 'partial', 'retryable', 'failed', 'offline', 'cancelled'}

class RaceRepository:
    def __init__(self, database, artifacts=None):
        self.database = database
        self.artifacts = artifacts or PrivateArtifactStore(Path(database.path).parent / 'private-artifacts')

    @staticmethod
    def _owned(tx, athlete_id, kind, entity_id):
        item = tx.get(kind, entity_id)
        if item is None:
            raise StorageError('not_found')
        if item['athlete_id'] != athlete_id:
            raise StorageError('forbidden')
        return item

    def register_artifact(self, tx, athlete_id, artifact):
        if not isinstance(artifact, dict) or not {'sha256', 'size_bytes', 'media_type'} <= set(artifact):
            raise StorageError('invalid_input')
        verified = self.artifacts.verify(athlete_id, artifact['sha256'])
        if verified['size_bytes'] != artifact['size_bytes'] or not isinstance(artifact['media_type'], str) or not 0 < len(artifact['media_type']) <= 128:
            raise StorageError('artifact_corrupt')
        prior = tx.connection.execute('SELECT * FROM race_artifacts WHERE athlete_id=? AND sha256=?', (athlete_id, artifact['sha256'])).fetchone()
        if prior:
            if prior['size_bytes'] != artifact['size_bytes']:
                raise StorageError('artifact_corrupt')
            return dict(prior)
        tx.connection.execute('INSERT INTO race_artifacts VALUES(?,?,?,?)', (athlete_id, artifact['sha256'], artifact['size_bytes'], artifact['media_type']))
        return dict(artifact, athlete_id=athlete_id)

    def add_course_version(self, tx, athlete_id, event_id, course_id, version_id, route, summary, original_artifact=None, parent_version_id=None, select=True, expected_revision=0):
        with _atomic(tx):
            self._owned(tx, athlete_id, 'event', event_id)
            if not all(isinstance(value, str) and value for value in (course_id, version_id)) or not isinstance(route, dict) or not isinstance(summary, dict) or type(select) is not bool:
                raise StorageError('invalid_input')
            if parent_version_id:
                parent = self.get_course_version(tx, athlete_id, parent_version_id, include_route=False)
                if parent['course_id'] != course_id or parent['event_id'] != event_id:
                    raise StorageError('invalid_input')
                if original_artifact is None and parent['original_artifact_hash']:
                    row = tx.connection.execute('SELECT * FROM race_artifacts WHERE athlete_id=? AND sha256=?', (athlete_id, parent['original_artifact_hash'])).fetchone()
                    original_artifact = dict(row)
            for existing in tx.list('course', athlete_id):
                if existing['id'] != course_id and existing['payload'].get('event_id') == event_id:
                    raise StorageError('invalid_input', {'reason': 'event_already_has_course'})
            course = tx.get('course', course_id)
            if course:
                self._owned(tx, athlete_id, 'course', course_id)
                if course['payload'].get('event_id') != event_id:
                    raise StorageError('invalid_input')
            original_hash = original_artifact['sha256'] if original_artifact else None
            material = digest({'route': _material(route), 'summary': _material(summary), 'original': original_hash, 'parent': parent_version_id})
            prior = tx.connection.execute('SELECT * FROM race_course_versions WHERE version_id=?', (version_id,)).fetchone()
            if prior:
                if prior['athlete_id'] != athlete_id:
                    raise StorageError('forbidden')
                if (prior['event_id'], prior['course_id'], prior['material_hash']) != (event_id, course_id, material):
                    raise StorageError('idempotency_conflict')
            else:
                route_artifact = self.artifacts.put(athlete_id, canonical(route).encode('utf-8'), 'application/json')
                self.register_artifact(tx, athlete_id, route_artifact)
                if original_artifact:
                    self.register_artifact(tx, athlete_id, original_artifact)
                tx.connection.execute('INSERT INTO race_course_versions(version_id,athlete_id,event_id,course_id,route_artifact_hash,original_artifact_hash,parent_version_id,summary,material_hash) VALUES(?,?,?,?,?,?,?,?,?)', (version_id, athlete_id, event_id, course_id, route_artifact['sha256'], original_hash, parent_version_id, canonical(summary), material))
            if select:
                payload = {'event_id': event_id, 'selected_version_id': version_id}
                if not course or course['payload'] != payload:
                    tx.put('course', course_id, athlete_id, payload, expected_revision)
                elif course['revision'] != expected_revision and not prior:
                    raise StorageError('stale_revision')
            return self.get_course_version(tx, athlete_id, version_id)

    def get_course_version(self, tx, athlete_id, version_id, include_route=True):
        row = tx.connection.execute('SELECT * FROM race_course_versions WHERE version_id=?', (version_id,)).fetchone()
        if row is None:
            raise StorageError('not_found')
        if row['athlete_id'] != athlete_id:
            raise StorageError('forbidden')
        result = dict(row)
        result['summary'] = json.loads(row['summary'])
        # Even a summary read must disclose unavailable artifacts rather than ready.
        hashes = [row['route_artifact_hash'], row['original_artifact_hash']]
        for sha in filter(None, hashes):
            self.artifacts.verify(athlete_id, sha)
        result['availability'] = 'ready'
        if include_route:
            result['route'] = json.loads(self.artifacts.read(athlete_id, row['route_artifact_hash']))
        return result

    def selected_course(self, tx, athlete_id, event_id, include_route=False):
        self._owned(tx, athlete_id, 'event', event_id)
        matches = [item for item in tx.list('course', athlete_id) if item['payload'].get('event_id') == event_id and item['payload'].get('selected_version_id')]
        if len(matches) > 1:
            raise StorageError('not_ready', {'reason': 'ambiguous_selected_course'})
        if not matches:
            return None
        course = matches[0]
        result = self.get_course_version(tx, athlete_id, course['payload']['selected_version_id'], include_route)
        result['revision'] = course['revision']
        return result

    def request_elevation(self, tx, athlete_id, version_id, job_id, *, deadline=None, policy=None):
        with _atomic(tx):
            version = self.get_course_version(tx, athlete_id, version_id, include_route=False)
            selected = self.selected_course(tx, athlete_id, version['event_id'])
            if selected is None or selected['version_id'] != version_id:
                raise StorageError('stale_revision')
            if not isinstance(job_id, str) or not job_id or (deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline))):
                raise StorageError('invalid_input')
            prior = tx.connection.execute('SELECT * FROM race_elevation_jobs WHERE job_id=?', (job_id,)).fetchone()
            if prior:
                if prior['athlete_id'] != athlete_id:
                    raise StorageError('forbidden')
                if prior['version_id'] != version_id or prior['policy'] != canonical(policy or {}):
                    raise StorageError('idempotency_conflict')
            else:
                checkpoint = {'request_count': 0, 'decoded_bytes': 0, 'deadline': deadline, 'retries': 0, 'rate_limit_pauses': 0, 'samples': []}
                tx.connection.execute('INSERT INTO race_elevation_jobs VALUES(?,?,?,\'pending\',?,?,?,NULL,NULL)', (job_id, athlete_id, version_id, deadline, canonical(policy or {}), canonical(checkpoint)))
            return self.get_elevation_job(tx, athlete_id, job_id)

    def get_elevation_job(self, tx, athlete_id, job_id):
        row = tx.connection.execute('SELECT * FROM race_elevation_jobs WHERE job_id=?', (job_id,)).fetchone()
        if row is None:
            raise StorageError('not_found')
        if row['athlete_id'] != athlete_id:
            raise StorageError('forbidden')
        result = dict(row)
        for field in ('policy', 'checkpoint'):
            result[field] = json.loads(result[field])
        return result

    def update_elevation_job(self, tx, athlete_id, job_id, *, state, checkpoint=None, error_code=None, result_version_id=None):
        old = self.get_elevation_job(tx, athlete_id, job_id)
        if state not in _STATES or (checkpoint is not None and not isinstance(checkpoint, dict)):
            raise StorageError('invalid_input')
        if old['state'] in {'completed', 'cancelled', 'offline'} and state != old['state']:
            raise StorageError('not_ready')
        if result_version_id:
            result = self.get_course_version(tx, athlete_id, result_version_id, include_route=False)
            source = self.get_course_version(tx, athlete_id, old['version_id'], include_route=False)
            if result['course_id'] != source['course_id'] or result['parent_version_id'] != source['version_id']:
                raise StorageError('invalid_input')
        data = deepcopy(checkpoint if checkpoint is not None else old['checkpoint'])
        for key in ('request_count', 'decoded_bytes', 'retries', 'rate_limit_pauses'):
            if type(data.get(key, 0)) is not int or data.get(key, 0) < old['checkpoint'].get(key, 0):
                raise StorageError('invalid_input')
        if len(canonical(data)) > 1024 * 1024:
            raise StorageError('invalid_input')
        tx.connection.execute('UPDATE race_elevation_jobs SET state=?,checkpoint=?,error_code=?,result_version_id=? WHERE job_id=? AND athlete_id=?', (state, canonical(data), error_code, result_version_id, job_id, athlete_id))
        return self.get_elevation_job(tx, athlete_id, job_id)

    def record_elevation_request(self, tx, athlete_id, job_id, request_id, *, request_count=1, decoded_bytes=0, status='completed'):
        self.get_elevation_job(tx, athlete_id, job_id)
        if not isinstance(request_id, str) or not request_id or any(type(value) is not int or value < 0 for value in (request_count, decoded_bytes)) or not isinstance(status, str):
            raise StorageError('invalid_input')
        receipt = {'job_id': job_id, 'request_id': request_id, 'request_count': request_count, 'decoded_bytes': decoded_bytes, 'status': status}
        prior = tx.connection.execute('SELECT * FROM race_elevation_requests WHERE job_id=? AND request_id=?', (job_id, request_id)).fetchone()
        if prior and dict(prior) != receipt:
            raise StorageError('idempotency_conflict')
        if not prior:
            tx.connection.execute('INSERT INTO race_elevation_requests VALUES(?,?,?,?,?)', tuple(receipt.values()))
        return receipt
