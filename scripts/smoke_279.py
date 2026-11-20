"""Offline smoke for HH search pagination (#279): two fake SERP pages, no network or DB writes."""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#279"
BASE_URL = "https://hh.ru"


class _Link:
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


class _Locator:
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


class _Card:
    def __init__(self, ident):
        self.ident = ident

    def locator(self, selector):
        from part_hh import parser

        if selector == parser.SEL_TITLE:
            return _Locator([_Link(f"Vacancy {self.ident}", f"{BASE_URL}/vacancy/{self.ident}")])
        if selector == parser.SEL_EMPLOYER:
            return _Locator([_Link(f"Company {self.ident}")])
        raise AssertionError(f"unexpected card selector: {selector}")


class _Page:
    def __init__(self, pages):
        self.pages = pages
        self.current = None
        self.loaded = []

    async def goto(self, url):
        self.current = self.pages[url]
        self.loaded.append(url)

    def locator(self, selector):
        from part_hh import parser

        if selector == parser.SEL_CARD:
            return _Locator([_Card(ident) for ident in self.current["ids"]])
        if selector == parser.SEL_PAGINATION_NEXT:
            href = self.current.get("next")
            return _Locator([_Link("Next", href)] if href else [])
        raise AssertionError(f"unexpected page selector: {selector}")


def check_279() -> list:
    from core.config import HhSearchCfg
    from part_hh import parser
    from scripts import smoke_live_checks as s

    cfg = HhSearchCfg(professional_role=[118], pages=2, max_cards_per_search=60)
    first = parser.build_search_url(BASE_URL, cfg)
    second = f"{BASE_URL}/search/vacancy?page=1"
    page = _Page({
        first: {"ids": [101, 102], "next": "/search/vacancy?page=1"},
        second: {"ids": [102, 103]},
    })

    async def goto(page_, url, **_kwargs):
        await page_.goto(url)

    with patch.object(parser, "_goto_guarded", goto), \
            patch.object(parser.asyncio, "sleep", AsyncMock()):
        result = asyncio.run(parser.collect_vacancies(page, BASE_URL, cfg))

    ids = [item["id"] for item in result]
    expected = ["101", "102", "103"]
    if ids != expected or len(page.loaded) != 2:
        return [s.fail(SECTION, "HH search pagination",
                       f"ids={ids}, page loads={len(page.loaded)}; expected {expected}, 2")]
    return [s.ok(SECTION, "HH search pagination",
                 "2 fake pages loaded; 3 unique cards; duplicate removed; network/DB untouched")]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    results = check_279()
    for result in results:
        print(result.line())
    return 0 if all(result.status == "ok" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
