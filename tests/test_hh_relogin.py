"""Детект разлогина HH + алерт/пауза (без браузера)."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import part_hh.apply as hh_apply
from part_hh.browser import is_logged_out
from part_hh.parser import HHLoggedOut, fetch_vacancy_text, is_login_redirect


def _page(menu_count: int, login_count: int, login_visible: bool = True):
    page = MagicMock()

    def locate(sel):
        loc = MagicMock()
        low = sel.lower()
        if "loginbutton" in low or "account" in low:  # кнопка/ссылка входа
            loc.count = AsyncMock(return_value=login_count)
            loc.nth = MagicMock(return_value=MagicMock(
                is_visible=AsyncMock(return_value=login_visible)))
        else:  # меню соискателя (applicantProfile / resumes / userName)
            loc.count = AsyncMock(return_value=menu_count)
        return loc

    page.locator.side_effect = locate
    return page


def test_logged_in_is_not_logged_out():
    assert asyncio.run(is_logged_out(_page(menu_count=1, login_count=0))) is False


def test_explicit_logout_detected():
    # нет меню соискателя + ВИДИМАЯ кнопка входа → разлогин
    assert asyncio.run(is_logged_out(_page(menu_count=0, login_count=1))) is True


def test_transient_page_is_not_treated_as_logout():
    # ни меню, ни кнопки входа (страница грузится) → НЕ разлогин (консервативно, класс B)
    assert asyncio.run(is_logged_out(_page(menu_count=0, login_count=0))) is False


def test_hidden_login_button_is_not_logout():
    # кнопка входа есть в DOM, но СКРЫТА (мобильное меню/недогруз) → НЕ разлогин (класс B)
    assert asyncio.run(is_logged_out(
        _page(menu_count=0, login_count=1, login_visible=False))) is False


def test_apply_returns_relogin_when_logged_out(monkeypatch, tmp_path):
    page = MagicMock(url="https://hh.ru/vacancy/123", goto=AsyncMock(),
                     wait_for_timeout=AsyncMock())
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "is_logged_out", AsyncMock(return_value=True))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "relogin"
    # до чтения body/клика «Откликнуться» дело не дошло — ничего не отправлено
    page.locator.assert_not_called()


def test_apply_returns_relogin_on_login_redirect(monkeypatch, tmp_path):
    # Вакансия редиректнулась на страницу входа → relogin ДО same_vacancy (не failed).
    page = MagicMock(url="https://hh.ru/account/login?backurl=%2Fvacancy%2F123",
                     goto=AsyncMock(), wait_for_timeout=AsyncMock())
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "relogin"
    page.locator.assert_not_called()


def test_report_relogin_sets_pause_dedups_and_names_relogin():
    from part_hh.block import report_relogin
    meta: dict = {}
    ctx = MagicMock()
    ctx.db.get_meta = lambda k: meta.get(k)
    ctx.db.set_meta = lambda k, v: meta.__setitem__(k, v)
    ctx.notifier.send = AsyncMock()

    asyncio.run(report_relogin(ctx))
    assert meta.get("hh_blocked")                       # пауза HH выставлена
    msg = ctx.notifier.send.await_args.args[0]
    assert "разлогин" in msg and "/hh_on" in msg        # ясное сообщение, не «реши капчу»

    asyncio.run(report_relogin(ctx))                    # дедуп: второй раз молчим
    assert ctx.notifier.send.await_count == 1


def test_is_login_redirect_single_source_of_truth():
    assert is_login_redirect("https://hh.ru/account/login?backurl=x") is True
    assert is_login_redirect("https://hh.ru/vacancy/123") is False
    assert is_login_redirect(None) is False


def test_screening_fetch_raises_logged_out_on_login_redirect():
    # Путь скрининга при разлогине-редиректе → HHLoggedOut (runner роутит на report_relogin),
    # а не HHBlocked «реши капчу».
    page = MagicMock(url="https://hh.ru/account/login?backurl=%2Fvacancy%2F123",
                     goto=AsyncMock(), wait_for_timeout=AsyncMock())
    with pytest.raises(HHLoggedOut):
        asyncio.run(fetch_vacancy_text(page, "https://hh.ru/vacancy/123"))
