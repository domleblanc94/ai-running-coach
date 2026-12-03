"""Explicit athlete history and head CAS; no auth grant, model or provider I/O."""
from contextlib import contextmanager
from copy import deepcopy
import json
import uuid
from .database import StorageError, canonical, digest
from .training_claims import capture_link, validate_claims, link_scope, _owned


@contextmanager
def _atomic(tx):
    name = 'training_' + uuid.uuid4().hex
    tx.connection.execute('SAVEPOINT ' + name)
    try:
        yield
        tx.connection.execute('RELEASE ' + name)
    except BaseException:
        tx.connection.execute('ROLLBACK TO ' + name)
        tx.connection.execute('RELEASE ' + name)
        raise


def _limit(limit, maximum=200):
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise StorageError('invalid_input')


class TrainingRepository:
    def __init__(self, database):
        self.database = database

    def intent(self, tx, athlete_id, session_id, revision=None):
        record = _owned(tx, athlete_id, 'session', session_id, revision)
        return {'session_id': session_id, 'revision': record['revision'], 'payload': record['payload'], 'content_hash': digest(record['payload'])}

    def _intent(self, tx, athlete_id, session_id, value):
        if value is None:
            return None
        if not isinstance(value, dict) or set(value) != {'session_id', 'revision', 'payload', 'content_hash'} or value['session_id'] != session_id or type(value['revision']) is not int:
            raise StorageError('invalid_input', {'reason': 'invalid_intent_reference'})
        expected = self.intent(tx, athlete_id, session_id, value['revision'])
        if canonical(value) != canonical(expected):
            raise StorageError('invalid_input', {'reason': 'intent_revision_mismatch'})
        return expected

    def _event(self, tx, row, head_revision=None):
        if row is None:
            return None
        result = json.loads(row['payload'])
        result.update({'id': row['event_id'], 'canonical_revision': row['canonical_revision'], 'head_revision': head_revision if head_revision is not None else row['event_sequence'], 'legacy': bool(row['legacy'])})
        result.setdefault('session_id', row['session_id'])
        result['links'] = [json.loads(link['payload']) for link in tx.connection.execute('SELECT payload FROM training_outcome_links WHERE event_id=? ORDER BY ordinal', (row['event_id'],))]
        for intent in tx.connection.execute('SELECT * FROM training_outcome_intents WHERE event_id=?', (row['event_id'],)):
            key = {'event': 'intent_at_event'}.get(intent['label'], intent['label'] + '_intent')
            result[key] = {'session_id': intent['session_id'], 'revision': intent['session_revision'], 'payload': json.loads(intent['payload']), 'content_hash': intent['content_hash']}
        for name in ('original_intent', 'confirmation_intent', 'before_intent', 'after_intent', 'intent_at_event'):
            result.setdefault(name, None)
        return result

    def effective(self, tx, athlete_id, session_id):
        _owned(tx, athlete_id, 'session', session_id)
        row = tx.connection.execute('SELECT e.*,h.revision AS head_revision FROM training_outcome_heads h JOIN training_outcome_events e USING(event_id) WHERE h.athlete_id=? AND h.session_id=?', (athlete_id, session_id)).fetchone()
        return self._event(tx, row, row['head_revision']) if row else None

    def append(self, tx, athlete_id, event_id, payload, expected_outcome_id):
        from ..training_contracts import COMPLETIONS, DISPOSITIONS
        with _atomic(tx):
            data = deepcopy(payload)
            session_id = data['session_id']
            _owned(tx, athlete_id, 'session', session_id)
            if data.get('completion') not in COMPLETIONS or data.get('disposition') not in DISPOSITIONS or not isinstance(data.get('links'), list) or len(data['links']) > 20:
                raise StorageError('invalid_input')
            if tx.get('outcome', event_id) is not None:
                raise StorageError('idempotency_conflict')
            current = self.effective(tx, athlete_id, session_id)
            if self.has_reconciliation_issues(tx, athlete_id, session_id=session_id):
                raise StorageError('not_ready', {'reason': 'training_reconciliation_required'})
            current_id = current['id'] if current else None
            if current_id != expected_outcome_id or data.get('supersedes_id') != current_id:
                raise StorageError('stale_revision', {'current_outcome_id': current_id})
            if current is None and tx.connection.execute('SELECT 1 FROM training_outcome_events WHERE athlete_id=? AND session_id=? LIMIT 1', (athlete_id, session_id)).fetchone():
                raise StorageError('not_ready', {'reason': 'ambiguous_legacy_outcome_chain'})
            if data['completion'] in {'unconfirmed', 'skipped'} and data['links']:
                raise StorageError('invalid_input')
            reports = data.get('report_ids', [])
            if not isinstance(reports, list) or len(reports) > 100 or len(set(reports)) != len(reports) or (data['completion'] == 'skipped' and not reports):
                raise StorageError('invalid_input')
            for report_id in reports:
                report = _owned(tx, athlete_id, 'report', report_id)
                if report['payload'].get('session_id') not in (None, session_id):
                    raise StorageError('invalid_input', {'reason': 'report_session_mismatch'})
            intents = {}
            for key, label in (('original_intent', 'original'), ('before_intent', 'before'), ('intent_at_event', 'event'), ('confirmation_intent', 'confirmation'), ('after_intent', 'after')):
                intents[label] = self._intent(tx, athlete_id, session_id, data.get(key))
            if intents['before'] is None or intents['event'] is None or (data['completion'] in {'completed', 'shortened', 'modified'} and intents['confirmation'] is None):
                raise StorageError('invalid_input', {'reason': 'missing_captured_intent'})
            if current and canonical(intents['original']) != canonical(current.get('original_intent')):
                raise StorageError('invalid_input', {'reason': 'original_intent_is_immutable'})
            if current is None and intents['original'] is None:
                raise StorageError('invalid_input', {'reason': 'missing_original_intent'})
            refresh = data.get('refresh_observations', False)
            if type(refresh) is not bool:
                raise StorageError('invalid_input')
            previous = {link_scope(link): link for link in current['links']} if current else {}
            if len({link_scope(link) for link in data['links']}) != len(data['links']):
                raise StorageError('invalid_input', {'reason': 'duplicate_link_scope'})
            links = [capture_link(tx, athlete_id, link, previous.get(link_scope(link)), refresh=refresh) for link in data['links']]
            validate_claims(tx, athlete_id, session_id, links)
            data['links'] = links
            data['activity_ids'] = list(dict.fromkeys(link['activity_id'] for link in links))
            canonical_record = tx.put('outcome', event_id, athlete_id, data, 0)
            sequence = current['head_revision'] + 1 if current else 1
            tx.connection.execute('INSERT INTO training_outcome_events VALUES(?,?,?,?,?,?,?,0,?)', (event_id, athlete_id, session_id, current_id, canonical(data), canonical_record['revision'], data.get('recorded_at'), sequence))
            for label, intent in intents.items():
                if intent is not None:
                    tx.connection.execute('INSERT INTO training_outcome_intents VALUES(?,?,?,?,?,?)', (event_id, label, session_id, intent['revision'], intent['content_hash'], canonical(intent['payload'])))
            for ordinal, link in enumerate(links):
                span = link.get('elapsed_range') or {}
                tx.connection.execute('INSERT INTO training_outcome_links VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (event_id, ordinal, link['activity_id'], link['activity_revision'], link['role'], int(link['exclusive']), link.get('detail_set_id'), link.get('source_session_index'), span.get('start_seconds'), span.get('end_seconds'), link.get('allocation', {}).get('fraction'), canonical(link)))
            if current is None:
                tx.connection.execute('INSERT INTO training_outcome_heads VALUES(?,?,?,?)', (athlete_id, session_id, event_id, sequence))
            else:
                changed = tx.connection.execute('UPDATE training_outcome_heads SET event_id=?,revision=? WHERE athlete_id=? AND session_id=? AND event_id=?', (event_id, sequence, athlete_id, session_id, current_id)).rowcount
                if changed != 1:
                    raise StorageError('stale_revision')
            tx.enqueue_projection('training_outcome:' + session_id, {'head': event_id}, {'session_id': session_id, 'outcome_id': event_id})
            return self.effective(tx, athlete_id, session_id)

    def active_links(self, tx, athlete_id, session_ids=None, activity_ids=None):
        sql, args = 'SELECT c.*,e.payload AS event_payload FROM training_active_claims c JOIN training_outcome_events e USING(event_id) WHERE c.athlete_id=?', [athlete_id]
        for column, values in (('session_id', session_ids), ('activity_id', activity_ids)):
            if values is not None:
                if not isinstance(values, (list, tuple, set)) or len(values) > 2000:
                    raise StorageError('invalid_input')
                if not values:
                    return []
                sql += ' AND c.' + column + ' IN (' + ','.join('?' for _ in values) + ')'
                args.extend(values)
        rows = list(tx.connection.execute(sql + ' ORDER BY c.session_id,c.ordinal LIMIT 40001', args))
        if len(rows) > 40000:
            raise StorageError('not_ready', {'reason': 'claim_scope_too_large'})
        return [dict(json.loads(row['payload']), event_id=row['event_id'], session_id=row['session_id'], completion=json.loads(row['event_payload']).get('completion')) for row in rows]

    def _history_rows(self, tx, table, where, args, limit, cursor, watermark, scope):
        unknown = tx.connection.execute('SELECT 1 FROM '+table+' WHERE '+where+' AND event_sequence IS NULL LIMIT 1',args).fetchone() is not None
        basis = 'unresolved_storage_order' if unknown else 'supersession_sequence'
        after = None
        if cursor is not None:
            if not isinstance(cursor,dict) or any(cursor.get(key)!=value for key,value in scope.items()) or cursor.get('watermark')!=watermark or cursor.get('order_basis')!=basis or type(cursor.get('before_row')) is not int:
                raise StorageError('stale_revision',{'reason':'restart_training_history'})
            anchor = tx.connection.execute('SELECT rowid,event_sequence FROM '+table+' WHERE '+where+' AND rowid=?',args+[cursor['before_row']]).fetchone()
            if anchor is None:
                raise StorageError('stale_revision',{'reason':'history_anchor_missing'})
            after = anchor['rowid'] if unknown else anchor['event_sequence']
        column = 'rowid' if unknown else 'event_sequence'
        rows = list(tx.connection.execute('SELECT rowid AS ordinal,* FROM '+table+' WHERE '+where+(' AND '+column+'<?' if after is not None else '')+' ORDER BY '+column+' DESC,rowid DESC LIMIT ?',args+([after] if after is not None else [])+[limit+1]))
        next_cursor = dict(scope,watermark=watermark,order_basis=basis,before_row=rows[limit-1]['ordinal']) if len(rows)>limit else None
        return rows[:limit],next_cursor,basis,unknown

    def history(self, tx, athlete_id, session_id, limit=200, cursor=None):
        _limit(limit)
        _owned(tx,athlete_id,'session',session_id)
        watermark = tx.collection_vector(athlete_id,{'outcome'})
        rows,next_cursor,basis,unknown = self._history_rows(tx,'training_outcome_events','athlete_id=? AND session_id=?',[athlete_id,session_id],limit,cursor,watermark,{'athlete_id':athlete_id,'session_id':session_id})
        return {'items':[self._event(tx,row) for row in rows],'next_cursor':next_cursor,'watermark':watermark,'order_basis':basis,'chronology_unknown':unknown}

    def append_report(self, tx, athlete_id, report_id, payload, expected_report_id=None, *, actor=None, recorded_at=None):
        from ..domain import validate
        with _atomic(tx):
            data = validate('report', payload)
            if tx.get('report', report_id) is not None:
                raise StorageError('idempotency_conflict')
            for key, kind in (('session_id', 'session'), ('activity_id', 'activity')):
                if data.get(key):
                    _owned(tx, athlete_id, kind, data[key])
            prior = data.get('supersedes_id')
            if prior:
                _owned(tx, athlete_id, 'report', prior)
                previous = tx.connection.execute('SELECT * FROM training_report_events WHERE athlete_id=? AND report_id=?', (athlete_id, prior)).fetchone()
                if previous is None:
                    raise StorageError('not_ready', {'reason': 'unindexed_report_requires_reconciliation'})
                root_id = previous['root_id']
                head = tx.connection.execute('SELECT * FROM training_report_heads WHERE athlete_id=? AND root_id=?', (athlete_id, root_id)).fetchone()
                if head is None or head['report_id'] != prior or expected_report_id not in (None, prior):
                    raise StorageError('stale_revision')
                sequence = head['revision'] + 1
            else:
                if expected_report_id is not None:
                    raise StorageError('stale_revision')
                root_id, sequence = report_id, 1
            record = tx.put('report', report_id, athlete_id, data, 0)
            tx.connection.execute('INSERT INTO training_report_events VALUES(?,?,?,?,?,?,?,0,?,?)', (report_id, athlete_id, root_id, prior, canonical(data), record['revision'], recorded_at, actor, sequence))
            if prior:
                changed = tx.connection.execute('UPDATE training_report_heads SET report_id=?,revision=? WHERE athlete_id=? AND root_id=? AND report_id=?', (report_id, sequence, athlete_id, root_id, prior)).rowcount
                if changed != 1:
                    raise StorageError('stale_revision')
            else:
                tx.connection.execute('INSERT INTO training_report_heads VALUES(?,?,?,?)', (athlete_id, root_id, report_id, sequence))
            tx.enqueue_projection('training_report:' + root_id, {'head': report_id}, {'report_id': report_id, 'root_id': root_id})
            return dict(record, root_id=root_id, head_revision=sequence)

    def effective_report(self, tx, athlete_id, report_id):
        row = tx.connection.execute('SELECT root_id FROM training_report_events WHERE athlete_id=? AND report_id=?', (athlete_id, report_id)).fetchone()
        if not row:
            return None
        head = tx.connection.execute('SELECT * FROM training_report_heads WHERE athlete_id=? AND root_id=?', (athlete_id, row['root_id'])).fetchone()
        if not head:
            return None
        event = tx.connection.execute('SELECT actor,recorded_at FROM training_report_events WHERE report_id=?', (head['report_id'],)).fetchone()
        return dict(_owned(tx, athlete_id, 'report', head['report_id']), root_id=row['root_id'], head_revision=head['revision'], actor=event['actor'], recorded_at=event['recorded_at'])

    def report_history(self, tx, athlete_id, report_id, limit=200, cursor=None):
        _limit(limit)
        _owned(tx, athlete_id, 'report', report_id)
        event = tx.connection.execute('SELECT root_id FROM training_report_events WHERE athlete_id=? AND report_id=?', (athlete_id,report_id)).fetchone()
        if not event:
            raise StorageError('not_ready', {'reason':'unindexed_report_requires_reconciliation'})
        root = event['root_id']
        watermark = tx.collection_vector(athlete_id, {'report'})
        rows,next_cursor,basis,unknown = self._history_rows(tx,'training_report_events','athlete_id=? AND root_id=?',[athlete_id,root],limit,cursor,watermark,{'athlete_id':athlete_id,'root_id':root})
        items = [dict(_owned(tx,athlete_id,'report',row['report_id']),root_id=root,supersedes_id=row['prior_report_id'],actor=row['actor'],recorded_at=row['recorded_at'],legacy=bool(row['legacy']),head_revision=row['event_sequence']) for row in rows]
        return {'items':items,'next_cursor':next_cursor,'watermark':watermark,'order_basis':basis,'chronology_unknown':unknown}

    def effective_reports(self, tx, athlete_id, session_ids=None, limit=200):
        _limit(limit)
        sql, args = 'SELECT h.report_id FROM training_report_heads h JOIN training_report_events e ON e.report_id=h.report_id WHERE h.athlete_id=?', [athlete_id]
        if session_ids is not None:
            if len(session_ids) > 2000:
                raise StorageError('invalid_input')
            if not session_ids:
                return []
            sql += " AND json_extract(e.payload,'$.session_id') IN (" + ','.join('?' for _ in session_ids) + ')'
            args.extend(session_ids)
        rows = list(tx.connection.execute(sql + ' ORDER BY h.root_id LIMIT ?', args + [limit+1]))
        if len(rows) > limit:
            raise StorageError('not_ready', {'reason': 'report_scope_too_large'})
        return [self.effective_report(tx, athlete_id, row['report_id']) for row in rows]

    def has_reconciliation_issues(self, tx, athlete_id, *, session_id=None, kind=None, entity_id=None):
        sql, args = 'SELECT 1 FROM training_reconciliation_issues WHERE athlete_id=? AND resolved=0', [athlete_id]
        for column, value in (('session_id', session_id), ('kind', kind), ('entity_id', entity_id)):
            if value is not None:
                sql += ' AND ' + column + '=?'
                args.append(value)
        return tx.connection.execute(sql + ' LIMIT 1', args).fetchone() is not None

    def reconciliation_issue_page(self, tx, athlete_id, limit=200, cursor=None, session_id=None):
        _limit(limit)
        where, args = 'athlete_id=? AND resolved=0', [athlete_id]
        if session_id is not None:
            where += ' AND session_id=?'
            args.append(session_id)
        total = tx.connection.execute('SELECT COUNT(*) FROM training_reconciliation_issues WHERE '+where, args).fetchone()[0]
        watermark = {'total': total, 'maximum': tx.connection.execute('SELECT MAX(rowid) FROM training_reconciliation_issues WHERE '+where, args).fetchone()[0]}
        after = None
        if cursor is not None:
            if not isinstance(cursor, dict) or cursor.get('athlete_id') != athlete_id or cursor.get('session_id') != session_id or cursor.get('watermark') != watermark or not isinstance(cursor.get('after_issue'), str):
                raise StorageError('stale_revision', {'reason': 'restart_reconciliation_page'})
            after = cursor['after_issue']
        rows = list(tx.connection.execute('SELECT * FROM training_reconciliation_issues WHERE '+where+(' AND issue_id>?' if after is not None else '')+' ORDER BY issue_id LIMIT ?', args+([after] if after is not None else [])+[limit+1]))
        next_cursor = {'athlete_id': athlete_id, 'session_id': session_id, 'watermark': watermark, 'after_issue': rows[limit-1]['issue_id']} if len(rows)>limit else None
        return {'items': [dict(row, details=json.loads(row['details'])) for row in rows[:limit]], 'total': total, 'next_cursor': next_cursor, 'watermark': watermark}

    def reconciliation_issues(self, tx, athlete_id, limit=200, *, session_id=None):
        page = self.reconciliation_issue_page(tx, athlete_id, limit, session_id=session_id)
        if page['next_cursor'] is not None:
            raise StorageError('not_ready', {'reason': 'reconciliation_scope_too_large', 'total': page['total']})
        return page['items']
