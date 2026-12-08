'use strict';
// Run after python scripts/build.py --public. The comparison uses the same catalogue
// on both sides and reproduces the previous browser matching fields and normalization.
const assert=require('node:assert/strict');
const pack=require('../dist/data/search.json');
const articles=require('../dist/data/articles.json');
const authorRows=require('../dist/data/authors.json');
const {create}=require('../web/search.js');
const authors=Object.fromEntries(authorRows.map(author=>[author.id,author]));
const articleById=Object.fromEntries(articles.map(article=>[article.id,article]));
const oldKey=s=>String(s).normalize('NFKC').toLowerCase().replace(/\s/g,'').replaceAll('山崎天','山﨑天');
const oldFields=articles.map(article=>[article.id,oldKey([
 article.title,article.guide||'',article.publisher,article.byline,article.editorial_kind,
 authors[article.author_id].name,...article.members,...article.songs,...article.categories
].join(' '))]);
const oldSearch=raw=>oldFields.filter(([,text])=>raw.trim().split(/\s+/).every(word=>text.includes(oldKey(word))))
 .map(([id])=>id);
const search=create(pack,articles,authors).search;
const compare=(a,b)=>b[1].score-a[1].score||
 (articleById[b[0]].published_at||'').localeCompare(articleById[a[0]].published_at||'')||
 articleById[a[0]].url.localeCompare(articleById[b[0]].url);
const corpus={
 'そこさく': 'そこ曲がったら、櫻坂？',
 '乃木中':'乃木坂工事中',
 '乃木どこ':'乃木坂って、どこ？',
 'けやかけ':'欅って、書けない？',
 'ひなあい':'日向坂で会いましょう',
 'がな推し':'ひらがな推し',
 '乃木スタ':'乃木坂スター誕生！',
 '乃木坂ANN':'乃木坂46のオールナイトニッポン',
 'サクみみ':'さくみみ',
 '乃木のの':'乃木坂46の「の」',
 'ひなたひ':'日向坂46の「ひ」',
 'るんちゃん':'森田ひかる','ルンチャン':'森田ひかる','森田　ひかる':'森田ひかる',
 '森田ひかるさん':'森田ひかる','Hikaru Morita':'森田ひかる','Morita Hikaru':'森田ひかる',
 '夏鈴ちゃん':'藤吉夏鈴','藤吉　夏鈴':'藤吉夏鈴','藤吉夏鈴さん':'藤吉夏鈴','Karin Fujiyoshi':'藤吉夏鈴',
 '山崎天':'山﨑天','天ちゃん':'山﨑天','山﨑　天':'山﨑天','山崎 天':'山﨑天',
 'れなぁ':'守屋麗奈','ゆーづ':'中嶋優月',
 'きっき':'五百城茉央','かっきー':'賀喜遥香','Ｋａｋｉ Ｈａｒｕｋａ':'賀喜遥香',
 'しょげこ':'正源司陽子','こさかな':'小坂菜緒','おすし':'金村美玖','丹生ちゃん':'丹生明里',
 'てち':'平手友梨奈','ねるちゃん':'長濱ねる','あしゅ':'齋藤飛鳥','べみほ':'渡邉美穂',
 'ゆいぽん':'小林由依','yousti':'小林由依','ひめたん':'中元日芽香',
 'いとうかりん':'伊藤かりん','長浜ねる':'長濱ねる','渡辺理佐':'渡邉理佐',
 '渡辺美穂':'渡邉美穂','高橋未来虹':'髙橋未来虹','きょんこ':'齊藤京子','ゆっかー':'菅井友香',
 'まいやん':'白石麻衣','ななせまる':'西野七瀬','まなったん':'秋元真夏',
 'まつりちゃん':'松田里奈','ほのす':'田村保乃','ちゅけもん':'武元唯衣','いのり':'井上梨名',
 'どろかつ':'増本綺良','にゃぎ':'井上和','あるのちゃん':'中西アルノ',
 'てれぱん':'池田瑛紗','さくたん':'川﨑桜','川崎桜':'川﨑桜','よだちゃん':'与田祐希',
 'かとし':'加藤史帆','みーぱん':'佐々木美玲','すーじー':'富田鈴花','かほりん':'藤嶌果歩',
 'はるはる':'山下葉留花','ひらほー':'平尾帆夏','まなみん':'大野愛実'
};
const explicit=[
 'そこさく 過去','そこさく 運動会','そこさく 藤吉夏鈴','ひなあい 丹生ちゃん',
 '乃木中 かっきー','森田ひかる ダンス','るんちゃん 表現','ゆーづ バラエティ',
 '藤吉夏鈴 前田敦子','秋元康 口パク','欅坂46 センター','櫻坂46 世代交代',
 '日向坂46 卒業','乃木中 乃木どこ','欅って書けない 運動会','ひらがな推し 日向坂46',
 '山﨑　天 表現','そこさく　　大運動会','櫻坂46 / 紅白','ひなあい 卒業',
 'かりん','さくちゃん','なお','天','るん','れな','スター誕生','無言の宇宙','桜月',
 '欅共和国','Ｗ－ＫＥＹＡＫＩ ＦＥＳ','ひな誕祭','真夏の全国ツアー',
 '乃木坂46時間ＴＶ','非実在検索票あいうえお999','金田哲 吉本坂46',
 'ひな会い 卒業','欅坂46 平手友梨奈','長濱ねる 写真集','齋藤飛鳥 演技',
 '旧グループ 欅坂46','欅共和国 2019','けやかけ 過去回','乃木中 放送初期'
];
const queries=[...new Set([...Object.keys(corpus),...Object.values(corpus),...explicit])];
const report={queries:queries.length,baselineZero:0,currentZero:0,oldZeroRepaired:0,
 sameIdentityQueries:0,ranked:0,topThree:0,results:{}};
const complete=match=>[...match.results].filter(([,row])=>row.matched===match.count).sort(compare);
for(const query of queries){
 const baseline=oldSearch(query), match=search(query), ranked=complete(match);
 const top=ranked.slice(0,3).map(([id,row])=>({title:articleById[id].title,url:articleById[id].url,reasons:row.reasons}));
 report.baselineZero+=Number(!baseline.length);
 report.currentZero+=Number(!ranked.length);
 report.oldZeroRepaired+=Number(!baseline.length&&ranked.length>0);
 report.results[query]={old:baseline.length,full:ranked.length,additional:ranked.filter(([id])=>!baseline.includes(id)).length,
  partial:match.results.size-ranked.length,top};
 if(corpus[query]){
  assert.deepEqual([...match.results.keys()], [...search(corpus[query]).results.keys()],query);
  report.sameIdentityQueries++;
 }
}
const benchmarks=[
 ['そこさく 運動会','n7649528583e0',5],['そこ曲がったら櫻坂？ 運動会','n7649528583e0',5],
 ['乃木どこ 乃木中','na15d36edd2fb',6],['乃木中 乃木どこ','ne322b71aaabc',6],
 ['ゆーづ','nc1374965e2ff',15],['伊藤かりん','n3c3238544d23',10],['キッキ','五百城茉央',10],
 ['そこさく 藤吉夏鈴','酸っぱいチャーハン',4],['欅共和国 2019','欅共和国',5]
];
for(const [query,identifier,limit] of benchmarks){
 const rows=complete(search(query)).slice(0,limit);
 const index=rows.findIndex(([id])=>articleById[id].url.includes(identifier)||articleById[id].title.includes(identifier));
 assert.ok(index>=0,query+' / '+identifier);
 report.ranked++;report.topThree+=Number(index<3);
}
const predecessor=articleById[articles.find(a=>a.title.includes('来週で最終回なんですかね'))?.id];
assert.ok(predecessor);
assert.ok(!search('乃木中').results.has(predecessor.id));
assert.match(search('乃木中',true).results.get(predecessor.id).reasons[0],/関連番組/);
const sushi=articles.find(a=>a.title.includes('向井純葉ちゃんが食べたあの寿司'));
assert.ok(sushi&&!search('おすし').results.has(sushi.id));
assert.equal(search('かりん').personNames.size,2);
assert.equal(search('さくちゃん').personNames.size,2);
assert.equal(search('非実在検索票あいうえお999').results.size,0);
const lyrics=articles.find(a=>a.url.endsWith('/n22ad85bdf01e'));
assert.ok(lyrics&&!search('乃木どこ').results.has(lyrics.id));
console.log(JSON.stringify(report,null,2));
