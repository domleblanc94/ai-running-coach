"""Bounded named canonical downloads, generated in memory from tenant-owned saved facts."""
from datetime import datetime, timezone, timedelta
import io
import json
import struct
import textwrap
from .domain import require

MAX_SESSIONS = 1000

def _saved(service, principal, plan_id=None):
    require(principal.role == 'human', 'Human download required')
    with service.database.read() as tx:
        profile = tx.list('profile', principal.athlete_id, limit=2)
        require(len(profile) <= 1, 'Reconcile multiple profiles before export')
        if plan_id:
            plan = service._owned(tx, principal, 'plan', plan_id)
        else:
            ids = tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='plan' AND e.athlete_id=? AND COALESCE(json_extract(r.payload,'$.active'),1)=1 LIMIT 2", (principal.athlete_id,)).fetchall()
            require(len(ids) <= 1, 'Select a plan explicitly')
            plan = tx.get('plan', ids[0][0]) if ids else None
        ids = tx.connection.execute("SELECT e.id FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='session' AND e.athlete_id=? AND json_extract(r.payload,'$.plan_id')=? ORDER BY json_extract(r.payload,'$.date'),e.id LIMIT ?", (principal.athlete_id, plan['id'] if plan else None, MAX_SESSIONS+1)).fetchall()
        require(len(ids) <= MAX_SESSIONS, 'Plan exceeds bounded download scope')
        return profile[0] if profile else None, plan, [tx.get('session', row[0]) for row in ids]

def _title(data):
    return str(data.get('workout_type') or data.get('instructions','').split('\n')[0].split('.')[0] or data.get('sport','Session'))

def _pdf(lines, sessions, title):
    from pathlib import Path
    from html import escape
    import reportlab
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer, PageBreak, KeepTogether
    font_path = Path(reportlab.__file__).parent / 'fonts' / 'Vera.ttf'
    if 'CoachVera' not in pdfmetrics.getRegisteredFontNames():pdfmetrics.registerFont(TTFont('CoachVera',str(font_path)))
    glyphs=pdfmetrics.getFont('CoachVera').face.charWidths
    replaced=set()
    def clean(value):
        result=''
        for c in str(value):
            if c in '\n\t' or ord(c) in glyphs:result+=c
            else:result+='[U+'+format(ord(c),'04X')+']';replaced.add(ord(c))
        return escape(result).replace('\n','<br/>')
    require(sum(len(str(line)) for line in lines) <= 500000,'PDF text exceeds bounded scope')
    buffer=io.BytesIO();styles=getSampleStyleSheet()
    styles.add(ParagraphStyle(name='CoachTitle',fontName='CoachVera',fontSize=18,leading=23,spaceAfter=14))
    styles.add(ParagraphStyle(name='CoachBody',fontName='CoachVera',fontSize=9,leading=13,spaceAfter=6))
    styles.add(ParagraphStyle(name='CoachCell',fontName='CoachVera',fontSize=8,leading=11))
    story=[Paragraph(clean(title),styles['CoachTitle']),Paragraph('Saved training calendar. Empty days mean no saved session. Completion and recordings stay separate.',styles['CoachBody'])]
    if sessions:
        first=datetime.fromisoformat(sessions[0]['payload']['date']).date();last=datetime.fromisoformat(sessions[-1]['payload']['date']).date()
        monday=first-timedelta(days=first.weekday())
        require((last-monday).days <= 371,'PDF calendar exceeds one-year bounded scope')
        while monday<=last:
            dates=[monday+timedelta(days=n) for n in range(7)]
            week_heading=Paragraph(clean('Week of '+monday.isoformat()),styles['CoachBody'])
            header=[Paragraph(d.strftime('%a %d %b'),styles['CoachCell']) for d in dates]
            cells=[]
            for d in dates:
                items=[row['payload'] for row in sessions if row['payload']['date']==d.isoformat()]
                require(len(items)<=10,'Too many sessions per day for readable calendar')
                body='<br/><br/>'.join('<b>'+clean(_title(row)[:100])+'</b><br/>'+clean(row['sport'])+'<br/>'+clean('Unknown duration' if row.get('duration_minutes') is None else _quantity(row.get('duration_minutes'),'min'))+' / '+clean('Unknown distance' if row.get('distance_m') is None else _quantity(row.get('distance_m'),'m')) for row in items) or 'No saved session'
                cells.append(Paragraph(body,styles['CoachCell']))
            table=Table([header,cells],colWidths=[108]*7,hAlign='LEFT')
            table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#dcebe0')),('GRID',(0,0),(-1,-1),.4,colors.HexColor('#829389')),('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),6),('RIGHTPADDING',(0,0),(-1,-1),6),('TOPPADDING',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
            story += [KeepTogether([week_heading,table]),Spacer(1,12)];monday+=timedelta(days=7)
    story += [PageBreak(),Paragraph('Session instructions and source revisions',styles['CoachTitle'])]
    import re
    styles.add(ParagraphStyle(name='CoachSessionHeading',parent=styles['CoachBody'],keepWithNext=True))
    for line in lines:story.append(Paragraph(clean(line),styles['CoachSessionHeading'] if re.match(r'^\d{4}-\d{2}-\d{2}',str(line)) else styles['CoachBody']))
    if replaced:story.insert(1,Paragraph('Font coverage: unsupported characters are printed as explicit Unicode code points [U+xxxx]. The Markdown download retains the original text.',styles['CoachBody']))
    def footer(canvas,doc):
        canvas.setFont('CoachVera',8);canvas.drawString(32,20,'AI Multisport Coach | Saved training plan');canvas.drawRightString(810,20,str(doc.page))
    SimpleDocTemplate(buffer,pagesize=landscape(A4),rightMargin=32,leftMargin=32,topMargin=30,bottomMargin=35).build(story,onFirstPage=footer,onLaterPages=footer)
    result=buffer.getvalue()
    require(len(result)<=8*1024*1024,'PDF output exceeds bounded scope')
    return result


def _quantity(value,unit):return 'Unknown' if value is None else str(value)+' '+unit


def _facts(value, prefix=''):
    lines=[]
    for key,item in value.items():
        name=(prefix+' / ' if prefix else '')+key.replace('_',' ').capitalize()
        if isinstance(item,dict) and 'status' in item:lines.append('- '+name+': '+(str(item.get('value')) if item['status']=='known' else 'Unknown')+' (saved '+str(item.get('status'))+')')
        elif isinstance(item,dict):lines += _facts(item,name)
        else:lines.append('- '+name+': '+('Unknown' if item is None else json.dumps(item,ensure_ascii=False) if isinstance(item,(list,dict)) else str(item)))
    return lines


def export_download(service, principal, *, format, plan_id=None):
    require(format in {'athlete','plan','pdf','calendar'}, 'Unsupported named download')
    profile,plan,sessions=_saved(service,principal,plan_id)
    with service.database.read() as tx:
        goals=tx.list('goal',principal.athlete_id,limit=101);availability=tx.list('availability',principal.athlete_id,limit=2);events=tx.list('event',principal.athlete_id,limit=101);strategies=tx.list('strategy',principal.athlete_id,limit=101)
        require(len(goals)<=100 and len(events)<=100 and len(strategies)<=100 and len(availability)<=1,'Saved export facts exceed bounded scope')
    if format=='athlete':
        lines=['# Athlete profile','', 'Saved canonical facts. Unknown values remain unknown.','']+_facts((profile or {}).get('payload',{}))+['','## Availability']+_facts(availability[0]['payload'] if availability else {})+['','## Goals']
        for goal in goals:lines += ['','### '+str(goal['payload'].get('description',goal['id']))]+_facts(goal['payload'])
        lines += ['','## Events']
        for event in events:lines += ['','### '+event['id']]+_facts(event['payload'])
        lines += ['','## Canonical appendix','```json',json.dumps({'profile':profile,'availability':availability,'goals':goals,'events':events},ensure_ascii=False,indent=2),'```']
        return {'data':'\n'.join(lines).encode(),'media_type':'text/markdown; charset=utf-8','filename':'athlete.md'}
    lines=['# '+str((plan or {}).get('payload',{}).get('title','Training plan')), '', 'Saved plan intent; recordings and completion are separate.']
    lines += ['','## Phases']
    for phase in (plan or {}).get('payload',{}).get('phases',[]):lines += ['',str(phase.get('name','Phase'))+' | '+str(phase.get('start_date','Unknown'))+' to '+str(phase.get('end_date','Unknown')),str(phase.get('purpose','Unknown'))]
    lines += ['','## Plan goals']
    for goal in goals:
        if goal['id'] in (plan or {}).get('payload',{}).get('goal_ids',[]):lines+=['',str(goal['payload'].get('priority',''))+' | '+str(goal['payload'].get('description','Unknown'))]
    lines += ['','## Event-linked race strategies','Saved strategies can be stale after event, course or evidence changes; review the workspace before execution.']
    for strategy in strategies:
        if strategy['payload'].get('plan_id')==(plan or {}).get('id'):
            data=strategy['payload'];lines+=['',str(data.get('summary','Unknown')),'Event: '+str(data.get('event_id'))+'; course version: '+str(data.get('course_version_id')),'Limitations: '+'; '.join(data.get('fitness',{}).get('limitations',[]))]
    lines+=['','## Sessions']
    for session in sessions:
        data=session['payload'];lines += ['',data['date']+' | '+data['sport']+' | '+_title(data),'Duration: '+_quantity(data.get('duration_minutes'),'min')+'; distance: '+_quantity(data.get('distance_m'),'m'),data['instructions'],f"Session {session['id']} revision {session['revision']}"]
    if format=='pdf': return {'data':_pdf(lines,sessions,str((plan or {}).get('payload',{}).get('title','Training calendar'))),'media_type':'application/pdf','filename':'training_calendar.pdf'}
    if format=='calendar':
        def escape(value):return str(value).replace('\\','\\\\').replace('\n','\\n').replace(';','\\;').replace(',','\\,')
        values=['BEGIN:VCALENDAR','VERSION:2.0','PRODID:-//AI Multisport Coach//Saved Plan//EN']
        for row in sessions:
            data=row['payload'];date=data['date'].replace('-','');end=(datetime.fromisoformat(data['date'])+timedelta(days=1)).strftime('%Y%m%d')
            values += ['BEGIN:VEVENT','UID:'+escape(principal.installation_id+':'+principal.athlete_id+':'+row['id'])+'@multisport-coach','DTSTAMP:19700101T000000Z','DTSTART;VALUE=DATE:'+date,'DTEND;VALUE=DATE:'+end,'SUMMARY:'+escape(_title(data)),'DESCRIPTION:'+escape(data['instructions']),'END:VEVENT']
        values+=['END:VCALENDAR'];return {'data':('\r\n'.join(values)+'\r\n').encode(),'media_type':'text/calendar; charset=utf-8','filename':'training_plan.ics'}
    return {'data':'\n'.join(lines).encode(),'media_type':'text/markdown; charset=utf-8','filename':'training_plan.md'}

def workout_fit(service, principal, *, session_id):
    from workout_schema import validate_workout
    require(principal.role=='human','Human workout download required')
    with service.database.read() as tx: row=service._owned(tx,principal,'session',session_id)
    require(row['payload'].get('workout') is not None,'This session has no explicit structured workout; text instructions cannot fabricate FIT steps')
    clean=validate_workout(row['payload']['workout'])
    def u16(x):return struct.pack('<H',x)
    def u32(x):return struct.pack('<I',x)
    def text(value,size):
        data=value.encode('utf-8');require(len(data)<size,'FIT text exceeds supported size');return data+b'\0'*(size-len(data))
    def definition(local,global_id,fields):return bytes([0x40|local,0,0])+u16(global_id)+bytes([len(fields)])+bytes(v for field in fields for v in field)
    data=bytearray(definition(0,0,[(0,1,0),(1,2,0x84),(2,2,0x84),(3,4,0x8c),(4,4,0x86)]))
    created=int((datetime.now(timezone.utc)-datetime(1989,12,31,tzinfo=timezone.utc)).total_seconds())
    data.extend(bytes([0,5])+u16(255)+u16(1)+u32(1)+u32(created))
    fields=[(4,1,0),(6,2,0x84),(8,64,7)];body=bytes([1,{'running':1,'cycling':2,'swimming':5}[clean['sport']]])+u16(len(clean['steps']))+text(clean['name'],64)
    if clean['sport']=='swimming':fields += [(11,1,0),(14,2,0x84),(15,1,0)];body+=bytes([17])+u16(round(clean['poolLengthMetres']*100))+bytes([int(clean['poolLengthUnit']=='yd')])
    data.extend(definition(1,26,fields)+body)
    data.extend(definition(2,27,[(254,2,0x84),(0,64,7),(1,1,0),(2,4,0x86),(3,1,0),(4,4,0x86),(5,4,0x86),(6,4,0x86),(7,1,0),(8,201,7)]))
    for index,step in enumerate(clean['steps']):
        d,t=step['duration'],step['target'];kind=t['type'];duration=round(d['seconds']*1000) if d['type']=='time' else round(d['metres']*100) if d['type']=='distance' else 0
        low=high=0
        for target,lower,upper,scale,offset in [('heart_rate','lowBpm','highBpm',1,100),('speed','lowMps','highMps',1000,0),('power','lowWatts','highWatts',1,1000),('cadence','lowRpm','highRpm',1,0)]:
            if kind==target:low=round(t[lower]*scale)+offset;high=round(t[upper]*scale)+offset
        stroke={'freestyle':0,'backstroke':1,'breaststroke':2,'butterfly':3,'drill':4,'mixed':5,'im':6}.get(t.get('stroke'),0)
        data.extend(bytes([2])+u16(index)+text(step.get('name',''),64)+bytes([{'time':0,'distance':1,'open':5}[d['type']]])+u32(duration)+bytes([{'heart_rate':1,'speed':0,'open':2,'power':4,'cadence':3,'stroke':11}[kind]])+u32(stroke)+u32(low)+u32(high)+bytes([{'active':0,'rest':1,'warmup':2,'cooldown':3,'recovery':4}[step['intensity']]])+text(step.get('notes',''),201))
    def crc(raw):
        value=0
        for byte in raw:
            value ^= byte
            for _ in range(8):value=(value>>1)^0xa001 if value&1 else value>>1
        return value
    header=bytes([14,0x20])+u16(21221)+u32(len(data))+b'.FIT';header+=u16(crc(header));raw=header+data;raw+=u16(crc(raw))
    return {'data':raw,'media_type':'application/vnd.ant.fit','filename':'workout.fit'}
