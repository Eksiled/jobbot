"""Split numbered Telegram collections without importing Telegram clients."""
import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from part_tg_monitor.filtering import extract_contact, extract_emails, extract_urls


@dataclass(frozen=True)
class DigestPart:
    index: int
    text: str
    urls: tuple[str, ...]
    header: str = ''


_MARKER = re.compile(r'^(?:(?P<key>\d+\ufe0f?\u20e3|🔟)|(?P<dot>\d+\.(?=\s|$))|(?P<paren>\d+\)(?=\s|$))|(?P<dash>\d+\s+-(?=\s|$)))(?=\s|$)')
_SECTION_HEADINGS = ('требования', 'обязанности', 'задачи', 'условия', 'мы предлагаем',
                     'что делать', 'что нужно', 'ожидаем', 'requirements', 'responsibilities',
                     'what you', 'we offer', 'tasks', 'duties', 'benefits')
_HEADING_EXTRA_WORDS = 2
_JOB_SEGMENTS = ('job', 'jobs', 'vacanc', 'vakans', 'career', 'careers', 'position', 'apply')
_HEADING = re.compile(r'^(?:' + '|'.join(map(re.escape, _SECTION_HEADINGS)) + r')\b', re.I)


def _telegram_target(value, source):
    value = value.lower().strip().rstrip('/.,;')
    if value.startswith('@'):
        return value[1:].split('/', 1)[0] != source
    host_path = re.sub(r'^https?://', '', value).split('?', 1)[0]
    if not host_path.startswith(('t.me/', 'telegram.me/')):
        return None
    name = host_path.split('/', 2)[1]
    return bool(name and not name.startswith('+') and name != 'joinchat' and name != source)


def _vacancy_target(value, source):
    tg = _telegram_target(value, source)
    if tg is not None:
        return tg
    if '@' in value and not value.startswith(('http://', 'https://')):
        return True
    parsed = urlsplit(value if '://' in value else 'https://' + value)
    host = (parsed.hostname or '').lower()
    path = parsed.path.lower()
    if host == 'linkedin.com' or host.endswith('.linkedin.com'):
        return True
    if (host in ('hh.ru', 'hh.kz', 'headhunter.ru', 'headhunter.kz') or
            host.endswith(('.hh.ru', '.hh.kz', '.headhunter.ru', '.headhunter.kz'))):
        return bool(re.search(r'/vacancy/\d+', path))
    return any(segment in path for segment in _JOB_SEGMENTS)


def split_digest(text: str, links: Sequence[tuple[int, int, str]] = (),
                 source: str | None = None) -> list[DigestPart]:
    """Split consistently numbered collections, keeping their header as context."""
    source = (source or '').lstrip('@').lower()
    styles = {}
    offset = 0
    for line in text.splitlines(keepends=True):
        match = _MARKER.match(line)
        if match:
            style = match.lastgroup
            number = 10 if match.group() == '🔟' else int(re.match(r'\d+', match.group()).group())
            styles.setdefault(style, []).append((offset, number))
        offset += len(line)
    qualified = {style: markers for style, markers in styles.items()
                 if len(markers) >= 2 and [n for _, n in markers] == list(range(1, len(markers) + 1))}
    if not qualified:
        return []
    markers = min(qualified.values(), key=lambda items: items[0][0])
    header = text[:markers[0][0]].strip()
    last_line = header.splitlines()[-1] if header else ''
    last_line = re.sub(r'^[\W\d_]+', '', last_line).rstrip('*_ ')
    normalized = last_line
    while True:
        stripped = normalized.rstrip('*_ ').rstrip(':—-. ')
        if stripped == normalized:
            break
        normalized = stripped
    exact_heading = normalized.casefold() in _SECTION_HEADINGS
    heading_match = _HEADING.match(normalized)
    if exact_heading or (heading_match and len(normalized[heading_match.end():].split()) <= _HEADING_EXTRA_WORDS
                         and re.search(r'(?::|—| -)\s*$', last_line)):
        return []
    boundaries = {0: 0}
    units = 0
    for i, char in enumerate(text):
        units += len(char.encode('utf-16-le')) // 2
        boundaries[units] = i + 1

    def links_in(start, end):
        return tuple(dict.fromkeys(url for off, length, url in sorted(links, key=lambda link: link[0])
                                   if url and off in boundaries and off + length in boundaries
                                   and start <= boundaries[off] < boundaries[off + length] <= end))

    def apply_targets(block, urls):
        contact = extract_contact(block) or ''
        contacts = [item.strip().lower() for item in contact.split(',') if item.strip().startswith('@')]
        return {value.lower() for value in (*extract_urls(block), *extract_emails(block), *urls, *contacts)}

    parts, targets = [], []
    for i, (start, number) in enumerate(markers):
        end = markers[i + 1][0] if i + 1 < len(markers) else len(text)
        if i == len(markers) - 1:
            for separator in reversed(list(re.finditer(r'\r?\n[ \t]*\r?\n', text[start:end]))):
                paragraph_start = start + separator.end()
                paragraph = text[paragraph_start:end]
                found = apply_targets(paragraph, links_in(paragraph_start, end))
                tags_only = (bool(re.fullmatch(r'(?:\s|[#@][\w]+)+', paragraph)) and
                             all(mention[1:].lower() == source
                                 for mention in re.findall(r'@\w+', paragraph)))
                if found and not tags_only and any(_telegram_target(value, source) is not False for value in found):
                    break
                end = start + separator.start()
        urls = links_in(start, end)
        block = _MARKER.sub('', text[start:end], count=1).strip()
        found = apply_targets(block, urls)
        if not found:
            return []
        parts.append(DigestPart(number, block, urls, header))
        targets.append(found)
    if all(len(part.text.splitlines()) == 1 for part in parts):
        if any(not any(_vacancy_target(value, source) for value in found) for found in targets):
            return []
    return parts if len(set.union(*targets)) > 1 else []
