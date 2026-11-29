"""Read public archive listings and article metadata without keeping excerpts."""
import gzip
import html
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.robotparser
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

from collect import LIMIT, UA, canonical, date, safe_url


class PublicPages(urllib.request.HTTPRedirectHandler):
    def __init__(self, timeout=10):
        self.timeout = timeout
        self.robots = {}
        self.next_request = {}
        self.paused = set()
        self.opener = urllib.request.build_opener(self)

    def allowed(self, url):
        host = urllib.parse.urlsplit(url).netloc
        if host in self.paused:
            raise ValueError('この実行ではアクセス制限を受けたため再試行を延期')
        if host not in self.robots:
            parser = urllib.robotparser.RobotFileParser()
            try:
                parser.parse(self.request('https://' + host + '/robots.txt').decode().splitlines())
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                parser.parse([])
            self.robots[host] = parser
        if not self.robots[host].can_fetch(UA, url):
            raise ValueError('robots.txt により取得対象外')

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            raise ValueError('別のホストへの転送先は未確認')
        if urllib.parse.urlsplit(req.full_url).path == '/robots.txt':
            raise ValueError('robots.txt の転送先は未確認')
        safe_url(newurl)
        self.allowed(newurl)
        self.wait(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def wait(self, url):
        host = urllib.parse.urlsplit(url).netloc
        parser = self.robots.get(host)
        delay = max(1, parser.crawl_delay(UA) or 0) if parser else 1
        time.sleep(max(0, self.next_request.get(host, 0) - time.monotonic()))
        self.next_request[host] = time.monotonic() + delay

    def request(self, url):
        safe_url(url)
        self.wait(url)
        req = urllib.request.Request(url, headers={'User-Agent': UA})
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                data = response.read(LIMIT + 1)
        except urllib.error.HTTPError as error:
            if error.code in (429, 503) or error.headers.get('Retry-After'):
                self.paused.add(urllib.parse.urlsplit(url).netloc)
            raise
        if len(data) > LIMIT:
            raise ValueError('取得サイズ上限を超過')
        return data

    def __call__(self, url):
        self.allowed(url)
        return self.request(url)


def article_url(home, url):
    target = urllib.parse.urlsplit(canonical(url))
    origin = urllib.parse.urlsplit(home)
    if target.scheme != 'https' or target.netloc != origin.netloc:
        return None
    if origin.hostname == 'note.com':
        expected = re.escape(origin.path.rstrip('/')) + r'/n/n[a-zA-Z0-9]+/?'
        if not re.fullmatch(expected, target.path):
            return None
    elif origin.hostname.endswith('.blog.fc2.com'):
        if not re.fullmatch(r'/blog-entry-\d+\.html', target.path):
            return None
    elif not target.path.startswith(origin.path.rstrip('/') + '/entry/'):
        return None
    return target._replace(query='', fragment='').geturl().rstrip('/')


class HatenaArchive(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.url = url
        self.title = ''
        self.next_page = None
        self.saw_archive = False
        self.items = []
        self.item = None
        self.capture = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get('class', '').split()
        if tag == 'body' and 'page-archive' in classes:
            self.saw_archive = True
        if tag == 'title':
            self.capture = ('name', tag)
        if tag == 'section' and 'archive-entry' in classes:
            self.saw_archive = True
            self.item = {'url': '', 'title': '', 'text': '', 'published_at': None, 'tags': []}
        if tag == 'a' and 'rel' in attrs and 'next' in attrs['rel'].split() and 'test-pager-next' in classes:
            self.next_page = urllib.parse.urljoin(self.url, attrs['href'])
        if self.item is None:
            return
        if tag == 'a' and 'entry-title-link' in classes:
            self.item['url'] = urllib.parse.urljoin(self.url, attrs['href'])
            self.capture = ('title', tag)
        if tag == 'time' and self.item['published_at'] is None:
            value = attrs.get('datetime', '')
            self.item['published_at'] = value if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) else date(value)
        if tag == 'p' and 'entry-description' in classes:
            self.capture = ('text', tag)
        if tag == 'a' and 'archive-category-link' in classes:
            self.item['tags'].append('')
            self.capture = ('tag', tag)

    def handle_data(self, data):
        if not self.capture:
            return
        field, _ = self.capture
        if field == 'name':
            self.title += data
        elif field == 'tag':
            self.item['tags'][-1] += data
        else:
            self.item[field] += data

    def handle_endtag(self, tag):
        if self.capture and self.capture[1] == tag:
            self.capture = None
        if tag == 'section' and self.item is not None:
            self.item['title'] = self.item['title'].strip()
            self.item['text'] = self.item['text'].strip()
            self.items.append(self.item)
            self.item = None


def hatena_listing(data, url):
    parser = HatenaArchive(url)
    parser.feed(data.decode('utf-8'))
    if not parser.saw_archive or any(not item['url'] or not item['title'] for item in parser.items):
        raise ValueError('記事一覧の形式を確認できない')
    if parser.next_page:
        parsed = urllib.parse.urlsplit(parser.next_page)
        current = urllib.parse.urlsplit(url)
        if (parsed.scheme, parsed.netloc, parsed.path) != (current.scheme, current.netloc, current.path):
            raise ValueError('次ページが記事一覧から外れている')
    return parser.items, parser.next_page, parser.title.split(' - ', 1)[-1].strip()


class NoteArticle(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.url = None
        self.date = None
        self.structured = []
        self.headings = []
        self.in_heading = False
        self.script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'link' and attrs.get('rel') == 'canonical':
            self.url = attrs.get('href')
        if tag == 'meta':
            self.meta[attrs.get('property') or attrs.get('name')] = attrs.get('content', '')
        if tag == 'time' and not self.date:
            self.date = date(attrs.get('datetime'))
        if tag == 'h1':
            self.headings.append([])
            self.in_heading = True
        if tag == 'script' and attrs.get('type') == 'application/ld+json':
            self.script = True

    def handle_endtag(self, tag):
        if tag == 'h1':
            self.in_heading = False
        if tag == 'script':
            self.script = False

    def handle_data(self, data):
        if self.in_heading:
            self.headings[-1].append(data)
        if self.script:
            try:
                self.structured.append(json.loads(data))
            except ValueError:
                pass


def note_article(data, url):
    page = NoteArticle()
    page.feed(data.decode('utf-8'))
    if not page.url or canonical(page.url) != url or page.meta.get('og:type') != 'article':
        raise ValueError('元記事と同じ公開URLを確認できない')
    structured = next((x for x in page.structured if isinstance(x, dict) and x.get('headline')), {})
    title = structured.get('headline') or next((''.join(heading).strip() for heading in page.headings
                                                if ''.join(heading).strip()), '')
    if not title:
        raise ValueError('元記事の見出しを確認できない')
    return {'url': url, 'title': html.unescape(title),
            'published_at': date(structured.get('datePublished')) or page.date,
            'text': page.meta.get('og:description', ''), 'tags': []}


def note_listing(data, home):
    # The public page renders card metadata and indicates whether more cards exist.
    # Restrict extraction to cards whose link belongs to this specific author.
    raw = data.decode('utf-8')
    decoder = json.JSONDecoder()
    items = {}
    ended = False
    list_found = False
    name = ''
    for match in re.finditer(r'self\.__next_f\.push\(', raw):
        payload, _ = decoder.raw_decode(raw, match.end())
        if len(payload) != 2 or not isinstance(payload[1], str):
            continue
        fragment = payload[1]
        for mark in re.finditer(r'"pageInfo":\{"__typename":"PageInfo","hasNextPage":(true|false)', fragment):
            list_found = True
            ended = mark.group(1) == 'false'
        for mark in re.finditer(r'\{"__typename":"NoteListItem"', fragment):
            try:
                card, _ = decoder.raw_decode(fragment, mark.start())
            except ValueError:
                continue
            common, content = card.get('common'), card.get('openContents')
            if not isinstance(common, dict) or not isinstance(content, dict):
                continue
            link = common.get('link')
            if not isinstance(link, dict) or not link.get('absoluteUrl'):
                continue
            url = article_url(home, link['absoluteUrl'])
            title = content.get('title')
            if not url or not title or title.startswith('$'):
                continue
            creator = card.get('creator')
            if isinstance(creator, dict) and creator.get('displayName'):
                name = creator['displayName']
            summary = content.get('summary')
            text = summary if isinstance(summary, str) and not summary.startswith('$') else ''
            items[url] = {'url': url, 'title': title, 'published_at': date(common.get('publishedAt')),
                          'text': text, 'tags': []}
    if not list_found and not items:
        raise ValueError('公開記事一覧の形式を確認できない')
    visible = {article_url(home, link) for link in re.findall(r'href="(https://note\.com/[^"/]+/n/n[a-z0-9]+)"', raw)}
    unparsed = (visible - {None}) - items.keys()
    return list(items.values()), list_found and ended and not unparsed, name


def sitemap_locations(data, expected):
    if data.startswith(b'\x1f\x8b'):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(24_000_001)
    if len(data) > 24_000_000 or b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise ValueError('サイトマップの形式またはサイズが想定外')
    root = ET.fromstring(data)
    if root.tag.split('}')[-1] != expected:
        raise ValueError('サイトマップの種別が想定外')
    return [node.text for node in root.iter() if node.tag.split('}')[-1] == 'loc' and node.text]


class Fc2Archive(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self.next_page = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'link' and attrs.get('rel') == 'next':
            self.next_page = attrs.get('href')

    def handle_comment(self, data):
        if '<rdf:RDF' not in data:
            return
        match = re.search(r'<rdf:Description\s+([^>]+)>', data)
        if not match:
            return
        fields = {key: html.unescape(value) for key, value in
                  re.findall(r'dc:([a-z]+)="([^"]*)"', match.group(1))}
        if fields.get('identifier') and fields.get('title'):
            self.items.append({'url': fields['identifier'], 'title': fields['title'],
                               'published_at': date(fields.get('date')),
                               'text': fields.get('description', '')[:1800], 'tags': [fields.get('subject', '')]})


def fc2_listing(data, url):
    parser = Fc2Archive()
    parser.feed(data.decode('utf-8'))
    if not parser.items:
        raise ValueError('FC2の公開一覧で記事情報が見つからない')
    following = urllib.parse.urljoin(url, parser.next_page) if parser.next_page else None
    if following:
        current = urllib.parse.urlsplit(url)
        target = urllib.parse.urlsplit(following)
        series = re.match(r'/blog-category-\d+', current.path)[0]
        if ((target.scheme, target.netloc) != (current.scheme, current.netloc) or
                not re.fullmatch(re.escape(series) + r'(?:-\d+)?\.html', target.path)):
            raise ValueError('次ページがFC2の対象カテゴリーから外れている')
    return parser.items, following
