"""Pure private course exports. No device upload or native PacePro creation."""
from datetime import datetime
import hashlib
from race_exports import course_fit, course_gpx
from race_gpx import validate_route
from race_elevation import source_notes


def export_course(route, format, *, created_at=None, strategy=None, name=None):
    route = validate_route(route)
    if format == 'gpx':
        if strategy is not None:
            raise ValueError('GPX course export does not carry strategy timing.')
        payload = course_gpx(route, name=name)
        if isinstance(payload, str):
            payload = payload.encode('utf-8')
        media_type = 'application/gpx+xml'
    elif format == 'fit':
        if not isinstance(created_at, datetime) or created_at.tzinfo is None:
            raise ValueError('FIT export requires an explicit timezone-aware creation date.')
        if strategy is not None and (route['summary']['missing_elevation_points'] or route['summary']['discontinuities']):
            raise ValueError('Timed course export requires complete continuous course evidence.')
        payload = course_fit(route, name=name, strategy=strategy, created_at=created_at)
        media_type = 'application/vnd.ant.fit'
    else:
        raise ValueError('Supported course export formats are GPX and FIT.')
    return {'data': payload, 'sha256': hashlib.sha256(payload).hexdigest(),
            'size_bytes': len(payload), 'media_type': media_type,
            'route_hash': route['route_hash'], 'format': format,
            'timing': 'section-range-midpoint-estimate' if strategy is not None else 'untimed',
            'limitations': 'GPX/FIT course only. Estimated timing is a PacePro setup starter; native PacePro and device behavior are unverified.',
            'source_notes': source_notes(route)}
