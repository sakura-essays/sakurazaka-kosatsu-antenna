"""Audit stored moderation and archive metadata without fetching article pages."""
from collections import Counter
import datetime as dt
import hashlib
import json

from collect import ROOT, UTC, canonical, classify, fiction_guard, norm, read
from eligibility import Eligibility, GENERIC_SONGS, apply, retained_hold

REVISION = 1
RECHECK_CODES = {None, 'insufficient', 'other_topic', 'date'}


def recheck(root, prior, records, sources, rules, overrides, collected, now):
    from backfill import article_url, load_checkpoint

    # A stored title must support publication on its own, independent of the writer's tier.
    engine = Eligibility(rules, [], {})
    enabled = {source['id']: source['url'] for source in sources if source.get('enabled')
               and source['id'] not in overrides.get('blocked_authors', [])}
    blocked = {canonical(url) for url in overrides.get('blocked_urls', [])}
    editorials = overrides.get('articles', {})
    history = {canonical(row['url']): row for row in prior}
    archive = load_checkpoint(root).get('findings', {})
    archive_only = 0
    archive_without_title = 0
    for author, findings in archive.items():
        if author in enabled:
            for url, row in findings.items():
                url = article_url(enabled[author], url)
                if not url or url in history or row.get('status') == 'published':
                    continue
                if not row.get('title'):
                    archive_without_title += 1
                    continue
                history[url] = row | {'author_id': author}
                archive_only += 1

    before = Counter(row['status'] for row in prior)
    reviewed = Counter()
    signals = Counter()
    candidates = []
    restored = []
    for url, old in history.items():
        if old['status'] == 'published':
            continue
        reviewed[old['status']] += 1
        editorial = editorials.get(url, {})
        title = norm(old['title'])
        found = []
        if (old.get('members') or engine.name_pattern.search(title)) and not old.get('groups'):
            found.append('member_without_group')
        if engine.matches(engine.subjects, title) or engine.matches(engine.distinct_songs, title) or any(
            norm(song) not in GENERIC_SONGS for song in old.get('songs', [])
        ):
            found.append('group_or_work')
        if 'メンバー考察・人物論' in old.get('categories', []):
            found.append('person_category')
        if old.get('decision_code') in ('insufficient', 'other_topic'):
            signals[old['decision_code']] += 1
        if not found:
            continue
        signals.update(found)
        if url in blocked or old['author_id'] not in enabled or editorial.get('status') == 'excluded' or retained_hold(editorial):
            signals['moderated_or_inactive'] += 1
            continue
        if old.get('decision_code') not in RECHECK_CODES or old.get('content_warning'):
            signals['prior_non_topic_guard'] += 1
            continue
        entry = {key: old[key] for key in ('url', 'title', 'author_id', 'status')}
        entry['signals'] = found
        candidates.append(entry)
        row = records.get(url)
        if row and row['status'] == 'published':
            restored.append(entry | {'decision_code': row.get('decision_code'), 'evidence': 'feed'})
            continue
        if url in collected:
            # A fresh decision used more evidence than the stored title has.
            continue
        row = dict(row or old)
        if url not in records:
            _, _, categories, members, songs = classify(row['title'], '', rules)
            seen = row.pop('detail_checked_at', None) or now.isoformat()
            row.update(id=hashlib.sha256(url.encode()).hexdigest()[:20], url=url,
                       first_seen_at=seen, last_seen_at=seen, groups=[], categories=categories,
                       members=members, songs=songs)
        apply(row, engine, editorial, old, now, warning=fiction_guard(row['title'], ''))
        if row['status'] == 'published':
            records[url] = row
            restored.append(entry | {'decision_code': row.get('decision_code'), 'evidence': 'stored'})

    report = {
        'revision': REVISION,
        'reviewed_at': now.isoformat(),
        'writers_in_history': len({row['author_id'] for row in history.values()}),
        'reviewed': sum(reviewed.values()),
        'reviewed_by_status': dict(reviewed),
        'archive_only_reviewed': archive_only,
        'archive_without_title': archive_without_title,
        'signals': dict(signals),
        'candidates': len(candidates),
        'restored_count': len(restored),
        'restored': restored,
        'before': dict(before),
        'after': dict(Counter(row['status'] for row in records.values())),
    }
    return report, candidates


if __name__ == '__main__':
    prior = read(ROOT/'state/articles.json', [])
    records = {canonical(row['url']): row for row in prior}
    report, candidates = recheck(ROOT, prior, records, read(ROOT/'config/sources.json', []),
                                 read(ROOT/'config/rules.json', {}), read(ROOT/'config/overrides.json', {}),
                                 set(), dt.datetime.now(UTC))
    print(json.dumps(report | {'candidate_rows': candidates}, ensure_ascii=False, indent=2))
