"""Отклик на вакансию HH через браузер.

Флоу: открыть вакансию -> «Откликнуться» -> определить состояние HH: обязательное письмо,
немедленная отправка с последующим письмом или анкета для ручного заполнения.

dry_run=True — открывает вакансию и делает скриншот, но не нажимает «Откликнуться»:
на HH этот первый клик иногда уже отправляет отклик.
Любой признак капчи -> остановка (RuntimeError ловится выше).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
import re
from urllib.parse import urlsplit

from part_hh.parser import is_blocked

_log = logging.getLogger("jobbot")

SEL_RESPOND = "[data-qa='vacancy-response-link-top']"
SEL_LETTER_TOGGLE = ("[data-qa='vacancy-response-letter-toggle'], "
                     "button:has-text('Сопроводительное')")
SEL_LETTER_INPUT = ("[data-qa='vacancy-response-popup-form-letter-input'], "
                    "textarea[data-qa*='letter'], textarea[name='text']")
SEL_SUBMIT = ("[data-qa='vacancy-response-submit-popup'], "
              "[data-qa='vacancy-response-letter-submit'], "
              "button[data-qa*='response-submit']")

# Анкета работодателя (тестовые/скрининговые вопросы) блокирует авто-отклик: после submit
# HH не подтверждает отклик, а просит ответить на вопросы. Авто-заполнять их не беремся
# (HITL: риск налажать) — детектим и роутим на ручной отклик. Маркеры устойчивее вёрстки.
_QUESTIONNAIRE_URL = "/applicant/vacancy_response"
_QUESTIONNAIRE_MARKERS = (
    "ответьте на вопросы работодателя",
    "ответьте на вопрос работодателя",
    "обязательный вопрос работодателя",
    "перейдите к вопросам работодателя",
)
_APPLICATION_SUCCESS_MARKERS = (
    "вы откликнулись",
    "отклик доставлен",
    "отклик отправлен",
    "резюме доставлено",
)
_RESPONSE_FORM_TIMEOUT_MS = 30_000
_SUBMIT_CONFIRM_TIMEOUT_MS = 30_000
_POSTED_LETTER_TIMEOUT_MS = 10_000
_POSTED_LETTER_ACTION = re.compile(
    r"(?:добавить|приложить)\s+(?:сопроводительное(?:\s+письмо)?|письмо)|"
    r"добавить\s+сопровод", re.I)
_CHAT_ACTION = re.compile(r"^(?:чат|чат с работодателем|перейти в чат|написать работодателю)$", re.I)
_CHAT_COMPOSER = (
    "textarea[data-qa*='message'], textarea[data-qa*='chat'], "
    "textarea[placeholder*='сообщ' i], textarea[name*='message' i], "
    "[contenteditable='true'][data-qa*='message'], "
    "[contenteditable='true'][data-qa*='chat'], "
    "[contenteditable='true'][role='textbox']"
)


def _normalized_body(body: str) -> str:
    return re.sub(r"\s+", " ", body.replace("\xa0", " ").replace("\u202f", " ")).lower()


def application_confirmed(body: str) -> bool:
    """Return True only when HH displays a positive application confirmation."""
    normalized = _normalized_body(body)
    return any(marker in normalized for marker in _APPLICATION_SUCCESS_MARKERS)


async def _visible_match(locator):
    for index in range(await locator.count()):
        candidate = locator.nth(index)
        try:
            if await candidate.is_visible():
                return candidate
        except Exception:
            continue
    return None


async def _wait_for_response_state(page, timeout_ms: int = _RESPONSE_FORM_TIMEOUT_MS) -> str | None:
    """Wait for one of HH's post-click outcomes: letter form, sent response, or questionnaire."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    while True:
        body = _normalized_body(await page.locator("body").inner_text())
        if has_questionnaire(page.url, body):
            return "questionnaire"
        if await _visible_match(page.locator(SEL_SUBMIT)):
            return "letter_form"
        if await _visible_match(page.get_by_text("Приложить сопроводительное письмо", exact=True)):
            return "sent"
        if application_confirmed(body):
            return "sent"
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        await page.wait_for_timeout(min(500, int(remaining * 1000)))


async def _unique_visible(locator):
    matches = []
    for index in range(await locator.count()):
        item = locator.nth(index)
        if await item.is_visible():
            matches.append(item)
    if len(matches) > 1:
        raise ValueError("Несколько видимых элементов: выбор адресата/действия неоднозначен")
    return matches[0] if matches else None


def _same_origin(expected_url: str, actual_url: str) -> bool:
    try:
        expected, actual = urlsplit(expected_url), urlsplit(actual_url)
        return (expected.scheme == actual.scheme == "https"
                and bool(expected.hostname) and expected.hostname == actual.hostname
                and (expected.port or 443) == (actual.port or 443)
                and not expected.username and not expected.password
                and not actual.username and not actual.password)
    except ValueError:
        return False


async def _send_posted_letter(page, letter, cover_letter: str, *, in_chat: bool,
                              expected_url: str | None = None) -> bool | None:
    """False before submit; None if delivery is ambiguous; True with visible proof."""
    try:
        expected_url = expected_url or page.url
        if not _same_origin(expected_url, page.url):
            _log.warning("[part_hh] письмо: переход за пределы исходного HTTPS origin")
            return False
        await letter.fill(cover_letter)
        scope = letter.locator("xpath=ancestor::form[1]")
        if not await scope.count():
            scope = letter.locator("xpath=ancestor::*[@role='dialog' or @aria-modal='true'][1]")
        if not await scope.count():
            _log.warning("[part_hh] письмо: нет локального контейнера кнопки отправки")
            return False
        submit = await _unique_visible(scope.get_by_role(
            "button", name=re.compile(r"^(добавить|отправить(?:\s+сообщение)?|сохранить)$", re.I)))
        if not submit:
            submit = await _unique_visible(scope.locator(
                "button[type='submit'], input[type='submit'], button[data-qa*='send']"))
        if not submit or not await submit.is_enabled():
            _log.warning("[part_hh] письмо: нет единственной доступной кнопки отправки в форме")
            return False
        if not _same_origin(expected_url, page.url):
            _log.warning("[part_hh] письмо: origin изменился перед отправкой")
            return False
    except Exception:
        _log.warning("[part_hh] письмо: подготовка формы не удалась", exc_info=True)
        return False
    try:
        await submit.click()
        deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
        while True:
            body = _normalized_body(await page.locator("body").inner_text())
            if _normalized_body(cover_letter) in body:
                if not await letter.is_visible():
                    return True
                if in_chat:
                    if await letter.get_attribute("contenteditable") == "true":
                        remaining_text = await letter.inner_text()
                    else:
                        remaining_text = await letter.input_value()
                    if not remaining_text.strip():
                        return True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                _log.warning("[part_hh] письмо: HH не подтвердил доставку после submit")
                return None
            await page.wait_for_timeout(min(500, int(remaining * 1000)))
    except Exception:
        _log.warning("[part_hh] письмо: результат после submit неизвестен", exc_info=True)
        return None


async def _add_letter_after_sent(page, cover_letter: str, *,
                                 expected_url: str | None = None) -> bool | None:
    """Send the cover letter after instant apply, preferably in the employer chat."""
    expected_url = expected_url or page.url
    if not _same_origin(expected_url, page.url):
        _log.warning("[part_hh] письмо: страница ответа вне исходного HTTPS origin")
        return False
    async def find_letter_action():
        return await _unique_visible(page.get_by_role("button", name=_POSTED_LETTER_ACTION)
            .or_(page.get_by_role("link", name=_POSTED_LETTER_ACTION)))

    async def wait_letter_action(timeout_ms: int):
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
        while True:
            match = await find_letter_action()
            if match:
                return match
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            await page.wait_for_timeout(min(500, int(remaining * 1000)))

    async def find_chat_action():
        return await _unique_visible(page.get_by_role("button", name=_CHAT_ACTION)
            .or_(page.get_by_role("link", name=_CHAT_ACTION)))

    async def add_via_action(timeout_ms: int, *, in_chat: bool) -> bool | None:
        action = await wait_letter_action(timeout_ms)
        if not action:
            return False
        try:
            await action.click()
        except Exception:
            _log.warning("[part_hh] письмо: не удалось открыть форму добавления", exc_info=True)
            return False

        deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
        while True:
            # Prefer a dedicated letter editor even when chat and letter dialogs coexist.
            letter = await _unique_visible(page.locator(
                "[data-qa='vacancy-response-popup-form-letter-input'], "
                "textarea[data-qa*='letter'], textarea[placeholder*='сопровод' i], "
                "[contenteditable='true'][data-qa*='letter']"))
            if not letter:
                letter = await _unique_visible(page.get_by_role("dialog").locator(SEL_LETTER_INPUT))
            if letter:
                return await _send_posted_letter(page, letter, cover_letter,
                                               in_chat=in_chat, expected_url=expected_url)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            await page.wait_for_timeout(min(500, int(remaining * 1000)))

    # HH may expose the action on the response card; opening chat first also handles
    # accounts where the post-view attachment form is rejected by HH.
    deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
    chat = await find_chat_action()
    while chat is None and asyncio.get_running_loop().time() < deadline:
        await page.wait_for_timeout(250)
        chat = await find_chat_action()
    if chat:
        try:
            await chat.click()
        except Exception:
            _log.warning("[part_hh] письмо: не удалось открыть чат", exc_info=True)
            return False
        if not _same_origin(expected_url, page.url):
            _log.warning("[part_hh] письмо: чат открылся вне исходного HTTPS origin")
            return False

        # Prefer HH's dedicated attachment action inside the employer conversation.
        attached = await add_via_action(_POSTED_LETTER_TIMEOUT_MS, in_chat=True)
        if attached is True:
            return True
        if attached is None:
            return None  # submit result is ambiguous; avoid a duplicate chat message

        deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
        while True:
            composer = await _unique_visible(page.locator(_CHAT_COMPOSER))
            if composer:
                return await _send_posted_letter(page, composer, cover_letter,
                                               in_chat=True, expected_url=expected_url)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            await page.wait_for_timeout(min(500, int(remaining * 1000)))

    # Fallback for HH layouts without a chat action: use the response-card attachment.
    return await add_via_action(_POSTED_LETTER_TIMEOUT_MS, in_chat=False)


def has_questionnaire(url: str | None, body_lower: str) -> bool:
    """Чистый детект анкеты работодателя по URL/тексту (тестируемо, без браузера)."""
    if _QUESTIONNAIRE_URL in (url or "").lower():
        return True
    return any(m in body_lower for m in _QUESTIONNAIRE_MARKERS)


async def _shot(page, screenshots_dir: Path, tag: str) -> str:
    try:
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        p = screenshots_dir / f"{datetime.now():%Y%m%d_%H%M%S}_{tag}.png"
        await page.screenshot(path=str(p))
        return str(p)
    except Exception:
        return ""


async def apply_to_vacancy(page, vacancy_url: str, cover_letter: str,
                           screenshots_dir: Path, dry_run: bool = True,
                           on_status=None) -> dict:
    """Откликнуться. -> {status, detail, screenshot}.
    status: sent / already / blocked / failed / dry_run / questionnaire / unknown."""
    if not dry_run and not cover_letter.strip():
        return {"status": "failed", "detail": "пустое сопроводительное; отклик не отправлен",
                "screenshot": ""}
    await page.goto(vacancy_url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(2000)

    if await is_blocked(page):
        return {"status": "blocked", "detail": "капча/логин", "screenshot": ""}

    body = (await page.locator("body").inner_text()).lower()
    if application_confirmed(body):
        return {"status": "already", "detail": "уже откликались", "screenshot": ""}

    respond = await _visible_match(page.locator(SEL_RESPOND))
    if respond is None:
        return {"status": "failed", "detail": "кнопка «Откликнуться» не найдена",
                "screenshot": await _shot(page, screenshots_dir, "no_respond")}

    # On HH's no-letter-required path, this first click itself sends the application.
    # A dry run must never click it because we cannot know the branch in advance.
    if dry_run:
        return {"status": "dry_run",
                "detail": "страница проверена; кнопку не нажимал, так как HH может сразу отправить отклик",
                "screenshot": await _shot(page, screenshots_dir, "dry_run_before_apply")}

    if on_status and on_status("submitting") is False:
        return {"status": "cancelled", "detail": "статус уже изменился; отправка отменена",
                "screenshot": ""}
    await respond.click()
    state = await _wait_for_response_state(page)
    if state == "questionnaire":
        return {"status": "questionnaire", "detail": "анкета работодателя — ответь вручную",
                "screenshot": await _shot(page, screenshots_dir, "questionnaire")}
    if state == "sent":
        try:
            delivery = await _add_letter_after_sent(
                page, cover_letter, expected_url=vacancy_url) if cover_letter else False
        except Exception:
            # The application is already confirmed; a chat/DOM error cannot undo it.
            _log.warning("[part_hh] отклик отправлен, но досылка письма прервана", exc_info=True)
            delivery = None
        return {"status": "sent", "detail": f"отклик отправлен сразу; письмо: {delivery}",
                "letter_attached": delivery is True,
                "letter_delivery_uncertain": delivery is None,
                "screenshot": await _shot(page, screenshots_dir, "sent_response")}
    if state is None:
        return {
            "status": "unknown",
            "detail": ("HH не показал ни форму письма, ни подтверждение отправки, ни анкету за 30 секунд; "
                       "проверь «Мои отклики» "
                       "перед повтором"),
            "screenshot": await _shot(page, screenshots_dir, "response_form_timeout"),
        }

    # A modal was positively detected, so no application has been sent yet.
    if on_status and on_status("drafted") is False:
        return {"status": "cancelled", "detail": "отклик отменён до подтверждения HH",
                "screenshot": ""}

    shot = await _shot(page, screenshots_dir, "letter_form")

    # если прячется поле письма за тоглом — раскрыть
    try:
        toggle = page.locator(SEL_LETTER_TOGGLE).first
        if await toggle.count() > 0 and await toggle.is_visible():
            await toggle.click()
            await page.wait_for_timeout(800)
    except Exception:
        pass

    # вставить сопроводительное, если есть поле
    letter_filled = False
    letter = await _visible_match(page.locator(SEL_LETTER_INPUT))
    if cover_letter and letter is None:
        return {"status": "failed", "detail": "поле сопроводительного не найдено; отклик не отправлен",
                "screenshot": shot}
    if cover_letter:
        try:
            await letter.fill(cover_letter)
            letter_filled = True
            await page.wait_for_timeout(500)
        except Exception as exc:
            return {"status": "failed",
                    "detail": f"не удалось вставить сопроводительное; отклик не отправлен: {exc}",
                    "screenshot": shot}

    shot = await _shot(page, screenshots_dir, "before_submit")

    submit = await _visible_match(page.locator(SEL_SUBMIT))
    if submit is None:
        return {"status": "unknown",
                "detail": "форма отклика закрылась до подтверждения; проверь «Мои отклики» перед повтором",
                "screenshot": shot}
    if on_status and on_status("submitting") is False:
        return {"status": "cancelled", "detail": "отклик отменён до отправки HH",
                "screenshot": shot}
    await submit.click()
    # HH can leave the submit button spinning for several seconds. Do not close the
    # browser context after a short fixed sleep; wait for an explicit result, bounded.
    deadline = asyncio.get_running_loop().time() + _SUBMIT_CONFIRM_TIMEOUT_MS / 1000
    body2 = ""
    while True:
        body2 = await page.locator("body").inner_text()
        if application_confirmed(body2) or has_questionnaire(page.url, _normalized_body(body2)):
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await page.wait_for_timeout(min(1000, int(remaining * 1000)))

    shot2 = await _shot(page, screenshots_dir, "after_submit")
    if application_confirmed(body2):
        return {"status": "sent", "detail": f"письмо: {letter_filled}",
                "letter_attached": letter_filled, "screenshot": shot2}
    if has_questionnaire(page.url, _normalized_body(body2)):
        return {"status": "questionnaire",
                "detail": "анкета работодателя — ответь вручную", "screenshot": shot2}
    return {
        "status": "unknown",
        "detail": ("HH не подтвердил отклик за 30 секунд; проверь «Мои отклики» на HH "
                   f"перед повтором (письмо вставлено: {letter_filled})"),
        "screenshot": shot2,
    }
