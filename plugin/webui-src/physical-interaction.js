import {setting,saveSetting,flushSettings} from './preferences.js';
import * as THREE from 'three';
import {LayerPhysics,defaults} from './layer-physics.js';
import {linePicker} from './line-picker.js';
import {topologyKey,restoreLayout,saveLayout,rest} from './layout-cache.js';

// Camera gestures and node dragging share a surface. Consume only the moves of an
// unmodified primary pointer that started on a node; OrbitControls still sees the
// pointer lifecycle and can take over a two-finger gesture.
export function physicalInteraction({surface,canvas,camera,scene,pickAt,invalidate,colors,onLineType,onDrag}){
 const get=id=>document.getElementById(id),toggle=get('physicsToggle'),select=get('physicsLayer'),
  lower=get('floorY'),upper=get('ceilingY');
 const geometry=new THREE.CircleGeometry(1,96);
 const disc=new THREE.Mesh(geometry,new THREE.MeshBasicMaterial({side:THREE.DoubleSide,fog:false}));
 disc.rotation.x=-Math.PI/2;disc.visible=false;scene.add(disc);
 const bands={atlas:new Map(),event:new Map()},settings={...defaults},profiles=new Map(),typeSelect=get('lineType'),ray=new THREE.Raycaster(),plane=new THREE.Plane();
 const normal=new THREE.Vector3(),hit=new THREE.Vector3(),offset=new THREE.Vector3(),point=new THREE.Vector2();
 const pointers=new Set(), listeners=new AbortController(),signal=listeners.signal;
 let model=null,enabled=setting('physics',true),press=null,view='atlas';
 toggle.textContent=enabled?'物理：开':'物理：关';toggle.setAttribute('aria-pressed',String(enabled));
 for(const name of Object.keys(defaults))settings[name]=setting('force.'+name,defaults[name]);
 for(const mode of ['atlas','event'])for(const kind of Object.keys(colors)){
  const band=setting('band.'+mode+'.'+kind,null);if(band)bands[mode].set(kind,band)
 }
 function rayAt(e){
  const rect=canvas.getBoundingClientRect();
  point.set((e.clientX-rect.left)/rect.width*2-1,1-(e.clientY-rect.top)/rect.height*2);
  ray.setFromCamera(point,camera);
  return ray.ray.intersectPlane(plane,hit)
 }
 function release(){
  if(press?.dragging){model.release();saveLayout(model);onDrag(false);invalidate()}
  press=null;
 }
 function begin(e){
  pointers.add(e.pointerId);
  if(pointers.size>1){release();return}
  if(!model||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey)return;
  const id=e.target.closest?.('.sphere-label')?.dataset.node||pickAt(e),p=model.byId.get(id);
  if(!p)return;
  const position=new THREE.Vector3(p.x,p.y,p.z);
  camera.getWorldDirection(normal);plane.setFromNormalAndCoplanarPoint(normal,position);
  if(!rayAt(e))return;
  offset.copy(position).sub(hit);
  press={id,pointer:e.pointerId,x:e.clientX,y:e.clientY,dragging:false}
 }
 function move(e){
  if(!press||press.pointer!==e.pointerId||!e.buttons)return;
  e.stopImmediatePropagation();
  if(!press.dragging){
   if(Math.hypot(e.clientX-press.x,e.clientY-press.y)<=5)return;
   press.dragging=true;model.hold(press.id);onDrag(true)
  }
  if(rayAt(e)){hit.add(offset);model.drag(hit.x,hit.y,hit.z);invalidate()}
 }
 function end(e){pointers.delete(e.pointerId);if(press?.pointer===e.pointerId)release()}
 for(const [event,fn] of [['pointerdown',begin],['pointermove',move],['pointerup',end],['pointercancel',end],['lostpointercapture',end]]){
  surface.addEventListener(event,fn,{capture:true,signal})
 }
 function hideDisc(){disc.visible=false;invalidate()}
 function preview(which){
  const l=model?.layers.get(select.value);if(!l)return;
  // This disk visualizes height only. Its drawn radius follows the current extent of the layer.
  const radius=l.nodes.reduce((r,p)=>Math.max(r,Math.hypot(p.x,p.z)+p.r+1),2.5);
  disc.position.set(0,l[which],0);disc.scale.setScalar(radius);
  disc.material.color.set(colors[l.nodes[0].kind]);disc.visible=true;invalidate()
 }
 function boundsToInputs(){
  const l=model?.layers.get(select.value);if(!l)return;
  lower.value=l.min;upper.value=l.max;
  lower.max=l.max;upper.min=l.min;
 }
 select.onchange=()=>{hideDisc();boundsToInputs();saveSetting('layer.'+view,select.value)};
 function numberField(input,read,apply,which){
  let grip=null;
  const step=Number(input.step);
  input.title='直接输入，或按住向上增加、向下减小';
  function update(value,normalize=false){
   if(Number.isFinite(value))apply(value);
   if(normalize)input.value=read();
   if(which&&model){const l=model.layers.get(select.value);lower.max=l.max;upper.min=l.min;preview(which)}
   invalidate()
  }
  input.addEventListener('pointerdown',e=>{
   if(e.button!==0||!model)return;
   grip={id:e.pointerId,y:e.clientY,value:read(),dragged:false};
   input.setPointerCapture(e.pointerId);
   if(which)preview(which);
  },{signal});
  input.addEventListener('pointermove',e=>{
   if(!grip||grip.id!==e.pointerId||!e.buttons)return;
   const dy=grip.y-e.clientY;
   if(!grip.dragged&&Math.abs(dy)<4)return;
   grip.dragged=true;e.preventDefault();
   update(Number((grip.value+Math.round(dy/5)*step).toFixed(1)),true)
  },{signal});
  function pointerEnd(e){
   if(!grip||grip.id!==e.pointerId)return;
   grip=null;hideDisc();flushSettings()
  }
  for(const ev of ['pointerup','pointercancel','lostpointercapture'])input.addEventListener(ev,pointerEnd,{signal});
  input.addEventListener('input',()=>{if(model)update(input.valueAsNumber)},{signal});
  input.addEventListener('keydown',e=>{
   if(e.key==='Enter'||e.key==='Escape'){input.value=read();hideDisc();flushSettings()}
   else if(which&&(e.key==='ArrowUp'||e.key==='ArrowDown'))preview(which)
  },{signal});
  input.addEventListener('keyup',e=>{if(e.key.startsWith('Arrow'))hideDisc()},{signal});
  input.addEventListener('change',()=>{if(model)input.value=read();flushSettings()},{signal});
  input.addEventListener('blur',()=>{grip=null;if(model)input.value=read();hideDisc();flushSettings()},{signal})
 }
 for(const [input,which] of [[lower,'min'],[upper,'max']]){
  numberField(input,()=>model.layers.get(select.value)[which],v=>{
   model.setBound(select.value,which,v);saveSetting('band.'+view+'.'+select.value,bands[view].get(select.value),false)
  },which)
 }
 const forces={forceRange:'range',nodeRepel:'repel',turnGravity:'gravity'};
 const fields={lineRange:'range',linkMax:'maxLength',springPull:'pull',linkElastic:'elasticity'};
 const limits={range:[0,1000],maxLength:[.1,1000],pull:[0,5],elasticity:[0,5]};
 function values(){return typeSelect.value==='默认'?model.baseLine():model.lineTypes.get(typeSelect.value)}
 function paintLine(typing=null){
  if(!model||!typeSelect.value)return;
  const type=typeSelect.value,over=profiles.get(type)||{},keys=Object.keys(over);
  for(const [id,k] of Object.entries(fields)){
   const input=get(id);
   if(input!==typing)input.value=values()[k];
   input.dataset.own=String(type!=='默认'&&Object.hasOwn(over,k));
  }
  get('lineInherit').disabled=type==='默认'||!keys.length;
  const matches=onLineType(type);
  get('lineState').textContent=(type==='默认'?'未覆盖的线型使用此值':keys.length?'已自定义 '+keys.length+' 项':'继承默认值')+(type==='默认'?'':' · 高亮 '+matches+' 条');
 }
 for(const [id,name] of Object.entries(forces)){
  get(id).value=settings[name];
  numberField(get(id),()=>settings[name],v=>{
   model.setForce(name,v);settings[name]=model.settings[name];saveSetting('force.'+name,settings[name],false);
   if(name==='range')paintLine()
  })
 }
 for(const [id,k] of Object.entries(fields)){
  const input=get(id);
  numberField(input,()=>values()[k],value=>{
   const type=typeSelect.value, [lo,hi]=limits[k],v=Math.min(hi,Math.max(lo,value));
   if(type==='默认'&&['pull','maxLength'].includes(k)){
    model.setForce(k,v);settings[k]=v;saveSetting('force.'+k,v,false)
   }else{
    const next={...profiles.get(type),[k]:v};
    model.setLinkProfile(type,next);saveSetting('line.'+type,next,false)
   }
   paintLine(input)
  })
 }
 const picker=linePicker(typeSelect,get('lineOptions'),{
  signal,restore:paintLine,commit:type=>saveSetting('lineSelection',type),
  preview(type){
   if(type===typeSelect.value){paintLine();return}
   const matches=onLineType(type);
   get('lineState').textContent=type==='默认'?'预览全部线型':'预览 · '+type+' · 高亮 '+matches+' 条';
  }
 });
 get('lineInherit').onclick=()=>{
  const type=typeSelect.value;if(!model||type==='默认')return;
  model.setLinkProfile(type,{});saveSetting('line.'+type,{});paintLine();invalidate()
 };
 window.addEventListener('blur',()=>{release();pointers.clear();hideDisc()},{signal});
 toggle.onclick=()=>{enabled=!enabled;saveSetting('physics',enabled);toggle.setAttribute('aria-pressed',String(enabled));toggle.textContent=enabled?'物理：开':'物理：关';model?.setEnabled(enabled);if(!enabled)saveLayout(model);invalidate()};
 function makeModel(nodes,edges,volume){
  const m=new LayerPhysics(nodes,edges,{enabled,bands:bands[volume?'atlas':'event'],settings,profiles,gap:volume?.gap||0});
  for(const name of ['默认',...m.lineTypes.keys()])if(!profiles.has(name))profiles.set(name,setting('line.'+name,{}));
  m.refreshProfiles();
  if(volume)m.topology=topologyKey(nodes,edges,volume);
  return m
 }
 async function prepareAtlas(nodes,edges,volume,valid){
  const m=makeModel(nodes,edges,volume);
  if(restoreLayout(m)){m.layoutSource='saved';return m}
  if(!m.enabled)return m;
  // Settle with the actual user forces before displaying the atlas. Yield between
  // short batches so navigating away cancels a superseded layout.
  let slice=performance.now();
  for(let tick=0;m.awake&&tick<540;tick++){
   if(!valid())return null;
   m.step(tick*34);
   if(performance.now()-slice>=12){await new Promise(resolve=>setTimeout(resolve,0));slice=performance.now()}
  }
  if(!valid())return null;
  rest(m);m.layoutSource='prepared';saveLayout(m);return m
 }
 function bind(nodes,edges,volume,prepared){
  picker.close();release();pointers.clear();hideDisc();model=null;select.replaceChildren();
  for(const field of [toggle,select,lower,upper,typeSelect,...Object.keys(forces).map(get),...Object.keys(fields).map(get)])field.disabled=!nodes.length;
  if(!nodes.length){get('lineInherit').disabled=true;return}
  view=volume?'atlas':'event';
  const previous=setting('layer.'+view,'event');
  model=prepared||makeModel(nodes,edges,volume);
  surface.dataset.layoutSource=model.layoutSource||'interactive';
  const types=['默认',...[...model.lineTypes.keys()].sort((a,b)=>a.localeCompare(b,'zh-CN'))];
  const savedType=setting('lineSelection','默认');picker.setTypes(types,types.includes(savedType)?savedType:'默认');paintLine();
  const layers=[...model.layers.values()].filter(l=>!['word','relation'].includes(l.key)).sort((a,b)=>b.max-a.max);
  for(const l of layers){const option=document.createElement('option');option.textContent=l.name;option.value=l.key;select.append(option)}
  select.value=model.layers.has(previous)?previous:model.layers.has('event')?'event':layers[0].key;boundsToInputs()
 }
 function resetSettings(){
  release();hideDisc();bands.atlas.clear();bands.event.clear();profiles.clear();
  Object.assign(settings,defaults);enabled=true;
  toggle.textContent='物理：开';toggle.setAttribute('aria-pressed','true');
  for(const [id,k] of Object.entries(forces))get(id).value=settings[k];
 }
 return {bind,prepareAtlas,resetSettings,paintLine,get model(){return model},dispose(){release();listeners.abort();geometry.dispose();disc.material.dispose()}}
}
