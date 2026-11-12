"""Pure contact extraction and redaction for prompts sent to language models."""
import re

from core.contacts import EMAIL_RE, TG_RE
from core.letter_guard import PHONE_RE
from core.text_match import TG_SERVICE_PATHS


class _Contact(str):
    def __new__(cls, value, kind):
        obj = super().__new__(cls, value)
        obj.kind = kind
        return obj


def private_values(profiles) -> list[str]:
    """Collect typed contact values from a mapping or iterable of profiles."""
    result = []
    for profile in profiles.values() if hasattr(profiles, 'values') else profiles:
        contacts = getattr(profile, 'contacts', {})
        if isinstance(contacts, dict):
            for kind, value in contacts.items():
                if kind in ('email', 'phone', 'telegram', 'linkedin', 'github', 'website') and isinstance(value, str) and value.strip():
                    result.append(_Contact(value.strip(), kind))
    return result


def _pattern(value, kind):
    if kind == 'email' or (not kind and '@' in value and not value.startswith('@')):
        return r'(?<![\w.+-])' + re.escape(value) + r'(?![\w-]|\.(?=[\w-]))', 'EMAIL'
    if kind == 'phone' or (not kind and re.fullmatch(r'[+\d\s().-]+', value)):
        digits = re.sub(r'\D', '', value)
        if len(digits) < 7:
            return None, None
        national = digits[-10:] if len(digits) >= 10 else digits
        number = r'[\s().-]*'.join(map(re.escape, national))
        return r'(?<![\w\d])(?:\+\d{1,3}[\s().-]*|[78][\s().-]*)?' + number + r'(?!\w|[().-]\d)', 'PHONE'
    if kind == 'telegram' or (not kind and (value.startswith('@') or re.match(r'(?:https?://)?t\.me/', value, re.I))):
        handle = re.sub(r'^(?:(?:https?://)?(?:www\.)?t\.me/|@)', '', value, flags=re.I).rstrip('/')
        if not re.fullmatch(r'[\w]+', handle):
            return None, None
        return r'(?<![\w@.])(?:(?:https?://)?(?:www\.)?t\.me/|@)' + re.escape(handle) + r'(?![\w/])', 'TELEGRAM'
    normalized = re.sub(r'^(?:https?://)?(?:www\.)?', '', value, flags=re.I).rstrip('/')
    if not normalized:
        return None, None
    return r'(?<![\w@./-])(?:https?://)?(?:www\.)?' + re.escape(normalized) + r'/?(?![\w/-]|\.(?=\w))', 'LINK'


def mask_private(text: str, values: list[str]) -> tuple[str, int]:
    patterns = []
    for value in sorted((v for v in values if isinstance(v, str) and v.strip()), key=len, reverse=True):
        pattern, label = _pattern(value.strip(), getattr(value, 'kind', None))
        if pattern:
            patterns.append((re.compile(pattern, re.I), label))
    spans = []
    for pattern, label in patterns:
        for match in pattern.finditer(text):
            if not any(match.start() < end and match.end() > start for start, end, _ in spans):
                spans.append((match.start(), match.end(), label))
    for start, end, label in sorted(spans, reverse=True):
        text = text[:start] + f'[{label}]' + text[end:]
    return text, len(spans)


_TG_LINK = re.compile(r'(?<![\w.@])(?:https?://)?(?:www\.)?t\.me/([a-zA-Z][a-zA-Z0-9_]{2,31})(?![\w/])', re.I)
_PHONE = re.compile(r'(?<![\w\d])\+\d(?:[ \t().-]*\d){6,14}(?!\w|[().-]\d)')
_LOCAL_PHONE = re.compile(r'(?<![\w\d])\d(?:[ \t().-]*\d){6,14}(?!\w|[().-]\d)')
_URL = re.compile(r'(?<![\w@.])(?:(?:https?://|www\.)[^\s<>]+|(?:linkedin\.com|github\.com|t\.me)/[^\s<>]+)', re.I)
_LABELED_DOMAIN = re.compile(r'(?im)^[ \t]*(?:site|website|portfolio|сайт|портфолио)(?:[ \t]*:[ \t]*|[ \t]+)(?P<url>[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d+)?(?:/[^\s<>]*)?)', re.I)
_DOMAIN_VALUE = re.compile(r'[^\s]+')
_PHONE_LABEL = re.compile(r'(?im)^[ \t]*(?:phone|tel|mobile|whatsapp|телефон|тел|моб)\b[ \t]*:?[ \t]*')


def mask_all_contacts(text: str) -> tuple[str, dict]:
    """Mask contacts in a CV and extract first recognizable value of each kind."""
    spans = []
    contacts = {}

    def add(match, kind, label, value=None):
        start, end = match.span()
        if any(start < e and end > s for s, e, _ in spans):
            return
        spans.append((start, end, label))
        contacts.setdefault(kind, value if value is not None else match.group().rstrip('.,;:!?'))

    for match in EMAIL_RE.finditer(text):
        add(match, 'email', 'EMAIL')
    for match in _TG_LINK.finditer(text):
        if match.group(1).lower() not in TG_SERVICE_PATHS:
            add(match, 'telegram', 'TELEGRAM', '@' + match.group(1))
    header_end = sum(len(line) for line in text.splitlines(keepends=True)[:15])
    header_handle = None
    for match in TG_RE.finditer(text):
        before = text[max(0, match.start() - 30):match.start()]
        labeled = re.search(r'(?:telegram|tg|телеграмм?|тг)\s*[:：\-–—]?\s*$', before, re.I)
        old = contacts.get('telegram')
        add(match, 'telegram', 'TELEGRAM')
        if not labeled and old is None:
            contacts.pop('telegram', None)
            if match.start() < header_end and header_handle is None and match.group()[1:].lower() not in TG_SERVICE_PATHS:
                header_handle = match.group()
    if 'telegram' not in contacts and header_handle:
        contacts['telegram'] = header_handle
    for regex in (_URL, _LABELED_DOMAIN):
        for match in regex.finditer(text):
            if regex is _LABELED_DOMAIN:
                start, end = match.span('url')
                match = _DOMAIN_VALUE.match(text, start, end)
            url = match.group().rstrip('.,;:!?')
            domain = re.sub(r'^(?:https?://)?(?:www\.)?', '', url, flags=re.I).split('/')[0].lower()
            kind = 'linkedin' if domain == 'linkedin.com' else 'github' if domain == 'github.com' else 'website'
            add(match, kind, 'LINK', url)
    for regex in (PHONE_RE, _PHONE):
        for match in regex.finditer(text):
            add(match, 'phone', 'PHONE')
    for label in _PHONE_LABEL.finditer(text):
        line_end = text.find('\n', label.end())
        line_end = len(text) if line_end < 0 else line_end
        for match in _LOCAL_PHONE.finditer(text, label.end(), line_end):
            add(match, 'phone', 'PHONE')
    for start, end, label in sorted(spans, reverse=True):
        text = text[:start] + f'[{label}]' + text[end:]
    return text, contacts
