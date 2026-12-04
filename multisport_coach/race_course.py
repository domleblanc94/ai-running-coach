"""Private course computation: no storage, network, model or legacy runner."""
import copy
import json
from race_gpx import parse_gpx, validate_route

PARSER_VERSION = 'gpx-v1'
MEASUREMENT_VERSION = 'distance-segments-smoothed-height-v1'


def parse_course(data, *, name='', sport='running'):
    return parse_gpx(data, name=name, sport=sport)


def course_summary(route):
    """Bounded model-safe measurements. Never include coordinates or preview."""
    route = validate_route(route)
    return {**copy.deepcopy(route['summary']), 'parser_version': PARSER_VERSION,
            'measurement_version': MEASUREMENT_VERSION}


def normalized_course_bytes(route):
    return json.dumps(validate_route(route), sort_keys=True, separators=(',', ':'),
                      allow_nan=False, ensure_ascii=False).encode('utf-8')
