"""Provider-free M6 contracts; scenario mechanics extracted from the audited helper."""
from copy import deepcopy
import math
from .domain import fields, require, text

def _text(value, maximum, label, optional=False):
    if not isinstance(value, str) or len(value) > maximum or any((ord(c) < 32 and c not in '\n\t') or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise ValueError(label + ' must be bounded plain text.')
    value = value.strip()
    if not optional and not value:
        raise ValueError(label + ' is required.')
    return value


def _strings(value, maximum_items, maximum_chars, label, minimum=1):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum_items:
        raise ValueError(label + ' has an invalid number of items.')
    return [_text(item, maximum_chars, label) for item in value]


def _object(value, required, optional=()):
    if not isinstance(value, dict) or set(required) - set(value) or set(value) - set(required) - set(optional):
        raise ValueError('Race plan object has missing or unsupported fields.')


def _numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_race_plan(payload, route, evidence):
    _object(payload, ('summary', 'fitness', 'strategies'))
    advanced = evidence.get('mode', 'advanced') == 'advanced'
    summary = _text(payload['summary'], 6000 if advanced else 1600, 'Race summary')
    fitness = payload['fitness']
    _object(fitness, ('confidence', 'evidence', 'limitations'))
    if fitness['confidence'] not in ('low', 'moderate', 'high'):
        raise ValueError('Race-plan confidence must be low, moderate or high.')
    if not evidence['numeric_pacing_evidence_available'] and fitness['confidence'] != 'low':
        raise ValueError('Missing recent timed running evidence requires low confidence and effort-only guidance.')
    clean_fitness = {'confidence': fitness['confidence'],
                     'evidence': _strings(fitness['evidence'], 10 if advanced else 6, 600 if advanced else 350, 'Fitness evidence'),
                     'limitations': _strings(fitness['limitations'], 10 if advanced else 6, 600 if advanced else 350, 'Fitness limitations')}
    if not isinstance(payload['strategies'], list) or len(payload['strategies']) != 2:
        raise ValueError('Return one conservative and one conditional ambitious strategy.')
    expected = route['summary']['sections']
    strategies = []
    for index, raw in enumerate(payload['strategies']):
        _object(raw, ('id', 'title', 'rationale', 'conditions', 'pickup_after_m', 'sections'))
        identifier = ('conservative', 'ambitious')[index]
        if raw['id'] != identifier:
            raise ValueError('Race strategy order must be conservative, then ambitious.')
        pickup = raw['pickup_after_m']
        if identifier == 'conservative' and pickup is not None:
            raise ValueError('The conservative strategy must not require a pickup.')
        if identifier == 'ambitious' and (not _numeric(pickup) or not route['summary']['distance_m'] / 2 - .05 <= pickup < route['summary']['distance_m'] or not any(abs(pickup - section['start_m']) <= .05 for section in expected)):
            raise ValueError('The ambitious pickup checkpoint must be a course-section boundary in the second half.')
        clean = {'id': identifier, 'title': _text(raw['title'], 100, 'Strategy title'),
                 'rationale': _text(raw['rationale'], 2400 if advanced else 800, 'Strategy rationale'),
                 'conditions': _strings(raw['conditions'], 8 if advanced else 5, 600 if advanced else 300, 'Strategy conditions'),
                 'pickup_after_m': pickup, 'sections': []}
        if not isinstance(raw['sections'], list) or len(raw['sections']) != len(expected):
            raise ValueError('Each strategy must cover every course section exactly once.')
        for row, measured in zip(raw['sections'], expected):
            _object(row, ('section_id', 'seconds_low', 'seconds_high', 'effort', 'guidance'))
            if type(row['section_id']) is not int or row['section_id'] != measured['id']:
                raise ValueError('Race sections must follow course order.')
            low, high = row['seconds_low'], row['seconds_high']
            if low is None and high is None:
                pass
            elif not (_numeric(low) and _numeric(high) and 0 < low <= high <= 604800):
                raise ValueError('Section times must be positive ordered estimates or both unknown.')
            elif not evidence['numeric_pacing_evidence_available']:
                raise ValueError('Numeric pacing needs recent recorded distance and duration evidence; return effort-only sections.')
            clean['sections'].append({'section_id': measured['id'], 'seconds_low': low, 'seconds_high': high,
                                      'effort': _text(row['effort'], 300 if advanced else 150, 'Section effort'),
                                      'guidance': _text(row['guidance'], 1000 if advanced else 250, 'Section guidance')})
        timed = all(row['seconds_low'] is not None for row in clean['sections'])
        if timed:
            low = sum(row['seconds_low'] for row in clean['sections'])
            high = sum(row['seconds_high'] for row in clean['sections'])
            if high > 604800:
                raise ValueError('Estimated race duration exceeds the supported seven-day range.')
            clean['finish_seconds'] = {'low': round(low, 1), 'high': round(high, 1)}
        else:
            clean['finish_seconds'] = None
        strategies.append(clean)
    for measured, conservative, ambitious in zip(expected, strategies[0]['sections'], strategies[1]['sections']):
        if measured['start_m'] < strategies[1]['pickup_after_m'] - .05:
            if ambitious['seconds_low'] != conservative['seconds_low'] or ambitious['seconds_high'] != conservative['seconds_high']:
                raise ValueError('The ambitious strategy must match conservative timing until its pickup checkpoint.')
    return {'summary': summary, 'fitness': clean_fitness, 'strategies': strategies}



def normalize_strategy(data, *, summary=None, timed_evidence=False, mode="advanced"):
    required = {"event_id", "course_version_id", "plan_id", "chosen_scenario", "summary", "fitness", "strategies"}
    fields(data, required | {"source_snapshot_id", "source_attempt_id", "evidence_dependencies"}, required)
    for key in ("event_id", "course_version_id", "plan_id"):
        text(data[key], key, 128)
    require(data["chosen_scenario"] in {"conservative", "ambitious"}, "Invalid chosen scenario")
    payload = deepcopy({key: data[key] for key in ("summary", "fitness", "strategies")})
    # Derived finish estimates are recomputed, never authority from stored/client data.
    for scenario in payload.get("strategies", []):
        if isinstance(scenario, dict):
            scenario.pop("finish_seconds", None)
    if summary is None:
        require(isinstance(payload["strategies"], list) and len(payload["strategies"]) == 2, "Exactly two race scenarios required")
        require([row.get("id") for row in payload["strategies"]] == ["conservative", "ambitious"], "Conservative then conditional ambitious required")
        text(payload["summary"], "strategy summary", 6000)
        return dict(data, **payload)
    validated = validate_race_plan(payload, {"summary": summary}, {"numeric_pacing_evidence_available": timed_evidence, "mode": mode})
    return dict(data, **validated)


def running_timing_available(snapshot):
    """Only captured source-eligible recent running distance AND duration admit estimates."""
    for row in snapshot.get("optional", {}).get("activities", []):
        value = row["payload"]
        duration = next((value.get(key) for key in ("elapsed_duration_seconds", "duration_seconds", "elapsed_time_s") if value.get(key) is not None), None)
        if value.get("sport") == "running" and _numeric(value.get("distance_m")) and value["distance_m"] > 0 and _numeric(duration) and duration > 0:
            # Triathlon parent/legs must not become an additional independent predictor.
            if not value.get("parent_activity_id"):
                return True
    return False


def race_distance_evidence(event, summary):
    """Full-race timing needs distances within max(250 m, 5% event distance).

    This measurement tolerance never scales geometry or infers repeated laps.
    Unknown event distance blocks full-race estimates rather than implying equality.
    """
    distance = event.get('distance_m')
    course = summary.get('distance_m') if summary else None
    known = _numeric(distance) and distance > 0 and _numeric(course) and course > 0
    tolerance = max(250, distance * .05) if known else None
    compatible = known and abs(distance-course) <= tolerance
    return {'event_distance_m': distance, 'course_distance_m': course,
            'tolerance_m': tolerance, 'full_race_timing_available': bool(compatible),
            'limitation': None if compatible else 'Event distance is unknown or differs materially from uploaded course; effort-only guidance required. Do not infer loops or scale route geometry.'}
