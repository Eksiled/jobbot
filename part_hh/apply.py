"""Отклик на вакансию HH через браузер.

Флоу: открыть вакансию -> «Откликнуться» -> определить состояние HH: обязательное письмо,
немедленная отправка с последующим письмом или анкета для ручного заполнения.

dry_run=True — открывает вакансию и делает скриншот, но не нажимает «Откликнуться»:
на HH этот первый клик иногда уже отправляет отклик.
Любой признак капчи -> остановка (RuntimeError ловится выше).
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import re

from part_hh.parser import is_blocked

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
_POSTED_LETTER_SUCCESS_MARKERS = (
    "сопроводительное письмо добавлено",
    "сопроводительное письмо прикреплено",
    "письмо добавлено",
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


async def _add_letter_after_sent(page, cover_letter: str) -> bool:
    """Attach a cover letter to an already-sent HH response from its response page."""
    async def find_action():
        # HH varies between a button on the response card and a link/action in chat.
        # Prefer semantic controls; get_by_text is a fallback for markup changes.
        for locator in (
            page.get_by_role("button", name=_POSTED_LETTER_ACTION),
            page.get_by_role("link", name=_POSTED_LETTER_ACTION),
            page.locator("[data-qa*='letter'], [data-qa*='cover-letter']")
                .filter(has_text=re.compile(r"сопроводительное|добавить письмо", re.I)),
            page.get_by_text(_POSTED_LETTER_ACTION),
        ):
            match = await _visible_match(locator)
            if match:
                return match
        return None

    async def wait_action(timeout_ms: int):
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
        while True:
            match = await find_action()
            if match:
                return match
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            await page.wait_for_timeout(min(500, int(remaining * 1000)))

    trigger = await wait_action(_POSTED_LETTER_TIMEOUT_MS)
    if not trigger:
        # HH also exposes the action inside the employer chat on some response pages.
        chat = await _visible_match(page.get_by_role(
            "link", name=re.compile(r"перейти в чат", re.I)))
        if not chat:
            chat = await _visible_match(page.get_by_text(re.compile(r"перейти в чат", re.I)))
        if chat:
            try:
                await chat.click()
            except Exception:
                return False
            trigger = await wait_action(_POSTED_LETTER_TIMEOUT_MS)
    if not trigger:
        return False

    try:
        await trigger.click()
    except Exception:
        return False

    deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
    letter = None
    while letter is None:
        letter = await _visible_match(page.locator(f"{SEL_LETTER_INPUT}, textarea:visible"))
        if letter:
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        await page.wait_for_timeout(min(500, int(remaining * 1000)))

    try:
        await letter.fill(cover_letter)
        dialog = page.get_by_role("dialog").last
        buttons = dialog.get_by_role("button", name=re.compile(r"^(добавить|отправить|сохранить)$", re.I))
        submit = await _visible_match(buttons)
        if not submit:
            submit = await _visible_match(
                page.get_by_role("button", name=re.compile(r"^(добавить|отправить|сохранить)$", re.I)))
        if not submit:
            return False
        await submit.click()
    except Exception:
        return False

    # Verify that the form closed and HH retained the text before claiming attachment.
    deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
    while True:
        body = await page.locator("body").inner_text()
        normalized = _normalized_body(body)
        letter_visible = _normalized_body(cover_letter) in normalized
        success_notice = any(marker in normalized for marker in _POSTED_LETTER_SUCCESS_MARKERS)
        if not await letter.is_visible() and (letter_visible or success_notice):
            return True
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        await page.wait_for_timeout(min(500, int(remaining * 1000)))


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
        attached = await _add_letter_after_sent(page, cover_letter) if cover_letter else False
        return {"status": "sent", "detail": "отклик отправлен сразу",
                "letter_attached": attached,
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
