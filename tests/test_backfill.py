import datetime as dt
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
from archive_pages import article_url, hatena_listing, note_article, sitemap_locations
from backfill import BudgetExhausted, qualification, run, writer_report
from collect import ROOT, read, write


NOW = dt.datetime(2026, 11, 29, tzinfo=dt.timezone.utc)
HOME = 'https://example.hatenablog.com'
SOURCE = {'id': 'example', 'url': HOME, 'name': '考察ブログ', 'feed': HOME + '/rss',
          'platform': 'はてなブログ', 'enabled': True}


def page(slug, day, title, following=''):
    return f'''<title>記事一覧 - 考察ブログ</title><body class="page-archive">
        <section class="archive-entry"><time datetime="{day}"></time>
        <a class="entry-title-link" href="/entry/{slug}">{title}</a>
        <p class="entry-description">日向坂46のライブを見た感想です。</p></section>{following}</body>'''.encode()


class ArchiveTests(unittest.TestCase):
    def test_archive_next_link_and_original_date(self):
        next_link = '<a rel="next" class="test-pager-next" href="?page=2">次へ</a>'
        rows, following, name = hatena_listing(page('first', '2024-01-09', '日向坂46のライブ感想', next_link),
                                               HOME + '/archive')
        self.assertEqual(following, HOME + '/archive?page=2')
        self.assertEqual(rows[0]['published_at'], '2024-01-09')
        self.assertEqual(name, SOURCE['name'])
        self.assertIsNone(article_url(HOME, 'https://other.hatenablog.com/entry/copied'))
        self.assertEqual(article_url(HOME, HOME + '/entry/first?utm_source=x'), HOME + '/entry/first')

    def test_resume_keeps_dates_and_obeys_moderation(self):
        next_link = '<a rel="next" class="test-pager-next" href="?page=2">次へ</a>'
        rules = read(ROOT / 'config/rules.json', {})
        records = {}
        overrides = {'blocked_urls': [HOME + '/entry/blocked']}
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            write(root / 'config/archive_sources.json', {})
            def first(url):
                if url == HOME + '/archive':
                    return page('first', '2024-01-09', '日向坂46のライブ感想', next_link)
                raise BudgetExhausted
            source_list = [SOURCE.copy()]
            summary = run(root, records, source_list, rules, overrides, NOW, set(), first)
            self.assertEqual(summary['example']['archive_status'], 'more_pages')
            self.assertIsNone(summary['example']['coverage_percent'])
            self.assertIsNone(summary['example']['confirmed_subset_coverage_percent'])
            def second(url):
                if url == HOME + '/archive?page=2':
                    return page('blocked', '2019-01-09', '日向坂46のライブ感想')
                raise BudgetExhausted
            summary = run(root, records, source_list, rules, overrides, NOW, set(), second)
            self.assertEqual(set(records), {HOME + '/entry/first'})
            self.assertEqual(records[HOME + '/entry/first']['published_at'], '2024-01-09')
            self.assertEqual(summary['example']['coverage_percent'], 100)

    def test_archive_summary_updates_search_without_republishing_existing_article(self):
        url = HOME + '/entry/first'
        title = '日向坂46のライブ感想'
        original = {'id': 'known', 'url': url, 'author_id': SOURCE['id'], 'title': title,
                    'status': 'published', 'published_at': '2024-01-09', 'groups': ['日向坂46']}
        records = {url: original.copy()}
        collected = set()
        rules = read(ROOT / 'config/rules.json', {})
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            write(root / 'config/archive_sources.json', {})
            run(root, records, [SOURCE.copy()], rules, {}, NOW, collected,
                lambda url: page('first', '2024-01-09', title))
        self.assertEqual(records[url].pop('search_evidence')['src'], 'archive_summary')
        self.assertEqual(records[url], original)
        self.assertFalse(collected)

    def test_known_missing_is_distinct_from_unresolved(self):
        current = [{'url': HOME + '/entry/posted', 'status': 'published', 'published_at': '2020-01-01'}]
        findings = [{'url': HOME + '/entry/confirmed', 'status': 'published', 'published_at': '2020-02-01'},
                    {'url': HOME + '/entry/unknown', 'status': 'retry', 'decision_code': 'date'}]
        result = writer_report(SOURCE, current, findings, {'checked_at': '2026-01-01', 'listing_end': True})
        self.assertEqual(result['coverage_percent'], None)
        self.assertEqual(result['confirmed_subset_coverage_percent'], 50)
        self.assertEqual(result['missing_confirmed'], 1)
        self.assertEqual(result['unresolved_reasons'], {'date': 1})

    def test_calendar_qualification_requires_continuity(self):
        dates = ['2024-01-31', '2024-02-29', '2024-04-30']
        self.assertEqual(qualification(dates)[0], ['mid_term'])
        self.assertEqual(qualification([dates[0], '2026-04-30'])[0], [])

    def test_note_title_excludes_social_preview_author_suffix(self):
        url = 'https://note.com/example/n/n0123456789ab'
        document = f'''<link rel="canonical" href="{url}"><meta property="og:type" content="article">
            <meta property="og:title" content="表現を聴く｜歌の記憶｜筆者">
            <main><h1>表現を聴く<span>｜歌の記憶</span></h1>
            <time datetime="2024-02-21T22:07:01+09:00"></time></main>'''.encode()
        row = note_article(document, url)
        self.assertEqual(row['title'], '表現を聴く｜歌の記憶')
        self.assertEqual(row['published_at'], '2024-02-21T13:07:01+00:00')

    def test_rejects_unexpected_sitemap_formats(self):
        with self.assertRaises(ValueError):
            sitemap_locations(b'<html/>', 'urlset')
        with self.assertRaises(ValueError):
            sitemap_locations(b'<!DOCTYPE x><urlset/>', 'urlset')
