import {Spherical,MathUtils} from 'three';

export function createCameraMotion(camera,controls,invalidate,backButton){
 const history=[],reduced=matchMedia('(prefers-reduced-motion: reduce)');
 let tween=null,start=null,wheeling=false,lastWheel=-Infinity;
 function view(){return {eye:camera.position.clone(),target:controls.target.clone()}}
 function same(a,b){return a.eye.distanceToSquared(b.eye)+a.target.distanceToSquared(b.target)<1e-7}
 function remember(v){
  if(!history.length||!same(v,history[history.length-1]))history.push(v);
  if(history.length>32)history.shift();
  backButton.disabled=!history.length;
 }
 function stopInertia(){
  const v=view();
  controls.enableDamping=false;controls.update();
  controls.target.copy(v.target);camera.position.copy(v.eye);controls.update();
  controls.enableDamping=!reduced.matches;
 }
 function go(to,{record=true,animate=true}={}){
  const from=view();tween=null;
  if(same(from,to))return;
  stopInertia();if(record)remember(from);
  lastWheel=-Infinity;
  if(!animate||reduced.matches){
   camera.position.copy(to.eye);controls.target.copy(to.target);controls.update();invalidate();return;
  }
  const a=new Spherical().setFromVector3(from.eye.clone().sub(from.target));
  const b=new Spherical().setFromVector3(to.eye.clone().sub(to.target));
  const yaw=Math.atan2(Math.sin(b.theta-a.theta),Math.cos(b.theta-a.theta));
  tween={from,to,a,b,yaw,time:performance.now()};
  invalidate();
 }
 function step(now){
  if(!tween){controls.update();return}
  const {from,to,a,b,yaw,time}=tween;
  const t=Math.min(1,Math.max(0,(now-time)/360)),u=t*t*(3-2*t);
  controls.target.lerpVectors(from.target,to.target,u);
  if(t===1){camera.position.copy(to.eye);tween=null}
  else{
   const radius=Math.exp(MathUtils.lerp(Math.log(a.radius),Math.log(b.radius),u));
   camera.position.setFromSphericalCoords(radius,MathUtils.lerp(a.phi,b.phi,u),a.theta+yaw*u).add(controls.target);
   invalidate();
  }
  controls.update();
 }
 function onStart(){tween=null;start=view()}
 function onEnd(){
  if(start&&!same(start,view())){
   const now=performance.now();
   if(!wheeling||now-lastWheel>300)remember(start);
   lastWheel=wheeling?now:-Infinity;
  }
  start=null;wheeling=false;
 }
 function wheel(){wheeling=true}
 controls.domElement.addEventListener('wheel',wheel,{capture:true,passive:true});
 controls.addEventListener('start',onStart);controls.addEventListener('end',onEnd);
 function back(){const to=history.pop();backButton.disabled=!history.length;if(to)go(to,{record:false})}
 backButton.onclick=back;
 function clear(){history.length=0;tween=null;start=null;lastWheel=-Infinity;backButton.disabled=true;stopInertia()}
 return {go,step,clear,dispose(){
  controls.domElement.removeEventListener('wheel',wheel,true);controls.removeEventListener('start',onStart);
  controls.removeEventListener('end',onEnd);backButton.onclick=null;
 }};
}
