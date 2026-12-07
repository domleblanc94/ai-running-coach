"""No-network map tests: explicit opt-in, failures, dateline and omitted gaps."""
import json
from pathlib import Path
import subprocess
import unittest
from tests.test_m6_application import RaceIntegrationTests
from multisport_coach.host_views import course_geometry
from multisport_coach.domain import DomainError
from dataclasses import replace

class OptionalMapTests(RaceIntegrationTests):
    def test_private_geometry_denies_mcp_other_tenant_and_bounds_large_route(self):
        self.prepare()
        value=course_geometry(self.service,self.principal,course_version_id=self.course['version_id'])['value']
        self.assertEqual(len(value['points']),40)
        with self.assertRaises(DomainError):course_geometry(self.service,replace(self.principal,role='mcp'),course_version_id=self.course['version_id'])
        from multisport_coach.storage import StorageError
        with self.assertRaises(StorageError):course_geometry(self.service,replace(self.principal,athlete_id='other'),course_version_id=self.course['version_id'])
        from unittest.mock import patch
        points=[{'lat':50,'lon':index/100000,'segment':0 if index<7000 else 1} for index in range(10000)]
        with patch.object(self.service,'_race_repo') as repo:
            repo.return_value.get_course_version.return_value={'route':{'points':points}}
            value=course_geometry(self.service,self.principal,course_version_id='synthetic-large')['value']
        self.assertTrue(value['sampled']);self.assertLessEqual(len(value['points']),4000)
        self.assertGreaterEqual(len(set(row[2] for row in value['points'])),3)
        self.assertIn('disconnected',value['coverage'])

    def test_browser_map_opt_in_tile_failure_and_dateline(self):
        script=r'''
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
let external=0,removed=0,handlers={};
const element=()=>({hidden:true,isConnected:true,textContent:'',disabled:false});
const context={console};context.globalThis=context;
vm.createContext(context);vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),context);
assert.equal(external,0); // loading the local module alone cannot request geometry or tiles
const api=context.CoachCourseMap;
const split=api.segments([[1,179.9,0],[1,-179.9,0],[2,-179,1]]);
assert.equal(split.lines.length,2);assert.ok(Math.abs(split.lines[0][1][1]-split.lines[0][0][1])<1);
assert.throws(()=>api.segments([[89,1,0]]));
const addable={addTo(){return this;},bindTooltip(){return this;}};
context.L={map(){return {fitBounds(){},remove(){removed++;}}},polyline(){return addable;},circleMarker(){return addable;},latLngBounds(x){return x;},control:{scale(){return addable;}},tileLayer(url,options){assert.ok(url.startsWith('https://tile.openstreetmap.org/'));assert.match(options.attribution,/OpenStreetMap contributors/);assert.equal(options.referrerPolicy,'origin');return {on(event,fn){handlers[event]=fn;return this;},addTo(){external++;handlers.tileerror();return this;}};}};
(async()=>{const holder=element(),button=element(),status=element();let geometry=0;const options={holder,button,status,fetchGeometry:async()=>{geometry++;return {value:{points:[[50,1,0],[50,1.01,0]],coverage:'Complete course geometry'}}}};
assert.equal(geometry,0);assert.equal(external,0);
await api.toggle(options);assert.equal(geometry,1);assert.equal(external,1);handlers.tileerror();assert.match(status.textContent,/offline outline/);assert.equal(holder.hidden,false);
await api.toggle(options);assert.equal(holder.hidden,true);assert.equal(external,1);assert.ok(removed);
await api.toggle({...options,fetchGeometry:async()=>{throw Error('Synthetic geometry failure; offline outline remains available');}});assert.equal(external,1);assert.match(status.textContent,/offline outline/);console.log('ok');})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result=subprocess.run(['node','-e',script,str(Path(__file__).parents[1]/'multisport_coach/web_assets/course-map.js')],capture_output=True,text=True,check=True)
        self.assertIn('ok',result.stdout)
