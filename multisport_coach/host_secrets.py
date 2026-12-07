"""Explicit private credential custody; no credential reads through user APIs."""
import hashlib
import os
from pathlib import Path
import re
import tempfile
from .domain import Principal
from .storage import StorageError

SLOTS = frozenset({'provider.openai', 'provider.gemini', 'provider.anthropic', 'source.garmin', 'elevation'})
ENV_SLOTS = {'OPENAI_API_KEY': 'provider.openai', 'GEMINI_API_KEY': 'provider.gemini', 'ANTHROPIC_API_KEY': 'provider.anthropic', 'GARMIN_PERSONAL_API_KEY': 'source.garmin'}
_REFERENCE = re.compile(r'^secret:v1:([0-9a-f]{64}):(provider\.openai|provider\.gemini|provider\.anthropic|source\.garmin|elevation)$')


class PrivateSecretStore:
    def __init__(self, root, installation_id='local'):
        self.root, self.installation_id = Path(root).absolute(), installation_id

    @staticmethod
    def tenant_key(installation_id, athlete_id):
        return hashlib.sha256((installation_id + '\0' + athlete_id).encode()).hexdigest()

    def _authorize(self, principal, write=False):
        if not isinstance(principal, Principal) or principal.installation_id != self.installation_id or principal.role == 'mcp' or (write and principal.role != 'human'):
            raise StorageError('forbidden')

    def reference(self, principal, slot):
        self._authorize(principal)
        if slot not in SLOTS:
            raise StorageError('invalid_input')
        return 'secret:v1:' + self.tenant_key(principal.installation_id, principal.athlete_id) + ':' + slot

    def _path(self, reference):
        match = _REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
        if match is None:
            raise StorageError('invalid_input')
        path = self.root / match[1] / (hashlib.sha256(match[2].encode()).hexdigest() + '.secret')
        for part in (path, *path.parents):
            if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
                raise StorageError('secret_store_unavailable')
        return path

    @staticmethod
    def _sync_directory(directory):
        if os.name == 'posix':
            descriptor = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def write(self, principal, slot, value):
        self._authorize(principal, write=True)
        if not isinstance(value, str) or not 0 < len(value) <= 8192 or any(ord(char) < 33 or ord(char) > 126 for char in value):
            raise StorageError('invalid_input')
        reference = self.reference(principal, slot)
        path = self._path(reference)
        temporary = None
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.parent.mkdir(exist_ok=True, mode=0o700)
            self._path(reference)
            if os.name == 'posix':
                self.root.chmod(0o700)
                path.parent.chmod(0o700)
            descriptor, temporary = tempfile.mkstemp(prefix='.credential-', dir=path.parent)
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(value.encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            self._sync_directory(path.parent)
            self._sync_directory(self.root)
        except OSError:
            raise StorageError('secret_store_unavailable') from None
        finally:
            if temporary:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass
        return {'reference': reference, 'configured': True}

    def delete(self, principal, slot):
        self._authorize(principal, write=True)
        path = self._path(self.reference(principal, slot))
        try:
            path.unlink(missing_ok=True)
            if path.parent.exists():
                self._sync_directory(path.parent)
        except OSError:
            raise StorageError('secret_store_unavailable') from None
        return {'reference': self.reference(principal, slot), 'configured': False}

    def status(self, principal):
        self._authorize(principal)
        result = {}
        for slot in sorted(SLOTS):
            path = self._path(self.reference(principal, slot))
            try:
                present = path.is_file() and 0 < path.stat().st_size <= 8192
            except OSError:
                raise StorageError('secret_store_unavailable') from None
            result[slot] = {'configured': present}
        return result

    def resolve_for(self, principal, reference):
        self._authorize(principal)
        match = _REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
        if match is None or reference != self.reference(principal, match[2]):
            raise StorageError('forbidden')
        return self.resolve(reference)

    def resolve(self, reference):
        """Host dependency injection only; never expose this through HTTP/MCP."""
        path = self._path(reference)
        try:
            with path.open('rb') as stream:
                data = stream.read(8193)
            value = data.decode('ascii')
            if not value or len(data) > 8192 or any(ord(char) < 33 or ord(char) > 126 for char in value):
                raise ValueError()
        except (OSError, ValueError, UnicodeError):
            raise StorageError('secret_store_unavailable') from None
        return value

    def import_env(self, principal, path, *, allowed_names):
        """Explicit host-selected legacy file and exact allowlist; no discovery/expansion."""
        self._authorize(principal, write=True)
        if not isinstance(allowed_names, (tuple, list, set)) or not allowed_names or not set(allowed_names) <= set(ENV_SLOTS):
            raise StorageError('invalid_input')
        try:
            with Path(path).open('rb') as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError()
            lines = raw.decode('utf-8-sig').splitlines()
        except (OSError, ValueError, UnicodeError):
            raise StorageError('secret_store_unavailable') from None
        values = {}
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith('#') or '=' not in stripped:
                continue
            name, value = stripped.split('=', 1)
            name, value = name.strip(), value.strip()
            if name not in allowed_names:
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            if name in values:
                raise StorageError('invalid_input')
            values[name] = value
        # Validate all before publishing any selected legacy credential.
        if any(not value or len(value) > 8192 or any(ord(char) < 33 or ord(char) > 126 for char in value) for value in values.values()):
            raise StorageError('invalid_input')
        return {ENV_SLOTS[name]: self.write(principal, ENV_SLOTS[name], value) for name, value in values.items()}
