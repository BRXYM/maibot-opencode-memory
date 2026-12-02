/** Screen-space effects use the projected coordinates of the live Three.js nodes. */
export function graphEffects(canvas,status,invalidate){
 const ctx=canvas.getContext('2d'),running=[];
 let visible=false;
 function play(kind,nodes,edges,label){
  if(!ctx||!nodes.length)return;
  running.push({kind,nodes,edges:edges.slice(0,24),start:null,label});
  if(running.length>8)running.shift();
  status.textContent=label;status.hidden=false;
  canvas.dataset.effect=kind;
  invalidate();
 }
 function ring(x,y,r,color,alpha){
  ctx.globalAlpha=alpha;ctx.strokeStyle=color;ctx.lineWidth=2.4;
  ctx.beginPath();ctx.arc(x,y,r,0,2*Math.PI);ctx.stroke();
 }
 function dot(x,y,r,color,alpha){
  ctx.globalAlpha=alpha;ctx.fillStyle=color;ctx.beginPath();ctx.arc(x,y,r,0,2*Math.PI);ctx.fill();
 }
 function clear(){
  running.length=0;
  if(visible&&ctx){ctx.clearRect(0,0,canvas.width,canvas.height);visible=false}
  status.hidden=true;delete canvas.dataset.effect;
 }
 function draw(now,w,h){
  if(!running.length)return;
  const ratio=Math.min(2,window.devicePixelRatio||1);
  if(canvas.width!==Math.round(w*ratio)||canvas.height!==Math.round(h*ratio)){canvas.width=Math.round(w*ratio);canvas.height=Math.round(h*ratio)}
  ctx.setTransform(ratio,0,0,ratio,0,0);ctx.clearRect(0,0,w,h);visible=true;
  for(let i=running.length-1;i>=0;i--){
   const fx=running[i],duration=fx.kind==='search'?2700:2100;
   fx.start??=now;
   const t=Math.max(0,(now-fx.start)/duration);
   if(t>=1){running.splice(i,1);continue}
   const fade=Math.min(1,(1-t)*5);
   const inView=fx.nodes.filter(p=>p.onScreen).slice(0,16);
   if(!inView.length&&i===running.length-1)status.textContent=fx.label+' · 节点在当前视野外';
   for(const p of inView){
    if(fx.kind==='birth'){
     for(let k=0;k<2;k++){
      const age=t*1.25-k*.22;if(age>=0&&age<1)ring(p.px,p.py,5+44*age,'#75fbe0',(1-age)*.95);
     }
     for(let k=0;k<16;k++){
      const angle=k*Math.PI/8,length=(k%2?45:64)*(1-(1-t)**2);
      dot(p.px+Math.cos(angle)*length,p.py+Math.sin(angle)*length,k%2?2:3,k%2?'#a4ffef':'#45dcb7',(1-t)*fade);
     }
    }else if(fx.kind==='update')ring(p.px,p.py,5+28*((2*t)%1),'#82ddff',fade*.95);
    else ring(p.px,p.py,6+8*t,'#ffdc91',fade*.95);
   }
   if(fx.kind==='search')for(const [a,b] of fx.edges){
    if(!a.onScreen&&!b.onScreen)continue;
    const u=t,dx=b.px-a.px,dy=b.py-a.py,x=a.px+u*dx,y=a.py+u*dy;
    ctx.beginPath();ctx.moveTo(a.px,a.py);ctx.lineTo(b.px,b.py);ctx.lineWidth=1.6;ctx.strokeStyle='#ffbd56';ctx.globalAlpha=.52*fade;ctx.stroke();
    for(let k=5;k>=0;k--){const back=Math.min(u,k*.017);dot(x-back*dx,y-back*dy,k===0?4:2.5,k===0?'#fff7c6':'#ffae39',fade*(1-k*.14))}
   }
  }
  ctx.globalAlpha=1;
  if(running.length){canvas.dataset.effect=running.at(-1).kind;invalidate()}else clear();
 }
 return {play,draw,clear};
}
