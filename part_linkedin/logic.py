"""Parsing and presentation for LinkedIn guest vacancies."""
import logging
import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import yaml

from core.relocation import alias_pattern, work_format, work_format_signals
from core.remote_geo import allowed_countries
from core.scoring import default_queries as default_queries
from core.scoring_v2 import effective_scoring
from core.vacancy_key import norm_key as norm_key
from part_habr.logic import is_fresh as is_fresh
from part_habr.logic import is_transient_analysis as is_transient_analysis
from part_habr.logic import next_sleep_seconds as next_sleep_seconds
from part_linkedin.source import LinkedInDetail, LinkedInVacancy

_LOG = logging.getLogger(__name__)


def _parse_iso(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def last_pass_state(last_iso, now):
    if not last_iso:
        return 'absent'
    last = _parse_iso(last_iso)
    if last is None:
        return 'invalid'
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return 'future' if (last - now).total_seconds() > 60 else 'ok'


def backoff_hours_for(streak, steps):
    return steps[min(max(streak, 1), len(steps)) - 1]


def seconds_until_due(last_iso, now, interval_hours):
    if not last_iso:
        return 0
    last = _parse_iso(last_iso)
    if last is None:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return min(interval_hours * 3600, max(0, interval_hours * 3600 - (now - last).total_seconds()))


def is_stale_pending(posted_at, created_at, now, days):
    date = _parse_iso(posted_at)
    date_only = date is not None and isinstance(posted_at, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', posted_at)
    date = date or _parse_iso(created_at)
    if date is None:
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    if date_only:
        return (now.date() - date.date()).days > days
    return now - date > timedelta(days=days)


def rotation_cycle_hours(n_pairs, pages_per_query, max_pages, interval_hours):
    effective_pages = min(pages_per_query, max_pages)
    pairs_per_pass = max_pages // effective_pages
    passes = (n_pairs + pairs_per_pass - 1) // pairs_per_pass
    return passes * interval_hours


_DEFAULTS = dict(title='base-search-card__title', company='base-search-card__subtitle', location='job-search-card__location', salary='job-search-card__salary-info', description='show-more-less-html__markup', detail_salary='compensation__salary', criteria_header='description__job-criteria-subheader', criteria_text='description__job-criteria-text', detail_location='topcard__flavor--bullet')
try:
    SELECTORS = yaml.safe_load(Path(__file__).with_name('selectors.yaml').read_text(encoding='utf-8'))['guest']
    if not isinstance(SELECTORS, dict) or any(not isinstance(SELECTORS.get(k), str) or not SELECTORS[k] for k in _DEFAULTS):
        raise ValueError('invalid selectors')
except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
    _LOG.warning('[linkedin] selectors unavailable, using defaults: %s', type(exc).__name__)
    SELECTORS = _DEFAULTS.copy()

class _Node:
    def __init__(self, tag='', attrs=()):
        self.tag, self.attrs, self.children = tag, dict(attrs), []
    def find(self, cls):
        if cls in (self.attrs.get('class') or '').split():
            yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.find(cls)
    def text(self):
        parts = []
        def visit(node):
            if isinstance(node, str):
                parts.append(node)
                return
            if node.tag in ('br', 'p', 'li'):
                parts.append('\n')
            for child in node.children:
                visit(child)
            if node.tag in ('p', 'li'):
                parts.append('\n')
        visit(self)
        return '\n'.join(line for line in (' '.join(x.split()) for x in ''.join(parts).splitlines()) if line)
    def nodes(self, tag):
        if self.tag == tag:
            yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.nodes(tag)

class _Tree(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = _Node()
        self.stack = [self.root]
        self.feed(html or '')
    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in ('br', 'meta', 'img', 'input', 'link', 'hr', 'wbr', 'source'):
            self.stack.append(node)
    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break
    def handle_data(self, data):
        self.stack[-1].children.append(data)

def _first(node, name):
    return next(node.find(SELECTORS[name]), None)

def _text(node, name):
    found = _first(node, name)
    return ' '.join(found.text().split()) if found else ''

def parse_search(html):
    return parse_search_with_skipped(html)[0]

def parse_search_with_skipped(html):
    result = []
    skipped = 0
    for item in _Tree(html).root.nodes('li'):
        urn = next((n.attrs.get('data-entity-urn', '') for n in item.nodes('div') if re.fullmatch(r'urn:li:jobPosting:[0-9]+', (n.attrs.get('data-entity-urn') or ''))), (item.attrs.get('data-entity-urn') or ''))
        match = re.fullmatch(r'urn:li:jobPosting:([0-9]+)', urn)
        title = _text(item, 'title')
        if not match or not title:
            if match:
                skipped += 1
            continue
        company = _first(item, 'company')
        links = company.nodes('a') if company else ()
        slug = next((m.group(1) for a in links if (m := re.search(r'/company/([^/?#]+)', a.attrs.get('href', '')))), '')
        date = next((t.attrs.get('datetime') for t in item.nodes('time') if re.fullmatch(r'\d{4}-\d{2}-\d{2}', (t.attrs.get('datetime') or ''))), None)
        ident = match.group(1)
        result.append(LinkedInVacancy(ident, title, _text(item, 'company'), slug, _text(item, 'location'), f'https://www.linkedin.com/jobs/view/{ident}/', date, _text(item, 'salary')))
    return result, skipped

def is_challenge_page(html):
    tree = _Tree(html).root
    return 'jobPosting:' not in (html or '') and any((m.attrs.get('http-equiv') or '').casefold() == 'refresh' and 'linkedin.com' in (m.attrs.get('content') or '').casefold() for m in tree.nodes('meta'))

def parse_detail(html):
    root = _Tree(html).root
    desc = _first(root, 'description')
    description = desc.text() if desc else ''
    if not description:
        return None
    headers = list(root.find(SELECTORS['criteria_header']))
    values = list(root.find(SELECTORS['criteria_text']))
    return LinkedInDetail(description, _text(root, 'detail_salary'), {h.text(): v.text() for h, v in zip(headers, values, strict=False)}, _text(root, 'detail_location'))

def work_format_of(vac, detail_text):
    strong = work_format(' '.join((vac.title, vac.location)))
    if strong != 'unclear':
        return strong
    signals = work_format_signals(detail_text)
    if 'remote' in signals:
        return 'remote' if len(signals) == 1 else 'unclear'
    if 'hybrid' in signals:
        return 'hybrid'
    if 'onsite' in signals:
        return 'onsite'
    return 'unclear'

def parse_posted_within(value):
    if not isinstance(value, str) or not re.fullmatch(r'r[0-9]+', value):
        return None
    return int(value[1:])

def query_plan(queries, locations):
    return [(q, loc) for q in queries for loc in locations]


def profile_locations(profiles, location_names):
    if not profiles:
        return []
    names = {k.casefold(): v for k, v in location_names.items()}
    result, seen = [], set()
    for profile in profiles.values():
        scoring = effective_scoring(profile)
        for country in (*scoring.relocation_ready, scoring.location_country):
            if not country or not country.strip():
                continue
            name = names.get(country.strip().casefold(), country.strip())
            if name.casefold() not in seen:
                seen.add(name.casefold())
                result.append(name)
    return result


_ANYWHERE = re.compile(
    r'\b(?:(?:remote\s+anywhere|work\s+from\s+anywhere)\b(?!\s+(?:in|within|across|from)\s+(?!the\s+world\b))|(?:fully\s+)?remote\s+worldwide|'
    r'anywhere\s+in\s+the\s+world|location\s*:\s*worldwide|global\s+remote)\b', re.I,
)


def remote_anywhere(*texts):
    return any(_ANYWHERE.search(text or '') for text in texts)


def profile_country_set(profiles, cfg):
    if not profiles:
        return frozenset()
    return frozenset().union(*(allowed_countries(p, cfg) for p in profiles.values()))


def location_country(location, resolver):
    if not location:
        return None
    if re.search(r'\bunited\s+states\b', location, re.I) or re.search(r'\b(?:USA|US)\b', location):
        return next((canonical for alias, canonical in resolver.items()
                     if alias.casefold() == 'us'), None)
    segment = location.split(',')[-1]
    matches = [(alias, canonical) for alias, canonical in resolver.items()
               if alias.casefold() not in {'us', 'usa'} and alias_pattern(alias).search(segment)]
    if matches:
        return max(matches, key=lambda item: len(item[0]))[1]
    return None


def location_in_profile_countries(location, allowed, resolver):
    country = location_country(location, resolver)
    return country in allowed if country is not None else None

def scoring_text(vac, detail):
    return '\n'.join(filter(None, [vac.title, vac.company, vac.location, vac.salary, detail.location, detail.salary, *(f'{k}: {v}' for k, v in detail.criteria.items()), detail.description]))[:8000]

def format_card(vac, info, *, unclear_format, dup_status, detail_salary=None, v2_score=None, v2_warnings=()):
    lines = [f"🟦 LinkedIn: {vac.title} — мэтч {info.get('score', 0)}%"]
    if type(v2_score) is int:
        lines += [f'🧪 v2: {v2_score}%', *(x for x in v2_warnings if isinstance(x, str))]
    lines.append(f'🏢 {vac.company}')
    if vac.location:
        lines.append(f'📍 {vac.location}')
    if info.get('summary'):
        lines.append(f"📝 {info['summary']}")
    meta = [f'{label}: {info[key]}' for key, label in [('format', 'формат'), ('domain', 'домен')] if info.get(key)]
    if meta:
        lines.append('• ' + ' · '.join(meta))
    if vac.salary or detail_salary or info.get('salary'):
        lines.append(f"💰 з/п: {vac.salary or detail_salary or info['salary']}")
    if info.get('reason'):
        lines.append(f"💡 {info['reason']}")
    if unclear_format:
        lines.append('❓ удалёнка не указана')
    if dup_status:
        lines.append(f'⚠️ Похоже, уже есть: {dup_status}')
    lines.append(vac.url)
    card = '\n'.join(lines)
    return card if len(card) <= 3500 else card[:max(0, 3500-len(vac.url)-2)] + '…\n' + vac.url
