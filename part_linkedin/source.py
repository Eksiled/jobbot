import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from core.sources_autoenable import PROBE_OK, PROBE_UNKNOWN, PROBE_UNREACHABLE

_LOG = logging.getLogger(__name__)

@dataclass
class LinkedInVacancy:
    linkedin_id: str
    title: str
    company: str
    company_slug: str
    location: str
    url: str
    posted_at: str | None
    salary: str

@dataclass
class LinkedInDetail:
    description: str
    salary: str
    criteria: dict[str, str]
    location: str

class LinkedInUnavailable(RuntimeError):
    pass

class LinkedInMarkupChanged(LinkedInUnavailable):
    pass

class LinkedInSource(Protocol):
    async def search(self, keywords: str, location: str, posted_within: str, start: int) -> list[LinkedInVacancy]: ...
    async def fetch_detail(self, linkedin_id: str) -> LinkedInDetail | None: ...

_HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36', 'Accept-Language': 'en-US,en;q=0.9'}
_SEARCH_URL = 'https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?'
PROBE_TIMEOUT = 10

def _get(url, detail=False):
    request = Request(url, headers=_HEADERS)
    try:
        with urlopen(request, timeout=20) as response:
            return response.read().decode('utf-8')
    except HTTPError as exc:
        if detail and exc.code in (404, 410):
            return None
        raise LinkedInUnavailable(f'HTTP {exc.code}') from exc
    except (URLError, TimeoutError, OSError, UnicodeError) as exc:
        raise LinkedInUnavailable(type(exc).__name__) from exc

class GuestHttpSource:
    async def search(self, keywords, location, posted_within, start):
        from part_linkedin.logic import is_challenge_page, parse_search_with_skipped
        query = urlencode({'keywords': keywords, 'location': location, 'f_TPR': posted_within, 'start': start})
        html = await asyncio.to_thread(_get, _SEARCH_URL + query)
        if is_challenge_page(html):
            raise LinkedInUnavailable('challenge page')
        if len(html.strip()) < 50:
            return []
        cards, skipped = parse_search_with_skipped(html)
        if skipped:
            _LOG.warning('[linkedin] skipped %s cards vs %s parsed; check selectors.yaml', skipped, len(cards))
        if not cards:
            raise LinkedInMarkupChanged('unexpected search response')
        return cards

    async def fetch_detail(self, linkedin_id):
        from part_linkedin.logic import is_challenge_page, parse_detail
        if not str(linkedin_id).isdigit():
            raise ValueError('invalid LinkedIn id')
        html = await asyncio.to_thread(_get, 'https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/' + str(linkedin_id), True)
        if html is None:
            return None
        if is_challenge_page(html):
            raise LinkedInUnavailable('challenge page')
        return parse_detail(html) or LinkedInDetail('', '', {}, '')

def classify_probe(status, body, network_error):
    """Вердикт пробы гостевого поиска (чистая функция): PROBE_OK | PROBE_UNREACHABLE | PROBE_UNKNOWN (`core.sources_autoenable`).

    429 = доступен (временный лимит, не блокировка); 200 со страницей-заглушкой/логином = блокировка;
    нет соединения/таймаут = недоступен; 5xx и прочее — не вердикт.
    """
    from part_linkedin.logic import is_challenge_page
    if network_error:
        return PROBE_UNREACHABLE
    if status == 429:
        return PROBE_OK
    if status == 200:
        return PROBE_UNREACHABLE if is_challenge_page(body or '') else PROBE_OK
    if status in (401, 403, 451, 999):
        return PROBE_UNREACHABLE
    return PROBE_UNKNOWN

def probe_guest_search(opener=urlopen):
    """Один запрос гостевого поиска тем же путём, что и сбор (без логина, с таймаутом). Блокирующая — звать в потоке."""
    url = _SEARCH_URL + urlencode({'keywords': 'recruiter', 'location': 'Worldwide', 'f_TPR': 'r86400', 'start': 0})
    try:
        with opener(Request(url, headers=_HEADERS), timeout=PROBE_TIMEOUT) as response:
            return classify_probe(response.status, response.read().decode('utf-8', 'replace'), False)
    except HTTPError as exc:
        return classify_probe(exc.code, None, False)
    except (URLError, TimeoutError, OSError):
        return classify_probe(None, None, True)

def make_source(cfg) -> LinkedInSource:
    # A future BrowserSource can implement the same protocol here.
    if cfg.source == 'guest':
        return GuestHttpSource()
    raise ValueError(f'Unknown LinkedIn source: {cfg.source}')
