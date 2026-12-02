// The sandboxed iframe sends preferences to its own plugin on the user's machine.
let values={},loaded=false,writing=false,timer=0,delay=0,lastSent=-Infinity;
let inFlight=null,resetting=false;
const pending=new Map();
const state=()=>document.getElementById('settingsSaveState');
function status(message){state().textContent=message}
export async function loadPreferences(){
 const next={};
 let offset=0;
 do{
  const page=await window.maibot.query('preferences',offset?{offset}:{});
  Object.assign(next,page.settings);offset=page.next;
 }while(offset);
 values=next;loaded=true;
}
export function setting(key,fallback){return Object.hasOwn(values,key)?values[key]:fallback}
export function saveSetting(key,value,immediate=true){
 if(resetting||!loaded||JSON.stringify(values[key])===JSON.stringify(value))return;
 values[key]=value;pending.set(key,value);status('保存中…');
 if(immediate||performance.now()-lastSent>=180)flushSettings();
 else if(!writing&&!timer)timer=setTimeout(flushSettings,180);
}
export async function flushSettings(){
 clearTimeout(timer);timer=0;
 if(resetting||writing||!pending.size)return;
 writing=true;lastSent=performance.now();
 const batch=new Map();
 for(const [k,v] of pending){
  // savePreferences accepts at most 10,000 characters per patch.
  if(batch.size&&JSON.stringify(Object.fromEntries([...batch,[k,v]])).length>9500)break;
  batch.set(k,v);pending.delete(k);
 }
 try{
  inFlight=window.maibot.action('savePreferences',{changes:JSON.stringify(Object.fromEntries(batch))});
  const receipt=await inFlight;
  if(!receipt?.saved)throw Error('未取得保存回执');
  delay=0;
  if(!pending.size)status('设置已保存');
 }catch{
  for(const [k,v] of batch)if(!pending.has(k))pending.set(k,v);
  delay=Math.min(8000,Math.max(500,delay*2));status('保存失败，正在重试…');
 }finally{
  writing=false;inFlight=null;
  if(!resetting&&pending.size)timer=setTimeout(flushSettings,delay);
 }
}
window.addEventListener('pagehide',flushSettings);
document.addEventListener('visibilitychange',()=>{if(document.hidden)flushSettings()});

export async function resetPreferences(){
 if(resetting||!loaded)return;
 resetting=true;clearTimeout(timer);timer=0;
 try{
  if(inFlight)await inFlight.catch(()=>{});
  const result=await window.maibot.action('resetPreferences',{});
  if(!result?.saved)throw Error('未取得重置回执');
  pending.clear();values={};delay=0;status('已恢复默认设置');
 }finally{
  resetting=false;
  if(pending.size)timer=setTimeout(flushSettings,delay);
 }
}
