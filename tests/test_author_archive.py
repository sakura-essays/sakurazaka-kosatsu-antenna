import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import author_archive as archive
import collect
from archive_pages import Robots
from archive_routes import listing, seeds
from eligibility import Eligibility, apply

NOW = dt.datetime(2026, 12, 18, tzinfo=dt.timezone.utc)
HOME = 'https://writer.hatenablog.com'
FIRST = HOME + '/entry/2022/01/01/1'
SECOND = HOME + '/entry/2021/01/01/2'
TITLE = '最後の一歩で見えるもの'
BODY = (
    '櫻坂46のライブで藤吉夏鈴はサビの終わりだけ客席から視線を外したと感じた。'
    '一方で、次のダンスでは藤吉夏鈴は身体だけ先に切り返しているように思った。'
    '視線が遅れて戻るため、最後の一歩に余韻が残るのだと感じた。'
)


def article(url=FIRST, title=TITLE, body=BODY, date='2022-01-01T12:00:00+09:00'):
    return f"""
      <link rel="canonical" href="{url}">
      <meta property="og:title" content="{title}">
      <meta property="article:published_time" content="{date}">
      <div class="entry-content"><p>{body}</p></div>
    """.encode()


def writer(id='writer', home=HOME, platform='はてなブログ'):
    return dict(id=id, url=home, name=id, platform=platform, enabled=True)


class RoutesTest(unittest.TestCase):
    def test_fc2_category_and_month_and_wordpress_sitemap(self):
        fc = 'https://writer.blog.fc2.com'
        first = fc + '/blog-entry-21.html'
        month = fc + '/blog-date-201001.html'
        cat = fc + '/blog-category-7.html'
        html = f'<a href="/blog-entry-21.html">記事</a><a href="{month}">月別</a><a href="{cat}">カテゴリ</a>'
        self.assertEqual(listing(writer(home=fc, platform='FC2ブログ'), fc, html.encode()),
                         ([{'url': first}], [month, cat], False))
        wp = writer(home='https://example.org', platform='WordPress')
        urls, dirs, _ = listing(wp, wp['url'] + '/wp-sitemap.xml', b'''
          <sitemapindex><sitemap><loc>https://example.org/wp-sitemap-posts-post-1.xml</loc></sitemap></sitemapindex>
        ''')
        self.assertEqual(urls, [])
        self.assertEqual(len(dirs), 1)
        self.assertIn(wp['url'] + '/wp-sitemap.xml', seeds(wp))

    def test_ameba_months_and_categories_only_as_listings(self):
        home = 'https://ameblo.jp/writer'
        day = home + '/archive-201911.html'
        theme = home + '/theme-123.html'
        entry = home + '/entry-123.html'
        response = '<a href="archive-201911.html">月別</a><a href="theme-123.html">分類</a>' \
                   '<a href="imagelist.html">画像</a><a href="entry-123.html">本文</a>'
        self.assertEqual(listing(writer(home=home, platform='Amebaブログ'),
                                 home + '/entrylist.html', response.encode()),
                         ([{'url': entry}], [day, theme], False))

    def test_note_public_pagination_and_robots(self):
        home = 'https://note.com/writer'
        fragment = '{"pageInfo":{"__typename":"PageInfo","hasNextPage":true}}'
        card = json.dumps([1, fragment])
        response = f'<script>self.__next_f.push({card})</script>'
        self.assertTrue(listing(writer(home=home, platform='note'), home + '/all',
                                (response + '<a href="/writer/n/n123">記事</a>').encode())[2])
        self.assertEqual(listing(writer(home=home, platform='note'), home + '/all',
                                 (response + '<link rel="next" href="?page=2">').encode())[1],
                         [home + '/all?page=2'])
        rules = Robots('User-agent: *\nDisallow: /api/*\nDisallow: /search$\nAllow: /api/public/')
        self.assertFalse(rules.allows('https://note.com' + '/api/v2/creators'))
        self.assertFalse(rules.allows('https://note.com' + '/search'))
        self.assertTrue(rules.allows('https://note.com' + '/search?q=x'))
        self.assertTrue(rules.allows('https://note.com' + '/api/public/index'))


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'state').mkdir()
        (self.root / 'config').mkdir()
        self.path = self.root / 'checkpoint.gz'
        self.rules = collect.read(collect.ROOT / 'config/rules.json', {})
        self.put('config/rules.json', self.rules)
        self.put('config/sources.json', [writer()])
        patched = patch.object(archive, 'revision', return_value='test-v1')
        patched.start()
        self.addCleanup(patched.stop)

    def put(self, path, data):
        collect.write(self.root / path, data)

    def crawl(self, pages, *, now=NOW, bodies=4):
        calls = []
        def get(url):
            calls.append(url)
            value = pages[url]
            if isinstance(value, Exception):
                raise value
            return value
        args = SimpleNamespace(source=[], recheck_url=[], sources=4, bodies=bodies, seconds=60)
        result = archive.Crawl(self.root, self.path, now, get, args).run()
        return result, calls

    def test_resume_new_source_body_only_titles_and_integration(self):
        front = f'<a href="{FIRST}">記事</a><link rel="next" href="?page=2">'.encode()
        self.put('config/archive_sources.json', {'article_urls': []})
        result, _ = self.crawl({HOME + '/archive': front}, bodies=0)
        self.assertEqual(result['discovered'], 1)
        self.assertIn(FIRST, archive.load(self.path)['articles'])
        new_home = 'https://second.hatenablog.com'
        self.put('config/sources.json', [writer(), writer('second', new_home)])
        published, calls = self.crawl({HOME + '/sitemap.xml': b'<urlset></urlset>',
                                       new_home + '/archive': b'<a href="/entry/old-essay">old</a>',
                                       new_home + '/entry/old-essay': article(new_home + '/entry/old-essay', body='日々の暮らしです'),
                                       FIRST: article()})
        self.assertIn(new_home + '/archive', calls)
        self.assertEqual(published['published'], 1)
        self.assertEqual(archive.integrate(self.root, self.path), {'published': 1, 'pending': 0})
        self.assertEqual(archive.integrate(self.root, self.path), {'published': 0, 'pending': 0})
        row, = collect.read(self.root / 'state/articles.json', [])
        self.assertEqual(row['groups'], ['櫻坂46'])
        self.assertIn('藤吉夏鈴', row['person_subjects'])
        self.assertTrue(row.get('archived_at'))
        self.assertTrue(row['published_at'].startswith('2022-01-01'))
        self.assertNotIn(BODY, json.dumps(archive.load(self.path), ensure_ascii=False))

    def test_pending_is_capped_and_kept_with_rss_recheck(self):
        existing = [dict(url=f'{HOME}/entry/held-{i}', author_id='writer', status='pending',
                         title='既存の承認待ち', published_at='2021-02-03') for i in range(archive.PENDING_LIMIT)]
        self.put('state/articles.json', existing)
        self.put('config/sources.json', [writer() | {'article_policy': 'review_required'}])
        result, _ = self.crawl({HOME + '/archive': f'<a href="{FIRST}">記事</a>'.encode(), FIRST: article()})
        self.assertEqual(result['pending'], 1)
        self.assertEqual(archive.integrate(self.root, self.path)['pending'], 0)
        self.put('state/articles.json', existing[:-1])
        self.assertEqual(archive.integrate(self.root, self.path)['pending'], 1)
        stored = next(a for a in collect.read(self.root / 'state/articles.json', []) if a['url'] == FIRST)
        apply(stored, Eligibility(self.rules, [], {}), {}, dict(stored), NOW)
        self.assertEqual(stored['status'], 'pending')
        apply(stored, Eligibility(self.rules, [], {}), {'status': 'published'}, dict(stored), NOW)
        self.assertEqual(stored['status'], 'published')
        self.assertIn('archived_at', stored)

    def test_git_snapshot_round_trip(self):
        self.crawl({HOME + '/archive': f'<a href="{FIRST}">記事</a>'.encode(), FIRST: article()})
        original = archive.load(self.path)
        snapshot = self.root / 'snapshot'
        archive.export_checkpoint(self.path, snapshot)
        self.assertEqual(archive.load(snapshot), original)
        self.assertEqual(len(list((snapshot / 'articles').glob('*.jsonl'))), 1)

    def test_retry_after_and_duplicate(self):
        error = HTTPError(HOME + '/archive', 429, 'Rate limit', {'Retry-After': '86400'}, None)
        result, calls = self.crawl({HOME + '/archive': error}, bodies=0)
        self.assertEqual(result['failures'], 1)
        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual(archive.load(self.path)['sources']['writer']['pages'][HOME + '/archive']['next'], (NOW + dt.timedelta(days=1)).isoformat())
        self.assertEqual(self.crawl({}, now=NOW + dt.timedelta(hours=6), bodies=0)[1], [])
        self.put('state/articles.json', [dict(url=FIRST + '?utm_source=test', status='published', title=TITLE,
                                            published_at='2022-01-01', author_id='writer')])
        outcome, calls = self.crawl({HOME + '/archive': f'<a href="{FIRST}">duplicate</a>'.encode(),
                                     HOME + '/sitemap.xml': b'<urlset></urlset>'},
                                    now=NOW + dt.timedelta(days=2))
        self.assertEqual(outcome['discovered'], 0)
        self.assertNotIn(FIRST, calls)

    def test_minimal_title_candidates_and_manual_removal(self):
        self.put('config/overrides.json', {'blocked_urls': [SECOND]})
        html = f'<a href="{FIRST}">考察</a><a href="{SECOND}">除外</a>'.encode()
        self.crawl({HOME + '/archive': html, FIRST: article()})
        self.put('config/overrides.json', {'blocked_urls': [FIRST, SECOND]})
        self.assertEqual(archive.integrate(self.root, self.path)['published'], 0)

    def test_fc2_body_and_rdf_date(self):
        url = 'https://writer.blog.fc2.com/blog-entry-2.html'
        raw = f'''
          <meta property="og:url" content="{url}">
          <meta property="og:title" content="{TITLE}">
          <div class="entry_body">{BODY}</div>
          <!-- <rdf:RDF><rdf:Description dc:identifier="{url}" dc:title="{TITLE}"
                     dc:date="2022-01-01T12:00:00+09:00"></rdf:Description></rdf:RDF> -->
        '''.encode()
        source = writer(home='https://writer.blog.fc2.com', platform='FC2ブログ')
        outcome, _, row = archive.verify(url, {}, source, {}, {}, self.rules,
                                         Eligibility(self.rules, [], {}), NOW, raw)
        self.assertEqual(outcome, 'published')
        self.assertEqual(row['published_at'], '2022-01-01T03:00:00+00:00')

    def test_canonical_alias_and_unrelated_long_article(self):
        eligibility = Eligibility(self.rules, [], {})
        def verify(raw):
            return archive.verify(FIRST, {}, writer(), {}, {}, self.rules, eligibility, NOW, raw)
        self.assertEqual(verify(article(url=SECOND))[0], 'duplicate')
        self.assertEqual(verify(article(body='今日のお昼ご飯は焼き魚にしました。お店の感想です。' * 12))[0], 'excluded')


if __name__ == '__main__':
    unittest.main()
