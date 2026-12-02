import {setting,saveSetting} from './preferences.js';
import {physicalInteraction} from './physical-interaction.js';
import {saveLayout} from './layout-cache.js';
import {createCameraMotion} from './camera-motion.js';
import {selectionFor} from './selection.js';
import {sphereLabel} from './atlas-layout.js';
import {graphEffects} from './graph-effects.js';
import {nodeRadius} from './volume-layout.js';
import * as THREE from 'three';
import {OrbitControls} from 'three/addons/controls/OrbitControls.js';

const colors={event:'#69dbc3',turn:'#8cbdf1',summary:'#f0bc7d',change:'#ce9cf1',facet:'#ce9cf1',person:'#ed97a8',subject:'#afbb80',relation:'#ffb36e',word:'#93d9ee'};
const kindNames={event:'事件',turn:'对话轮',summary:'总结',facet:'人格',change:'人格变化',person:'用户',subject:'曲目',relation:'信息关系',word:'文字元素'};
const titleKey=kind=>kind==='change'?'facet':kind;
const defaultFocusDistance=18;
function updateTag(tag,node){
 const caption=sphereLabel(node);
 if(tag.textContent!==caption)tag.textContent=caption;
 const title=node.impressionCaption?caption:node.title||node.label;
 if(tag.getAttribute('aria-label')!==title)tag.setAttribute('aria-label',title);
}
export function createTree(canvas,labels,onPick){
 const surface=canvas.parentElement,tooltip=document.getElementById('nodeTooltip');
 let pointer=null,tipNode=null,tipWidth=0,tipHeight=0;
 const scene=new THREE.Scene(),camera=new THREE.PerspectiveCamera(39,1,.05,250);
 let renderer;
 try{renderer=new THREE.WebGLRenderer({canvas,alpha:true,antialias:true,powerPreference:'low-power'})}catch{}
 const cube=new THREE.BoxGeometry(1.75,1.75,1.75);
 const geo=new THREE.SphereGeometry(1,18,12), material=new THREE.MeshStandardMaterial({roughness:.32,metalness:.15});
 const halo=new THREE.Mesh(new THREE.TorusGeometry(1,.045,6,36),new THREE.MeshBasicMaterial({color:0xffffff}));
 scene.add(halo);halo.visible=false;
 const fadedMaterial=new THREE.MeshBasicMaterial({color:0xb5c3cf,transparent:true,opacity:.19,depthWrite:false});
 const fog=new THREE.Fog(0x14232d,1,100),projected=new THREE.Vector3();
 const backButton=document.getElementById('cameraBack'),focusButton=document.getElementById('cameraFocus');
 const distanceInput=document.getElementById('focusDistance');
 let focusDistance=setting('focusDistance',defaultFocusDistance);
 distanceInput.value=focusDistance;
 distanceInput.disabled=!renderer;
 distanceInput.onchange=()=>{
  if(!distanceInput.validity.valid||!Number.isFinite(distanceInput.valueAsNumber)){
   distanceInput.value=focusDistance;return;
  }
  focusDistance=distanceInput.valueAsNumber;
  saveSetting('focusDistance',focusDistance);
  if(active)focus(active);
 };
 distanceInput.onkeydown=e=>{if(e.key==='Enter')distanceInput.blur()};
 const meshes=[],foreground=[];
 let ringGuide=null;
 let motion,ordered=[],dragged=false,lastReleaseMoved=false;
 const pointers=new Set(),hiddenTitles=new Set(Object.keys(kindNames).map(titleKey).filter(k=>!setting('title.'+k,true)));
 function titleControls(host,kinds){
  const caption=document.createElement('strong');caption.className='title-caption';caption.textContent='球体标题';
  host.setAttribute('role','group');host.setAttribute('aria-label','球体标题');
  host.replaceChildren(caption,...kinds.map(kind=>{
   const key=titleKey(kind),name=kindNames[kind],b=document.createElement('button');
   b.type='button';b.className='title-toggle';b.dataset.kind=kind;b.textContent=name;
   b.style.setProperty('--c',colors[kind]);b.setAttribute('aria-label',name+'标题');
   b.setAttribute('aria-pressed',String(!hiddenTitles.has(key)));
   b.onclick=()=>{
    const off=!hiddenTitles.has(key);
    if(off)hiddenTitles.add(key);else hiddenTitles.delete(key);
    saveSetting('title.'+key,!off);
    b.setAttribute('aria-pressed',String(!off));
    for(const o of points)if(titleKey(o.kind)===key)o.tag.dataset.titleOff=String(off);
    invalidate();
   };
   return b;
  }));
 }
 const ray=new THREE.Raycaster(),bounds=new THREE.Box3(),center=new THREE.Vector3(),size=new THREE.Vector3();
 let controls,points=[],byId=new Map(),edges=[],wires=[],lit=null,active='',volume=null,hover='',neighbors=new Set(),frame=0,down,pressedLabel='',releasedId='',focusId='';
 if(renderer){
  renderer.setPixelRatio(Math.min(2,devicePixelRatio));controls=new OrbitControls(camera,surface);
  controls.addEventListener('change',invalidate);controls.minDistance=1.5;
  controls.enableDamping=!matchMedia('(prefers-reduced-motion: reduce)').matches;
  controls.dampingFactor=.16;controls.rotateSpeed=.72;controls.panSpeed=.85;controls.zoomSpeed=.8;
  controls.zoomToCursor=true;controls.screenSpacePanning=true;
  motion=createCameraMotion(camera,controls,invalidate,backButton);
  scene.add(new THREE.HemisphereLight(0xf4f6ff,0x43556a,2));
  const light=new THREE.DirectionalLight(0xffffff,3);light.position.set(-4,6,9);scene.add(light);
 }
 let physicsTimer=0,pickBoundsDirty=false,previewType='默认';
 const physical=renderer?physicalInteraction({surface,canvas,camera,scene,pickAt,invalidate,colors,onLineType:previewLines,onDrag(moving){
  if(moving){dragged=true;clearHover();canvas.style.cursor='grabbing'}else canvas.style.cursor='grab';
 }}):null;
 if(!physical)for(const id of ['physicsToggle','physicsLayer','floorY','ceilingY','forceRange','lineRange','lineType','linkElastic','lineInherit','linkMax','springPull','nodeRepel','turnGravity'])document.getElementById(id).disabled=true;
 const arrowGeometry=new THREE.ConeGeometry(.12,.36,7),arrowTransform=new THREE.Object3D(),direction=new THREE.Vector3(),up=new THREE.Vector3(0,1,0);
 function updateArrows(line){
  const arrows=line.userData.arrows;
  if(!arrows)return;
  arrows.userData.pairs.forEach(([from,to],i)=>{
   direction.subVectors(to.vector,from.vector);
   const length=direction.length(),scale=Math.min(1,Math.max(0,length-from.radius-to.radius)/.36);
   direction.normalize();arrowTransform.position.copy(to.vector).addScaledVector(direction,-to.radius-.18*scale);
   arrowTransform.quaternion.setFromUnitVectors(up,direction);arrowTransform.scale.setScalar(scale);arrowTransform.updateMatrix();
   arrows.setMatrixAt(i,arrowTransform.matrix);
  });
  arrows.instanceMatrix.needsUpdate=true;
 }
 function syncLine(line){
  if(!line)return;
  const attr=line.geometry.attributes.position,arr=attr.array;
  line.userData.ends.forEach((o,i)=>o.vector.toArray(arr,i*3));attr.needsUpdate=true;updateArrows(line);
 }
 function syncPhysics(model){
  if(!meshes.length)return;
  bounds.makeEmpty();
  for(const [i,o] of points.entries()){
   const p=model.nodes[i];o.vector.set(p.x,p.y,p.z);bounds.expandByPoint(o.vector);
  }
  for(const m of [...meshes,...foreground]){
   m.userData.nodes.forEach((o,i)=>o.vector.toArray(m.instanceMatrix.array,16*i+12));
   m.instanceMatrix.needsUpdate=true;
  }
  pickBoundsDirty=true;bounds.getCenter(center);bounds.getSize(size);
  if(active&&byId.has(active))halo.position.copy(byId.get(active).vector);
  wires.forEach(syncLine);syncLine(lit);
 }
 function invalidate(){if(!frame)frame=requestAnimationFrame(draw)}
 const effects=graphEffects(document.getElementById('effectCanvas'),document.getElementById('effectStatus'),invalidate);
 function animateHits(ids,label,expand=false){
  const hit=new Set(ids.filter(id=>byId.has(id)));
  if(!hit.size)return false;
  for(const [a,b,,reason] of edges)if(reason==='题目答案'&&hit.has(a)&&hit.has('question:'+a.slice(5)))hit.add(b);
  let routes=edges.filter(([a,b])=>hit.has(a)&&hit.has(b));
  if(expand||!routes.length)routes=edges.filter(([a,b])=>hit.has(a)||hit.has(b));
  const connected=routes
   .sort((a,b)=>Number(byId.get(b[0]).onScreen&&byId.get(b[1]).onScreen)-Number(byId.get(a[0]).onScreen&&byId.get(a[1]).onScreen)).slice(0,24);
  effects.play('search',[...hit].map(id=>byId.get(id)),connected.map(([a,b])=>[byId.get(a),byId.get(b)]),label);
  return true;
 }
 function births(ids){
  const fresh=ids.map(id=>byId.get(id)).filter(Boolean);
  effects.play('birth',fresh,[],'新增 '+fresh.length+' 个节点')
 }
 function turnUpdates(ids){
  effects.play('update',ids.map(id=>byId.get(id)).filter(Boolean),[],'对话轮收到新消息')
 }
 let previewTimer=0;
 const preview=document.getElementById('previewEffects');preview.disabled=!renderer;
 preview.onclick=()=>{
  const nearCenter=p=>Math.hypot(p.px-canvas.clientWidth/2,p.py-canvas.clientHeight/2);
  const edge=edges.filter(([a,b])=>byId.get(a).onScreen&&byId.get(b).onScreen)
   .sort((l,r)=>nearCenter(byId.get(l[0]))-nearCenter(byId.get(r[0])))
   .find(([a,b])=>Math.hypot(byId.get(a).px-byId.get(b).px,byId.get(a).py-byId.get(b).py)>24);
  const node=(active&&byId.get(active)?.onScreen&&byId.get(active))||byId.get(edge?.[0])||points.find(p=>p.onScreen);
  if(!node)return;
  clearTimeout(previewTimer);effects.clear();effects.play('birth',[node],[],'预览 · 新节点扩散');
  previewTimer=setTimeout(()=>animateHits([node.id],'预览 · 检索沿线传播',true),1150)
 };
 function draw(now){
  frame=0;if(!renderer||!canvas.clientHeight||!canvas.clientWidth)return;
  const sim=physical?.model;
  const wasAwake=sim?.awake;
  if(sim?.step(now))syncPhysics(sim);
  if(wasAwake&&!sim.awake)saveLayout(sim);
  if(sim?.awake&&!physicsTimer)physicsTimer=setTimeout(()=>{physicsTimer=0;invalidate()},Math.max(1,sim.nextStep-performance.now()));
  motion.step(now);
  const w=canvas.clientWidth,h=canvas.clientHeight;
  if(canvas.width!==Math.floor(w*renderer.getPixelRatio())||canvas.height!==Math.floor(h*renderer.getPixelRatio()))renderer.setSize(w,h,false);
  camera.aspect=w/h;camera.updateProjectionMatrix();
  if(volume){const d=camera.position.distanceTo(controls.target);fog.near=Math.max(0,d-volume.radius*.65);fog.far=Math.max(fog.near+1,d+volume.radius*2.4);scene.fog=fog}else scene.fog=null;
  halo.quaternion.copy(camera.quaternion);renderer.render(scene,camera);
  const focalPixels=h/(2*Math.tan(THREE.MathUtils.degToRad(camera.fov/2)));
  const occupied=[],distance=camera.position.distanceTo(controls.target);
  for(const o of ordered){
   const v=projected.copy(o.vector).project(camera);
   o.depth=v.z;
   const cameraDepth=2*camera.near*camera.far/(camera.far+camera.near-v.z*(camera.far-camera.near));
   o.hitRadius=Math.max(5.5,focalPixels*o.radius*(o.id===active?1.26:1.1)/cameraDepth);
   o.px=(v.x+1)*w/2;o.py=(1-v.y)*h/2;
   o.onScreen=v.z>=-1&&v.z<=1&&Math.abs(v.x)<=1&&Math.abs(v.y)<=1;
   const width=Math.min(145,12+sphereLabel(o).length*11);
   const x=Math.max(2,Math.min(w-width-2,o.px+6)),y=o.py+7;
   let hidden=hiddenTitles.has(titleKey(o.kind))||!o.onScreen||y>h-16||(active&&o.rank>2&&o.id!==hover);
   if(volume&&!hidden){
    const rank=o.id===hover?1:o.rank;
    if(distance>30&&rank>3)hidden=true;
    if(rank>1&&!hidden){
     const padding=distance>38?14:3;
     hidden=occupied.some(b=>Math.abs(b.y-y)<18+padding && b.x<x+width+padding && x<b.x+b.width+padding);
    }
   }
   if(o.tag.hidden!==Boolean(hidden))o.tag.hidden=Boolean(hidden);
   if(!hidden){occupied.push({x,y,width});const left=Math.round(x),top=Math.round(y);if(o.left!==left){o.tag.style.left=left+'px';o.left=left}if(o.top!==top){o.tag.style.top=top+'px';o.top=top}}
  }
  effects.draw(now,w,h);
  if(active&&pointer)updateTooltip();
 }
 const ro=new ResizeObserver(()=>{tipWidth=0;invalidate()});ro.observe(canvas.parentElement);
 function move(x,y,z,d,side=true,options){
  if(!controls)return;
  const target=new THREE.Vector3(x,y,z),direction=new THREE.Vector3(side?0:.20,side?0:(volume ? .62 : .10),1).normalize();
  motion.go({target,eye:target.clone().addScaledVector(direction,d)},options);
 }
 function fitAll(options){
  const aspect=canvas.clientWidth/Math.max(1,canvas.clientHeight);
  if(volume){
   const offset=new THREE.Vector3(.20,.62,1).normalize(),right=new THREE.Vector3().crossVectors(camera.up,offset).normalize(),
    up=new THREE.Vector3().crossVectors(offset,right),tan=Math.tan(THREE.MathUtils.degToRad(camera.fov/2));
   let d=2;
   for(const p of points){
    const v=p.vector.clone().sub(center),front=v.dot(offset)+p.radius;
    d=Math.max(d,front+Math.max((Math.abs(v.dot(right))+1)/(tan*Math.max(.2,aspect)),(Math.abs(v.dot(up))+1)/tan));
   }
   move(center.x,center.y,center.z,d*1.06,false,options);return
  }
  move(center.x,center.y,center.z,Math.max(2,size.y/2+1,(size.x/2+1)/Math.max(.2,aspect))*3.1+size.z,false,options);
 }
 function focus(id){
  const o=byId.get(id);if(!o)return;
  focusId=id;const p=o.vector;
  if(!controls)return;
  const target=p.clone();if(volume&&o.kind==='event')target.y-=1.15;
  const direction=camera.position.clone().sub(controls.target).normalize();
  motion.go({target,eye:target.clone().addScaledVector(direction,focusDistance)});
 }
 function reset(){if(volume&&focusId)focus(focusId);else fitAll()}
 function wire(list,color,opacity){
  if(!list.length)return null;
  const ends=list.flatMap(([a,b])=>[byId.get(a),byId.get(b)]);
  const coords=new Float32Array(ends.length*3);ends.forEach((o,i)=>o.vector.toArray(coords,i*3));
  const geometry=new THREE.BufferGeometry();geometry.setAttribute('position',new THREE.Float32BufferAttribute(coords,3));
  const line=new THREE.LineSegments(geometry,new THREE.LineBasicMaterial({color,transparent:true,opacity,depthWrite:false}));
  line.userData.opacity=opacity;line.userData.ends=ends;line.frustumCulled=false;scene.add(line);
  const pairs=list.filter(e=>['信息原文','收录题目','作答','题目答案'].includes(e[3])).map(([a,b])=>[byId.get(a),byId.get(b)]);
  if(pairs.length){
   const arrows=new THREE.InstancedMesh(arrowGeometry,new THREE.MeshBasicMaterial({color,transparent:true,opacity,depthWrite:false}),pairs.length);
   arrows.userData.pairs=pairs;arrows.frustumCulled=false;line.userData.arrows=arrows;line.add(arrows);updateArrows(line);
  }
  return line;
 }
 function drop(line){if(line){scene.remove(line);const arrows=line.userData.arrows;if(arrows){arrows.material.dispose();arrows.dispose()}line.geometry.dispose();line.material.dispose()}}
 function paintWires(){
  const filtered=previewType!=='默认';
  let count=0;
  for(const w of wires){
   const match=filtered&&w.userData.type===previewType;
   w.visible=!w.userData.origin||w.userData.type==='信息原文'||match;
   w.material.color.set(match?0xffd277:w.userData.color);
   w.material.opacity=match?1:w.userData.opacity*(filtered?.13:active?.22:1);
   const arrows=w.userData.arrows;if(arrows){arrows.material.color.copy(w.material.color);arrows.material.opacity=w.material.opacity}
   w.renderOrder=match?2:0;
   if(match)count+=w.userData.ends.length/2;
  }
  if(lit)lit.visible=!filtered;
  invalidate();return count;
 }
 function previewLines(type){previewType=type;return paintWires()}
 function clearMeshes(group){
  for(const m of group){scene.remove(m);m.dispose()}
  group.length=0;
 }
 function addMeshes(group,nodes,selected){
  for(const shape of [geo,cube]){
   const members=nodes.filter(n=>(n.kind==='relation')===(shape===cube));
   if(!members.length)continue;
   const m=new THREE.InstancedMesh(shape,material,members.length),t=new THREE.Object3D();
   m.userData.nodes=members;m.frustumCulled=false;m.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
   members.forEach((n,i)=>{
    t.position.copy(n.vector);t.scale.setScalar(n.radius*(selected?(n.id===active?1.26:1.1):1));t.updateMatrix();
    m.setMatrixAt(i,t.matrix);m.setColorAt(i,new THREE.Color(selected&&n.id===active?'#ffe7ad':colors[n.kind]));
   });
   m.computeBoundingSphere();scene.add(m);group.push(m);
  }
 }
 function ringPreview(on){
  drop(ringGuide);ringGuide=null;
  if(on&&volume?.ring){
   const verts=[],ring=volume.ring,mid=physical?.model?.ringMid()??volume.userHeight/2;
   for(const r of [ring.inner/2,ring.inner/2+ring.thickness]){
    for(let i=0;i<72;i++){
     const a=i*Math.PI/36,b=(i+1)*Math.PI/36,x=r*Math.cos(a),z=r*Math.sin(a);
     for(const h of [-ring.height/2,ring.height/2])verts.push(x,mid+h,z,r*Math.cos(b),mid+h,r*Math.sin(b));
     if(i%9===0)verts.push(x,mid-ring.height/2,z,x,mid+ring.height/2,z);
    }
   }
   const g=new THREE.BufferGeometry();g.setAttribute('position',new THREE.Float32BufferAttribute(verts,3));
   ringGuide=new THREE.LineSegments(g,new THREE.LineBasicMaterial({color:0x93d9ee,transparent:true,opacity:.46}));scene.add(ringGuide);
  }
  invalidate()
 }
 function updateLabels(){
  ordered=[...points];
  for(const o of ordered){
   const selected=o.id===active, near=neighbors.has(o.id);
   o.rank=selected?0:near?2:!active&&(o.kind==='person'||o.kind==='facet')?2:o.kind==='event'?3:4;
   if(active)o.tag.removeAttribute('title');else o.tag.title=o.title||o.label;
   o.tag.dataset.state=selected?'selected':near?'neighbor':active?'muted':'normal';
   o.tag.setAttribute('aria-pressed',String(selected));
  }
  ordered.sort((a,b)=>a.rank-b.rank);
 }
 function select(id){
  clearHover();
  active=byId.has(id)?id:'';
  const o=byId.get(active);halo.visible=!!o;
  focusButton.disabled=!o||!renderer;
  if(o){halo.position.copy(o.vector);halo.scale.setScalar(o.radius*1.55)}
  const selection=selectionFor(active,byId,edges);
  const linked=selection.linked;neighbors=selection.neighbors;
  clearMeshes(foreground);
  for(const m of meshes)m.material=o?fadedMaterial:material;
  if(o)addMeshes(foreground,[...new Set([active,...neighbors])].map(id=>byId.get(id)),true);
  drop(lit);lit=wire(linked,0xffda95,.98);paintWires();updateLabels()
 }
 focusButton.onclick=()=>{if(active)focus(active)};
 function updateMetadata(nodes,links){
  if(nodes.length!==points.length||links.length!==edges.length)return false;
  if(links.some((e,i)=>e.length!==edges[i].length||e.some((v,j)=>v!==edges[i][j])))return false;
  if(nodes.some(n=>byId.get(n.id)?.kind!==n.kind))return false;
  for(const n of nodes){
   const o=byId.get(n.id);
   updateTag(o.tag,n);
   Object.assign(o,n);
  }
  clearHover();invalidate();return true;
 }
 function show(nodes,links,options={}){
  const keep=options.preserveCamera?active:null;
  const reuse=options.preservePositions&&nodes.length;
  const oldNodes=reuse?new Map(byId):new Map();
  const oldWires=reuse?new Map(wires.map(w=>[w.userData.type,w])):new Map();
  const wasCool=physical?.model?.sim.alpha()??.65;
  const positions=options.preservePositions?new Map((physical?.model?.nodes||[]).map(p=>[p.id,[p.x,p.y,p.z,p.anchorX,p.anchorZ,p.vx,p.vy,p.vz]])):null;
  clearTimeout(previewTimer);
  if(!reuse)effects.clear();
  clearTimeout(physicsTimer);physicsTimer=0;physical?.bind([],[],null);if(!options.preserveCamera)motion?.clear();clearMeshes(foreground);ringPreview(false);focusButton.disabled=true;
  volume=options.volume||null;if(!options.preserveCamera)focusId='';clearHover();neighbors.clear();if(!reuse)clearMeshes(meshes);
  if(!reuse)wires.forEach(drop);drop(lit);lit=null;wires=[];halo.visible=false;active='';
  points=[];ordered=[];byId=new Map();bounds.makeEmpty();if(!reuse)labels.replaceChildren();labels.classList.toggle('no-gl',!renderer);
  if(!nodes.length){edges=[];invalidate();return}
  const fragment=document.createDocumentFragment();
  for(const [i,n] of nodes.entries()){
   const radius=nodeRadius(n),vector=new THREE.Vector3(...n.position);
   bounds.expandByPoint(vector);
   const prior=oldNodes.get(n.id);
   if(prior&&prior.kind===n.kind){
    oldNodes.delete(n.id);Object.assign(prior,n);updateTag(prior.tag,n);
    points.push(prior);byId.set(prior.id,prior);continue
   }
   const tag=document.createElement('button');tag.type='button';tag.className='sphere-label';updateTag(tag,n);
   tag.dataset.kind=n.kind;tag.dataset.node=n.id;tag.dataset.titleOff=String(hiddenTitles.has(titleKey(n.kind)));tag.onclick=e=>{if(!renderer||e.detail===0)onPick(n.id)};
   tag.style.setProperty('--ink',colors[n.kind]);fragment.append(tag);
   const o={...n,radius,vector,tag};points.push(o);byId.set(n.id,o);
  }
  for(const n of oldNodes.values())n.tag.remove();
  labels.append(fragment);
  const retained=new Set();
  for(const m of [...meshes]){
   const expected=points.filter(n=>(n.kind==='relation')===(m.geometry===cube));
   if(expected.length===m.count&&expected.every(n=>m.userData.nodes.includes(n))){
    for(const n of expected)retained.add(n);
    m.material=material;
   }else{scene.remove(m);m.dispose();meshes.splice(meshes.indexOf(m),1)}
  }
  addMeshes(meshes,points.filter(n=>!retained.has(n)),false);bounds.getSize(size);bounds.getCenter(center);
  edges=links.filter(([a,b])=>byId.has(a)&&byId.has(b));
  physical?.bind(nodes,edges,volume,options.prepared);
  const tints={information:[0x83c9cf,.65],origin:[0xd7b789,.45],main:[0x78c4cb,volume?.34:.77],participant:[0xc9819e,.13],cross:[0xb5ad78,.19],identity:[0xa4a2bd,.075],facet:[0xc196e5,.42]};
  const batches=new Map();
  for(const [i,edge] of edges.entries()){
   const type=physical?.model?.links[i].type||edge[3]||'结构连接';
   if(!batches.has(type))batches.set(type,[]);
   batches.get(type).push(edge);
  }
  for(const [type,list] of batches){
   const old=oldWires.get(type);
   if(old&&old.userData.ends.length===list.length*2&&list.every(([a,b],i)=>old.userData.ends[2*i]===byId.get(a)&&old.userData.ends[2*i+1]===byId.get(b))){
    wires.push(old);oldWires.delete(type);continue;
   }
   const [color,opacity]=tints[list[0][2]||'main']||tints.cross;
   const line=wire(list,color,type==='信息原文'?.21:opacity);line.userData.type=type;line.userData.origin=list[0][2]==='origin';line.userData.color=color;wires.push(line);
  }
  for(const w of oldWires.values())drop(w);
  if(physical)physical.paintLine();
  if(controls){controls.maxDistance=Math.max(100,size.length()*8+80);camera.far=controls.maxDistance*2.5;camera.updateProjectionMatrix()}
  if(positions&&physical?.model){
   for(const p of physical.model.nodes)if(positions.has(p.id))[p.x,p.y,p.z,p.anchorX,p.anchorZ,p.vx,p.vy,p.vz]=positions.get(p.id);
   physical.model.sim.alpha(Math.max(.08,wasCool));
   physical.model.boundRing();
  }
  if(physical?.model)syncPhysics(physical.model);
  updateLabels();if(!options.preserveCamera)fitAll({record:false,animate:false});else if(keep)select(keep);
  invalidate()
 }
 function nearPointer(e){
  const r=canvas.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top;
  let best=null,distance=7;
  for(const o of points)if(o.onScreen){const d=Math.hypot(o.px-x,o.py-y);if(d<distance){best=o;distance=d}}
  return best;
 }
 function pickAt(e){
  if(!renderer||!meshes.length)return null;
  const r=canvas.getBoundingClientRect();
  ray.setFromCamera(new THREE.Vector2((e.clientX-r.left)/r.width*2-1,1-(e.clientY-r.top)/r.height*2),camera);
  if(pickBoundsDirty){for(const m of [...meshes,...foreground])m.computeBoundingSphere();pickBoundsDirty=false}
  const h=ray.intersectObjects(foreground,false)[0]||ray.intersectObjects(meshes,false)[0];
  return h?h.object.userData.nodes[h.instanceId].id:nearPointer(e)?.id||null;

 }
 function hideTooltip(){
  if(tipNode){tipNode.tag.removeAttribute('aria-describedby');tipNode=null}
  tooltip.hidden=true;
 }
 function clearHover(){pointer=null;hover='';hideTooltip();canvas.style.cursor='grab'}
 function updateTooltip(){
  const rect=surface.getBoundingClientRect(),x=pointer.x-rect.left,y=pointer.y-rect.top;
  if(x<0||y<0||x>=rect.width||y>=rect.height){clearHover();return}
  const target=document.elementFromPoint(pointer.x,pointer.y);
  let node=byId.get(target?.closest('.sphere-label')?.dataset.node);
  if(!node&&target===canvas){
   let best=Infinity;
   for(const id of neighbors){
    const candidate=byId.get(id);
    if(!candidate.onScreen)continue;
    const d=Math.hypot(candidate.px-x,candidate.py-y);
    if(d<=candidate.hitRadius&&candidate.depth<best){node=candidate;best=candidate.depth}
   }
  }
  if(!node||(node.id!==active&&!neighbors.has(node.id))){hover='';hideTooltip();canvas.style.cursor='grab';return}
  hover=node.id;canvas.style.cursor='pointer';
  if(tipNode!==node||!tipWidth){
   hideTooltip();tipNode=node;
   tooltip.firstElementChild.textContent=node.impressionCaption?sphereLabel(node):node.title||node.label;
   tooltip.lastElementChild.textContent=node.when||'时间未记录';
   node.tag.setAttribute('aria-describedby',tooltip.id);
   tooltip.hidden=false;tipWidth=tooltip.offsetWidth;tipHeight=tooltip.offsetHeight;
  }
  const left=x+14+tipWidth<=rect.width?x+14:x-12-tipWidth;
  const top=y+14+tipHeight<=rect.height?y+14:y-12-tipHeight;
  tooltip.style.left=Math.max(4,left)+'px';tooltip.style.top=Math.max(4,top)+'px';
 }
 surface.addEventListener('pointermove',e=>{
  if(down&&Math.hypot(e.clientX-down[0],e.clientY-down[1])>5)dragged=true;
  if(e.buttons||e.pointerType==='touch'){clearHover();return}
  if(active){
   pointer={x:e.clientX,y:e.clientY};
   if(renderer)invalidate();else updateTooltip();
  }else if(volume){
   const o=nearPointer(e);if((o?.id||'')!==hover){hover=o?.id||'';canvas.style.cursor=o?'pointer':'grab';invalidate()}
  }
 });
 surface.addEventListener('pointerleave',()=>{clearHover();invalidate()});
 surface.addEventListener('pointerdown',e=>{
  clearHover();
  pressedLabel=e.target.closest?.('.sphere-label')?.dataset.node||'';
  pointers.add(e.pointerId);
  if(pointers.size===1){down=[e.clientX,e.clientY];dragged=e.button!==0}else dragged=true;
 });
 surface.addEventListener('pointercancel',e=>{pointers.delete(e.pointerId);dragged=true;down=null});
 surface.addEventListener('pointerup',e=>{
  pointers.delete(e.pointerId);lastReleaseMoved=dragged;
  if(!renderer||!down||dragged||pointers.size||e.button!==0||e.shiftKey||e.ctrlKey||e.metaKey)return;
  down=null;releasedId=pressedLabel||pickAt(e);onPick(releasedId)
 });
 // OrbitControls may release capture outside the surface or lose focus mid-drag.
 const release=e=>pointers.delete(e.pointerId);
 window.addEventListener('pointerup',release);
 window.addEventListener('pointercancel',release);
 surface.addEventListener('lostpointercapture',release);
 window.addEventListener('blur',()=>{pointers.clear();down=null});
 surface.addEventListener('dblclick',e=>{if(!lastReleaseMoved){const id=releasedId||pickAt(e);if(id)focus(id)}});
 function shortcuts(e){
  if(!canvas.clientWidth||e.target.closest?.('input,textarea,select,[contenteditable=true]'))return;
  if(e.key==='Escape'){onPick(null);canvas.focus({preventScroll:true});e.preventDefault()}
  if(e.key.toLowerCase()==='f'&&active&&!e.ctrlKey&&!e.metaKey){focus(active);e.preventDefault()}
 }
 document.addEventListener('keydown',shortcuts);
 window.addEventListener('pagehide',()=>{document.removeEventListener('keydown',shortcuts);show([],[]);cancelAnimationFrame(frame);ro.disconnect();physical?.dispose();motion?.dispose();controls?.dispose();geo.dispose();cube.dispose();arrowGeometry.dispose();material.dispose();fadedMaterial.dispose();halo.geometry.dispose();halo.material.dispose();renderer?.dispose()},{once:true});
 return {show,prepareAtlas:physical?.prepareAtlas,get hasAtlas(){return Boolean(volume&&points.length)},updateMetadata,select,reset,fitAll,focus,ringPreview,animateHits,births,turnUpdates,get selected(){return active},get interacting(){return pointers.size>0},titleControls,resetSettings(){focusDistance=defaultFocusDistance;distanceInput.value=focusDistance;hiddenTitles.clear();previewType='默认';physical?.resetSettings()}};
}
