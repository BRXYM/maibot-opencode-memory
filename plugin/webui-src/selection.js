const eventContent=new Set(['event','summary','turn','subject']);

// Shared songs and personality facets may belong to several events. Only a
// direct participation edge can bring another event into a user's selection.
export function participantEvents(user,byId,edges){
 const groups=new Map(),byColumn=new Map();
 for(const [a,b] of edges){
  const event=byId.get(a===user?b:b===user?a:null);
  if(event?.kind!=='event'||groups.has(event.id))continue;
  const content=new Set();
  groups.set(event.id,content);
  if(event.column!=null)byColumn.set(event.column,content);
 }
 for(const n of byId.values()){
  if(n.kind==='turn'||n.kind==='summary'||n.kind==='subject'||n.kind==='change')byColumn.get(n.column)?.add(n.id);
 }
 for(const [a,b,kind] of edges){
  if(kind!=='facet')continue;
  const left=byId.get(a),right=byId.get(b);
  if(left?.kind==='facet')byColumn.get(right?.column)?.add(a);
  if(right?.kind==='facet')byColumn.get(left?.column)?.add(b);
 }
 return groups;
}

// A turn expands its own chain, and includes the context of explicitly linked
// outside turns. Sharing a participant or a song never expands another chain.
export function selectionFor(active,byId,edges){
 const node=byId.get(active), members=new Set(), neighbors=new Set(), linked=[];
 if(!node)return {neighbors,linked};
 if(node.kind==='person'){
  for(const [event,content] of participantEvents(active,byId,edges)){
   members.add(event);
   for(const id of content)members.add(id);
  }
 }
 if(['event','summary','turn'].includes(node.kind)&&node.column!=null){
  const contexts=new Set([node.column]),outsideTurns=new Set();
  if(node.kind==='turn')for(const [a,b] of edges){
   const other=byId.get(a===active?b:b===active?a:null);
   if(other?.kind==='turn'){outsideTurns.add(other.id);contexts.add(other.column)}
  }
  for(const other of byId.values()){
   if(contexts.has(other.column)&&eventContent.has(other.kind)
      &&(other.kind!=='turn'||other.column===node.column||outsideTurns.has(other.id)))members.add(other.id);
  }
  if(node.kind==='turn')for(const [a,b] of edges){
   const left=byId.get(a),right=byId.get(b);
   if(left?.kind==='event'&&members.has(a)&&right?.kind==='person')members.add(b);
   if(right?.kind==='event'&&members.has(b)&&left?.kind==='person')members.add(a);
  }
 }
 if(!node.isCategory&&(node.kind==='word'||node.kind==='person')){
  const relations=new Set((edges.filter(([a,b,kind])=>kind==='information'&&(a===active||b===active))).map(([a,b])=>a===active?b:a).filter(id=>byId.get(id)?.kind==='relation'));
  for(const [a,b,kind,reason] of edges){
   if(kind==='information'&&(relations.has(a)||relations.has(b)) || node.kind==='word'&&reason==='信息原文'&&relations.has(a)){members.add(a);members.add(b)}
  }
 }
 for(const id of members)neighbors.add(id);
 for(const edge of edges){
  const [a,b]=edge;
  if(a===active||b===active||(members.has(a)&&members.has(b))){
   linked.push(edge);neighbors.add(a);neighbors.add(b);
  }
 }
 return {neighbors,linked};
}
