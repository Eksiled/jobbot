"""Pure parsing and presentation for Habr Career vacancies."""
import json
import logging
import random
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser

from core.vacancy_key import norm_key  # noqa: F401  (re-export for part_habr callers)

_LOG = logging.getLogger(__name__)


@dataclass
class HabrVacancy:
    habr_id: str
    title: str
    company: str
    url: str
    divisions: list[str]
    grade: str
    salary: str
    predicted_salary: str
    skills: list[str]
    locations: list[str]
    remote: bool
    published_at: str | None
    archived: bool


def _str(value):
    return value.strip() if isinstance(value, str) else ''


def _field(obj, key):
    return _str(obj.get(key)) if isinstance(obj, dict) else ''


def _titles(value):
    return [_field(item, 'title') for item in value if _field(item, 'title')] if isinstance(value, list) else []


def parse_list(payload, base_url):
    result = []
    items = payload.get('list') if isinstance(payload, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        ident, title = item.get('id'), _str(item.get('title'))
        if isinstance(ident, bool) or not ((isinstance(ident, int) and ident >= 0) or
                                         (isinstance(ident, str) and re.fullmatch(r'[0-9]+', ident))):
            continue
        if not title:
            continue
        ident = str(ident)
        pub = _field(item.get('publishedDate'), 'date') or None
        result.append(HabrVacancy(ident, title, _field(item.get('company'), 'title'),
            f"{base_url.rstrip('/')}/vacancies/{ident}", _titles(item.get('divisions')),
            _field(item.get('salaryQualification'), 'title') or _str(item.get('qualification')),
            _field(item.get('salary'), 'formatted'), _field(item.get('predictedSalary'), 'formatted'),
            _titles(item.get('skills')), _titles(item.get('locations')),
            item.get('remoteWork') is not False, pub, item.get('archived') is True))
    return result


def parse_meta(payload):
    meta = payload.get('meta') if isinstance(payload, dict) else None
    try:
        if not isinstance(meta, dict):
            return 1, 1
        current, total = int(meta['currentPage']), int(meta['totalPages'])
        return (current, total) if current > 0 and total > 0 else (1, 1)
    except (TypeError, ValueError, KeyError) as exc:
        _LOG.warning('[habr] invalid pagination: %s', type(exc).__name__)
        return 1, 1


def normalize_division(value):
    return ' '.join(re.sub(r'[‐‑‒–—―−]', '-', _str(value).casefold().replace('ё', 'е')).split())


def division_matches(vac, wanted):
    return bool({normalize_division(x) for x in vac.divisions if normalize_division(x)} &
                {normalize_division(x) for x in wanted if normalize_division(x)})


class _Scripts(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = False
        self.parts = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'script' and dict(attrs).get('type', '').lower().split(';')[0].strip() == 'application/ld+json':
            self.active, self.parts = True, []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == 'script' and self.active:
            self.scripts.append(''.join(self.parts))
            self.active = False


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {'p', 'br', 'div', 'li', 'h1', 'h2', 'h3', 'h4'}:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in {'p', 'div', 'li', 'h1', 'h2', 'h3', 'h4'}:
            self.parts.append('\n')

    def handle_data(self, data):
        self.parts.append(data)


def _jobs(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from _jobs(item)
    elif isinstance(obj, dict):
        kind = obj.get('@type')
        if kind == 'JobPosting' or isinstance(kind, list) and 'JobPosting' in kind:
            yield obj
        yield from _jobs(obj.get('@graph'))


def parse_vacancy_page(html):
    parser = _Scripts()
    parser.feed(html or '')
    for script in parser.scripts:
        try:
            obj = json.loads(script)
        except (ValueError, TypeError) as exc:
            _LOG.warning('[habr] invalid structured data: %s', type(exc).__name__)
            continue
        for job in _jobs(obj):
            desc = job.get('description')
            if isinstance(desc, str):
                text = _Text()
                text.feed(desc)
                lines = [' '.join(line.split()) for line in ''.join(text.parts).splitlines()]
                value = '\n'.join(line for line in lines if line)
                if value:
                    return value
    return None


def is_fresh(published_at, now, max_age_days):
    if published_at is None or published_at == '':
        return True
    try:
        dt = datetime.fromisoformat(published_at.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return dt >= now - timedelta(days=max_age_days)
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        _LOG.warning('[habr] invalid publication date: %s', type(exc).__name__)
        return True


def scoring_text(vac, description):
    salary = vac.salary or (f'прогноз Хабра: {vac.predicted_salary}' if vac.predicted_salary else '')
    return '\n'.join(filter(None, [vac.title, vac.company, vac.grade, ', '.join(vac.divisions),
        ', '.join(vac.skills), ', '.join(vac.locations), 'Удалённо' if vac.remote else '', salary,
        description]))[:8000]


def format_card(vac, info, hh_status, v2_score=None, v2_warnings=()):
    lines = [f"🟪 Хабр: {vac.title} — мэтч {info.get('score', 0)}%"]
    if type(v2_score) is int:
        lines.append(f'🧪 v2: {v2_score}%')
        if isinstance(v2_warnings, (list, tuple)):
            lines.extend(item for item in v2_warnings if isinstance(item, str))
    lines.append(f"🏢 {vac.company}" + (f" · {vac.grade}" if vac.grade else ''))
    if info.get('summary'):
        lines.append(f"📝 {info['summary']}")
    meta = [f"{label}: {info[key]}" for key, label in [('format', 'формат'), ('domain', 'домен')] if info.get(key)]
    if meta:
        lines.append('• ' + ' · '.join(meta))
    salary = vac.salary or info.get('salary') or 'не указана'
    suffix = f' (прогноз Хабра: {vac.predicted_salary})' if not vac.salary and vac.predicted_salary else ''
    lines.append(f'💰 з/п: {salary}{suffix}')
    if info.get('reason'):
        lines.append(f"💡 {info['reason']}")
    if hh_status:
        lines.append(f'⚠️ Похоже, есть на HH (статус: {hh_status})')
    try:
        if vac.published_at:
            lines.append('📅 опубликовано ' + datetime.fromisoformat(vac.published_at.replace('Z', '+00:00')).strftime('%d.%m.%Y'))
    except (ValueError, TypeError) as exc:
        _LOG.warning('[habr] invalid card date: %s', type(exc).__name__)
    lines.append(vac.url)
    card = '\n'.join(lines)
    return card if len(card) <= 3500 else card[:max(0, 3500 - len(vac.url) - 2)] + '…\n' + vac.url


def next_sleep_seconds(interval_hours, rng=random):
    return interval_hours * 3600 * rng.uniform(0.8, 1.2)


def is_transient_analysis(info):
    return not isinstance(info, dict) or info.get('reason') == 'ответ LLM не распознан' or type(info.get('score')) is not int
