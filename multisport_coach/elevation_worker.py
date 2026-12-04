"""Durably checkpointed, bounded elevation computation with injected I/O only.

Transport(locations, timeout, allow_redirects=False) must return a response with
status, headers, read(max_bytes), close(). It must enforce the supplied timeout
and must not follow redirects. No default network adapter is installed here.
The caller must persist every checkpoint before allowing the next request.
Coordinates only cross the explicitly selected transport boundary.
"""
import copy
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import uuid

from race_gpx import validate_route
from race_elevation import (_sampling, _decorate, _height, BATCH_SIZE,
                            MAX_RESPONSE_BYTES, REQUEST_TIMEOUT, TOTAL_TIMEOUT)

POLICY_VERSION = 'elevation-bounded-v1'
DEFAULT_POLICY = {'max_requests': 7, 'max_retries': 2, 'max_rate_limit_pauses': 2,
                  'max_response_bytes': MAX_RESPONSE_BYTES,
                  'max_decoded_bytes': 7 * MAX_RESPONSE_BYTES,
                  'request_timeout': REQUEST_TIMEOUT, 'total_timeout': TOTAL_TIMEOUT,
                  'max_retry_after': 10}


def _policy(value):
    result = dict(DEFAULT_POLICY)
    if value is not None:
        if not isinstance(value, dict) or set(value) - set(result):
            raise ValueError('Unsupported elevation policy.')
        result.update(value)
    for key, val in result.items():
        if type(val) not in (int, float) or not math.isfinite(val) or val <= 0 or val > DEFAULT_POLICY[key]:
            raise ValueError('Elevation policy exceeds application safety bounds.')
        if key.startswith('max_') and type(val) is not int:
            raise ValueError('Elevation count/byte limits must be integers.')
    return result


def enrich_course(route, *, transport, clock, checkpoint=None, save_checkpoint, policy=None, current_route=None):
    """Return route/state/checkpoint/error_code; failures never discard known heights.

    Clock returns UTC epoch seconds. Persisted deadline and counters survive restart.
    Retryable failures return immediately, with not_before for a bounded 429 pause;
    the worker never sleeps or dispatches coaching. Resuming uses the original route.
    """
    original = validate_route(route)
    current = validate_route(current_route) if current_route is not None else original
    prior_samples = {}
    if current['route_hash'] != original['route_hash']:
        if current.get('elevation_enrichment', {}).get('source_route_hash') != original['route_hash']:
            raise ValueError('Elevation retry requires the preserved original course.')
        prior_samples = dict(current['elevation_enrichment']['samples'])
    limits = _policy(policy)
    now = clock()
    if type(now) not in (float, int) or not math.isfinite(now):
        raise ValueError('Invalid injected elevation clock.')
    if not current['summary']['missing_elevation_points']:
        return {'route': current, 'state': 'completed', 'checkpoint': {}, 'error_code': None}
    if original.get('elevation_enrichment'):
        raise ValueError('Enrichment retries require the preserved original course.')
    indices, spacing = _sampling(original)
    cp = copy.deepcopy(checkpoint) if checkpoint else {
        'policy_version': POLICY_VERSION, 'source_route_hash': original['route_hash'],
        'policy': limits, 'request_count': 0, 'decoded_bytes': 0, 'retries': 0,
        'rate_limit_pauses': 0, 'deadline': now + limits['total_timeout'],
        'not_before': 0, 'samples': []}
    if cp.get('policy_version') != POLICY_VERSION or cp.get('source_route_hash') != original['route_hash'] or cp.get('policy') != limits:
        raise ValueError('Elevation checkpoint belongs to a different course or policy.')
    for key in ('request_count', 'decoded_bytes', 'retries', 'rate_limit_pauses'):
        if type(cp.get(key)) is not int or cp[key] < 0:
            raise ValueError('Invalid elevation checkpoint cost.')
    if (cp['request_count'] > limits['max_requests'] or cp['decoded_bytes'] > limits['max_decoded_bytes'] or
        cp['retries'] > limits['max_retries'] or cp['rate_limit_pauses'] > limits['max_rate_limit_pauses']):
        raise ValueError('Elevation checkpoint exceeds policy.')
    if any(type(cp.get(key)) not in (float, int) or not math.isfinite(cp[key]) for key in ('deadline', 'not_before')):
        raise ValueError('Invalid elevation checkpoint deadline.')
    raw_samples = cp.get('samples')
    if not isinstance(raw_samples, list) or len(raw_samples) > len(indices):
        raise ValueError('Invalid elevation samples checkpoint.')
    for position, sample in enumerate(raw_samples):
        if not isinstance(sample, list) or len(sample) != 2 or type(sample[0]) is not int or sample[0] != indices[position]:
            raise ValueError('Invalid elevation sample ordering.')
        _height(sample[1])
    # Successful batch samples are committed once; a restart never repeats them.
    def save():
        save_checkpoint(copy.deepcopy(cp))

    def finish(state, code=None):
        result = current
        if cp['samples'] or prior_samples:
            samples = cp['samples'] + [[index, prior_samples.get(index)] for index in indices[len(cp['samples']):]]
            candidate = _decorate(original, samples, spacing, datetime.fromtimestamp(clock(), timezone.utc).isoformat())
            if candidate['summary']['derived_elevation_points']:
                result = validate_route(candidate)
        save()
        return {'route': result, 'state': state, 'checkpoint': copy.deepcopy(cp), 'error_code': code}

    if now >= cp['deadline']:
        return finish('failed', 'elevation_deadline')
    if now < cp['not_before']:
        return finish('retryable', 'elevation_rate_limited')
    while len(cp['samples']) < len(indices):
        remaining = cp['deadline'] - clock()
        if remaining <= 0:
            return finish('failed', 'elevation_deadline')
        if cp['request_count'] >= limits['max_requests']:
            return finish('failed', 'elevation_request_limit')
        batch = indices[len(cp['samples']):len(cp['samples']) + BATCH_SIZE]
        cp['request_count'] += 1
        cp['not_before'] = 0
        cp['request_state'] = 'reserved'
        cp['request_id'] = uuid.uuid4().hex
        cp['request_deadline'] = min(cp['deadline'], clock() + limits['request_timeout'])
        save()  # Durable admission before any coordinate leaves the process.
        locations = [{'lat': original['points'][index]['lat'], 'lon': original['points'][index]['lon']} for index in batch]
        response = None
        error = None
        status = None
        retry_after = None
        body = bytearray()
        request_deadline = cp['request_deadline']
        try:
            response = transport(locations, min(limits['request_timeout'], remaining), allow_redirects=False)
            status = response.status
            headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
            if status == 429:
                try:
                    retry_after = float(headers.get('retry-after', '1'))
                except ValueError:
                    try:
                        retry_after = max(0, parsedate_to_datetime(headers['retry-after']).timestamp() - clock())
                    except (ValueError, KeyError, TypeError, OverflowError):
                        retry_after = 1
                if not math.isfinite(retry_after) or retry_after < 0:
                    retry_after = 1
                error = 'elevation_rate_limited'
            elif status != 200:
                error = 'elevation_redirect_rejected' if 300 <= status < 400 else 'elevation_unavailable'
            elif headers.get('content-encoding', 'identity').lower() not in ('', 'identity'):
                error = 'elevation_encoding_rejected'
            else:
                while True:
                    if clock() >= request_deadline:
                        error = 'elevation_deadline'
                        break
                    remaining_bytes = min(limits['max_response_bytes'] - len(body), limits['max_decoded_bytes'] - cp['decoded_bytes'])
                    block = response.read(min(4096, remaining_bytes + 1))
                    if not isinstance(block, bytes):
                        error = 'elevation_invalid_response'
                        break
                    cp['decoded_bytes'] += len(block)
                    body.extend(block)
                    # Receipt callback deliberately runs outside transport exception handling below.
                    save()
                    if len(body) > limits['max_response_bytes'] or cp['decoded_bytes'] > limits['max_decoded_bytes']:
                        error = 'elevation_response_too_large'
                        break
                    if not block:
                        break
                if clock() >= request_deadline:
                    error = 'elevation_deadline'
        except (OSError, TimeoutError):
            error = 'elevation_unavailable'
        finally:
            if response is not None:
                response.close()
        cp['request_state'] = 'finished'
        cp['last_status'] = status
        if error is not None:
            if clock() >= cp['deadline']:
                return finish('failed', 'elevation_deadline')
            if error == 'elevation_rate_limited':
                cp['rate_limit_pauses'] += 1
                if cp['rate_limit_pauses'] > limits['max_rate_limit_pauses']:
                    cp['rate_limit_pauses'] = limits['max_rate_limit_pauses']
                    return finish('failed', 'elevation_rate_limit_budget')
                pause = retry_after
                if pause > limits['max_retry_after'] or clock() + pause >= cp['deadline']:
                    return finish('failed', 'elevation_deadline')
                cp['not_before'] = clock() + pause
            retryable = error in ('elevation_unavailable', 'elevation_rate_limited')
            if retryable and cp['retries'] < limits['max_retries']:
                cp['retries'] += 1
                return finish('retryable', error)
            return finish('failed', error)
        try:
            decoded = json.loads(bytes(body).decode('utf-8'))
            heights = decoded.get('elevation') if isinstance(decoded, dict) and not decoded.get('error') else None
            if not isinstance(heights, list) or len(heights) != len(batch):
                raise ValueError('Invalid response shape')
            checked = [_height(height) for height in heights]
            samples = [[index, prior_samples[index] if prior_samples.get(index) is not None else height]
                       for index, height in zip(batch, checked)]
        except (ValueError, TypeError, UnicodeError):
            return finish('failed', 'elevation_invalid_response')
        cp['samples'].extend(samples)
        save()
    result = finish('completed')
    if result['route']['summary']['missing_elevation_points']:
        result['state'] = 'partial'
        result['error_code'] = 'elevation_missing_data'
    return result

class RaceElevationWorker:
    """Lease-fenced job runner. Network is outside transactions; reads never run it."""
    def __init__(self, service, *, transport, clock, policy=None):
        self.service = service
        self.database, self.lease = service.database, service.lease
        self.repository = service._race_repo()
        self.transport, self.clock, self.policy = transport, clock, policy

    def process(self, principal, job_id):
        from .domain import Principal, DomainError
        from .storage.database import StorageError
        from .race_course import course_summary
        if (not isinstance(principal, Principal) or principal.installation_id != self.database.installation_id
            or principal.role == 'mcp'):
            raise DomainError('forbidden', 'Trusted race worker principal required')
        athlete = principal.athlete_id
        repo = self.repository

        def selected(tx, job):
            source = repo.get_course_version(tx, athlete, job['version_id'])
            current = repo.selected_course(tx, athlete, source['event_id'])
            if current is None or current['version_id'] != source['version_id']:
                raise StorageError('stale_revision')
            return source, current

        with self.database.read() as tx:
            job = repo.get_elevation_job(tx, athlete, job_id)
            if job['state'] in ('completed', 'partial', 'failed', 'cancelled', 'offline'):
                return job
            source, current = selected(tx, job)
            if (job['state'] == 'running' and job['checkpoint'].get('request_state') == 'reserved'
                and job['checkpoint'].get('request_deadline', 0) > self.clock()):
                return job  # A live bounded request already owns this admission.
        initial = job['checkpoint'] if job['checkpoint'].get('policy_version') else None
        policy = self.policy if self.policy is not None else (job['policy'] or None)
        if initial is None and job['deadline'] is not None:
            # Queue deadlines remain durable even if the worker starts much later.
            initial = {'policy_version': POLICY_VERSION, 'source_route_hash': source['route']['route_hash'],
                       'policy': _policy(policy), 'request_count': 0, 'decoded_bytes': 0,
                       'retries': 0, 'rate_limit_pauses': 0, 'deadline': job['deadline'],
                       'not_before': 0, 'samples': []}

        def save(cp):
            with self.database.transaction(self.lease, now=self.clock()) as tx:
                old = repo.get_elevation_job(tx, athlete, job_id)
                if old['state'] not in ('pending', 'running', 'retryable'):
                    raise StorageError('not_ready')
                selected(tx, old)
                prior = old['checkpoint']
                if (cp['request_count'] < prior.get('request_count', 0) or
                    (cp['request_count'] == prior.get('request_count', 0) and
                     cp.get('request_id') != prior.get('request_id'))):
                    raise StorageError('stale_revision')
                request_delta = cp['request_count'] - prior.get('request_count', 0)
                byte_delta = cp['decoded_bytes'] - prior.get('decoded_bytes', 0)
                repo.update_elevation_job(tx, athlete, job_id, state='running', checkpoint=cp)
                if request_delta or byte_delta:
                    key = f"{job_id}:{cp['request_count']}:{cp['decoded_bytes']}"
                    repo.record_elevation_request(tx, athlete, job_id, key,
                        request_count=request_delta, decoded_bytes=byte_delta,
                        status=cp.get('request_state', 'checkpoint'))

        original = source['route']
        if original.get('elevation_enrichment'):
            # Validated provenance reconstructs the uploaded known heights exactly.
            from race_gpx import _measure
            points = copy.deepcopy(original['points'])
            for start, end in original['elevation_enrichment']['filled_ranges']:
                for index in range(start, end + 1):
                    points[index]['elevation_m'] = None
            original = _measure(points, original['name'], original['sport'])
            if original['route_hash'] != source['route']['elevation_enrichment']['source_route_hash']:
                raise StorageError('artifact_corrupt')
        if initial is not None and not initial.get('request_count'):
            initial['source_route_hash'] = original['route_hash']
        result = enrich_course(original, transport=self.transport, clock=self.clock,
                               checkpoint=initial, save_checkpoint=save, policy=policy,
                               current_route=source['route'])
        with self.database.transaction(self.lease, now=self.clock()) as tx:
            active = repo.get_elevation_job(tx, athlete, job_id)
            source, current = selected(tx, active)
            version_id = None
            enriched = result['route']
            if result['state'] != 'retryable' and enriched['route_hash'] != source['route']['route_hash']:
                # Identity ignores retrieval time, matching the pure route material hash.
                identity = json.dumps([athlete, source['course_id'], source['version_id'], enriched['route_hash']], separators=(',', ':'))
                version_id = 'elevation-' + hashlib.sha256(identity.encode()).hexdigest()
                repo.add_course_version(tx, athlete, source['event_id'], source['course_id'],
                    version_id, enriched, course_summary(enriched),
                    parent_version_id=source['version_id'], select=True,
                    expected_revision=current['revision'])
            return repo.update_elevation_job(tx, athlete, job_id, state=result['state'],
                checkpoint=result['checkpoint'], error_code=result['error_code'],
                result_version_id=version_id)
