import {setting,saveSetting} from './preferences.js';

// Fixed-size parts fit the preferences bridge even for large graphs. All parts
// must belong to the same save, or the renderer computes a fresh layout.
const partSize=7200;
function fingerprint(value){
 const text=JSON.stringify(value);
 let a=2166136261,b=5381;
 for(let i=0;i<text.length;i++){
  const c=text.charCodeAt(i);
  a=Math.imul(a^c,16777619);b=Math.imul(b,33)^c;
 }
 return (a>>>0).toString(36)+'-'+(b>>>0).toString(36);
}
export function topologyKey(nodes,edges,volume){
 const vertices=nodes.map(n=>JSON.stringify([n.id,n.kind,n.scale])).sort();
 const links=edges.map(e=>JSON.stringify(e.slice(0,4))).sort();
 return fingerprint([vertices,links,volume.gap,volume.ring?.inner,volume.ring?.thickness,volume.ring?.height]);
}
function layoutKey(model){
 const bands=[...model.bands].map(([kind,b])=>[kind,b.min,b.max]).sort();
 const links=[...model.lineTypes].map(([kind,p])=>[kind,p.pull,p.range,p.maxLength,p.elasticity]).sort();
 return model.topology+'-'+fingerprint([model.enabled,model.settings,bands,links]);
}
const orderedNodes=model=>[...model.nodes].sort((a,b)=>a.id<b.id?-1:a.id>b.id?1:0);
const fields=['x','y','z','anchorX','anchorZ'];
export function rest(model){
 model.sim.alpha(0);model.settled=true;
 for(const p of model.nodes)p.vx=p.vy=p.vz=0;
}
export function saveLayout(model){
 if(!model?.topology||model.held||!model.nodes.length)return;
 for(const p of model.returning)if(p.y<p.layer.min||p.y>p.layer.max)return;
 const coords=new Float32Array(model.nodes.length*fields.length);
 let index=0;
 for(const p of orderedNodes(model))for(const field of fields)coords[index++]=p[field];
 if(!coords.every(Number.isFinite))return;
 const bytes=new Uint8Array(coords.buffer),chunks=[];
 if(Math.ceil(bytes.length/5400)>4096)return;
 for(let i=0;i<bytes.length;i+=5400)chunks.push(btoa(String.fromCharCode(...bytes.subarray(i,i+5400))));
 const key=layoutKey(model),stamp=fingerprint(chunks);
 for(let i=0;i<chunks.length;i++)saveSetting('atlasPose.'+i,stamp+':'+chunks[i]);
 saveSetting('atlasPose.index',[key,stamp,chunks.length]);
}
export function restoreLayout(model){
 const entry=setting('atlasPose.index',null);
 if(!entry||entry[0]!==layoutKey(model))return false;
 const byteCount=model.nodes.length*fields.length*4;
 if(entry[2]!==Math.ceil(byteCount/5400))return false;
 const bytes=new Uint8Array(byteCount);
 let pos=0;
 for(let i=0;i<entry[2];i++){
  const part=setting('atlasPose.'+i,'');
  if(!part.startsWith(entry[1]+':'))return false;
  const data=part.slice(entry[1].length+1);
  if(data.length>partSize)return false;
  let raw;
  try{raw=atob(data)}catch{return false}
  if(raw.length!==Math.min(5400,byteCount-pos))return false;
  for(let j=0;j<raw.length;j++)bytes[pos++]=raw.charCodeAt(j);
 }
 const coords=new Float32Array(bytes.buffer);
 if(!coords.every(Number.isFinite))return false;
 let index=0;
 for(const p of orderedNodes(model)){
  for(const field of fields)p[field]=coords[index++];
  p.y=Math.max(p.layer.min,Math.min(p.layer.max,p.y));
 }
 model.boundRing();rest(model);return true;
}
