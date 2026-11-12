import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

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

def _get(url, detail=False):
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36', 'Accept-Language': 'en-US,en;q=0.9'})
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
        html = await asyncio.to_thread(_get, 'https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?' + query)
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

def make_source(cfg) -> LinkedInSource:
    # A future BrowserSource can implement the same protocol here.
    if cfg.source == 'guest':
        return GuestHttpSource()
    raise ValueError(f'Unknown LinkedIn source: {cfg.source}')
