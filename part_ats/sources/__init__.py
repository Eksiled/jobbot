"""Source contracts and bounded anonymous HTTP requests."""
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SOURCE_TITLES = {'himalayas': 'Himalayas', 'jobicy': 'Jobicy'}
SOURCE_SITES = {'himalayas': 'himalayas.app', 'jobicy': 'jobicy.com'}
REMOTE_ONLY_SOURCES = {'himalayas', 'jobicy'}
_MAX_RESPONSE = 10 * 1024 * 1024


@dataclass
class BoardVacancy:
    source: str
    ext_id: str
    title: str
    company: str
    locations: tuple[str, ...]
    url: str
    posted_at: str | None
    salary: str | None
    description: str | None


class BoardSource(Protocol):
    name: str
    budget: object

    def fetch(self, queries: list[str]) -> list[BoardVacancy]: ...


class BoardUnavailable(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after(value):
    if not value:
        return None
    try:
        seconds = int(value)
        return min(seconds, 86400) if seconds >= 0 else None
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = (date - datetime.now(UTC)).total_seconds()
            return min(seconds, 86400) if seconds >= 0 else None
        except (TypeError, ValueError, OverflowError):
            return None


def get_json(url):
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; jobbot personal job search)'})
    try:
        with urlopen(request, timeout=20) as response:
            data = response.read(_MAX_RESPONSE + 1)
        if len(data) > _MAX_RESPONSE:
            raise BoardUnavailable('response too large')
        payload = json.loads(data)
        if not isinstance(payload, dict) or not isinstance(payload.get('jobs'), list):
            raise BoardUnavailable('invalid response structure')
        return payload
    except HTTPError as exc:
        raise BoardUnavailable(f'HTTP {exc.code}', _retry_after(exc.headers.get('Retry-After'))) from exc
    except (URLError, TimeoutError, OSError, ValueError, UnicodeError) as exc:
        raise BoardUnavailable(type(exc).__name__) from exc


def make_sources(cfg):
    from part_ats.sources.himalayas import HimalayasSource
    from part_ats.sources.jobicy import JobicySource

    factories = {'himalayas': HimalayasSource, 'jobicy': JobicySource}
    result = []
    for name in cfg.ats.feeds:
        if name not in factories:
            raise ValueError(f'unknown board source: {name}')
        result.append(factories[name](cfg.ats))
    return result
