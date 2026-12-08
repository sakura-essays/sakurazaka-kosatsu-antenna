"""Resume historical collection through the same editorial rules as RSS."""
import argparse
import calendar
from collections import Counter, defaultdict
import datetime as dt
import gzip
import hashlib
import json
import pathlib
import re
import time
import tempfile
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET

from archive_pages import PublicPages, article_url, fc2_listing, hatena_listing, note_article, note_listing, sitemap_locations
from collect import ROOT, UTC, canonical, classify, feed_record, read, write
from eligibility import Eligibility, instant

NOTE_MAP = 'https://note.com/sitemaps/production/note.com/sitemap.xml.gz'
DAY = dt.timedelta(days=1)
RECHECK = 30 * DAY
RETRY = 3 * DAY
JST = dt.timezone(dt.timedelta(hours=9))
RESOLVED = {'published', 'excluded'}
FAILURES = (OSError, ValueError, ET.ParseError)


class BudgetExhausted(Exception):
    pass


class FetchBudget:
    def __init__(self, requests, seconds, cache=None, cache_only=False):
        self.requests = requests
        self.until = time.monotonic() + seconds
        self.cache = pathlib.Path(cache) if cache else None
        self.cache_only = cache_only
        self.fetch = PublicPages()

    def __call__(self, url):
        path = self.cache / hashlib.sha256(url.encode()).hexdigest() if self.cache else None
        if path and path.exists():
            return path.read_bytes()
        if self.cache_only:
            raise FileNotFoundError('公開ページの確認が残っている')
        if not self.requests or time.monotonic() >= self.until:
            raise BudgetExhausted
        self.requests -= 1
        data = self.fetch(url)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return data


def archive_home(source):
    home = source['url'].rstrip('/')
    if source['platform'] == 'note':
        return home + '/all'
    if source['platform'] == 'はてなブログ':
        return home + '/archive'
    return source.get('archive_url')


def candidate_source(home, name='', archive=None):
    parsed = urllib.parse.urlsplit(home)
    if parsed.scheme != 'https' or parsed.query or parsed.fragment or not parsed.hostname:
        return None
    if parsed.netloc == 'note.com' and re.fullmatch(r'/[A-Za-z0-9_]+', parsed.path):
        author = parsed.path[1:]
        platform = 'note'
    elif not parsed.path and re.fullmatch(r'[a-z0-9-]+\.(?:hatenablog\.(?:com|jp)|hateblo\.jp|hatenadiary\.jp)', parsed.netloc):
        author = parsed.hostname.split('.')[0]
        platform = 'はてなブログ'
    elif not parsed.path and re.fullmatch(r'[a-z0-9-]+\.blog\.fc2\.com', parsed.netloc):
        if not archive or not re.fullmatch(re.escape(home) + r'/blog-category-\d+\.html', archive):
            return None
        return {'id': parsed.hostname.split('.')[0], 'url': home, 'feed': home + '/?xml',
                'platform': 'FC2ブログ', 'name': name, 'enabled': True, 'archive_url': archive}
    else:
        return None
    return {'id': author, 'url': home, 'feed': home + '/rss', 'platform': platform, 'name': name,
            'enabled': True}


def qualification(dates):
    days = sorted({d.astimezone(JST).date() for value in dates if (d := instant(value))})
    if not days:
        return [], None
    first, last = days[0], days[-1]
    active_months = len({(d.year, d.month) for d in days})
    flags = []
    for label, months in [('long_term', 12), ('mid_term', 3)]:
        year, month = divmod(first.year * 12 + first.month - 1 + months, 12)
        month += 1
        anniversary = dt.date(year, month, min(first.day, calendar.monthrange(year, month)[1]))
        if last >= anniversary and active_months >= 3:
            flags.append(label)
    return flags, (last - first).days


def fact_dates(records):
    return [r['published_at'] for r in records if r.get('published_at')]


def writer_report(source, current, findings, scan, before=None):
    known = {r['url']: r for r in findings if r.get('status') in RESOLVED}
    for row in current:
        if row['url'] not in known or row['status'] == 'published':
            known[row['url']] = row
    eligible = [r for r in known.values() if r['status'] == 'published']
    dates = fact_dates(eligible)
    registered = sum(r['status'] == 'published' for r in current)
    missing = len(eligible) - registered
    flags, span = qualification(dates)
    if len(eligible) >= 25:
        flags.append('at_least_25')
    unresolved = {r['url']: r.get('decision_code', 'insufficient')
                  for r in findings if r.get('status') not in RESOLVED}
    for row in current:
        if row['status'] not in RESOLVED and known[row['url']]['status'] not in RESOLVED:
            unresolved.setdefault(row['url'], row.get('decision_code', 'insufficient'))
    for row in eligible:
        unresolved.pop(row['url'], None)
    available_dates = fact_dates(list(current) + findings)
    observed = available_dates + [v for k in ('earliest_listed', 'latest_listed') if (v := scan.get(k))]
    if scan.get('error'):
        archive_status = 'fetch_incomplete'
    elif not scan.get('checked_at'):
        archive_status = 'not_checked'
    elif not scan.get('listing_end'):
        archive_status = 'more_pages'
    elif unresolved or missing:
        archive_status = 'classification_incomplete'
    else:
        archive_status = 'complete'
    reasons = []
    if archive_status == 'not_checked':
        reasons.append('公開記事一覧の調査待ち')
    if scan.get('error'):
        reasons.append(scan['error'])
    if scan.get('checked_at') and not scan.get('listing_end') and not scan.get('error'):
        reasons.append('公開一覧の続き・未取得の過去期間あり')
    if unresolved:
        reasons.append('元記事の情報不足・取得未完の候補あり')
    fraction = registered / len(eligible) if eligible else None
    before_fraction = before / len(eligible) if before is not None and eligible else None
    return {'id': source['id'], 'platform': source['platform'], 'name': source['name'], 'archive_url': archive_home(source),
            'registered': source.get('registered', True), 'qualification': flags,
            'confirmed_eligible': len(eligible), 'published': registered, 'missing_confirmed': missing,
            'excluded': sum(r['status'] == 'excluded' for r in known.values()),
            'unresolved': len(unresolved), 'unresolved_reasons': dict(Counter(unresolved.values())),
            'coverage_percent': round(100 * fraction, 2) if fraction is not None and archive_status == 'complete' else None,
            'confirmed_subset_coverage_percent': round(100 * fraction, 2) if fraction is not None and (fraction < 1 or archive_status == 'complete') else None,
            'denominator_confirmed': archive_status == 'complete',
            'baseline_published': before,
            'baseline_confirmed_subset_coverage_percent': round(100 * before_fraction, 2) if before_fraction is not None and (before_fraction < 1 or archive_status == 'complete') else None,
            'first_observed_article': min(observed, default=None),
            'observed_period': [min(observed), max(observed)] if observed else None,
            'first_eligible_article': min(dates, default=None), 'last_eligible_article': max(dates, default=None),
            'eligible_activity_days': span,
            'listing_checked_at': scan.get('checked_at'),
            'last_investigated_at': scan.get('last_investigated_at', scan.get('checked_at')),
            'archive_status': archive_status, 'incomplete_reasons': reasons,
            'listing_pages': scan.get('pages', 0), 'next_page': scan.get('next_page')}


def discover_sitemap(get, maps, by_home, now):
    last_fetch = instant(maps.get('checked_at'))
    if last_fetch and now - last_fetch < RECHECK:
        return
    if not maps.get('remaining'):
        index = sitemap_locations(get(NOTE_MAP), 'sitemapindex')
        maps['remaining'] = [url for url in index if re.fullmatch(
            r'https://note\.com/sitemaps/production/note\.com/notes\d*\.xml\.gz', url)]
        if not maps['remaining']:
            raise ValueError('note の記事サイトマップが見つからない')
    while maps['remaining']:
        urls = sitemap_locations(get(maps['remaining'][0]), 'urlset')
        for url in urls:
            home, sep, _ = url.rpartition('/n/')
            if sep and home in by_home:
                maps.setdefault('urls', {}).setdefault(by_home[home], []).append(url)
        maps['remaining'].pop(0)
    maps['checked_at'] = now.isoformat()
    maps.pop('error', None)
    maps.pop('retry_at', None)
    active_ids = set(by_home.values())
    maps['urls'] = {sid: list(dict.fromkeys(urls)) for sid, urls in maps.get('urls', {}).items()
                    if sid in active_ids}


def load_checkpoint(root):
    path = root / 'state/archive_progress.json.gz'
    if not path.exists():
        return {}
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        return json.load(stream)


def save_checkpoint(root, checkpoint):
    path = root / 'state/archive_progress.json.gz'
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        staged = pathlib.Path(temp.name)
        try:
            raw = json.dumps(checkpoint, ensure_ascii=False, separators=(',', ':')).encode()
            temp.write(gzip.compress(raw, mtime=0))
            temp.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def run(root, records, sources, rules, overrides, now, collected, get, *, baseline=None):
    config = read(root / 'config/archive_sources.json', {})
    checkpoint = load_checkpoint(root)
    scans = checkpoint.setdefault('scans', {})
    findings = checkpoint.setdefault('findings', {})
    stamp = now.isoformat()
    blocked_authors = set(overrides.get('blocked_authors', []))
    blocked_urls = {canonical(url) for url in overrides.get('blocked_urls', [])}
    editorials = overrides.get('articles', {})
    active = {s['id']: s for s in sources if s.get('enabled') and s['id'] not in blocked_authors}
    known_homes = {s['url'].rstrip('/') for s in sources}
    occupied = {s['id'] for s in sources}
    candidates = {}
    for candidate in config.get('writers', []):
        home = candidate['url'].rstrip('/')
        source = candidate_source(home, candidate.get('name', ''), candidate.get('archive_url'))
        if (source and home not in known_homes and source['id'] not in occupied
                and source['id'] not in blocked_authors):
            candidates[source['id']] = source | {'registered': False}
            occupied.add(source['id'])
    writers = active | candidates
    by_home = {source['url'].rstrip('/'): sid for sid, source in writers.items()}
    for store in (scans, findings):
        for sid in set(store) - writers.keys():
            store.pop(sid)
    # The initial cached survey can be installed with code before the normal Pages
    # job builds and saves generated files. Check current moderation before importing it.
    for row in checkpoint.pop('ready', []):
        url, sid = row['url'], row['author_id']
        if sid not in active or url in blocked_urls or article_url(active[sid]['url'], url) != url:
            continue
        if (records.get(url, {}).get('status') == 'published' or
                editorials.get(url, {}).get('status') in ('excluded', 'pending') or
                row['status'] != 'published'):
            continue
        records[url] = row
        collected.add(url)
    for correction in checkpoint.pop('titles_to_correct', []):
        url = correction['url']
        current = records.get(url)
        if (current and current['title'] == correction['from'] and current['status'] == 'published'
                and current['author_id'] in active and url not in blocked_urls and url not in editorials):
            current['title'] = correction['to']
    prior_by_writer = defaultdict(list)
    for row in records.values():
        prior_by_writer[row['author_id']].append(row)
    eligibility = Eligibility(rules, list(records.values()), editorials)

    def accept(sid, items):
        source = writers[sid]
        stored = findings.setdefault(sid, {})
        for item in items:
            url = article_url(source['url'], item['url'])
            if not url or url in blocked_urls:
                continue
            old = records.get(url, {})
            saved = stored.get(url, {})
            if old.get('status') in RESOLVED:
                if (old['status'] == 'published' and old['title'] == item['title']
                        and item.get('text') and not old.get('search_evidence', {}).get('src')):
                    from search_index import feed_evidence
                    old['search_evidence'] = feed_evidence(old, item, {}, root)
                if old['status'] == 'published' or editorials.get(url, {}).get('status') == 'excluded':
                    stored.pop(url, None)
                    continue
            if saved.get('status') in RESOLVED and not item['text']:
                continue
            row = feed_record(url, item, source, old or saved, editorials.get(url, {}),
                              classify(item['title'], item['text'], rules), eligibility, now)
            if row['status'] == 'published':
                stored[url] = row
            else:
                stored[url] = {key: row[key] for key in ('url', 'title', 'published_at', 'status')}
                code = row.get('decision_code')
                if code:
                    stored[url]['decision_code'] = code
                if item.get('article_page'):
                    stored[url]['detail_checked_at'] = stamp
            if sid in active and row['status'] == 'published':
                records[url] = row
                collected.add(url)
                stored.pop(url, None)

    def scan_listing(sid, source):
        scan = scans.setdefault(sid, {})
        home = archive_home(source)
        if not home:
            scan.update(error='この媒体の公開記事一覧に未対応', last_investigated_at=stamp)
            return
        fresh = scan.get('next_page') or home
        try:
            data = get(fresh)
            scan['last_investigated_at'] = stamp
            if fresh == home:
                scan.update(pages=0, visited_pages=[], page_fingerprints=[])
            visited = scan.setdefault('visited_pages', [])
            fingerprints = scan.setdefault('page_fingerprints', [])
            if source['platform'] == 'note':
                items, end, name = note_listing(data, source['url'])
                following = None
            elif source['platform'] == 'はてなブログ':
                items, following, name = hatena_listing(data, fresh)
                end = not following
            else:
                items, following = fc2_listing(data, fresh)
                end, name = False, source['name']
            fingerprint = hashlib.sha256('\n'.join(item['url'] for item in items).encode()).hexdigest()
            if fresh in visited or (following and (following == fresh or following in visited or fingerprint in fingerprints)):
                raise ValueError('同じ記事一覧が繰り返されたため終端未確認')
            accept(sid, items)
        except BudgetExhausted:
            raise
        except FileNotFoundError:
            return False
        except FAILURES as error:
            scan.update(error=error_label(error), last_investigated_at=stamp,
                        retry_at=(now + RETRY).isoformat())
            return
        visited.append(fresh)
        fingerprints.append(fingerprint)
        scan.pop('page_fingerprint', None)
        scan.update(checked_at=stamp, next_page=following, listing_end=end,
                    pages=scan['pages'] + 1, retry_at=(now + (dt.timedelta(0) if following else RECHECK)).isoformat())
        scan.pop('error', None)
        if name:
            scan['observed_name'] = name
        for item in items:
            token = item.get('published_at')
            if token and (not scan.get('earliest_listed') or token < scan['earliest_listed']):
                scan['earliest_listed'] = token
            if token and (not scan.get('latest_listed') or token > scan['latest_listed']):
                scan['latest_listed'] = token
        return True

    due = [sid for sid in writers if not scans.get(sid, {}).get('retry_at') or
           instant(scans[sid]['retry_at']) <= now]
    due.sort(key=lambda sid: (not scans.get(sid, {}).get('next_page'),
                              scans.get(sid, {}).get('last_investigated_at', ''),
                              sid not in active, -len(prior_by_writer[sid]), sid))
    maps = checkpoint.setdefault('note_sitemap', {})
    try:
        # Give each due writer a page before going deeper in very large archives.
        remaining = []
        for sid in due:
            if scan_listing(sid, writers[sid]) and scans[sid].get('next_page'):
                remaining.append(sid)
        while remaining:
            sid = remaining.pop(0)
            if scan_listing(sid, writers[sid]) and scans[sid].get('next_page'):
                remaining.append(sid)
    except BudgetExhausted:
        pass

    # Volunteers can add URLs from search or public magazines. The sitemap adds
    # recent crawlable URLs, but its rotating window cannot certify note history.
    seed_urls = dict.fromkeys(config.get('article_urls', []))
    magazines = checkpoint.setdefault('magazines', {})
    for url in config.get('magazine_urls', []):
        home, _, key = url.rpartition('/m/')
        sid = by_home.get(home)
        prior_check = instant(magazines.get(url, {}).get('checked_at'))
        if not sid or not re.fullmatch(r'm[a-z0-9]+', key) or (prior_check and now - prior_check < RECHECK):
            continue
        try:
            items, _, _ = note_listing(get(url), home)
            accept(sid, items)
            magazines[url] = {'checked_at': stamp, 'items': len(items)}
        except BudgetExhausted:
            break
        except FAILURES as error:
            magazines[url] = {'checked_at': stamp, 'error': error_label(error)}
    try:
        if not maps.get('retry_at') or instant(maps['retry_at']) <= now:
            discover_sitemap(get, maps, by_home, now)
    except BudgetExhausted:
        pass
    except FAILURES as error:
        maps.update(error=error_label(error), retry_at=(now + RETRY).isoformat())
    for sid, urls in maps.get('urls', {}).items():
        if sid in writers:
            seed_urls.update(dict.fromkeys(urls))
    for sid, source in writers.items():
        if source['platform'] == 'note':
            for url, row in findings.get(sid, {}).items():
                if row['status'] not in RESOLVED and row.get('published_at'):
                    seed_urls.setdefault(url)
    try:
        for url in seed_urls:
            home, sep, _ = url.rpartition('/n/')
            sid = by_home.get(home)
            if not sep or not sid or article_url(home, url) != url or url in blocked_urls:
                continue
            if records.get(url, {}).get('status') == 'published' or editorials.get(url, {}).get('status') == 'excluded':
                continue
            saved = findings.setdefault(sid, {}).get(url, {})
            if saved.get('status') in RESOLVED:
                continue
            checked = instant(saved.get('detail_checked_at'))
            if checked and now - checked < RECHECK:
                continue
            try:
                item = note_article(get(url), url)
                accept(sid, [item | {'article_page': True}])
                scans.setdefault(sid, {})['last_investigated_at'] = stamp
            except BudgetExhausted:
                raise
            except FAILURES as error:
                if not isinstance(error, FileNotFoundError):
                    findings[sid][url] = saved | {'url': url, 'status': 'unresolved',
                                                 'decision_code': error_label(error), 'detail_checked_at': stamp}
    except BudgetExhausted:
        pass

    for sid, source in candidates.items():
        scan = scans.get(sid, {})
        findings_for_source = list(findings.get(sid, {}).values())
        result = writer_report(source, [], findings_for_source, scan)
        name = scan.get('observed_name') or source['name']
        if not name or not result['qualification']:
            continue
        source.update(name=name, registered=True, verified_at=stamp,
                      verification='公開記事の公開日・見出し・概要と掲載基準で過去記事を確認')
        sources.append({k: v for k, v in source.items() if k != 'registered'})
        for row in findings_for_source:
            if row['status'] == 'published' and row['url'] not in records:
                records[row['url']] = row
                collected.add(row['url'])
                findings[sid].pop(row['url'], None)

    if baseline is None:
        baseline = checkpoint.get('baseline', {})
    checkpoint['baseline'] = baseline
    current_by_writer = defaultdict(list)
    for row in records.values():
        current_by_writer[row['author_id']].append(row)
    rows = {}
    for sid, source in sorted(writers.items()):
        if not source.get('name'):
            source['name'] = scans.get(sid, {}).get('observed_name') or sid
        extra = findings.get(sid, {})
        for url in blocked_urls & extra.keys():
            extra.pop(url)
        rows[sid] = writer_report(source, current_by_writer[sid], list(extra.values()),
                                  scans.get(sid, {}), baseline.get(sid, 0) if baseline else None)
    if checkpoint.get('scans') or checkpoint.get('findings'):
        save_checkpoint(root, checkpoint)
        write(root / 'state/archive_coverage.json', {'checked_at': stamp, 'writers': rows,
                                                     'sitemap_checked_at': maps.get('checked_at'),
                                                     'sitemap_error': maps.get('error')})
    return rows


def error_label(error):
    if isinstance(error, urllib.error.HTTPError):
        return f'HTTP {error.code}'
    return (str(error).splitlines() or [type(error).__name__])[0][:120]


def bootstrap(args):
    root = ROOT
    now = dt.datetime.now(UTC)
    sources = read(root / 'config/sources.json', [])
    rules = read(root / 'config/rules.json', {})
    overrides = read(root / 'config/overrides.json', {})
    articles = read(root / 'state/articles.json', [])
    records = {canonical(row['url']): row for row in articles}
    checkpoint = load_checkpoint(root)
    if args.force:
        for scan in checkpoint.get('scans', {}).values():
            scan.pop('retry_at', None)
        checkpoint.get('note_sitemap', {}).pop('retry_at', None)
        save_checkpoint(root, checkpoint)
    baseline = checkpoint.get('baseline') or dict(
        Counter(row['author_id'] for row in articles if row['status'] == 'published'))
    collected = set()
    get = FetchBudget(args.requests, args.seconds, args.cache, args.cache_only)
    rows = run(root, records, sources, rules, overrides, now, collected, get, baseline=baseline)
    articles = sorted(records.values(), key=lambda r: (r.get('published_at') or '', r['url']), reverse=True)
    status = read(root / 'state/status.json', {})
    status['counts'] = dict.fromkeys(('published', 'pending', 'excluded', 'retry', 'unresolved'), 0) | dict(
        Counter(row['status'] for row in articles))
    write(root / 'state/status.json', status)
    write(root / 'state/articles.json', articles)
    write(root / 'state/review.json', [row for row in articles if row['status'] != 'published'])
    write(root / 'config/sources.json', sources)
    print(f'{len(rows)} investigated/queued writers, {len(collected)} articles published in this batch')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--requests', type=int, default=30)
    parser.add_argument('--seconds', type=int, default=75)
    parser.add_argument('--cache', help='Local research cache')
    parser.add_argument('--cache-only', action='store_true')
    parser.add_argument('--force', action='store_true', help='Recheck listings before the normal interval')
    bootstrap(parser.parse_args())
