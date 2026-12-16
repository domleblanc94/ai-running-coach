"""Shared saved host projections backed by canonical M5 metrics."""
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from .domain import require
from .training_metrics import TrainingMetrics


def _longest_runs(metrics, tx, principal, start, through, zone):
    activities,_ = metrics._load_activities(tx,principal.athlete_id,zone,start,through)
    roots = metrics._recording_roots(tx,principal.athlete_id,activities)
    grouped = {}
    for root in roots:
        distance = metrics._recording_rows(tx,principal.athlete_id,root,'distance','elapsed')
        durations = {basis:metrics._recording_rows(tx,principal.athlete_id,root,'duration',basis)
                     for basis in ('elapsed','timer','moving')}
        for index,row in enumerate(distance):
            if row['sport'] != 'running' or row.get('overall_only'):
                continue
            day = date.fromisoformat(row['date'])
            week = (day-timedelta(days=day.weekday())).isoformat()
            candidate = {'activity_id':root['id'],'activity_revision':root['revision'],
                'source':root['payload'].get('source'),'date':row['date'],
                'recording_part_index':index-1 if row.get('sport_only') else None,
                'observation_scope':'recorded_running_partition' if row.get('sport_only') else 'whole_running_recording',
                'distance_m':row['quantity']['value'],
                'distance_complete':row['quantity']['complete'],
                'sources':row['quantity'].get('sources',[]),
                'measurement_basis':row['quantity']['basis']}
            for basis,parts in durations.items():
                candidate[basis+'_seconds'] = parts[index]['quantity']['value']
            grouped.setdefault(week,[]).append(candidate)
    result = {}
    for week,candidates in grouped.items():
        def select(field):
            known = [row for row in candidates if row[field] is not None]
            if not known:
                return None
            chosen = min(known,key=lambda row:(-row[field],row['activity_id'],row['recording_part_index'] or -1))
            return dict(chosen,selection_basis='maximum_known_'+field,
                comparison_complete=len(known)==len(candidates),candidate_count=len(candidates),
                unknown_candidate_count=len(candidates)-len(known))
        result[week] = {'longest_run':select('distance_m'),'longest_run_by_elapsed':select('elapsed_seconds'),
            'running_candidate_count':len(candidates),
            'availability':'complete' if all(row['distance_m'] is not None for row in candidates) else 'partial'}
    return result


def weekly_summary(service, principal, weeks=8):
    require(type(weeks) is int and 8 <= weeks <= 12, 'Weekly summary requires 8..12 weeks')
    with service.database.read() as tx:
        through = date.fromisoformat(service._today(tx, principal))
        start = through-timedelta(days=through.weekday(),weeks=weeks-1)
        metrics = TrainingMetrics(service.database)
        value = metrics.weekly_context(tx,principal,start.isoformat(),through.isoformat())
        profiles = tx.list('profile',principal.athlete_id,limit=2)
        zone = ZoneInfo(profiles[0]['payload']['timezone'])
        longest = _longest_runs(metrics,tx,principal,start.isoformat(),through.isoformat(),zone)
        summaries = []
        for index in range(weeks):
            week = (start+timedelta(weeks=index)).isoformat()
            observations = [row for row in value if row['week_start']==week]
            running = longest.get(week,{'longest_run':None,'longest_run_by_elapsed':None,
                'running_candidate_count':0,'availability':'no_eligible_running_records'})
            summaries.append(dict(running,week_start=week,
                observation_availability='recorded' if observations else 'no_eligible_records',
                sports_observed=sorted({row['sport'] for row in observations if row['scope']=='sport'}),
                observation_indices=[position for position,row in enumerate(value) if row['week_start']==week],
                current_week_partial=index==weeks-1))
        return service._bounded({'ok':True,'status':'read','value':{'weeks':weeks,'from':start.isoformat(),
            'through':through.isoformat(),'items':value,'week_summaries':summaries,'current_week_partial':True,
            'longest_run_policy':'Maximum known running distance; elapsed-duration maximum is a separate selection. Missing candidates prevent a complete longest-run claim.',
            'accounting':'Overall workouts and sport partitions are separate views, never additive.'},
            'revisions':service._vector(tx,principal),'as_of':service.clock(),'warnings':[]})


def recent_activities(service, principal, *, limit=20, cursor=None, days=84):
    """SQL-bounded saved chronology with source/tenant scope and opaque keysets."""
    import json
    import math
    from .domain import fields, DomainError
    from .training_contracts import source_sql
    require(type(limit) is int and 1<=limit<=100, 'Recent activity limit must be 1..100')
    require(days is None or type(days) is int and 1<=days<=366, 'Recent activity window must be 1..366 days, or null for all saved history')
    with service.database.read() as tx:
        today=service._today(tx,principal)
        since=(date.fromisoformat(today)-timedelta(days=days-1)).isoformat() if days is not None else None
        watermark=tx.collection_vector(principal.athlete_id,['activity'])
        stamp="COALESCE(julianday(json_extract(r.payload,'$.start_time')),julianday(json_extract(r.payload,'$.source_start_date_utc')),julianday(json_extract(r.payload,'$.start_date')))"
        base="SELECT e.id,e.revision,r.payload,"+stamp+" AS stamp FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='activity' AND e.athlete_id=? AND "+source_sql()
        scope="SELECT * FROM ("+base+")"
        args=[principal.athlete_id]
        if days is not None:
            scope+=" WHERE stamp IS NULL OR (stamp>=julianday(?) AND stamp<julianday(?)+1)"
            args.extend((since,today))
        after=''
        if cursor is not None:
            fields(cursor,{'schema_version','athlete_id','watermark','days','as_of_date','timestamp_jd','activity_id'}, {'schema_version','athlete_id','watermark','days','as_of_date','timestamp_jd','activity_id'})
            require(cursor['schema_version']==1 and type(cursor['schema_version']) is int and cursor['athlete_id']==principal.athlete_id and cursor['days']==days and cursor['as_of_date']==today, 'Recent activity cursor scope differs')
            if cursor['watermark']!=watermark:
                raise DomainError('stale_revision','Saved activities changed; restart recent page')
            require(isinstance(cursor['activity_id'],str) and 0<len(cursor['activity_id'])<=128,'Invalid recent cursor identity')
            value=cursor['timestamp_jd']
            if value is None:
                after=' WHERE stamp IS NULL AND id>?'
                args.append(cursor['activity_id'])
            else:
                require(type(value) in (int,float) and math.isfinite(value),'Invalid recent cursor timestamp')
                after=' WHERE stamp IS NULL OR stamp<? OR (stamp=? AND id>?)'
                args.extend((value,value,cursor['activity_id']))
        rows=list(tx.connection.execute('SELECT * FROM ('+scope+')'+after+' ORDER BY stamp IS NULL,stamp DESC,id LIMIT ?',(*args,limit+1)))
        items=[]
        for row in rows[:limit]:
            item=service._activity({'kind':'activity','id':row['id'],'athlete_id':principal.athlete_id,'revision':row['revision'],'payload':json.loads(row['payload'])})
            item=activity_presentation(service,tx,principal,item)
            item['timestamp_state']='unknown' if row['stamp'] is None else 'known_or_date_only'
            items.append(item)
        following=None
        if len(rows)>limit:
            last=rows[limit-1]
            following={'schema_version':1,'athlete_id':principal.athlete_id,'watermark':watermark,'days':days,'as_of_date':today,'timestamp_jd':last['stamp'],'activity_id':last['id']}
        value={'items':items,'next_cursor':following,'from':since,'through':today,
            'ordering':'Known canonical timestamp descending, stable activity ID ascending; unknown timestamps last.',
            'unknown_timestamp_policy':'Unknown timestamps remain eligible but cannot establish occurrence inside the requested date window.'}
        return service._bounded({'ok':True,'status':'read','value':value,'revisions':service._result_vector(tx,principal,value),
            'as_of':service.clock(),'warnings':[],'coverage':{'limit':limit,'days':days,'unknown_dates_are_not_recent_claims':True}})


def activity_presentation(service, tx, principal, item):
    """Saved recording context; suggestions never create links or completion."""
    from .training_contracts import activity_local_date
    from .activity_coaching import activity_review_summary
    profiles=tx.list('profile',principal.athlete_id,limit=1)
    zone=profiles[0]['payload']['timezone'] if profiles else 'UTC'
    payload=item['payload']
    local_date=activity_local_date(payload.get('start_time') or payload.get('source_start_date_utc'),payload.get('start_date'),zone)
    suggestions=[]
    if local_date and payload.get('sport'):
        sql="SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.date')=? AND json_extract(r.payload,'$.sport')=? ORDER BY e.id LIMIT 11"
        for row in tx.connection.execute(sql,(principal.athlete_id,local_date,payload['sport'])):
            session=tx.get('session',row[0])
            suggestions.append({'id':session['id'],'revision':session['revision'],'payload':{name:(session['payload'].get(name) or '')[:200] if name=='instructions' else session['payload'].get(name) for name in ('date','sport','instructions','duration_minutes','distance_m')},'basis':'Same athlete-local date and sport','confirmed':False})
    return dict(item,local_date=local_date,suggested_sessions=suggestions[:10],suggestions_truncated=len(suggestions)>10,
        coaching_review=activity_review_summary(tx,principal,item['id']))
