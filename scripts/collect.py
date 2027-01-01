"""RSS/Atom plus manually verified metadata. No article scraping, body storage, or third-party packages."""
import argparse, datetime as dt, email.utils, hashlib, html, ipaddress, json, pathlib, re, socket, sys, time, unicodedata
import urllib.request, urllib.error, urllib.parse, urllib.robotparser
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
ROOT=pathlib.Path(__file__).resolve().parents[1]
UTC=dt.timezone.utc
UA='SakuraEssayAntenna/1.0 (noncommercial RSS index)'
LIMIT=4_000_000
MISSING_MIN_CHECKS = 3
MISSING_MIN_AGE = dt.timedelta(days=1)
PAUSED_FEED_RECHECK = dt.timedelta(days=7)
ARCHIVE_INTERVAL = dt.timedelta(hours=6)
RATE_LIMIT_RECHECK = dt.timedelta(hours=6)
CREATOR_CATEGORY='制作者・クリエイター論'
LEGACY_CREATOR_CATEGORY='秋元康・制作者論'
# Relevant production contributors. A name match alone cannot publish an essay.
CREATOR_NAMES=(
    'TAKAHIRO','上野隆博','今野義雄','茅野しのぶ','杉山勝彦','いしわたり淳治','池田一真',
    'INFINITY','インフィニティ','川村茜','樋口美沙','北畑向夏花','吉岡夏穂','吉岡夏穗',
    '古山栞帆','米山美優','米花沙希','小川陽穂','佐藤美波','加藤由唯','齋藤冬優花',
    '代田梨花','高井初緑','今井誠優','松栄美海','池田鈴佳','渡辺佳穂',
    'CRE8BOY','クリエイトボーイ','Seishiro','LICO','WARNER',
    '高橋栄樹','大久保拓朗','新宮良平','山岸聖太',
)
def normalize_categories(categories):
    """Upgrade old creator labels without affecting any other category."""
    return list(dict.fromkeys(CREATOR_CATEGORY if c==LEGACY_CREATOR_CATEGORY else c
                              for c in categories))

def confirmed_members(value,rules):
    """Validate editor-confirmed names without inferring people from aliases."""
    known=set(rules.get('members',[]))
    for group in rules.get('group_rules',{}).values():known.update(group.get('members',[]))
    if not isinstance(value,list) or any(not isinstance(m,str) or m not in known for m in value):
        raise ValueError('Unknown confirmed member')
    return list(dict.fromkeys(value))

def creator_name_in_title(t):
    # ASCII word boundaries avoid matching e.g. LICO inside another word.
    return any(bool(re.search(r'(?<![a-z0-9])'+re.escape(norm(name))+r'(?![a-z0-9])',t))
               if name.isascii() else norm(name) in t for name in CREATOR_NAMES)

def read(path, default):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default

def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp=path.with_suffix(path.suffix+'.tmp');temp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');temp.replace(path)

class Text(HTMLParser):
    def __init__(self): super().__init__(); self.parts=[];self.skip=0
    def handle_starttag(self,tag,attrs):
        if tag in ('script','style'): self.skip+=1
    def handle_endtag(self,tag):
        if tag in ('script','style'): self.skip=max(0,self.skip-1)
    def handle_data(self,data):
        if not self.skip:self.parts.append(data)

def plain(s):
    p=Text();p.feed(s or '');return ' '.join(p.parts).strip()

def reviewed_title_matches(reviewed, current):
    """Match exact titles or a single layer of valid HTML character references.

    Do not normalize spacing, punctuation, case or Unicode: a real title edit
    still invalidates the prior editorial decision.
    """
    if not isinstance(reviewed, str) or not isinstance(current, str):
        return False
    if reviewed == current:
        return True

    def decode(text):
        def reference(match):
            token = match.group()
            if token.startswith('&#'):
                value = html.unescape(token)
                return value if value and '\ufffd' not in value else token
            return html.entities.html5.get(token[1:], token)
        return re.sub(r'&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);', reference, text)

    return decode(reviewed) == decode(current)

def norm(s):return re.sub(r'\s+','',unicodedata.normalize('NFKC',s)).casefold().replace('山崎天','山﨑天')

def member_terms(rules):
    """Index official names and activity names with their canonical people and groups."""
    names = {name: [] for name in rules.get('members', [])}
    for group in GROUP_ORDER:
        for name in rules.get('group_rules', {}).get(group, {}).get('members', []):
            names.setdefault(name, []).append(group)
    aliases = rules.get('member_name_variants', {})
    return {norm(term): (name, groups) for name, groups in names.items()
            for term in (name, *aliases.get(name, []))}

def canonical(url):
    p=urllib.parse.urlsplit(url.strip())
    if p.scheme not in ('https','http') or not p.hostname or p.username or p.password: raise ValueError('unsafe article URL')
    q=[(k,v) for k,v in urllib.parse.parse_qsl(p.query) if not k.lower().startswith('utm_') and k.lower() not in ('fbclid','gclid','ref','hl')]
    return urllib.parse.urlunsplit((p.scheme,p.netloc.lower(),p.path,urllib.parse.urlencode(q),''))

def safe_url(url):
    p=urllib.parse.urlsplit(canonical(url))
    if p.scheme!='https' or p.port not in (None,443):raise ValueError('HTTPS public endpoints only')
    # Known publisher hosts also work through environments whose HTTPS proxy resolves DNS.
    if p.hostname=='note.com' or p.hostname.endswith(('.hatenablog.com','.hatenablog.jp','.hateblo.jp')):return url
    for addr in socket.getaddrinfo(p.hostname,443,type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(addr[4][0]).is_global:raise ValueError('Private address blocked')
    return url

class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        safe_url(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def fetch(url,headers=None):
    safe_url(url)
    req=urllib.request.Request(url,headers={'User-Agent':UA,**(headers or {})})
    opener=urllib.request.build_opener(Redirect())
    for attempt in range(2):
        try:
            with opener.open(req,timeout=25) as response:
                data=response.read(LIMIT+1)
                if len(data)>LIMIT:raise ValueError('Feed exceeds 4 MB limit')
                return data,dict(response.headers)
        except urllib.error.HTTPError as error:
            if attempt or error.code not in (500,502,503,504) or error.headers.get('Retry-After'):
                raise
        except (TimeoutError, ConnectionResetError, urllib.error.URLError) as error:
            if attempt or (isinstance(error, urllib.error.URLError)
                           and not isinstance(error.reason,(TimeoutError, ConnectionResetError))):
                raise
        time.sleep(1)

def date(value):
    try:d=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
    except (ValueError,AttributeError):
        try:d=email.utils.parsedate_to_datetime(value)
        except (ValueError,TypeError):return None
    if not d or not d.tzinfo:return None
    return d.astimezone(UTC).isoformat()

def parse(data):
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():raise ValueError('DTD/entities not allowed')
    root=ET.fromstring(data)
    if root.tag.split('}')[-1] not in ('rss','feed','RDF'):raise ValueError('Not an RSS/Atom feed')
    for item in root.iter():
        if item.tag.split('}')[-1] not in ('item','entry'):continue
        values={};tags=[]
        for node in item:
            key=node.tag.split('}')[-1]
            if key=='link' and node.attrib.get('href'):
                if node.attrib.get('rel','alternate')=='alternate':values['link']=node.attrib['href']
            elif key=='category':
                tag=node.attrib.get('term') or node.text
                if tag:tags.append(tag)
            elif node.text:values[key]=node.text
        source = 'rss_body' if values.get('encoded') or values.get('content') else 'rss_summary'
        yield dict(search_source=source,title=html.unescape(values.get('title','')).strip(),url=values.get('link',''),published_at=date(values.get('pubDate') or values.get('published') or values.get('date')),text=plain(values.get('encoded') or values.get('content') or values.get('description') or values.get('summary') or ''),tags=tags)

def fetch_feed(url, old, robots):
    host = urllib.parse.urlsplit(url).netloc
    if host not in robots:
        parser = urllib.robotparser.RobotFileParser()
        try:
            data, _ = fetch('https://' + host + '/robots.txt')
            parser.parse(data.decode('utf-8').splitlines())
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            parser.parse([])
        robots[host] = parser
    if not robots[host].can_fetch(UA, url):
        raise ValueError('robots.txt disallows feed')
    time.sleep(1)
    headers = {}
    if not old.get('missing'):
        if old.get('etag'):
            headers['If-None-Match'] = old['etag']
        if old.get('modified'):
            headers['If-Modified-Since'] = old['modified']
    try:
        data, response_headers = fetch(url, headers)
    except urllib.error.HTTPError as error:
        if error.code == 304 and headers:
            return None, {}, None
        if error.code in (404, 410):
            return None, {}, error.code
        raise
    return data, response_headers, None


def retry_deadline(value, now):
    if value:
        try:
            if value.isascii() and value.isdecimal():
                return now + dt.timedelta(seconds=int(value))
            deadline = email.utils.parsedate_to_datetime(value)
            if deadline.tzinfo and deadline > now:
                return deadline.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return now + RATE_LIMIT_RECHECK


def acceptable_coverage(successful, total):
    return total > 0 and successful * 2 >= total


def timed_probe(*args, **kwargs):
    started = time.monotonic()
    items, health, log = probe_feed(*args, **kwargs)
    log['duration_seconds'] = round(time.monotonic() - started, 2)
    return items, health, log


def probe_feed(url, old, robots, now, *, cached=None, force=False, cooldowns=None):
    # A changed URL must be fetched immediately and without the old URL's validators.
    health = dict(old) if old.get('url', url) == url else {'last_success': old.get('last_success')}
    health['url'] = url
    missing = health.get('missing', {})
    stamp = now.isoformat()
    log = {'checked_at': stamp, 'last_success': health.get('last_success')}
    next_probe = missing.get('next_probe_at')
    if cached is None and not force and next_probe and now < dt.datetime.fromisoformat(next_probe):
        log.update(status='paused', checked_at=missing['last_checked_at'],
                   http_status=missing['http_status'], next_probe_at=next_probe)
        return (), health, log
    host = urllib.parse.urlsplit(url).hostname
    if cached is None and cooldowns is not None and host in cooldowns:
        deadline = cooldowns[host]
        if now < dt.datetime.fromisoformat(deadline):
            log.update(status='deferred', retry_at=deadline)
            return (), health, log
        del cooldowns[host]
    requested_at = time.monotonic()
    try:
        if cached is None:
            data, headers, http_status = fetch_feed(url, health, robots)
        else:
            data, headers, http_status = cached.read_bytes(), {}, None
        if http_status:
            first_missing_at = missing.get('first_missing_at', stamp)
            checks = missing.get('checks', 0) + 1
            missing = dict(first_missing_at=first_missing_at, checks=checks,
                           last_checked_at=stamp, http_status=http_status)
            log.update(status='missing', http_status=http_status)
            if (http_status == 410 or next_probe or
                    (checks >= MISSING_MIN_CHECKS
                     and now - dt.datetime.fromisoformat(first_missing_at) >= MISSING_MIN_AGE)):
                next_probe = (now + PAUSED_FEED_RECHECK).isoformat()
                missing['next_probe_at'] = next_probe
                log.update(status='paused', next_probe_at=next_probe)
            health.update(missing=missing)
            return (), health, log
        if data is None:
            health['last_success'] = stamp
            log.update(status='unchanged', last_success=stamp)
            return (), health, log
        items = list(parse(data))
        if not items:
            raise ValueError('Empty feed; existing articles retained')
    except Exception as error:
        # A feed or robots request failure cannot confirm a missing RSS endpoint.
        # Keep a paused feed on its low-frequency schedule only after HTTP 404/410.
        if cached is None:
            health.pop('missing', None)
        reason = f'HTTP {error.code}' if isinstance(error, urllib.error.HTTPError) else str(error)[:300]
        log.update(status='error', error=reason)
        if cooldowns is not None and isinstance(error, urllib.error.HTTPError):
            retry_after = error.headers.get('Retry-After')
            if error.code == 429 or (error.code == 503 and retry_after):
                received = now + dt.timedelta(seconds=time.monotonic() - requested_at)
                deadline = retry_deadline(retry_after, received).isoformat()
                cooldowns[host] = deadline
                log['retry_at'] = deadline
        return (), health, log
    health = {'url': url, 'etag': headers.get('ETag'), 'modified': headers.get('Last-Modified'),
              'last_success': stamp}
    log.update(status='ok', last_success=stamp)
    return items, health, log


def song_match(song,text):
    key=norm(song)
    if key=='buddies':
        return any(token in text for token in ('「buddies」','『buddies』','"buddies"','楽曲buddies'))
    if re.fullmatch('[a-z]+',key):return bool(re.search(r'(?<![a-z])'+re.escape(key)+r'(?![a-z])',text))
    return key in text

GROUP_ORDER=('乃木坂46','櫻坂46','日向坂46','吉本坂46','青葉坂46')
SHARED_BLOG_HOSTS={'ameblo.jp','blog.livedoor.jp','blog.goo.ne.jp'}

def source_owns_article(home, target):
    if target.hostname != home.hostname:
        return False
    if home.hostname == 'note.com':
        return target.path.startswith(home.path.rstrip('/')+'/n/')
    if home.hostname in SHARED_BLOG_HOSTS:
        return bool(home.path.strip('/')) and target.path.startswith(home.path.rstrip('/')+'/')
    return True

def fiction_guard(title,text):
    """Article-level guard. Creative work elsewhere never disqualifies an author."""
    t=unicodedata.normalize('NFKC',title)
    b=unicodedata.normalize('NFKC',text or '')
    fiction=r'妄ツイ|妄リク|夢小説|創作小説|二次創作|夢日記|恋愛小説|短編小説|連載小説|妄想小説|妄想ストーリー'
    criticism=r'批評|考察|レビュー|感想|文化|について|とは|消費|倫理|規制|是非|問題|やめよう|書き手|界隈'
    # A bracketed genre label remains fiction even if its subtitle says 感想.
    if re.search(r'[【〖\[](?:妄ツイ|夢小説|連載小説)(?:[・/](?:妄ツイ|小説|連載小説|短編小説))*[】〗\]]',t):
        return 'excluded','創作ジャンルの明示（記事単位）'
    if re.match(r'^(?:【全文無料】)?脚本[「『]',t) and not re.search(r'(?:の|を)(?:考察|批評|感想|レビュー)',t):
        return 'excluded','創作脚本の明示（記事単位）'
    if re.search(fiction,t) and not re.search(criticism,t):
        return 'excluded','創作作品の明示（記事単位）'
    if re.search(r'(?:この物語は|この作品は|ここから[^。]{0,40})(?:[^。]{0,40})フィクション|配役も架空|妄想の中で開催|メンバーとは何ら関係のない物語',b):
        return 'excluded','本文に架空の物語・公演である明示'
    # A real MV/drama may contain dialogue, romance and fictional characters.
    # Ambiguous fiction signals go to review, never straight to publication.
    if (re.search(fiction,t+' '+b) or re.search(r'(?:[〇○△×]{2}\s*[「:：]|[〇○△×]\s*[:：])',b)):
        return 'pending','創作の手掛かりあり・批評や引用との区別を確認待ち'
    if re.search(r'第\s*[0-9０-９一二三四五六七八九十]+\s*話|幼馴染|幼なじみ|同棲',t) and not re.search(criticism,t):
        return 'pending','物語形式の可能性・実活動との関係を確認待ち'
    return None

def detect_groups(title,text,rules):
    """Assign group(s) from the article title first; body text is only a fallback."""
    t,b=norm(title),norm(text)
    config=rules.get('group_rules',{})
    named_groups=({g for term,(_,groups) in member_terms(rules).items()
                   if song_match(term,t) for g in groups} if t else set())
    title_matches=[]
    body_matches=[]
    for group in GROUP_ORDER:
        spec=config.get(group,{})
        keys=[norm(k) for k in spec.get('keywords',[])]
        songs=spec.get('songs',[])
        if (any(k in t for k in keys) or group in named_groups
                or any(song_match(s,t) for s in songs)):
            title_matches.append(group)
        if any(k in b for k in keys):
            body_matches.append(group)
    if title_matches:return title_matches
    # Several groups in the excerpt without a title clue cannot be attributed safely.
    return body_matches if len(body_matches)==1 else []

def creator_focus(title,text=''):
    """Title-led criticism of creative staff, not incidental production credits."""
    t=norm(title)
    if not t:return False
    perspective=('なぜ','どう','考察','批評','評価','論','分析','構造','功罪','課題','問題',
                 '責任','役割','必要','離れ','関与','賛否','未来','理由','影響','限界','矛盾',
                 '感覚','言葉','終活','変え','思う','について','仕事','関係','仕組み',
                 'レビュー','何を','予想','やめろ','書け','書く','凄さ','作れ','読む',
                 '表現','作っている','いなかったら','支える','違い','思想','のか','？','?')
    if not any(word in t for word in perspective):return False
    if '秋元康' in t or '秋元さん' in t or '秋元p' in t:return True
    group_names=('乃木坂','櫻坂','欅坂','日向坂','吉本坂','akb48','坂道','48グループ','ひなた坂')
    if not any(g in norm(title+' '+text) for g in group_names):return False
    if any(g in t for g in group_names) and any(
        focus in t for focus in ('表現は誰が作','誰が作っている','制作体制','制作者の役割',
                                 '振付師の','制作陣の','クリエイターの','mv監督の')):
        return True
    maker_terms=('制作','作詞','作曲','歌詞','振付','振り付け','衣装','演出',
                 'プロデュース','運営','映像','mv','楽曲','フォーメーション',
                 '表現','いなかったら','ステージング','振付師','ダンサー','監督',
                 'クリエイター','制作陣','制作スタッフ','制作体制','音楽','ライブ')
    return creator_name_in_title(t) and any(word in t for word in maker_terms)

def classify(title,text,rules):
    t,b=norm(title),norm(text);whole=t+' '+b
    names=member_terms(rules)
    members=list(dict.fromkeys(name for term,(name,_) in names.items()
                              if song_match(term,whole)))
    songs=[s for s in rules['songs'] if song_match(s,whole)]
    for spec in rules.get('group_rules',{}).values():
        for s in spec.get('songs',[]):
            if song_match(s,whole) and s not in songs:songs.append(s)
    groups=detect_groups(title,text,rules)
    title_groups=detect_groups(title,'',rules)
    body_groups=detect_groups('',text,rules)
    member_title=any(song_match(term,t) for term in names)
    song_title=any(song_match(s,t) for s in songs)
    analysis=any(norm(k) in whole for k in ['考察','感想','批評','レビュー','ライブ','歌詞','MV','ダンス','パフォーマンス'])
    if any(k in t for k in ['自己紹介','このnoteについて','お知らせ','販売開始','商品紹介','アフィリエイト']):
        status,reason='pending','告知・自己紹介・宣伝の可能性'
    elif title_groups:
        # A song title alone is less convincing than a group/member/TV show.
        explicit=any(norm(k) in t for spec in rules.get('group_rules',{}).values()
                     for k in spec.get('keywords',[])) or member_title
        if explicit or analysis or body_groups:
            status,reason='published','タイトルに坂道グループ・メンバー・楽曲などの手掛かり'
        else:
            status,reason='pending','楽曲名のみで主題が不明'
    elif groups and analysis:
        status,reason='published','RSS本文に坂道グループ名と考察・感想の文脈'
    elif groups or members or song_title:
        status,reason='pending','関連の手掛かりはあるが主題が不明'
    elif not text:
        status,reason='pending','RSS本文がなく判定材料不足'
    else:
        status,reason='excluded','取得できたRSSの範囲で関連性なし（全文は未確認）'
    cats=[cat for cat,keys in rules['categories'].items() if any(norm(k) in whole for k in keys)]
    if member_title and 'メンバー考察・人物論' not in cats:cats.insert(0,'メンバー考察・人物論')
    if song_title and '楽曲・歌詞考察' not in cats:cats.append('楽曲・歌詞考察')
    if creator_focus(title,text):
        if '制作者・クリエイター論' not in cats:cats.append('制作者・クリエイター論')
        if status!='published' and not any(k in t for k in
             ('自己紹介','このnoteについて','お知らせ','販売開始','商品紹介','アフィリエイト')):
            status,reason='published','タイトルで確認できる秋元康・制作者への考察'
    guard=fiction_guard(title,text)
    if guard:status,reason=guard
    return status,reason,cats or ['その他の感想・批評'],members,songs

def feed_record(url, item, source, previous, editorial, classification, eligibility, now):
    from eligibility import apply, instant
    from person_index import feed_subjects
    _, _, categories, members, songs = classification
    title, body = item['title'], item['text']
    stamp = now.isoformat()
    same_title = previous.get('title') == title
    prior_metadata = previous if same_title else {}
    prior_date = instant(previous.get('published_at'))
    publication_date = (previous['published_at'] if prior_date and prior_date <= now + dt.timedelta(minutes=10)
                        else item['published_at'])
    row = {
        'id': previous.get('id', hashlib.sha256(url.encode()).hexdigest()[:20]),
        'url': url, 'title': title, 'author_id': source['id'],
        'published_at': publication_date,
        'first_seen_at': previous.get('first_seen_at', stamp), 'last_seen_at': stamp,
        'status': prior_metadata.get('status', 'retry'), 'reason': prior_metadata.get('reason', ''),
        'categories': categories, 'members': members, 'songs': songs,
        'groups': prior_metadata.get('groups', []),
    }
    for name in ('decision_code', 'retry_until'):
        if name in prior_metadata:
            row[name] = prior_metadata[name]
    for name in ('archive_origin', 'archived_at'):
        if name in previous:
            row[name] = previous[name]
    if same_title and previous.get('archive_review'):
        row['archive_review'] = True
    warning = fiction_guard(title, body)
    if not warning and same_title:
        warning = previous.get('content_warning')
    if warning:
        row['content_warning'] = list(warning)
    apply(row, eligibility, editorial, previous, now, body=body,
          tags=item.get('tags', ()), warning=warning)
    if previous.get('status')=='published' and row['status'] in ('retry','unresolved'):
        # A changed feed title with incomplete evidence does not erase a known release.
        return previous | {'last_seen_at': stamp}
    subjects = feed_subjects(title, body, item.get('tags', ()), eligibility.names, eligibility.name_pattern)
    if subjects or not same_title or 'person_subjects' not in previous:
        row['person_subjects'] = subjects
    else:
        row['person_subjects'] = previous['person_subjects']
    from search_index import feed_evidence
    evidence = feed_evidence(row, item, prior_metadata, ROOT)
    if evidence:
        row['search_evidence'] = evidence
    return row


def eligibility_report(prior, current, collected, statuses, eligibility, now):
    from eligibility import instant
    previous = {row['url']: row['status'] for row in prior}
    decisions = Counter()
    transitions = Counter()
    authors = defaultdict(Counter)
    ungrouped_members = Counter()
    latencies = []
    new_auto_published = new_auto_excluded = 0
    for row in current:
        status = row['status']
        old = previous.get(row['url'])
        transitions[f'{old or "new"} -> {status}'] += 1
        count = authors[row['author_id']]
        if row['url'] in collected:
            count['collected'] += 1
            if old is None and row.get('decision_code') not in (None, 'editorial'):
                new_auto_published += status == 'published'
                new_auto_excluded += status == 'excluded'
            if status == 'retry':
                count['collected_retry'] += 1
        if status in ('retry', 'unresolved', 'pending'):
            count[status] += 1
        if row.get('decision_code'):
            decisions[f"{status}: {row['decision_code']}"] += 1
        if status != 'published' and row.get('members') and not row.get('groups'):
            ungrouped_members[f"{status}: {row.get('decision_code') or 'manual'}"] += 1
        if status == 'published' and old != 'published':
            seen = instant(row.get('first_seen_at'))
            if seen:
                latencies.append(round(max(0, (now-seen).total_seconds()) / 60, 1))
    latencies.sort()
    return {
        'updated_at': now.isoformat(),
        'collected_unique': len(collected),
        'new_auto_published': new_auto_published,
        'new_auto_excluded': new_auto_excluded,
        'rechecked_and_published': sum(transitions[f'{old} -> published']
                                       for old in ('pending', 'retry', 'unresolved', 'excluded')),
        'retry_count': sum(size['retry'] for size in authors.values()),
        'unresolved_count': sum(size['unresolved'] for size in authors.values()),
        'manual_exceptions': sum(size['pending'] for size in authors.values()),
        'member_without_group_count': sum(ungrouped_members.values()),
        'member_without_group_by_decision': dict(sorted(ungrouped_members.items())),
        'overdue_in_retry': sum(1 for row in current if row['status']=='retry'
                                and instant(row['retry_until']) <= now),
        'fetch_failures': sum(feed['status']=='error' for feed in statuses),
        'missing_feeds': sum(feed['status']=='missing' for feed in statuses),
        'paused_feeds': sum(feed['status']=='paused' for feed in statuses),
        'minutes_from_first_seen_to_eligibility': {
            'count': len(latencies),
            'p50': latencies[(len(latencies)-1)//2] if latencies else None,
            'max': latencies[-1] if latencies else None,
        },
        'transitions': dict(sorted(transitions.items())),
        'decision_reasons': dict(sorted(decisions.items())),
        'authors': {
            author: dict(count) | {
                'tier': eligibility.profiles.get(author, ('C', []))[0],
                'retry_rate_percent': round(100*count['collected_retry']/count['collected'], 2)
                                      if count['collected'] else None,
            }
            for author, count in sorted(authors.items())
        },
    }


def archive_due(root, now):
    last_checked = read(root/'state/archive_coverage.json', {}).get('checked_at')
    return not last_checked or now - dt.datetime.fromisoformat(last_checked) >= ARCHIVE_INTERVAL


def probe_recent_feeds(feeds, state, cooldowns, deadline):
    """Overlap independent publishers while keeping each publisher serial."""
    publishers = defaultdict(list)
    for index, (_, feed_id, url, _, _) in enumerate(feeds):
        host = urllib.parse.urlsplit(url).hostname or ''
        publisher = 'hatena' if host.endswith(('.hatenablog.com', '.hatenablog.jp', '.hateblo.jp')) else host
        publishers[publisher].append(index)

    def probe_publisher(indices):
        robots = {}
        hosts = {urllib.parse.urlsplit(feeds[index][2]).hostname for index in indices}
        backoff = {host: cooldowns[host] for host in hosts if host in cooldowns}
        results = {}
        # Pick up longer-deferred feeds first on the next run. Apply feed records
        # in the original order afterwards to keep classification deterministic.
        indices.sort(key=lambda index: state.get(feeds[index][1], {}).get('budget_deferred_since', '9999'))
        for index in indices:
            _, feed_id, url, _, _ = feeds[index]
            old = state.get(feed_id, {})
            now = dt.datetime.now(UTC)
            if time.monotonic() >= deadline:
                since = old.get('budget_deferred_since', now.isoformat())
                results[index] = (), old | {'budget_deferred_since': since}, {
                    'status': 'deferred_budget', 'last_success': old.get('last_success'),
                }
                continue
            items, health, log = timed_probe(url, old, robots, now, cooldowns=backoff)
            health.pop('budget_deferred_since', None)
            results[index] = items, health, log
        return hosts, backoff, results

    results, updates = {}, []
    with ThreadPoolExecutor(max_workers=4) as pool:
        batches = sorted(publishers.values(), key=len, reverse=True)
        for hosts, backoff, batch in pool.map(probe_publisher, batches):
            # The workers read the same initial cooldown snapshot. Apply their
            # results after all requests below have used that snapshot.
            results.update(batch)
            updates.append((hosts, backoff))
    for hosts, backoff in updates:
        for host in hosts:
            cooldowns.pop(host, None)
        cooldowns.update(backoff)
    return results


def run(cache_dir=None, source_ids=None, *, fresh_only=False):
    from eligibility import Eligibility, apply, retained_hold
    from recheck_history import REVISION as HISTORY_REVISION, recheck

    started = time.monotonic()
    now=dt.datetime.now(UTC);stamp=now.isoformat();rules=read(ROOT/'config/rules.json',{})
    sources=read(ROOT/'config/sources.json',[]);overrides=read(ROOT/'config/overrides.json',{})
    allowed={s['id'] for s in sources if s.get('enabled') and s['id'] not in overrides.get('blocked_authors',[])}
    blocked={canonical(u) for u in overrides.get('blocked_urls',[])}
    selected=set(source_ids) if source_ids else allowed
    if not selected <= allowed:raise ValueError('Selected source is unknown, disabled or blocked')
    prior=read(ROOT/'state/articles.json',[])
    records={canonical(a['url']):dict(a) for a in prior if a['author_id'] in allowed and canonical(a['url']) not in blocked}
    previous_urls = set(records)
    manual_items=read(ROOT/'config/manual_articles.json',[])
    if not fresh_only and cache_dir is None and not source_ids:
        from publisher_feeds import collect_publisher_candidates
        collect_publisher_candidates(ROOT, (canonical(item['url']) for item in manual_items))
    editorials={}
    for item in manual_items:
        if item.get('verified_nonfiction') and item['author_id'] in allowed:
            editorial={key:item[key] for key in ('groups','categories','members') if key in item}
            editorials[canonical(item['url'])]=dict(editorial,status='published',
                verified_nonfiction=True,reviewed_title=item['title'])
    moderation=overrides.get('articles',{})
    verified_manual_urls=editorials.keys()-moderation.keys()
    editorials.update(moderation)
    eligibility=Eligibility(rules,list(records.values()),editorials)
    collected=set()
    # Earlier releases curated Sakura/Keyaki only. Title clues override that
    # legacy default, while group-ambiguous old articles keep their grouping.
    for article in records.values():
        article['categories']=normalize_categories(article.get('categories',[]))
        title_groups=detect_groups(article['title'],'',rules)
        # Reclassify old Aobazaka essays without overriding moderation or manual grouping.
        group_override=overrides.get('articles',{}).get(article['url'],{})
        if ('青葉坂46' in title_groups and
                '青葉坂46' not in article.get('groups',[]) and
                'groups' not in group_override):
            article['groups']=title_groups
        elif article['status']=='published' and not article.get('groups'):
            article['groups']=(title_groups
                               or ([] if creator_focus(article['title'])
                                   and '制作者・クリエイター論' in article.get('categories',[])
                                   else ['櫻坂46']))

    state = read(ROOT/'state/feeds.json', {})
    statuses = []
    robots = {}
    cooldown_file = ROOT/'state/rss_cooldowns.json'
    cooldowns = {
        host: deadline for host, deadline in read(cooldown_file, {}).items()
        if now < dt.datetime.fromisoformat(deadline)
    }
    def collect_feed(source, feed_id, url, magazine, cached, fetched=None):
        sid = source['id']
        old = state.get(feed_id, {})
        items, health, log = fetched if fetched is not None else timed_probe(
            url, old, robots, dt.datetime.now(UTC), cached=cached,
            force=bool(source_ids), cooldowns=cooldowns)
        if magazine is not None:
            log['feed_name'] = magazine.get('name', 'magazine RSS')
        if log['status'] == 'ok':
            updates = {}
            home = urllib.parse.urlsplit(source['url'])
            try:
                for item in items:
                    try:
                        u = canonical(item['url'])
                    except ValueError:
                        continue
                    target = urllib.parse.urlsplit(u)
                    # Only index original articles by the source, including in magazines.
                    if u in blocked or not item['title'] or not source_owns_article(home,target):
                        continue
                    if magazine is not None and not target.path.startswith(home.path.rstrip('/')+'/n/'):
                        continue
                    if (magazine and magazine.get('require_creator_focus')
                            and not creator_focus(item['title'], item['text'])):
                        continue
                    classification = classify(item['title'], item['text'], rules)
                    previous = updates.get(u, records.get(u, {}))
                    row = feed_record(u, item, source, previous, editorials.get(u, {}),
                                      classification, eligibility, now)
                    if magazine and magazine.get('require_relevance') and row['status'] != 'published':
                        continue
                    updates[u] = row
            except Exception as error:
                # Retry the same feed next time if processing failed after retrieval.
                health = old
                log.update(status='error', error=str(error)[:300], last_success=old.get('last_success'))
            else:
                records.update(updates)
                collected.update(updates)
                log['items'] = len(updates)
        state[feed_id] = health
        statuses.append({'id': sid, **log})
        print(feed_id, log['status'], log.get('items', ''), log.get('error', ''),
              log.get('http_status', ''), log.get('retry_at', ''),
              f"{log.get('duration_seconds', 0):.2f}s", flush=True)

    feeds = []
    for source in sources:
        sid = source['id']
        if sid in selected and source.get('feed'):
            cached = pathlib.Path(cache_dir)/(sid+'.xml') if cache_dir else None
            feeds.append((source, sid, source['feed'], None, cached))

    # Topic-specific note magazine feeds can recover essays missing from the
    # author's general recent-25 RSS window. Preserve the original author ID.
    source_by_id = {source['id']: source for source in sources}
    for magazine in read(ROOT/'config/magazine_feeds.json', []):
        sid = magazine['author_id']
        if sid not in selected:
            continue
        source = source_by_id[sid]
        feed = canonical(magazine['feed'])
        prefix = source['url'].rstrip('/')+'/m/'
        if not feed.startswith(prefix) or not feed.endswith('/rss'):
            raise ValueError('Magazine feed must be an RSS URL below its author profile')
        feed_id = 'magazine:'+sid+':'+feed.split('/m/', 1)[1].split('/', 1)[0]
        feeds.append((source, feed_id, feed, magazine, None))
    fetched = (probe_recent_feeds(feeds, state, cooldowns, started + 13 * 60)
               if fresh_only and cache_dir is None and not source_ids else {})
    for index, feed in enumerate(feeds):
        collect_feed(*feed, fetched=fetched.get(index))
    new_rss_articles = len(collected - previous_urls)
    # Backfill curator-verified article metadata outside the limited RSS window.
    # RSS entries take precedence. Manual records persist without pretending
    # that their day-precision publication date is an exact timestamp.
    manually_added=0
    for item in manual_items:
        sid=item['author_id']
        if sid not in allowed:continue
        src=source_by_id[sid]
        u=canonical(item['url'])
        home=urllib.parse.urlsplit(src['url']);target=urllib.parse.urlsplit(u)
        publisher_match = (item.get('verified_nonfiction') and target.scheme == 'https'
                           and target.hostname in src.get('publisher_hosts', ()))
        if not publisher_match and not source_owns_article(home,target):
            raise ValueError('Manual article URL is outside its author site')
        if u in blocked or u in records:continue
        raw_pub=item['published_at']
        parsed_pub=date(raw_pub) if 'T' in raw_pub else None
        if 'T' in raw_pub and not parsed_pub:raise ValueError('Invalid manual article timestamp')
        pub=dt.datetime.fromisoformat(parsed_pub).date() if parsed_pub else dt.date.fromisoformat(raw_pub)
        if pub>now.date():raise ValueError('Manual article date is in the future')
        cats=normalize_categories(item.get('categories',[]))
        if not cats or any(c not in rules['categories'] for c in cats):
            raise ValueError('Unknown manual article category')
        title=item['title'].strip()
        if not title:raise ValueError('Empty manual article title')
        _,_,_,members,songs=classify(title,'',rules)
        manual_override=overrides.get('articles',{}).get(u,{})
        status,reason='published','管理者が元記事のタイトル・URL・公開日を照合して追加'
        records[u]=dict(id=hashlib.sha256(u.encode()).hexdigest()[:20],
                        url=u,title=title,author_id=sid,
                        published_at=parsed_pub or pub.isoformat(),first_seen_at=stamp,
                        last_seen_at=stamp,status=status,reason=reason,
                        categories=cats,members=members,songs=songs,
                        groups=(item['groups'] if 'groups' in item else (detect_groups(title,'',rules) or ['櫻坂46'])))
        for key in ('publisher', 'source_kind', 'access', 'editorial_kind', 'byline'):
            if item.get(key):
                records[u][key] = item[key]
        if manual_override.get('status') == 'excluded' or retained_hold(manual_override):
            apply(records[u],eligibility,manual_override,{},now)
        manually_added+=1
    if manually_added:print('Manually backfilled:',manually_added,flush=True)
    history = read(ROOT/'state/eligibility.json', {}).get('history_recheck', {})
    if history.get('revision') != HISTORY_REVISION and not source_ids:
        history, _ = recheck(ROOT, prior, records, sources, rules, overrides, collected, now)
        print('History recheck:', json.dumps({k: history[k] for k in ('reviewed', 'candidates', 'restored_count')},
                                             ensure_ascii=False), flush=True)
    # Re-evaluate stored pending items even when they have dropped out of RSS.
    for u,a in records.items():
        o=editorials.get(u,{})
        if u not in collected and (
            a['status'] in ('pending','retry') or o.get('status') in ('published','excluded')
            or retained_hold(o)
        ):
            previous=dict(a)
            apply(a,eligibility,o,previous,now,warning=a.get('content_warning') or fiction_guard(a['title'],''))
        editor_title_matches=reviewed_title_matches(o.get('reviewed_title',a['title']),a['title'])
        if editor_title_matches:
            if 'groups' in o:a['groups']=o['groups']
            if 'categories' in o:a['categories']=normalize_categories(o['categories'])
            if 'members' in o:
                a['members']=confirmed_members(o['members'],rules)
                if u in verified_manual_urls:
                    a['person_subjects']=a['members']
        if (a.get('decision_code')=='creator' or creator_focus(a['title'])) and CREATOR_CATEGORY not in a['categories']:
            a['categories'].append(CREATOR_CATEGORY)
        if (CREATOR_CATEGORY in a['categories'] and not detect_groups(a['title'],'',rules)
                and not (editor_title_matches and 'groups' in o)):
            a['groups']=[]
    if not fresh_only and cache_dir is None and not source_ids and (ROOT/'config/archive_sources.json').exists():
        if not cooldowns and archive_due(ROOT, now):
            from backfill import FetchBudget, run as backfill
            source_count = len(sources)
            started = time.monotonic()
            budget = FetchBudget(28, 75)
            backfill(ROOT, records, sources, rules, overrides, now, collected, budget)
            print(f'Archive backfill: {28 - budget.requests} fetch calls, '
                  f'{time.monotonic() - started:.1f}s', flush=True)
            if len(sources) != source_count:
                write(ROOT/'config/sources.json', sources)
        else:
            print('Archive backfill skipped: publisher cooldown or less than 6 hours since last batch',
                  flush=True)
    if cache_dir is None and (cooldowns or cooldown_file.exists()):
        write(cooldown_file, cooldowns)
    articles=sorted(records.values(),key=lambda a:(a.get('published_at') or '',a['url']),reverse=True)
    write(ROOT/'state/articles.json',articles);write(ROOT/'state/feeds.json',state)
    write(ROOT/'state/review.json',[a for a in articles if a['status']!='published'])
    attempted_statuses=list(statuses)
    if source_ids:
        previous_logs=read(ROOT/'state/status.json',{}).get('feeds',[])
        statuses=[f for f in previous_logs if f['id'] not in selected and f['id'] in allowed]+statuses
    report={'attempted_at':stamp,'successful_feeds':sum(f['status'] in ('ok','unchanged') for f in statuses),'total_feeds':len(statuses),'feeds':statuses,'counts':{s:sum(a['status']==s for a in articles) for s in ('published','pending','excluded','retry','unresolved')}}
    if not source_ids:
        previous = read(ROOT/'state/status.json', {})
        report['last_successful_at'] = previous.get('last_successful_at')
        coverage_ok = acceptable_coverage(report['successful_feeds'], report['total_feeds'])
        if cache_dir is None and (coverage_ok if fresh_only else report['successful_feeds']):
            report['last_successful_at'] = dt.datetime.now(UTC).isoformat()
        report['duration_seconds'] = round(time.monotonic() - started, 2)
        report['feed_counts'] = dict(Counter(feed['status'] for feed in statuses))
        report['new_rss_articles'] = new_rss_articles
        previous_public = {canonical(a['url']) for a in prior if a['status'] == 'published'}
        report['new_public_articles'] = sum(a['status'] == 'published' and a['url'] not in previous_public
                                            for a in articles)
    if source_ids:report.update(scope='selected',refreshed_source_ids=sorted(selected))
    write(ROOT/'state/status.json',report)
    diagnostics=eligibility_report(prior,articles,collected,attempted_statuses,eligibility,now)
    if history:diagnostics['history_recheck'] = history
    write(ROOT/'state/eligibility.json',diagnostics)
    print('Eligibility:',json.dumps({k:diagnostics[k] for k in (
        'collected_unique','new_auto_published','new_auto_excluded','rechecked_and_published',
        'retry_count','unresolved_count','manual_exceptions','member_without_group_count','overdue_in_retry',
        'fetch_failures','missing_feeds','paused_feeds'
    )},ensure_ascii=False),flush=True)
    if source_ids and not attempted_statuses:
        return 0
    return 0 if attempted_statuses and all(
        feed['status'] in ('ok', 'unchanged', 'paused') for feed in attempted_statuses
    ) else 2

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--cache-dir',help='Development only: pre-fetched RSS files')
    p.add_argument('--source-id',action='append',help='Refresh selected sources; retain other records and last feed checks')
    p.add_argument('--fresh-only',action='store_true',help='Run RSS collection without network backfills')
    a=p.parse_args()
    sys.exit(run(a.cache_dir,a.source_id,fresh_only=a.fresh_only))
