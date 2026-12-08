"""Authenticated canonical HTTP transport. No arbitrary operation or tenant routes."""
from dataclasses import dataclass
import hmac
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import secrets
import socket
import threading
from http.client import LineTooLong
from urllib.parse import parse_qs, urlsplit
from .domain import Principal, DomainError

MAX_BODY = 131072
MAX_UPLOAD = 5 * 1024 * 1024
MAX_RESPONSE = 524288
MAX_HEADERS = 16384
MAX_TARGET = 8192


@dataclass(frozen=True)
class AuthSession:
    principal: Principal
    session_id: str
    csrf_token: str


class SessionAuthenticator:
    """One configured local athlete session; credentials never come from JSON."""
    def __init__(self, principal, *, token=None, csrf_token=None):
        if not isinstance(principal, Principal) or principal.role != 'human':
            raise ValueError('A configured human principal is required.')
        self.session = AuthSession(principal, token or secrets.token_urlsafe(32), csrf_token or secrets.token_urlsafe(32))

    def __call__(self, headers, peer):
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get('cookie', ''))
            token = cookie['coach_session'].value
        except (KeyError, ValueError):
            raise DomainError('unauthorized', 'Authentication required') from None
        if not hmac.compare_digest(token, self.session.session_id):
            raise DomainError('unauthorized', 'Authentication required')
        return self.session

    def cookie_header(self):
        return 'coach_session=' + self.session.session_id + '; HttpOnly; SameSite=Strict; Path=/'


class TrustedHAIngress:
    """Explicit known proxy peer, shared ingress secret and fixed HA user map."""
    def __init__(self, *, peers, token, users, csrf_tokens):
        self.peers = frozenset(str(ipaddress.ip_address(value)) for value in peers)
        if not self.peers or not isinstance(token, str) or len(token) < 32 or not users:
            raise ValueError('Explicit trusted ingress configuration required.')
        if set(users) != set(csrf_tokens) or any(not isinstance(p, Principal) or p.role != 'human' for p in users.values()):
            raise ValueError('Ingress user principals must be configured humans.')
        self.token, self.users, self.csrf_tokens = token, dict(users), dict(csrf_tokens)

    def allows_peer(self, peer):
        try:
            return str(ipaddress.ip_address(peer)) in self.peers
        except ValueError:
            return False

    def __call__(self, headers, peer):
        if not self.allows_peer(peer) or not hmac.compare_digest(headers.get('x-coach-ingress-token', ''), self.token):
            raise DomainError('unauthorized', 'Trusted ingress authentication required')
        user = headers.get('x-ha-user-id')
        if user not in self.users:
            raise DomainError('unauthorized', 'Trusted ingress authentication required')
        return AuthSession(self.users[user], 'ha:' + user, self.csrf_tokens[user])


_STATIC_ASSETS = {'/': 'index.html', '/index.html': 'index.html', '/app.js': 'app.js', '/styles.css': 'styles.css', '/course-map.js': 'course-map.js', '/leaflet/leaflet.js': 'leaflet/leaflet.js', '/leaflet/leaflet.css': 'leaflet/leaflet.css', '/leaflet/LICENSE': 'leaflet/LICENSE', '/leaflet/sources.json': 'leaflet/sources.json'}

_READS = {
    '/api/context': ('context', {'limit'}, {}),
    '/api/charts': ('list_charts', {'limit','cursor'}, {}),
    '/api/chart': ('evaluate_chart', {'chart_id'}, {}),
    '/api/readiness': ('coaching_readiness', set(), {}),
    '/api/plans': ('list', {'limit', 'cursor'}, {'kind': 'plan'}),
    '/api/sessions': ('list', {'limit', 'cursor'}, {'kind': 'session'}),
    '/api/reports': ('list', {'limit', 'cursor'}, {'kind': 'report'}),
    '/api/proposals': ('list', {'limit', 'cursor'}, {'kind': 'proposal'}),
    '/api/activities': ('list', {'limit', 'cursor'}, {'kind': 'activity'}),
    '/api/events': ('list', {'limit', 'cursor'}, {'kind': 'event'}),
    '/api/goals': ('list', {'limit', 'cursor'}, {'kind': 'goal'}),
    '/api/availability': ('list', {'limit', 'cursor'}, {'kind': 'availability'}),
    '/api/profiles': ('list', {'limit', 'cursor'}, {'kind': 'profile'}),
    '/api/proposal': ('get', {'entity_id'}, {'kind': 'proposal'}),
    '/api/session-review': ('session_review', {'session_id', 'history_cursor'}, {}),
    '/api/session-reviews': ('list_session_reviews', {'plan_id','from_date','through_date','limit','cursor'}, {}),
    '/api/report-history': ('report_history', {'report_id','limit','cursor'}, {}),
    '/api/activity-details': ('activity_details', {'identity','components'}, {}),
    '/api/training-comparison': ('training_comparison', {'spec'}, {}),
    '/api/race': ('race_workspace', {'event_id'}, {}),
    '/api/course-profile': ('course_profile', {'course_version_id','limit','cursor','include_geometry'}, {}),
    '/api/elevation-job': ('elevation_job', {'job_id'}, {}),
    '/api/coaching/health': ('coaching_health', set(), {}),
    '/api/coaching/readiness': ('coaching_readiness', set(), {}),
    '/api/coaching/job': ('coaching_job', {'job_id'}, {}),
    '/api/coaching/snapshot': ('coaching_snapshot', {'job_id'}, {}),
    '/api/source/job': ('get_ingest_job', {'job_id'}, {}),
    '/api/source/status': ('ingest_status', {'account_scope'}, {}),
}
_COMMANDS = {
    '/api/feedback': 'upsert', '/api/session/confirm': 'confirm_outcome',
    '/api/session/move': 'move_session', '/api/session/swap': 'swap_sessions',
    '/api/proposal/create': 'submit_proposal', '/api/proposal/apply': 'apply_proposal',
    '/api/proposal/reject': 'reject_proposal', '/api/coaching/request': 'request_review',
    '/api/race/import': 'import_course', '/api/race/request-elevation': 'request_elevation',
    '/api/chart/save': 'save_chart',
}
for _kind in ('profile','availability','goal','event','plan','session'):
    _COMMANDS['/api/settings/' + _kind] = 'upsert'
_JOBS = {'/api/source/sync': ('sync', {'account_id'}), '/api/source/details': ('details', {'account_id'}),
         '/api/coaching/run': ('review', {'job_id'}), '/api/race/enrich': ('elevation', {'job_id'})}
_JSON_PARAMETERS = {'limit','cursor','history_cursor','identity','components','spec','include_geometry','weeks','days'}


def _json(data):
    def duplicate(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON key')
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=duplicate, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))


def _error(code):
    return {'ok': False, 'status': code, 'error': {'code': code, 'message': 'Request rejected'}}


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    body: bytes
    headers: dict


class HTTPRouter:
    def __init__(self, runtime, authenticate, *, origins, jobs=None, secret_store=None, mcp_token=None, mcp_principal=None, mcp_token_resolver=None):
        if not origins or any(urlsplit(origin).scheme not in ('http','https') or urlsplit(origin).path not in ('','/') for origin in origins):
            raise ValueError('Explicit browser origins required.')
        self.runtime, self.authenticate, self.jobs = runtime, authenticate, jobs
        self.secret_store = secret_store
        if (mcp_token is not None or mcp_token_resolver is not None) != (mcp_principal is not None):
            raise ValueError('Bridge principal and credential must be configured together.')
        if mcp_token_resolver is not None and (not callable(mcp_token_resolver) or mcp_token is not None):
            raise ValueError('Use one dedicated connector credential source.')
        if mcp_principal is not None and not isinstance(mcp_principal,Principal):
            raise ValueError('Fixed bridge principal required.')
        if mcp_token is not None and (not isinstance(mcp_token,str) or len(mcp_token)<32 or not isinstance(mcp_principal,Principal)):
            raise ValueError('Dedicated bridge credential and fixed principal required.')
        from dataclasses import replace
        if mcp_token is not None and isinstance(authenticate, SessionAuthenticator) and hmac.compare_digest(mcp_token, authenticate.session.session_id):
            raise ValueError('Browser and connector credentials must be separate.')
        self.mcp_token = mcp_token
        self.mcp_token_resolver = mcp_token_resolver
        self.mcp_principal = replace(mcp_principal,role='mcp',autonomous_apply=False) if mcp_principal else None
        self.origins = frozenset(origin.rstrip('/') for origin in origins)

    def _response(self, value, status=200):
        # Service rejects malformed evidence; transport never forwards exception text.
        body = json.dumps(value, allow_nan=False, separators=(',', ':')).encode()
        if len(body) > MAX_RESPONSE:
            return self._response(_error('response_too_large'), 413)
        return HTTPResponse(status, body, {'Content-Type':'application/json; charset=utf-8',
            'Cache-Control':'no-store', 'X-Content-Type-Options':'nosniff', 'Content-Security-Policy':"default-src 'none'; frame-ancestors 'self'"})

    def handle(self, method, target, headers, body=b'', *, peer='127.0.0.1'):
        try:
            if len(target) > MAX_TARGET or len(headers) > 64 or sum(len(str(k))+len(str(v)) for k,v in headers.items()) > MAX_HEADERS:
                return self._response(_error('request_too_large'), 413)
            headers = {str(k).lower(): str(v) for k,v in headers.items()}
            try:
                local = ipaddress.ip_address(peer).is_loopback
            except ValueError:
                local = False
            ingress = isinstance(self.authenticate, TrustedHAIngress)
            if not local and not (ingress and self.authenticate.allows_peer(peer)):
                return self._response(_error('forbidden'), 403)
            if (not ingress and any(k in headers for k in ('forwarded','x-forwarded-for','x-ha-user-id','x-coach-ingress-token'))):
                return self._response(_error('forbidden'),403)
            if headers.get('host') not in {urlsplit(origin).netloc for origin in self.origins}:
                return self._response(_error('forbidden'),403)
            if urlsplit(target).path == '/coach-chat/v2':
                if method != 'POST':
                    return self._response(_error('method_not_allowed'), 405)
                try:
                    bridge_token = self.mcp_token_resolver() if self.mcp_token_resolver is not None else self.mcp_token
                except Exception:
                    bridge_token = None
                if (not isinstance(bridge_token,str) or not 32 <= len(bridge_token) <= 256 or any(ord(c)<33 or ord(c)>126 for c in bridge_token)
                    or headers.get('cookie') or headers.get('origin')
                    or (isinstance(self.authenticate,SessionAuthenticator) and hmac.compare_digest(bridge_token,self.authenticate.session.session_id))
                    or not hmac.compare_digest(headers.get('authorization',''), 'Bearer ' + bridge_token)):
                    return self._response(_error('unauthorized'), 401)
                if headers.get('content-type','').split(';')[0] != 'application/json' or not isinstance(body,bytes) or not 0 < len(body) <= MAX_BODY:
                    return self._response(_error('invalid_input'),400)
                if urlsplit(target).query:
                    return self._response(_error('invalid_input'),400)
                from .canonical_relay import dispatch_bridge
                return self._response(dispatch_bridge(self.runtime,self.mcp_principal,_json(body)))
            if not ingress and any(k in headers for k in ('forwarded','x-forwarded-for','x-ha-user-id','x-coach-ingress-token')):
                return self._response(_error('forbidden'), 403)
            allowed_hosts = {urlsplit(origin).netloc for origin in self.origins}
            if headers.get('host') not in allowed_hosts:
                return self._response(_error('forbidden'), 403)
            origin = headers.get('origin')
            if origin is not None and origin.rstrip('/') not in self.origins:
                return self._response(_error('forbidden'), 403)
            if method == 'GET' and target in _STATIC_ASSETS:
                from importlib.resources import files
                asset = _STATIC_ASSETS[target]
                data = files('multisport_coach').joinpath('web_assets', asset).read_bytes()
                content_type = ('text/javascript; charset=utf-8' if asset.endswith('.js') else 'text/css; charset=utf-8' if asset.endswith('.css') else 'text/html; charset=utf-8' if asset=='index.html' else 'application/json' if asset.endswith('.json') else 'text/plain; charset=utf-8')
                asset_headers = {'Content-Type':content_type, 'Cache-Control':'no-store',
                    'X-Content-Type-Options':'nosniff', 'Content-Security-Policy':
                    "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; connect-src 'self'; img-src 'self' data: https://tile.openstreetmap.org; base-uri 'none'; form-action 'self'; frame-ancestors 'self' " + ' '.join(sorted(self.origins))}
                if (asset == 'index.html' and isinstance(self.authenticate, SessionAuthenticator) and local
                    and headers.get('sec-fetch-site', 'none') in ('none','same-origin')
                    and headers.get('sec-fetch-mode', 'navigate') == 'navigate'
                    and headers.get('sec-fetch-dest', 'document') == 'document'):
                    asset_headers['Set-Cookie'] = self.authenticate.cookie_header()
                return HTTPResponse(200, data, asset_headers)
            session = self.authenticate(headers, peer)
            if not isinstance(session, AuthSession) or session.principal.role != 'human':
                return self._response(_error('unauthorized'), 401)
            parts = urlsplit(target)
            if parts.scheme or parts.netloc or parts.fragment or '%' in parts.path:
                return self._response(_error('invalid_input'), 400)
            path = parts.path
            origin = headers.get('origin')
            if origin is not None and origin.rstrip('/') not in self.origins:
                return self._response(_error('forbidden'), 403)
            if method == 'GET':
                if body:
                    return self._response(_error('invalid_input'), 400)
                raw = parse_qs(parts.query, keep_blank_values=True, max_num_fields=20)
                if any(len(value) != 1 for value in raw.values()):
                    return self._response(_error('invalid_input'), 400)
                params = {key: _json(value[0]) if key in _JSON_PARAMETERS else value[0] for key,value in raw.items()}
                if path == '/api/dashboard' and set(params) <= {'from_date','through_date'}:
                    from .host_views import dashboard
                    return self._response(self.runtime.query(lambda svc: dashboard(svc,session.principal,**params)))
                if path == '/api/course-geometry' and set(params) == {'course_version_id'}:
                    from .host_views import course_geometry
                    return self._response(self.runtime.query(lambda svc: course_geometry(svc,session.principal,**params)))
                if path == '/api/course-outline' and set(params) == {'course_version_id'}:
                    from .host_views import course_outline
                    return self._response(self.runtime.query(lambda svc: course_outline(svc,session.principal,**params)))
                if path == '/api/download' and {'format'} <= set(params) <= {'format','plan_id'}:
                    from .canonical_exports import export_download
                    result=self.runtime.query(lambda svc: export_download(svc,session.principal,**params))
                    return HTTPResponse(200,result['data'],{'Content-Type':result['media_type'],'Cache-Control':'no-store','Content-Disposition':'attachment; filename="'+result['filename']+'"','X-Content-Type-Options':'nosniff'})
                if path == '/api/workout-fit' and set(params)=={'session_id'}:
                    from .canonical_exports import workout_fit
                    result=self.runtime.query(lambda svc: workout_fit(svc,session.principal,**params))
                    return HTTPResponse(200,result['data'],{'Content-Type':result['media_type'],'Cache-Control':'no-store','Content-Disposition':'attachment; filename="'+result['filename']+'"','X-Content-Type-Options':'nosniff'})
                if path == '/api/activities' and set(params) <= {'limit','cursor','days'}:
                    from .host_queries import recent_activities
                    return self._response(self.runtime.query(lambda svc: recent_activities(svc,session.principal,**params)))
                if path == '/api/weekly-summary' and set(params) <= {'weeks'}:
                    from .host_queries import weekly_summary
                    return self._response(self.runtime.query(lambda svc: weekly_summary(svc, session.principal, **params)))
                if path == '/api/host/job' and set(params) == {'job_id'} and self.jobs is not None:
                    return self._response(self.jobs.get_host_job(session.principal, params['job_id']))
                if path == '/api/host/settings' and not params and self.jobs is not None:
                    return self._response(self.jobs.settings(session.principal))
                if path == '/api/host/status' and not params and self.jobs is not None:
                    return self._response(self.jobs.status(session.principal))
                if path == '/api/settings/credentials' and not params and self.secret_store is not None:
                    return self._response({'ok':True, 'value':self.secret_store.status(session.principal)})
                if path == '/api/session' and not params:
                    return self._response({'ok':True,'csrf_token':session.csrf_token})
                if path == '/api/course-download' and set(params) == {'artifact_id'}:
                    result = self.runtime.query(lambda svc: svc.download_course_artifact(session.principal, params['artifact_id']))
                    return HTTPResponse(200, result['data'], {'Content-Type':result['media_type'], 'Cache-Control':'no-store', 'X-Content-Type-Options':'nosniff', 'Content-Disposition':'attachment'})
                if path not in _READS:
                    return self._response(_error('not_found'), 404)
                operation, allowed, fixed = _READS[path]
                if set(params) - allowed:
                    return self._response(_error('invalid_input'), 400)
                value = self.runtime.query(lambda svc: svc.query(operation, session.principal, **fixed, **params))
                return self._response(value)
            if method != 'POST':
                return self._response(_error('method_not_allowed'), 405)
            if parts.query:
                return self._response(_error('invalid_input'), 400)
            if origin is None or not hmac.compare_digest(headers.get('x-csrf-token',''), session.csrf_token):
                return self._response(_error('forbidden'), 403)
            limit = MAX_UPLOAD if path == '/api/race/upload' else MAX_BODY
            if not isinstance(body, bytes) or not 0 < len(body) <= limit:
                return self._response(_error('request_too_large'), 413)
            if path == '/api/race/upload':
                if headers.get('content-type','').split(';')[0] not in ('application/gpx+xml','application/octet-stream'):
                    return self._response(_error('invalid_input'), 415)
                return self._response(self.runtime.command(lambda svc: svc.upload_course(session.principal, body)))
            if headers.get('content-type','').split(';')[0] != 'application/json':
                return self._response(_error('invalid_input'), 415)
            data = _json(body)
            if not isinstance(data, dict):
                return self._response(_error('invalid_input'), 400)
            if path == '/api/setup':
                from .host_setup import save_setup
                return self._response(self.runtime.command(lambda svc: save_setup(svc,session.principal,data)))
            if path == '/api/settings/credential' and self.secret_store is not None and set(data) == {'slot','value'}:
                return self._response({'ok':True, 'value':self.secret_store.write(session.principal, data['slot'], data['value'])})
            if path == '/api/settings/credential/delete' and self.secret_store is not None and set(data) == {'slot'}:
                return self._response({'ok':True, 'value':self.secret_store.delete(session.principal, data['slot'])})
            if path == '/api/provider/connect' and self.jobs is not None and self.secret_store is not None:
                if (set(data) != {'configuration', 'mode', 'expected_revision'} or not isinstance(data['configuration'], dict)
                    or not isinstance(data['mode'], str) or data['mode'] not in {'advanced', 'low_token'}
                    or type(data['expected_revision']) is not int or data['expected_revision'] < 0):
                    return self._response(_error('invalid_input'), 400)
                from .coaching_provider import ProviderConfiguration
                configuration = ProviderConfiguration(**data['configuration'])
                slot = 'provider.' + configuration.provider
                if not self.secret_store.status(session.principal)[slot]['configured']:
                    return self._response({'ok': False, 'status': 'not_ready', 'error': {
                        'code': 'provider_credential_required',
                        'message': 'No saved key for the selected provider. Add its API key in Connections.'}}, 409)
                # Derive this human tenant's selected slot without resolving a key.
                # Configuration saving enforces its provider binding and revision.
                reference = self.secret_store.reference(session.principal, slot)
                saved = self.jobs.configure(session.principal, {'provider': {
                    'configuration': data['configuration'], 'secret_ref': reference},
                    'mode': data['mode']}, data['expected_revision'])
                return self._response({'ok': True, 'value': {'provider': configuration.provider,
                    'configured': True, 'revision': saved['revision']}})
            if path == '/api/source/connect' and self.jobs is not None and set(data) <= {'region','account_id','start_date','end_date','expected_revision','confirm_rotation'}:
                return self._response(self.jobs.connect_source(session.principal, **data))
            if path == '/api/settings/source-bind' and self.jobs is not None and set(data) == {'account_id'}:
                return self._response(self.jobs.bind_source(session.principal, **data))
            if path == '/api/settings/budget' and self.jobs is not None and {'daily_limit','run_limit'} <= set(data) <= {'daily_limit','run_limit','max_attempts','expected_revision'}:
                return self._response(self.jobs.configure_budget(session.principal, **data))
            if path == '/api/settings/extra-credit' and self.jobs is not None and set(data) == {'utc_day','amount','reason','request_id'}:
                return self._response(self.jobs.grant_extra(session.principal, **data))
            if path == '/api/host/configure' and self.jobs is not None and set(data) == {'value','expected_revision'}:
                return self._response(self.jobs.configure(session.principal, **data))
            if path == '/api/host/render' and self.jobs is not None and set(data) == {'request_id'}:
                return self._response(self.jobs.enqueue(session.principal, 'render', data['request_id']), 202)
            if path in _COMMANDS:
                operation = _COMMANDS[path]
                if operation == 'upsert':
                    kind = data.get('payload',{}).get('kind')
                    allowed_kinds = {'report','outcome'} if path == '/api/feedback' else {path.rsplit('/',1)[-1]}
                    if kind not in allowed_kinds:
                        return self._response(_error('forbidden'), 403)
                lookup_missing_elevation = True
                if operation == 'import_course':
                    data = dict(data)
                    lookup_missing_elevation = data.pop('lookup_missing_elevation', True)
                    if type(lookup_missing_elevation) is not bool:
                        return self._response(_error('invalid_input'), 400)
                result = self.runtime.command(lambda svc: svc.execute(operation, data, session.principal))
                if operation == 'import_course' and result.get('ok') and lookup_missing_elevation and self.jobs is not None:
                    elevation_job = result.get('value', {}).get('elevation_job')
                    if isinstance(elevation_job, dict) and elevation_job.get('job_id'):
                        # The import has committed. A separate durable admission may
                        # fail without turning its successful receipt into a failure.
                        result = dict(result, value=dict(result['value']))
                        try:
                            admitted = self.jobs.enqueue_course_elevation(session.principal, elevation_job['job_id'])
                            if admitted is not None:
                                result['value']['elevation_host_job'] = admitted
                        except Exception as error:
                            code = getattr(error, 'code', 'unavailable')
                            if code not in {'busy', 'not_ready', 'forbidden'}:
                                code = 'unavailable'
                            result['value']['elevation_admission'] = {'state': 'not_queued', 'code': code}
                return self._response(result)
            if path == '/api/race/export' and {'course_version_id'} <= set(data) <= {'course_version_id','format','strategy_id'}:
                return self._response(self.runtime.command(lambda svc: svc.export_course(session.principal, **data)))
            if path in _JOBS and self.jobs is not None:
                name, required = _JOBS[path]
                if set(data) != required | {'request_id'}:
                    return self._response(_error('invalid_input'), 400)
                target_id = data[next(iter(required))]
                return self._response(self.jobs.enqueue(session.principal, name, data['request_id'], target_id), 202)
            return self._response(_error('not_found'), 404)
        except Exception as exc:
            code = getattr(exc, 'code', 'invalid_input' if isinstance(exc, (ValueError,TypeError,KeyError,UnicodeError)) else 'unavailable')
            if code not in {'invalid_input','not_found','forbidden','unauthorized','not_ready','busy','stale_revision','idempotency_conflict','unsupported_version','artifact_corrupt'}:
                code = 'unavailable'
            return self._response(_error(code), 401 if code == 'unauthorized' else 403 if code == 'forbidden' else 400 if code == 'invalid_input' else 404 if code == 'not_found' else 409)



class PrivateLANBridge:
    """Dedicated protocol-v2 listener with an explicit private peer network list."""
    def __init__(self, runtime, *, origins, principal, peer_networks, token=None, token_resolver=None):
        from dataclasses import replace
        private = tuple(ipaddress.ip_network(value) for value in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','127.0.0.0/8','::1/128','fc00::/7'))
        self.networks = tuple(ipaddress.ip_network(value, strict=True) for value in peer_networks)
        if not self.networks or len(self.networks)>32 or any(not any(network.version==scope.version and network.subnet_of(scope) for scope in private) for network in self.networks):
            raise ValueError('Configure bounded explicit private LAN peer networks.')
        self.authenticate = None  # This adapter never authenticates a browser session.
        self.router = HTTPRouter(runtime, SessionAuthenticator(replace(principal,role='human')), origins=origins,
            mcp_token=token, mcp_principal=principal, mcp_token_resolver=token_resolver)

    def _response(self, *args, **kwargs):
        return self.router._response(*args, **kwargs)

    def handle(self, method, target, headers, body=b'', *, peer='127.0.0.1'):
        try:
            address=ipaddress.ip_address(peer)
            allowed=any(address.version==network.version and address in network for network in self.networks)
        except ValueError:
            allowed=False
        if not allowed:
            return self._response(_error('forbidden'),403)
        if method!='POST' or target!='/coach-chat/v2':
            return self._response(_error('not_found'),404)
        lowered={str(key).lower() for key in headers}
        if lowered & {'cookie','origin','forwarded','x-forwarded-for','x-forwarded-host','x-forwarded-proto','x-ha-user-id','x-coach-ingress-token'}:
            return self._response(_error('forbidden'),403)
        # The validated private peer is admitted solely to the authenticated bridge.
        return self.router.handle(method,target,headers,body,peer='127.0.0.1')


def make_http_server(router, *, host='127.0.0.1', port=0):
    """Explicit local launch seam; caller owns serve_forever/shutdown lifecycle."""
    if not isinstance(router, PrivateLANBridge) and not isinstance(router.authenticate, TrustedHAIngress) and not ipaddress.ip_address(host).is_loopback:
        raise ValueError('Standalone HTTP binding must be loopback.')
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)
            def expire():
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self._expiry = threading.Timer(10, expire)
            self._expiry.daemon = True
            self._expiry.start()
        def finish(self):
            self._expiry.cancel()
            super().finish()
        def send_error(self, code, message=None, explain=None):
            result = router._response(_error('invalid_input'), code)
            self.send_response(result.status)
            for key,value in result.headers.items():
                self.send_header(key,value)
            self.send_header('Content-Length', str(len(result.body)))
            self.end_headers()
            self.wfile.write(result.body)
            self.close_connection = True
        def parse_request(self):
            if len(self.raw_requestline) > MAX_TARGET + 32:
                self.send_error(414)
                return False
            original = self.rfile
            class LimitedHeaders:
                total = 0
                count = 0
                def readline(inner, size=-1):
                    line = original.readline(min(size if size > 0 else MAX_HEADERS + 1, MAX_HEADERS + 1))
                    inner.total += len(line)
                    inner.count += 1
                    if inner.total > MAX_HEADERS or inner.count > 65:
                        raise LineTooLong('bounded header')
                    return line
            self.rfile = LimitedHeaders()
            try:
                return super().parse_request()
            finally:
                self.rfile = original
        server_version = 'Coach'
        sys_version = ''
        def log_message(self, *args):
            pass  # Neither GPS, payloads, tokens nor URLs enter general logs.
        def _handle(self):
            self.connection.settimeout(10)
            if len(self.path) > MAX_TARGET or len(self.headers) > 64 or sum(len(k)+len(v) for k,v in self.headers.items()) > MAX_HEADERS:
                result = router._response(_error('request_too_large'), 413)
            elif self.headers.get('Transfer-Encoding') or len({key.lower() for key in self.headers}) != len(self.headers):
                result = router._response(_error('invalid_input'), 400)
            else:
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    limit = MAX_UPLOAD if self.path == '/api/race/upload' else MAX_BODY
                    if size < 0 or size > limit or (self.command == 'GET' and size):
                        raise ValueError('Invalid content size')
                    body = self.rfile.read(size)
                    if len(body) != size:
                        raise ValueError('Truncated request')
                    self._expiry.cancel()  # Parse/body deadline ends before durable host admission.
                    result = router.handle(self.command, self.path, dict(self.headers), body, peer=self.client_address[0])
                except (ValueError, OSError):
                    result = router._response(_error('invalid_input'), 400)
            self.send_response(result.status)
            for key,value in result.headers.items():
                self.send_header(key,value)
            self.send_header('Content-Length', str(len(result.body)))
            self.end_headers()
            self.wfile.write(result.body)
        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
