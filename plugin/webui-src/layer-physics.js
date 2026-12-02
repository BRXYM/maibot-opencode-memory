import {forceSimulation} from 'd3-force-3d';
import {nodeRadius} from './volume-layout.js';

const names={facet:'人格',person:'用户',event:'事件',summary:'总结',change:'人格变化',turn:'对话轮',subject:'曲目',word:'文字元素',relation:'信息关系'};
export const defaults={pull:1,repel:.6,gravity:.8,range:6,maxLength:4};
const frameTime=1000/30;
const clamp=(x,min,max)=>Math.max(min,Math.min(max,x));
const weights={main:.22,participant:.04,cross:.055,identity:.02,facet:.045};

// Goes continuously to zero at the cutoff. All pair interactions use world-space distance.
function falloff(d2,r2){
 const t=1-d2/r2;return t*t
}
const nextCells=[];
for(let x=-1;x<=1;x++)for(let y=-1;y<=1;y++)for(let z=-1;z<=1;z++)
 if(x>0 || (x===0&&(y>0 || (y===0&&z>0))))nextCells.push([x,y,z]);

export class LayerPhysics{
 constructor(nodes,edges,{enabled=true,bands=new Map(),settings=defaults,profiles=new Map(),gap=0}={}){
  this.enabled=enabled;this.bands=bands;this.settings={...defaults,...settings};this.gap=gap;
  this.layers=new Map();this.byId=new Map();this.held=null;this.returning=new Set();this.dirty=true;
  this.nodes=nodes.map(n=>{
   const [x,y,z]=n.position,r=nodeRadius(n);
   if(!this.layers.has(n.kind))this.layers.set(n.kind,{key:n.kind,name:names[n.kind],min:y,max:y,nodes:[]});
   const layer=this.layers.get(n.kind);layer.min=Math.min(layer.min,y);layer.max=Math.max(layer.max,y);
   const p={id:n.id,kind:n.kind,column:n.column,ring:n.ring,r,layer,x,y,z,anchorX:x,anchorZ:z,initialY:y,vx:0,vy:0,vz:0,degree:0};
   layer.nodes.push(p);this.byId.set(p.id,p);return p
  });
  for(const l of this.layers.values()){
   const pad=l.key==='turn'?.85:.45,saved=bands.get(l.key);
   l.min=saved?.min??Math.floor((l.min-pad)*10)/10;l.max=saved?.max??Math.ceil((l.max+pad)*10)/10;
   for(const p of l.nodes)p.y=clamp(p.y,l.min,l.max);
  }
  this.boundRing(true);
  this.overrides=profiles;this.lineTypes=new Map();
  const fallback={main:'结构连接',cross:'跨事件关联',identity:'同一曲目',participant:'参与发言',facet:'人格依据'};
  this.links=edges.map(([a,b,kind='main',reason])=>{
   const source=this.byId.get(a),target=this.byId.get(b);
   if(kind!=='origin'){source.degree++;target.degree++;}
   const chain=kind==='main'&&target.kind==='turn'&&source.column===target.column&&['event','turn'].includes(source.kind);
   const type=reason||(chain?(source.kind==='event'?'第一轮':'下一轮'):fallback[kind]||kind);
   if(!this.lineTypes.has(type))this.lineTypes.set(type,{});
   return {source,target,chain,type,profile:this.lineTypes.get(type),length:chain?Math.max(.65,source.initialY-target.initialY):source.r+target.r+.65,kind}
  });
  // Process supports from the event downwards so a correction reaches the tail
  // in the same tick, even on long conversations.
  this.chains=this.links.filter(l=>l.chain).sort((a,b)=>b.source.initialY-a.source.initialY);
  this.contactRange=this.nodes.reduce((r,p)=>Math.max(r,2*p.r+.08),.08);
  this.refreshProfiles();
  this.sim=forceSimulation(this.nodes,3).stop().alpha(.65).alphaDecay(.038).velocityDecay(.48)
   .force('layer-dynamics',a=>this.forces(Math.sqrt(a)));
  this.nextStep=0;this.windowTicks=0;this.settled=false;
  this.before=new Float64Array(this.nodes.length*3);
  this.corrections=new Float64Array(this.nodes.length*3);
 }
 pair(a,b,alpha,verticalAlpha,r2){
  let dx=b.x-a.x,dy=b.y-a.y,dz=b.z-a.z;
  const d2=dx*dx+dy*dy+dz*dz;if(d2>=r2)return;
  let d=Math.sqrt(d2);
  if(d<.00001){const angle=(a.index+b.index)*2.399963;dx=.00001*Math.cos(angle);dz=.00001*Math.sin(angle);dy=0;d=.00001}
  const w=falloff(d2,r2);
  const contact=Math.max(0,a.r+b.r+.08-d)*.34;
  const push=(.46*this.settings.repel/(.3+d2)+contact)*w/d;
  a.vx-=dx*push*alpha;a.vy-=dy*push*verticalAlpha;a.vz-=dz*push*alpha;
  b.vx+=dx*push*alpha;b.vy+=dy*push*verticalAlpha;b.vz+=dz*push*alpha;
 }
 forces(alpha){
  const {range,gravity}=this.settings, r2=range*range;
  // Horizontal layout may cool. Weight and the forces supporting that weight must
  // keep the same scale until the chain lands or its vertical forces balance.
  const verticalAlpha=gravity>0&&this.layers.has('turn')?Math.max(.65,alpha):alpha;
  if(range>0){
   const cellSize=this.settings.repel===0?Math.min(this.contactRange,range):range;
   const grid=new Map();
   for(const p of this.nodes){
    const x=Math.floor(p.x/cellSize),y=Math.floor(p.y/cellSize),z=Math.floor(p.z/cellSize),key=x+','+y+','+z;
    let cell=grid.get(key);if(!cell){cell={x,y,z,items:[]};grid.set(key,cell)}cell.items.push(p)
   }
   for(const c of grid.values()){
    for(let i=0;i<c.items.length;i++)for(let j=i+1;j<c.items.length;j++)this.pair(c.items[i],c.items[j],alpha,verticalAlpha,r2);
    for(const [x,y,z] of nextCells){
     const other=grid.get((c.x+x)+','+(c.y+y)+','+(c.z+z));
     if(other)for(const a of c.items)for(const b of other.items)this.pair(a,b,alpha,verticalAlpha,r2)
    }
   }
  }
   for(const l of this.links){
    if(l.kind==='origin')continue;
    const {range,pull}=l.profile,r2=range*range;
    const {source:a,target:b}=l,dx=b.x-a.x,dy=b.y-a.y,dz=b.z-a.z,d2=dx*dx+dy*dy+dz*dz;
    if(d2>=r2||d2<1e-12)continue;
    const d=Math.sqrt(d2),w=falloff(d2,r2)*pull;
    const k=(l.chain?.38:weights[l.kind]??.03)/Math.sqrt(Math.max(a.degree,b.degree));
    const tension=k*w*(d-l.length)/d;
    a.vx+=dx*tension*alpha;a.vy+=dy*tension*verticalAlpha;a.vz+=dz*tension*alpha;
    b.vx-=dx*tension*alpha;b.vy-=dy*tension*verticalAlpha;b.vz-=dz*tension*alpha;

   }
  for(const p of this.nodes){
   const anchor=p.kind==='turn'?.025:.045;
   p.vx+=(p.anchorX-p.x)*anchor*alpha;p.vz+=(p.anchorZ-p.z)*anchor*alpha;
   if(p.kind==='turn')p.vy-=.16*gravity*verticalAlpha
  }
 }
 ringMid(){
  const middle=l=>(l.min+l.max)/2,users=this.layers.get('person'),events=this.layers.get('event');
  return users&&events?(middle(users)+middle(events))/2:this.nodes.find(p=>p.ring)?.initialY??0;
 }
 boundRing(initial=false){
  const mid=this.ringMid();
  for(const kind of ['word','relation']){
   const l=this.layers.get(kind);if(!l)continue;
   for(const p of l.nodes){
    const r=p.ring;if(!r||p===this.held)continue;
    l.min=mid-r.height/2;l.max=mid+r.height/2;
    p.y=initial?mid:clamp(p.y,l.min+p.r,l.max-p.r);
    const dist=Math.hypot(p.x,p.z),radius=clamp(dist,r.inner/2+p.r,r.inner/2+r.thickness-p.r);
    if(radius!==dist){p.x=dist?p.x*radius/dist:radius;p.z=dist?p.z*radius/dist:0}
   }
  }
 }
 baseLine(){
  return {pull:this.settings.pull,maxLength:this.settings.maxLength,range:this.settings.range,elasticity:this.settings.pull,...this.overrides.get('默认')}
 }
 refreshProfiles(){
  const base=this.baseLine();
  for(const [name,profile] of this.lineTypes){
   const own=this.overrides.get(name);
   Object.assign(profile,base,own);
   profile.elasticity=own?.elasticity??this.overrides.get('默认')?.elasticity??profile.pull;
  }
 }
 setLinkProfile(type,overrides){
  this.overrides.set(type,{...overrides});this.refreshProfiles();this.wake()
 }
 setForce(name,value){
  if(!Object.hasOwn(defaults,name)||!Number.isFinite(value))return;
  this.settings[name]=clamp(value,name==='maxLength'?.1:0,['maxLength','range'].includes(name)?1000:5);this.refreshProfiles();this.wake()
 }
 get awake(){return this.enabled&&!this.settled}
 wake(){this.settled=false;this.windowTicks=0;this.sim.alpha(Math.max(this.sim.alpha(),.55));this.nextStep=0}
 setEnabled(on){
  this.enabled=on;
  if(on)this.wake();
  else{this.returning.clear();for(const p of this.nodes)if(p!==this.held){p.y=clamp(p.y,p.layer.min,p.layer.max);p.vx=p.vy=p.vz=0}this.dirty=true}
 }
 setBound(id,which,value){
  const l=this.layers.get(id);
  if(!l||!Number.isFinite(value)||!['min','max'].includes(which))return;
  const next=which==='min'?Math.min(value,l.max):Math.max(value,l.min);
  this.bands.set(id,{min:which==='min'?next:l.min,max:which==='max'?next:l.max});
  if(next===l[which])return;
  l[which]=next;
  for(const p of l.nodes)if(p!==this.held&&(p.y<l.min||p.y>l.max)){p.y=clamp(p.y,l.min,l.max);p.vy=0;this.returning.delete(p)}
  this.boundRing();this.dirty=true;this.wake()
 }
 hold(id){
  const p=this.byId.get(id);if(!p)return;
  this.release();this.held=p;this.returning.delete(p);this.drag(p.x,p.y,p.z)
 }
 drag(x,y,z){
  const p=this.held;if(!p||![x,y,z].every(Number.isFinite))return;
  p.fx=p.x=x;p.fy=p.y=y;p.fz=p.z=z;this.dirty=true;if(this.enabled)this.wake()
 }
 release(){
  const p=this.held;if(!p)return;
  this.held=null;p.fx=p.fy=p.fz=null;p.vx=p.vy=p.vz=0;
  p.anchorX=p.x;p.anchorZ=p.z;
  if(this.enabled){this.returning.add(p);this.wake()}else p.y=clamp(p.y,p.layer.min,p.layer.max);
  this.boundRing();this.dirty=true
 }
 // One-sided elastic tether: real edges keep tension beyond the ordinary interaction radius.
 // Average simultaneous corrections at hubs; a held node remains exactly under the pointer.
 relaxStretch(){
  if(!this.enabled)return false;
  const c=this.corrections;c.fill(0);
  let taut=false;
  for(const {source:a,target:b,kind,profile,chain} of this.links){
   if(kind==='origin'||chain)continue;
   const limit=profile.maxLength;if(!profile.elasticity)continue;
   const dx=b.x-a.x,dy=b.y-a.y,dz=b.z-a.z,d=Math.hypot(dx,dy,dz);
   if(d<=limit)continue;
   taut=true;
   const wa=a===this.held?0:1/Math.max(1,a.degree),wb=b===this.held?0:1/Math.max(1,b.degree);
   if(!wa&&!wb)continue;
   // Structural chains carry weight. Long semantic links give more easily under
   // incompatible layer heights or title spacing, instead of crushing the whole atlas.
   const compliance=kind==='main'?1:(weights[kind]??.03)/weights.main;
   // A long reference between separate layers should not impart a large
   // impulse to both columns on the first tick.
   const extension=kind==='main'?d-limit:Math.min(d-limit,Math.max(1,limit));
   const k=(1-Math.exp(-.75*profile.elasticity))*compliance*extension/(d*(wa+wb));
   if(wa){const i=3*a.index;c[i]+=dx*k*wa;c[i+1]+=dy*k*wa;c[i+2]+=dz*k*wa}
   if(wb){const i=3*b.index;c[i]-=dx*k*wb;c[i+1]-=dy*k*wb;c[i+2]-=dz*k*wb}
  }
  if(taut)for(const p of this.nodes){
   const i=p.index*3,n=p.degree;if(!n||p===this.held)continue;
   const h=Math.sqrt(this.sim.alpha());p.x+=h*c[i]/n;p.z+=h*c[i+2]/n;
   if(!this.returning.has(p))p.y=clamp(p.y+c[i+1]/n,p.layer.min,p.layer.max)
  }
  return taut
 }
 supportChains(){
  const gravity=this.settings.gravity;
  for(const {source:a,target:b,profile,length} of this.chains){
   if(b===this.held)continue;
   const dx=b.x-a.x,dy=b.y-a.y,dz=b.z-a.z,d=Math.hypot(dx,dy,dz);
   // Inside the interaction radius a weighted round tends to hang below its
   // parent. Beyond the soft limit the tether still stretches under load.
   const guide=profile.range>d&&gravity&&profile.pull
    ? 1-Math.exp(-.48*gravity*profile.pull*falloff(d*d,profile.range**2)):0;
   const stretch=d>profile.maxLength&&profile.elasticity
    ? (1-Math.exp(-.85*profile.elasticity))*(d-profile.maxLength)/d:0;
   const lateral=1-(1-guide)*(1-stretch);
   b.x-=dx*lateral;b.z-=dz*lateral;
   const idealDrop=Math.min(length,profile.maxLength);
   const y=b.y-dy*stretch-(dy*(1-stretch)+idealDrop)*guide;
   b.y=this.returning.has(b)?y:clamp(y,b.layer.min,b.layer.max);
   b.vx*=1-lateral;b.vz*=1-lateral;b.vy*=1-lateral;
  }
 }
 step(now){
  const changed=this.dirty;this.dirty=false;
  if(!this.awake||now<this.nextStep)return changed;
  this.nextStep=now+frameTime-.8;
  if(!this.windowTicks)for(const p of this.nodes){const i=3*p.index;this.before[i]=p.x;this.before[i+1]=p.y;this.before[i+2]=p.z}
  if(this.enabled)this.sim.tick();
  for(const p of this.nodes){
   if(p===this.held)continue;
   const y=clamp(p.y,p.layer.min,p.layer.max);
   if(this.returning.has(p)&&Math.abs(y-p.y)>.012){p.y+=(y-p.y)*.28;p.vy=0}
   else{this.returning.delete(p);if(p.y!==y){p.y=y;p.vy=0}}
  }
  this.relaxStretch();this.supportChains();this.boundRing();
  if(this.gap&&this.settings.range>0)this.spaceTitles();
  // Compare the net movement over a window: competing links at a layer boundary
  // can oscillate by sub-pixel amounts around an otherwise stable equilibrium.
  if(++this.windowTicks===18){
   this.windowTicks=0;
   const tol=this.settings.gravity>0?Math.min(.025,.3*this.settings.gravity):.025;
   this.settled=this.sim.alpha()<this.sim.alphaMin() && !this.returning.size && !this.nodes.some(p=>{
    if(p===this.held)return false;
    const i=p.index*3;
    return Math.abs(p.y-this.before[i+1])>(p.kind==='turn'?tol:.06)
      ||Math.abs(p.x-this.before[i])>.06||Math.abs(p.z-this.before[i+2])>.06
   });
  }
  return true
 }
 spaceTitles(){
  const titles=this.layers.get('event')?.nodes||[],r2=this.settings.range**2;
  for(let i=0;i<titles.length;i++)for(let j=i+1;j<titles.length;j++){
   const a=titles[i],b=titles[j];if(this.held===a||this.held===b)continue;
   let dx=b.x-a.x,dz=b.z-a.z;const min=a.r+b.r+this.gap;
   if(Math.abs(dx)>=min||Math.abs(dz)>=min||dx*dx+dz*dz+(b.y-a.y)**2>=r2)continue;
   let d=Math.hypot(dx,dz);if(d>=min)continue;
   if(d<.00001){dx=.00001;dz=0;d=.00001}
   const shift=(min-d)/(2*d);a.x-=dx*shift;a.z-=dz*shift;b.x+=dx*shift;b.z+=dz*shift
  }
 }
}
