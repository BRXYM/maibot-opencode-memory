import {setting,saveSetting} from './preferences.js';
import {selectionFor,participantEvents} from './selection.js';
import {arrangeVolume,arrangeKnowledgeRing} from './volume-layout.js';
import {buildNetwork,sphereLabel} from './atlas-layout.js';
import {findNodes,indexNodes,kindLabel} from './node-search.js';
import {graphEditor} from './graph-editor.js';

export function createOverview({$,api,el,menu,btn,date,info,tree,alive,status,appendEventContents,showMessage,onSelect,setChoices,refresh}){
 let queryTicket=0,detailTicket=0,volume=null;
 let cacheToken='',rowsByKey=new Map();
 const rowKey=r=>JSON.stringify(r.type==='link'?['link',r.a,r.b,r.kind]:[r.type,r.id||r.key]);
 let activeRevision=0,net=null,current=-1,layoutJob=0;
 let searchIndex=[],editing=false;
 const openEditor=graphEditor({$,el,btn,save:args=>{
  if(!editing)throw Error('请先进入编辑模式');
  return window.maibot.action('editGraph',args);
 },
  onSaved:()=>{status('已保存记忆图');refresh();}});
 function edit(n,op){if(editing&&net&&cacheToken)openEditor(net,searchIndex,cacheToken,n,op);}
 function setEditing(active){
  editing=active;
  $('editGraph').textContent=active?'退出编辑':'进入编辑';
  $('editGraph').setAttribute('aria-pressed',String(active));
  $('addGraphNode').hidden=!active;
  if(!active){
   if($('graphEditor').open)$('graphEditor').close();
   $('details').querySelector('.edit-buttons')?.remove();
  }else if(tree.selected&&net?.byId.has(tree.selected)){
   onSelect(tree.selected,true,null,false);
  }
 }
 $('editGraph').onclick=()=>setEditing(!editing);
 $('addGraphNode').onclick=()=>edit(null,'add');
 function move(i){
  if(!net?.events.length)return;
  current=Math.max(0,Math.min(net.events.length-1,i));const event=net.events[current];
  tree.focus(event.key);onSelect(event.key)
 }
 $('atlasFit').onclick=()=>tree.fitAll();
 function positionRing(){
  const defaults={inner:Math.ceil(volume.radius*2+4),thickness:10,height:6};
  const ring=setting('informationRing',defaults);
  volume.ring=ring;
  const outer=ring.inner+2*ring.thickness;
  for(const [id,value] of Object.entries({ringInner:ring.inner,ringOuter:outer,ringThickness:ring.thickness,ringHeight:ring.height}))$(id).value=Number(value.toFixed(2));
  arrangeKnowledgeRing(net,volume,ring);
 }
 function changeRing(field,input){
  if(!volume||!Number.isFinite(input.valueAsNumber))return;
  ++layoutJob;
  const ring={...volume.ring},v=input.valueAsNumber;
  if(field==='outer')ring.thickness=Math.min(1000,Math.max(1,(v-ring.inner)/2));
  else ring[field]=Math.min(field==='inner'?4000:1000,Math.max(field==='inner'?0:1,v));
  saveSetting('informationRing',ring);positionRing();tree.show(net.nodes,net.edges,{volume,preserveCamera:true});tree.ringPreview(true);
 }
 for(const [id,field] of [['ringInner','inner'],['ringOuter','outer'],['ringThickness','thickness'],['ringHeight','height']]){
  $(id).onchange=e=>changeRing(field,e.target);
 }
 $('ringSettings').ontoggle=()=>tree.ringPreview($('ringSettings').open);
 async function layout(rev,refocus=false,live=false){
  const job=++layoutJob,graph=net;
  const valid=()=>alive(rev)&&job===layoutJob&&net===graph;
  status('正在排列节点…');
  const result=await arrangeVolume(graph,$('atlasSpacing').value,valid);
  if(!result||!valid())return;
  volume=result;positionRing();
  const reuse=live&&tree.hasAtlas;
  const prepared=reuse?null:await tree.prepareAtlas?.(graph.nodes,graph.edges,result,valid);
  if(!valid())return;
  tree.show(graph.nodes,graph.edges,{volume:result,preserveCamera:reuse,preservePositions:reuse,prepared});
  tree.ringPreview($('ringSettings').open);
  if(live){if(tree.selected)onSelect(tree.selected,true,null,false)}else if(refocus&&current>=0)move(current);else if(current>=0)onSelect(graph.events[current].key);
  status('已读取')
 }
 function appendQuestions(host,cards){
  const groups=new Map();
  for(const card of cards){
   if(!groups.has(card.subtype))groups.set(card.subtype,[]);
   groups.get(card.subtype).push(card);
  }
  for(const [type,items] of groups){
   host.append(el('h3',type));
   for(const card of items){
    const id='question:'+card.key;
    const b=btn(card.s,()=>{tree.focus(id);onSelect(id)},'row');
    b.dataset.fact=card.key;host.append(b)
   }
  }
 }
 async function filter(text,animate=true){
  const ticket=++queryTicket;
  if(!net)return;
  const q=text.trim().toLocaleLowerCase(),list=$('list');list.replaceChildren();
  if(q){
   const hits=findNodes(searchIndex,q);
   if(hits.length){
    const step=40;let offset=0;
    const count=el('small','匹配 '+hits.length+' 个节点','node-time');list.append(count);
    function more(){
     for(const n of hits.slice(offset,offset+step)){
      const alias=n.kind==='person'?(net.adj.get(n.id)||[]).map(e=>net.byId.get(e.to)).filter(x=>x?.accountName).map(x=>x.label).join('、'):'';
      const detail=[kindLabel[n.kind],alias,n.kind==='turn'?net.byId.get(net.events[n.column]?.key)?.title:null,date(n.at)].filter(Boolean).join(' · ');
      const b=menu(n.kind==='turn'&&!n.graphEdited?n.label:(n.title||n.label),detail,()=>{tree.focus(n.id);onSelect(n.id)},false);
      b.dataset.node=n.id;list.append(b);
     }
     offset+=step;
     if(offset<hits.length){const b=btn('显示更多',()=>{b.remove();more()});list.append(b);}
    }
    more();
    if(animate)tree.animateHits(hits.slice(0,24).map(n=>n.id),'节点检索命中',true);
    return;
   }
   if(!animate){list.append(el('p','没有匹配节点','hint'));return;}
   const styles=net.nodes.filter(n=>n.lessons?.length&&(
    n.label.toLocaleLowerCase().includes(q)||['说话风格','表达风格','口头禅','性格','人格'].includes(q)||
    n.lessons.some(l=>l.trait.toLocaleLowerCase().includes(q))));
   for(const n of styles){
    const b=menu(n.label,'说话风格',()=>{tree.focus(n.id);onSelect(n.id)},false);
    b.dataset.styleExample=n.id;list.append(b);
   }
   const assets=net.nodes.filter(n=>(n.asset||n.accountName||n.qq)&&(
    [sphereLabel(n),n.title,n.meta,n.text].some(value=>value?.toLocaleLowerCase().includes(q))||
    n.impressions?.some(row=>row.label.toLocaleLowerCase().includes(q))||
    (q==='已认识'&&n.acquaintances?.length)));
   for(const n of assets){
    const hint=n.accountName?(net.adj.get(n.id)||[]).map(e=>e.reason+' · '+net.byId.get(e.to).label).join('，'):n.meta;
    const b=menu(n.asset&&n.kind==='relation'?n.title:n.label,hint,()=>{tree.focus(n.id);onSelect(n.id)},false);
    b.dataset.identity=n.id;list.append(b);
   }
   if(assets.length&&animate)tree.animateHits(assets.map(n=>n.id),'知识区检索命中',true);
   const matches=await api('informationSearch',{query:q,announce:animate});
   if(ticket!==queryTicket||!net||!alive(activeRevision))return;
   const cards=matches.facts.filter(f=>f.category&&net.byId.has('fact:'+f.key));
   if(cards.length){
    const category=cards[0].category,id='category:'+category;
    const heading=menu(category,cards.length+' 题',()=>{tree.focus(id);onSelect(id)},false);
    heading.dataset.category=category;list.append(heading);
    appendQuestions(list,cards);
    const original=el('details');original.append(el('summary','来源事件'));
    const events=new Set(cards.map(c=>'event:'+c.event));
    net.events.forEach((e,i)=>{if(events.has(e.key))original.append(menu(e.title,date(e.at).slice(0,10),()=>move(i),false))});
    list.append(original);return
   }
   for(const f of matches.facts){
    const id='fact:'+f.key;
    if(!net.byId.has(id))continue;
    const b=menu(f.s+' · '+f.p+' → '+f.v,f.kind,()=>{tree.focus(id);onSelect(id)},false);
    b.dataset.fact=f.key;list.append(b);
   }
  }
  net.events.forEach((e,i)=>{
   const node=net.byId.get(e.key);
   if(node&&(!q||(node.title+' '+e.summary).toLocaleLowerCase().includes(q))){
    const b=menu(node.title,date(e.at).slice(0,10),()=>move(i),false);b.dataset.event=e.key;list.append(b);
   }
  });
  if(!list.childElementCount)list.append(el('p','没有匹配的信息或事件。','hint'));
  mark()
 }
 function mark(){
  if(current<0||!net)return;
  for(const b of $('list').querySelectorAll('[data-event]'))b.classList.toggle('active',b.dataset.event===net.events[current].key)
 }
 function sourceTurns(n){
  const from=n.kind==='relation'?[n]:(net.adj.get(n.id)||[]).map(e=>net.byId.get(e.to)).filter(x=>x?.kind==='relation');
  const facts=[...new Set(from)];
  const groups=facts.map(f=>[f,(net.adj.get(f.id)||[]).filter(e=>e.reason==='信息原文'&&e.dir==='→')]).filter(([,links])=>links.length);
  if(!groups.length)return;
  $('details').append(el('h3','来源对话轮'));
  for(const [fact,links] of groups){
   if(n.kind==='word')$('details').append(el('strong',fact.title));
   for(const link of links){
    const turn=net.byId.get(link.to),event=net.events[turn.column];
    for(const source of link.sources||[]){
     const b=btn(event.title+' · '+turn.title,()=>{tree.focus(turn.id);onSelect(turn.id,true,source)},'row dated-link');
     b.dataset.sourceTurn=turn.id;b.dataset.sourceSeq=source.seq;
     b.append(el('small',(source.role?source.role+' · ':'')+date(source.at)+' · 定位原话','node-time'));$('details').append(b);
    }
   }
  }
 }
 async function inspect(n){
  const ticket=++detailTicket;
  if(!net)return;
  if(editing){
   const controls=el('div',null,'edit-buttons');
   controls.append(btn('编辑节点',()=>edit(n,'edit')),btn('管理连线',()=>edit(n,'link')));
   $('details').append(controls);
  }
  if(n.kind==='turn'&&n.graphEdited&&n.text)$('details').append(el('p',n.text,'detail-body'));
  if(n.column!=null){current=n.column;mark()}
  if(n.path){
   const body=$('details').querySelector('.detail-body');
   if(body){
    const path=el('textarea',null,'file-path');path.readOnly=true;path.rows=2;
    path.setAttribute('aria-label','本地文件路径');path.value=n.path;path.onfocus=()=>path.select();
    body.replaceChildren(path);
    if(n.text.startsWith(n.path)&&n.text.length>n.path.length)body.append(el('small',n.text.slice(n.path.length),'muted'));
   }
  }
  if(n.lessons?.length){
   $('details').append(el('h3','示范与实践'));
   for(const l of n.lessons){
    for(const [uid,label,body,at] of [[l.teach_uid,'教法',l.teaching,l.taught_at],[l.use_uid,'麦麦实际说过',l.example,l.used_at]]){
     if(!uid)continue;
     const b=btn(body,()=>showMessage(uid,0,l.scope),'row dated-link');
     b.dataset.styleSource=uid;b.append(el('small',label+' · '+date(at),'node-time'));$('details').append(b);
    }
   }
  }
  if(n.isCategory){
   const cards=(net.adj.get(n.id)||[]).map(link=>net.byId.get(link.to)?.quiz).filter(Boolean).sort((a,b)=>a.first_seq-b.first_seq);
   appendQuestions($('details'),cards);return
  }
  if(n.quiz){
   const answer=(net.adj.get('fact:'+n.quiz.key)||[]).find(link=>link.reason==='题目答案');
   if(answer){
    const b=btn(n.quiz.v,()=>{tree.focus(answer.to);onSelect(answer.to)},'row');
    b.dataset.quizAnswer=n.quiz.key;$('details').append(el('h3','答案'),b);
   }
  }
  const grouped=new Set();
  if(n.kind==='event'){
   const cards=(net.adj.get(n.id)||[]).map(r=>net.byId.get(r.to)?.fact).filter(f=>f?.category);
   if(cards.length){
    const group=el('details'),caption=el('summary',cards[0].category+' · '+cards.length+' 题');
    group.open=true;group.append(caption);appendQuestions(group,cards.sort((a,b)=>a.first_seq-b.first_seq));$('details').append(group);
    for(const c of cards){
     const id='fact:'+c.key;grouped.add(id);
     for(const rel of net.adj.get(id)||[])if(rel.reason==='答案关联知识')grouped.add(rel.to);
    }
   }
  }
  if(n.kind==='word'||n.kind==='relation')sourceTurns(n);
  if(n.fact){
   const group=el('details'),caption=el('summary','查看聊天原文');group.append(caption);$('details').append(group);
   group.ontoggle=async()=>{
    if(!group.open||group.dataset.loading||group.childElementCount>1)return;
    group.dataset.loading='true';
    try{
     const data=await api('informationSources',{fact:n.fact.key});
     if(ticket!==detailTicket||!alive(activeRevision)||!group.isConnected)return;
     caption.textContent='聊天原文 · '+data.sources.length;
     for(const r of data.sources){
      const b=btn(r.quote,()=>showMessage(r.uid,0,r.scope),'row dated-link');
      b.dataset.source=r.seq;b.append(el('small',(r.role?r.role+' · ':'')+(r.speaker||'')+' · '+date(r.at),'node-time'));group.append(b);
     }
    }catch{caption.textContent='读取失败，展开重试'}finally{delete group.dataset.loading}
   };

  }
  if(n.kind==='turn'){
   const recordings=(net.adj.get(n.id)||[]).filter(e=>e.reason==='点歌原话');
   if(recordings.length)$('details').append(el('h3','关联录音'));
   for(const rel of recordings){
    const recording=net.byId.get(rel.to);
    $('details').append(btn(recording.title,()=>{tree.focus(recording.id);onSelect(recording.id)},'row'));
   }
   const supported=(net.adj.get(n.id)||[]).filter(e=>e.reason==='信息原文'&&e.dir==='←');
   if(supported.length)$('details').append(el('h3','这轮对话支撑的知识'));
   for(const e of supported){
    const fact=net.byId.get(e.to);
    const b=btn(fact.title,()=>{tree.focus(fact.id);onSelect(fact.id)},'row');b.dataset.supports=fact.id;$('details').append(b);
   }
   for(const rel of (net.adj.get(n.id)||[]).filter(r=>r.reason==='重提旧事')){
    const dest=net.byId.get(rel.to);
    const b=btn((rel.dir==='→'?'当时的原话':'后来再次提起')+' · '+dest.label,()=>{tree.focus(dest.id);onSelect(dest.id)},'row dated-link');
    b.append(el('small',dest.when||'时间未记录','node-time'));$('details').append(b);
   }
   const {neighbors}=selectionFor(n.id,net.byId,net.edges);
   const items=[...neighbors].filter(k=>k!==n.id).map(k=>net.byId.get(k));
   for(const [k,label] of [['event','关联事件'],['summary','总结'],['subject','曲目'],['person','用户'],['turn','相关对话轮']]){
    const matches=items.filter(x=>x.kind===k);if(!matches.length)continue;
    const group=el('details'),caption=el('summary',label+' · '+matches.length);group.append(caption);
    group.open=k!=='turn'||matches.length<=4;
    for(const dest of matches){const link=btn(dest.title||dest.label,()=>{tree.focus(dest.id);onSelect(dest.id)},'row dated-link');link.append(el('small',dest.when||'时间未记录','node-time'));group.append(link)}
    $('details').append(group)
   }
   return
  }
  const related=net.adj.get(n.id)||[];
  if(!related.length)return;
  const groups=n.kind==='person'?participantEvents(n.id,net.byId,net.edges):null;
  $('details').append(el('h3','相连节点'));
  for(const rel of [...related].sort((a,b)=>String(b.at||'').localeCompare(String(a.at||'')))){
   if(grouped.has(rel.to))continue;
   if(n.kind==='relation'&&['信息出处','信息原文'].includes(rel.reason))continue;
   const dest=net.byId.get(rel.to);if(!dest)continue;
   const b=btn(rel.dir+' '+rel.reason+' · '+dest.label,()=>{tree.focus(dest.id);onSelect(dest.id)},'row');
   const when=rel.when||dest.when||n.when||'时间未记录';
   b.classList.add('dated-link');b.append(el('small',when,'node-time'));$('details').append(b);
   appendEventContents(groups?.get(dest.id));
  }
 }
 async function load(rev,live=false){
  const previous=live?net:null;
  activeRevision=rev;++queryTicket;++detailTicket;++layoutJob;
  if(!previous){net=null;current=-1;tree.show([],[]);setChoices(new Map())}
  let rows,token='';
  if(previous&&cacheToken){
   const delta=await api('atlasChanges',{snapshot:cacheToken});if(!alive(rev))return;
   token=delta.snapshot;
   if(!delta.reset){
    if(!delta.updates.length&&!delta.removed.length){cacheToken=token;return}
    for(const k of delta.removed)rowsByKey.delete(JSON.stringify(k));
    for(const row of delta.updates)rowsByKey.set(rowKey(row),row);
    rows=[...rowsByKey.values()];
   }
  }
  if(!rows){
   rows=[];let offset=0;
   do{
    const part=await api('atlas',{snapshot:token,offset});if(!alive(rev))return;
    token=part.snapshot;offset=part.next;rows.push(...part.items)
   }while(offset!=null);
   rowsByKey=new Map(rows.map(r=>[rowKey(r),r]));
  }
  cacheToken=token;
  net=buildNetwork(rows,date);searchIndex=indexNodes(net);setChoices(net.byId);
  if(tree.selected&&!net.byId.has(tree.selected))onSelect('');
  const count=t=>rows.filter(r=>r.type===t).length;
  $('title').textContent='话题网络';$('size').textContent=net.nodes.filter(n=>n.kind==='event').length+' 个事件 · '+net.nodes.filter(n=>n.kind==='turn').length+' 轮';
  $('stats').textContent=count('person')+' 位关联用户 · '+rows.filter(r=>r.type==='facet'&&!r.style).length+' 个人格维度';
  tree.titleControls($('legend'),['event','turn','summary','facet','person','subject','word','relation']);
  filter($('query').value,false);
  $('atlasSpacing').onchange=()=>{saveSetting('spacing',$('atlasSpacing').value);layout(rev,current>=0).catch(e=>status(String(e),true))};
  if(!live)info('话题网络','',net.events.length?'点选顶层人格或下层用户查看关联事件，也可从左侧定位话题。':'暂无事件。');
  const extended=previous?net.nodes.filter(n=>n.kind==='turn'&&n.turn.n>previous.byId.get(n.id)?.turn?.n).map(n=>n.id):[];
  if(live&&tree.updateMetadata(net.nodes,net.edges)){
   // Reuse the established layout when the edit changes only content or dates.
   for(const n of net.nodes){const old=previous.byId.get(n.id);n.position=old.position;n.ring=old.ring}
   if(tree.selected)onSelect(tree.selected,true,null,false);
   tree.turnUpdates(extended);status('已读取');return
  }
  await layout(rev,false,live);
  if(previous&&alive(rev)){
   tree.turnUpdates(extended);
   tree.births(net.nodes.filter(n=>!previous.byId.has(n.id)).map(n=>n.id));
  }
 }
 return {load,inspect,filter,leaveEdit:()=>setEditing(false)};
}
