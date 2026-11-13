"""Public, unauthenticated Habr Career HTTP access."""
import asyncio
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class HabrUnavailable(RuntimeError):
    pass


def _get(url, vacancy=False):
    request = Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36',
        'Accept-Language': 'ru',
    })
    try:
        with urlopen(request, timeout=20) as response:
            return response.read().decode('utf-8')
    except HTTPError as exc:
        if vacancy and exc.code in (404, 410):
            return ''
        raise HabrUnavailable(f'HTTP {exc.code}') from exc
    except (URLError, TimeoutError, UnicodeError) as exc:
        raise HabrUnavailable(type(exc).__name__) from exc


async def fetch_list_page(base_url, page, per_page, remote_only=False):
    params = {'type': 'all', 'per_page': per_page, 'page': page}
    if remote_only:
        params['remote'] = 'true'
    query = urlencode(params)
    raw = await asyncio.to_thread(_get, f"{base_url.rstrip('/')}/api/frontend/vacancies?{query}")
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get('list'), list):
            raise ValueError('invalid list response')
        return payload
    except (ValueError, TypeError) as exc:
        raise HabrUnavailable(type(exc).__name__) from exc


async def fetch_vacancy_html(url):
    return await asyncio.to_thread(_get, url, True)
