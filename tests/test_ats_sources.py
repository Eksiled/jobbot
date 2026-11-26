import pytest

from core.config import AtsCfg
from part_ats.sources.himalayas import HimalayasSource
from part_ats.sources.jobicy import JobicySource


def test_himalayas_paginates_and_pauses_between_queries():
    cfg = AtsCfg(himalayas_max_pages=2, request_pause=[0, 0])
    urls, pauses = [], []
    def request(url):
        urls.append(url)
        return {'jobs': [{'guid': 'https://example.org/1', 'title': 'Role', 'applicationLink': 'https://example.org/apply'}] if len(urls) == 1 else []}
    source = HimalayasSource(cfg, pause=pauses.append, request=request)
    assert len(source.fetch(['Role', 'Other'])) == 1
    assert len(urls) == 3 and len(pauses) == 2
    assert 'page=1' in urls[0] and 'page=2' in urls[1]


def test_jobicy_cursor_and_known_stop():
    cfg = AtsCfg(jobicy_max_pages=3, request_pause=[0, 0])
    urls, pauses = [], []
    def request(url):
        urls.append(url)
        return {'jobs': [{'id': len(urls), 'jobTitle': 'Role', 'url': 'https://example.org/job'}],
                'hasMore': True, 'nextCursor': 'cursor +/&'}
    source = JobicySource(cfg, pause=pauses.append, request=request,
                          known=lambda ids: {'2'} if '2' in ids else set())
    assert len(source.fetch([])) == 2
    assert len(urls) == 2 and 'cursor=cursor+%2B%2F%26' in urls[1]
    assert pauses == [1]


def test_retry_after_rejects_invalid_and_caps_large_values():
    from part_ats.sources import _retry_after

    assert _retry_after('-1') is None
    assert _retry_after('garbage') is None
    assert _retry_after('999999999') == 86400


@pytest.mark.parametrize('source_class', [HimalayasSource, JobicySource])
def test_budget_stops_pagination_and_preserves_fetched(source_class):
    calls = []
    def request(url):
        calls.append(url)
        return {'jobs': [{'guid': '1', 'title': 'Role', 'applicationLink': 'https://example.org/job',
                          'id': 1, 'jobTitle': 'Role', 'url': 'https://example.org/job'}],
                'hasMore': True, 'nextCursor': 'next'}
    source = source_class(AtsCfg(request_pause=[0, 0]), pause=lambda _: None, request=request)
    budget = iter([True, False])
    source.budget = lambda: next(budget)
    assert len(source.fetch(['Role'])) == 1
    assert len(calls) == 1
