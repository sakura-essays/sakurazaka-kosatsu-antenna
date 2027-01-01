"""Article eligibility from public feed signals and prior publication metadata."""
from collections import Counter, defaultdict
import datetime as dt
import re
import unicodedata

from collect import CREATOR_CATEGORY, GROUP_ORDER, creator_focus, member_terms, norm, reviewed_title_matches

REVIEW_WINDOW = dt.timedelta(hours=72)
TOPIC = re.compile(
    r'考察|感想|印象|見立て|振り返|参戦|レポ|批評|レビュー|分析|解説|について|のこと|'
    r'読み解|観た|聴いた|見た|行ってきた|が好き|を好き|思っ|感じた|楽し|面白|'
    r'なぜ|理由|どう|という話|なった話|してほしい|おめでとう|ありがとう|最高|'
    r'自分なり|メモ|気づ|推して|必要な|考え|を読む|所感|ひとこと|空耳|思い出|推し活|'
    r'を語らせて|好き曲|名前が入って(?:い)?る曲|ファンとして|のか(?:[?。!]|$)'
)
ACTIVITY = re.compile(
    r'ライブ|ツアー|アニラ|バスラ|公演|卒業|加入|選抜|センター|セトリ|振付|'
    r'紅白(?:歌合戦)?|歌謡祭|歌番組|歌唱|踊(?:る|った|り)|'
    r'歌詞|楽曲|アルバム|曲評|パフォーマンス|ダンス|衣装|冠番組|個人pv|フォーメーション|サイン会|'
    r'期生|ミーグリ|ミート[＆&]グリート|配信視聴|写真集|出演|キャプテン|選曲|'
    r'シングル|全ツ|\d+(?:st|nd|rd|th)sg|写真展|結成|トーク会|トークショー|talkを|\d+人のプリンシパル|'
    r'握手会|登壇|凱旋|目撃証言|ひらがなくりすます|ひなくり\d{4}|'
    r'mv(?![a-z])|(?<![a-z])live(?![a-z])'
)
FAN_CONTEXT = re.compile(
    r'リアルミーグリ|アンダーライブ|アンダラ|選抜発表|backs(?:live)?|'
    r'新参者live|卒セレ|バスラ|アニラ|ひな誕祭|お見立て会|推しメン'
)
NOTICE = re.compile(
    r'みんフォト.{0,8}登録|登録用投稿|pr案件|[【\[](?:pr|広告)[】\]]|アフィリエイト(?:広告|リンク)|'
    r'商品紹介|クーポンコード|チケット(?:譲ります|お譲り|求む)|拡散希望.{0,15}販売|'
    r'公式.{0,12}(?:抜粋集|転載)|購入方法.{0,18}(?:特典|まとめ)'
)
INCIDENTAL = re.compile(r'一例として|話が中心|本題ではない|関係ありません|の名前を挙げただけ|'
    r'(?:楽曲|アイドル|坂道).{0,8}の話(?:じゃ|では)ない|名前に少し触れ|関連記事の紹介')
REFERENCE_LIST = re.compile(r'スタッフクレジット|情報整理|日替わり要素|情報一覧|データ一覧|身長.{0,12}血液型|インタビュー動画$')
ANNOUNCEMENT = re.compile(r'お知らせ|発売開始|情報まとめ|企画告知|速報|(?:発売|開催|出演)決定')
ACCOUNT_UPDATE = re.compile(r'note(?:開設|開始).{0,8}周年')
MENTION_ONLY = re.compile(
    r'今回.{0,40}について書|前回.{0,32}について書|書く予定|ランキング参加中|'
    r'思いを馳せ|きっかけに.{0,20}(?:旅行|遠征)|ついでに|時間があったので'
)
OTHER_TOPIC = re.compile(r'お昼ご飯|今日の献立|電車通勤|セブンカフェ|日々の暮らし|ドラゴンクエストからのお知らせ')
SENSITIVE = re.compile(r'私生活.{0,18}(?:疑惑|裏付け)|事件と本人の心情|メンバーの過去をめぐる示唆')
GOSSIP = re.compile(r'熱愛報道|文春スクープ|(?:密会|交際|熱愛).{0,12}(?:疑惑|リーク)|例の件.{0,20}(?:握り[ツつ][ブぶ]し|隠蔽)')
CURRENT_HOLD = re.compile(r'掲載停止|削除依頼|権利(?:侵害|関係)|プライバシー|管理者確認待ち')
FICTION_CRITIQUE = re.compile(r'(?:妄ツイ|妄リク|夢小説|二次創作).{0,12}(?:文化|批評|規制|是非|倫理)')
INVENTED_RELATION = re.compile(r'(?:一緒に帰る物語を想像|架空の物語|架空のストーリー|創作フィクション)')
PERSON_ACTIVITY = r'人物論|演技|芝居|歌唱|表現|踊り|インタビュー|取材|キャリア|受賞|卒業後|俳優業|出演作'
PERSON_TOPIC = re.compile(PERSON_ACTIVITY + r'|誰が|誰なのか|何者|何だった|のか[?。!]*$|[?]$')
OTHER_PERSON = (
    r'同姓同名|(?:とは|と)別人|別人です|アイドル(?:の方)?(?:では|じゃ)ない|'
    r'[(（](?:会社員|会社経営者|一般人|医師|プロ野球選手|サッカー選手|大学教授)[)）]'
)
UNRELATED_ROLE = r'(?:友人|友達|同僚|同級生|恩師|患者|大学教授|サッカー選手|プロ野球選手)(?:の|[・:])'
SHORT_REACTION = re.compile(r'良かっ|よかっ|好き|最高|素敵|おめでとう|ありがとう|かっこいい|かわいい')
VAGUE_QUESTION = re.compile(r'(?:こんな(?:ん|の)で|これで)いいのか[?。!]*$')
GENERIC_SONGS = set(map(norm, (
    'インフルエンサー', 'シンクロニシティ', '歩道橋', '流れ弾', '車間距離', '摩擦係数',
    '承認欲求', '自業自得', 'コインランドリー', '元凶', 'ドライフルーツ', '不協和音',
    '黒い羊', 'アンビバレント', 'BAN', 'Cool', 'Buddies', '僕なんか',
)))


def words(terms):
    terms = [term for term in terms if term]
    compounds = {norm(term) for term in terms if re.fullmatch(r'[a-z0-9]+(?: +[a-z0-9]+)+', term.casefold())}
    keys = sorted({norm(term) for term in terms}, key=lambda v: (-len(v), v))
    if not keys:
        return re.compile(r'(?!)')
    return re.compile('|'.join(
        r'(?<![a-z0-9])' + re.escape(key) + r'(?![a-z0-9])'
        if key not in compounds and re.fullmatch(r'[a-z0-9]+', key) else re.escape(key)
        for key in keys
    ))


def retained_hold(override):
    if override.get('status') != 'pending':
        return False
    reason = override.get('reason', '')
    if override.get('manual_hold') or SENSITIVE.search(reason) or CURRENT_HOLD.search(reason):
        return True
    # Preserve holds with no migration evidence, including old dashboard holds.
    return not override.get('reviewed_at') and not override.get('review_note')


def instant(value):
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


class Eligibility:
    def __init__(self, rules, previous, overrides):
        config = rules.get('group_rules', {})
        self.subjects = {
            group: words(spec.get('keywords', []) + spec.get('contexts', []))
            for group, spec in config.items()
        }
        self.names = member_terms(rules)
        self.name_pattern = words(self.names)
        name_pattern = self.name_pattern.pattern
        self.other_person = re.compile(OTHER_PERSON + '|' + UNRELATED_ROLE + '(?:' + name_pattern + ')')
        self.named_subject = re.compile(
            r'(?P<name>' + name_pattern + r')(?:さん|氏|ちゃん)?[」』”"]?'
            r'(?=の|は|が|を|について|とは|から|でも|に(?:ついて|見る|見た|感じ)|'
            r'と(?:の比較|比較|比べ|語る|' + name_pattern + r')|[、,:：!?]|'
            + PERSON_ACTIVITY + r'|' + TOPIC.pattern + r'|' + ACTIVITY.pattern + r')'
        )
        self.ambiguous_names = set(rules.get('ambiguous_members', []))
        self.aliases = {group: words(spec.get('aliases', [])) for group, spec in config.items()}
        self.songs = {group: words(spec.get('songs', [])) for group, spec in config.items()}
        self.distinct_songs = {
            group: words(song for song in spec.get('songs', []) if norm(song) not in GENERIC_SONGS)
            for group, spec in config.items()
        }
        history = defaultdict(list)
        for row in previous:
            history[row['author_id']].append(row)
        self.profiles = {}
        for author, rows in history.items():
            sample = sorted(rows, key=lambda row: row.get('published_at') or '', reverse=True)[:30]
            evidence = Counter()
            count = 0
            for row in sample:
                editorial = overrides.get(row['url'], {})
                if editorial.get('status') in ('pending', 'excluded'):
                    continue
                title = norm(row['title'])
                groups = self.title_groups(title)
                if editorial.get('verified_nonfiction') and editorial.get('groups'):
                    groups = editorial['groups']
                if row['status'] == 'published' and groups:
                    evidence.update(groups)
                    count += 1
            if len(sample) < 10:
                self.profiles[author] = ('C', [])
            elif count >= 0.8 * len(sample):
                self.profiles[author] = ('A', [group for group in GROUP_ORDER if evidence[group] >= count * 0.6])
            else:
                self.profiles[author] = ('B', [])

    @staticmethod
    def matches(patterns, value):
        return [group for group in GROUP_ORDER if group in patterns and patterns[group].search(value)]

    def named_groups(self, text, corroborated=(), *, allow_bare_name=False):
        if self.other_person.search(text):
            return []
        bare = text.strip('「」『』()[]【】!?。')
        terms = ([bare] if allow_bare_name and bare in self.names else
                 [match['name'] for match in self.named_subject.finditer(text)])
        groups = set()
        for term in terms:
            name, memberships = self.names[term]
            confirmed = set(memberships).intersection(corroborated)
            if confirmed or name not in self.ambiguous_names:
                groups.update(confirmed or memberships)
        return [group for group in GROUP_ORDER if group in groups]

    def title_groups(self, title):
        explicit = self.matches(self.subjects, title)
        named = self.named_groups(title, explicit, allow_bare_name=True)
        return [group for group in GROUP_ORDER if group in explicit or group in named]

    def feed_topics(self, body):
        # An embedded recommendation, author bio or unrelated main story can
        # mention a group. Require a topical sentence near the start, or more
        # than one distinct sentence that discusses the group or its work.
        started = set()
        repeated = Counter()
        sentences = dict.fromkeys(re.split(r'[。！？!?\n]+', body[:1800]))
        activity_clauses = 0
        previous_event = False
        for sentence in sentences:
            clause = norm(sentence)
            if MENTION_ONLY.search(clause):
                previous_event = False
                continue
            activity = ACTIVITY.search(clause) or re.search(PERSON_ACTIVITY, clause)
            continuation = previous_event and clause.startswith(('それは','そこで','その場で'))
            previous_event = bool(activity)
            if not (activity or TOPIC.search(clause) or continuation):
                continue
            explicit = self.matches(self.subjects, clause)
            named = self.named_groups(clause, explicit)
            topics = set(explicit + named)
            repeated.update(topics)
            activity_clauses += bool(activity)
            if activity_clauses <= 2 and (activity or continuation):
                started.update(topics)
        return [group for group in GROUP_ORDER if group in started or repeated[group] >= 2]

    def decide(self, title, body, tags, author, editorial, warning):
        t, b = norm(title), norm(body)
        combined = t + ' ' + b
        title_subjects = self.matches(self.subjects, t)
        body_subjects = self.matches(self.subjects, b)
        tag_subjects = self.matches(self.subjects, norm(' '.join(tags)))
        tier, author_groups = self.profiles.get(author, ('C', []))
        title_activity = ACTIVITY.search(t)
        title_topic = TOPIC.search(t)
        body_activity = ACTIVITY.search(b)
        body_topic = TOPIC.search(b)
        incidental = bool(INCIDENTAL.search(combined) or MENTION_ONLY.search(t))
        other_person = self.name_pattern.search(t) and self.other_person.search(combined[:600])
        if warning and (warning[0] == 'excluded' or not FICTION_CRITIQUE.search(t)):
            return ('excluded' if warning[0] == 'excluded' else 'retry'), 'fiction', []
        if INVENTED_RELATION.search(combined):
            return 'retry', 'fiction', []
        if (title_subjects or self.name_pattern.search(t)) and (SENSITIVE.search(t) or GOSSIP.search(t)):
            return 'retry', 'sensitive', []
        if NOTICE.search(t):
            return 'excluded', 'notice', []
        notice_body = re.sub(r'(?:どうぞ)?お楽しみ(?:に|ください)', '', b)
        if (ANNOUNCEMENT.search(t) or REFERENCE_LIST.search(t) or ACCOUNT_UPDATE.search(t)
                or ('自己紹介' in t and not title_activity)) and not TOPIC.search(notice_body):
            return 'retry' if not body else 'excluded', 'notice', []
        if VAGUE_QUESTION.search(t) and not (body_activity or body_topic or PERSON_TOPIC.search(b)):
            return 'retry', 'insufficient', []
        if other_person:
            return 'excluded', 'other_topic', []
        if OTHER_TOPIC.search(t) and not title_subjects:
            return 'excluded', 'other_topic', []
        named_groups = [] if incidental else self.named_groups(
            t, title_subjects + body_subjects + tag_subjects, allow_bare_name=True)
        groups = [g for g in GROUP_ORDER if g in title_subjects or g in named_groups]
        if creator_focus(title, body):
            return 'published', 'creator', groups
        if named_groups and (title_topic or title_activity or PERSON_TOPIC.search(t) or
                             body_topic or body_activity or PERSON_TOPIC.search(b) or SHORT_REACTION.search(b)):
            return 'published', 'member', groups
        if title_subjects and (title_topic or title_activity or body_topic or body_activity):
            return 'published', 'title', title_subjects
        song_groups = self.matches(self.distinct_songs, t)
        if song_groups and (title_topic or title_activity or body_topic or body_activity or re.match(r'^[『「].+[』」]――',t)):
            return 'published', 'work', song_groups
        quoted = bool(re.search(r'[『「][^』」]+[』」]', title))
        song_groups = self.matches(self.songs, t)
        corroborated = [g for g in song_groups if g in body_subjects or g in tag_subjects or g in author_groups]
        if quoted and corroborated:
            return 'published', 'work', corroborated
        if not incidental:
            # Tags supply a topic, while the title/feed contributes independent evidence.
            feed_topics = self.feed_topics(body) if body_subjects or self.name_pattern.search(b) else []
            if feed_topics:
                return 'published', 'feed', title_subjects or feed_topics
            if tag_subjects and (title_activity or (title_topic and body_topic)):
                return 'published', 'tag', title_subjects or tag_subjects
        # The historical editorial evidence identifies a group for this article,
        # but it does not waive explicit creative material or group relevance.
        reviewed_groups = editorial.get('groups', [])
        if reviewed_groups and (FAN_CONTEXT.search(t) or title_activity) and not re.search(r'第\d+話', t):
            return 'published', 'editorial_topic', reviewed_groups
        title_aliases = self.matches(self.aliases, t)
        if (title_activity or FAN_CONTEXT.search(t)) and title_aliases:
            supported = [g for g in title_aliases if g in body_subjects or g in tag_subjects or g in author_groups]
            if supported:
                return 'published', 'alias', supported
        if tier == 'A' and author_groups and FAN_CONTEXT.search(t) and (title_topic or title_activity):
            return 'published', 'author_context', author_groups
        # A short, context-free excerpt is missing evidence, not evidence of irrelevance.
        if len(b) >= 35 and not any((title_subjects, body_subjects, tag_subjects, song_groups, title_aliases,
                                     title_activity, self.name_pattern.search(t))):
            return 'excluded', 'other_topic', []
        return 'retry', 'insufficient', []


REASONS = {
    'title': '見出しの坂道の対象と感想・実活動',
    'member': '見出しで主題となる正式氏名・活動名と、考察・感想・実活動の文脈',
    'work': '坂道の作品名と記事の文脈',
    'feed': '公開RSSで確認できる坂道の対象と論評・活動',
    'tag': '配信タグと見出し・配信文の文脈',
    'creator': '制作者・制作活動への論評',
    'editorial_topic': '既存の確認記録と見出しの活動・論評',
    'alias': '坂道の愛称と活動の文脈',
    'author_context': '坂道固有の用語と書き手の掲載傾向',
    'fiction': '創作の明示または創作との区別に必要な情報の不足',
    'notice': '告知・素材登録・広告のみ',
    'sensitive': '私生活に関する記述のため本文確認待ち',
    'other_topic': '取得できた情報では坂道を主題とする記述がない',
    'insufficient': '坂道との関係や記事の種類を確定する情報が不足',
    'date': '元記事の公開日時を確認できない',
    'editorial': '確認済みの掲載判断',
}


def apply(record, eligibility, editorial, previous, now, *, body='', tags=(), warning=None):
    """Apply precedence consistently to a new feed item or a stored retry."""
    status = editorial.get('status')
    title_matches = reviewed_title_matches(editorial.get('reviewed_title', record['title']), record['title'])
    if status == 'excluded' or retained_hold(editorial):
        record.update(status=status, reason=editorial.get('reason', '管理者による記事単位の判定'))
        record.pop('retry_until', None)
        return
    if not title_matches:
        editorial = {}
    publication_date = instant(record.get('published_at'))
    if not publication_date or publication_date > now + dt.timedelta(minutes=10):
        verdict, code, groups = 'retry', 'date', []
    elif editorial.get('status') == 'published' and editorial.get('verified_nonfiction'):
        verdict, code, groups = 'published', 'editorial', editorial.get('groups', record.get('groups', []))
    elif previous.get('status') == 'published' and previous.get('title') == record['title']:
        # Previously accepted metadata survives changes to the feed excerpt.
        return
    elif editorial.get('status') == 'published' and not warning:
        verdict, code, groups = 'published', 'editorial', editorial.get('groups', record.get('groups', []))
    elif record.get('archive_review'):
        return
    else:
        verdict, code, groups = eligibility.decide(record['title'], body, tags, record['author_id'], editorial, warning)
    categories = editorial.get('categories', record.get('categories', []))
    if verdict == 'published' and not groups and code != 'creator' and CREATOR_CATEGORY not in categories:
        verdict, code = 'retry', 'insufficient'
    if verdict == 'retry':
        deadline = instant(previous.get('retry_until'))
        if not deadline:
            first_seen = instant(record.get('first_seen_at')) or now
            deadline = first_seen + REVIEW_WINDOW
        if now >= deadline:
            verdict = 'unresolved'
            record.pop('retry_until', None)
        else:
            record['retry_until'] = deadline.isoformat()
    else:
        record.pop('retry_until', None)
    record.update(status=verdict, decision_code=code, reason=REASONS.get(code, '管理者による記事単位の判定'))
    if verdict == 'published':
        if record.pop('archive_review', False):
            record.setdefault('archived_at', now.isoformat())
        record['groups'] = groups
