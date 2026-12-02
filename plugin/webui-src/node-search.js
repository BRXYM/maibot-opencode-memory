const fold = value => String(value ?? '').normalize('NFKC').toLocaleLowerCase().replace(/[\s\p{P}\p{S}]+/gu, '');
export const kindLabel={event:'事件',summary:'总结',turn:'对话轮',facet:'人格',person:'用户',subject:'曲目',word:'文字',relation:'关系',change:'变化'};

function oneEdit(a,b){
  if(a.length<3||Math.abs(a.length-b.length)>1)return false;
  let i=0,j=0,errors=0;
  while(i<a.length&&j<b.length){
    if(a[i]===b[j]){i++;j++;continue;}
    if(++errors>1)return false;
    if(a.length>=b.length)i++;
    if(b.length>=a.length)j++;
  }
  return errors+a.length-i+b.length-j<=1;
}

function match(token,field,fuzzy){
  if(!field)return 0;
  if(field===token)return 120;
  const start=field.indexOf(token);
  if(start>=0)return 85+(start===0?10:0)+10*token.length/field.length;
  if(!fuzzy||token.length<2)return 0;
  if(oneEdit(token,field))return 52;
  let first=-1,pos=-1;
  for(const char of token){
    pos=field.indexOf(char,pos+1);
    if(pos<0)return 0;
    if(first<0)first=pos;
  }
  return pos-first+1<=token.length*3?40+10*token.length/(pos-first+1):0;
}

export function indexNodes(net){
  return net.nodes.map(n=>{
    const aliases=n.kind==='person'?(net.adj.get(n.id)||[]).map(e=>net.byId.get(e.to)).filter(x=>x?.accountName).map(x=>x.label):[];
    const topic=n.column!=null?net.byId.get(net.events[n.column]?.key)?.title:'';
    return {node:n,primary:[n.label,n.title,n.qq].filter(Boolean).map(fold),aliases:aliases.map(fold),
      extra:[n.id,n.text,n.preview,n.meta,topic,n.at,n.until,n.impressionCaption,kindLabel[n.kind],
        ...(n.lessons||[]).map(l=>l.trait)].filter(Boolean).map(fold)};
  });
}

export function findNodes(index,query){
  const tokens=String(query).trim().split(/\s+/u).map(fold).filter(Boolean);
  if(!tokens.length)return [];
  const ranked=[];
  for(const entry of index){
    let score=0;
    for(const token of tokens){
      const primary=Math.max(0,...entry.primary.map(s=>match(token,s,true)),...entry.aliases.map(s=>match(token,s,true)*.9));
      const extra=Math.max(0,...entry.extra.map(s=>match(token,s,false)))*.55;
      if(!primary&&!extra){score=0;break;}
      score+=Math.max(primary,extra);
    }
    if(score)ranked.push({node:entry.node,score});
  }
  return ranked.sort((a,b)=>b.score-a.score||a.node.id.localeCompare(b.node.id)).map(r=>r.node);
}
