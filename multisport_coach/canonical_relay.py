"""Fixed canonical MCP private bridge. Never opens a workspace or writer DB."""
import ipaddress
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
from dataclasses import replace
from .domain import Principal, DomainError
from .host_transport import MAX_BODY, MAX_RESPONSE

QUERY_FIELDS = {
    'recent_activities': {'limit','cursor','days'},
    'context': {'limit'}, 'list': {'kind','limit','cursor'}, 'get': {'kind','entity_id'},
    'activity_details': {'identity','components'}, 'session_review': {'session_id','history_cursor'},
    'list_session_reviews': {'plan_id','limit','cursor'}, 'report_history': {'report_id','limit','cursor'},
    'race_workspace': {'event_id'}, 'course_profile': {'course_version_id','limit','cursor','include_geometry'},
    'coaching_health': set(), 'coaching_job': {'job_id'}, 'coaching_readiness': set(),
    'weekly_summary': {'weeks'}, 'training_comparison': {'spec'},
    'list_charts': {'limit','cursor'}, 'evaluate_chart': {'chart_id'},
}
KINDS = {'profile','availability','goal','event','plan','session','report','outcome','chart','proposal','activity'}
AUTO_APPLY_CAPABILITY = 'mcp_scoped_auto_apply_v1'
COMMANDS = {'upsert','confirm_outcome','move_session','swap_sessions','submit_proposal','save_chart'}


def dispatch_bridge(runtime, principal, data):
    if not isinstance(principal, Principal) or principal.role != 'mcp':
        raise DomainError('forbidden', 'Dedicated MCP principal required')
    if not isinstance(data, dict) or not {'kind','operation','data'} <= set(data) or set(data) - {'kind','operation','data','client_capabilities'}:
        raise DomainError('invalid_input', 'Bounded canonical bridge request required')
    operation, payload = data['operation'], data['data']
    capabilities = data.get('client_capabilities', [])
    if capabilities not in ([], [AUTO_APPLY_CAPABILITY]) or ('client_capabilities' in data and (data['kind'] != 'command' or operation != 'submit_proposal')):
        raise DomainError('invalid_input', 'Unsupported client capability')
    if data['kind']=='protocol' and operation=='negotiate':
        if payload!={'version':2}:
            raise DomainError('unsupported_version','Canonical bridge protocol v2 is required')
        def read_policy(service):
            with service.database.read() as tx:
                return service.mcp_approval_policy(tx, principal)
        policy = runtime.query(read_policy)
        return {'ok':True,'protocol':'canonical-coach','protocol_version':2,'command_api_version':1,
            'authority':'mcp_saved_evidence_and_scoped_proposals','human_apply_required':not policy['enabled'],
            'human_apply_required_for_other_changes':True, 'mcp_approval_policy':policy,
            'supported_client_capabilities':[AUTO_APPLY_CAPABILITY]}
    if data['kind'] == 'query':
        if operation not in QUERY_FIELDS or not isinstance(payload, dict) or set(payload) - QUERY_FIELDS[operation]:
            raise DomainError('forbidden', 'Saved query is unavailable')
        if operation in {'list','get'} and payload.get('kind') not in KINDS:
            raise DomainError('forbidden', 'Saved query is unavailable')
        if payload.get('include_geometry', False) is not False:
            raise DomainError('forbidden', 'Course coordinates are private to the human host')
        if operation == 'recent_activities':
            from .host_queries import recent_activities
            return runtime.query(lambda svc: recent_activities(svc,principal,**payload))
        if operation == 'weekly_summary':
            from .host_queries import weekly_summary
            return runtime.query(lambda svc: weekly_summary(svc, principal, **payload))
        return runtime.query(lambda svc: svc.query(operation, principal, **payload))
    if data['kind'] != 'command' or operation not in COMMANDS:
        raise DomainError('forbidden', 'MCP requires human application')
    if not isinstance(payload, dict) or set(payload) != {'api_version','request_id','expected_revisions','payload'}:
        raise DomainError('invalid_input', 'Canonical command envelope required')
    if operation == 'upsert' and (not isinstance(payload.get('payload'),dict) or payload['payload'].get('kind') not in {'report','outcome'}):
        raise DomainError('forbidden', 'Only explicit athlete feedback can be saved')
    def command(service):
        previous = getattr(service, 'mcp_auto_apply_capable', False)
        service.mcp_auto_apply_capable = AUTO_APPLY_CAPABILITY in capabilities
        try:
            return service.execute(operation, payload, principal)
        finally:
            service.mcp_auto_apply_capable = previous
    return runtime.command(command)


class CanonicalRelay:
    """Dedicated bearer credential, fixed origin, bounded private protocol v2."""
    def __init__(self, url, token, *, allow_private_http=False, session=None, clock=time.monotonic):
        import requests
        parts = urlsplit(url)
        if (parts.scheme not in {'http','https'} or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or parts.path not in ('','/')):
            raise ValueError('Configure a fixed bridge origin without path or credentials.')
        if parts.scheme == 'http':
            try:
                address = ipaddress.ip_address(parts.hostname)
            except ValueError:
                raise ValueError('HTTP bridge requires a configured literal address.') from None
            if not address.is_loopback and not (allow_private_http and address.is_private):
                raise ValueError('Private HTTP must be explicitly enabled.')
        if not isinstance(token,str) or not 32 <= len(token) <= 256 or any(ord(c)<33 or ord(c)>126 for c in token):
            raise ValueError('A dedicated bridge token is required.')
        self.url, self.token, self.clock = url.rstrip('/') + '/coach-chat/v2', token, clock
        self.session = session or requests.Session()
        self.session.trust_env = False

    def _call(self, kind, operation, data):
        request = {'kind':kind,'operation':operation,'data':data}
        if kind == 'command' and operation == 'submit_proposal' and getattr(self, 'auto_apply_capable_host', False):
            request['client_capabilities'] = [AUTO_APPLY_CAPABILITY]
        body = json.dumps(request,allow_nan=False,separators=(',',':')).encode()
        if len(body) > MAX_BODY:
            raise DomainError('invalid_input','Bridge request exceeds byte bound')
        try:
            deadline = self.clock() + 10
            with self.session.post(self.url,data=body,headers={'Authorization':'Bearer '+self.token,
                'Content-Type':'application/json','Accept':'application/json'},timeout=(5,10),allow_redirects=False,stream=True) as response:
                if response.status_code in (404,405):
                    raise DomainError('unsupported_version','Canonical v2 bridge is unavailable. Update and enable the canonical host, then use coach-mcp-v2; legacy coach-mcp uses protocol 1.')
                if response.status_code in (401,403):
                    raise DomainError('unauthorized','The canonical bridge rejected its dedicated connector credential.')
                if response.status_code != 200 or response.headers.get('Content-Encoding','identity').lower() not in ('','identity'):
                    raise ValueError('Bridge unavailable')
                raw=bytearray()
                for block in response.iter_content(4096):
                    raw.extend(block)
                    if len(raw)>MAX_RESPONSE or self.clock()>=deadline:
                        raise ValueError('Bridge response exceeds bound')
                result=json.loads(raw)
            if not isinstance(result,dict) or type(result.get('ok')) is not bool:
                raise ValueError('Bridge response is invalid')
            return result
        except DomainError:
            raise
        except Exception:
            raise DomainError('unavailable','Canonical bridge could not complete the request') from None

    def check_protocol(self):
        value=self._call('protocol','negotiate',{'version':2})
        if value.get('protocol')!='canonical-coach' or value.get('protocol_version')!=2:
            raise DomainError('unsupported_version','Expected canonical protocol v2; keep the legacy connector until the host migration is complete.')
        self.auto_apply_capable_host = AUTO_APPLY_CAPABILITY in value.get('supported_client_capabilities', [])
        return value

    def canonical_query(self, operation, parameters):
        if operation not in QUERY_FIELDS:
            raise DomainError('forbidden','Saved query is unavailable')
        return self._call('query',operation,parameters)

    def canonical_command(self, operation, envelope):
        if operation not in COMMANDS:
            raise DomainError('forbidden','MCP requires human application')
        return self._call('command',operation,envelope)

    def close(self):
        self.session.close()
