import {findNodes,kindLabel} from './node-search.js';

export function graphEditor({$,el,btn,save,onSaved}){
 const dialog=$('graphEditor'),form=$('editForm'),mode=$('editMode'),body=$('editFields'),message=$('editMessage'),submit=$('editSave');
 let source,net,index,snapshot,collect,request,busy=false,armed=false;
 const labels={add:'新增节点',edit:'修改节点',link:'建立连线',unlink:'删除连线',delete:'删除节点'};
 function field(title,input){
  input.setAttribute('aria-label',title);
  const row=el('label',null,'graph-field');row.append(el('span',title),input);body.append(row);return input;
 }
 function input(tag,value,max){
  const control=el(tag);control.value=value||'';control.maxLength=max;return control;
 }
 function disarm(){
  armed=false;submit.textContent=labels[mode.value];message.textContent='';request=null;
 }
 function render(){
  body.replaceChildren();disarm();submit.disabled=false;
  const op=mode.value;
  if(op!=='add')body.append(el('strong',source.title||source.label,'edit-source'));
  if(op==='add'||op==='edit'){
   const kind=el('select');
   if(op==='add'){
    for(const key of ['word','relation','facet','event'])kind.add(new Option(kindLabel[key],key));
    field('节点类型',kind);
   }
   const title=field('标题',input('input',op==='edit'?source.title:'',160));title.required=true;
   const note=field('说明',input('textarea',op==='edit'?source.text:'',4000));note.rows=4;
   collect=()=>op==='add'?{kind:kind.value,title:title.value.trim(),text:note.value}:
                           {node:source.id,title:title.value.trim(),text:note.value};
   title.focus();
  }else if(op==='link'){
   const search=field('查找目标节点',input('input','',200));search.placeholder='名称、QQ、话题或编号';
   const target=field('目标节点',el('select'));target.size=6;target.required=true;
   let cap=120;
   const more=btn('显示更多目标',()=>{cap+=120;fill();});body.append(more);
   const fill=()=>{
    const rows=(search.value.trim()?findNodes(index,search.value):net.nodes).filter(n=>n.id!==source.id);
    target.replaceChildren(...rows.slice(0,cap).map(n=>{
     const opt=new Option(kindLabel[n.kind]+' · '+(n.title||n.label)+' · '+(n.at||n.id.slice(-8)),n.id);
     opt.title=n.id;return opt;
    }));
    target.selectedIndex=-1;
    more.hidden=rows.length<=cap;
    message.textContent=rows.length?'':'没有匹配的节点';
   };
   search.oninput=()=>{cap=120;fill()};fill();
   const label=field('关系名称',input('input','关联',160));label.required=true;
   collect=()=>{
    const edge=[source.id,target.value,'cross',label.value.trim()];
    if(net.edges.some(e=>e[0]===edge[0]&&e[1]===edge[1]&&e[3]===edge[3]))throw Error('相同方向和名称的连线已存在');
    return {edges:[edge]};
   };
   search.focus();
  }else if(op==='unlink'){
   const edges=net.edges.filter(([a,b])=>a===source.id||b===source.id);
   const choices=el('div',null,'edit-links');body.append(choices);
   const checks=edges.map(edge=>{
    const [a,b,,reason]=edge,other=net.byId.get(a===source.id?b:a);
    const line=el('label'),box=el('input');box.type='checkbox';
    line.append(box,el('span',(a===source.id?'→ ':'← ')+reason+' · '+(other.title||other.label)));
    choices.append(line);return box;
   });
   if(!edges.length){choices.textContent='这个节点没有连线。';submit.disabled=true;}
   collect=()=>{
    const chosen=edges.filter((_,i)=>checks[i].checked);
    if(!chosen.length||chosen.length>64)throw Error('请选择 1 至 64 条连线');
    return {edges:chosen};
   };
  }else{
   const count=net.edges.filter(([a,b])=>a===source.id||b===source.id).length;
   body.append(el('p','将从记忆图移除此节点及其 '+count+' 条连线，保留 QQ 聊天原文。'));
   collect=()=>({node:source.id});
  }
 }
 mode.onchange=render;
 body.addEventListener('input',disarm);
 form.onsubmit=async e=>{
  e.preventDefault();if(busy)return;
  try{
   const data=collect(),op=mode.value;
   if(!armed&&(op==='delete'||op==='unlink')){
    armed=true;submit.textContent=op==='unlink'?'确认删除 '+data.edges.length+' 条连线':'确认删除节点';
    message.textContent=op==='unlink'?'两端节点及其他连线都会保留。':'确认后写入记忆图。';return;
   }
   if(!request)request=crypto.randomUUID();
   busy=true;submit.disabled=true;mode.disabled=true;body.inert=true;
   await save({snapshot,request,operation:op,payload:JSON.stringify(data)});
   dialog.close();onSaved();
  }catch(error){message.textContent=String(error?.message||error);}
  finally{busy=false;submit.disabled=false;mode.disabled=false;body.inert=false;}
 };
 $('editCancel').onclick=()=>{if(!busy)dialog.close();};
 dialog.addEventListener('cancel',e=>{if(busy)e.preventDefault();});
 return (model,searchIndex,token,node,op)=>{
  net=model;index=searchIndex;snapshot=token;source=node;
  mode.replaceChildren(...Object.entries(labels).filter(([k])=>source||k==='add').map(([k,label])=>new Option(label,k)));
  mode.value=source?op:'add';dialog.showModal();render();
 };
}
