'use strict';
((root) => {
 const marks=/[\s\u3000、,。.!?？！・「」『』【】（）()［］\[\]〈〉《》：:【】"'“”‘’#]+/gu;
 const key=value=>String(value??'').normalize('NFKC').toLowerCase().replace(/[ァ-ヶ]/g,
  c=>String.fromCharCode(c.charCodeAt(0)-96)).replace(marks,'');
 const bits={title:1,heading:2,tag:4,body:8,metadata:16};
 const titleIndex=0, baseIndex=1, mention=1, subject=3;
 const sourceLabel=mask=>mask&bits.title?'タイトル':mask&bits.heading?'見出し':mask&bits.tag?'タグ':
  mask&bits.body?'本文・概要で言及':'収集時の分類';
 function termsBySpelling(terms){
  const result=new Map();
  for(const [word,flags] of Object.entries(terms)){
   const spelling=key(word);
   result.set(spelling,(result.get(spelling)||0)|flags);
  }
  return result;
 }
 const weights=[0,22,46,82];

 function create(pack,articles,authors){
  const dictionaries=new Map();
  const identities=new Map();
  function add(raw,id,name,kind,canonical=false){
   const term=key(raw);
   if(!term)return;
   const values=dictionaries.get(term)||new Map();
   // A normalised spelling can correspond to more than one person or programme.
   values.set(id,{id,name,kind,canonical:canonical||values.get(id)?.canonical||false});
   dictionaries.set(term,values);
  }
  for(const [name,[aliases,ids]] of Object.entries(pack.people)){
   identities.set(name,ids);
   add(name,name,name,'person',true);
   for(const alias of aliases)add(alias,name,name,'person');
  }
  const programs=new Map(pack.programs.map(program=>[program.id,program]));
  for(const program of programs.values()){
   add(program.name,program.id,program.name,'program',true);
   for(const alias of [...program.aliases,...program.ambiguous||[]]){
    add(alias,program.id,program.name,'program');
   }
  }
  const topics=new Map();
  for(const [name,aliases] of Object.entries(pack.topics)){
   for(const alias of [name,...aliases]){
    const spelling=key(alias);
    // Canonical query spelling wins if several topic definitions share a term.
    if(spelling===key(name)||!topics.has(spelling))topics.set(spelling,name);
   }
  }
  const docs=new Map();
  for(const article of articles){
   const [entities,terms]=Object.hasOwn(pack.docs,article.id)?pack.docs[article.id]:[{},{}];
   const fields=[article.guide,article.publisher,article.byline,article.editorial_kind,
    authors[article.author_id]?.name,authors[article.author_id]?.id,
    ...article.categories,...article.groups||[],...article.members||[],...article.songs||[]].filter(Boolean).map(key);
   docs.set(article.id,{
    text:[key(article.title),fields], p:entities.p||{}, b:entities.b||{}, s:entities.s||{},
    terms:termsBySpelling(terms)
   });
  }
  function parse(raw){
   const words=String(raw).normalize('NFKC').trim().split(/[\s／/|]+/u).map(key).filter(Boolean);
   const unique=new Map();
   for(let i=0;i<words.length;i++){
    let term=words[i];
    // Rejoin a split full name or romanized name. Other terms remain independent.
    for(let end=Math.min(words.length,i+5);end>i+1;end--){
     const joined=words.slice(i,end).join('');
     if(dictionaries.has(joined)){
      term=joined;
      i=end-1;
      break;
     }
    }
    const entries=dictionaries.get(term)||dictionaries.get(term.replace(/(?:ちゃん|さん|くん|氏|君|様)$/u,''));
    const values=entries?[...entries.values()]:[];
    const canonical=values.filter(row=>row.canonical);
    unique.set(term,{term,identities:canonical.length?canonical:values,topic:topics.get(term)});
   }
   return [...unique.values()];
  }
  function entityMatch(row, clause, includeHistory){
   let best=null;
   for(const item of clause.identities){
    const data=item.kind==='person'?row.p:row.b;
    const entry=Object.hasOwn(data,item.id)?data[item.id]:null;
    if(entry){
     const [level,mask,fromAlias]=entry;
     const directName=item.canonical&&row.text[titleIndex].includes(key(item.name));
     const reason=item.kind==='person'?
      (level===subject?'人物考察':level===mention?'人物への言及':'関連人物'):
      (level===mention?'番組への言及':'番組');
     const evidence=mask&bits.title?'':('・'+sourceLabel(mask));
     const candidate={weight:weights[level]+(directName?18:0)+(mask&bits.title?10:0),
      reason:reason+'：'+item.name+(!item.canonical||fromAlias?'（別表記'+evidence+'）':evidence)};
     if(!best||candidate.weight>best.weight)best=candidate;
    }
    if(item.kind==='program'&&includeHistory&&!entry){
     for(const relatedId of programs.get(item.id).history||[]){
      if(!Object.hasOwn(row.b,relatedId))continue;
      const candidate={weight:10+row.b[relatedId][0],reason:'関連番組：'+programs.get(relatedId).name};
      if(!best||candidate.weight>best.weight)best=candidate;
     }
    }
   }
   return best;
  }
  function literalMatch(row,{term,topic}){
   const title=row.text[titleIndex].includes(term);
   if(title)return {weight:row.text[titleIndex]===term?105:69,reason:''};
   for(const [song,[level,mask]] of Object.entries(row.s)){
    if(key(song)===term)return {weight:weights[level],reason:'楽曲：'+song+'・'+sourceLabel(mask)};
   }
   const mask=row.terms.get(term)||row.terms.get(key(topic))||0;
   if(mask&bits.title)return {weight:51,reason:'関連語：'+topic};
   if(mask&(bits.heading|bits.tag))return {weight:45,reason:sourceLabel(mask)+'：'+(topic||term)};
   if(row.text[baseIndex].some(field=>field.includes(term)))return {weight:36,reason:'書き手・分類などで一致'};
   if(mask){
    return {weight:19,reason:'本文・概要で言及：'+(topic||term)};
   }
   return null;
  }
  function search(raw,includeHistory=false){
   const clauses=parse(raw), results=new Map(), personNames=new Map();
   const kinds=new Set();
   let aliasUsed=false,ambiguous=false;
   for(const clause of clauses){
    ambiguous||=clause.identities.length>1;
    for(const item of clause.identities){
     kinds.add(item.kind);
     aliasUsed||=!item.canonical;
     if(item.kind==='person')personNames.set(item.name,identities.get(item.name));
    }
   }
   if(clauses.length){
    for(const [id,row] of docs){
     let score=0, matched=0;
     const reasons=[];
     for(const clause of clauses){
      const result=clause.identities.length?entityMatch(row,clause,includeHistory):literalMatch(row,clause);
      if(!result)continue;
      score+=result.weight;
      matched++;
      if(result.reason&&!reasons.includes(result.reason))reasons.push(result.reason);
     }
     if(matched)results.set(id,{matched,score,reasons});
    }
   }
   const hasHistory=clauses.some(clause=>clause.identities.some(item=>
    item.kind==='program'&&programs.get(item.id).history?.length));
   return {results,count:clauses.length,personNames,hasHistory,hasPast:clauses.some(x=>x.topic==='過去'),
    ambiguous,kind:kinds.size>1?'mixed':[...kinds][0]||'text',aliasUsed};
  }
  return {search};
 }

 root.AntennaSearch={create,key};
 if(typeof module!=='undefined')module.exports=root.AntennaSearch;
})(typeof window==='undefined'?globalThis:window);
