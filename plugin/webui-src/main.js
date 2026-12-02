import {loadPreferences,resetPreferences,setting} from './preferences.js';
import {eventBrowser} from './events.js';
const $=id=>document.getElementById(id);
const narrow=matchMedia('(max-width:740px)'),overlayDetails=matchMedia('(max-width:980px)');
function setBrowse(open){
 $('browsePanel').hidden=!open;
 $('graphApp').toggleAttribute('data-browse-closed',!open);
 $('browseToggle').setAttribute('aria-expanded',String(open));
}
function setDetail(open){
 $('detailPanel').hidden=!open;
 $('graphApp').toggleAttribute('data-detail',open);
 $('detailToggle').setAttribute('aria-expanded',String(open));
}
function setSettings(open){
 $('viewSettings').hidden=!open;
 $('settingsToggle').setAttribute('aria-expanded',String(open));
 if(!open)$('ringSettings').open=false;
}
function revealDetail(){
 if(narrow.matches)setBrowse(false);
 if(overlayDetails.matches)setSettings(false);
 setDetail(true);
}
function closePanel(close,button){close(false);$(button).focus()}
$('browseToggle').onclick=()=>{
 const open=$('browsePanel').hidden;
 if(open&&narrow.matches){setDetail(false);setSettings(false)}
 setBrowse(open);
 if(open)$('query').focus();
};
$('detailToggle').onclick=()=>{if($('detailPanel').hidden)revealDetail();else setDetail(false)};
$('settingsToggle').onclick=()=>{
 const open=$('viewSettings').hidden;
 if(open&&overlayDetails.matches)setDetail(false);
 if(open&&narrow.matches)setBrowse(false);
 setSettings(open);
};
$('closeBrowse').onclick=()=>closePanel(setBrowse,'browseToggle');
$('closeDetail').onclick=()=>closePanel(setDetail,'detailToggle');
$('closeSettings').onclick=()=>closePanel(setSettings,'settingsToggle');
document.addEventListener('keydown',event=>{
 if(event.key!=='Escape'||$('graphEditor').open||$('lineType').getAttribute('aria-expanded')==='true')return;
 if(!$('viewSettings').hidden)closePanel(setSettings,'settingsToggle');
 else if(overlayDetails.matches&&!$('detailPanel').hidden)closePanel(setDetail,'detailToggle');
 else if(narrow.matches&&!$('browsePanel').hidden)closePanel(setBrowse,'browseToggle');
 else return;
 event.stopImmediatePropagation();event.preventDefault();
},true);
setBrowse(!narrow.matches);
narrow.addEventListener('change',()=>setBrowse(!narrow.matches));
function el(tag,text,cls){const n=document.createElement(tag);if(text!=null)n.textContent=text;if(cls)n.className=cls;return n}
function btn(text,fn,cls='tool'){const b=el('button',text,cls);b.type='button';b.onclick=fn;return b}
const api=(name,args)=>window.maibot.query(name,args);
const state={scope:'',topic:null,mode:'all',search:'',topics:0,events:0,page:0};
let revision=0,selection=0;
function status(t,bad=false){$('status').textContent=t;$('status').classList.toggle('error',bad)}
function info(title,meta,body,when=''){++selection;$('details').replaceChildren(el('span',meta,'muted'),el('h2',title),...(when?[el('small',when,'node-time')]:[]),el('p',body,'detail-body'))}
function fail(e){status('读取失败，可点刷新重试',true);info('读取失败','',String(e?.message||e))}
function date(t){if(!t)return '';if(typeof t==='string'&&!/^\d+(\.\d+)?$/.test(t))return t.replace('T',' ').slice(0,19);
 return new Date(Number(t)*1000).toLocaleString('zh-CN',{hour12:false})}
function pager(host,offset,step,more,go){
 host.replaceChildren();host.hidden=!offset&&!more;if(host.hidden)return;
 const a=btn('上一页',()=>go(offset-step)),b=btn('下一页',()=>go(offset+step));a.disabled=!offset;b.disabled=!more;
 host.append(a,el('span','第 '+(1+Math.floor(offset/step))+' 页','num'),b)
}
function menu(label,count,fn,active){const b=btn('',fn,'row'+(active?' active':''));b.append(el('span',label),el('small',String(count),'num'));return b}
async function showMessage(uid,start=0,scope=state.scope){
 revealDetail();const rev=revision,token=++selection;
 try{const r=await api('message',{scope,uid,start});if(rev!==revision||token!==selection)return;
 if(!r.mid){info('未找到原文','','');return}
 info(r.user_nickname||(r.who==='bot'?'麦麦':'用户'),'原始消息 · '+date(r.at),r.body||'（非文本消息）');
 $('details').append(el('small','消息 ID '+r.mid,'num'));
 if(r.quote_mid||r.reply_to)$('details').append(el('small','引用目标 '+(r.quote_mid||r.reply_to),'muted'));
 if(start||start+4000<r.size){const nav=el('div',null,'pager');pager(nav,start,4000,start+4000<r.size,v=>showMessage(uid,v,scope));$('details').append(nav)}
 }catch(e){if(rev===revision&&token===selection)fail(e)}
}
async function render(){
 if(!treeBrowser)return;
 const rev=++revision;++selection;status('读取中…');info('节点详情','','');
 const isAll=state.mode==='all',songs=state.mode==='songs',isTree=state.mode==='tree';$('tabAll').setAttribute('aria-selected',isAll);$('tabSongs').setAttribute('aria-selected',songs);$('jobFilter').hidden=!songs;$('scope').disabled=isAll||songs;$('scope').hidden=isAll;$('atlasNav').hidden=!isAll;$('find').hidden=false;$('purpose').hidden=!isTree;$('tabTree').setAttribute('aria-selected',isTree);$('volume').hidden=!isTree&&!isAll;$('physicsPanel').hidden=!isTree&&!isAll;
 $('settingsToggle').hidden=!(isTree||isAll);$('atlasFit').hidden=!isAll;if(!isAll&&!isTree)setSettings(false);
 $('editGraph').hidden=!isAll;
 $('tabHistory').setAttribute('aria-selected',state.mode==='archive');
 $('archive').hidden=isTree||isAll;$('legend').hidden=!isTree&&!isAll;
 $('query').placeholder=songs?'搜索歌曲':isAll?'模糊搜索所有节点':isTree?'搜索事件':'搜索消息正文';$('query').value=state.search;
 for(const k of ['list','archive'])$(k).replaceChildren();
 $('topicPager').hidden=$('graphPager').hidden=true;
 try{
  const cat=await api('catalog',{scope:state.scope});if(rev!==revision)return;
  state.scope=cat.scope;$('scope').replaceChildren(...cat.scopes.map(s=>{const o=el('option',s.label+(s.owner?'（主人）':'')+' · '+s.n);o.value=s.scope;return o}));$('scope').value=state.scope;
  const c=cat.counts;$('stats').textContent='全库 · '+c.utterance+' 条原文 / '+c.conversation_event+' 个事件 / '+c.facet_evidence+' 条人格依据';
  if(isAll){await treeBrowser.overview(cat,rev);return}
  if(songs){await treeBrowser.songs(cat,rev);return}
  if(isTree){await treeBrowser.display(cat,rev);return}
   $('title').textContent='消息原文';$('size').textContent='时间倒序';$('list').append(el('p','搜索范围为当前会话。','muted'));
   const out=await api('archive',{scope:state.scope,search:state.search,offset:state.page});if(rev!==revision)return;
   for(const r of out.records){const b=btn('',()=>showMessage(r.uid),'record');b.append(el('small',r.user_nickname+' · '+date(r.at)),el('span',r.preview||'（非文本消息）'));$('archive').append(b)}
   if(!out.records.length)$('archive').append(el('p','没有匹配的消息。','hint'));
   pager($('graphPager'),state.page,24,out.more,v=>{state.page=v;render()})
  status('已读取')
 }catch(e){if(rev===revision)fail(e)}
}
function change(v){treeBrowser?.leaveEdit();setDetail(false);setSettings(false);Object.assign(state,{topic:null,eventKey:'',turnOffset:0,search:'',events:0,topics:0,page:0},v);render()}
$('purpose').onchange=()=>{state.topics=0;state.eventKey='';state.turnOffset=0;render()};$('jobFilter').onchange=()=>{state.page=0;render()};$('tabSongs').onclick=()=>change({mode:'songs'});$('tabAll').onclick=()=>change({mode:'all'});$('tabTree').onclick=()=>change({mode:'tree'});$('tabHistory').onclick=()=>change({mode:'archive'});
$('scope').onchange=()=>change({scope:$('scope').value});
let searchTimer;
$('query').addEventListener('input',()=>{clearTimeout(searchTimer);if(state.mode==='all')searchTimer=setTimeout(()=>{
 if(state.mode==='all')treeBrowser?.filterAtlas($('query').value.trim(),false);
},100)});
$('find').onsubmit=e=>{e.preventDefault();if(state.mode==='all'){treeBrowser.filterAtlas($('query').value.trim());return}change({search:$('query').value.trim().slice(0,100)})};
async function start(){
 $('refresh').disabled=true;
 try{
  await window.maibot.ready;await loadPreferences();
  $('atlasSpacing').value=setting('spacing','normal');
  treeBrowser=eventBrowser({$,el,btn,menu,pager,api,state,render,info,revealDetail,showMessage,date,alive:r=>revision===r,status});
  $('refresh').onclick=()=>['all','tree'].includes(state.mode)?treeBrowser.refresh():render();await render()
 }catch(e){fail(e)}finally{$('refresh').disabled=false}
}
$('viewDream').onclick=async()=>{
 revealDetail();const ticket=++selection;
 try{
  const {dream,hour,enabled}=await api('latestDream',{});
  if(ticket!==selection)return;
  const schedule=enabled?'每天 '+String(hour).padStart(2,'0')+' 时（北京时间）':'自动梦境已关闭';
  info(dream.day?dream.day+' 的梦':'最近梦境',schedule,dream.story||dream.state||'尚无梦境记录');
  if(dream.replay){
   const r=dream.replay,g=dream.graph_audit;
   $('details').append(el('h3','说话风格与节点关联'),el('p','回看 '+r.messages+' 条消息（当天 '+r.today+' 条），新增 '+r.new_styles.length+' 项风格、'+r.new_proofs+' 处实践依据、'+r.new_callbacks.length+' 处历史重提。','detail-body'));
   for(const f of r.styles)$('details').append(el('p',f.phrase+' · '+f.scenes.join('、'),'detail-body'));
   if(g)$('details').append(el('small','核对 '+g.links_checked+' 条图谱连线，缺失端点 '+g.dangling+' 条。','node-time'));
  }
  if(dream.audit){
   const a=dream.audit;
   $('details').append(el('h3','记忆整理 · '+dream.state),el('p','核对 '+a.facts+' 条知识、'+a.sources+' 处原话；修复 '+a.repaired+' 个引用，隔离 '+a.quarantined+' 处无效依据，隐藏 '+a.unsupported+' 条无依据知识，'+a.awaiting_turn+' 处等待归入对话轮。','detail-body'));
  }
  if(dream.node_audit){
   const review=dream.node_audit;
   const message=review.rejected?.length?review.rejected[0].reason:review.edits?.length?'已更新事件，原话可在各对话轮查看。':'复审后保留原事件。';
   $('details').append(el('h3','事件复审'),el('p',message,'detail-body'));
  }
 }catch(e){if(ticket===selection)fail(e)}
};
$('viewDefaults').onclick=async()=>{
 if(!treeBrowser)return;
 const app=document.querySelector('.app');app.inert=true;
 try{
  await resetPreferences();treeBrowser.resetSettings();$('atlasSpacing').value='normal';await render();
 }catch(e){status('恢复默认失败，可再次点击重试',true)}
 finally{app.inert=false}
};
$('refresh').onclick=start;start();
