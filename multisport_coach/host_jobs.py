"""Concrete bounded canonical worker composition; no automatic effects on reads."""
from dataclasses import replace
from datetime import datetime, timezone, timedelta, time as local_time
import os
import hashlib
import uuid
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

from .application import CoachService
from .coaching_provider import CoachingProvider, ProviderConfiguration, provider_input_budget
from .coaching_service import ReviewWorker
from .domain import Principal
from .elevation_worker import RaceElevationWorker
from .host_config import HostConfiguration
from .ingestion.provider import GarminSourceAdapter
from .ingestion.worker import IngestionWorker, SourcePolicy
from .projections import publish_next
from .storage import StorageError, digest
from .storage.coaching_repository import CoachingRepository
from .storage.ingestion_repository import IngestionRepository


class GuardedTransport:
    """Requests-compatible injected transport checked before every dispatch."""
    def __init__(self, transport, context):
        self.transport, self.context = transport, context

    def request(self, method, url, **kwargs):
        self.context.check_active()
        kwargs['allow_redirects'] = False
        remaining = self.context.deadline - self.context.runtime.clock()
        supplied = kwargs.get('timeout')
        # requests Timeout objects already carry total/connect/read bounds.
        if hasattr(supplied, 'total'):
            from requests.adapters import TimeoutSauce
            kwargs['timeout'] = TimeoutSauce(total=min(remaining, supplied.total or remaining), connect=min(remaining, supplied.connect_timeout), read=min(remaining, supplied.read_timeout))
        elif isinstance(supplied, tuple):
            kwargs['timeout'] = tuple(min(float(value), remaining) for value in supplied)
        else:
            kwargs['timeout'] = min(float(supplied), remaining) if supplied is not None else remaining
        return self.transport.request(method, url, **kwargs)

    def close(self):
        close = getattr(self.transport, 'close', None)
        if callable(close):
            close()


class _ConfiguredService(CoachService):
    def __init__(self, jobs, database, lease):
        super().__init__(database, lease, clock=jobs.iso_now)
        self.jobs = jobs

    def _request_review(self, envelope, principal):
        self.jobs.configure_service(self, principal)
        return super()._request_review(envelope, principal)

    def query(self, operation, principal, **kwargs):
        if operation in {'coaching_readiness', 'coaching_health'}:
            self.jobs.configure_service(self, principal, required=False)
        return super().query(operation, principal, **kwargs)


class HostJobs:
    def __init__(self, runtime, *, host_id, transport_factory=None, elevation_transport_factory=None,
                 provider_token_counter=None, evidence_token_counter=None, estimator_version='host-explicit-1',
                 configuration=None, status_sink=None):
        if not isinstance(host_id, str) or not 0 < len(host_id) <= 256:
            raise StorageError('invalid_input')
        self.runtime, self.database, self.host_id = runtime, runtime.database, host_id
        self.configuration = configuration or HostConfiguration(self.database)
        self.transport_factory = transport_factory
        self.elevation_transport_factory = elevation_transport_factory
        self.provider_token_counter, self.evidence_token_counter = provider_token_counter, evidence_token_counter
        self.estimator_version = estimator_version
        self.status_sink = status_sink
        runtime.service_factory = lambda database, lease: _ConfiguredService(self, database, lease)

    def enqueue(self, principal, kind, request_id, target_id=None):
        self.configuration.authorize(principal)
        if kind not in {'sync', 'details', 'review', 'elevation', 'render'} or not isinstance(request_id, str) or not 0 < len(request_id) <= 128 or (kind != 'render' and (not isinstance(target_id, str) or not 0 < len(target_id) <= 128)) or (kind == 'render' and target_id is not None):
            raise StorageError('invalid_input')
        if kind != 'render':
            self.runtime.check_active(external=True)
        job_id = 'host-effect-' + digest([principal.installation_id, principal.athlete_id, principal.actor_id, request_id])[:40]
        def save(service):
            with self.database.transaction(service.lease) as tx:
                def admit():
                    data = {'kind': kind, 'target_id': target_id, 'state': 'queued', 'requested_at': self.iso_now(), 'actor_id': principal.actor_id, 'role': principal.role, 'owner_id': None}
                    tx.put('host_effect_job', job_id, principal.athlete_id, data, 0)
                    return {'job_id': job_id, 'state': 'queued'}
                return tx.command('host_effect:' + digest([principal.athlete_id, principal.actor_id]), request_id, {'kind': kind, 'target_id': target_id}, admit)
        return self.runtime.admit(save)

    def enqueue_course_elevation(self, principal, job_id):
        """Admit keyless height lookup only after an explicit human course import.

        The canonical job is the durable deduplication identity, including across
        different browser sessions. No source/provider setup or secret is needed.
        """
        self.configuration.authorize(principal, human=True)
        if not isinstance(job_id, str) or not 0 < len(job_id) <= 128:
            raise StorageError('invalid_input')
        self.runtime.check_active()
        if self.runtime._offline():
            return None
        effect_id = 'host-course-elevation-' + digest([principal.installation_id, principal.athlete_id, job_id])[:40]
        def save(service):
            with self.database.transaction(service.lease) as tx:
                job = service._race_repo().get_elevation_job(tx, principal.athlete_id, job_id)
                existing = tx.get('host_effect_job', effect_id)
                if existing:
                    return {'job_id': effect_id, 'state': existing['payload']['state']}
                if job['state'] != 'pending':
                    return None
                config = self.configuration.get(tx, principal)
                settings = config['payload'].get('elevation') if config else None
                if settings is not None and not settings.get('enabled', True):
                    return None
                if settings is None:
                    profiles = tx.list('profile', principal.athlete_id, limit=1)
                    patch = {'elevation': {'enabled': True}}
                    if config is None and profiles:
                        patch['mode'] = profiles[0]['payload'].get('mode', 'advanced')
                    self.configuration.save(tx, principal, patch, config['revision'] if config else 0)
                tx.put('host_effect_job', effect_id, principal.athlete_id,
                    {'kind': 'elevation', 'target_id': job_id, 'state': 'queued',
                     'requested_at': self.iso_now(), 'actor_id': principal.actor_id,
                     'role': principal.role, 'owner_id': None, 'course_import': True}, 0)
                return {'job_id': effect_id, 'state': 'queued'}
        return self.runtime.admit(save)

    def _auto_enqueue(self, principal, kind, account_id, run_id):
        """Bounded automatic source work; quotas are application policy only."""
        saved = self._config(principal)['payload']
        source = saved.get('source')
        if not source or source['account_id'] != account_id:
            return None
        now = self.runtime.clock()
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        budget_id = 'host-auto-' + digest([principal.athlete_id, account_id, day])[:40]
        with self.database.transaction(self.runtime.lease) as tx:
            account = IngestionRepository(self.database)._account(tx, account_id, principal.athlete_id)
            if account['auth_paused'] or account['pause_code'] or account['not_before'] > now:
                return None
            if kind == 'details':
                pending = tx.connection.execute("SELECT COUNT(*) FROM detail_jobs WHERE account_id=? AND state='queued'", (account_id,)).fetchone()[0]
                if not pending:
                    return None
            duplicate = tx.connection.execute("SELECT 1 FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='host_effect_job' AND e.athlete_id=? AND json_extract(r.payload,'$.state')='queued' AND json_extract(r.payload,'$.kind')=? AND json_extract(r.payload,'$.target_id')=? LIMIT 1", (principal.athlete_id, kind, account_id)).fetchone()
            budget = tx.get('host_auto_budget', budget_id)
            used = budget['payload']['used'] if budget else 0
            if duplicate or used >= source.get('auto_batches_per_day', 4):
                return None
            job_id = 'host-auto-effect-' + digest([principal.athlete_id, account_id, kind, run_id])[:40]
            if tx.get('host_effect_job', job_id):
                return None
            tx.put('host_effect_job', job_id, principal.athlete_id, {'kind': kind, 'target_id': account_id, 'state': 'queued', 'requested_at': self.iso_now(), 'actor_id': principal.actor_id, 'role': principal.role, 'owner_id': None, 'automatic': True, 'not_before': max(now, budget['payload']['next_at'] if budget else now)}, 0)
            return {'job_id': job_id, 'state': 'queued'}

    def _admit_auto(self, tx, record):
        data = record['payload']
        principal = Principal(self.database.installation_id, data['actor_id'], record['athlete_id'], role=data['role'])
        source = self.configuration.get(tx, principal)['payload']['source']
        now = self.runtime.clock()
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        budget_id = 'host-auto-' + digest([record['athlete_id'], data['target_id'], day])[:40]
        old = tx.get('host_auto_budget', budget_id)
        budget = old['payload'] if old else {'used': 0, 'next_at': 0}
        if budget['used'] >= source.get('auto_batches_per_day', 4):
            tx.put('host_effect_job', record['id'], record['athlete_id'], dict(data, state='failed', code='automatic_backfill_daily_limit', action_required=True), record['revision'])
            return False
        if budget['next_at'] > now:
            tx.put('host_effect_job', record['id'], record['athlete_id'], dict(data, not_before=budget['next_at']), record['revision'])
            return False
        tx.put('host_auto_budget', budget_id, record['athlete_id'], {'account_id': data['target_id'], 'utc_day': day, 'used': budget['used'] + 1, 'next_at': now + source.get('auto_cadence_seconds', 900)}, old['revision'] if old else 0)
        return True

    def get_host_job(self, principal, job_id):
        self.configuration.authorize(principal)
        self.runtime.check_active()
        with self.database.read() as tx:
            record = tx.get('host_effect_job', job_id)
        if not record or record['athlete_id'] != principal.athlete_id:
            raise StorageError('not_found')
        return dict(record['payload'], job_id=job_id, revision=record['revision'])

    def run_next(self):
        """One durable bounded job outside HTTP; running work never auto-resends."""
        def execute(service):
            with self.database.transaction(service.lease) as tx:
                rows = tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='host_effect_job' AND json_extract(r.payload,'$.state')='running' LIMIT 1001").fetchall()
                if len(rows) > 1000:
                    raise StorageError('not_ready')
                for row in rows:
                    record = tx.get('host_effect_job', row['id'])
                    if record['payload'].get('owner_id') != self.runtime.owner_id:
                        tx.put('host_effect_job', record['id'], record['athlete_id'], dict(record['payload'], state='interrupted', action_required=True, code='host_restart_requires_review'), record['revision'])
                row = tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='host_effect_job' AND json_extract(r.payload,'$.state')='queued' AND COALESCE(json_extract(r.payload,'$.not_before'),0)<=? ORDER BY json_extract(r.payload,'$.requested_at'),e.id LIMIT 1", (self.runtime.clock(),)).fetchone()
                if row is None:
                    return None
                record = tx.get('host_effect_job', row['id'])
                if record['payload'].get('automatic') and not self._admit_auto(tx, record):
                    return None
                data = dict(record['payload'], state='running', owner_id=self.runtime.owner_id, started_at=self.iso_now())
                tx.put('host_effect_job', record['id'], record['athlete_id'], data, record['revision'])
            principal = Principal(self.database.installation_id, data['actor_id'], record['athlete_id'], role=data['role'])
            try:
                result = self.render(principal) if data['kind'] == 'render' else getattr(self, data['kind'])(principal, data['target_id'])
                outcome = result.get('status', result.get('state', 'completed')) if isinstance(result, dict) else 'completed'
                state = 'interrupted' if outcome in {'provider_result_unknown', 'unknown'} else 'succeeded' if outcome in {'validated', 'applied', 'succeeded', 'completed', 'partial', 'summary_complete', 'summary_partial', 'details_processed', 'bounded_continuation', 'rendered', 'idle'} and not (isinstance(result, dict) and result.get('ok') is False) else 'failed'
                code = result.get('code', result.get('error_code')) if isinstance(result, dict) else None
            except Exception as error:
                state, outcome = 'failed', 'failed'
                code = getattr(error, 'code', 'host_worker_failed')
            if not isinstance(code, (str, type(None))) or isinstance(code, str) and (len(code) > 128 or not code.replace('_', '').isalnum()):
                code = 'host_worker_failed'
            self.runtime.check_active()
            with self.database.transaction(self.runtime.lease) as tx:
                current = tx.get('host_effect_job', record['id'])
                tx.put('host_effect_job', current['id'], current['athlete_id'], dict(current['payload'], state=state, outcome=outcome, code=code, finished_at=self.iso_now(), action_required=state != 'succeeded'), current['revision'])
            return {'job_id': record['id'], 'state': state, 'outcome': outcome, 'code': code}
        return self.runtime.command(execute)

    def start_worker(self, *, poll_seconds=5):
        if not isinstance(poll_seconds, (int, float)) or not 0 < poll_seconds <= 60 or getattr(self, '_worker_thread', None) is not None:
            raise StorageError('invalid_input')
        self.runtime.check_active()
        if self.runtime.readonly:
            raise StorageError('forbidden')
        def loop():
            while not self.runtime._stop.is_set():
                if self.runtime._offline():
                    self.runtime._stop.wait(poll_seconds)
                    continue
                try:
                    self.run_next()
                    with self.database.read() as tx:
                        configured = tx.list('host_configuration', limit=101)
                    if len(configured) > 100:
                        raise StorageError('not_ready')
                    for item in configured:
                        self.runtime.check_active()
                        if item['payload'].get('scheduler_host') == self.host_id:
                            self.tick(Principal(self.database.installation_id, 'scheduler:' + self.host_id, item['athlete_id'], role='scheduler'))
                except Exception:
                    # Sanitized durable job states carry actionable errors.
                    if self.runtime._failed.is_set():
                        return
                self.runtime._stop.wait(poll_seconds)
        self._worker_thread = threading.Thread(target=loop, name='coach-host-effects', daemon=True)
        self._worker_thread.start()
        return self._worker_thread

    def iso_now(self):
        return datetime.fromtimestamp(self.runtime.clock(), timezone.utc).isoformat()

    def _config(self, principal):
        self.configuration.authorize(principal)
        with self.database.read() as tx:
            record = self.configuration.get(tx, principal)
        if record is None:
            raise StorageError('not_ready', {'reason': 'host_configuration_required'})
        return record

    def configure(self, principal, value, expected_revision=0):
        def save(service):
            with self.database.transaction(service.lease) as tx:
                self.configuration.authorize(principal, human=True)
                profiles = tx.list('profile', principal.athlete_id, limit=1)
                data = dict(value) if isinstance(value, dict) else value
                if isinstance(data, dict) and 'schedules' in data and 'scheduler_host' not in data:
                    previous = self.configuration.get(tx, principal)
                    if not previous or not previous['payload'].get('scheduler_host'):
                        data['scheduler_host'] = self.host_id
                if isinstance(data, dict) and 'mode' not in data and self.configuration.get(tx, principal) is None and profiles:
                    data['mode'] = profiles[0]['payload'].get('mode', 'advanced')
                result = self.configuration.save(tx, principal, data, expected_revision)
                if isinstance(value, dict) and 'mode' in value and profiles and profiles[0]['payload'].get('mode') != value['mode']:
                    profile = profiles[0]
                    tx.put('profile', profile['id'], principal.athlete_id, dict(profile['payload'], mode=value['mode']), profile['revision'])
                return result
        return self.runtime.command(save)

    def connect_source(self, principal, *, region='global', account_id=None, start_date=None, end_date=None, expected_revision=0, confirm_rotation=False):
        """Offline user-confirmed key/region binding; not proof of remote account ID."""
        self.configuration.authorize(principal, human=True)
        from garmin_personal_api import BASE_URLS
        from .host_secrets import PrivateSecretStore
        if region not in BASE_URLS or type(confirm_rotation) is not bool or self.runtime.secret_resolver is None:
            raise StorageError('invalid_input')
        with self.database.read() as tx:
            old_config = self.configuration.get(tx, principal)
        prior_source = old_config['payload'].get('source') if old_config else None
        account_id = account_id or (prior_source['account_id'] if prior_source else 'garmin-' + digest([principal.installation_id, principal.athlete_id])[:24])
        if not isinstance(account_id, str) or not 0 < len(account_id) <= 128:
            raise StorageError('invalid_input')
        secret_ref = 'secret:v1:' + PrivateSecretStore.tenant_key(principal.installation_id, principal.athlete_id) + ':source.garmin'
        key = self.runtime.secret_resolver(secret_ref)
        fingerprint = hashlib.sha256((BASE_URLS[region] + '\0' + key.strip()).encode()).hexdigest()
        if prior_source and (prior_source['binding_fingerprint'] != fingerprint or prior_source['base_url'] != BASE_URLS[region]) and not confirm_rotation:
            raise StorageError('conflict', {'reason': 'explicit_binding_rotation_required'})
        zone = old_config['payload']['timezone'] if old_config else 'UTC'
        today = datetime.fromtimestamp(self.runtime.clock(), ZoneInfo(zone)).date()
        source = dict(prior_source or {}, account_id=account_id, secret_ref=secret_ref, region=region, base_url=BASE_URLS[region], binding_fingerprint=fingerprint,
            start_date=start_date or (prior_source['start_date'] if prior_source else (today - timedelta(days=84)).isoformat()),
            end_date=end_date or today.isoformat(), recent_days=(prior_source or {}).get('recent_days', 84), history_start=start_date or (prior_source or {}).get('history_start', (today - timedelta(days=84)).isoformat()))
        def save(service):
            repository = IngestionRepository(self.database)
            with self.database.transaction(service.lease) as tx:
                saved = self.configuration.save(tx, principal, {'source': source}, expected_revision)
                old = tx.connection.execute('SELECT * FROM ingest_accounts WHERE account_id=?', (account_id,)).fetchone()
                if old and old['athlete_id'] != principal.athlete_id:
                    raise StorageError('forbidden')
                if old:
                    if (old['binding_fingerprint'], old['base_url']) != (fingerprint, BASE_URLS[region]) and not confirm_rotation:
                        raise StorageError('conflict', {'reason': 'explicit_binding_rotation_required'})
                    repository.reconcile_account_binding(tx, account_id, expected_fingerprint=old['binding_fingerprint'], expected_base_url=old['base_url'], binding_fingerprint=fingerprint, base_url=BASE_URLS[region])
                    repository.resume_account(tx, account_id)
                else:
                    repository.register_account(tx, principal.athlete_id, account_id, 'garmin', binding_fingerprint=fingerprint, base_url=BASE_URLS[region])
                tx.put('host_source_binding_audit', 'source-binding-' + uuid.uuid4().hex, principal.athlete_id, {'account_id': account_id, 'actor': principal.actor_id, 'binding_fingerprint': fingerprint, 'confirmed_at': self.iso_now(), 'basis': 'explicit_user_confirmed_key_region', 'remote_account_id_verified': False}, 0)
                return {'account_id': account_id, 'state': 'binding_confirmed', 'verification': 'not_performed', 'configuration_revision': saved['revision'], 'action_required': False}
        return self.runtime.command(save)

    def bind_source(self, principal, account_id):
        """Explicit human confirmation of this configured local account/key binding."""
        self.configuration.authorize(principal, human=True)
        source = self._config(principal)['payload'].get('source')
        if not source or source['account_id'] != account_id or self.runtime.secret_resolver is None:
            raise StorageError('not_ready')
        secret = self.runtime.secret_resolver(source['secret_ref'])
        fingerprint = hashlib.sha256((source['base_url'] + '\0' + secret.strip()).encode()).hexdigest()
        if fingerprint != source['binding_fingerprint']:
            raise StorageError('forbidden', {'reason': 'source_binding_changed'})
        def save(service):
            repository = IngestionRepository(self.database)
            with self.database.transaction(service.lease) as tx:
                old = tx.connection.execute('SELECT * FROM ingest_accounts WHERE account_id=?', (account_id,)).fetchone()
                if old and old['athlete_id'] != principal.athlete_id:
                    raise StorageError('forbidden')
                if old:
                    repository.reconcile_account_binding(tx, account_id, expected_fingerprint=old['binding_fingerprint'], expected_base_url=old['base_url'], binding_fingerprint=fingerprint, base_url=source['base_url'])
                    repository.resume_account(tx, account_id)
                else:
                    repository.register_account(tx, principal.athlete_id, account_id, 'garmin', binding_fingerprint=fingerprint, base_url=source['base_url'])
                audit_id = 'source-binding-' + uuid.uuid4().hex
                tx.put('host_source_binding_audit', audit_id, principal.athlete_id, {'account_id': account_id, 'actor': principal.actor_id, 'binding_fingerprint': fingerprint, 'confirmed_at': self.iso_now()}, 0)
                return {'account_id': account_id, 'state': 'ready', 'action_required': False}
        return self.runtime.command(save)

    def configure_budget(self, principal, *, daily_limit, run_limit, max_attempts=4, expected_revision=0):
        self.configuration.authorize(principal, human=True)
        def save(service):
            with self.database.transaction(service.lease) as tx:
                return CoachingRepository(self.database).configure_policy(tx, daily_limit=daily_limit, run_limit=run_limit, max_attempts=max_attempts, expected_revision=expected_revision, actor=principal.actor_id)
        return self.runtime.command(save)

    def grant_extra(self, principal, *, utc_day, amount, reason, request_id):
        self.configuration.authorize(principal, human=True)
        return self.runtime.command(lambda service: CoachingRepository(self.database).grant_extra(service.lease, utc_day=utc_day, amount=amount, actor=principal.actor_id, reason=reason, request_id=request_id, now=self.runtime.clock()))

    def configure_service(self, service, principal, *, required=True):
        try:
            saved = self._config(replace(principal, role='human', autonomous_apply=False) if principal.role == 'mcp' and not required else principal)['payload']
        except StorageError:
            if required:
                raise
            return service
        provider = saved.get('provider')
        if provider is None or not callable(self.evidence_token_counter):
            if required:
                raise StorageError('not_ready', {'reason': 'host_provider_configuration_required'})
            return service
        from .coaching_contracts import SYSTEM_INSTRUCTION, REVIEW_JSON_SCHEMA
        configuration = ProviderConfiguration(**provider['configuration'])
        encoded_counter = None
        if callable(self.provider_token_counter):
            encoded_counter = lambda prompt, policy: provider_input_budget(configuration,
                messages=[{'role': 'user', 'content': prompt}], system_instruction=SYSTEM_INSTRUCTION,
                response_schema=REVIEW_JSON_SCHEMA, max_output_tokens=policy.max_output_tokens,
                token_counter=self.provider_token_counter)
        service.configure_coaching(provider_identity=configuration.identity,
            token_counter=self.evidence_token_counter, estimator_version=self.estimator_version,
            encoded_budget_counter=encoded_counter,
            capture_mode=saved.get('scheduled_mode') if principal.role == 'scheduler' else None,
            run_id='review-run-' + uuid.uuid4().hex,
            run_timeout_seconds=saved['review_seconds'])
        return service

    def settings(self, principal):
        self.configuration.authorize(principal)
        self.runtime.check_active()
        with self.database.read() as tx:
            configuration = self.configuration.get(tx, principal)
            try:
                budget = CoachingRepository(self.database)._policy(tx)
            except StorageError as error:
                if error.code != 'not_ready':
                    raise
                budget = None
        return {'configuration': configuration, 'budget': budget}

    def status(self, principal):
        self.configuration.authorize(principal)
        self.runtime.check_active()
        with self.database.read() as tx:
            result = self.configuration.status(tx, principal)
        try:
            source = self._config(principal)['payload'].get('source')
            if source:
                with self.database.read() as tx:
                    source_status = IngestionRepository(self.database).status(tx, principal.athlete_id, source['account_id'])
                source_status['action_required'] = source_status['auth_state'] == 'paused' or source_status['source_state'] in {'permission_denied', 'blocked_auth'}
                if source_status['action_required']:
                    source_status['action_message'] = 'Input required: check/update Garmin key in Connections'
                result['source_account'] = source_status
        except StorageError as error:
            if error.code not in {'not_ready', 'not_found'}:
                raise
            result['source_account'] = {'state': 'setup_required', 'action_required': True}
        return result

    def _status(self, principal, component, state, **values):
        notice = None
        with self.database.transaction(self.runtime.lease) as tx:
            if component in {'sync', 'details'} and state != 'running':
                config = self.configuration.get(tx, principal)
                source = config['payload'].get('source') if config else None
                if source:
                    account = IngestionRepository(self.database).status(tx, principal.athlete_id, source['account_id'])
                    actionable = account['auth_state'] == 'paused' or account['source_state'] in {'permission_denied', 'blocked_auth'}
                    notice_id = self.configuration._id(principal.athlete_id, 'source-credential-action')
                    previous = tx.get('host_action_notice', notice_id)
                    if actionable:
                        values['action_required'] = True
                        values['action_message'] = 'Input required: check/update Garmin key in Connections'
                        if not previous or not previous['payload']['active']:
                            notice = {'component': component,
                                'code': 'permission_denied' if account['source_state'] == 'permission_denied' else 'source_authentication_required',
                                'message': values['action_message']}
                    if previous is None or previous['payload']['active'] != actionable:
                        tx.put('host_action_notice', notice_id, principal.athlete_id, {'active': actionable}, previous['revision'] if previous else 0)
            self.configuration.record_status(tx, principal, component, dict(state=state, as_of=self.iso_now(), **values))
        if notice is not None and callable(self.status_sink):
            try:
                self.status_sink(notice)
            except Exception:
                pass  # A console/logging failure must not change durable source state.

    def _effect(self, principal, component, kind, factory, callback, secret_ref, seconds):
        self.configuration.authorize(principal)
        self.runtime.check_active(external=True)
        self._status(principal, component, 'running')
        try:
            result = self.runtime.run_tick(kind, callback, factory=factory, secret_ref=secret_ref, max_seconds=seconds)
        except Exception as error:
            # Never persist exception messages, provider bodies or credentials.
            code = getattr(error, 'code', 'host_worker_failed')
            if not isinstance(code, str) or not code.replace('_', '').isalnum() or len(code) > 128:
                code = 'host_worker_failed'
            try:
                self.runtime.check_active()
                self._status(principal, component, 'failed', code=code, action_required=True)
            except StorageError:
                pass
            raise
        state = result.get('status', result.get('state', 'completed')) if isinstance(result, dict) else 'completed'
        self._status(principal, component, state, action_required=state in {'blocked_auth', 'paused', 'failed', 'provider_result_unknown', 'invalid_response', 'invalid', 'budget_exhausted', 'budget_limited', 'retry_wait'}, code=result.get('code', result.get('error_code')) if isinstance(result, dict) else None, result_id=result.get('job_id', result.get('run_id')) if isinstance(result, dict) else None)
        return result

    def _source(self, principal, account_id, saved):
        source = saved.get('source')
        if source is None or source['account_id'] != account_id or self.transport_factory is None:
            raise StorageError('not_ready', {'reason': 'host_source_configuration_required'})
        repository = IngestionRepository(self.database)
        with self.database.read() as tx:
            repository._account(tx, account_id, principal.athlete_id)
            repository.verify_binding(tx, account_id, source['binding_fingerprint'], source['base_url'])
        def factory(secret, context):
            from garmin_personal_api import GarminPersonalClient
            context.check_active()
            cache_root = Path(self.database.path).parent / 'host-private' / digest(principal.athlete_id)
            cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            for directory in (cache_root.parent, cache_root):
                if directory.is_symlink() or (hasattr(directory, 'is_junction') and directory.is_junction()):
                    raise StorageError('forbidden')
                if os.name == 'posix':
                    directory.chmod(0o700)
            transport = GuardedTransport(self.transport_factory('source', source, context), context)
            client = GarminPersonalClient(secret, cache_root / (digest(account_id) + '.json'), region=source['region'], session=transport,
                timeout=min(30, max(5, int(context.deadline - self.runtime.clock()))), clock=self.runtime.clock)
            try:
                adapter = GarminSourceAdapter(client, account_id, binding={'account_scope': account_id, 'source_identity': source['binding_fingerprint'], 'base_url': source['base_url']})
            except Exception:
                client.close()
                raise
            # HostRuntime closes each owned client once after the bounded tick.
            adapter.close = client.close
            return adapter
        return source, repository, factory

    def _source_window(self, saved, source, *, recent=False):
        if not recent:
            return source['start_date'], source['end_date']
        end = datetime.fromtimestamp(self.runtime.clock(), ZoneInfo(saved['timezone'])).date()
        return (end - timedelta(days=source.get('recent_days', 84))).isoformat(), end.isoformat()

    def _summary_scan(self, principal, account_id, start_date, end_date):
        with self.database.transaction(self.runtime.lease) as tx:
            row = tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='host_source_scan' AND e.athlete_id=? AND json_extract(r.payload,'$.account_id')=? AND json_extract(r.payload,'$.complete')=0 ORDER BY json_extract(r.payload,'$.created_at'),e.id LIMIT 1", (principal.athlete_id, account_id)).fetchone()
            if row:
                return tx.get('host_source_scan', row['id'])
            entity_id = 'source-scan-' + digest([principal.athlete_id, account_id, start_date, end_date])[:40]
            old = tx.get('host_source_scan', entity_id)
            payload = {'account_id': account_id, 'start_date': start_date, 'end_date': end_date, 'scope': 'summary:' + uuid.uuid4().hex, 'complete': False, 'created_at': self.runtime.clock()}
            return tx.put('host_source_scan', entity_id, principal.athlete_id, payload, old['revision'] if old else 0)

    def sync(self, principal, account_id, *, recent=False):
        saved = self._config(principal)['payload']
        source, repository, factory = self._source(principal, account_id, saved)
        policy = SourcePolicy(**source.get('policy', {}))
        start_date, end_date = self._source_window(saved, source, recent=recent)
        def work(adapter, context):
            policy_run = replace(policy, seconds=min(policy.seconds, int(context.deadline - self.runtime.clock())))
            worker = IngestionWorker(self.database, repository, context.lease, adapter, clock=self.runtime.clock)
            run_id = worker.start_run(account_id, run_id=context.run_id, policy=policy_run)
            scan = self._summary_scan(principal, account_id, start_date, end_date)
            pages = []
            # Incomplete bounded enumeration retains its scope across runs/restarts.
            for _ in range(policy.discovery_pages):
                context.check_active()
                page = worker.discover_page(account_id, run_id, start_date=scan['payload']['start_date'], end_date=scan['payload']['end_date'], scope_id=scan['payload']['scope'])
                pages.append(page)
                if page.get('next_cursor') is None:
                    break
            with self.database.transaction(context.lease) as tx:
                current_scan = tx.get('host_source_scan', scan['id'])
                tx.put('host_source_scan', scan['id'], principal.athlete_id, dict(current_scan['payload'], complete=bool(pages and pages[-1].get('next_cursor') is None)), current_scan['revision'])
            history = None
            if source.get('history_start'):
                context.check_active()
                history_end = source.get('history_end', source['end_date'])
                scope = 'history:' + account_id + ':' + source['history_start'] + ':' + history_end
                history = worker.discover_page(account_id, run_id, start_date=source['history_start'], end_date=history_end, history=True, scope_id=scope)
                if history.get('next_cursor') is None:
                    context.check_active()
                    history = {'enumeration': history, 'verification': worker.discover_page(account_id, run_id, start_date=source['history_start'], end_date=history_end, history=True, scope_id=scope + ':verify')}
            return {'status': 'summary_complete' if pages and pages[-1].get('next_cursor') is None else 'summary_partial', 'run_id': run_id, 'pages': pages, 'history': history}
        result = self._effect(principal, 'sync', 'source', factory, work, source['secret_ref'], min(policy.seconds, self.runtime.lease_ttl - 10))
        self._auto_enqueue(principal, 'details', account_id, result['run_id'])
        history = result.get('history')
        history_more = history is not None and (history.get('next_cursor') is not None or history.get('verification', {}).get('next_cursor') is not None)
        if result['status'] == 'summary_partial' or history_more:
            self._auto_enqueue(principal, 'sync', account_id, result['run_id'])
        return result

    def details(self, principal, account_id):
        saved = self._config(principal)['payload']
        source, repository, factory = self._source(principal, account_id, saved)
        policy = SourcePolicy(**source.get('policy', {}))
        def work(adapter, context):
            worker = IngestionWorker(self.database, repository, context.lease, adapter, clock=self.runtime.clock)
            run = worker.start_run(account_id, run_id=context.run_id, policy=replace(policy, seconds=min(policy.seconds, int(context.deadline - self.runtime.clock()))))
            rows = worker.run_detail_batch(account_id, run, worker=self.runtime.owner_id)
            status = 'blocked_auth' if any(row['status'] == 'blocked_auth' for row in rows) else 'budget_limited' if any(row['status'] == 'budget_exhausted' or row.get('code') == 'budget_exhausted' for row in rows) else 'retry_wait' if any(row['status'] == 'retry_wait' for row in rows) else 'failed' if any(row['status'] in {'failed_terminal', 'quarantined'} for row in rows) else 'details_processed'
            counts = {state: sum(row['status'] == state for row in rows) for state in {row['status'] for row in rows}}
            code = next((row.get('code') for row in rows if row.get('code')), None)
            with self.database.read() as tx:
                account_status = repository.status(tx, principal.athlete_id, account_id)
            with self.database.read() as tx:
                admission = dict(tx.connection.execute('SELECT * FROM ingest_runs WHERE account_id=? AND run_id=?', (account_id, run)).fetchone())
                activity_count = tx.connection.execute('SELECT COUNT(*) FROM ingest_run_activities WHERE account_id=? AND run_id=?', (account_id, run)).fetchone()[0]
            if status == 'budget_limited' and counts.get('succeeded', 0) > 0 and activity_count >= admission['activity_limit'] and admission['http_used'] < admission['http_limit'] and admission['bytes_used'] + admission['bytes_reserved'] + 65536 < admission['byte_limit'] and admission['deadline'] > self.runtime.clock():
                status, code = 'bounded_continuation', 'activity_batch_cap'
            if account_status['auth_state'] == 'paused':
                status, code = 'blocked_auth', code or 'source_authentication_required'
            elif account_status['source_state'] == 'permission_denied':
                status, code = 'blocked_auth', 'permission_denied'
            return {'status': status, 'run_id': run, 'details': rows, 'counts': counts, 'processed_count': counts.get('succeeded', 0), 'code': code, 'action_required': status not in {'details_processed', 'bounded_continuation'}, 'source_auth_state': account_status['auth_state']}
        result = self._effect(principal, 'details', 'source', factory, work, source['secret_ref'], min(policy.seconds, self.runtime.lease_ttl - 10))
        if result['status'] in {'details_processed', 'bounded_continuation'} and result['processed_count'] > 0:
            self._auto_enqueue(principal, 'details', account_id, result['run_id'])
        return result

    def review(self, principal, job_id):
        saved = self._config(principal)['payload']
        provider = saved.get('provider')
        if provider is None or self.transport_factory is None or not callable(self.provider_token_counter):
            raise StorageError('not_ready', {'reason': 'host_provider_configuration_required'})
        configuration = ProviderConfiguration(**provider['configuration'])
        repository = CoachingRepository(self.database)
        with self.database.read() as tx:
            job = repository.get_job(tx, principal.athlete_id, job_id)
        # The durable review worker also checks this before any reservation.
        if job['state'] in {'queued', 'retry_wait'} and job['deadline'] + 5 >= self.runtime.lease.expires_at:
            raise StorageError('not_ready', {'reason': 'workspace_lease_coverage'})
        def factory(secret, context):
            return CoachingProvider(configuration, secret=lambda: secret,
                transport=GuardedTransport(self.transport_factory('provider', provider, context), context),
                token_counter=self.provider_token_counter, clock=self.runtime.clock)
        def work(client, context):
            service = self.runtime.service_factory(self.database, context.lease)
            self.configure_service(service, principal)
            worker = ReviewWorker(self.database, repository, client, context.lease,
                receive_review=service.receive_review, prompt_builder=service.evidence_compiler.prompt, clock=self.runtime.clock)
            try:
                return worker.process(principal, job_id)
            finally:
                client.transport.close()
        return self._effect(principal, 'review', 'provider', factory, work, provider['secret_ref'], min(saved['review_seconds'], self.runtime.lease_ttl - 10))

    def elevation(self, principal, job_id):
        saved = self._config(principal)['payload']
        settings = saved.get('elevation')
        if settings is None or not settings.get('enabled', True) or self.elevation_transport_factory is None:
            raise StorageError('not_ready', {'reason': 'host_elevation_configuration_required'})
        def factory(secret, context):
            transport = self.elevation_transport_factory(secret, context)
            def guarded(locations, timeout, allow_redirects=False):
                context.check_active()
                return transport(locations, min(timeout, context.deadline - self.runtime.clock()), allow_redirects=False)
            guarded.close = getattr(transport, 'close', lambda: None)
            return guarded
        def work(transport, context):
            service = self.runtime.service_factory(self.database, context.lease)
            return RaceElevationWorker(service, transport=transport, clock=self.runtime.clock).process(principal, job_id)
        return self._effect(principal, 'elevation', 'elevation', factory, work, settings.get('secret_ref'), min(55, self.runtime.lease_ttl - 10))

    def render(self, principal):
        self.configuration.authorize(principal)
        def work(service):
            result = publish_next(self.database, service.lease, Path(self.database.path).parent / 'canonical-export')
            self._status(principal, 'render', 'completed', published=result is not None)
            return {'status': 'rendered' if result is not None else 'idle'}
        return self.runtime.command(work)

    def tick(self, principal):
        self.configuration.authorize(principal)
        config = self._config(principal)
        saved = config['payload']
        if saved.get('scheduler_host') != self.host_id:
            return {'status': 'not_designated_host', 'components': {}}
        now = datetime.fromtimestamp(self.runtime.clock(), ZoneInfo(saved['timezone']))
        scheduler = Principal(principal.installation_id, 'host-scheduler:' + self.host_id, principal.athlete_id, role='scheduler', autonomous_apply=saved.get('scheduled_apply', False))
        results = {}
        for component in ('sync', 'details', 'review', 'render'):
            entry = saved['schedules'].get(component)
            if not entry or not entry['enabled'] or now.time().replace(tzinfo=None) < local_time.fromisoformat(entry['time']):
                continue
            slot = digest([principal.athlete_id, component, now.date().isoformat(), entry['time'], config['revision']])
            with self.database.transaction(self.runtime.lease) as tx:
                if tx.get('host_schedule_slot', slot):
                    continue  # An interrupted admitted slot requires explicit recovery.
                tx.put('host_schedule_slot', slot, principal.athlete_id, {'component': component, 'local_date': now.date().isoformat(), 'state': 'running', 'host_id': self.host_id}, 0)
            try:
                if component == 'review':
                    def admit(service):
                        return service.execute('request_review', {'api_version': 1, 'request_id': 'schedule-' + slot, 'expected_revisions': {}, 'payload': {'question': saved.get('question', 'Review the saved training evidence and current plan')}}, scheduler)
                    admitted = self.runtime.command(admit)
                    result = self.review(scheduler, admitted['value']['job_id']) if admitted.get('ok') else admitted
                elif component == 'render':
                    result = self.render(scheduler)
                else:
                    source = saved.get('source')
                    if source is None:
                        raise StorageError('not_ready')
                    result = self.sync(scheduler, source['account_id'], recent=True) if component == 'sync' else self.details(scheduler, source['account_id'])
                if isinstance(result, dict):
                    state = 'failed' if result.get('ok') is False else result.get('status', result.get('state', 'completed'))
                else:
                    state = 'completed'
            except Exception as error:
                result = {'code': getattr(error, 'code', 'host_worker_failed')}
                state = 'failed'
            with self.database.transaction(self.runtime.lease) as tx:
                row = tx.get('host_schedule_slot', slot)
                tx.put('host_schedule_slot', slot, principal.athlete_id, dict(row['payload'], state=state, code=result.get('code', result.get('error_code')) if isinstance(result, dict) else None, action_required=state in {'failed', 'invalid_response', 'invalid', 'budget_limited', 'budget_exhausted', 'provider_result_unknown', 'blocked_auth', 'paused'}), row['revision'])
            results[component] = result
        return {'status': 'tick_complete', 'components': results}
