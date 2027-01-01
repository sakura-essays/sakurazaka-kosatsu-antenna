"""Crawl registered writers incrementally, then hand metadata to the Pages workflow."""
import argparse
from collections import Counter, defaultdict, deque
import datetime as dt
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit

from archive_pages import Fc2Archive, PublicPages, publisher
from archive_routes import article_key, listing, name_key, owns, recognizable, seeds, same_site
from article_page import Page
from backfill import FAILURES, error_label, load_checkpoint
from collect import ROOT, UTC, classify, feed_record, fiction_guard, norm, read, retry_deadline, write, reviewed_title_matches
from eligibility import Eligibility, NOTICE, retained_hold, instant

HISTORY_AGE = dt.timedelta(days=7)
REVISIT = dt.timedelta(days=60)
PENDING_LIMIT = 35
WORK = {'queued', 'retry'}
EVIDENCE = re.compile(r'なぜ|理由|ためだ|ということ|といえる|と考え|と感じ|ように聞こ|ように見え|ように思|'
                      r'対照|対比|という点|に見える|意味|役割|むしろ|比べ|たとえば|例えば|違い|'
                      r'しかし|一方|にもかかわらず|ではなく|によって|証拠|印象')
OBSERVATION = re.compile(r'歌詞|視線|表情|沈黙|間の取り方|声|歌い|カメラ|照明|フォーメーション|'
                         r'振り付け|振付|ステップ|サビ|台詞|音色|イントロ|テンポ|歌唱|編集|フレーム|'
                         r'選抜|運営|卒業|世代|割合|投票|順位|ファン|演技|ダンス|インタビュー')
UTILITY = re.compile(r'公式発表|発売日|配信チケット|残席|公演概要|会場アクセス|対象店舗|申込期間|'
                     r'購入はこちら|参加方法|出演者一覧|キャンペーン|報道によると')
OTHER_IDOLS = re.compile(r'(?:akb|ske|nmb|hkt|ngt|stu)48|モーニング娘|ハロプロ|旧ジャニーズ')
REACTION = re.compile(r'可愛すぎ|かわいすぎ|最高でした|おめでとう|尊い|かっこいい|楽しみです')


def revision(root):
    files = [root / 'config/rules.json', *(root / 'scripts' / name for name in
             ('author_archive.py', 'eligibility.py', 'collect.py', 'article_page.py', 'archive_routes.py'))]
    return hashlib.sha256(b'\0'.join(path.read_bytes() for path in files)).hexdigest()[:16]


def checkpoint(path, state):
    payload = json.dumps(state, ensure_ascii=False, separators=(',', ':')).encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(gzip.compress(payload, mtime=0))
            stream.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def load(path):
    if path.is_dir():
        meta = path / 'state.json'
        if not meta.exists():
            return load(path / 'archive.json.gz')
        state = read(meta, {})
        state['articles'] = {}
        for shard in sorted((path / 'articles').glob('*.jsonl')):
            with shard.open(encoding='utf-8') as stream:
                state['articles'].update(json.loads(line) for line in stream)
        return state
    if not path.exists():
        return {}
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        return json.load(stream)


def export_checkpoint(path, destination):
    """Store stable per-URL records so Git can delta-compress the growing catalog."""
    state = load(path)
    articles = state.pop('articles', {})
    destination.mkdir(parents=True, exist_ok=False)
    write(destination / 'state.json', state)
    shards = defaultdict(list)
    for key, row in sorted(articles.items()):
        shard = hashlib.sha256(key.encode()).hexdigest()[:2]
        shards[shard].append(json.dumps((key, row), ensure_ascii=False, separators=(',', ':')))
    (destination / 'articles').mkdir()
    for shard, lines in shards.items():
        (destination / 'articles' / (shard + '.jsonl')).write_text('\n'.join(lines) + '\n', encoding='utf-8')


def database(root):
    rows = read(root / 'state/articles.json', [])
    overrides = read(root / 'config/overrides.json', {})
    blocked = set(overrides.get('blocked_authors', []))
    sources = {s['id']: s for s in read(root / 'config/sources.json', [])
               if s.get('enabled') and s['id'] not in blocked}
    editorials = {article_key(u): o for u, o in overrides.get('articles', {}).items()}
    blocked_urls = {article_key(u) for u in overrides.get('blocked_urls', [])}
    for item in read(root / 'config/manual_articles.json', []):
        key = article_key(item['url'])
        if item['author_id'] in sources:
            editorials.setdefault(key, {'status': 'published', 'manual_catalog': True})
    return rows, sources, editorials, blocked_urls


def retry_at(now, attempts, header=None):
    fallback = now + dt.timedelta(hours=min(24 * 30, 6 * 2 ** min(attempts - 1, 7)))
    return max(fallback, retry_deadline(header, now) if header else now).isoformat()


def reason(error):
    return error_label(error).replace('\n', ' ')[:160]


def hard_exclusion(title):
    warning = fiction_guard(title, '')
    return bool(NOTICE.search(norm(title)) or warning and warning[0] == 'excluded')


def body_strength(body):
    sentences = set(norm(s) for s in re.split(r'[。！？!?\n]+', body) if s.strip())
    arguments = sum(bool(EVIDENCE.search(s)) for s in sentences)
    details = sum(bool(OBSERVATION.search(s)) for s in sentences)
    connected = any(EVIDENCE.search(s) and OBSERVATION.search(s) for s in sentences)
    utility = sum(bool(UTILITY.search(s)) for s in sentences)
    reactions = sum(bool(REACTION.search(s)) for s in sentences)
    return arguments >= 2 or connected or arguments and details, utility, reactions


def verify(url, task, source, previous, editorial, rules, eligibility, now, raw):
    page = Page(url, raw, exclude_quotations=True)
    meta = page.metadata
    original = meta.get('canonical') or meta.get('og:url')
    if original and article_key(original) != url:
        target = article_key(original)
        if recognizable(target, source, indexed=True):
            return 'duplicate', 'canonical alias', {'url': target}
        raise ValueError('元記事の正規URLが登録元の範囲外')

    body, published, tags = page.article()
    if not page.available:
        raise ValueError('一般公開範囲で全文を確認できない')
    title = (meta.get('og:title') or meta.get('headline') or task.get('title') or '').strip()
    byline = meta.get('author') or meta.get('article:author')
    for node in page.structured:
        if isinstance(node, dict):
            graph = node.get('@graph')
            objects = [node, *(graph if isinstance(graph, list) else [])]
        else:
            objects = node if isinstance(node, list) else []
        for fields in objects:
            if not isinstance(fields, dict) or not any(k in str(fields.get('@type')) for k in ('Article', 'BlogPosting')):
                continue
            headline = fields.get('headline')
            if isinstance(headline, str) and headline.strip():
                title = headline.strip()
            authors = fields.get('author', [])
            authors = authors if isinstance(authors, list) else [authors]
            names = [a.get('name') if isinstance(a, dict) else a for a in authors]
            expected = {name_key(s) for s in [source['name'], *source.get('archive_bylines', [])]}
            byline = next((n for n in names if isinstance(n, str) and name_key(n) in expected), byline)
    if source.get('publisher_hosts'):
        if not byline:
            raise ValueError('商業媒体の署名を確認できない')
        if name_key(byline) not in {name_key(s) for s in [source['name'], *source.get('archive_bylines', [])]}:
            return 'excluded', '登録済み書き手と署名が異なる', None
    published = published or task.get('published_at')
    if not (title and published) and source['platform'] == 'FC2ブログ':
        archive_metadata = Fc2Archive()
        archive_metadata.feed(raw.decode('utf-8', errors='replace'))
        for item in archive_metadata.items:
            if article_key(item['url']) == url:
                title = title or item['title']
                published = published or item['published_at']
                break
    day = instant(published)
    if not (title and body and day) or day > now + dt.timedelta(minutes=10):
        raise ValueError('元記事のタイトル・公開日・公開本文を確認できない')
    if now - day < HISTORY_AGE:
        return 'recent', (day + HISTORY_AGE).isoformat(), None
    tags = tuple(dict.fromkeys([*tags, *task.get('tags', [])]))
    row = feed_record(url, {'title': title, 'text': body, 'published_at': published, 'tags': tags,
                           'search_source': 'page_body'},
                      source, previous, editorial, classify(title, body, rules), eligibility, now)
    row.update(archive_origin='author_archive')
    if source.get('publisher_hosts'):
        row.update(byline=byline, publisher=source.get('publisher') or urlsplit(url).hostname)
    substantial, utility, reactions = body_strength(body)
    code = row.get('decision_code')
    relevant = (row['status'] == 'published' or eligibility.title_groups(norm(title))
                or eligibility.feed_topics(body))
    title_focus = eligibility.title_groups(norm(title))
    outside_focus = bool(OTHER_IDOLS.search(norm(title))) and not title_focus
    approved = editorial.get('status') == 'published' and code == 'editorial'
    if row['status'] == 'excluded' or (utility >= 2 or reactions >= 2) and not substantial and not approved:
        return 'excluded', row['reason'] if row['status'] == 'excluded' else '告知・反応中心で論証を確認できない', None
    if approved or (not outside_focus and row['status'] == 'published' and substantial
                    and code != 'author_context' and source.get('article_policy') != 'review_required'):
        return 'published', row['reason'], row
    if relevant:
        if not row['groups']:
            row['groups'] = eligibility.title_groups(norm(title)) or eligibility.feed_topics(body)
        row.update(status='pending', archive_review=True, reason='過去記事の主題・考察性または掲載方針を確認待ち')
        row.pop('retry_until', None)
        return 'pending', row['reason'], row
    return 'unresolved', row['reason'], None


class Crawl:
    def __init__(self, root, path, now, get, args):
        self.root, self.path, self.now, self.get, self.args = root, path, now, get, args
        self.stamp = now.isoformat()
        self.state = load(path)
        self.scans = self.state.setdefault('sources', {})
        self.articles = self.state.setdefault('articles', {})
        self.cooldowns = self.state.setdefault('cooldowns', {})
        rows, self.sources, self.editorials, self.blocked = database(root)
        self.current = {article_key(row['url']): row for row in rows}
        self.rules = read(root / 'config/rules.json', {})
        self.eligibility = Eligibility(self.rules, rows, self.editorials)
        self.version = revision(root)
        self.legacy = load_checkpoint(root)
        self.archive_config = read(root / 'config/archive_sources.json', {})
        self.seed_articles = defaultdict(list)
        for url in self.archive_config.get('article_urls', []):
            self.seed_articles[url.rpartition('/n/')[0]].append(url)
        self.seed_magazines = defaultdict(list)
        for url in self.archive_config.get('magazine_urls', []):
            self.seed_magazines[url.rpartition('/m/')[0]].append(url)
        self.published = {u for u, a in self.current.items() if a['status'] == 'published'}
        self.report = Counter()
        self.routes_visited = set()
        self.end = time.monotonic() + args.seconds
        self.cooldowns = {k: v for k, v in self.cooldowns.items() if v > self.stamp}
        self.state['cooldowns'] = self.cooldowns
        for host, until in read(root / 'state/rss_cooldowns.json', {}).items():
            if isinstance(until, str) and until > self.stamp:
                service = publisher(host)
                self.cooldowns[service] = max(self.cooldowns.get(service, ''), until)

    def blocked_url(self, url):
        editorial = self.editorials.get(url, {})
        return (url in self.blocked or editorial.get('manual_catalog') or editorial.get('status') == 'excluded'
                or retained_hold(editorial))

    def remember(self, item, sid, *, trusted=False):
        try:
            url = article_key(item['url'])
            if (url in self.published or self.blocked_url(url) or url in self.articles
                    or not (owns(url, self.sources[sid]) if trusted else recognizable(url, self.sources[sid], indexed=True))):
                return
        except ValueError:
            return
        task = {'author': sid, 'found': self.stamp, 'stage': 'queued'}
        task.update({k: item[k] for k in ('title', 'published_at', 'tags') if item.get(k)})
        if isinstance(task.get('tags'), list):
            task['tags'] = [tag for tag in task['tags'] if isinstance(tag, str)][:25]
        self.report['discovered'] += 1
        published = instant(task.get('published_at'))
        if hard_exclusion(task.get('title', '')) and self.editorials.get(url, {}).get('status') != 'published':
            task.update(stage='excluded', version=self.version, checked=self.stamp, reason='見出しで告知・広告・創作を確認')
            self.report['excluded'] += 1
        elif published and self.now - published < HISTORY_AGE:
            task['next'] = (published + HISTORY_AGE).isoformat()
        self.articles[url] = task

    def failure(self, row, url, error):
        row['failures'] = row.get('failures', 0) + 1
        header = (error.headers or {}).get('Retry-After') if isinstance(error, HTTPError) else None
        row.update(error=reason(error), next=retry_at(self.now, row['failures'], header))
        if isinstance(error, HTTPError) and (error.code in (429, 503) or header):
            service = publisher(urlsplit(url).hostname)
            self.cooldowns[service] = max(self.cooldowns.get(service, ''), row['next'])
        self.report['failures'] += 1

    def available(self, url):
        return (time.monotonic() + 10 < self.end
                and self.cooldowns.get(publisher(urlsplit(url).hostname), '') <= self.stamp)

    def scan(self, sid):
        source = self.sources[sid]
        scan = self.scans.setdefault(sid, {})
        home = source['url'].rstrip('/')
        if (scan.get('home') != source['url'] or not scan.get('pages')
                or scan.get('status') in ('complete', 'limited') and scan['next'] <= self.stamp):
            routes = seeds(source) + [u for u in self.seed_magazines[home] if same_site(u, source)]
            scan.update(home=source['url'], pages={url: {} for url in routes}, status='in_progress')
        pages = scan['pages']
        due = [url for url, item in pages.items() if not item.get('done') and item.get('next', '') <= self.stamp
               and self.available(url)]
        if not due:
            return
        # Start each writer with one route per run. Subsequent turns resume the frontier.
        url = due[0]
        item = pages[url]
        scan['last'] = self.stamp
        self.routes_visited.add(sid)
        self.report['listing_requests'] += 1
        try:
            found, more, limited = listing(source, url, self.get(url))
        except FAILURES as exc:
            self.failure(item, url, exc)
            if isinstance(exc, HTTPError) and exc.code in (404, 410):
                item['done'] = True
        else:
            item.update(done=True, limited=limited, failures=0)
            item.pop('error', None)
            item.pop('next', None)
            scan['last_success'] = self.stamp
            for row in found:
                self.remember(row, sid, trusted=True)
            for link in more:
                pages.setdefault(link, {})

        if not scan.get('seeded'):
            for row in self.legacy.get('findings', {}).get(sid, {}).values():
                self.remember(row, sid)
            for link in self.seed_articles[home]:
                self.remember({'url': link}, sid)
            scan['seeded'] = True
        remaining = [r for r in pages.values() if not r.get('done')]
        if remaining:
            scan.update(status='in_progress', next=min(p.get('next', '') for p in remaining))
        else:
            incomplete = (not any('limited' in p for p in pages.values()) or
                          any(p.get('limited') for p in pages.values()))
            scan.update(status='limited' if incomplete else 'complete', next=(self.now + REVISIT).isoformat())
            if incomplete:
                scan['reason'] = '公開一覧の終端を確認できない。公開経路の再確認を待つ'
            else:
                scan.pop('reason', None)

    def run(self):
        target_ids = set(self.args.source)
        if target_ids - self.sources.keys():
            raise ValueError('有効な収録元のIDを指定してください')
        retained = 0
        queue = Counter()
        for url, task in self.articles.items():
            source = self.sources.get(task['author'])
            if not source or url in self.published or self.blocked_url(url):
                task.pop('row', None)
                continue
            if not recognizable(url, source, indexed=True):
                if task['stage'] in WORK or task.get('row'):
                    task.pop('row', None)
                    task.update(stage='excluded', version=self.version, checked=self.stamp, reason='記事ではない公開経路')
                    self.report['excluded'] += 1
                continue
            if ((task.get('row') and not self.current.get(url, {}).get('archive_review')
                 or task.get('stage') == 'retry' and task.get('error', '').startswith('元記事のタイトル'))
                    and task.get('version') != self.version):
                task.update(stage='queued', next='')
                task.pop('row', None)
            if task['stage'] in WORK:
                queue[task['author']] += 1
            retained += task.get('row', {}).get('status') == 'pending' and self.current.get(url, {}).get('status') != 'pending'
        pending = retained + sum(a['status'] == 'pending' for a in self.current.values())
        self.report['waiting_review'] = pending

        recheck = {article_key(value) for value in self.args.recheck_url}
        for url in recheck:
            if (task := self.articles.get(url)) and url not in self.published and not self.blocked_url(url):
                task.update(stage='queued', next='', failures=0)
                task.pop('row', None)
                target_ids.add(task['author'])

        def priority(sid):
            scan = self.scans.get(sid, {})
            last = scan.get('last', '')
            legacy = self.legacy.get('scans', {}).get(sid, {})
            if not last:
                stage = 0 if not legacy.get('checked_at') else 1
            else:
                stage = 3 if scan.get('status') in ('complete', 'limited') else 2
            return (stage, last, -min(queue[sid], 50), sid)

        if not self.args.recheck_url:
            scopes = target_ids or self.sources.keys()
            eligible = [sid for sid in scopes if self.scans.get(sid, {}).get('next', '') <= self.stamp
                        and queue[sid] < 300]
            source_limit = min(4, self.args.sources) if pending >= PENDING_LIMIT else self.args.sources
            visited_by_service = Counter()
            for sid in sorted(eligible, key=priority):
                if len(self.routes_visited) >= source_limit or time.monotonic() + 10 >= self.end:
                    break
                service = publisher(urlsplit(self.sources[sid]['url']).hostname)
                if visited_by_service[service] >= max(1, (source_limit * 3 + 3) // 4):
                    continue
                self.scan(sid)
                visited_by_service[service] += sid in self.routes_visited

        checkpoint(self.path, self.state)
        groups = defaultdict(deque)
        due_articles = [(url, task) for url, task in self.articles.items()
                        if task['stage'] in WORK and task.get('next', '') <= self.stamp
                        and task['author'] in self.sources and url not in self.published and not self.blocked_url(url)
                        and (not target_ids or task['author'] in target_ids) and (not recheck or url in recheck)]
        for url, task in sorted(due_articles, key=lambda entry: (entry[1]['found'], entry[0])):
            groups[task['author']].append((url, task))
        review = deque(groups[sid] for sid in sorted(groups, key=lambda sid: (groups[sid][0][1]['found'], sid)))
        max_articles = min(8, self.args.bodies) if pending >= PENDING_LIMIT else self.args.bodies
        while review and self.report['body_requests'] < max_articles and time.monotonic() + 10 < self.end:
            group = review.popleft()
            url, task = group.popleft()
            if group:
                review.append(group)
            if not self.available(url):
                continue
            self.report['body_requests'] += 1
            try:
                outcome, why, row = verify(url, task, self.sources[task['author']], self.current.get(url, {}),
                                           self.editorials.get(url, {}), self.rules, self.eligibility, self.now,
                                           self.get(url))
            except FAILURES as exc:
                self.failure(task, url, exc)
                task.update(stage='retry', checked=self.stamp, version=self.version)
                continue
            task.update(stage=outcome, checked=self.stamp, version=self.version, reason=why, failures=0)
            task.pop('error', None)
            task.pop('next', None)
            if outcome == 'recent':
                task.update(stage='queued', next=why)
            elif outcome == 'duplicate':
                self.remember(row, task['author'], trusted=True)
            elif row:
                task['row'] = row
            self.report[outcome] += 1
            if self.report['body_requests'] % 10 == 0:
                checkpoint(self.path, self.state)
        self.report['sources'] = len(self.routes_visited)
        for key in ('discovered', 'body_requests', 'published', 'pending', 'excluded', 'failures'):
            self.report.setdefault(key, 0)
        self.report['pending_ready'] = sum(t.get('row', {}).get('status') == 'pending' for t in self.articles.values())
        checkpoint(self.path, self.state)
        return dict(self.report)


def integrate(root, path, *, dry_run=False):
    rows, sources, editorials, blocked = database(root)
    current = {article_key(row['url']): row for row in rows}
    tasks = load(path).get('articles', {})
    version = revision(root)
    pending = sum(row['status'] == 'pending' for row in rows)
    now = dt.datetime.now(UTC).isoformat()
    updates = {}
    counts = Counter()
    candidates = [(key, task) for key, task in tasks.items() if task.get('row')]
    for key, task in sorted(candidates, key=lambda entry: (entry[1]['found'], entry[0])):
        row = task['row']
        if not row or task.get('version') != version:
            continue
        source = sources.get(row['author_id'])
        if not source or key in blocked or not owns(row['url'], source):
            continue
        old = current.get(key, {})
        if old.get('status') == 'published' or old.get('archive_review'):
            continue
        editorial = editorials.get(key, {})
        if (editorial.get('status') == 'excluded' or retained_hold(editorial)
                or editorial.get('manual_catalog')):
            continue
        if row['status'] == 'pending' and editorial.get('status') == 'published' and (
                reviewed_title_matches(editorial.get('reviewed_title', row['title']), row['title'])):
            row = row | {'status': 'published', 'reason': '管理者が元記事を確認して承認'}
            row.pop('archive_review', None)
        if row['status'] == 'pending' and old.get('status') != 'pending':
            if pending >= PENDING_LIMIT:
                continue
            pending += 1
        row = dict(row)
        if old.get('id'):
            row.update(id=old['id'], url=old['url'], first_seen_at=old.get('first_seen_at', row['first_seen_at']))
        if row['status'] == 'published':
            row['archived_at'] = now
        updates[key] = row
        counts[row['status']] += 1
    if updates and not dry_run:
        # Keep unchanged records, including any historical aliases in the database.
        merged = [row for row in rows if article_key(row['url']) not in updates or
                  row['url'] != updates[article_key(row['url'])]['url']]
        merged.extend(updates.values())
        merged.sort(key=lambda row: (row.get('published_at') or '', row['url']), reverse=True)
        write(root / 'state/articles.json', merged)
        write(root / 'state/review.json', [row for row in merged if row['status'] != 'published'])
        status = read(root / 'state/status.json', {})
        status['counts'] = dict.fromkeys(('published', 'pending', 'excluded', 'retry', 'unresolved'), 0) | dict(
            Counter(row['status'] for row in merged))
        write(root / 'state/status.json', status)
    return {key: counts[key] for key in ('published', 'pending')}


def bounded(maximum):
    def parse(value):
        val = int(value)
        if not 0 <= val <= maximum:
            raise argparse.ArgumentTypeError(f'0〜{maximum} の整数を指定してください')
        return val
    return parse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('crawl', 'integrate', 'preview', 'restore', 'export'))
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--snapshot', type=Path)
    parser.add_argument('--source', action='append', default=[])
    parser.add_argument('--recheck-url', action='append', default=[])
    parser.add_argument('--sources', type=bounded(20), default=20)
    parser.add_argument('--bodies', type=bounded(200), default=55)
    parser.add_argument('--seconds', type=bounded(650), default=360)
    args = parser.parse_args()
    if args.action in ('restore', 'export'):
        if not args.snapshot:
            parser.error('--snapshot is required for restore or export')
        if args.action == 'restore':
            checkpoint(args.state, load(args.snapshot))
        else:
            export_checkpoint(args.state, args.snapshot)
        return
    if args.action == 'crawl':
        network = PublicPages(timeout=8, deadline=time.monotonic() + args.seconds)
        result = Crawl(ROOT, args.state, dt.datetime.now(UTC), network, args).run()
    else:
        result = integrate(ROOT, args.state, dry_run=args.action == 'preview')
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
            summary.write(f'### 過去記事 {args.action}\n\n')
            summary.writelines(f'- {key}  {count}\n' for key, count in sorted(result.items()))
    if args.action == 'preview' and os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            print('has_updates=' + ('true' if any(result.values()) else 'false'), file=output)


if __name__ == '__main__':
    main()
