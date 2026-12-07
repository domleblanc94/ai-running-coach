/* Local opt-in course maps. No external request occurs until a human presses Load. */
(function(root){
'use strict';
let map=null,generation=0;
function segments(points){
 if(!Array.isArray(points)||!points.length||points.length>4000)throw new Error('Bounded course geometry is unavailable. Use the offline outline.');
 const output=[],all=[];let previous=null,line=null;const reference=points[0][1];
 for(const point of points){
  if(!Array.isArray(point)||point.length!==3||!point.every(Number.isFinite)||Math.abs(point[0])>90||Math.abs(point[1])>180||!Number.isInteger(point[2])||point[2]<0)throw new Error('Course geometry is invalid. Use the offline outline.');
  if(Math.abs(point[0])>85.05112878)throw new Error('This course exceeds background map polar coverage. Use the offline outline.');
  if(!previous||previous[2]!==point[2]){line=[];output.push(line);previous=null;}
  const anchor=previous?previous[1]:reference,longitude=anchor+((point[1]-anchor+540)%360-180),next=[point[0],longitude,point[2]];
  line.push(next.slice(0,2));all.push(next.slice(0,2));previous=next;
 }
 const lons=all.map(point=>point[1]);
 if(output.length>500||Math.max(...lons)-Math.min(...lons)>180)throw new Error('Course covers too many separate sections or too wide an area. Use the offline outline.');
 return {lines:output,points:all};
}
function clear(){generation++;if(map){map.remove();map=null;}}
async function toggle(options){
 const {holder,button,status,fetchGeometry}=options;
 if(map){clear();holder.hidden=true;button.textContent='Load OpenStreetMap background';status.textContent='Background map is off. The offline outline stays available.';return;}
 clear();const token=generation;button.disabled=true;status.textContent='Loading private course geometry…';
 try{
  const response=await fetchGeometry();if(token!==generation||!holder.isConnected)return;
  const geometry=response.value||response,route=segments(geometry.points);
  if(!root.L)throw new Error('Local map library is unavailable. Use the offline outline.');
  holder.hidden=false;
  map=root.L.map(holder,{preferCanvas:true,scrollWheelZoom:false,zoomAnimation:false,fadeAnimation:false,minZoom:1,maxZoom:19});
  for(const line of route.lines){if(line.length>1)root.L.polyline(line,{color:'#006f88',weight:4,opacity:.95}).addTo(map);else root.L.circleMarker(line[0],{radius:4,color:'#006f88'}).addTo(map);}
  const bounds=root.L.latLngBounds(route.points);map.fitBounds(bounds,{padding:[20,20],maxZoom:16});root.L.control.scale({imperial:false}).addTo(map);
  root.L.circleMarker(route.points[0],{radius:5,color:'#187c3b'}).bindTooltip('Displayed course start').addTo(map);
  root.L.circleMarker(route.points.at(-1),{radius:5,color:'#b64242'}).bindTooltip('Displayed course finish').addTo(map);
  let errors=0;
  const tiles=root.L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,detectRetina:false,keepBuffer:0,updateWhenIdle:true,updateWhenZooming:false,referrerPolicy:'origin',attribution:'&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap contributors</a>'});
  tiles.on('tileerror',()=>{if(token!==generation)return;errors++;status.textContent='Some map tiles are unavailable. The offline outline and course line remain available. '+geometry.coverage;});
  tiles.on('tileload',()=>{if(token!==generation||errors)return;status.textContent='Drag to pan; use +/− or pinch to zoom. '+geometry.coverage;});
  status.textContent='Loading OpenStreetMap tiles. '+geometry.coverage;button.textContent='Hide background map';tiles.addTo(map);
 }catch(error){if(token!==generation)return;clear();holder.hidden=true;button.textContent='Retry OpenStreetMap background';status.textContent=error.message||'Map unavailable. The offline outline stays available.';}
 finally{if(holder.isConnected)button.disabled=false;}
}
root.CoachCourseMap=Object.freeze({segments,clear,toggle});
})(typeof globalThis!=='undefined'?globalThis:window);
