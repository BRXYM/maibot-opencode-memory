import {personDetails,timeInfo} from './atlas-layout.js';
import {createOverview} from './overview.js';
import {createTree} from './orbit-tree.js';
import {participantEvents} from './selection.js';

export function eventBrowser({$,el,btn,menu,pager,api,state,render,info,revealDetail,showMessage,date,alive,status}){
 let choices=new Map(),detailTicket=0,localEdges=[],localSignature='';
 const tree=createTree($('volumeCanvas'),$('sphereLabels'),select);
 $('cameraReset').onclick=()=>tree.reset();
 function peerLabel(cat){return cat.scopes.find(s=>s.scope===state.scope)?.label||''}
 function legend(){tree.titleControls($('legend'),['event','turn','summary','change','subject','person'])}
 function appendEventContents(content){
  if(!content?.size)return;
  const group=el('details');
  group.append(el('summary','事件内容 · '+content.size));
  group.ontoggle=()=>{
   if(!group.open||group.childElementCount>1)return;
   const entries=document.createDocumentFragment();
   for(const id of content){
    const n=choices.get(id);
    const kind={summary:'总结',subject:'曲目',facet:'人格',change:'人格变化'}[n.kind];
    const link=btn((kind?kind+' · ':'')+(n.kind==='turn'?n.label:n.title),()=>{tree.focus(id);select(id)},'row dated-link');
    link.append(el('small',n.when||'时间未记录','node-time'));entries.append(link);
   }
   group.append(entries);
  };
  $('details').append(group);
 }
 function inspectLocal(n){
  const refs=localEdges.filter(([a,b])=>a===n.id||b===n.id);
  const groups=n.kind==='person'?participantEvents(n.id,choices,localEdges):null;
  if(!refs.length)return;
  $('details').append(el('h3','相连节点'));
  for(const [a,b] of refs){
   const dest=choices.get(a===n.id?b:a);
   const link=btn(dest.title||dest.label,()=>{tree.focus(dest.id);select(dest.id)},'row dated-link');
   link.append(el('small',dest.when||n.when||'时间未记录','node-time'));$('details').append(link);
   appendEventContents(groups?.get(dest.id));
  }
 }
 function showAcquaintances(person){
  if(!person.acquaintances?.length)return;
  const details=$('details');
  details.append(el('h3','私聊依据'));
  for(const relation of person.acquaintances){
   details.append(el('strong','麦麦 QQ '+relation.account),
    el('small',timeInfo('已确认的私聊时段',relation.first_at,relation.last_at,date),'node-time'));
   for(const [uid,label] of [[relation.incoming,'查看对方来信'],[relation.reply,'查看麦麦回复']]){
    if(uid&&relation.scope)details.append(btn(label,()=>showMessage(uid,0,relation.scope),'row'));
   }
  }
 }
 function showImpressions(person){
  if(!person.impressions?.length)return;
  const details=$('details'),byAccount=new Map();
  details.append(el('h3','麦麦对这个人的印象'));
  for(const impression of person.impressions){
   if(!byAccount.has(impression.account))byAccount.set(impression.account,[]);
   byAccount.get(impression.account).push(impression)
  }
  for(const [account,rows] of byAccount){
   details.append(el('small','麦麦 QQ '+account,'muted'));
   for(const row of rows){
    const group=el('details',null,'impression-card');
    group.append(el('summary',row.label),el('p',row.reason,'detail-body'),
     el('small','更新于 '+date(row.at),'node-time'));
    for(const proof of row.proofs){
     for(const [uid,label,at] of [[proof.incoming,'对方来信',proof.incoming_at],[proof.reply,'麦麦的回复',proof.reply_at]]){
      const link=btn(label,()=>showMessage(uid,0,proof.scope),'row dated-link');
      link.append(el('small',date(at),'node-time'));group.append(link)
     }
    }
    details.append(group)
   }
  }
 }
 async function select(id,highlight=true,source=null,reveal=true){
  if(!id){++detailTicket;tree.select('');info('节点详情','','点选节点可查看它的直接关联。');return}
  const n=choices.get(id);if(!n)return;
  if(highlight&&reveal)revealDetail();
  const ticket=++detailTicket;tree.select(highlight?id:'');
  if(n.kind!=='turn'||!n.turn){info(n.title,n.meta,n.text,n.when);showImpressions(n);showAcquaintances(n);if(state.mode==='all')atlas.inspect(n);else inspectLocal(n);return}
  info(n.title,n.meta,'正在读取该轮对话…',n.when);
  async function records(offset){
   try{
    const data=await api('turn',{scope:n.scope||state.scope,turn:n.turn.key,offset});
    if(detailTicket!==ticket||choices.get(id)!==n||!['tree','all'].includes(state.mode))return;
    info(n.title,n.meta,'',n.when);
    for(const m of data.records){
     const item=btn('',()=>showMessage(m.uid,0,n.scope||state.scope),'record');
     if(source?.uid===m.uid){item.dataset.sourceMatch='true';item.title='这条原话支撑所选知识'}
     item.append(el('small',(m.user_nickname||(m.who==='bot'?'麦麦':'用户'))+' · '+date(m.at)),el('span',m.preview||'（非文本消息）'));$('details').append(item)
    }
    const bar=el('div',null,'pager');pager(bar,offset,24,data.more,records);$('details').append(bar);if(state.mode==='all')atlas.inspect(n);
   }catch(e){if(ticket===detailTicket)info('该轮读取失败','',String(e))}
  }
  await records(source?.offset||0)
 }
 async function display(cat,rev,live=false){
  const previousNodes=live?choices:null,oldEvent=state.eventKey;
  if(!live){choices=new Map();++detailTicket;tree.show([],[]);legend();}
  const page=await api('events',{scope:state.scope,search:state.search,filter_by:$('purpose').value,offset:state.topics});if(!alive(rev))return;
  $('stats').textContent='本会话 · '+(cat.scopes.find(s=>s.scope===state.scope)?.n||0)+' 条原文 / '+page.turns+' 轮 / '+page.total+' 个事件';
  if(!page.events.some(e=>e.key===state.eventKey)){state.eventKey=page.events[0]?.key||'';state.turnOffset=0}
  if(live)$('list').replaceChildren();
  for(const e of page.events)$('list').append(menu(e.title,e.delta||date(e.at).slice(5,10),()=>{
   state.eventKey=e.key;state.turnOffset=0;render()},e.key===state.eventKey));
  pager($('topicPager'),state.topics,24,page.more,v=>{state.topics=v;state.eventKey='';render()});
  if(!state.eventKey){localSignature='';choices=new Map();tree.show([],[]);$('title').textContent='会话事件';$('size').textContent='';
   info('暂无匹配事件','',state.search?'可以换个关键词。':'已归档的原文可在「原文」中查看。');status('已读取');return}
  const args={scope:state.scope,event:state.eventKey};
  const e=await api('tree',{...args,offset:0});if(!alive(rev))return;
  if(!e.title){info('事件暂不可用','','刷新重试');return}
  let more=e.more;
  while(more){
   const page=await api('tree',{...args,offset:e.turns.length});if(!alive(rev))return;
   if(!page.turns?.length)break;
   e.turns.push(...page.turns);more=page.more;
  }
  const mode={testing:'功能测试',social:'日常聊天',unclear:'待定'}[e.purpose]||'待定';
  $('title').textContent=e.title;$('size').textContent=e.count+' 轮 · '+mode;
  const signature=JSON.stringify([args,e,peerLabel(cat)]);
  if(live&&signature===localSignature){status('已读取');return}
  localSignature=signature;
  if(live){choices=new Map();++detailTicket}
  const ns=[],edges=[];
  function add(n){
   n.when??=timeInfo(n.kind==='event'?'事件时间':'关联事件时段',e.at,e.end_at,date);
   n.column=args.event;ns.push(n);choices.set(n.id,n)}
  const outcomes=(e.jobs||[]).map(j=>jobLine(j)).join('\n');
  add({id:'event',kind:'event',label:e.title,title:e.title,meta:'事件 · '+mode,text:[e.count+' 轮对话',outcomes].filter(Boolean).join('\n'),position:[0,1.3,0]});
  add({id:'summary',kind:'summary',label:e.title,title:e.title,meta:'事件总结',text:[e.summary,outcomes].filter(Boolean).join('\n'),position:[2.25,-.05,-.85]});
  edges.push(['event','summary','main','总结']);
  const peer=cat.scopes.find(s=>s.scope===state.scope);
  const people=e.people?.length?e.people:(peer?[{id:peer.scope,name:peer.label}]:[]);
  people.forEach((p,i)=>{
   const id=p.node||'user:'+p.id,role=p.role||(e.people?.length?'参与发言':'私聊对象');
   const name=/^[1-9]\d{4,19}$/.test(p.id)?p.id:p.name;
   add({id,kind:'person',label:name,title:name,...personDetails(p,role),text:e.title,position:[i*1.1,3.2,0]});
   edges.push(['event',id,'participant',role])
  });
  const songs=new Map();
  for(const job of e.jobs||[]){
   if(!job.song)continue;
   if(!songs.has(job.song))songs.set(job.song,[]);
   songs.get(job.song).push(jobLine(job));
  }
  let songIndex=0;
  for(const [song,outcomes] of songs){
   const id='subject:'+song;
   add({id,kind:'subject',label:song,title:song,meta:'关联曲目',text:outcomes.join('\n'),
        position:[-2.2,-.3-songIndex++*1.1,-.55]});
   edges.push(['event',id,'cross','相关曲目']);
  }
  if(e.change){
   const d=e.change;
   add({id:'change',kind:'change',label:d.direction+' · '+d.trait,title:d.trait,meta:'人格变化 · '+d.direction,
      text:[d.before?'此前：'+d.before:'',d.effect,'用户依据：「'+d.quote+'」',d.example?'麦麦当时的回应：「'+d.example+'」':''].filter(Boolean).join('\n'),position:[2.25,-1.75,-.85]});
   edges.push(['summary','change','facet','形成人格描述'])
  }
  let previous='event';
  e.turns.forEach((turn,i)=>{
   const number=1+i,title='第 '+number+' 轮';
   add({id:turn.key,kind:'turn',label:title+' · '+turn.preview.slice(0,12),title,meta:turn.n+' 条消息',when:timeInfo('本轮开始时间',turn.at,null,date),turn,
       position:[-.85,-.3-i*1.05,.65]});
   edges.push([previous,turn.key,'main',i?'下一轮':'第一轮']);previous=turn.key
  });
  localEdges=edges;
  const same=live&&oldEvent===state.eventKey;
  if(!same||!tree.updateMetadata(ns,edges))tree.show(ns,edges,{preserveCamera:same,preservePositions:same});
  if(tree.selected)select(tree.selected,true,null,false);else select('event',false);
  if(previousNodes&&same){
   tree.turnUpdates(ns.filter(n=>n.kind==='turn'&&n.turn.n>previousNodes.get(n.id)?.turn?.n).map(n=>n.id));
   tree.births(ns.filter(n=>!previousNodes.has(n.id)).map(n=>n.id));
  }
  status('已读取');
 }
 function jobLine(j){
  const st={success:'生成成功',failed:'生成失败',interrupted:'已中断',running:'生成中',queued:'排队中',unknown:'结果待确认'};
  const dl={sent:'QQ 已确认发送',unconfirmed:'无成功发送回执',failed:'QQ 发送失败'};
  return '《'+j.song+'》 · '+(st[j.status]||j.status)+' · '+(dl[j.delivery]||j.delivery)
 }
 async function songs(cat,rev){
  const out=await api('songs',{scope:'',search:state.search,filter_by:$('jobFilter').value,offset:state.page});if(!alive(rev))return;
  $('title').textContent='歌曲任务记录';$('size').textContent='全部会话 · 时间倒序';
  $('list').append(el('p','状态来自生成任务和发送回执。','muted'));
  for(const j of out.records){
   const name=cat.scopes.find(s=>s.scope===j.scope)?.label||'未记录会话';
   const b=btn('',()=>{revealDetail();info('《'+j.song+'》',name+' · '+date(j.created),jobLine(j)+'\n执行阶段：'+(j.stage||'未知')+(j.parent?'\n分段子任务':''))},'record');
   b.append(el('small',name+' · '+date(j.created)),el('span',jobLine(j)));$('archive').append(b)
  }
  if(!out.records.length)$('archive').append(el('p','没有匹配任务。','hint'));
  pager($('graphPager'),state.page,24,out.more,v=>{state.page=v;render()});status('已读取')
 }
 const atlas=createOverview({$,api,el,menu,btn,date,info,tree,alive,status,appendEventContents,showMessage,onSelect:select,setChoices:v=>{choices=v;++detailTicket},refresh:()=>wake(true)});
 let session=null,retry=0;
 const recallStatus=el('small','','muted');
 recallStatus.setAttribute('role','status');
 $('status').after(recallStatus);
 function wake(force=false){
  const s=session;
  if(!s||!alive(s.rev))return;
  s.dirty=true;s.force ||= force;
  if(s.busy||!s.ready||document.hidden||tree.interacting)return;
  s.busy=true;
  (async()=>{
   try{
    while(s.dirty&&alive(s.rev)&&!document.hidden&&!tree.interacting){
     s.dirty=false;const manual=s.force;s.force=false;
     let next=await api('graphActivity',{after:s.feed.cursor,epoch:s.feed.epoch});
     if(next.epoch!==s.feed.epoch){
      s.pending=[];s.lastRecall=0;
      next=await api('graphActivity',{after:0,epoch:next.epoch});
     }
     if(!alive(s.rev))return;
     if(manual||next.revision!==s.feed.revision||next.epoch!==s.feed.epoch)await s.update(true);
     if(!alive(s.rev))return;
     const pending=[];
     for(const e of [...s.pending,...next.events]){
      if(e.source!=='page'&&e.at&&e.seq>=(s.lastRecall||0)){
       const time=new Date(e.at*1000).toLocaleTimeString('zh-CN',{hour12:false});
       s.lastRecall=e.seq;
       recallStatus.textContent=time+(e.source==='recall_miss'?' 麦麦检索未命中':' 麦麦检索命中 '+e.nodes.length+' 个节点');
      }
      if(e.source==='recall_miss')continue;
      const ids=s.all?e.nodes:e.nodes.map(id=>id==='event:'+state.eventKey?'event':id==='summary:event:'+state.eventKey?'summary':id.startsWith('turn:')?id.slice(5):id);
      const page=e.source==='page';
      if(!tree.animateHits(ids,page?'页面检索命中':'麦麦检索命中',page)&&s.all)pending.push(e);
     }
     s.pending=pending.slice(-48);s.feed=next;
    }
   }catch(err){
    if(alive(s.rev)){console.warn('图谱同步待重试',err);clearTimeout(retry);retry=setTimeout(()=>wake(true),3000)}
   }finally{s.busy=false}
  })();
 }
 const unwatch=window.maibot.onInvalidate?.(()=>wake());
 const resume=()=>queueMicrotask(()=>{if(session?.dirty)wake()});
 for(const name of ['pointerup','pointercancel','lostpointercapture','focus'])window.addEventListener(name,resume,true);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)wake()});
 async function watch(cat,rev,all){
  clearTimeout(retry);
  const s={rev,all,busy:false,ready:false,dirty:false,force:false,pending:[],update:live=>all?atlas.load(rev,live):display(cat,rev,live)};
  session=s;
  s.feed=await api('graphActivity',{after:-1,epoch:''});
  if(!alive(rev))return;
  await s.update(false);
  s.ready=true;
  if(alive(rev))wake();
 }
 window.addEventListener('pagehide',()=>{session=null;unwatch?.();clearTimeout(retry)},{once:true});
 return {display:(cat,rev)=>watch(cat,rev,false),overview:(cat,rev)=>watch(cat,rev,true),refresh:()=>wake(true),songs,resetSettings:tree.resetSettings,filterAtlas:(q,animate=true)=>atlas.filter(q,animate),leaveEdit:atlas.leaveEdit};
}
