import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import NegationCfg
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
                           notifier=SimpleNamespace(send=AsyncMock()),
                           app=SimpleNamespace(cfg=SimpleNamespace(hh=None)))


@pytest.mark.parametrize("url,body", [
    ("https://hh.ru/", "Подтвердите, что вы не робот"),
    ("https://hh.ru/", "Я не робот"),
    ("https://hh.ru/", "Подтвердите: Я не робот"),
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


@pytest.mark.parametrize("body", [
    "невы не роботизированный", "are you a robots", "робототехника",
    "Автоматизация роботизированных процессов", "Я не роботизированный", "не роботы",
])
def test_strong_markers_require_word_boundaries(body):
    assert not parser.blocked_content("https://hh.ru/", body)


SMARTCAPTCHA_SELECTORS = (
    'iframe[src*="smartcaptcha"]',
    'iframe[src*="captcha-api.yandex"]',
    '[class*="smart-captcha"]',
)


def fake_block_page(widget=None, visible=False, body="Рекрутер, удалённая работа", vacancy=True):
    def locator(selector):
        if selector == "body":
            return SimpleNamespace(inner_text=AsyncMock(return_value=body))
        if selector == parser.SEL_VAC_TITLE:
            return SimpleNamespace(count=AsyncMock(return_value=int(vacancy)))
        if selector == "title, h1":
            return SimpleNamespace(all_text_contents=AsyncMock(return_value=["Рекрутер"]))
        matched = widget is not None and widget in selector
        return SimpleNamespace(
            count=AsyncMock(return_value=int(matched)),
            nth=lambda _: SimpleNamespace(is_visible=AsyncMock(return_value=visible)),
        )
    return SimpleNamespace(url="https://hh.ru/vacancy/123", locator=locator)


@pytest.mark.parametrize("selector", SMARTCAPTCHA_SELECTORS)
@pytest.mark.parametrize("visible", [True, False])
def test_smartcaptcha_widget_visibility(selector, visible):
    page = fake_block_page(widget=selector, visible=visible)
    assert asyncio.run(parser.is_blocked(page)) is visible


def test_vacancy_with_robotics_is_not_blocked():
    page = fake_block_page(body="Вакансия: робототехника")
    assert asyncio.run(parser.is_blocked(page)) is False


def test_robot_phrase_in_vacancy_body_is_not_blocked():
    page = fake_block_page(body="Подтвердите: Я не робот")
    assert asyncio.run(parser.is_blocked(page)) is False


def test_robot_phrase_on_non_vacancy_page_is_blocked():
    page = fake_block_page(body="Я не робот", vacancy=False)
    assert asyncio.run(parser.is_blocked(page)) is True


def test_locator_exception_is_unknown(caplog):
    def locator(_selector):
        raise RuntimeError("locator failed")

    page = SimpleNamespace(url="https://hh.ru/", locator=locator)
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(parser.is_blocked(page)) is None
    assert "HH block check failed" in caplog.text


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
    ctx.app = SimpleNamespace(profile=SimpleNamespace(headline='Recruiter', filter_keywords=['recruiter']))
    ctx.db.set_meta("hh_blocked", "now")
    browser = AsyncMock(side_effect=AssertionError("HH called"))
    monkeypatch.setattr(runner, "hh_page", browser)
    async def run():
        await runner.run_hh_cycle(ctx, screen_only=True)
        await runner.apply_single(ctx, "123")
        await run_nanny(ctx)
    asyncio.run(run())
    browser.assert_not_called()


def test_detection_exception_is_unknown():
    ctx = context()
    page = SimpleNamespace(url="https://hh.ru/", locator=lambda _: SimpleNamespace(
        inner_text=AsyncMock(side_effect=TimeoutError())))
    assert asyncio.run(parser.is_blocked(page)) is None
    assert not ctx.db.get_meta("hh_blocked")


def test_guarded_navigation_stops_on_unknown(monkeypatch):
    page = SimpleNamespace(url="https://hh.ru/", goto=AsyncMock(), wait_for_timeout=AsyncMock())
    monkeypatch.setattr(parser, "is_blocked", AsyncMock(return_value=None))
    with pytest.raises(parser.HHCheckUnknown, match="unknown"):
        asyncio.run(parser._goto_guarded(page, page.url, wait_ms=0, block_msg="blocked"))


def test_cycle_unknown_skips_without_crash_alert(monkeypatch):
    from contextlib import asynccontextmanager

    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(
                              tg_monitor=SimpleNamespace(filter=SimpleNamespace(negation=NegationCfg())),
                              hh=SimpleNamespace(search=SimpleNamespace(professional_role=[1])), resumes=[])),
                          notifier=SimpleNamespace(send=AsyncMock()), db=Mock(), log=Mock(),
                          textgen=object(), hh_deferred_active=False, hh_pending={}, hh_pending_key='', run_id='run')
    ctx.db.get_meta.return_value = None
    @asynccontextmanager
    async def page(_ctx):
        yield object()
    monkeypatch.setattr(runner, 'paused', lambda ctx: False)
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock(side_effect=parser.HHCheckUnknown()))
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    ctx.db.hh_release_unsent_batch.assert_called_once_with('run')
    ctx.log.warning.assert_called_once()
    ctx.log.exception.assert_not_called()
    ctx.notifier.send.assert_not_awaited()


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
    async def page(cfg=None):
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
