"""HH-отклик: детект анкеты работодателя (чистая функция, без браузера)."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock
import pytest
from html.parser import HTMLParser
from pathlib import Path

from part_hh.apply import _CHAT_ACTION, application_confirmed, has_questionnaire
from part_hh.ranking import parse_hh_date
import part_hh.apply as hh_apply

FIXTURES = Path(__file__).parent / "fixtures"


def test_application_confirmation_requires_positive_hh_marker():
    assert application_confirmed("Вы откликнулись на вакансию")
    assert application_confirmed("Отклик\u00a0доставлен работодателю")
    assert application_confirmed("ОТКЛИК ОТПРАВЛЕН")
    assert not application_confirmed("Заявка отправляется…")
    assert not application_confirmed("Письмо: True")


def test_chat_action_matches_hh_chat_button_and_link():
    assert _CHAT_ACTION.fullmatch("Чат")
    assert _CHAT_ACTION.fullmatch("Перейти в чат")
    assert _CHAT_ACTION.fullmatch("Написать работодателю")
    assert not _CHAT_ACTION.fullmatch("Откликнуться")


def test_empty_cover_stops_before_opening_or_clicking_vacancy(tmp_path):
    page = MagicMock(goto=AsyncMock())
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", " \n ", tmp_path, dry_run=False))
    assert result["status"] == "failed"
    page.goto.assert_not_awaited()
    page.locator.assert_not_called()


def _delivery_form():
    page, letter, scope, matches, button = [MagicMock() for _ in range(5)]
    page.url = "https://hh.ru/vacancy/123"
    page.locator.return_value.inner_text = AsyncMock(return_value="Approved cover letter")
    letter.fill = AsyncMock()
    letter.locator.return_value = scope
    letter.is_visible = AsyncMock(return_value=True)
    letter.get_attribute = AsyncMock(return_value=None)
    letter.input_value = AsyncMock(return_value="")
    scope.count = AsyncMock(return_value=1)
    scope.get_by_role.return_value = matches
    scope.locator.return_value = matches
    matches.count = AsyncMock(return_value=1)
    matches.nth.return_value = button
    button.is_visible = AsyncMock(return_value=True)
    button.is_enabled = AsyncMock(return_value=True)
    button.click = AsyncMock()
    return page, letter, matches, button


def test_chat_letter_confirmed_after_message_appears_and_composer_clears():
    page, letter, _, button = _delivery_form()
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True)) is True
    button.click.assert_awaited_once()


def test_chat_letter_read_failure_never_becomes_success():
    page, letter, _, button = _delivery_form()
    letter.is_visible.side_effect = RuntimeError("DOM disappeared")
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True)) is None
    button.click.assert_awaited_once()


def test_chat_draft_text_is_not_delivery_confirmation(monkeypatch):
    page, letter, _, button = _delivery_form()
    letter.input_value.return_value = "Approved cover letter"
    monkeypatch.setattr(hh_apply, "_POSTED_LETTER_TIMEOUT_MS", 0)
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True)) is None
    button.click.assert_awaited_once()


def test_missing_local_send_button_never_clicks_another_page_button():
    page, letter, matches, button = _delivery_form()
    matches.count.return_value = 0
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True)) is False
    page.get_by_role.assert_not_called()
    button.click.assert_not_awaited()


def test_letter_submit_timeout_is_uncertain_and_not_retried():
    page, letter, _, button = _delivery_form()
    button.click.side_effect = TimeoutError("click may have reached HH")
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True)) is None
    button.click.assert_awaited_once()


def test_chat_failure_preserves_already_confirmed_application(monkeypatch, tmp_path):
    page = MagicMock()
    page.goto = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator.return_value.inner_text = AsyncMock(return_value="vacancy description")
    respond = MagicMock(click=AsyncMock())
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "_visible_match", AsyncMock(return_value=respond))
    monkeypatch.setattr(hh_apply, "_wait_for_response_state", AsyncMock(return_value="sent"))
    monkeypatch.setattr(hh_apply, "_add_letter_after_sent", AsyncMock(side_effect=RuntimeError("DOM")))
    monkeypatch.setattr(hh_apply, "_shot", AsyncMock(return_value=""))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", "Approved cover letter", tmp_path, dry_run=False))
    assert result["status"] == "sent"
    assert result["letter_attached"] is False
    assert result["letter_delivery_uncertain"] is True
    respond.click.assert_awaited_once()


def test_delayed_chat_opens_and_uncertain_attachment_does_not_send_again(monkeypatch):
    page, chat, action, letter = [MagicMock() for _ in range(4)]
    page.wait_for_timeout = AsyncMock()
    page.url = "https://hh.ru/vacancy/123"
    chat.click = AsyncMock()
    action.click = AsyncMock()
    # Chat isn't rendered on the first combined button/link probe, then appears.
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock(
        side_effect=[None, chat, action, letter]))
    sender = AsyncMock(return_value=None)
    monkeypatch.setattr(hh_apply, "_send_posted_letter", sender)
    assert asyncio.run(hh_apply._add_letter_after_sent(page, "Approved cover letter")) is None
    chat.click.assert_awaited_once()
    action.click.assert_awaited_once()
    sender.assert_awaited_once_with(page, letter, "Approved cover letter", in_chat=True,
                                   expected_url=page.url)
    page.wait_for_timeout.assert_awaited_once_with(250)


def test_ambiguous_form_send_buttons_stop_without_clicking():
    page, letter, matches, button = _delivery_form()
    matches.count.return_value = 2
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True)) is False
    button.click.assert_not_awaited()


def test_external_chat_page_never_receives_cover_text():
    page, letter, _, button = _delivery_form()
    page.url = "https://hh.ru.example.org/chat"
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True,
        expected_url="https://hh.ru/vacancy/123")) is False
    letter.fill.assert_not_awaited()
    button.click.assert_not_awaited()


def test_origin_change_during_preparation_blocks_submit():
    page, letter, _, button = _delivery_form()
    async def navigate_on_fill(text):
        page.url = "https://example.org/chat"
    letter.fill.side_effect = navigate_on_fill
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved cover letter", in_chat=True)) is False
    button.click.assert_not_awaited()


def test_multiple_visible_chats_never_select_first_recipient():
    page, chats, chat = [MagicMock() for _ in range(3)]
    page.url = "https://hh.ru/vacancy/123"
    page.get_by_role.return_value.or_.return_value = chats
    chats.count = AsyncMock(return_value=2)
    chats.nth.return_value = chat
    chat.is_visible = AsyncMock(return_value=True)
    chat.click = AsyncMock()
    with pytest.raises(ValueError, match="Несколько видимых элементов"):
        asyncio.run(hh_apply._add_letter_after_sent(page, "Approved cover letter"))
    chat.click.assert_not_awaited()


class _HHFixtureParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.visible_text = []
        self.jsonld = []
        self.times = []
        self._in_jsonld = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self._in_jsonld = True
        if tag == "time" and attrs.get("datetime"):
            self.times.append(attrs["datetime"])

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_jsonld = False

    def handle_data(self, data):
        text = data.strip()
        if not text:
            return
        if self._in_jsonld:
            self.jsonld.append(json.loads(text))
        else:
            self.visible_text.append(text)


def _parse_fixture(name):
    parser = _HHFixtureParser()
    parser.feed((FIXTURES / name).read_text(encoding="utf-8"))
    return parser


def test_questionnaire_by_url():
    # После «Откликнуться» HH увёл на страницу отклика с вопросами
    assert has_questionnaire(
        "https://hh.ru/applicant/vacancy_response?vacancyId=138143533", "") is True


def test_questionnaire_by_text_markers():
    body = "здравствуйте. ответьте на вопросы работодателя, чтобы завершить отклик."
    assert has_questionnaire("https://hh.ru/vacancy/123", body) is True


def test_no_questionnaire_on_normal_page():
    # Обычная страница вакансии без анкеты — не ложно-положительно
    body = "вы откликнулись на вакансию. отклик доставлен работодателю."
    assert has_questionnaire("https://hh.ru/vacancy/123", body) is False


def test_no_questionnaire_empty():
    assert has_questionnaire(None, "") is False
    assert has_questionnaire("", "описание вакансии, требования, условия") is False


def test_questionnaire_dom_fixture():
    fixture = _parse_fixture("hh_questionnaire.html")
    body = " ".join(fixture.visible_text).lower()
    assert has_questionnaire("https://hh.ru/applicant/vacancy_response", body)


def test_publication_date_dom_fixture():
    fixture = _parse_fixture("hh_vacancy_date.html")
    posted = fixture.jsonld[0]["datePosted"]
    dt = parse_hh_date(posted, fixture.times[0], " ".join(fixture.visible_text))
    assert dt is not None
    assert (dt.year, dt.month, dt.day, dt.hour) == (2026, 10, 26, 15)
    assert dt.utcoffset().total_seconds() == 0
