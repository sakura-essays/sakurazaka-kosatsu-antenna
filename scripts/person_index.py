"""Connect the existing roster and RSS evidence to stable person URLs."""
from collections import defaultdict
import re

from collect import member_terms, norm, reviewed_title_matches
from eligibility import ACTIVITY, TOPIC, PERSON_TOPIC, words
from person_pages import digest, title_subjects, NON_EDITORIAL


def title_members(title, rule_terms, pattern):
    candidates = defaultdict(set)
    for match in pattern.finditer(norm(title)):
        name, _ = rule_terms[match[0]]
        candidates[name].add(match[0])
    return title_subjects(title, candidates, norm)


def feed_subjects(title, body, tags, rule_terms, pattern):
    chosen = title_members(title, rule_terms, pattern)
    if not body or NON_EDITORIAL.search(norm(title)):
        return sorted(chosen)
    observations = defaultdict(set)
    for sentence in re.split(r'[。！？!?\n]+', body[:4000]):
        sentence = norm(sentence)
        if not (TOPIC.search(sentence) or PERSON_TOPIC.search(sentence)):
            continue
        if not (ACTIVITY.search(sentence) or PERSON_TOPIC.search(sentence)):
            continue
        for match in pattern.finditer(sentence):
            observations[rule_terms[match[0]][0]].add(sentence)
    by_tag = {rule_terms[term][0] for tag in tags if (term := norm(tag.lstrip('#'))) in rule_terms}
    chosen.update(name for name, sentences in observations.items()
                  if len(sentences) >= 2 or (name in by_tag and sentences))
    return sorted(chosen)


def resolve_people(rules, saved, seed):
    history = {**saved, **seed}
    aliases = rules.get('member_name_variants', {})
    name_groups = defaultdict(list)
    for _, (name, groups) in member_terms(rules).items():
        name_groups[name] = groups
    people = {}
    by_name = defaultdict(list)
    for name, groups in sorted(name_groups.items()):
        # The existing roster treats a repeated name as a shared activity history.
        # Explicit group-qualified IDs distinguish verified homonyms when present.
        qualified = {group: history[name + '|' + group] for group in groups if name + '|' + group in history}
        if qualified and len(qualified) != len(groups):
            raise ValueError('Every affiliation needs an ID when splitting homonyms: ' + name)
        identities = defaultdict(list)
        for group, ident in qualified.items():
            identities[ident].append(group)
        if not identities:
            ident = history.get(name)
            if not ident:
                former = {history[alias] for alias in aliases.get(name, []) if alias in history}
                if len(former) > 1:
                    raise ValueError('Ambiguous previous person ID for ' + name)
                ident = next(iter(former), 'p-' + digest(norm(name))[:18])
            history[name] = ident
            identities[ident] = groups
        for ident, memberships in identities.items():
            if ident in people:
                raise ValueError('Repeated person ID; move the previous name to member_name_variants: ' + ident)
            people[ident] = {'id': ident, 'name': name, 'aliases': aliases.get(name, []),
                             'groups': {group: {} for group in memberships}}
            by_name[name].append(ident)
    return list(people.values()), by_name, history


def attach_subjects(articles, people, by_name, rules, overrides):
    lookup = {row['id']: row for row in people}
    terms = member_terms(rules)
    pattern = words(terms)
    for article in articles:
        override = overrides.get(article['url'], {})
        if reviewed_title_matches(override.get('reviewed_title'), article['title']) and 'members' in override:
            names = override['members']
        elif 'person_subjects' in article:
            names = article['person_subjects']
        else:
            names = title_members(article['title'], terms, pattern)
        ids = set()
        for name in names:
            candidates = by_name.get(name, [])
            if not candidates and norm(name) in terms:
                candidates = by_name.get(terms[norm(name)][0], [])
            if len(candidates) == 1:
                ids.update(candidates)
                continue
            corroborated = [ident for ident in candidates
                            if set(article['groups']) & lookup[ident]['groups'].keys()]
            if len(corroborated) == 1:
                ids.add(corroborated[0])
        article['person_ids'] = sorted(ids)
        article.pop('person_subjects', None)
