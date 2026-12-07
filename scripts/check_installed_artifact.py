"""Exercise an installed wheel outside the checkout with synthetic local hosts."""
import argparse
import asyncio
from http.client import HTTPConnection
import importlib
from importlib import resources
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target',required=True,type=Path)
    parser.add_argument('--scratch',type=Path)
    args=parser.parse_args(argv)
    target=args.target.resolve()
    sys.path.insert(0,str(target))
    names=('multisport_coach','multisport_coach.__main__','multisport_coach.host_transport',
           'multisport_coach.canonical_mcp','multisport_coach.canonical_relay',
           'multisport_coach.canonical_exports','multisport_coach.production_migration','race_gpx')
    for name in names:
        module=importlib.import_module(name)
        if not Path(module.__file__).resolve().is_relative_to(target):
            raise AssertionError('Canonical source did not resolve from installed target: '+name)
    for asset in ('index.html', 'app.js', 'styles.css', 'course-map.js', 'leaflet/leaflet.js', 'leaflet/leaflet.css', 'leaflet/LICENSE', 'leaflet/sources.json'):
        if not resources.files('multisport_coach').joinpath('web_assets',asset).read_bytes():
            raise AssertionError('Installed UI resource is empty')
    root=args.scratch.resolve() if args.scratch else Path(tempfile.mkdtemp(prefix='installed-coach-'))
    root.mkdir(parents=True,exist_ok=True)
    (root/'.synthetic-workspace').touch()
    database=root/'canonical.sqlite'
    token_file=root/'private-connector-token'
    token_file.write_text('synthetic-installed-connector-'+'x'*40,encoding='ascii')
    bootstrap="import sys; sys.path.insert(0,sys.argv[1]); from multisport_coach.__main__ import main; raise SystemExit(main(sys.argv[2:]))"
    base=[sys.executable,'-I','-B','-c',bootstrap,str(target)]
    subprocess.run(base+['init','--database',str(database),'--athlete-id','synthetic-installed','--timezone','UTC'],cwd=root,check=True,capture_output=True,text=True,timeout=20)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        port=listener.getsockname()[1]
    origin='http://127.0.0.1:'+str(port)
    process=subprocess.Popen(base+['serve','--database',str(database),'--athlete-id','synthetic-installed',
        '--port',str(port),'--mcp-token-file',str(token_file)],cwd=root,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    connection=None
    try:
        for attempt in range(50):
            if process.poll() is not None:
                raise AssertionError('Installed standalone host exited before serving')
            try:
                connection=HTTPConnection('127.0.0.1',port,timeout=5)
                connection.request('GET','/')
                response=connection.getresponse()
                body=response.read()
                if response.status!=200 or b'<html' not in body.lower():
                    raise AssertionError('Installed packaged UI was not served')
                cookie=response.getheader('Set-Cookie').split(';',1)[0]
                break
            except OSError:
                if connection is not None:
                    connection.close()
                time.sleep(.1)
        else:
            raise AssertionError('Installed local host did not become ready')
        headers={'Cookie':cookie,'Origin':origin,'Content-Type':'application/json'}
        def read(path):
            connection.request('GET',path,headers=headers)
            response=connection.getresponse()
            data=response.read()
            if response.status!=200:
                raise AssertionError('Installed saved read failed: '+path.split('?')[0])
            return data,response
        for asset in ('/course-map.js','/leaflet/leaflet.js','/leaflet/leaflet.css'):
            read(asset)
        session=json.loads(read('/api/session')[0])
        headers['X-CSRF-Token']=session['csrf_token']
        def post(path,value,media_type='application/json'):
            body=value if isinstance(value,bytes) else json.dumps(value).encode()
            connection.request('POST',path,body=body,headers={**headers,'Content-Type':media_type})
            response=connection.getresponse()
            result=json.loads(response.read())
            if response.status not in (200,202) or result.get('ok') is False:
                raise AssertionError('Installed human command failed: '+path)
            return result
        def envelope(request,payload,expected):
            return {'api_version':1,'request_id':request,'expected_revisions':expected,'payload':payload}
        dashboard=json.loads(read('/api/dashboard')[0])
        if not dashboard['ok'] or not dashboard['value']['profile']:
            raise AssertionError('Installed dashboard lost initialized profile')
        post('/api/feedback',envelope('installed-feedback',{'kind':'report','id':'human-report',
            'data':{'date':'2026-12-04','comment':'Explicit synthetic installed report'}},{'report:human-report':0}))
        post('/api/settings/event',envelope('installed-event',{'kind':'event','id':'event',
            'data':{'sport':'running','date':'2027-05-01'}},{'event:event':0}))
        dependencies=json.loads(read('/api/context')[0])['revisions']
        post('/api/settings/plan',envelope('installed-plan',{'kind':'plan','id':'installed-plan',
            'data':{'title':'Synthetic installed plan','goal_ids':[],'dependencies':dependencies,'active':True}},{'plan:installed-plan':0}))
        workout={'name':'Saved explicit easy run','sport':'running','steps':[{'intensity':'active',
            'duration':{'type':'time','seconds':600},'target':{'type':'open'}}]}
        post('/api/settings/session',envelope('installed-session',{'kind':'session','id':'installed-session',
            'data':{'plan_id':'installed-plan','sport':'running','date':'2027-01-02','duration_minutes':10,
            'distance_m':None,'instructions':'Saved explicit easy effort','workout':workout}},{'session:installed-session':0}))
        for format,marker in (('athlete',b'# Athlete'),('plan',b'Saved explicit easy effort'),('calendar',b'BEGIN:VCALENDAR')):
            if marker not in read('/api/download?format='+format)[0]:
                raise AssertionError('Installed named saved download failed: '+format)
        fit,fit_response=read('/api/workout-fit?session_id=installed-session')
        if fit[8:12]!=b'.FIT' or fit_response.getheader('Content-Type')!='application/vnd.ant.fit':
            raise AssertionError('Installed explicit workout FIT export failed')
        gpx=b'<gpx><trk><trkseg><trkpt lat="0" lon="0"><ele>0</ele></trkpt><trkpt lat="0" lon=".001"><ele>10</ele></trkpt><trkpt lat="0" lon=".002"><ele>0</ele></trkpt></trkseg></trk></gpx>'
        upload=post('/api/race/upload',gpx,'application/gpx+xml')
        imported=post('/api/race/import',envelope('installed-course',{'event_id':'event','course_id':'course','artifact_id':upload['artifact_id']},{'event:event':1,'course:course':0}))
        version=imported['value']['course']['version_id']
        if imported['value']['elevation_job'] is not None:
            raise AssertionError('Complete uploaded GPX unexpectedly queued elevation')
        export=post('/api/race/export',{'course_version_id':version,'format':'gpx'})
        if b'<gpx' not in read('/api/course-download?artifact_id='+export['artifact_id'])[0]:
            raise AssertionError('Installed private GPX roundtrip failed')
        pdf,pdf_response=read('/api/download?format=pdf')
        if not pdf.startswith(b'%PDF') or pdf_response.getheader('Content-Type')!='application/pdf':
            raise AssertionError('Installed calendar PDF export failed')
        from mcp import Client,StdioServerParameters
        async def check_mcp():
            bridge="import sys; sys.path.insert(0,sys.argv[1]); from multisport_coach.canonical_mcp import main; raise SystemExit(main(sys.argv[2:]))"
            params=StdioServerParameters(command=sys.executable,args=['-I','-B','-c',bridge,str(target),
                '--url',origin,'--token-file',str(token_file)],cwd=str(root))
            async with Client(params,read_timeout_seconds=10) as client:
                result=await client.call_tool('get_coach_context',{'limit':20})
                if not result.structured_content['ok']:
                    raise AssertionError('Installed native relay context failed')
                result=await client.call_tool('save_athlete_feedback',{'envelope':envelope('installed-mcp-feedback',
                    {'kind':'report','id':'mcp-report','data':{'date':'2026-12-04','comment':'Explicit synthetic native connector report'}},{'report:mcp-report':0})})
                if not result.structured_content['ok']:
                    raise AssertionError('Installed native relay write failed')
                page=await client.call_tool('get_course_profile',{'course_version_id':version,'limit':1})
                cursor=page.structured_content['value']['cursor']
                next_page=await client.call_tool('get_course_profile',{'course_version_id':version,'limit':1,'cursor':cursor})
                if '"lat"' in json.dumps(next_page.structured_content):
                    raise AssertionError('Installed MCP exposed private course coordinates')
                denied=await client.call_tool('apply_proposal',{})
                if not denied.is_error:
                    raise AssertionError('Installed MCP unexpectedly allows Apply')
        asyncio.run(check_mcp())
        reports=json.loads(read('/api/reports')[0])['value']['items']
        if {row['id'] for row in reports}!={'human-report','mcp-report'}:
            raise AssertionError('Installed UI and MCP do not share the active writer')
        print(json.dumps({'ok':True,'proof':'isolated installed target; outside-checkout CLI/UI/private GPX/FIT/PDF/calendar/native relay shared-writer',
            'external_calls':'disabled by synthetic workspace marker'}))
        return 0
    finally:
        if connection is not None:
            connection.close()
        process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)


if __name__=='__main__':
    raise SystemExit(main())
