import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from core.config import Config, HhCfg, HhSearchCfg
from part_hh import parser


@pytest.mark.parametrize('delay', [[0, 0], [-1, 5]])
def test_page_delay_rejects_less_than_one_second(delay):
    with pytest.raises(ValueError, match='не менее 1 секунды'):
        HhCfg(page_delay_seconds=delay)


def test_page_delay_accepts_default_range():
    assert HhCfg(page_delay_seconds=[15, 45]).page_delay_seconds == [15, 45]


@pytest.mark.parametrize(('pages', 'ids', 'seen', 'maximum', 'share', 'expected'), [
    (1, [], set(), 1, 1.0, 'empty'),
    (1, ['1', '2'], {'1', '2'}, 3, 1.0, 'seen'),
    (1, ['1', '2', '3', '4', '5'], {'1', '2', '3'}, 3, 0.8, None),
    (1, ['1', '2', '3', '4', '5'], {'1', '2', '3', '4'}, 3, 0.8, 'seen'),
    (1, ['1', '2', '3', '4', '5'], {'1', '2', '3', '4', '5'}, 3, 0.8, 'seen'),
    (1, ['1'], set(), 2, 1.0, None),
    (2, ['1'], set(), 2, 1.0, 'max_pages'),
    (1, ['1'], set(), 1, 1.0, 'max_pages'),
    (1, ['1', '1', '2'], {'1'}, 2, 0.6, None),
    (1, ['1'], {'1'}, 1, 1.0, 'seen'),
])
def test_stop_reason(pages, ids, seen, maximum, share, expected):
    assert parser.page_stop_reason(pages, ids, seen, max_pages=maximum, stop_seen_share=share) == expected


def test_page_url():
    search = HhSearchCfg(extra_params={'page': '19', 'order_by': 'publication_time'})
    first = parser.build_search_url('https://hh.ru', search)
    assert 'page' not in parse_qs(urlsplit(first).query)
    assert first == parser.build_search_url('https://hh.ru', search, page=0)
    assert parse_qs(urlsplit(parser.build_search_url('https://hh.ru', search, page=2)).query)['page'] == ['2']


class Locator:
    def __init__(self, items):
        self.items = items

    @property
    def first(self):
        return self

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return Card(self.items[index])

    async def get_attribute(self, name):
        return self.items[0]['href']

    async def inner_text(self):
        return self.items[0]['text']


class Card:
    def __init__(self, vid):
        self.vid = vid

    def locator(self, selector):
        if selector == parser.SEL_TITLE:
            return Locator([{'href': f'https://external.example/vacancy/{self.vid}', 'text': f'Title {self.vid}'}])
        return Locator([{'text': 'Company'}])


class Page:
    def __init__(self):
        self.cards = []

    def locator(self, selector):
        assert selector == parser.SEL_CARD
        return Locator(self.cards)


def collect(monkeypatch, pages, *, seen=(), blocked=None, error=parser.HHBlocked, **kwargs):
    page = Page()
    urls, sleeps = [], []

    async def guard(page, url, **_kwargs):
        urls.append(url)
        index = len(urls) - 1
        if index == blocked:
            raise error('blocked')
        page.cards = pages[index]

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(parser, '_goto_guarded', guard)
    monkeypatch.setattr(parser.random, 'uniform', lambda low, high: low)
    async def run():
        return await parser.collect_vacancies(page, 'https://hh.ru', HhSearchCfg(),
                                              is_seen=lambda vid: vid in seen, sleep=sleep, **kwargs)
    return run, urls, sleeps


def test_collect_seen_and_duplicates(monkeypatch):
    stats = {}
    run, urls, sleeps = collect(monkeypatch, [['1', '2'], ['2', '3', '4'], ['5']],
                                seen={'2', '3'}, max_pages=5, stop_seen_share=0.6, page_delay=(3, 5), stats=stats)
    result = asyncio.run(run())
    assert [v['id'] for v in result] == ['1', '2', '3', '4']
    assert result[0] == {'id': '1', 'title': 'Title 1', 'company': 'Company', 'url': 'https://hh.ru/vacancy/1'}
    assert len(urls) == 2 and sleeps == [3]
    assert stats == {'pages': 2, 'cards': 4, 'new': 2, 'stop': 'seen'}


def test_collect_stops_on_all_seen_page(monkeypatch):
    run, urls, sleeps = collect(monkeypatch, [['1'], ['2', '3'], ['4']],
                                seen={'2', '3'}, max_pages=5)
    assert [v['id'] for v in asyncio.run(run())] == ['1', '2', '3']
    assert len(urls) == 2 and len(sleeps) == 1


def test_collect_all_new_stops_at_max(monkeypatch):
    run, urls, sleeps = collect(monkeypatch, [['1'], ['2'], ['3']], max_pages=2)
    assert [v['id'] for v in asyncio.run(run())] == ['1', '2']
    assert len(urls) == 2 and len(sleeps) == 1


def test_collect_empty_page(monkeypatch):
    run, urls, sleeps = collect(monkeypatch, [['1'], []], max_pages=5)
    assert [v['id'] for v in asyncio.run(run())] == ['1']
    assert len(urls) == 2 and len(sleeps) == 1


@pytest.mark.parametrize(('error', 'reason'), [(parser.HHBlocked, 'captcha'),
                                                (parser.HHLoggedOut, 'logged_out'),
                                                (parser.HHCheckUnknown, 'unknown')])
def test_collect_block_propagates(monkeypatch, error, reason):
    stats = {}
    run, urls, sleeps = collect(monkeypatch, [['1'], ['2'], ['3']], max_pages=5, blocked=1,
                                error=error, stats=stats)
    with pytest.raises(error) as caught:
        asyncio.run(run())
    assert [card['id'] for card in caught.value.collected] == ['1']
    assert stats == {'pages': 1, 'cards': 1, 'new': 1, 'stop': reason}
    assert len(urls) == 2 and len(sleeps) == 1


def test_collect_first_page_block_unchanged(monkeypatch):
    stats = {}
    run, urls, sleeps = collect(monkeypatch, [['1']], blocked=0, stats=stats)
    with pytest.raises(parser.HHBlocked) as caught:
        asyncio.run(run())
    assert getattr(caught.value, 'collected', []) == []
    assert stats == {} and len(urls) == 1 and not sleeps


def test_collect_defaults(monkeypatch):
    run, urls, sleeps = collect(monkeypatch, [['1'], ['2']])
    assert [v['id'] for v in asyncio.run(run())] == ['1']
    assert urls == [parser.build_search_url('https://hh.ru', HhSearchCfg())]
    assert not sleeps


def test_paging_config_defaults_and_yaml():
    defaults = Config().hh
    assert (defaults.max_pages_per_pass, defaults.page_delay_seconds, defaults.stop_seen_share) == (5, [15, 45], 1.0)
    with (Path(__file__).resolve().parents[1] / 'config/config.yaml').open(encoding='utf-8') as fh:
        hh = HhCfg.model_validate(yaml.safe_load(fh)['hh'])
    assert (hh.max_pages_per_pass, hh.page_delay_seconds, hh.stop_seen_share) == (5, [15, 45], 1.0)
