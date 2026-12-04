"""Bounded private content-addressed blobs; callers never provide filesystem paths."""
import hashlib
import os
from pathlib import Path
import re
import tempfile
from .database import StorageError

MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
_HASH = re.compile(r'^[0-9a-f]{64}$')

class PrivateArtifactStore:
    def __init__(self, root):
        self.root = Path(root).absolute()

    @staticmethod
    def tenant_key(athlete_id):
        if not isinstance(athlete_id, str) or not athlete_id or len(athlete_id) > 512:
            raise StorageError('invalid_input')
        return hashlib.sha256(athlete_id.encode('utf-8')).hexdigest()

    def _path(self, athlete_id, sha256):
        if not isinstance(sha256, str) or not _HASH.fullmatch(sha256):
            raise StorageError('invalid_input')
        path = self.root / self.tenant_key(athlete_id) / sha256[:2] / sha256
        # Do not traverse links/junctions, including root ancestors.
        for part in (path, *path.parents):
            if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
                raise StorageError('artifact_unavailable')
        return path

    def put(self, athlete_id, data, media_type='application/octet-stream'):
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_ARTIFACT_BYTES or not isinstance(media_type, str) or not 0 < len(media_type) <= 128:
            raise StorageError('invalid_input')
        sha = hashlib.sha256(data).hexdigest()
        path = self._path(athlete_id, sha)
        if path.exists():
            self.read(athlete_id, sha)
        else:
            # The host owns ancestors above root; all store directories are private.
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            for directory in (self.root, self.root / self.tenant_key(athlete_id), path.parent):
                directory.mkdir(exist_ok=True, mode=0o700)
                if os.name == 'posix':
                    directory.chmod(0o700)
            self._path(athlete_id, sha)
            fd, temporary = tempfile.mkstemp(prefix='.stage-', dir=path.parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                # Exclusive link prevents overwrite of an existing immutable blob.
                try:
                    os.link(temporary, path)
                    if os.name == 'posix':
                        # Windows has no portable directory-fsync API; its host
                        # filesystem durability policy applies there.
                        for directory in (path.parent, path.parent.parent, self.root, self.root.parent):
                            directory_fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                            try:
                                os.fsync(directory_fd)
                            finally:
                                os.close(directory_fd)
                except FileExistsError:
                    self.read(athlete_id, sha)
            finally:
                Path(temporary).unlink(missing_ok=True)
        self.read(athlete_id, sha)
        return {'sha256': sha, 'size_bytes': len(data), 'media_type': media_type}

    def read(self, athlete_id, sha256):
        path = self._path(athlete_id, sha256)
        try:
            with path.open('rb') as stream:
                data = stream.read(MAX_ARTIFACT_BYTES + 1)
        except OSError as error:
            raise StorageError('artifact_unavailable') from error
        if not data or len(data) > MAX_ARTIFACT_BYTES or hashlib.sha256(data).hexdigest() != sha256:
            raise StorageError('artifact_corrupt')
        return data

    def verify(self, athlete_id, sha256):
        data = self.read(athlete_id, sha256)
        return {'sha256': sha256, 'size_bytes': len(data)}
