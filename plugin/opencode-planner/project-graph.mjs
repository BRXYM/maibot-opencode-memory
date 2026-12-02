// Use the actual atlas projection, including synthetic vertices and exact edge tombstones.
import {buildNetwork} from '../webui-src/atlas-layout.js';
const chunks=[];
for await(const chunk of process.stdin) chunks.push(chunk);
const {rows,people,assets,names}=JSON.parse(Buffer.concat(chunks).toString('utf8'));
const base=buildNetwork(rows.filter(r=>r.type!=='graph_edit'),String);
const graph=buildNetwork(rows,String);
const manual=new Set(rows.filter(r=>r.type==='graph_edit'&&r.added_kind).map(r=>r.node));
const edits=new Map(rows.filter(r=>r.type==='graph_edit'&&r.node).map(r=>[r.node,r]));
const origin=new Map();
for(const n of base.nodes){
  const scope=n.scope||base.events[n.column]?.scope;
  const scopes=new Set(scope?[scope]:[]);
  for(const s of people[n.id]||assets[n.id]||names[n.id]||[])scopes.add(s);
  for(const lesson of n.lessons||[])if(lesson.scope)scopes.add(lesson.scope);
  origin.set(n.id,scopes);
}
// Determine provenance only from the original records. An editor-created edge is
// never evidence that a different QQ user may read an existing private node.
for(const n of base.nodes){
  if(origin.get(n.id).size||n.accountName)continue;
  const scopes=new Set();
  for(const {to} of base.adj.get(n.id)||[]){
    const dest=base.byId.get(to),scope=dest.scope||base.events[dest.column]?.scope;
    if(scope)scopes.add(scope);
    for(const s of people[to]||assets[to]||[])scopes.add(s);
  }
  origin.set(n.id,scopes);
}
const vertices=graph.nodes.map(n=>{
  const edit=edits.get(n.id);
  // An automatically generated facet description can aggregate text from several
  // events. Its individual source vertices are available through checked edges.
  let body=n.graphEdited?n.text:n.kind==='turn'?n.preview:n.kind==='person'||n.kind==='facet'?'':n.text;
  return {id:n.id,kind:n.kind,title:n.title,body:body||'',scopes:[...(origin.get(n.id)||[])],
          public:manual.has(n.id),edited:!!edit,scope:n.scope||graph.events[n.column]?.scope||'',
          at:stamp(n.at),until:stamp(n.until||n.end_at)};
});
function stamp(value){
  if(!value)return '';
  if(typeof value==='number'){
    const d=new Date(value*1000);
    return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().replace('T',' ').slice(0,-1);
  }
  return String(value).replace('T',' ');
}
process.stdout.write(JSON.stringify({vertices,edges:graph.edges}));
