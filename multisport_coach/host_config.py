"""Explicit secret-free host settings and durable component/scheduler projections."""
from copy import deepcopy
from datetime import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .coaching_provider import ProviderConfiguration
from .domain import Principal
from .storage import StorageError, digest

_COMPONENTS = {'sync', 'details', 'review', 'render'}

def _text(value, maximum=256):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise StorageError('invalid_input')


def validate_configuration(value):
    if not isinstance(value, dict) or set(value) - {'timezone', 'mode', 'scheduler_host', 'schedules', 'provider', 'source', 'elevation', 'question', 'review_seconds', 'scheduled_apply', 'mcp_auto_apply', 'scheduled_mode'}:
        raise StorageError('invalid_input')
    result = deepcopy(value)
    result.setdefault('timezone', 'UTC')
    result.setdefault('mode', 'advanced')
    result.setdefault('schedules', {})
    result.setdefault('review_seconds', 55)
    result.setdefault('scheduled_apply', False)
    result.setdefault('mcp_auto_apply', False)
    result.setdefault('scheduled_mode', None)
    if type(result['mcp_auto_apply']) is not bool or result['scheduled_mode'] not in {None, 'advanced', 'low_token'}:
        raise StorageError('invalid_input')
    if type(result['scheduled_apply']) is not bool:
        raise StorageError('invalid_input')
    try:
        ZoneInfo(result['timezone'])
    except (TypeError, ValueError, ZoneInfoNotFoundError) as error:
        raise StorageError('invalid_input') from error
    if result['mode'] not in {'advanced', 'low_token'} or type(result['review_seconds']) is not int or not 1 <= result['review_seconds'] <= 300:
        raise StorageError('invalid_input')
    if result.get('scheduler_host') is not None:
        _text(result['scheduler_host'])
    if not isinstance(result['schedules'], dict) or set(result['schedules']) - _COMPONENTS:
        raise StorageError('invalid_input')
    for entry in result['schedules'].values():
        if not isinstance(entry, dict) or set(entry) != {'enabled', 'time'} or type(entry['enabled']) is not bool:
            raise StorageError('invalid_input')
        try:
            parsed = time.fromisoformat(entry['time'])
            if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
                raise ValueError()
        except (TypeError, ValueError) as error:
            raise StorageError('invalid_input') from error
    provider = result.get('provider')
    if provider is not None:
        if not isinstance(provider, dict) or set(provider) != {'configuration', 'secret_ref'}:
            raise StorageError('invalid_input')
        _text(provider['secret_ref'])
        try:
            ProviderConfiguration(**provider['configuration'])
        except (ValueError, TypeError) as error:
            raise StorageError('invalid_input') from error
    source = result.get('source')
    if source is not None:
        if not isinstance(source, dict) or set(source) - {'account_id', 'secret_ref', 'region', 'binding_fingerprint', 'base_url', 'start_date', 'end_date', 'policy', 'recent_days', 'history_start', 'history_end', 'auto_batches_per_day', 'auto_cadence_seconds'} or not {'account_id', 'secret_ref', 'region', 'binding_fingerprint', 'base_url', 'start_date', 'end_date'} <= set(source):
            raise StorageError('invalid_input')
        for field in ('account_id', 'secret_ref', 'binding_fingerprint', 'base_url'):
            _text(source[field])
        from garmin_personal_api import BASE_URLS
        if source['region'] not in BASE_URLS or source['base_url'] != BASE_URLS[source['region']]:
            raise StorageError('invalid_input')
        from datetime import date
        try:
            if type(source.get('auto_batches_per_day', 4)) is not int or not 1 <= source.get('auto_batches_per_day', 4) <= 12 or type(source.get('auto_cadence_seconds', 900)) is not int or not 60 <= source.get('auto_cadence_seconds', 900) <= 86400:
                raise ValueError()
            if type(source.get('recent_days', 7)) is not int or not 1 <= source.get('recent_days', 7) <= 90:
                raise ValueError()
            if source.get('history_start') is not None and date.fromisoformat(source['history_start']) > date.fromisoformat(source.get('history_end', source['end_date'])):
                raise ValueError()
            if date.fromisoformat(source['start_date']) > date.fromisoformat(source['end_date']):
                raise ValueError()
            from .ingestion.worker import SourcePolicy
            policy = SourcePolicy(**source.get('policy', {}))
            if any(type(getattr(policy, field)) is not int or getattr(policy, field) <= 0 for field in SourcePolicy.__dataclass_fields__) or policy.seconds > 300 or policy.http_requests > 100 or policy.activities > 100 or policy.discovery_pages > 10 or policy.bytes > 100 * 1024 * 1024:
                raise ValueError()
        except (ValueError, TypeError) as error:
            raise StorageError('invalid_input') from error
    elevation = result.get('elevation')
    if elevation is not None:
        if not isinstance(elevation, dict) or set(elevation) - {'secret_ref', 'enabled'} or type(elevation.get('enabled', True)) is not bool:
            raise StorageError('invalid_input')
        if elevation.get('secret_ref') is not None:
            _text(elevation['secret_ref'])
    if result.get('question') is not None:
        _text(result['question'], 4000)
    return result


class HostConfiguration:
    def __init__(self, database):
        self.database = database

    def _id(self, athlete_id, suffix='config'):
        return 'host-' + digest([self.database.installation_id, athlete_id, suffix])[:40]

    def authorize(self, principal, *, human=False):
        if not isinstance(principal, Principal) or principal.installation_id != self.database.installation_id or (human and principal.role != 'human') or principal.role == 'mcp':
            raise StorageError('forbidden')

    def get(self, tx, principal):
        self.authorize(principal)
        item = tx.get('host_configuration', self._id(principal.athlete_id))
        if item:
            self.validate_references(principal, item['payload'])
        return item

    def save(self, tx, principal, value, expected_revision):
        self.authorize(principal, human=True)
        old = self.get(tx, principal)
        # Opening/updating settings never resets an existing saved mode.
        merged = dict(old['payload'] if old else {}, **value) if isinstance(value, dict) else value
        data = validate_configuration(merged)
        self.validate_references(principal, data)
        record = tx.put('host_configuration', self._id(principal.athlete_id), principal.athlete_id, data, expected_revision)
        return record

    def validate_references(self, principal, data):
        from .host_secrets import PrivateSecretStore
        tenant = PrivateSecretStore.tenant_key(principal.installation_id, principal.athlete_id)
        for section, slot in (('provider', None), ('source', 'source.garmin'), ('elevation', 'elevation')):
            settings = data.get(section)
            if settings and settings.get('secret_ref', '').startswith('secret:'):
                selected_slot = slot or ('provider.' + settings['configuration']['provider'])
                if settings['secret_ref'] != 'secret:v1:' + tenant + ':' + selected_slot:
                    raise StorageError('forbidden')

    def status(self, tx, principal):
        self.authorize(principal)
        return {component: (item['payload'] if (item := tx.get('host_job_status', self._id(principal.athlete_id, component))) else {'state': 'never_run'}) for component in ('sync', 'details', 'review', 'render', 'elevation')}

    def record_status(self, tx, principal, component, value):
        self.authorize(principal)
        if component not in _COMPONENTS | {'elevation'}:
            raise StorageError('invalid_input')
        entity_id = self._id(principal.athlete_id, component)
        old = tx.get('host_job_status', entity_id)
        return tx.put('host_job_status', entity_id, principal.athlete_id, value, old['revision'] if old else 0)
