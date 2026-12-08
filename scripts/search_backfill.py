"""Incrementally recover search evidence for already published articles."""
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import argparse
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit

from archive_pages import PublicPages
from collect import ROOT, canonical, parse, read, write
from search_index import key, observe, read_archive, registry, write_archive

# Existing public publishing platforms only. Page requests use only the canonical web
# URL in our catalogue and only the visible article container.
HATENA = ('.hatenablog.com', '.hatenablog.jp', '.hateblo.jp', '.hatenadiary.com', '.hatenadiary.jp')
VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
BLOCK = frozenset('h2 h3 h4 p li blockquote br div'.split())
RESTRICTED = re.compile(r'paywall|paid[-_ ]?area|member[-_ ]?only|subscription[-_ ]?gate', re.I)
MAX_FEEDS_PER_HOST, MAX_PAGES_PER_HOST = 24, 12


class ArticlePage(HTMLParser):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.frames = []
        self.text = []
        self.headings = []
        self.tags = []
        self.meta = {}
        self.canonical = ''
        self.locked = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = a.get('class', '').split()
        if tag == 'meta':
            self.meta[(a.get('property') or a.get('name') or '').lower()] = a.get('content', '')
        if tag == 'link' and a.get('rel') == 'canonical':
            self.canonical = a.get('href', '')
        if self.host == 'note.com' and a.get('id') == 'note-body':
            body = True
        elif self.host != 'note.com' and tag == 'div' and 'entry-content' in classes:
            body = True
        else:
            body = bool(self.frames and self.frames[-1][1])
        restricted = bool(RESTRICTED.search(' '.join(a.get(attr, '') or '' for attr in ('id', 'class', 'data-name'))))
        self.locked |= restricted
        hidden = restricted or tag in ('script','style','aside','nav','noscript','iframe','template') or (
            'hidden' in a or 'data-nosnippet' in a or a.get('aria-hidden') == 'true' or (self.frames and self.frames[-1][2]))
        heading = body and (tag in ('h2', 'h3', 'h4') or (self.frames and self.frames[-1][3]))
        tag_link = tag == 'a' and (a.get('href','').startswith('/hashtag/') if self.host == 'note.com'
                                  else 'entry-category-link' in classes)
        if body and not hidden and tag in BLOCK:
            self.text.append('\n')
        if heading and not hidden and tag in ('h2','h3','h4'):
            self.headings.append([])
        if tag_link and not hidden:
            self.tags.append([])
        if tag not in VOID:
            self.frames.append((tag, body, bool(hidden), bool(heading), tag_link))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.frames) - 1, -1, -1):
            if self.frames[i][0] == tag:
                del self.frames[i:]
                break

    def handle_data(self, data):
        if not self.frames:
            return
        _, body, hidden, heading, tag_link = self.frames[-1]
        if hidden:
            return
        if body:
            self.text.append(data)
        if heading and self.headings:
            self.headings[-1].append(data)
        if tag_link and self.tags:
            self.tags[-1].append(data)


def article_evidence(data, article, reg):
    parser = ArticlePage(urlsplit(article['url']).hostname)
    parser.feed(data.decode('utf-8', errors='replace'))
    if not parser.canonical or canonical(parser.canonical) != article['url']:
        return 'canonical_unverified', None
    if key(parser.meta.get('og:title', '')).find(key(article['title'])) < 0:
        return 'title_changed', None
    directives = ','.join(parser.meta.get(name, '') for name in ('robots', 'sakuraessayantenna')).lower()
    if re.search(r'\b(?:noindex|nosnippet|noarchive|none)\b', directives) or 'max-snippet:0' in directives:
        return 'indexing_opt_out', None
    if parser.locked:
        return 'restricted', None
    text = ''.join(parser.text).strip()
    source = 'page_body' if text else 'page_description'
    text = text or parser.meta.get('og:description') or parser.meta.get('description') or ''
    if not text.strip():
        return 'empty', None
    return source, observe(article, reg, text=text, headings=[''.join(x) for x in parser.headings],
                           tags=[''.join(x).strip() for x in parser.tags], source=source)


def distribute(work, total, per_host):
    queues = defaultdict(deque)
    for item in work:
        host = urlsplit(item[0]).hostname
        if len(queues[host]) < per_host:
            queues[host].append(item)
    chosen, used = defaultdict(list), 0
    while used < total and any(queues.values()):
        for host, queue in queues.items():
            if queue and used < total:
                chosen[host].append(queue.popleft())
                used += 1
    return chosen


def run(root, feed_limit, page_limit):
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    rows = [a for a in read(root/'state/articles.json', []) if a['status'] == 'published']
    sources = {s['id']: s for s in read(root/'config/sources.json', []) if s.get('enabled')}
    rows = [a for a in rows if a['author_id'] in sources]
    by_url = {a['url']: a for a in rows}
    control_path = root/'state/search-progress.json'
    archive = read_archive(root)
    progress = read(control_path, {})
    checked_feeds = progress.setdefault('feeds', {})
    cache = {a['id']: archive[a['id']] for a in rows if a['id'] in archive
             and archive[a['id']].get('title') == a['title']}
    reg = registry(root)

    def missing_rss(a):
        return not (a.get('search_evidence', {}).get('src') or cache.get(a['id'], {}).get('evidence'))

    # Migrate feed snapshots that may otherwise continue responding with 304.
    eligible = Counter(a['author_id'] for a in rows if missing_rss(a))
    feeds = sorted(((s['feed'], sid) for sid,s in sources.items() if s.get('feed') and eligible[sid]
                    and (sid not in checked_feeds or
                         (now - datetime.fromisoformat(checked_feeds[sid]['checked'])).days >=
                         (7 if checked_feeds[sid]['status'] == 'unavailable' else 90))),
                   key=lambda x: (-min(eligible[x[1]], 30), x[1]))

    def host_feeds(items):
        get = PublicPages(timeout=7)
        output = []
        for url, sid in items:
            if urlsplit(url).netloc in get.paused:
                break
            try:
                found = []
                for entry in parse(get(url)):
                    if not entry['text']:
                        continue
                    try:
                        article = by_url.get(canonical(entry['url']))
                    except ValueError:
                        continue
                    if (not article or article['author_id'] != sid or
                            key(article['title']) != key(entry['title']) or not missing_rss(article)):
                        continue
                    found.append((article, observe(article, reg, text=entry['text'], tags=entry['tags'],
                                                   source=entry['search_source'])))
                output.append((sid, 'ok', found))
            except (HTTPError, OSError, ValueError, SyntaxError):
                output.append((sid, 'unavailable', []))
        return output

    def host_pages(items):
        get = PublicPages(timeout=7)
        output = []
        for url, article in items:
            if urlsplit(url).netloc in get.paused:
                break
            try:
                status, evidence = article_evidence(get(url), article, reg)
            except HTTPError as error:
                status, evidence = ('gone' if error.code in (404, 410) else 'unavailable'), None
            except (OSError, ValueError):
                status, evidence = 'unavailable', None
            output.append((article, status, evidence))
        return output

    outcome = Counter()
    with ThreadPoolExecutor(max_workers=6) as pool:
        if feed_limit:
            batches = distribute(feeds, feed_limit, MAX_FEEDS_PER_HOST)
            for batch in pool.map(host_feeds, batches.values()):
                for sid, status, matches in batch:
                    checked_feeds[sid] = {'checked': stamp, 'status': status}
                    outcome['feed_' + status] += 1
                    for article, evidence in matches:
                        cache[article['id']] = {'title': article['title'], 'evidence': evidence}
                        outcome['rss_articles'] += 1
        if page_limit:
            def candidates():
                queues = defaultdict(deque)
                ordered = sorted(rows, key=lambda a: (a['published_at'] or '', a['id']))
                # Alternate newest and oldest records, and interleave writers before giving
                # any one writer another request.
                for index in range(len(ordered)):
                    a = ordered[-1-index//2] if index % 2 == 0 else ordered[index//2]
                    url = urlsplit(a['url'])
                    if url.scheme != 'https' or a.get('access') in ('有料', '会員限定', 'paid'):
                        continue
                    if not (url.hostname == 'note.com' or url.hostname.endswith(HATENA)):
                        continue
                    prior = cache.get(a['id'], {})
                    if prior.get('checked') and (now - datetime.fromisoformat(prior['checked'])).days < (
                            180 if prior.get('status') == 'page_body' else 28):
                        continue
                    sources_seen = {a.get('search_evidence', {}).get('src'),
                                    prior.get('evidence', {}).get('src')}
                    if 'rss_body' in sources_seen and 'page_body' not in sources_seen:
                        continue
                    queues[a['author_id']].append((a['url'], a))
                while queues:
                    for sid in list(queues):
                        yield queues[sid].popleft()
                        if not queues[sid]:
                            del queues[sid]
            batches = distribute(candidates(), page_limit, MAX_PAGES_PER_HOST)
            for batch in pool.map(host_pages, batches.values()):
                for article, status, evidence in batch:
                    entry = cache.setdefault(article['id'], {'title': article['title']})
                    entry.update(checked=stamp, status=status)
                    # A failed retry does not discard earlier public RSS evidence. An
                    # explicit publisher indexing opt-out does remove cached evidence.
                    if evidence:
                        entry['evidence'] = evidence
                    elif status in ('indexing_opt_out', 'restricted', 'gone'):
                        entry.pop('evidence', None)
                    outcome[status] += 1
    write_archive(root, cache)
    write(control_path, progress)
    print('Search evidence backfill:', dict(sorted(outcome.items())), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--feeds', type=int, default=0, choices=range(0, 61), metavar='0..60')
    parser.add_argument('--pages', type=int, default=0, choices=range(0, 41), metavar='0..40')
    args = parser.parse_args()
    run(ROOT, args.feeds, args.pages)
