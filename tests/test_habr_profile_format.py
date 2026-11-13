import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from part_habr import client
from part_habr.logic import division_matches


def test_empty_divisions_accept_all():
    assert division_matches(SimpleNamespace(divisions=[]), [])
    assert division_matches(SimpleNamespace(divisions=['Engineer']), [])
    assert not division_matches(SimpleNamespace(divisions=['Engineer']), ['Recruiter'])


def test_habr_list_remote_filter_is_opt_in(monkeypatch):
    urls = []

    def get(url):
        urls.append(url)
        return json.dumps({'list': []})

    monkeypatch.setattr(client, '_get', get)
    asyncio.run(client.fetch_list_page('https://example.org', 1, 25))
    asyncio.run(client.fetch_list_page('https://example.org', 1, 25, True))
    assert 'remote' not in parse_qs(urlparse(urls[0]).query)
    assert parse_qs(urlparse(urls[1]).query)['remote'] == ['true']
