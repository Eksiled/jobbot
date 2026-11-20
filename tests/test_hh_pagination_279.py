import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from core.config import HhSearchCfg
from part_hh import parser
from part_hh.parser import HHBlocked, collect_vacancies

BASE_URL = "https://hh.ru"


class FakeLink:
    def __init__(self, text="", href=None):
        self.text = text
        self.href = href
        self.first = self

    async def count(self):
        return 1

    async def inner_text(self):
        return self.text

    async def get_attribute(self, name):
        return self.href if name == "href" else None


class FakeLocator:
    def __init__(self, items=()):
        self.items = list(items)
        self.first = self

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    async def inner_text(self):
        return self.items[0].text if self.items else ""

    async def get_attribute(self, name):
        return await self.items[0].get_attribute(name) if self.items else None


class FakeCard:
    def __init__(self, ident, title=None, company=None):
        self.link = FakeLink(title or f"Vacancy {ident}", f"{BASE_URL}/vacancy/{ident}")
        self.company = company or f"Company {ident}"

    def locator(self, selector):
        if selector == parser.SEL_TITLE:
            return FakeLocator([self.link])
        if selector == parser.SEL_EMPLOYER:
            return FakeLocator([FakeLink(self.company)])
        raise AssertionError(f"unexpected card selector: {selector}")


class FakePage:
    def __init__(self, pages):
        self.pages = pages
        self.current = None
        self.loaded = []

    async def goto(self, url, **_kwargs):
        self.current = self.pages[url]
        self.loaded.append(url)

    def locator(self, selector):
        if selector == parser.SEL_CARD:
            return FakeLocator(self.current["cards"])
        if selector == parser.SEL_PAGINATION_NEXT:
            href = self.current.get("next")
            return FakeLocator([FakeLink("Next", href)] if href else [])
        raise AssertionError(f"unexpected page selector: {selector}")


def search(**kwargs):
    return HhSearchCfg(professional_role=[118], **kwargs)


def first_url(cfg):
    return parser.build_search_url(BASE_URL, cfg)


def fixture(monkeypatch, specs, cfg):
    pages = {}
    for index, spec in enumerate(specs):
        url = first_url(cfg) if index == 0 else spec["url"]
        pages[url] = {
            "cards": [FakeCard(ident) for ident in spec["ids"]],
            "next": spec.get("next"),
        }
    page = FakePage(pages)

    async def goto(page_, url, **_kwargs):
        await page_.goto(url)

    monkeypatch.setattr(parser, "_goto_guarded", goto)
    monkeypatch.setattr(parser.asyncio, "sleep", AsyncMock())
    return page


def test_collects_two_pages_dedupes_and_preserves_order(monkeypatch):
    cfg = search(pages=2)
    page = fixture(monkeypatch, [
        {"ids": [1, 2], "next": "/search/vacancy?page=1"},
        {"ids": [2, 3], "url": f"{BASE_URL}/search/vacancy?page=1"},
    ], cfg)

    result = asyncio.run(collect_vacancies(page, BASE_URL, cfg))

    assert [item["id"] for item in result] == ["1", "2", "3"]
    assert len(page.loaded) == 2
    parser.asyncio.sleep.assert_awaited_once()


def test_one_page_keeps_old_behavior(monkeypatch):
    cfg = search(pages=1)
    page = fixture(monkeypatch, [
        {"ids": [1], "next": "/search/vacancy?page=1"},
        {"ids": [2], "url": f"{BASE_URL}/search/vacancy?page=1"},
    ], cfg)

    result = asyncio.run(collect_vacancies(page, BASE_URL, cfg))

    assert [item["id"] for item in result] == ["1"]
    assert len(page.loaded) == 1
    parser.asyncio.sleep.assert_not_awaited()


def test_stops_without_next_pager(monkeypatch):
    cfg = search(pages=3)
    page = fixture(monkeypatch, [{"ids": [1, 2]}], cfg)

    result = asyncio.run(collect_vacancies(page, BASE_URL, cfg))

    assert [item["id"] for item in result] == ["1", "2"]
    assert len(page.loaded) == 1


@pytest.mark.parametrize("href", [
    "https://example.com/search/vacancy?page=1",
    "/vacancy/123",
])
def test_invalid_next_href_keeps_cards_and_warns(monkeypatch, caplog, href):
    cfg = search(pages=2)
    page = fixture(monkeypatch, [{"ids": [1], "next": href}], cfg)

    with caplog.at_level(logging.WARNING, logger=parser.__name__):
        result = asyncio.run(collect_vacancies(page, BASE_URL, cfg))

    assert [item["id"] for item in result] == ["1"]
    assert len(page.loaded) == 1
    assert "pagination" in caplog.text.lower()


def test_page_cap_limits_loads(monkeypatch):
    cfg = search(pages=2)
    page = fixture(monkeypatch, [
        {"ids": [1], "next": "/search/vacancy?page=1"},
        {"ids": [2], "url": f"{BASE_URL}/search/vacancy?page=1", "next": "/search/vacancy?page=2"},
        {"ids": [3], "url": f"{BASE_URL}/search/vacancy?page=2"},
    ], cfg)

    result = asyncio.run(collect_vacancies(page, BASE_URL, cfg))

    assert [item["id"] for item in result] == ["1", "2"]
    assert len(page.loaded) == 2


def test_card_cap_stops_mid_page(monkeypatch):
    cfg = search(pages=3, max_cards_per_search=3)
    page = fixture(monkeypatch, [
        {"ids": [1, 2], "next": "/search/vacancy?page=1"},
        {"ids": [3, 4], "url": f"{BASE_URL}/search/vacancy?page=1", "next": "/search/vacancy?page=2"},
        {"ids": [5], "url": f"{BASE_URL}/search/vacancy?page=2"},
    ], cfg)

    result = asyncio.run(collect_vacancies(page, BASE_URL, cfg))

    assert [item["id"] for item in result] == ["1", "2", "3"]
    assert len(page.loaded) == 2


def test_blocked_second_page_propagates(monkeypatch):
    cfg = search(pages=2)
    page = fixture(monkeypatch, [
        {"ids": [1], "next": "/search/vacancy?page=1"},
        {"ids": [2], "url": f"{BASE_URL}/search/vacancy?page=1"},
    ], cfg)

    async def goto(page_, url, **_kwargs):
        if page_.loaded:
            raise HHBlocked("captcha")
        await page_.goto(url)

    monkeypatch.setattr(parser, "_goto_guarded", goto)

    with pytest.raises(HHBlocked, match="captcha"):
        asyncio.run(collect_vacancies(page, BASE_URL, cfg))


def test_config_defaults_explicit_and_invalid_values():
    cfg = HhSearchCfg()
    assert cfg.pages == 2
    assert cfg.max_cards_per_search == 60

    explicit = HhSearchCfg(pages=4, max_cards_per_search=100)
    assert explicit.pages == 4
    assert explicit.max_cards_per_search == 100

    for values in ({"pages": 0}, {"pages": -1}, {"max_cards_per_search": 0},
                   {"max_cards_per_search": -1}):
        with pytest.raises(ValidationError):
            HhSearchCfg(**values)
