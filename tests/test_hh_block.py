import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from part_hh import parser, runner
from part_hh.block import report_block
from part_hh.nanny import run_nanny


class MetaDB:
    def __init__(self):
        self.meta = {}

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value


def context():
    return SimpleNamespace(db=MetaDB(), log=logging.getLogger(__name__),
                           notifier=SimpleNamespace(send=AsyncMock()))


@pytest.mark.parametrize("url,body", [
    ("https://hh.ru/", "Подтвердите, что вы не робот"),
    ("https://hh.ru/", "Подозрительная активность"),
    ("https://hh.ru/captcha?x=1", ""),
    ("https://hh.ru/challenge", ""),
    ("https://hh.ru/", "403 Forbidden"),
    ("https://hh.ru/account/login", ""),
])
def test_block_markers(url, body):
    assert parser.blocked_content(url, body)


@pytest.mark.parametrize("url,body", [
    ("https://hh.ru/search/vacancy", "Рекрутер, удалённая работа"),
    ("https://hh.ru/vacancy/403", "Зарплата 403 рубля"),
    ("", ""), ("", "captcha developer"),
])
def test_normal_content(url, body):
    assert not parser.blocked_content(url, body)


def test_block_alert_deduplicated():
    ctx = context()
    async def run():
        await report_block(ctx)
        await report_block(ctx)
    asyncio.run(run())
    assert ctx.db.get_meta("hh_blocked")
    assert ctx.notifier.send.await_count == 1


def test_paused_ticks_do_not_open_hh(monkeypatch):
    ctx = context()
    ctx.db.set_meta("hh_blocked", "now")
    browser = AsyncMock(side_effect=AssertionError("HH called"))
    monkeypatch.setattr(runner, "hh_page", browser)
    async def run():
        await runner.run_hh_cycle(ctx, screen_only=True)
        await runner.apply_single(ctx, "123")
        await run_nanny(ctx)
    asyncio.run(run())
    browser.assert_not_called()


def test_detection_exception_is_not_block():
    ctx = context()
    page = SimpleNamespace(url="https://hh.ru/", locator=lambda _: SimpleNamespace(
        inner_text=AsyncMock(side_effect=TimeoutError())))
    assert not asyncio.run(parser.is_blocked(page))
    assert not ctx.db.get_meta("hh_blocked")


@pytest.mark.parametrize("body, expected", [
    ("402\n403\n404", False),
    ("офис 403", False),
    ("403 Forbidden", True),
    ("Ошибка 403. Доступ запрещён", True),
    ("Доступ ограничен", True),
])
def test_403_requires_block_context(body, expected):
    assert parser.blocked_content("https://hh.ru/", body) is expected


def test_guarded_page_propagates_block_without_reporting(monkeypatch):
    from contextlib import asynccontextmanager

    ctx = context()

    @asynccontextmanager
    async def page():
        yield object()

    monkeypatch.setattr(runner, "hh_page", page)
    report = AsyncMock()
    monkeypatch.setattr(runner, "report_block", report)

    async def run():
        with pytest.raises(parser.HHBlocked):
            async with runner._guarded_page(ctx):
                raise parser.HHBlocked()

    asyncio.run(run())
    report.assert_not_awaited()
