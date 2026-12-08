'use strict';
const assert=require('node:assert/strict');
const {create}=require('../web/search.js');
const fixture=[
 {id:'subject',title:'るんちゃんのダンス',categories:[],songs:[],author_id:'writer'},
 {id:'mention',title:'そこ曲がったら、櫻坂？という番組',categories:[],songs:[],author_id:'writer'},
 {id:'predecessor',title:'欅って、書けない？',categories:[],songs:[],author_id:'writer'},
 {id:'literal',title:'おすしを食べる',categories:[],songs:[],author_id:'writer'}
];
const pack={
 people:{'森田ひかる':[['るんちゃん','hikarumorita'],[]],'金村美玖':[['おすし'],[]]},
 programs:[
  {id:'current',name:'そこ曲がったら、櫻坂？',aliases:['そこさく'],history:['previous']},
  {id:'previous',name:'欅って、書けない？',aliases:['けやかけ'],history:['current']}
 ],
 topics:{'ダンス':['振付']},
 docs:{
  subject:[{p:{'森田ひかる':[3,1,true]}},{'ダンス':1},[]],
  mention:[{p:{'森田ひかる':[1,8,false]},b:{current:[3,1,false]}},{'ダンス':8},['page_body']],
  predecessor:[{b:{previous:[3,1,false]}},{},[]]
 }
};
const search=create(pack,fixture,{}).search;
for(const q of ['森田ひかる','森田　ひかる','森田ひかるさん','るんちゃん','ルンチャン','Hikaru Morita','Ｈｉｋａｒｕ　Ｍｏｒｉｔａ']){
 const found=search(q).results;
 assert.deepEqual([...found.keys()],['subject','mention']);
 assert.ok(found.get('subject').score>found.get('mention').score);
}
assert.equal(search('るんちゃん / ダンス').results.get('mention').matched,2);
assert.equal(search('振付').results.get('subject').matched,1);
assert.deepEqual([...search('そこさく').results.keys()],['mention']);
assert.deepEqual([...search('そこさく',true).results.keys()],['mention','predecessor']);
assert.equal(search('そこさく 歴史').results.get('mention').matched,1);
assert.equal(search('おすし').results.size,0);
