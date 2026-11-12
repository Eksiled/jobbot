import asyncio
import logging
from urllib.error import HTTPError

import pytest

from core.config import Config, LinkedInCfg
from part_linkedin.source import GuestHttpSource, LinkedInUnavailable, make_source


def test_config_uses_linkedin_guest_defaults():
    cfg = Config()
    assert isinstance(cfg.linkedin, LinkedInCfg)
    assert cfg.linkedin.queries == []
    assert cfg.linkedin.proxy is None


def test_factory():
    assert isinstance(make_source(LinkedInCfg()), GuestHttpSource)
    with pytest.raises(ValueError):
        make_source(LinkedInCfg(source='unknown'))


def test_http_errors_and_end(monkeypatch):
    def error(code):
        def fail(request, timeout):
            raise HTTPError(request.full_url, code, 'error', {}, None)
        return fail
    monkeypatch.setattr('part_linkedin.source.urlopen', error(429))
    with pytest.raises(LinkedInUnavailable):
        asyncio.run(GuestHttpSource().search('a', 'b', 'r86400', 0))
    monkeypatch.setattr('part_linkedin.source.urlopen', error(404))
    assert asyncio.run(GuestHttpSource().fetch_detail('1')) is None
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return b'  '
    monkeypatch.setattr('part_linkedin.source.urlopen', lambda request, timeout: Response())
    assert asyncio.run(GuestHttpSource().search('a', 'b', 'r86400', 0)) == []


def test_partial_search_parse_warns_with_skipped_count(monkeypatch, caplog):
    html = '''<li data-entity-urn="urn:li:jobPosting:1"><h3 class="base-search-card__title">Recruiter</h3></li>
    <li><div data-entity-urn="urn:li:jobPosting:2"></div></li>
    <li><div data-entity-urn="urn:li:jobPosting:3"></div></li>'''
    monkeypatch.setattr('part_linkedin.source._get', lambda url: html)
    with caplog.at_level(logging.WARNING):
        cards = asyncio.run(GuestHttpSource().search('a', 'b', 'r86400', 0))
    assert [card.linkedin_id for card in cards] == ['1']
    assert 'skipped 2 cards vs 1 parsed' in caplog.text
    assert 'selectors.yaml' in caplog.text


def test_markup_change_has_dedicated_exception(monkeypatch):
    from part_linkedin.source import LinkedInMarkupChanged

    monkeypatch.setattr('part_linkedin.source._get', lambda url: '<html>' + 'x' * 60 + '</html>')
    with pytest.raises(LinkedInMarkupChanged, match='unexpected search response'):
        asyncio.run(GuestHttpSource().search('a', 'b', 'r604800', 0))
    assert LinkedInCfg().posted_within == 'r604800'
