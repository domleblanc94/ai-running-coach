"""Bounded saved dashboard projection shared by native hosts; never dispatches."""
from datetime import date, timedelta
from .domain import day, require
from .host_queries import recent_activities, activity_presentation


def dashboard(service, principal, *, from_date=None, through_date=None):
    with service.database.read() as tx:
        today = service._today(tx, principal)
        start = from_date or (date.fromisoformat(today)-timedelta(days=14)).isoformat()
        end = through_date or (date.fromisoformat(today)+timedelta(days=42)).isoformat()
        day(start); day(end)
        require(0 <= (date.fromisoformat(end)-date.fromisoformat(start)).days <= 92, "Dashboard date window must be at most 93 days")
        rows = {kind: tx.list(kind, principal.athlete_id, limit=limit+1) for kind, limit in (("profile",1),("availability",1),("goal",100),("event",100),("chart",50))}
        for kind, limit in (("profile",1),("availability",1),("goal",100),("event",100),("chart",50)):
            require(len(rows[kind]) <= limit, "Saved setup scope exceeds bounded dashboard; reconcile explicitly")
        plans = [tx.get("plan", row[0]) for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='plan' AND e.athlete_id=? AND COALESCE(json_extract(r.payload,'$.active'),1)=1 ORDER BY e.id LIMIT 2", (principal.athlete_id,))]
        require(len(plans) <= 1, "Multiple active plans require explicit reconciliation")
        plan_id = plans[0]["id"] if plans else None
        session_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? AND json_extract(r.payload,'$.date') BETWEEN ? AND ? ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT 201", (principal.athlete_id, plan_id, start, end))]
        sessions = [tx.get("session", identity) for identity in session_ids[:200]]
        next_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? AND json_extract(r.payload,'$.date')>=? ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT 1", (principal.athlete_id, plan_id, today))]
        next_session = tx.get("session", next_ids[0]) if next_ids else None
        report_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='report' AND e.athlete_id=? AND (json_extract(r.payload,'$.date')>=? OR json_extract(r.payload,'$.status')='active') ORDER BY json_extract(r.payload,'$.date') DESC,e.id LIMIT 51", (principal.athlete_id, (date.fromisoformat(today)-timedelta(days=30)).isoformat()))]
        proposal_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='proposal' AND e.athlete_id=? AND json_extract(r.payload,'$.state')='pending' ORDER BY e.id DESC LIMIT 21", (principal.athlete_id,))]
        rows.update(plan=plans, session=sessions, report=[tx.get("report", identity) for identity in report_ids[:50]], proposal=[tx.get("proposal", identity) for identity in proposal_ids[:20]])
        applied_ids = [row[0] for row in tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='proposal' AND e.athlete_id=? AND json_extract(r.payload,'$.state')='applied' AND json_extract(r.payload,'$.origin')='mcp_auto_apply' ORDER BY r.created_at DESC,e.id DESC LIMIT 5", (principal.athlete_id,))]
        rows["mcp_applications"] = [tx.get("proposal", identity) for identity in applied_ids]
        # Calendar observations are independent of plans and explicit outcomes.
        from .training_metrics import TrainingMetrics
        from zoneinfo import ZoneInfo
        calendar_start=from_date or (date.fromisoformat(today)-timedelta(days=date.fromisoformat(today).weekday())).isoformat()
        calendar_end=through_date or (date.fromisoformat(calendar_start)+timedelta(days=6)).isoformat()
        zone=ZoneInfo(rows['profile'][0]['payload']['timezone']) if rows['profile'] else ZoneInfo('UTC')
        recorded,_=TrainingMetrics(service.database)._load_activities(tx,principal.athlete_id,zone,calendar_start,calendar_end)
        calendar_items=sorted(recorded.values(),key=lambda item:(item['date'],item['id']))
        rows['activity_calendar']=[activity_presentation(service,tx,principal,service._activity(tx.get('activity',item['id']))) for item in calendar_items[:200]]
        revisions = service._result_vector(tx, principal, rows)
    activities = recent_activities(service, principal, limit=30, days=None)
    rows["activity"] = activities["value"]["items"]
    rows["activity_history"] = {key:value for key,value in activities["value"].items() if key != "items"}
    return service._bounded({"ok": True, "status": "read", "value": rows, "next_session": next_session, "revisions": revisions, "as_of": service.clock(), "coverage": {"session_from": start, "session_through": end, "sessions_truncated": len(session_ids)>200, "reports_truncated": len(report_ids)>50, "proposals_truncated": len(proposal_ids)>20, "activities": activities["value"].get("ordering"), "activity_calendar_truncated":len(calendar_items)>200,"activities_truncated": activities["value"].get("next_cursor") is not None}, "warnings": []})


def course_outline(service, principal, *, course_version_id):
    """Human-only normalized offline outline; never expose locations to MCP."""
    import math
    require(principal.role == "human", "Human course access required")
    with service.database.read() as tx:
        course = service._race_repo().get_course_version(tx, principal.athlete_id, course_version_id)
    points = course['route']['points']
    # Route preview preserves segment breaks and bounds the browser response.
    groups = []
    for point in points:
        if not groups or groups[-1][0]['segment'] != point['segment']:
            groups.append([])
        groups[-1].append(point)
    require(len(groups) <= 500, "Too many segments for bounded outline")
    total=len(points)
    indices=list(range(total)) if total<=4000 else sorted(set(list(range(1200))+list(range(total//2-600,total//2+600))+list(range(total-1200,total))))
    selected=[];previous=None
    for index in indices:
        point=points[index]
        if previous is None or index!=previous+1 or point['segment']!=points[previous]['segment']:selected.append([])
        selected[-1].append(point);previous=index
    latitude = sum(p['lat'] for p in points)/len(points)
    scale = max(.00001, abs(math.cos(math.radians(latitude))))
    projected=[];reference=points[0]['lon']
    for group in selected:
        line=[];anchor=reference
        for p in group:
            longitude=anchor+((p['lon']-anchor+540)%360-180)
            line.append((longitude*scale,-p['lat']));anchor=longitude
        projected.append(line)
    allpoints = [p for group in projected for p in group]
    left, right = min(p[0] for p in allpoints), max(p[0] for p in allpoints)
    top, bottom = min(p[1] for p in allpoints), max(p[1] for p in allpoints)
    factor = min(300/max(right-left,1e-9),170/max(bottom-top,1e-9))
    paths = [[[round(170+(x-(left+right)/2)*factor,2),round(105+(y-(top+bottom)/2)*factor,2)] for x,y in group] for group in projected]
    return {"ok":True,"value":{"paths":paths,"sampled":total>4000,"map_provider":None},"warnings":[]}


def course_geometry(service, principal, *, course_version_id):
    """Human-only bounded contiguous map windows; omitted spans are never joined."""
    require(principal.role == 'human', 'Human course access required')
    with service.database.read() as tx:
        course=service._race_repo().get_course_version(tx,principal.athlete_id,course_version_id)
    points=course['route']['points'];total=len(points)
    if total<=4000:indices=list(range(total))
    else:
        indices=sorted(set(list(range(1200))+list(range(max(0,total//2-600),min(total,total//2+600)))+list(range(max(0,total-1200),total))))
    result=[];part=-1;previous=None
    for index in indices:
        point=points[index]
        if previous is None or index!=previous+1 or point['segment']!=points[previous]['segment']:part+=1
        result.append([point['lat'],point['lon'],part]);previous=index
    return {'ok':True,'value':{'course_version_id':course_version_id,'points':result,'sampled':total>4000,'coverage':'Complete course geometry' if total<=4000 else 'Contiguous start/middle/end windows only; omitted spans remain disconnected'},'warnings':[]}
