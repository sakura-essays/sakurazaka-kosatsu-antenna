"""Build search evidence without retaining feed text, excerpts or HTML."""
from collections import Counter, defaultdict
from functools import lru_cache
import gzip
import json
import re
import unicodedata

from collect import ROOT, read, reviewed_title_matches
from person_pages import title_subjects

# Evidence sources are retained independently of the strength of the association.
TITLE, HEADING, TAG, BODY, META = 1, 2, 4, 8, 16
MENTION, RELATED, SUBJECT = 1, 2, 3
TEXT_SOURCES = ('rss_body', 'rss_summary', 'page_body', 'page_description', 'archive_summary')
KANA = str.maketrans({chr(i): chr(i - 96) for i in range(0x30A1, 0x30F7)})
PUNCT = re.compile(r"""[\s\u3000、,。.!?？！・「」『』【】（）()［］\[\]〈〉《》：:【】"'“”‘’#]+""")
WORDS = re.compile(r'[一-龯々]{2,8}|[ァ-ヺー]{3,14}|[A-Za-z][A-Za-z0-9]{2,18}')
GENERIC = {'自分', '今回', '番組', '写真', '内容', '本当', '最後', '最初', '次回',
           '個人', '様子', '感じ', '紹介', 'コチラ', 'メンバー', 'アイドル', 'コメント',
           'オススメ', 'ポイント', 'ブログ', 'タイトル', 'リンク', 'ツイッター',
           'twitter', 'https', 'www', 'html', 'note', 'com'}
GROUP_MARKERS = {
    '櫻坂46': ('櫻坂', '欅坂', 'buddies'),
    '乃木坂46': ('乃木坂', '乃木中'),
    '日向坂46': ('日向坂', 'けやき坂', 'おひさま', 'ひなあい'),
    'AKB48': ('akb48', 'akb'),
    '吉本坂46': ('吉本坂', 'yoshimotozaka'),
}
SENTENCE = re.compile(r'[。！？!?\n]+')
SURNAMES = {'藤吉','森田','山﨑','山崎','五百城','賀喜','正源司','小坂','金村','丹生','的野','大園','平手','長濱','菅井'}
ALIAS_ACTIVITY = re.compile(r'ちゃん|推し|出演|選抜|ブログ|卒業|センター|ダンス|表現|ミーグリ|歌声|加入')


def key(text):
    return PUNCT.sub('', unicodedata.normalize('NFKC', str(text)).lower().translate(KANA))


def pattern(terms):
    pieces = []
    for term in sorted(terms, key=lambda item: (-len(item), item)):
        escaped = re.escape(term)
        pieces.append(r'(?<![a-z0-9])' + escaped + r'(?![a-z0-9])' if term.isascii() else escaped)
    return re.compile('|'.join(pieces) if pieces else r'(?!)')


def search_roster(rules, root):
    supplemental = read(root / 'config/search-people.json', {}).get('supplemental', {})
    groups = {name: dict(row) for name, row in rules.get('group_rules', {}).items()}
    for group, row in supplemental.items():
        group_rules = groups.setdefault(group, {})
        group_rules['members'] = list(dict.fromkeys([*group_rules.get('members', []), *row['names']]))
    return {**rules, 'group_rules': groups}


def read_archive(root):
    path = root / 'state/search-archive.json.gz'
    return json.loads(gzip.decompress(path.read_bytes())) if path.exists() else {}


def write_archive(root, rows):
    path = root / 'state/search-archive.json.gz'
    temp = path.with_suffix('.tmp')
    temp.write_bytes(gzip.compress(json.dumps(rows, ensure_ascii=False, separators=(',', ':'),
                                              sort_keys=True).encode('utf-8'), mtime=0))
    temp.replace(path)


class Registry:
    def __init__(self, rules, root=ROOT):
        config = read(root / 'config/search-people.json', {})
        self.programs = read(root / 'config/search-programs.json', [])
        self.topics = read(root / 'config/search-topics.json', {})
        self.aliases = config.get('aliases', {})
        rules = search_roster(rules, root)
        self.query_only = {key(term) for term in config.get('queryOnly', [])}
        self.context_required = {key(term) for term in config.get('contextRequired', [])}
        groups = defaultdict(set)
        for group, group_rules in rules.get('group_rules', {}).items():
            for person in group_rules.get('members', []):
                groups[person].add(group)
        for person in rules.get('members', []):
            groups[person].add('櫻坂46')
        self.external = set(config.get('external', []))
        for person in self.external:
            groups[person].update({'AKB48'} if person == '前田敦子' else set())
        self.groups = dict(groups)
        self.people_terms = defaultdict(dict)
        for person in groups:
            self.people_terms[key(person)][person] = True
            for alias in rules.get('member_name_variants', {}).get(person, []):
                self.people_terms[key(alias)][person] = True
            for alias in self.aliases.get(person, []):
                spelling = key(alias)
                self.people_terms[spelling].setdefault(person, alias.isascii() or spelling == key(person))
        self.people_pattern = pattern(self.people_terms.keys() - self.query_only | (self.context_required & self.query_only))
        self.program_terms = {}
        for row in self.programs:
            for name in [row['name'], *row['aliases']]:
                spelling = key(name)
                if spelling in self.program_terms and self.program_terms[spelling] != row['id']:
                    raise ValueError('Program aliases overlap: ' + name)
                self.program_terms[spelling] = row['id']
        self.program_pattern = pattern(self.program_terms)
        self.program_groups = {row['id']: row['group'] for row in self.programs}
        self.topic_terms = defaultdict(set)
        for topic, aliases in self.topics.items():
            for term in [topic, *aliases]:
                self.topic_terms[key(term)].add(topic)
        self.topic_pattern = pattern(self.topic_terms)
        self.song_terms = {}
        for song in sorted(set(rules.get('songs', [])) | {
            song for row in rules.get('group_rules', {}).values() for song in row.get('songs', [])
        }):
            spelling = key(song)
            if len(spelling) >= 4 and not spelling.isascii():
                self.song_terms[spelling] = song
        self.song_pattern = pattern(self.song_terms)

    def entities(self, value, article_groups, source):
        text = key(value)
        programs = {self.program_terms[m[0]] for m in self.program_pattern.finditer(text)}
        matches = list(self.people_pattern.finditer(text))
        direct = {person for match in matches for person, strong in self.people_terms[match[0]].items() if strong}
        direct = {person for person in direct if self.groups[person] != {'吉本坂46'}
                  or '吉本坂46' in article_groups or '吉本坂' in text}
        result = {person: (True, '') for person in direct}
        if not matches:
            return result, programs
        for match in matches:
            spelling = match[0]
            options = self.people_terms[spelling]
            if spelling in SURNAMES and re.match(r'[一-龯々]', text[match.end():]):
                continue
            if any(options.values()):
                continue
            close = text[max(0, match.start() - 50):match.end() + 50]
            nearby_groups = {group for group, markers in GROUP_MARKERS.items()
                             if any(marker in close for marker in markers)}
            nearby_groups.update(self.program_groups[self.program_terms[m[0]]]
                                 for m in self.program_pattern.finditer(close))
            nearby_groups.update(group for other in matches
                                 if other != match and abs(other.start() - match.start()) < 50
                                 for person, strong in self.people_terms[other[0]].items() if strong
                                 for group in self.groups[person])
            # Mere article membership cannot turn an ordinary noun into a person.
            candidate_groups = nearby_groups or set(article_groups)
            possible = [person for person in options if self.groups[person] & candidate_groups]
            if len(possible) > 1:
                possible = [person for person in possible if person in direct]
            if len(possible) != 1:
                continue
            person = possible[0]
            if spelling == key('おすし'):
                activity = re.search(r'おすし(?:ちゃん|の(?:ダンス|表現|ブログ|歌声|写真集|ミーグリ)|が(?:出演|卒業))', close)
                if person not in direct and not (nearby_groups and activity):
                    continue
            if (len(options) > 1 or spelling in self.context_required) and person not in direct:
                if not (nearby_groups and (ALIAS_ACTIVITY.search(close) or source == TAG)):
                    continue
            # Do not promote a nickname embedded in a longer expression, such as かっきーり.
            if re.match(r'[ぁ-ゖー]', text[match.end():]) and not re.match(
                    r'(?:ちゃん|さん|くん|という|について|とは|より|まで|だけ|らし|たち|[のはがをにへもとでや、])',
                    text[match.end():]):
                continue
            result[person] = max(result.get(person, (False, '')), (False, spelling))
        return result, programs

    def topics_in(self, text):
        return {topic for m in self.topic_pattern.finditer(key(text)) for topic in self.topic_terms[m[0]]}

    def songs_in(self, text):
        return {self.song_terms[m[0]] for m in self.song_pattern.finditer(key(text))}


@lru_cache(maxsize=1)
def registry(root=ROOT):
    return Registry(read(root / 'config/rules.json', {}), root)


def observe(article, registry, *, text='', tags=(), headings=(), source=''):
    """Derive a deliberately small, unordered set of signals from public observations."""
    groups = article.get('groups', ())
    entity_map = defaultdict(lambda: defaultdict(lambda: [0, 0, False]))
    topic_map = defaultdict(int)
    token_counts = Counter()
    token_flags = defaultdict(int)
    body_programs = defaultdict(set)
    intro_programs = registry.entities(text[:320], groups, BODY)[1] if text else set()
    for flag, texts in ((TITLE, [article['title']]), (HEADING, list(headings)[:16]),
                        (TAG, list(tags)[:24]), (BODY, SENTENCE.split(text[:14_000]))):
        for value in texts:
            if not value:
                continue
            people, programs = registry.entities(value, groups, flag)
            for person, (strong, alias) in people.items():
                row = entity_map['p'][person]
                row[1] |= flag
                row[2] |= not strong
                if flag == TITLE:
                    subject = title_subjects(value, {person: [person, alias]}, key)
                    row[0] = max(row[0], SUBJECT if subject else RELATED)
                else:
                    row[0] = max(row[0], RELATED if flag & (HEADING | TAG) else MENTION)
            for program in programs:
                if flag == BODY:
                    body_programs[program].add(key(value))
                row = entity_map['b'][program]
                row[1] |= flag
                row[0] = max(row[0], SUBJECT if flag == TITLE and len(programs) == 1
                             else RELATED if flag != BODY else MENTION)
            for song in registry.songs_in(value) if flag != BODY else ():
                row = entity_map['s'][song]
                row[1] |= flag
                row[0] = max(row[0], SUBJECT if flag == TITLE else RELATED)
            for topic in registry.topics_in(value):
                topic_map[topic] |= flag
            if flag in (TAG, HEADING) or flag == BODY and len(text) >= 120:
                tags_and_headings = flag != BODY
                for match in WORDS.finditer(unicodedata.normalize('NFKC', value)):
                    term = match[0]
                    if term in GENERIC or (term.isascii() and not tags_and_headings and len(term) < 5):
                        continue
                    token_counts[term] += 2 if tags_and_headings else 1
                    token_flags[term] |= flag
    for program in intro_programs:
        if len(body_programs[program]) >= 2:
            entity_map['b'][program][0] = max(entity_map['b'][program][0], RELATED)
    for term in sorted(token_counts, key=lambda term: (-token_counts[term], -len(term), term))[:22]:
        if token_counts[term] >= 2:
            topic_map[term] = topic_map.get(term, 0) | token_flags[term]
    return {
        'e': {kind: {name: info for name, info in sorted(records.items())}
              for kind, records in sorted(entity_map.items()) if records},
        't': dict(sorted(topic_map.items())),
        'src': source if text and source in TEXT_SOURCES else '',
        **({'tags': True} if any(tags) else {}),
        **({'headings': True} if any(headings) else {}),
    }


def feed_evidence(row, item, previous, root):
    if row['status'] != 'published':
        return None
    text, tags = item['text'], item.get('tags', ())
    if not text and not tags:
        return previous.get('search_evidence')
    return observe(row, registry(root), text=text, tags=tags,
                   source=item.get('search_source', 'archive_summary'))


def merge_evidence(target, other):
    if not other:
        return
    for kind, records in other['e'].items():
        dest = target['e'].setdefault(kind, {})
        for name, (level, flags, alias) in records.items():
            old = dest.get(name, (0, 0, False))
            dest[name] = [max(old[0], level), old[1] | flags, old[2] or alias]
    for word, mask in other['t'].items():
        target['t'][word] = target['t'].get(word, 0) | mask


def build_index(articles, people, rules, historic, root, overrides=None):
    reg = Registry(rules, root)
    names = {row['id']: row for row in people}
    by_name = defaultdict(list)
    for row in people:
        by_name[row['name']].append(row)
        row['search_aliases'] = reg.aliases.get(row['name'], [])
    docs = {}
    overrides = overrides or {}
    reviews = read(root / 'config/search-review.json', {})
    stats = Counter()
    for article in articles:
        evidence = article.pop('search_evidence', None)
        page = historic.get(article['id'], {})
        if page.get('title') != article['title']:
            page = {}
        archived = page.get('evidence')
        if page.get('status') in ('indexing_opt_out', 'restricted', 'gone'):
            evidence = archived = None
        stats['articles'] += 1
        for item in (evidence, archived):
            if item and item['src']:
                stats[item['src']] += 1
        if any(item and item['src'] for item in (evidence, archived)):
            stats['text_available'] += 1
        if any(item and item['src'] in ('rss_body', 'page_body') for item in (evidence, archived)):
            stats['body_available'] += 1
        doc = observe(article, reg)
        merge_evidence(doc, evidence)
        merge_evidence(doc, archived)
        review = reviews.get(article['url'], {})
        if review.get('title') == article['title']:
            for program in review.get('programs', []):
                doc['e'].get('b', {}).pop(program, None)
            for term in review.get('terms', []):
                doc['t'].pop(term, None)
        matches = doc['e'].setdefault('p', {})
        previous_subjects = set(article['person_ids'])
        subject_names = {names[ident]['name'] for ident in previous_subjects}
        editorial = overrides.get(article['url'], {})
        confirmed_subjects = 'members' in editorial and reviewed_title_matches(editorial.get('reviewed_title'), article['title'])
        if confirmed_subjects:
            for name, info in matches.items():
                if name not in subject_names and info[0] == SUBJECT:
                    info[0] = RELATED
        for name in article.get('members', ()):
            if name not in matches and name in reg.groups:
                matches[name] = [MENTION, META, False]
        for ident in previous_subjects:
            row = matches.setdefault(names[ident]['name'], [MENTION, META, False])
            row[0] = SUBJECT
            row[1] |= META
        for name, (level, flags, _) in matches.items():
            candidates = by_name[name]
            if len(candidates) > 1:
                candidates = [row for row in candidates if row['groups'].keys() & set(article['groups'])]
            # Only a title-level subject enters the editorial lists. Weaker indexed
            # associations remain discoverable through the person page's search link.
            if level == SUBJECT and flags & TITLE and len(candidates) == 1:
                previous_subjects.add(candidates[0]['id'])
        if set(article['person_ids']) != previous_subjects:
            stats['new_subject_articles'] += 1
        article['person_ids'] = sorted(previous_subjects)
        songs = doc['e'].setdefault('s', {})
        for song in article.get('songs', ()):
            songs.setdefault(song, [MENTION, META, False])
        if any(person not in article['members'] and person not in
               {names[ident]['name'] for ident in article['person_ids']} for person in matches):
            stats['new_people_articles'] += 1
        if doc['e'].get('b'):
            stats['program_articles'] += 1
            if all(not row[1] & TITLE for row in doc['e']['b'].values()):
                stats['program_articles_without_title'] += 1
        doc['e'] = {kind: rows for kind, rows in doc['e'].items() if rows}
        sources = [x['src'] for x in (evidence, archived) if x and x['src']]
        # Only derived terms and source labels leave the build; no tags or excerpts are copied verbatim.
        if doc['e'] or doc['t']:
            docs[article['id']] = [doc['e'], doc['t'], sources]
    people_rows = {}
    for name in reg.groups:
        aliases = sorted({term for term, candidates in reg.people_terms.items()
                          if name in candidates and term != key(name)})
        people_rows[name] = [aliases, [row['id'] for row in by_name[name]]]
        stats['person_aliases'] += len(aliases)
    stats['people'] = len(people_rows)
    stats['programs'] = len(reg.programs)
    stats['program_aliases'] = sum(len(row['aliases']) for row in reg.programs)
    print('Search index:', json.dumps(stats, ensure_ascii=False, sort_keys=True))
    return {'version': 1, 'people': people_rows, 'programs': reg.programs, 'topics': reg.topics,
            'docs': docs, 'stats': stats}
