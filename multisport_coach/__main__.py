"""Explicit canonical standalone host: python -m multisport_coach init|serve."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import signal
import threading
from .coaching_provider import TokenEstimate
from .domain import Principal, DomainError
from .host_jobs import HostJobs
from .host_runtime import HostRuntime, initialize_workspace
from .host_secrets import PrivateSecretStore, ENV_SLOTS
from .host_transport import HTTPRouter, SessionAuthenticator, make_http_server
from .profile_contracts import new_profile
from .storage import Database, StorageError, canonical
from .storage.coaching_repository import CoachingRepository


def requests_transport(kind, settings, context):
    """Lazy one-attempt session; no environment proxy/auth or eager HTTP."""
    context.check_active()
    import requests
    session = requests.Session()
    session.trust_env = False
    session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
    session.mount('http://', requests.adapters.HTTPAdapter(max_retries=0))
    return session


class _ElevationResponse:
    def __init__(self, response, context):
        self.response, self.context = response, context
        self.status, self.headers = response.status_code, response.headers
    def read(self, size):
        self.context.check_active()
        return self.response.raw.read(size, decode_content=True)
    def close(self):
        self.response.close()


class _ElevationTransport:
    def __init__(self, secret, context):
        self.context = context
        self.session = requests_transport('elevation', {}, context)
    def __call__(self, locations, timeout, allow_redirects=False):
        self.context.check_active()
        from race_elevation import ENDPOINT
        response = self.session.request('GET', ENDPOINT,
            params={'latitude': ','.join(str(point['lat']) for point in locations), 'longitude': ','.join(str(point['lon']) for point in locations)},
            timeout=min(timeout, self.context.deadline - self.context.runtime.clock()), allow_redirects=False, stream=True)
        return _ElevationResponse(response, self.context)
    def close(self):
        self.session.close()


def provider_token_bound(payload):
    # This is a labelled conservative bound, never an exact model tokenizer.
    return TokenEstimate(len(canonical(payload).encode('utf-8')) + 1024, 'serialized_utf8_byte_upper_bound', '1', 'conservative_upper_bound')


def parser():
    result = argparse.ArgumentParser(prog='python -m multisport_coach')
    sub = result.add_subparsers(dest='operation', required=True)
    for name in ('init', 'serve', 'review', 'activate', 'activation-recover', 'credentials-import'):
        command = sub.add_parser(name)
        command.add_argument('--database', required=True, type=Path)
        command.add_argument('--installation-id', default='local')
        command.add_argument('--athlete-id', default='local-athlete')
    init = sub.choices['init']
    init.add_argument('--timezone', default='UTC')
    init.add_argument('--daily-limit', type=int, default=3)
    init.add_argument('--run-limit', type=int, default=3)
    serve = sub.choices['serve']
    serve.add_argument('--host-id', default='standalone')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8765)
    serve.add_argument('--readonly', action='store_true')
    serve.add_argument('--mcp-token-file', type=Path)
    for name in ('backup', 'migrate', 'restore'):
        sub.add_parser(name)
    backup = sub.choices['backup']
    backup.add_argument('--source-database', required=True, type=Path)
    backup.add_argument('--destination', required=True, type=Path)
    backup.add_argument('--required-file', action='append', default=[])
    backup.add_argument('--source-stopped', action='store_true')
    backup.add_argument('--include-private-secrets', action='store_true')
    for name in ('migrate', 'restore'):
        sub.choices[name].add_argument('--bundle', required=True, type=Path)
        sub.choices[name].add_argument('--destination', required=True, type=Path)
    migrate = sub.choices['migrate']
    migrate.add_argument('--athlete-id', default='local-athlete')
    migrate.add_argument('--installation-id', default='local')
    migrate.add_argument('--legacy-settings-file', type=Path)
    activate = sub.choices['activate']
    activate.add_argument('--checkpoint', required=True)
    activate.add_argument('--decisions-file', required=True, type=Path)
    activate.add_argument('--old-scheduler-disabled', action='store_true')
    activate.add_argument('--mode', choices=['advanced', 'low_token'])
    activate.add_argument('--selected-plan-id')
    sub.choices['activation-recover'].add_argument('--receipt-hash', required=True)
    credentials = sub.choices['credentials-import']
    credentials.add_argument('--file', required=True, type=Path)
    credentials.add_argument('--allow-name', action='append', required=True, choices=sorted(ENV_SLOTS))
    return result


def initialize(args):
    """New workspace only; opening never guesses upgrades or migrates legacy data."""
    if args.database.exists():
        raise StorageError('conflict', {'reason': 'workspace_already_exists'})
    if type(args.daily_limit) is not int or type(args.run_limit) is not int or min(args.daily_limit, args.run_limit) < 0:
        raise StorageError('invalid_input')
    database = Database(args.database, installation_id=args.installation_id)
    profile = new_profile(args.timezone)
    initialize_workspace(database)
    principal = Principal(args.installation_id, 'standalone-setup', args.athlete_id)
    with HostRuntime(database) as runtime:
        def setup(service):
            with database.transaction(service.lease) as tx:
                tx.put('profile', 'profile-' + args.athlete_id, principal.athlete_id, profile, 0)
                CoachingRepository(database).configure_policy(tx, daily_limit=args.daily_limit, run_limit=args.run_limit, actor=principal.actor_id)
        runtime.command(setup)
    return {'status': 'initialized', 'mode': 'advanced', 'external_calls_made': False}


def source_action_notice(notice):
    """Only fixed host-generated source action fields reach the terminal."""
    print(json.dumps({'component': notice['component'], 'code': notice['code'],
        'message': 'Input required: check/update Garmin key in Connections'}), file=sys.stderr, flush=True)


@contextmanager
def _graceful_sigterm():
    """Unwind the host lifecycle on service-manager termination.

    shutdown() cannot run in the serve_forever thread. Raising the same control
    exception as Ctrl-C lets the existing server/worker/runtime cleanup run.
    Embedded callers outside the main thread retain their own signal policy.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)
    def terminate(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def serve(args):
    with _graceful_sigterm():
        _serve(args)


def _serve(args):
    database = Database(args.database, installation_id=args.installation_id)
    principal = Principal(args.installation_id, 'standalone-human', args.athlete_id)
    secret_store = PrivateSecretStore(args.database.parent / 'private-secrets', installation_id=args.installation_id)
    token = None
    if args.mcp_token_file is not None:
        try:
            with args.mcp_token_file.open('r', encoding='ascii') as stream:
                token = stream.read(257).strip()
        except (OSError, UnicodeError):
            raise StorageError('invalid_input') from None
        if not 32 <= len(token) <= 256:
            raise StorageError('invalid_input')
    with HostRuntime(database, readonly=args.readonly, secret_resolver=secret_store.resolve) as runtime:
        jobs = HostJobs(runtime, host_id=args.host_id, transport_factory=requests_transport,
            elevation_transport_factory=_ElevationTransport, provider_token_counter=provider_token_bound,
            status_sink=source_action_notice,
            evidence_token_counter=lambda value: len(value.encode('utf-8')), estimator_version='utf8_byte_upper_bound_v1')
        auth = SessionAuthenticator(principal)
        if not 1 <= args.port <= 65535:
            raise StorageError('invalid_input')
        origin = 'http://' + ('[' + args.host + ']' if ':' in args.host else args.host) + ':' + str(args.port)
        router = HTTPRouter(runtime, auth, origins={origin}, jobs=jobs, secret_store=None if args.readonly else secret_store,
            mcp_token=token, mcp_principal=Principal(args.installation_id, 'standalone-mcp', args.athlete_id, role='mcp') if token else None)
        server = make_http_server(router, host=args.host, port=args.port)
        server.service_actions = runtime.raise_if_failed
        worker = None
        try:
            if not args.readonly:
                worker = jobs.start_worker()
            print(json.dumps({'status': 'serving', 'url': origin, 'readonly': args.readonly}), flush=True)
            server.serve_forever(poll_interval=.25)
        finally:
            server.server_close()
            runtime._stop.set()
            if worker is not None:
                worker.join(timeout=6)


def migration_command(args):
    from .production_migration import (create_preservation, import_preservation, restore_preservation,
        migration_review, activate_migration, complete_activation, _read_json)
    if args.operation == 'backup':
        selected = list(args.required_file)
        if args.include_private_secrets:
            private = args.source_database.parent / 'private-secrets'
            if private.exists():
                selected.extend(path.relative_to(args.source_database.parent).as_posix() for path in private.rglob('*.secret') if path.is_file())
        return create_preservation(args.source_database, args.destination, required_files=selected, source_quiesced=args.source_stopped)
    if args.operation == 'migrate':
        settings = _read_json(args.legacy_settings_file, 65536) if args.legacy_settings_file else None
        return import_preservation(args.bundle, args.destination, athlete_id=args.athlete_id, installation_id=args.installation_id, legacy_settings=settings)
    if args.operation == 'restore':
        return restore_preservation(args.bundle, args.destination)
    database = Database(args.database, installation_id=args.installation_id)
    principal = Principal(args.installation_id, 'standalone-migration-reviewer', args.athlete_id)
    if args.operation == 'review':
        return migration_review(database, principal)
    with database.owner('standalone-reviewed-migration', ttl=1800) as lease:
        if args.operation == 'activate':
            decisions = _read_json(args.decisions_file, 1024 * 1024)
            return activate_migration(database, lease, principal, checkpoint=args.checkpoint, decisions=decisions, old_scheduler_disabled=args.old_scheduler_disabled, mode=args.mode, selected_plan_id=args.selected_plan_id)
        if args.operation == 'activation-recover':
            return complete_activation(database, lease, principal, receipt_hash=args.receipt_hash)
        if args.operation == 'credentials-import':
            store = PrivateSecretStore(args.database.parent / 'private-secrets', installation_id=args.installation_id)
            return store.import_env(principal, args.file, allowed_names=args.allow_name)
    raise StorageError('invalid_input')


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.operation == 'init':
            print(json.dumps(initialize(args)), flush=True)
        elif args.operation == 'serve':
            serve(args)
        else:
            print(json.dumps(migration_command(args)), flush=True)
        return 0
    except KeyboardInterrupt:
        return 0
    except (StorageError, DomainError, ValueError, OSError):
        # Paths, credentials and adapter exception text never enter console logs.
        print(json.dumps({'ok': False, 'code': 'host_start_failed'}), file=sys.stderr, flush=True)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
