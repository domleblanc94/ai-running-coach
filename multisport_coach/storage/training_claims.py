"""Canonical resource claims; immutable detail versions never partition ownership."""
from copy import deepcopy
import json
import math
from .database import StorageError, canonical


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _owned(tx, athlete_id, kind, entity_id, revision=None):
    current = tx.get(kind, entity_id)
    if not current or current['athlete_id'] != athlete_id:
        raise StorageError('not_found')
    if revision is None:
        return current
    row = tx.connection.execute('SELECT payload FROM revisions WHERE kind=? AND id=? AND revision=?', (kind, entity_id, revision)).fetchone()
    if not row:
        raise StorageError('not_found')
    return dict(current, revision=revision, payload=json.loads(row['payload']))


def _range(link):
    value = link.get('resource_bounds') or link.get('elapsed_range')
    return (value['start_seconds'], value['end_seconds']) if value is not None else None


def link_scope(link):
    """Absent/null and integer/float wire forms describe the same explicit scope."""
    value = {key: link[key] for key in ('activity_id', 'role', 'exclusive')}
    for key in ('detail_set_id', 'source_session_index'):
        if link.get(key) is not None:
            value[key] = link[key]
    if link.get('elapsed_range') is not None:
        value['elapsed_range'] = {key: float(link['elapsed_range'][key]) for key in ('start_seconds','end_seconds')}
    if link.get('allocation') is not None:
        value['allocation'] = {'fraction': float(link['allocation']['fraction'])}
    return canonical(value)


def capture_link(tx, athlete_id, link, previous=None, refresh=False):
    from ..training_contracts import normalize_link
    link = normalize_link(link)
    activity = _owned(tx, athlete_id, 'activity', link['activity_id'])
    if previous is not None and not refresh and link_scope(link) == link_scope(previous):
        _owned(tx, athlete_id, 'activity', link['activity_id'], previous['activity_revision'])
        return deepcopy(previous)
    explicit_range = link.get('elapsed_range') is not None
    link['explicit_range_selected'] = explicit_range
    link['activity_revision'] = activity['revision']
    detail_id = link.get('detail_set_id')
    if link['role'] == 'whole':
        current = tx.connection.execute('SELECT c.detail_set_id FROM current_detail_sets c JOIN detail_sets d USING(detail_set_id) JOIN ingest_accounts a ON a.account_id=d.account_id WHERE c.activity_id=? AND a.athlete_id=?', (link['activity_id'], athlete_id)).fetchone()
        link['captured_detail_set_id'] = current['detail_set_id'] if current else None
    if detail_id is not None:
        detail = tx.connection.execute('SELECT d.* FROM detail_sets d JOIN ingest_accounts a USING(account_id) WHERE d.detail_set_id=? AND d.activity_id=? AND a.athlete_id=?', (detail_id, link['activity_id'], athlete_id)).fetchone()
        if not detail:
            raise StorageError('not_found')
        link['activity_revision'] = detail['activity_revision']
        _owned(tx, athlete_id, 'activity', link['activity_id'], detail['activity_revision'])
        metadata = json.loads(detail['metadata'])
        source_index = link.get('source_session_index')
        if source_index is not None:
            matches = [row for row in metadata.get('relationships', []) if row.get('source_session_index') == source_index and row.get('kind') in {'leg', 'transition', 'parent'}]
            bounded = [row for row in matches if _number(row.get('start_elapsed_seconds')) and _number(row.get('end_elapsed_seconds')) and row['end_elapsed_seconds'] > row['start_elapsed_seconds'] and row.get('availability') == 'available']
            if len(bounded) != 1:
                raise StorageError('invalid_input', {'reason': 'component_bounds_unknown'})
            bounds = bounded[0]
            start, end = bounds['start_elapsed_seconds'], bounds['end_elapsed_seconds']
            requested = _range(link)
            if requested is not None and not start <= requested[0] < requested[1] <= end:
                raise StorageError('invalid_input', {'reason': 'range_outside_component'})
            link['resource_bounds'] = deepcopy(link.get('elapsed_range') or {'start_seconds': start, 'end_seconds': end})
        if _range(link) is not None and source_index is None:
            bounds = tx.connection.execute('SELECT MIN(elapsed_seconds),MAX(elapsed_seconds) FROM detail_samples WHERE detail_set_id=?', (detail_id,)).fetchone()
            parents = [row for row in metadata.get('relationships', []) if row.get('kind') == 'parent' and row.get('availability') == 'available' and _number(row.get('start_elapsed_seconds')) and _number(row.get('end_elapsed_seconds')) and row['end_elapsed_seconds'] > row['start_elapsed_seconds']]
            start_bound, end_bound = (parents[0]['start_elapsed_seconds'], parents[0]['end_elapsed_seconds']) if len(parents) == 1 else (bounds[0], bounds[1])
            if start_bound is None or end_bound is None or end_bound <= start_bound:
                raise StorageError('invalid_input', {'reason': 'range_coverage_unknown'})
            start, end = _range(link)
            if not start_bound <= start < end <= end_bound:
                raise StorageError('invalid_input', {'reason': 'range_outside_recording'})
            link['resource_bounds'] = deepcopy(link['elapsed_range'])
    if link['role'] == 'component' and _range(link) is None:
        raise StorageError('invalid_input', {'reason': 'component_bounds_unknown'})
    if link.get('allocation') is not None:
        fraction = link['allocation']['fraction']
        if link['role'] != 'shared' or not _number(fraction) or not 0 < fraction <= 1:
            raise StorageError('invalid_input')
        link['allocation_basis'] = 'athlete_declared_fraction'
    elif link['role'] == 'shared' and not explicit_range:
        link['allocation_basis'] = 'unallocated_intent_association'
    return link


def _scope(tx, activities):
    sql = "WITH RECURSIVE related(id) AS (SELECT value FROM json_each(?) UNION SELECT r.child_id FROM activity_relationships r JOIN related x ON r.parent_id=x.id UNION SELECT r.parent_id FROM activity_relationships r JOIN related x ON r.child_id=x.id LIMIT 2001) SELECT id FROM related"
    resources = [row['id'] for row in tx.connection.execute(sql, (canonical(sorted(activities)),))]
    if len(resources) > 2000:
        raise StorageError('not_ready', {'reason': 'claim_resource_scope_too_large'})
    placeholders = ','.join('?' for _ in resources)
    rows = list(tx.connection.execute('SELECT parent_id,child_id,role FROM activity_relationships WHERE parent_id IN (' + placeholders + ') AND child_id IN (' + placeholders + ') LIMIT 10001', resources + resources)) if resources else []
    if len(rows) > 10000:
        raise StorageError('not_ready', {'reason': 'claim_relationship_scope_too_large'})
    forward, backward = {}, {}
    for row in rows:
        edges = [(row['parent_id'], row['child_id'])]
        if row['role'] == 'equivalent':
            edges.append((row['child_id'], row['parent_id']))
        for parent, child in edges:
            forward.setdefault(parent, set()).add(child)
            backward.setdefault(child, set()).add(parent)
    def walk(graph, start):
        seen, pending = {start}, [start]
        while pending:
            node = pending.pop()
            for child in graph.get(node, ()):
                if child not in seen:
                    seen.add(child)
                    pending.append(child)
        return seen
    related = {activity: walk(forward, activity) | walk(backward, activity) for activity in activities}
    return resources, related


def _overlap(first, second):
    a, b = _range(first), _range(second)
    return a is None or b is None or max(a[0], b[0]) < min(a[1], b[1])


def _allocated(link):
    return link.get('allocation') is not None or link.get('explicit_range_selected', link.get('elapsed_range') is not None) or link['role'] == 'component'


def validate_claims(tx, athlete_id, session_id, links):
    if not links:
        return
    resources, related = _scope(tx, {link['activity_id'] for link in links})
    rows = list(tx.connection.execute('SELECT payload FROM training_active_claims WHERE athlete_id=? AND session_id!=? AND activity_id IN (' + ','.join('?' for _ in resources) + ') LIMIT 5001', [athlete_id, session_id] + resources))
    if len(rows) > 5000:
        raise StorageError('not_ready', {'reason': 'claim_scope_too_large'})
    existing = [json.loads(row['payload']) for row in rows]
    prior = list(existing)
    for link in links:
        total = link.get('allocation', {}).get('fraction', 1 if _allocated(link) else 0)
        for other in prior:
            if other['activity_id'] not in related[link['activity_id']]:
                continue
            same = link['activity_id'] == other['activity_id']
            overlap = _overlap(link, other) if same else True
            if not overlap:
                continue
            if link['exclusive'] or other['exclusive']:
                raise StorageError('invalid_input', {'reason': 'recording_already_exclusively_claimed'})
            if not _allocated(link) or not _allocated(other):
                continue  # Explicit unknown associations contribute no session total.
            if not same or _range(link) != _range(other):
                raise StorageError('invalid_input', {'reason': 'incompatible_shared_allocation_scope'})
            total += other.get('allocation', {}).get('fraction', 1 if _allocated(other) else 0)
        if total > 1 + 1e-12:
            raise StorageError('invalid_input', {'reason': 'shared_allocation_exceeds_recording'})
        prior.append(deepcopy(link))
