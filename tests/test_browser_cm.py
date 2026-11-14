"""Контракт hh_page(): отдаёт страницу и ГАРАНТИРОВАННО закрывает браузер на выходе
(в т.ч. при исключении) — главный риск рефактора N3. Без реального Playwright:
подменяем launch_hh фейковыми pw/bctx и проверяем, что close()/stop() вызваны."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import part_hh.browser as browser
from core.config import HhCfg
from part_hh.browser import hh_page


class _FakePw:
    def __init__(self):
        self.stopped = False

    async def stop(self):
        self.stopped = True


class _FakeBctx:
    def __init__(self, pages):
        self.pages = pages
        self.closed = False
        self.new_page_called = False

    async def new_page(self):
        self.new_page_called = True
        return "new-page"

    async def close(self):
        self.closed = True


def _patch(monkeypatch, pages):
    pw, bctx = _FakePw(), _FakeBctx(pages)

    async def fake_launch(headless=True, cfg=None):
        return pw, bctx

    monkeypatch.setattr(browser, "launch_hh", fake_launch)
    return pw, bctx


def test_hh_page_yields_existing_page_and_tears_down(monkeypatch):
    pw, bctx = _patch(monkeypatch, pages=["page0"])

    async def run():
        async with hh_page() as p:
            assert p == "page0"
            assert not bctx.new_page_called   # есть готовая страница — новую не создаём

    asyncio.run(run())
    assert bctx.closed and pw.stopped


def test_hh_page_creates_page_when_none(monkeypatch):
    pw, bctx = _patch(monkeypatch, pages=[])

    async def run():
        async with hh_page() as p:
            assert p == "new-page"
            assert bctx.new_page_called

    asyncio.run(run())
    assert bctx.closed and pw.stopped


def test_hh_page_tears_down_on_exception(monkeypatch):
    pw, bctx = _patch(monkeypatch, pages=["page0"])

    async def run():
        async with hh_page():
            raise RuntimeError("boom")

    try:
        asyncio.run(run())
        raise AssertionError("исключение должно пробрасываться наружу")
    except RuntimeError:
        pass
    assert bctx.closed and pw.stopped   # teardown случился несмотря на исключение


def test_browser_locale_and_timezone_overrides(monkeypatch, tmp_path, caplog):
    context = SimpleNamespace(add_init_script=AsyncMock())
    launch = AsyncMock(return_value=context)
    pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
    monkeypatch.setattr(browser, 'HH_PROFILE_DIR', tmp_path)
    monkeypatch.setattr(browser, 'async_playwright', lambda: SimpleNamespace(start=AsyncMock(return_value=pw)))
    asyncio.run(browser.launch_hh(cfg=HhCfg()))
    assert 'locale' not in launch.call_args.kwargs
    assert 'timezone_id' not in launch.call_args.kwargs
    cfg = HhCfg(browser_locale='en-US', browser_timezone='UTC')
    asyncio.run(browser.launch_hh(cfg=cfg))
    assert launch.call_args.kwargs['locale'] == 'en-US'
    assert launch.call_args.kwargs['timezone_id'] == 'UTC'
    assert HhCfg(browser_timezone='Invalid/Zone').browser_timezone == ''
    assert 'Invalid HH browser timezone' in caplog.text
