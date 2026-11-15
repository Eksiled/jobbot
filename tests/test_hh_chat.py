"""Recipient binding for post-application letters; no live HH calls."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from part_hh import apply as hh


@pytest.mark.parametrize("url, trusted", [
    ("https://chatik.hh.ru/chat/456?dest=iframe", True),
    ("https://chatik.hh.ru.evil.test/chat/456", False),
    ("http://chatik.hh.ru/chat/456", False),
    ("https://evil@chatik.hh.ru/chat/456", False),
    ("https://chatik.hh.ru:444/chat/456", False),
    ("https://chatik.hh.ru/chats", False),
])
def test_only_exact_chat_origin_and_conversation_path_allowed(url, trusted):
    assert hh._trusted_chat_url(url) is trusted


def test_vacancy_identity_ignores_tracking_but_not_another_id():
    assert hh._same_vacancy("https://hh.ru/vacancy/123", "https://hh.ru/vacancy/123?hhtmFrom=chat")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "https://hh.ru/vacancy/1234")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "https://evil.test/vacancy/123")


def test_regional_subdomain_is_same_vacancy_but_foreign_domain_is_not():
    # B93: HH редиректит hh.ru/vacancy/N на региональный поддомен (spb.hh.ru) по региону
    # аккаунта — это та же вакансия, а не смена страницы.
    assert hh._same_vacancy("https://hh.ru/vacancy/123", "https://spb.hh.ru/vacancy/123")
    assert hh._same_vacancy("https://spb.hh.ru/vacancy/123", "https://hh.ru/vacancy/123")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "https://spb.hh.ru/vacancy/124")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "https://hh.ru.evil.test/vacancy/123")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "https://evilhh.ru/vacancy/123")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "http://spb.hh.ru/vacancy/123")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "https://evil@spb.hh.ru/vacancy/123")
    assert not hh._same_vacancy("https://hh.ru/vacancy/123", "https://spb.hh.ru:444/vacancy/123")


def test_main_vacancy_action_preferred_over_duplicate_footer_and_other_chats():
    page = MagicMock(url="https://hh.ru/vacancy/123")
    matches = page.locator.return_value
    matches.count = AsyncMock(return_value=1)
    button = matches.nth.return_value
    button.is_visible = AsyncMock(return_value=True)
    assert asyncio.run(hh._find_vacancy_chat(page, page.url)) is button
    page.get_by_role.assert_not_called()


def _frame(vacancy="123", url="https://chatik.hh.ru/chat/456"):
    frame = MagicMock(url=url)
    frame.frame_element = AsyncMock(return_value=MagicMock(is_visible=AsyncMock(return_value=True)))
    links = frame.locator.return_value
    links.count = AsyncMock(return_value=1)
    links.nth.return_value.is_visible = AsyncMock(return_value=True)
    links.nth.return_value.get_attribute = AsyncMock(return_value=f"https://hh.ru/vacancy/{vacancy}")
    return frame


def test_only_current_vacancy_frame_selected(monkeypatch):
    foreign, current, untrusted = _frame("999"), _frame(), _frame(url="https://evil.test/chat/456")
    page = MagicMock(url="https://hh.ru/vacancy/123", frames=[foreign, current, untrusted])
    monkeypatch.setattr(hh, "_CHAT_READY_TIMEOUT_MS", 0)
    assert asyncio.run(hh._wait_vacancy_chat_frame(page, page.url)) is current
    untrusted.locator.assert_not_called()


def test_wrong_vacancy_frame_is_not_fallback(monkeypatch):
    page = MagicMock(url="https://hh.ru/vacancy/123", frames=[_frame("999")])
    monkeypatch.setattr(hh, "_CHAT_READY_TIMEOUT_MS", 0)
    assert asyncio.run(hh._wait_vacancy_chat_frame(page, page.url)) is None


def test_multiple_current_vacancy_frames_fail_closed():
    page = MagicMock(url="https://hh.ru/vacancy/123", frames=[_frame(), _frame()])
    with pytest.raises(ValueError, match="Несколько чатов"):
        asyncio.run(hh._wait_vacancy_chat_frame(page, page.url))


def test_frame_navigation_during_boot_is_rechecked_before_selection(monkeypatch):
    from playwright.async_api import Error as BrowserError
    frame = _frame()
    element = frame.frame_element.return_value
    frame.frame_element.side_effect = [BrowserError("frame navigating"), element]
    page = MagicMock(url="https://hh.ru/vacancy/123", frames=[frame], wait_for_timeout=AsyncMock())
    monkeypatch.setattr(hh, "_CHAT_READY_TIMEOUT_MS", 1000)
    assert asyncio.run(hh._wait_vacancy_chat_frame(page, page.url)) is frame
    assert frame.frame_element.await_count == 2
    page.wait_for_timeout.assert_awaited_once()
