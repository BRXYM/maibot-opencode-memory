export function timeInfo(label,at,until,formatDate){
 const start=formatDate(at||until),end=formatDate(until||at);
 return start?label+'：'+start+(end&&end!==start?' — '+end:''):'时间未记录'
}
export function personDetails(person,meta){
 const acquaintances=person.acquaintances||[];
 const impressions=[...(person.impressions||[])].sort((a,b)=>b.at.localeCompare(a.at)||a.account.localeCompare(b.account)||a.label.localeCompare(b.label));
 const perspectives=new Set([...acquaintances,...impressions].map(row=>row.account)).size;
 let impressionCaption='';
 if(impressions.length){
  const shown=impressions.slice(0,perspectives>1?1:2);
  impressionCaption=shown.map(row=>perspectives>1?row.label+'（QQ '+row.account+'）':row.label).join('、');
  if(shown.length<impressions.length)impressionCaption+=' ＋'+(impressions.length-shown.length);
 }
 return {acquaintances,impressions,impressionCaption,meta:acquaintances.length?meta+' · 麦麦认识的人':meta}
}
export function sphereLabel(node){
 return node.impressionCaption?node.label+' · '+node.impressionCaption:node.label
}
export function buildNetwork(records,formatDate){
 const events=records.filter(r=>r.type==='event'),turns=new Map(),nodes=[],edges=[],adj=new Map(),byId=new Map();
 const columns=new Map(),external=records.filter(r=>r.type==='link');
 const edits=records.filter(r=>r.type==='graph_edit');
 const deleted=new Set(edits.filter(r=>r.node&&r.removed).map(r=>r.node));
 const edgeKey=(a,b,k,r)=>JSON.stringify([a,b,k,r]);
 const cut=new Set(edits.filter(r=>r.a&&r.removed).map(r=>edgeKey(r.a,r.b,r.group,r.label)));
 const joined=new Set();
 const add=n=>{nodes.push(n);byId.set(n.id,n)};
 function join(a,b,kind,reason,record){
  const key=edgeKey(a,b,kind,reason);
  if(!byId.has(a)||!byId.has(b)||deleted.has(a)||deleted.has(b)||cut.has(key)||joined.has(key))return;
  joined.add(key);
  edges.push([a,b,kind,reason]);
  for(const [from,to,dir] of [[a,b,'→'],[b,a,'←']]){
   if(!adj.has(from))adj.set(from,[]);
   adj.get(from).push({to,reason,dir,sources:record?.sources,at:record?.at||byId.get(to)?.at||byId.get(from)?.at,when:record?.at?timeInfo(record.time_name||'关联时间',record.at,record.until,formatDate):''})
  }
 }
 for(const r of records)if(r.type==='turn'){
  if(!turns.has(r.event))turns.set(r.event,[]);
  turns.get(r.event).push(r);
 }
 for(const [i,e] of events.entries()){
  const ts=turns.get(e.key)||[];
  columns.set(e.key,i);
  add({id:e.key,kind:'event',label:e.title,title:e.title,scope:e.scope,column:i,offset:[0,0,0],meta:'话题事件',at:e.at,until:e.end_at,when:timeInfo('事件时间',e.at,e.end_at,formatDate),
   text:ts.length+' 轮对话'});
  const sm='summary:'+e.key;
  const d=e.change;
  const detail=d?[e.summary,d.direction+' · '+d.trait,d.before?'此前：'+d.before:'',d.effect,'用户依据：「'+d.quote+'」',d.example?'麦麦的回应：「'+d.example+'」':''].filter(Boolean).join('\n'):e.summary;
  add({id:sm,kind:'summary',label:e.title,title:e.title,meta:'事件总结',at:e.at,until:e.end_at,when:timeInfo('所据事件时段',e.at,e.end_at,formatDate),text:detail,column:i,offset:[.95,-.85,0]});
  join(e.key,sm,'main','总结');
  let prev=e.key;
  ts.forEach((t,k)=>{
   const title='第 '+(k+1)+' 轮';
   add({id:t.id,kind:'turn',preview:t.preview,label:title+' · '+t.preview.slice(0,12),title,meta:t.n+' 条消息',at:t.at,until:t.end_at,when:timeInfo('消息时间',t.at,t.end_at,formatDate),
    scope:e.scope,column:i,offset:[0,-1.25-k*1.05,0],turn:{key:t.record,n:t.n}});
   join(prev,t.id,'main',k?'下一轮':'第一轮');prev=t.id
  });

 }
 // Accounts are global vertices. Songs still get a local anchor under each relevant event.
 const definitions=new Map(records.filter(r=>r.type==='person'||r.type==='subject').map(r=>[r.id,r]));
 const facets=new Set();
 for(const r of records.filter(x=>x.type==='facet')){
  facets.add(r.id);add({id:r.id,kind:'facet',label:r.label,title:r.label,meta:r.shared?'麦麦的说话风格 · 跨会话':r.style?'说话风格 · 表达示例':'人格维度',lessons:r.lessons,text:''})
 }
 const copies=new Map(),slots=new Map(),participantEvents=new Map();
 for(const r of definitions.values())if(r.type==='person'){
  add({id:r.id,kind:'person',label:r.label,title:r.label,qq:r.qq,...personDetails(r,r.qq?'QQ 账号':'关联用户'),text:''});
  participantEvents.set(r.id,new Set());
 }
 for(const r of records.filter(r=>r.type==='account_name')){
  add({id:r.id,kind:'word',accountName:true,label:r.label,title:r.label,meta:'账号名称',text:''});
 }
 for(const r of records.filter(r=>r.type==='knowledge_word')){
  add({id:r.id,kind:'word',asset:true,label:r.label,title:r.label,meta:r.meta,text:r.text||'',path:r.path,integrity:r.integrity});
 }
 for(const r of records.filter(r=>r.type==='knowledge_edge')){
  const source=byId.get(r.a),target=byId.get(r.b);
  if(!source||!target)continue;
  const title=source.label+' → '+r.label+' → '+target.label;
  add({id:r.id,kind:'relation',asset:true,label:r.label,title,meta:'知识关系',text:title});
  join(r.a,r.id,'information',r.label);
  join(r.id,r.b,'information',r.label);
 }
 for(const l of external){
  if(l.kind==='点歌原话'){join(l.a,l.b,'origin',l.kind,l);continue}
  if(l.a.startsWith('fact:')||facets.has(l.a)||facets.has(l.b))continue;
  if(byId.get(l.b)?.accountName){join(l.a,l.b,'information',l.kind,l);continue}
  const ref=definitions.get(l.b),column=columns.get(l.a);
  if(!ref||column==null){join(l.a,l.b,l.a.startsWith('fact:')?'origin':'cross',l.kind,l);continue}
  if(ref.type==='person'){
   participantEvents.get(ref.id).add(l.a);
   join(l.a,ref.id,'participant',l.kind,l);
   continue;
  }
  const id=ref.id+'@'+l.a;
  if(!byId.has(id)){
   const slot=slots.get(column)||0;slots.set(column,slot+1);
   add({id,identity:ref.id,kind:ref.type,label:ref.label,title:ref.label,column,
        meta:'关联曲目',text:events[column].title,at:events[column].at,when:timeInfo('关联事件时段',events[column].at,events[column].end_at,formatDate),
        offset:[-.84,-1-slot*.85,-.35]});
   if(!copies.has(ref.id))copies.set(ref.id,[]);
   copies.get(ref.id).push(byId.get(id));
  }
  join(l.a,id,'cross',l.kind,l);
 }
 for(const r of records.filter(x=>x.type==='fact')){
  const id='fact:'+r.key,statement=r.category?r.s+' → '+r.v:r.s+'的'+r.p+'：'+r.v;
  add({id,kind:'relation',label:r.p,title:statement,meta:r.kind,text:statement,scope:r.scope,fact:r});
  if(r.category){
   const category='category:'+r.category;
   if(!byId.has(category))add({id:category,kind:'word',isCategory:true,label:r.category,title:r.category,meta:'知识分类',text:''});
   const question='question:'+r.key;
   add({id:question,kind:'word',quiz:r,label:r.s,title:r.s,meta:r.subtype,text:'',scope:r.scope});
   join(category,question,'information','收录题目');
   join(question,id,'information','作答');
  }
  const ends=[['取值',r.v,r.value_id,r.value_person]];
  if(!r.category)ends.push(['主体',r.s,r.subject_id,r.subject_person],['问法',r.q,r.question_id,null]);
  for(const [role,label,tid,person] of ends){
   const term=byId.get(person)?.kind==='person'?person:'word:'+(tid||JSON.stringify([r.scope,label]));
   if(!byId.has(term))add({id:term,kind:'word',label,title:label,meta:'信息文字',text:'',scope:r.scope});
   if(role==='取值')join(id,term,'information',r.category?'题目答案':role);
   else join(term,id,'information',role);
  }
 }
 for(const l of external)if(l.a.startsWith('fact:'))join(l.a,l.b,'origin',l.kind,l);
 // Connect facets after the shared users, events and evidence nodes have all been created.
 for(const l of external)if(facets.has(l.a)||facets.has(l.b))join(l.a,l.b,'facet',l.kind,l);
 for(const id of facets){
  const rels=adj.get(id)||[];
  const linked=rels.filter(r=>byId.get(r.to)?.kind==='event');
  const style=byId.get(id).lessons;
  if(style?.length){byId.get(id).text=[...new Set(style.map(s=>s.trait+'。'+s.effect))].join('\n');continue}
  byId.get(id).text='由 '+linked.length+' 个事件提供依据。\n'+linked.map(r=>r.reason+' · '+byId.get(r.to).title).join('\n')
 }
 for(const [id,linked] of participantEvents)byId.get(id).text='关联 '+linked.size+' 个事件';
 const names=new Map();
 for(const id of [...participantEvents.keys()].sort()){
  const user=byId.get(id);
  if(!names.has(user.label))names.set(user.label,[]);
  names.get(user.label).push(user);
 }
 for(const [name,users] of names)if(users.length>1)users.forEach((user,i)=>{
  user.label=user.title=name+'（同名 '+(i+1)+'）';
 });
 for(const group of copies.values()){
  group.sort((a,b)=>a.column-b.column);
  for(let i=1;i<group.length;i++)join(group[i-1].id,group[i].id,'identity','同一曲目');
 }
 for(const n of nodes)if(n.kind==='person'||n.kind==='facet'){
  const spans=external.filter(l=>(l.a===n.id||l.b===n.id)&&l.at);
  const dates=spans.flatMap(l=>[l.at,l.until||l.at]).sort();
  n.at=dates[0];n.when=timeInfo(n.kind==='person'?'关联记录时段':'依据记录时段',n.at,dates.at(-1),formatDate)
 }
 // A knowledge node's time comes from its original messages, including every
 // supported use when one text element belongs to several facts.
 const datesByFact=new Map();
 for(const l of external)if(l.kind==='信息原文'){
  if(!datesByFact.has(l.a))datesByFact.set(l.a,[]);
  const dates=datesByFact.get(l.a);
  for(const source of l.sources||[])if(source.at)dates.push(source.at);
  if(l.at)dates.push(l.at);
  if(l.until)dates.push(l.until);
 }
 for(const n of nodes)if(n.kind==='relation'||n.kind==='word'){
  const dates=n.kind==='relation'?[...(datesByFact.get(n.id)||[])]:
   (adj.get(n.id)||[]).flatMap(rel=>{
    const card=byId.get(rel.to)?.quiz;
    return datesByFact.get(card?'fact:'+card.key:rel.to)||[];
   });
  if(n.accountName)for(const edge of external)if(edge.b===n.id&&edge.at)dates.push(edge.at,edge.until||edge.at);
  dates.sort();
  n.at=dates[0];n.until=dates.at(-1);n.when=timeInfo('原话时间',n.at,n.until,formatDate);
 }
 for(const r of edits.filter(r=>r.node&&!r.removed)){
  let n=byId.get(r.node);
  if(!n&&r.added_kind){
   n={id:r.node,kind:r.added_kind,meta:'手动节点',at:r.at,when:timeInfo('编辑时间',r.at,null,formatDate)};
   if(n.kind==='event'){n.column=events.length;n.offset=[0,0,0];events.push({key:n.id,title:r.title,summary:r.text,at:r.at});}
   add(n);
  }
  if(n){n.label=n.title=r.title;n.text=r.text;n.graphEdited=true;}
 }
 for(const r of edits.filter(r=>r.a&&!r.removed))join(r.a,r.b,r.group,r.label,r);
 for(const id of deleted)byId.delete(id);
 return {nodes:nodes.filter(n=>!deleted.has(n.id)),edges,adj,byId,events};
}
