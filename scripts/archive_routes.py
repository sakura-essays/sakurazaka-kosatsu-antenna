"""Public archive routes adapted from the idol antenna's registered-writer crawler."""
import re
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from archive_pages import article_url, fc2_listing, hatena_listing, note_listing, sitemap_locations
from article_page import Page
from collect import canonical, source_owns_article
from person_pages import publication_key

MAP = re.compile(r'/(?:[^/]*sitemap[^/]*\.xml(?:\.gz)?|sitemaps?/[^/]+\.xml(?:\.gz)?)$', re.I)
LIST = re.compile(
    r'/(?:archive(?:/(?:category/[^/]+|\d{4}(?:/\d{1,2}){0,2}))?|archives/(?:\d{4}-\d{1,2}|cat_\d+)\.html'
    r'|category/[^/]+|author/[^/]+|page/\d+|articles|entrylist(?:-\d+)?\.html|page-\d+\.html'
    r'|(?:archive|theme)-\d+(?:-\d+)?\.html'
    r'|blog-(?:date|category)-\d+(?:-\d+)?\.html|\d{4}/\d{1,2}/?(?:index\.html)?)/*$', re.I)
ARTICLE = re.compile(r'/entry(?:/[^/]+|[-/]\d+\.html)|/blog-entry-\d+\.html$|/archives/\d+\.html$|'
                     r'/\d{4}/\d{1,2}/[^/]+|/(?:blog|post|posts|articles?|column|journal|story|review)/[^/]+|'
                     r'/article/\d+\.html$', re.I)
MAGAZINE = re.compile(r'/m/m[a-z0-9]+/?$', re.I)
PAGES = {'page', 'paged', 'updated-max', 'max-results', 'start-index', 'offset', 'cursor', 'p'}
NON_ARTICLES = {'about', 'contact', 'privacy', 'terms', 'profile', 'search', 'feed', 'index', 'index.html',
                'archive', 'tag', 'category', 'wp-admin', 'wp-login.php'}


def name_key(value):
    return re.sub(r'\s+', '', unquote(value)).casefold()


def same_site(url, source):
    target, home = urlsplit(url), urlsplit(source['url'])
    return target.scheme == 'https' and target.hostname == home.hostname and target.port in (None, 443)


def article_key(url):
    return publication_key(canonical(url))


def owns(url, source):
    if not same_site(url, source):
        return False
    home, target = urlsplit(source['url']), urlsplit(url)
    if source.get('publisher_hosts'):
        # The author listing and the verified byline jointly establish ownership.
        return True
    return (source_owns_article(home, target)
            and (not home.path.strip('/') or target.path.startswith(home.path.rstrip('/') + '/')))


def recognizable(url, source, *, indexed=False):
    if not owns(url, source):
        return False
    parts = urlsplit(url)
    path = parts.path.rstrip('/')
    if not path or path == urlsplit(source['url']).path.rstrip('/') or MAP.search(path) or LIST.search(path):
        return False
    if any(segment.lower() in NON_ARTICLES for segment in path.strip('/').split('/')):
        return False
    if source['platform'] in ('note', 'はてなブログ', 'FC2ブログ'):
        return bool(article_url(source['url'], url))
    if source['platform'] == 'Amebaブログ':
        return bool(re.search(r'/entry-\d+\.html$', path))
    if ARTICLE.search(path) or parse_qs(parts.query).get('p', [''])[0].isdigit():
        return True
    if source.get('publisher_hosts'):
        return bool(re.search(r'/(?:post-\d+|[^/]+)\.html$', path))
    return bool(indexed or re.search(r'/[^/]+\.(?:html?|aspx)$', path, re.I))


def seeds(source):
    home = source['url'].rstrip('/')
    platform = source['platform']
    site = urlsplit(home)._replace(path='', query='', fragment='').geturl()
    if platform == 'note':
        roots = [home + '/all']
    elif platform == 'はてなブログ':
        roots = [home + '/archive', site + '/sitemap.xml']
    elif platform == 'Amebaブログ':
        roots = [home + '/entrylist.html', home]
    elif source.get('publisher_hosts'):
        roots = [home]
    else:
        roots = [home, site + '/sitemap.xml']
        if platform == 'WordPress':
            roots.append(site + '/wp-sitemap.xml')
    explicit = [*source.get('archive_urls', []), source.get('archive_url')]
    return list(dict.fromkeys(url for url in [*explicit, *roots] if url and same_site(url, source)))


class ListingPage(Page):
    def __init__(self, url, data):
        self.next_links = []
        super().__init__(url, data)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        a = dict(attrs)
        marker = ' '.join((a.get('id') or '', a.get('class') or ''))
        if (tag in ('a', 'link') and a.get('href') and
                ('next' in (a.get('rel') or '').lower().split() or
                 re.search(r'pager-next|blog-pager-older-link|next-page|pagination-next', marker))):
            self.next_links.append(urljoin(self.url, a['href']))


def site_links(links, source):
    for value in links:
        try:
            url = canonical(value)
            if same_site(url, source):
                yield url
        except ValueError:
            continue


def listing(source, url, data):
    if MAP.search(urlsplit(url).path):
        try:
            links = sitemap_locations(data, 'sitemapindex')
        except ValueError:
            links = sitemap_locations(data, 'urlset')
            return ([{'url': u} for u in site_links(links, source) if recognizable(u, source, indexed=True)], [], False)
        return [], [u for u in site_links(links, source) if MAP.search(urlsplit(u).path)], False

    page = ListingPage(url, data)
    published_links = list(dict.fromkeys(site_links((link for link, _ in page.links), source)))
    next_links = list(site_links(page.next_links, source))
    path = urlsplit(url).path.rstrip('/')
    platform = source['platform']
    details = []
    limited = False
    if platform == 'note':
        details, ended, _ = note_listing(data, source['url'])
        root = urlsplit(source['url']).path.rstrip('/')
        next_links = [u for u in next_links if urlsplit(u).path.rstrip('/') == path]
        pagination = [u for u in published_links if urlsplit(u).path.rstrip('/') == path
                      and parse_qs(urlsplit(u).query).keys() & PAGES]
        columns = [u for u in published_links if MAGAZINE.search(urlsplit(u).path)
                   and urlsplit(u).path.startswith(root + '/m/')]
        limited = not ended and not (next_links or pagination)
        next_links.extend([*pagination, *columns])
    elif platform == 'はてなブログ' and path.endswith('/archive'):
        try:
            details, following, _ = hatena_listing(data, url)
            if following:
                next_links.append(following)
        except ValueError:
            pass
    elif platform == 'FC2ブログ' and re.search(r'/blog-category-\d+', path):
        try:
            details, following = fc2_listing(data, url)
            if following:
                next_links.append(following)
        except ValueError:
            pass

    items = {u: {'url': u} for u in published_links if recognizable(u, source)}
    items.update((item['url'], item) for item in details)
    bulletin = bool(source.get('publisher_hosts'))
    for link in published_links:
        parts = urlsplit(link)
        target_path = parts.path.rstrip('/')
        scoped = target_path == path or target_path.startswith(path + '/')
        if (target_path == path and parse_qs(parts.query).keys() & PAGES
                or (platform != 'note' and (not bulletin or scoped)
                    and (LIST.search(parts.path) or MAP.search(parts.path)))):
            next_links.append(link)
    if bulletin:
        next_links = [u for u in next_links if urlsplit(u).path.rstrip('/') == path
                      or urlsplit(u).path.rstrip('/').startswith(path + '/')]
    following = [u for u in dict.fromkeys(next_links)
                 if u != url and not recognizable(u, source)
                 and (platform != 'Amebaブログ' or owns(u, source))]
    if not (items or following or platform == 'note' and not limited):
        raise ValueError('公開一覧に記事または次のページを確認できない')
    return list(items.values()), following, limited
