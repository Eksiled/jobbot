"""Pure parsing and presentation for open job boards."""
from datetime import UTC, datetime
from urllib.parse import urlsplit

from core.remote_geo import expand_countries
from part_ats.sources import SOURCE_SITES, SOURCE_TITLES, BoardVacancy
from part_habr.logic import _Text
from part_habr.logic import is_fresh as _is_fresh
from part_habr.logic import is_transient_analysis as is_transient_analysis
from part_habr.logic import next_sleep_seconds as next_sleep_seconds
from part_linkedin.logic import location_in_profile_countries
from part_tg_monitor.filtering import profile_keyword_gate


def _string(value):
    return value.strip() if isinstance(value, str) else ''


def _valid_url(value):
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    try:
        parts = urlsplit(value)
        return parts.scheme.lower() in ('http', 'https') and bool(parts.hostname) and parts.port != 0
    except ValueError:
        return False


def _text(value):
    if not isinstance(value, str):
        return None
    parser = _Text()
    parser.feed(value)
    return '\n'.join(line for line in (' '.join(x.split()) for x in ''.join(parser.parts).splitlines()) if line) or None


def _date(value, epoch=False):
    try:
        if epoch:
            date = datetime.fromtimestamp(float(value), UTC)
        else:
            date = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
        return date.astimezone(UTC).isoformat()
    except (TypeError, ValueError, AttributeError, OverflowError, OSError):
        return None


def _salary(item, minimum, maximum, currency, period=None):
    amounts = [str(item[k]) for k in (minimum, maximum) if isinstance(item.get(k), (str, int, float)) and not isinstance(item[k], bool)]
    if not amounts:
        return None
    return ' '.join(filter(None, ['–'.join(amounts), _string(item.get(currency)), _string(item.get(period)) if period else '']))


def _items(payload):
    items = payload.get('jobs') if isinstance(payload, dict) else None
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def parse_himalayas(payload):
    result = []
    for item in _items(payload):
        ident, title = _string(item.get('guid')), _string(item.get('title'))
        link = item.get('applicationLink')
        if not ident or not title or not _valid_url(link):
            continue
        locations = item.get('locationRestrictions')
        locations = tuple(x.strip() for x in locations if isinstance(x, str) and x.strip()) if isinstance(locations, list) else ()
        result.append(BoardVacancy('himalayas', ident, title, _string(item.get('companyName')), locations,
            link, _date(item.get('pubDate'), epoch=True),
            _salary(item, 'minSalary', 'maxSalary', 'currency', 'salaryPeriod'), _text(item.get('description'))))
    return result


def parse_jobicy(payload):
    result = []
    for item in _items(payload):
        ident, title = item.get('id'), _string(item.get('jobTitle'))
        if isinstance(ident, bool) or not isinstance(ident, (int, str)) or not str(ident).strip() or not title or not _valid_url(item.get('url')):
            continue
        locations = tuple(x.strip() for x in _string(item.get('jobGeo')).split(',') if x.strip())
        result.append(BoardVacancy('jobicy', str(ident), title, _string(item.get('companyName')), locations,
            item.get('url') if isinstance(item.get('url'), str) else '', _date(item.get('pubDate')),
            _salary(item, 'annualSalaryMin', 'annualSalaryMax', 'salaryCurrency'),
            _text(item.get('jobDescription')) or _text(item.get('jobExcerpt'))))
    return result


def is_fresh(vac, max_age_days, now):
    return _is_fresh(vac.posted_at, now, max_age_days)


def ext_key(vac):
    return vac.source, vac.ext_id


def title_gate(title, profiles, stop_words, negation):
    return profile_keyword_gate(title, profiles, stop_words, negation).profiles


def location_verdict(locations, allowed, resolver, region_aliases, anywhere_words, cfg=None):
    if not locations:
        return True
    aliases = {key.casefold(): value for key, value in region_aliases.items()}
    anywhere = {word.casefold() for word in anywhere_words}
    verdicts = []
    for token in locations:
        token = token.strip()
        if token.casefold() in anywhere:
            return True
        verdict = location_in_profile_countries(token, allowed, resolver)
        if verdict is None and token.casefold() in aliases and cfg is not None:
            groups = {x.casefold() for x in aliases[token.casefold()]}
            verdict = bool(expand_countries(groups, cfg) & allowed)
        verdicts.append(verdict)
    return True if True in verdicts else False if all(x is False for x in verdicts) else None


def scoring_text(vac):
    return '\n'.join(filter(None, [vac.title, vac.company, ', '.join(vac.locations), vac.salary, vac.description]))[:8000]


def format_card(vac, info, *, geo_unknown, dup_status, v2_score=None, v2_warnings=()):
    source = SOURCE_TITLES[vac.source]
    lines = [f"🌍 {source}: {vac.title} — мэтч {info.get('score', 0)}%"]
    if type(v2_score) is int:
        lines.extend([f'🧪 v2: {v2_score}%', *(x for x in v2_warnings if isinstance(x, str))])
    lines.extend([f'🏢 {vac.company}', f"📍 {', '.join(vac.locations) or 'без ограничений по стране'}"])
    if info.get('summary'):
        lines.append(f"📝 {info['summary']}")
    meta = [f'{label}: {info[key]}' for key, label in [('format', 'формат'), ('domain', 'домен')] if info.get(key)]
    if meta:
        lines.append('• ' + ' · '.join(meta))
    if vac.salary or info.get('salary'):
        lines.append(f"💰 з/п: {vac.salary or info['salary']}")
    if info.get('reason'):
        lines.append(f"💡 {info['reason']}")
    if geo_unknown:
        lines.append(f"❓ Страна не распознана: {', '.join(vac.locations)}")
    if dup_status:
        lines.append(f'⚠️ Похоже, уже есть: {dup_status}')
    tail = f'{vac.url}\nИсточник: {source} ({SOURCE_SITES[vac.source]})'
    body = '\n'.join(lines)
    return body[:max(0, 3500 - len(tail) - 2)] + '\n' + tail
