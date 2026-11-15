"""HH-отклик: детект анкеты работодателя (чистая функция, без браузера)."""
import asyncio
import json
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import part_hh.apply as hh_apply
from part_hh.apply import _CHAT_ACTION, application_confirmed, has_foreign_modal, has_questionnaire
from part_hh.ranking import parse_hh_date

FIXTURES = Path(__file__).parent / "fixtures"


def test_unknown_block_check_stops_application(monkeypatch, tmp_path, caplog):
    page = MagicMock(url="https://hh.ru/vacancy/123", goto=AsyncMock(), wait_for_timeout=AsyncMock())
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=None))
    result = asyncio.run(hh_apply.apply_to_vacancy(page, page.url, "letter", tmp_path, dry_run=False))
    assert result["status"] == "check_unknown"
    assert "unknown" in caplog.text
    page.locator.assert_not_called()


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


def test_redirect_to_other_vacancy_stops_before_initial_click(tmp_path):
    page = MagicMock(url="https://hh.ru/vacancy/456", goto=AsyncMock(),
                     wait_for_timeout=AsyncMock())
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "failed"
    page.locator.assert_not_called()


def test_redirect_after_initial_click_is_uncertain_and_never_fills(monkeypatch, tmp_path):
    page = MagicMock(url="https://hh.ru/vacancy/123", goto=AsyncMock(),
                     wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(return_value="description")
    async def navigate():
        page.url = "https://evil.example/vacancy/123"
    respond = MagicMock(click=AsyncMock(side_effect=navigate))
    visible = AsyncMock(return_value=respond)
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "_visible_match", visible)
    monkeypatch.setattr(hh_apply, "_wait_for_response_state", AsyncMock(return_value="letter_form"))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "unknown"
    assert visible.await_count == 1


def test_navigation_after_modal_fill_never_submits(monkeypatch, tmp_path):
    page = MagicMock(url="https://hh.ru/vacancy/123", goto=AsyncMock(),
                     wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(return_value="description")
    page.locator.return_value.first.count = AsyncMock(return_value=0)
    respond, submit = MagicMock(click=AsyncMock()), MagicMock(click=AsyncMock())
    async def fill(_text):
        page.url = "https://hh.ru/vacancy/456"
    letter = MagicMock(fill=AsyncMock(side_effect=fill),
                       input_value=AsyncMock(return_value="Approved letter"))
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "_visible_match", AsyncMock(side_effect=[respond, letter, submit]))
    monkeypatch.setattr(hh_apply, "_wait_for_response_state", AsyncMock(return_value="letter_form"))
    monkeypatch.setattr(hh_apply, "_shot", AsyncMock(return_value=""))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "unknown"
    submit.click.assert_not_awaited()


def _modal_form(monkeypatch, *, warning=False, value="Approved letter", field=True):
    page = MagicMock(url="https://hh.ru/vacancy/123", goto=AsyncMock(),
                     wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(side_effect=["description", "вы откликнулись"])
    page.locator.return_value.first.count = AsyncMock(return_value=0)
    warn = MagicMock(count=AsyncMock(return_value=int(warning)),
                     is_visible=AsyncMock(return_value=warning))
    default_locator = page.locator.return_value
    def locate(selector):
        if selector == hh_apply.SEL_HIDDEN_RESUME:
            return MagicMock(first=warn)
        return default_locator
    page.locator.side_effect = locate
    respond = MagicMock(click=AsyncMock())
    letter = MagicMock(fill=AsyncMock(), input_value=AsyncMock(return_value=value))
    submit = MagicMock(click=AsyncMock())
    visible = AsyncMock(side_effect=[respond, letter if field else None, submit])
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "_visible_match", visible)
    monkeypatch.setattr(hh_apply, "_wait_for_response_state", AsyncMock(return_value="letter_form"))
    monkeypatch.setattr(hh_apply, "_shot", AsyncMock(return_value="shot"))
    return page, respond, letter, submit, visible


@pytest.mark.parametrize(('checks', 'sent_possible'), [
    ([False, True], False),
    ([False, False, False, False, True], True),
])
def test_captcha_during_modal_reports_send_uncertainty(monkeypatch, tmp_path, checks, sent_possible):
    page, _, _, submit, _ = _modal_form(monkeypatch)
    monkeypatch.setattr(hh_apply, 'is_blocked', AsyncMock(side_effect=checks))
    result = asyncio.run(hh_apply.apply_to_vacancy(page, page.url, 'Approved letter', tmp_path, dry_run=False))
    assert result['status'] == 'blocked'
    assert result['sent_possible'] is sent_possible
    assert submit.click.await_count == int(sent_possible)


def test_captcha_after_respond_is_uncertain(monkeypatch, tmp_path):
    page, _, _, _, _ = _modal_form(monkeypatch)
    monkeypatch.setattr(hh_apply, '_wait_for_response_state', AsyncMock(return_value='blocked'))
    result = asyncio.run(hh_apply.apply_to_vacancy(page, page.url, 'Approved letter', tmp_path, dry_run=False))
    assert result['status'] == 'blocked'
    assert result['sent_possible'] is True


def test_captcha_after_respond_via_real_poll(monkeypatch, tmp_path):
    page, respond, _, _, _ = _modal_form(monkeypatch)
    monkeypatch.undo()
    monkeypatch.setattr(hh_apply, 'is_blocked', AsyncMock(side_effect=[False, True]))
    monkeypatch.setattr(hh_apply, 'is_logged_out', AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, '_visible_match', AsyncMock(return_value=respond))
    monkeypatch.setattr(hh_apply, '_shot', AsyncMock(return_value=''))
    result = asyncio.run(hh_apply.apply_to_vacancy(page, page.url, 'Approved letter', tmp_path, dry_run=False))
    assert result['status'] == 'blocked' and result['sent_possible'] is True
    respond.click.assert_awaited_once()


def test_select_resume_cases():
    page = MagicMock(wait_for_timeout=AsyncMock())
    assert asyncio.run(hh_apply._select_resume(page, '', '')) == 'skipped'
    page.locator.assert_not_called()

    dropdown = MagicMock(is_visible=AsyncMock(return_value=True),
                         inner_text=AsyncMock(return_value='Lead'), click=AsyncMock())
    dropdowns = MagicMock(count=AsyncMock(return_value=1), nth=MagicMock(return_value=dropdown))
    radio = MagicMock(is_checked=AsyncMock(return_value=False), count=AsyncMock(return_value=1))
    option = MagicMock(is_visible=AsyncMock(return_value=True), click=AsyncMock(),
                       locator=MagicMock(return_value=radio))
    options = MagicMock(count=AsyncMock(return_value=1), nth=MagicMock(return_value=option))
    target = MagicMock(count=AsyncMock(return_value=1))
    target.first.is_checked = AsyncMock(return_value=True)
    def locate(selector):
        if selector == hh_apply.SEL_RESUME_DROPDOWN:
            return dropdowns
        if selector == hh_apply.SEL_RESPONSE_MODAL:
            return MagicMock(count=AsyncMock(return_value=0))
        if selector == 'input[type=\'radio\'][value="h2"]':
            return target
        return options
    page.locator.side_effect = locate
    assert asyncio.run(hh_apply._select_resume(page, 'h1', 'Lead')) == 'skipped'
    dropdown.click.assert_not_awaited()
    page.keyboard.press = AsyncMock()
    radio.is_checked.return_value = True
    assert asyncio.run(hh_apply._select_resume(page, 'h2', 'Proj')) == 'skipped'
    dropdown.click.assert_awaited_once()
    page.keyboard.press.assert_awaited_once_with('Escape')
    option.click.assert_not_awaited()
    radio.is_checked.return_value = False
    assert asyncio.run(hh_apply._select_resume(page, 'h2', 'Proj')) == 'selected'
    option.click.assert_awaited_once()
    target.first.is_checked.return_value = False
    assert asyncio.run(hh_apply._select_resume(page, 'h2', 'Proj')) == 'failed'
    target.count.return_value = 0
    dropdown.inner_text.side_effect = ['Lead', 'Proj']
    assert asyncio.run(hh_apply._select_resume(page, 'h2', 'Proj')) == 'selected'
    dropdown.inner_text.side_effect = ['Lead', 'Lead']
    assert asyncio.run(hh_apply._select_resume(page, 'h2', 'Proj')) == 'failed'
    option.locator.return_value.first.inner_text = AsyncMock(return_value='Proj')
    dropdown.inner_text.side_effect = ['Lead', 'Proj']
    assert asyncio.run(hh_apply._select_resume(page, '', 'Proj')) == 'selected'
    dropdown.inner_text.side_effect = ['Lead', 'Lead']
    assert asyncio.run(hh_apply._select_resume(page, '', 'Proj')) == 'failed'
    options.count.return_value = 0
    dropdown.inner_text.side_effect = None
    assert asyncio.run(hh_apply._select_resume(page, 'h2', 'Proj')) == 'failed'


def test_select_resume_verifies_radio_inside_visible_modal():
    dropdown = MagicMock(is_visible=AsyncMock(return_value=True),
                         inner_text=AsyncMock(return_value='Lead'), click=AsyncMock())
    option = MagicMock(is_visible=AsyncMock(return_value=True), click=AsyncMock())
    option.locator.return_value.is_checked = AsyncMock(return_value=False)
    modal_target = MagicMock(count=AsyncMock(return_value=1))
    modal_target.first.is_checked = AsyncMock(return_value=False)
    modal = MagicMock(is_visible=AsyncMock(return_value=True),
                      locator=MagicMock(return_value=modal_target))
    stray = MagicMock(count=AsyncMock(return_value=1))
    stray.first.is_checked = AsyncMock(return_value=True)
    page = MagicMock(wait_for_timeout=AsyncMock())
    def locate(selector):
        if selector == hh_apply.SEL_RESUME_DROPDOWN:
            item = dropdown
        elif selector == hh_apply.SEL_RESPONSE_MODAL:
            item = modal
        elif selector == 'input[type=\'radio\'][value="h2"]':
            return stray
        else:
            item = option
        return MagicMock(count=AsyncMock(return_value=1), nth=MagicMock(return_value=item))
    page.locator.side_effect = locate
    assert asyncio.run(hh_apply._select_resume(page, 'h2', 'Proj')) == 'failed'
    modal_target.first.is_checked.assert_awaited_once()
    stray.first.is_checked.assert_not_awaited()


def test_immediate_send_warns_if_resume_was_requested(monkeypatch, tmp_path, caplog):
    page = MagicMock(url='https://hh.ru/vacancy/123', goto=AsyncMock(), wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(return_value='description')
    respond = MagicMock(click=AsyncMock())
    monkeypatch.setattr(hh_apply, 'is_blocked', AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, '_visible_match', AsyncMock(return_value=respond))
    monkeypatch.setattr(hh_apply, '_wait_for_response_state', AsyncMock(return_value='sent'))
    monkeypatch.setattr(hh_apply, '_add_letter_after_sent', AsyncMock(return_value=True))
    monkeypatch.setattr(hh_apply, '_shot', AsyncMock(return_value=''))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, 'Approved letter', tmp_path, dry_run=False, resume_title='Proj'))
    assert result['status'] == 'sent'
    assert 'выбор резюме «Proj» НЕ применён' in caplog.text
    caplog.clear()
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, 'Approved letter', tmp_path, dry_run=False))
    assert result['status'] == 'sent'
    assert not any(record.name == 'jobbot' and 'выбор резюме' in record.getMessage()
                   for record in caplog.records)
    caplog.clear()
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, 'Approved letter', tmp_path, dry_run=False, resume_hash='h2'))
    assert result['status'] == 'sent'
    assert any(record.name == 'jobbot' and record.levelname == 'WARNING'
               and 'выбор резюме «» НЕ применён' in record.getMessage()
               for record in caplog.records)


def test_immediate_send_on_regional_redirect_letters_to_actual_url(monkeypatch, tmp_path):
    # B93: hh.ru/vacancy/123 редиректит на spb.hh.ru/vacancy/123 — отклик и досылка
    # письма обязаны работать; досылка сверяется с фактическим адресом страницы.
    page = MagicMock(url='https://spb.hh.ru/vacancy/123', goto=AsyncMock(),
                     wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(return_value='description')
    respond = MagicMock(click=AsyncMock())
    send_letter = AsyncMock(return_value=True)
    monkeypatch.setattr(hh_apply, 'is_blocked', AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, '_visible_match', AsyncMock(return_value=respond))
    monkeypatch.setattr(hh_apply, '_wait_for_response_state', AsyncMock(return_value='sent'))
    monkeypatch.setattr(hh_apply, '_add_letter_after_sent', send_letter)
    monkeypatch.setattr(hh_apply, '_shot', AsyncMock(return_value=''))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, 'https://hh.ru/vacancy/123', 'Approved letter', tmp_path, dry_run=False))
    assert result['status'] == 'sent'
    assert result['letter_attached'] is True
    assert send_letter.await_args.kwargs['expected_url'] == 'https://spb.hh.ru/vacancy/123'


def test_resume_selection_failure_stops_before_fill_and_submit(monkeypatch, tmp_path):
    page, _, letter, submit, _ = _modal_form(monkeypatch)
    monkeypatch.setattr(hh_apply, '_select_resume', AsyncMock(return_value='failed'))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, 'Approved letter', tmp_path, dry_run=False,
        resume_hash='h2', resume_title='Proj'))
    assert result['status'] == 'failed'
    assert 'отклик не отправлен' in result['detail']
    letter.fill.assert_not_awaited()
    submit.click.assert_not_awaited()


def test_hidden_resume_stops_modal_before_fill_and_submit(monkeypatch, tmp_path):
    page, _, letter, submit, _ = _modal_form(monkeypatch, warning=True)
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "failed"
    assert "резюме скрыто" in result["detail"]
    letter.fill.assert_not_awaited()
    submit.click.assert_not_awaited()


def test_missing_letter_field_never_submits(monkeypatch, tmp_path):
    page, _, letter, submit, visible = _modal_form(monkeypatch, field=False)
    monkeypatch.setattr(hh_apply, "_LETTER_FIELD_TIMEOUT_MS", 0)
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "failed"
    assert "не раскрылось" in result["detail"]
    assert visible.await_count == 2
    letter.fill.assert_not_awaited()
    submit.click.assert_not_awaited()


@pytest.mark.parametrize("value", ["", "  \n "])
def test_empty_filled_letter_never_submits(monkeypatch, tmp_path, value):
    page, _, letter, submit, _ = _modal_form(monkeypatch, value=value)
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "failed"
    assert "не вставилось" in result["detail"]
    letter.fill.assert_awaited_once_with("Approved letter")
    submit.click.assert_not_awaited()


def test_modal_letter_is_filled_and_confirmed_before_sent(monkeypatch, tmp_path):
    page, _, letter, submit, _ = _modal_form(monkeypatch)
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "sent"
    assert result["letter_attached"] is True
    letter.fill.assert_awaited_once_with("Approved letter")
    letter.input_value.assert_awaited_once()
    submit.click.assert_awaited_once()


def test_letter_toggle_prefers_actual_hh_selector():
    assert hh_apply.SEL_LETTER_TOGGLE.startswith("[data-qa='add-cover-letter']")


def test_page_navigates_during_antibot_pause_never_clicks(monkeypatch, tmp_path):
    # За анти-бот паузу (перед кликом) страница ушла на другую вакансию → отправки нет.
    page = MagicMock(url="https://hh.ru/vacancy/123", goto=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(return_value="description")
    async def waited(ms=0):
        if ms == 9999:  # метим именно анти-бот паузу
            page.url = "https://hh.ru/vacancy/999"
    page.wait_for_timeout = AsyncMock(side_effect=waited)
    respond = MagicMock(click=AsyncMock())
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "_visible_match", AsyncMock(return_value=respond))
    monkeypatch.setattr(hh_apply.random, "randint", lambda a, b: 9999)
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "failed"
    assert "вакансия изменилась" in result["detail"]
    respond.click.assert_not_awaited()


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


def test_recipient_change_blocks_submit_after_fill():
    page, letter, _, button = _delivery_form()
    guard = AsyncMock(side_effect=[True, False])
    assert asyncio.run(hh_apply._send_posted_letter(
        page, letter, "Approved letter", in_chat=True, recipient_guard=guard)) is False
    letter.fill.assert_awaited_once()
    button.click.assert_not_awaited()


@pytest.mark.parametrize("stage", ["fill", "submit"])
def test_cover_text_in_browser_errors_is_not_logged(stage, caplog):
    from playwright.async_api import TimeoutError as BrowserTimeout
    page, letter, _, button = _delivery_form()
    secret = "PRIVATE_COVER_TEXT_SENTINEL"
    error = BrowserTimeout(f'Call log: fill("{secret}")')
    if stage == "fill":
        letter.fill.side_effect = error
    else:
        button.click.side_effect = error
    result = asyncio.run(hh_apply._send_posted_letter(page, letter, secret, in_chat=True))
    assert result is (False if stage == "fill" else None)
    assert secret not in caplog.text
    assert "TimeoutError" in caplog.text


def test_modal_fill_error_does_not_expose_cover_in_result(monkeypatch, tmp_path, caplog):
    page = MagicMock(goto=AsyncMock(), wait_for_timeout=AsyncMock())
    page.url = "https://hh.ru/vacancy/123"
    page.locator.return_value.inner_text = AsyncMock(return_value="vacancy description")
    page.locator.return_value.first.count = AsyncMock(return_value=0)
    respond = MagicMock(click=AsyncMock())
    secret = "PRIVATE_MODAL_COVER_SENTINEL"
    letter = MagicMock(fill=AsyncMock(side_effect=RuntimeError(secret)))
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "_visible_match", AsyncMock(side_effect=[respond, letter]))
    monkeypatch.setattr(hh_apply, "_wait_for_response_state", AsyncMock(return_value="letter_form"))
    monkeypatch.setattr(hh_apply, "_shot", AsyncMock(return_value=""))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, "https://hh.ru/vacancy/123", secret, tmp_path, dry_run=False))
    assert result["status"] == "failed"
    assert secret not in result["detail"]
    assert secret not in caplog.text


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


def test_missing_local_send_button_never_clicks_another_page_button(monkeypatch):
    monkeypatch.setattr(hh_apply, "_POSTED_LETTER_TIMEOUT_MS", 0)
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
    page.url = "https://hh.ru/vacancy/123"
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
    # Chat isn't rendered on the first probe, then its verified frame loads.
    monkeypatch.setattr(hh_apply, "_find_vacancy_chat", AsyncMock(side_effect=[None, chat]))
    frame = MagicMock(url="https://chatik.hh.ru/chat/456")
    monkeypatch.setattr(hh_apply, "_wait_vacancy_chat_frame", AsyncMock(return_value=frame))
    monkeypatch.setattr(hh_apply, "_chat_matches_vacancy", AsyncMock(return_value=True))
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock(side_effect=[action, letter]))
    sender = AsyncMock(return_value=None)
    monkeypatch.setattr(hh_apply, "_send_posted_letter", sender)
    assert asyncio.run(hh_apply._add_letter_after_sent(page, "Approved cover letter")) is None
    chat.click.assert_awaited_once()
    action.click.assert_awaited_once()
    sender.assert_awaited_once()
    assert sender.await_args.args == (frame, letter, "Approved cover letter")
    assert sender.await_args.kwargs["expected_url"] == frame.url
    page.wait_for_timeout.assert_awaited_once_with(250)


@pytest.mark.parametrize("failure", ["click", "frame"])
def test_chat_open_failure_uses_card_attachment(monkeypatch, failure):
    page = MagicMock(url="https://hh.ru/vacancy/123", wait_for_timeout=AsyncMock())
    chat = MagicMock(click=AsyncMock(side_effect=TimeoutError() if failure == "click" else None))
    action, letter = MagicMock(click=AsyncMock()), MagicMock()
    monkeypatch.setattr(hh_apply, "_find_vacancy_chat", AsyncMock(return_value=chat))
    wait_frame = AsyncMock(return_value=None)
    monkeypatch.setattr(hh_apply, "_wait_vacancy_chat_frame", wait_frame)
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock(side_effect=[action, letter]))
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(hh_apply, "_send_posted_letter", sender)

    assert asyncio.run(hh_apply._add_letter_after_sent(page, "Approved letter")) is True
    chat.click.assert_awaited_once_with(timeout=8000)
    assert wait_frame.await_count == (failure == "frame")
    action.click.assert_awaited_once()
    sender.assert_awaited_once()
    assert sender.await_args.args == (page, letter, "Approved letter")
    assert sender.await_args.kwargs["in_chat"] is False
    assert sender.await_args.kwargs["expected_url"] == page.url


def test_chat_origin_change_stops_before_card_fallback(monkeypatch):
    page = MagicMock(url="https://hh.ru/vacancy/123", wait_for_timeout=AsyncMock())
    async def navigate(**kwargs):
        page.url = "https://example.org/vacancy/123"
    chat = MagicMock(click=AsyncMock(side_effect=navigate))
    monkeypatch.setattr(hh_apply, "_find_vacancy_chat", AsyncMock(return_value=chat))
    visible = AsyncMock()
    monkeypatch.setattr(hh_apply, "_unique_visible", visible)
    assert asyncio.run(hh_apply._add_letter_after_sent(page, "Approved letter")) is False
    visible.assert_not_awaited()


def test_card_fallback_rejects_unconfirmed_recipient(monkeypatch):
    page = MagicMock(url="https://hh.ru/vacancy/123", wait_for_timeout=AsyncMock())
    chat = MagicMock(click=AsyncMock(side_effect=TimeoutError()))
    action = MagicMock(click=AsyncMock())
    monkeypatch.setattr(hh_apply, "_find_vacancy_chat", AsyncMock(return_value=chat))
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock(return_value=action))
    monkeypatch.setattr(hh_apply, "_same_vacancy", lambda *args: False)
    sender = AsyncMock()
    monkeypatch.setattr(hh_apply, "_send_posted_letter", sender)
    assert asyncio.run(hh_apply._add_letter_after_sent(page, "Approved letter")) is False
    action.click.assert_not_awaited()
    sender.assert_not_awaited()


def test_successful_chat_attachment_never_uses_card(monkeypatch):
    page = MagicMock(url="https://hh.ru/vacancy/123", wait_for_timeout=AsyncMock())
    frame = MagicMock(url="https://chatik.hh.ru/chat/456")
    chat = MagicMock(click=AsyncMock())
    action, letter = MagicMock(click=AsyncMock()), MagicMock()
    monkeypatch.setattr(hh_apply, "_find_vacancy_chat", AsyncMock(return_value=chat))
    monkeypatch.setattr(hh_apply, "_wait_vacancy_chat_frame", AsyncMock(return_value=frame))
    monkeypatch.setattr(hh_apply, "_chat_matches_vacancy", AsyncMock(return_value=True))
    visible = AsyncMock(side_effect=[action, letter])
    monkeypatch.setattr(hh_apply, "_unique_visible", visible)
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(hh_apply, "_send_posted_letter", sender)
    assert asyncio.run(hh_apply._add_letter_after_sent(page, "Approved letter")) is True
    sender.assert_awaited_once()
    assert sender.await_args.args[0] is frame
    assert sender.await_args.kwargs["in_chat"] is True
    page.get_by_role.assert_not_called()
    assert visible.await_count == 2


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
    page.locator.return_value.count = AsyncMock(return_value=0)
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


# --- #170: модалка HH «другая страна» ---

def test_foreign_modal_detection_exact_phrase():
    body = "внимание! вы откликаетесь на вакансию в другой стране. все равно откликнуться отменить"
    assert has_foreign_modal(body) is True


def test_foreign_modal_no_false_positive_on_casual_text():
    # Класс A: бытовые упоминания без полной фразы HH не матчатся
    assert has_foreign_modal("работа в другой стране, релокация возможна") is False
    assert has_foreign_modal("описание вакансии, требования, условия") is False
    assert has_foreign_modal("") is False


def _foreign_modal_setup(monkeypatch, state_sequence):
    """Страница вакансии, после «Откликнуться» — заданная последовательность состояний."""
    page = MagicMock(url="https://hh.ru/vacancy/123", goto=AsyncMock(),
                     wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(return_value="description")
    page.locator.return_value.first.count = AsyncMock(return_value=0)
    respond = MagicMock(click=AsyncMock())
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(hh_apply, "_visible_match", AsyncMock(return_value=respond))
    monkeypatch.setattr(hh_apply, "_wait_for_response_state",
                        AsyncMock(side_effect=state_sequence))
    monkeypatch.setattr(hh_apply, "_shot", AsyncMock(return_value="shot"))
    return page, respond


def test_foreign_modal_without_callback_declines_safely(monkeypatch, tmp_path):
    page, _ = _foreign_modal_setup(monkeypatch, ["foreign_modal"])
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False))
    assert result["status"] == "foreign_declined"


def test_foreign_modal_owner_decline_never_clicks_confirm(monkeypatch, tmp_path):
    page, _ = _foreign_modal_setup(monkeypatch, ["foreign_modal"])
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock())
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False,
        on_foreign_modal=AsyncMock(return_value=False)))
    assert result["status"] == "foreign_declined"
    hh_apply._unique_visible.assert_not_awaited()


def test_foreign_modal_callback_error_declines_safely(monkeypatch, tmp_path):
    page, _ = _foreign_modal_setup(monkeypatch, ["foreign_modal"])
    failing = AsyncMock(side_effect=RuntimeError("notifier down"))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False,
        on_foreign_modal=failing))
    assert result["status"] == "foreign_declined"


def test_foreign_modal_owner_approval_clicks_and_sends(monkeypatch, tmp_path):
    page, _ = _foreign_modal_setup(monkeypatch, ["foreign_modal", "sent"])
    confirm = MagicMock(click=AsyncMock())
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock(return_value=confirm))
    monkeypatch.setattr(hh_apply, "_add_letter_after_sent", AsyncMock(return_value=True))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False,
        on_foreign_modal=AsyncMock(return_value=True)))
    assert result["status"] == "sent"
    confirm.click.assert_awaited_once()


def test_foreign_modal_approval_without_button_is_unknown(monkeypatch, tmp_path):
    page, _ = _foreign_modal_setup(monkeypatch, ["foreign_modal"])
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock(return_value=None))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False,
        on_foreign_modal=AsyncMock(return_value=True)))
    assert result["status"] == "unknown"


def test_foreign_modal_reappearing_after_confirm_is_unknown(monkeypatch, tmp_path):
    page, _ = _foreign_modal_setup(monkeypatch, ["foreign_modal", "foreign_modal"])
    confirm = MagicMock(click=AsyncMock())
    monkeypatch.setattr(hh_apply, "_unique_visible", AsyncMock(return_value=confirm))
    result = asyncio.run(hh_apply.apply_to_vacancy(
        page, page.url, "Approved letter", tmp_path, dry_run=False,
        on_foreign_modal=AsyncMock(return_value=True)))
    assert result["status"] == "unknown"
    confirm.click.assert_awaited_once()


def test_wait_state_letter_form_wins_over_foreign_banner(monkeypatch):
    # Баннер «другая страна» внутри формы письма НЕ должен маскировать letter_form (#170):
    # после подтверждения предупреждение остаётся на странице, но кнопки модали уже нет.
    page = MagicMock(url="https://hh.ru/vacancy/123", wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(
        return_value="вы откликаетесь на вакансию в другой стране")
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    submit = MagicMock()
    monkeypatch.setattr(hh_apply, "_visible_match", AsyncMock(side_effect=[submit]))
    state = asyncio.run(hh_apply._wait_for_response_state(page))
    assert state == "letter_form"


def test_wait_state_foreign_modal_requires_confirm_button(monkeypatch):
    # Модаль = текст предупреждения + ВИДИМАЯ кнопка «Все равно откликнуться»
    page = MagicMock(url="https://hh.ru/vacancy/123", wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(
        return_value="вы откликаетесь на вакансию в другой стране. все равно откликнуться")
    monkeypatch.setattr(hh_apply, "is_blocked", AsyncMock(return_value=False))
    confirm = MagicMock()
    monkeypatch.setattr(hh_apply, "_visible_match", AsyncMock(side_effect=[None, confirm]))
    state = asyncio.run(hh_apply._wait_for_response_state(page))
    assert state == "foreign_modal"
