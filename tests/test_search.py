"""Search metadata privacy and identity regressions."""
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from search_backfill import article_evidence
from search_index import BODY, MENTION, RELATED, SUBJECT, registry, observe


class SearchEvidence(unittest.TestCase):
    def setUp(self):
        self.reg = registry()
        self.article = {'title': '大運動会で少し泣いた理由', 'groups': ['櫻坂46'],
                        'url': 'https://note.com/writer/n/n123'}

    def test_full_title_and_alias_are_identified_without_cross_series_merging(self):
        doc = observe(self.article, self.reg, text='『そこ曲がったら、櫻坂？』を見て考えた。',
                      source='rss_summary')
        self.assertEqual(doc['e']['b']['sokosaku'][:2], [MENTION, BODY])
        self.assertNotIn('keyakake', doc['e']['b'])
        doc = observe(dict(self.article, title='新・乃木坂スター誕生！の感想'), self.reg)
        self.assertEqual(set(doc['e']['b']), {'nogi-star-new'})

    def test_subject_and_comparison_mentions_have_different_strengths(self):
        article = dict(self.article, title='るんちゃんのダンスを考察する')
        doc = observe(article, self.reg, text='比較対象として藤吉夏鈴も挙げる。',
                      headings=['山﨑天の表現'], source='page_body')
        self.assertEqual(doc['e']['p']['森田ひかる'][0], SUBJECT)
        self.assertEqual(doc['e']['p']['藤吉夏鈴'][0], MENTION)
        self.assertEqual(doc['e']['p']['山﨑天'][0], RELATED)

    def test_standalone_tag_and_heading_are_searchable_without_body(self):
        doc = observe(self.article, self.reg, tags=['運営方針'], headings=['番組制作の転機'])
        self.assertEqual(doc['t']['運営方針'], 4)
        self.assertEqual(doc['t']['番組制作'], 2)
        self.assertEqual(doc['src'], '')

    def test_nicknames_need_context(self):
        doc = observe(dict(self.article, groups=['日向坂46']), self.reg,
                      text='日向坂46を見て、おすしを食べる。天にも昇る。なお関係ありません。')
        self.assertFalse(doc['e'].get('p'))
        doc = observe(dict(self.article, groups=['乃木坂46']), self.reg,
                      text='乃木坂46のさくちゃんはどちらのメンバーですか。')
        self.assertFalse(doc['e'].get('p'))
        doc = observe(self.article, self.reg, text='櫻坂46の番組で森田哲矢が出演。')
        self.assertFalse(doc['e'].get('p'))

    def test_page_parser_uses_only_visible_article_text(self):
        head = ('<link rel="canonical" href="'+self.article['url']+'">'
                '<meta property="og:title" content="'+self.article['title']+'">')
        article = '<div id="note-body"><p>そこさくでの大運動会。</p></div>'
        html = head+article+'<script>日向坂で会いましょう</script><p>乃木坂工事中</p>'
        status, evidence = article_evidence(html.encode(), self.article, self.reg)
        self.assertEqual(status, 'page_body')
        self.assertEqual(set(evidence['e']['b']), {'sokosaku'})
        self.assertNotIn('での大運動会。', str(evidence))
        self.assertEqual(article_evidence((head+'<meta name="robots" content="nosnippet">'+article).encode(),
                                          self.article, self.reg), ('indexing_opt_out', None))
        self.assertEqual(article_evidence((head+'<div data-name="paywall">'+article+'</div>').encode(),
                                          self.article, self.reg), ('restricted', None))

    def test_search_matching_and_ranking_in_browser_module(self):
        subprocess.run(['node', str(Path(__file__).with_name('test_search.js'))], check=True)


if __name__ == '__main__':
    unittest.main()
