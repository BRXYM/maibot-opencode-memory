import {forceSimulation,forceLink,forceManyBody,forceCollide,forceX,forceY} from 'd3-force-3d';

const radii={event:.36,summary:.23,turn:.17,change:.24,facet:.42,person:.32,subject:.24,relation:.16,word:.23};
export const nodeRadius=n=>(radii[n.kind]||.2)*(n.scale||1);
export const gaps={compact:1.7,normal:2.6,loose:3.8};
const goldenAngle=Math.PI*(3-Math.sqrt(5));

export async function arrangeVolume(network,density='normal',alive=()=>true){
 const {nodes,events,edges,byId}=network,gap=gaps[density]??gaps.normal;

 // The simulation's x/y become world X/Z. Only event titles participate.
 const anchors=events.map((e,i)=>{
  const radius=Math.sqrt(i)*.9,angle=i*goldenAngle;
  const x=radius*Math.cos(angle),y=radius*Math.sin(angle);
  return {id:e.key,x,y,ax:x,ay:y};
 });
 const pairs=new Map();
 for(const [a,b,kind] of edges){
  if(kind!=='cross')continue;
  const i=byId.get(a)?.column,j=byId.get(b)?.column;
  if(i==null||j==null||i===j)continue;
  const low=Math.min(i,j),high=Math.max(i,j);
  pairs.set(low+':'+high,{source:events[low].key,target:events[high].key});
 }
 const links=[...pairs.values()].sort((a,b)=>a.source.localeCompare(b.source)||a.target.localeCompare(b.target));
 const simulation=forceSimulation(anchors,2).stop().alphaDecay(.045)
  .force('links',forceLink(links).id(p=>p.id).distance(2).strength(.05))
  .force('repulsion',forceManyBody().strength(-.32).distanceMax(6))
  .force('collision',forceCollide(.54).iterations(3))
  .force('x',forceX(p=>p.ax).strength(.11)).force('y',forceY(p=>p.ay).strength(.11));
 for(let i=0;i<72;i++){
  if(!alive())return null;
  simulation.tick();if(i%12===11)await new Promise(resolve=>setTimeout(resolve,0));
 }
 // Scale the whole title plane once to enforce the requested surface clearance.
 let scale=1;
 for(let i=0;i<anchors.length;i++)for(let j=i+1;j<anchors.length;j++){
  const a=anchors[i],b=anchors[j],minimum=gap+nodeRadius(byId.get(a.id)||{kind:'event'})+nodeRadius(byId.get(b.id)||{kind:'event'});
  scale=Math.max(scale,minimum/Math.hypot(a.x-b.x,a.y-b.y));
 }
 let radius=0;
 for(const n of nodes){
  if(n.column==null)continue;
  const a=anchors[n.column],x=a.x*scale,z=a.y*scale;
  const [dx,height,dz]=n.offset;
  n.position=[x+dx,height,z+dz];
  if(n.kind==='event')radius=Math.max(radius,Math.hypot(x,z)+nodeRadius(n));
 }
 // Render one account on the upper level regardless of the number of conversations it appears in.
 const users=nodes.filter(n=>n.kind==='person').sort((a,b)=>a.id.localeCompare(b.id));
 const height=Math.max(3.2,radius*.33);
 const spread=Math.max(Math.min(radius*.64,users.length*1.6),Math.sqrt(users.length)*1.3);
 users.forEach((n,i)=>{
  const r=users.length===1?0:spread*Math.sqrt((i+.5)/users.length);
  n.position=[r*Math.cos(i*goldenAngle),height,r*Math.sin(i*goldenAngle)];
 });
 const facets=nodes.filter(n=>n.kind==='facet').sort((a,b)=>a.id.localeCompare(b.id));
 const top=height+Math.max(3.2,radius*.28);
 const upperSpread=Math.max(2,Math.min(radius*.55,facets.length*1.6));
 facets.forEach((n,i)=>{
  const r=facets.length===1?0:upperSpread*Math.sqrt((i+.5)/facets.length);
  n.position=[r*Math.cos(i*goldenAngle+.8),top,r*Math.sin(i*goldenAngle+.8)];
 });
 return {radius,gap,userHeight:height};

}

// Put every word and relation into the annulus, including words with no fact
// parent such as nicknames and isolated file records.
export function arrangeKnowledgeRing(graph,volume,ring){
 const {nodes,byId,adj}=graph;
 const relations=nodes.filter(n=>n.kind==='relation');
 const groupName=n=>n.fact?.category||n.fact?.s||n.title;
 relations.sort((a,b)=>groupName(a).localeCompare(groupName(b))||
  (a.fact?.first_seq||0)-(b.fact?.first_seq||0)||a.id.localeCompare(b.id));
 const assigned=new Set(),groups=[];
 for(const relation of relations){
  const members=[relation];groups.push(members);
  for(const edge of adj.get(relation.id)||[]){
   const word=byId.get(edge.to);
   if(word.kind!=='word'||assigned.has(word.id))continue;
   members.push(word);assigned.add(word.id);
   if(word.quiz){
    const category=byId.get('category:'+word.quiz.category);
    if(category&&!assigned.has(category.id)){members.push(category);assigned.add(category.id)}
   }
  }
 }
 for(const word of nodes.filter(n=>n.kind==='word'&&!assigned.has(n.id)).sort((a,b)=>a.id.localeCompare(b.id)))groups.push([word]);
 const lanes=Math.max(1,Math.min(Math.ceil(Math.sqrt(groups.length)/3),Math.floor(ring.thickness/1.8)));
 const slots=Math.ceil(groups.length/lanes);
 groups.forEach((members,index)=>{
  const lane=index%lanes,slot=Math.floor(index/lanes);
  const angle=2*Math.PI*(slot+lane*.31)/slots;
  const radius=ring.inner/2+ring.thickness*(lane+.5)/lanes;
  const gap=Math.min(.8/Math.max(.24,radius),2*Math.PI/(slots*(members.length+1)));
  members.forEach((node,i)=>{
   const offset=(i?Math.ceil(i/2)*(i%2?-1:1):0)*gap;
   node.position=[radius*Math.cos(angle+offset),volume.userHeight/2,radius*Math.sin(angle+offset)];
   node.ring=ring;
  });
 });
}
