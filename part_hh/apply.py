"""Отклик на вакансию HH через браузер.

Флоу: открыть вакансию -> «Откликнуться» -> определить состояние HH: обязательное письмо,
немедленная отправка с последующим письмом или анкета для ручного заполнения.

dry_run=True — открывает вакансию и делает скриншот, но не нажимает «Откликнуться»:
на HH этот первый клик иногда уже отправляет отклик.
Любой признак капчи -> остановка (RuntimeError ловится выше).
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error as BrowserError

from part_hh.browser import is_logged_out
from part_hh.parser import is_blocked, is_login_redirect

_log = logging.getLogger("jobbot")

SEL_RESPOND = "[data-qa='vacancy-response-link-top']"
SEL_LETTER_TOGGLE = ("[data-qa='add-cover-letter'], "
                     "[data-qa='vacancy-response-letter-toggle'], "
                     "button:has-text('Сопроводительное')")
SEL_HIDDEN_RESUME = "[data-qa='hidden-resume-warning']"
SEL_RESUME_DROPDOWN = "[data-qa='resume-title']"
SEL_RESPONSE_MODAL = "[role='dialog'], [aria-modal='true'], .magritte-modal"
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
# Модалка «другая страна» (#170): для зарубежной вакансии HH после «Откликнуться»
# показывает предупреждение с кнопками «Все равно откликнуться» / «Отменить» и без
# подтверждения отклик не уходит. Кнопка подтверждения нажимается ТОЛЬКО по решению
# владельца (HITL через on_foreign_modal) — автоматика за пользователя это не решает.
_FOREIGN_MODAL_MARKERS = (
    "вы откликаетесь на вакансию в другой стране",
)
_FOREIGN_CONFIRM_ACTION = re.compile(r"^вс[её] равно откликнуться$", re.I)
_RESPONSE_FORM_TIMEOUT_MS = 30_000
_LETTER_FIELD_TIMEOUT_MS = 8_000
_PRE_APPLY_DELAY_MS = (1500, 4500)  # рандомная пауза перед откликом (анти-бот на свежих вакансиях)
_SUBMIT_CONFIRM_TIMEOUT_MS = 30_000
_POSTED_LETTER_TIMEOUT_MS = 10_000
_CHAT_READY_TIMEOUT_MS = 30_000
_POSTED_LETTER_ACTION = re.compile(
    r"(?:добавить|приложить)\s+(?:сопроводительное(?:\s+письмо)?|письмо)|"
    r"добавить\s+сопровод", re.I)
_CHAT_ACTION = re.compile(r"^(?:чат|чат с работодателем|перейти в чат|написать работодателю)$", re.I)
_VACANCY_CHAT_TOP = ".vacancy-actions_magritte-vacancy-top [data-qa='vacancy-response-link-view-topic']"
_CHAT_VACANCY_LINK = "a[data-qa='chatik-header-vacancy-link']"
_CHAT_DISABLED = re.compile(r"работодатель отключил переписку по\s+данной вакансии", re.I)
_CHAT_COMPOSER = (
    "textarea[data-qa='text-input'], "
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
    warned = False
    while True:
        blocked = await is_blocked(page)
        if blocked is True:
            return 'blocked'
        if blocked is None and not warned:
            _log.warning('[part_hh] HH block state unknown during response')
            warned = True
        body = _normalized_body(await page.locator("body").inner_text())
        if has_questionnaire(page.url, body):
            return "questionnaire"
        if await _visible_match(page.locator(SEL_SUBMIT)):
            return "letter_form"
        if has_foreign_modal(body):
            # Предупреждение «другая страна» остаётся баннером и внутри формы письма
            # (#170): блокирующей модалью считаем только состояние с видимой кнопкой
            # «Все равно откликнуться» — иначе после подтверждения зациклимся на баннере.
            if await _visible_match(page.get_by_role("button", name=_FOREIGN_CONFIRM_ACTION)):
                return "foreign_modal"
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


def _hh_regional_host(hostname: str | None) -> bool:
    """True for hh.ru itself and its regional subdomains (spb.hh.ru, …)."""
    return bool(hostname) and (hostname == "hh.ru" or hostname.endswith(".hh.ru"))


def _same_vacancy(expected_url: str, actual_url: str) -> bool:
    try:
        expected, actual = urlsplit(expected_url), urlsplit(actual_url)
        path = expected.path.rstrip("/")
        if not re.fullmatch(r"/vacancy/\d+", path):
            return False
        if actual.path.rstrip("/") != path:
            return False
        if _same_origin(expected_url, actual_url):
            return True
        # HH редиректит на региональный поддомен (hh.ru -> spb.hh.ru) по региону аккаунта
        # (B93): это тот же источник — сравниваем регистрируемый домен hh.ru, а не точный
        # хост. Чужой домен (в т.ч. hh.ru.evil.test) по-прежнему не проходит.
        return (expected.scheme == actual.scheme == "https"
                and _hh_regional_host(expected.hostname)
                and _hh_regional_host(actual.hostname)
                and (expected.port or 443) == (actual.port or 443)
                and not expected.username and not expected.password
                and not actual.username and not actual.password)
    except ValueError:
        return False


def _trusted_chat_url(url: str) -> bool:
    return (_same_origin("https://chatik.hh.ru", url)
            and bool(re.fullmatch(r"/chat/\d+", urlsplit(url).path)))


async def _chat_matches_vacancy(frame, vacancy_url: str) -> bool:
    if not _trusted_chat_url(frame.url):
        return False
    link = await _unique_visible(frame.locator(_CHAT_VACANCY_LINK))
    if link is None:
        return False
    href = await link.get_attribute("href")
    return bool(href and _same_vacancy(vacancy_url, urljoin(frame.url, href)))


async def _find_vacancy_chat(page, vacancy_url: str):
    """Prefer the main vacancy's action over its repeated footer button."""
    if not _same_vacancy(vacancy_url, page.url):
        raise ValueError("Страница больше не соответствует вакансии отклика")
    chat = await _unique_visible(page.locator(_VACANCY_CHAT_TOP))
    if chat is not None:
        return chat
    return await _unique_visible(page.get_by_role("button", name=_CHAT_ACTION)
        .or_(page.get_by_role("link", name=_CHAT_ACTION)))


async def _wait_vacancy_chat_frame(page, vacancy_url: str):
    deadline = asyncio.get_running_loop().time() + _CHAT_READY_TIMEOUT_MS / 1000
    last_stage = None
    while True:
        if not _same_vacancy(vacancy_url, page.url):
            return None
        matches = []
        trusted = visible = reloading = 0
        for frame in page.frames:
            if not _trusted_chat_url(frame.url):
                continue
            trusted += 1
            try:
                element = await frame.frame_element()
                if await element.is_visible():
                    visible += 1
                    if await _chat_matches_vacancy(frame, vacancy_url):
                        matches.append(frame)
            except BrowserError:
                # A frame can navigate/detach during chat boot. This is before any
                # fill/submit; wait for a fresh, fully verified frame, within budget.
                reloading += 1
        if len(matches) > 1:
            raise ValueError("Несколько чатов текущей вакансии: отправка остановлена")
        if matches:
            _log.info("[part_hh] письмо: iframe чата готов, вакансия подтверждена")
            return matches[0]
        stage = (trusted, visible, reloading)
        if stage != last_stage:
            _log.info("[part_hh] письмо: ожидание чата (iframe=%d, видимых=%d, перезагружаются=%d)",
                      *stage)
            last_stage = stage
        if asyncio.get_running_loop().time() >= deadline:
            _log.warning("[part_hh] письмо: чат не подтвердил готовность за %d мс "
                         "(iframe=%d, видимых=%d, перезагружаются=%d)",
                         _CHAT_READY_TIMEOUT_MS, *stage)
            return None
        await page.wait_for_timeout(250)


async def _send_posted_letter(page, letter, cover_letter: str, *, in_chat: bool,
                              expected_url: str | None = None, recipient_guard=None) -> bool | None:
    """False before submit; None if delivery is ambiguous; True with visible proof."""
    try:
        expected_url = expected_url or page.url
        if not _same_origin(expected_url, page.url):
            _log.warning("[part_hh] письмо: переход за пределы исходного HTTPS origin")
            return False
        if recipient_guard is not None and not await recipient_guard():
            _log.warning("[part_hh] письмо: адресат не подтверждён до ввода")
            return False
        await letter.fill(cover_letter)
        scope = letter.locator("xpath=ancestor::form[1]")
        if not await scope.count():
            scope = letter.locator("xpath=ancestor::*[@role='dialog' or @aria-modal='true'][1]")
        if not await scope.count() and in_chat:
            scope = letter.locator("xpath=ancestor::*[@data-qa='chatik-message-input'][1]")
        if not await scope.count():
            _log.warning("[part_hh] письмо: нет локального контейнера кнопки отправки")
            return False
        deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
        while True:
            submit = await _unique_visible(scope.get_by_role(
                "button", name=re.compile(r"^(добавить|отправить(?:\s+сообщение)?|сохранить)$", re.I)))
            if not submit:
                submit = await _unique_visible(scope.locator(
                    "button[type='submit'], input[type='submit'], button[data-qa*='send']"))
            if submit is not None and await submit.is_enabled():
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                _log.warning("[part_hh] письмо: нет единственной доступной кнопки отправки в форме")
                return False
            if not _same_origin(expected_url, page.url):
                return False
            if recipient_guard is not None and not await recipient_guard():
                return False
            await page.wait_for_timeout(min(100, max(1, int(remaining * 1000))))
        if not _same_origin(expected_url, page.url):
            _log.warning("[part_hh] письмо: origin изменился перед отправкой")
            return False
        if recipient_guard is not None and not await recipient_guard():
            _log.warning("[part_hh] письмо: адресат изменился перед отправкой")
            return False
    except Exception as exc:
        # Playwright call logs can include fill(value), hence personal cover text.
        _log.warning("[part_hh] письмо: подготовка формы не удалась (%s)", type(exc).__name__)
        return False
    try:
        await submit.click()
        deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
        while True:
            if not _same_origin(expected_url, page.url):
                return None
            if recipient_guard is not None and not await recipient_guard():
                return None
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
    except Exception as exc:
        _log.warning("[part_hh] письмо: результат после submit неизвестен (%s)", type(exc).__name__)
        return None


async def _add_letter_after_sent(page, cover_letter: str, *,
                                 expected_url: str | None = None) -> bool | None:
    """Send the cover letter after instant apply, preferably in the employer chat."""
    expected_url = expected_url or page.url
    if not _same_origin(expected_url, page.url):
        _log.warning("[part_hh] письмо: страница ответа вне исходного HTTPS origin")
        return False
    target = page
    target_url = expected_url
    async def recipient_guard():
        if not _same_vacancy(expected_url, page.url):
            return False
        return target is page or (target.url == target_url
                                  and await _chat_matches_vacancy(target, expected_url))

    async def find_letter_action():
        return await _unique_visible(target.get_by_role("button", name=_POSTED_LETTER_ACTION)
            .or_(target.get_by_role("link", name=_POSTED_LETTER_ACTION)))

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

    async def add_via_action(action, *, in_chat: bool) -> bool | None:
        try:
            if not await recipient_guard():
                return False
            await action.click()
        except Exception as exc:
            _log.warning("[part_hh] письмо: не удалось открыть форму добавления (%s)", type(exc).__name__)
            return False

        deadline = asyncio.get_running_loop().time() + _CHAT_READY_TIMEOUT_MS / 1000
        while True:
            # Prefer a dedicated letter editor even when chat and letter dialogs coexist.
            letter = await _unique_visible(target.locator(
                "[data-qa='vacancy-response-popup-form-letter-input'], "
                "textarea[data-qa*='letter'], textarea[placeholder*='сопровод' i], "
                "[contenteditable='true'][data-qa*='letter']"))
            if not letter:
                letter = await _unique_visible(target.get_by_role("dialog").locator(SEL_LETTER_INPUT))
            if letter is None and in_chat:
                # Chatik reuses its message input in a dedicated cover-letter mode,
                # including when ordinary employer correspondence is disabled.
                editor = target.locator("[data-qa='chatik-message-input']").filter(
                    has=target.get_by_text("Сопроводительное письмо", exact=True))
                letter = await _unique_visible(editor.locator(_CHAT_COMPOSER))
            if letter:
                _log.info("[part_hh] письмо: редактор сопровода готов")
                return await _send_posted_letter(target, letter, cover_letter,
                    in_chat=in_chat, expected_url=target_url, recipient_guard=recipient_guard)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            await page.wait_for_timeout(min(500, int(remaining * 1000)))

    async def card_fallback():
        action = await wait_letter_action(_CHAT_READY_TIMEOUT_MS)
        return await add_via_action(action, in_chat=False) if action is not None else False

    # HH may expose the action on the response card; opening chat first also handles
    # accounts where the post-view attachment form is rejected by HH.
    deadline = asyncio.get_running_loop().time() + _CHAT_READY_TIMEOUT_MS / 1000
    chat = await _find_vacancy_chat(page, expected_url)
    while chat is None and asyncio.get_running_loop().time() < deadline:
        await page.wait_for_timeout(250)
        chat = await _find_vacancy_chat(page, expected_url)
    if chat:
        try:
            await chat.click(timeout=8000)
        except Exception as exc:
            _log.warning("[part_hh] письмо: не удалось открыть чат (%s)", type(exc).__name__)
            return await card_fallback()
        if not _same_origin(expected_url, page.url):
            _log.warning("[part_hh] письмо: чат открылся вне исходного HTTPS origin")
            return False

        target = await _wait_vacancy_chat_frame(page, expected_url)
        if target is None:
            # target_url is still expected_url here (reassigned to the frame url only below).
            target = page
            return await card_fallback()
        target_url = target.url

        # Prefer HH's dedicated attachment action inside the employer conversation.
        action = await wait_letter_action(_CHAT_READY_TIMEOUT_MS)
        if action is not None:
            # Once letter mode has been requested, never fall through to an ordinary
            # message: the mode may still be loading, or submission may be ambiguous.
            return await add_via_action(action, in_chat=True)

        deadline = asyncio.get_running_loop().time() + _POSTED_LETTER_TIMEOUT_MS / 1000
        while True:
            if not await recipient_guard():
                return False
            if _CHAT_DISABLED.search(_normalized_body(await target.locator("body").inner_text())):
                _log.warning("[part_hh] письмо: переписка отключена, кнопки добавления нет")
                return False
            composer = await _unique_visible(target.locator(
                "[data-qa='chatik-message-input']").locator(_CHAT_COMPOSER))
            if composer and await composer.is_enabled():
                return await _send_posted_letter(target, composer, cover_letter,
                    in_chat=True, expected_url=target_url, recipient_guard=recipient_guard)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            await page.wait_for_timeout(min(500, int(remaining * 1000)))

    # Fallback for HH layouts without a chat action: use the response-card attachment.
    return await card_fallback()


def has_questionnaire(url: str | None, body_lower: str) -> bool:
    """Чистый детект анкеты работодателя по URL/тексту (тестируемо, без браузера)."""
    if _QUESTIONNAIRE_URL in (url or "").lower():
        return True
    return any(m in body_lower for m in _QUESTIONNAIRE_MARKERS)


def has_foreign_modal(body_lower: str) -> bool:
    """Чистый детект модалки «другая страна» по тексту страницы (тестируемо, без браузера).

    Маркер — полная фраза предупреждения HH; бытовые упоминания («работа в другой
    стране» и т.п.) её не содержат и не матчатся (класс A)."""
    return any(m in body_lower for m in _FOREIGN_MODAL_MARKERS)


async def _shot(page, screenshots_dir: Path, tag: str) -> str:
    try:
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        p = screenshots_dir / f"{datetime.now():%Y%m%d_%H%M%S}_{tag}.png"
        await page.screenshot(path=str(p))
        return str(p)
    except Exception:
        return ""


async def _select_resume(page, resume_hash: str, resume_title: str) -> str:
    if not resume_hash and not resume_title:
        return 'skipped'
    try:
        dropdown = await _visible_match(page.locator(SEL_RESUME_DROPDOWN))
        if dropdown is None:
            _log.warning('[part_hh] список резюме не найден')
            return 'failed'
        if resume_title and (await dropdown.inner_text()).strip() == resume_title:
            return 'skipped'
        await dropdown.click()
        await page.wait_for_timeout(1000)
        if resume_hash:
            # JSON quoting makes the attribute value safe for the CSS selector.
            selector = f"[data-qa='cell']:has(input[type='radio'][value={json.dumps(resume_hash)}])"
            option = await _visible_match(page.locator(selector))
        else:
            option = None
            cells = page.locator("[data-qa='cell']:has(input[type='radio'])")
            for index in range(await cells.count()):
                cell = cells.nth(index)
                if not await cell.is_visible():
                    continue
                title = cell.locator("[data-qa='cell-text-content'], [data-qa='resume-title']").first
                if (await title.inner_text()).strip() == resume_title:
                    option = cell
                    break
        if option is None:
            _log.warning('[part_hh] нужное резюме не найдено')
            return 'failed'
        radio = option.locator("input[type='radio']")
        if await radio.is_checked():
            await page.keyboard.press('Escape')
            return 'skipped'
        await option.click()
        await page.wait_for_timeout(600)
        if resume_hash:
            modal = await _visible_match(page.locator(SEL_RESPONSE_MODAL))
            target = (modal if modal is not None else page).locator(
                f"input[type='radio'][value={json.dumps(resume_hash)}]")
            if await target.count() > 0:
                return 'selected' if await target.first.is_checked() else 'failed'
        active = await _visible_match(page.locator(SEL_RESUME_DROPDOWN))
        return 'selected' if active is not None and (await active.inner_text()).strip() == resume_title else 'failed'
    except Exception as exc:
        _log.warning('[part_hh] не удалось выбрать резюме (%s)', type(exc).__name__)
        return 'failed'


async def apply_to_vacancy(page, vacancy_url: str, cover_letter: str,
                           screenshots_dir: Path, dry_run: bool = True,
                           on_status=None, resume_hash: str = '', resume_title: str = '',
                           on_foreign_modal=None) -> dict:
    """Откликнуться. -> {status, detail, screenshot}.
    status: sent / already / blocked / failed / dry_run / questionnaire / unknown /
    foreign_declined.
    on_foreign_modal — async-колбэк подтверждения владельца для модалки «другая
    страна» (#170): возвращает True — нажимаем «Все равно откликнуться», иначе
    отклик не отправляется. Без колбэка модалка всегда трактуется как отказ
    (fail-safe)."""
    if not dry_run and not cover_letter.strip():
        return {"status": "failed", "detail": "пустое сопроводительное; отклик не отправлен",
                "screenshot": ""}
    await page.goto(vacancy_url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(2000)

    # Редирект на страницу входа = разлогин (а не «вакансия не та»): ловим ДО same_vacancy,
    # иначе вернули бы failed без паузы/алерта о перелогине.
    if is_login_redirect(page.url):
        return {"status": "relogin", "detail": "HH разлогинен — перелогинься", "screenshot": ""}

    if not _same_vacancy(vacancy_url, page.url):
        # В лог — без userinfo на случай нестандартного URL (креды не пишем, как и текст писем).
        actual_parts = urlsplit(page.url)
        safe_url = (actual_parts._replace(netloc=actual_parts.hostname or "").geturl()
                    if actual_parts.username or actual_parts.password else page.url)
        _log.warning("[part_hh] страница не соответствует вакансии: ожидали %s, фактически %s",
                     vacancy_url, safe_url)
        return {"status": "failed", "detail": "страница не соответствует выбранной вакансии; отклик не отправлен",
                "screenshot": ""}

    block_state = await is_blocked(page)
    if block_state is None:
        _log.warning("HH block state unknown; skipping application")
        return {"status": "check_unknown", "detail": "не удалось проверить блокировку HH; отклик пропущен", "screenshot": ""}
    if block_state:
        return {"status": "blocked", "detail": "капча/логин", "sent_possible": False, "screenshot": ""}
    if await is_logged_out(page):
        # Страница вакансии разлогиненному отдаётся как есть (is_blocked её не ловит):
        # клик «Откликнуться» привёл бы к логин-модалке, а не к отправке.
        return {"status": "relogin", "detail": "HH разлогинен — перелогинься", "screenshot": ""}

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

    if not _same_vacancy(vacancy_url, page.url):
        return {"status": "failed", "detail": "вакансия изменилась до отклика; отправка отменена",
                "screenshot": ""}
    if on_status and on_status("submitting") is False:
        return {"status": "cancelled", "detail": "статус уже изменился; отправка отменена",
                "screenshot": ""}
    await page.wait_for_timeout(random.randint(*_PRE_APPLY_DELAY_MS))
    # Пауза анти-бота: за это время страница могла уйти — перепроверяем до клика.
    if not _same_vacancy(vacancy_url, page.url):
        return {"status": "failed", "detail": "вакансия изменилась до отклика; отправка отменена",
                "screenshot": ""}
    await respond.click()
    state = await _wait_for_response_state(page)
    if state == "foreign_modal":
        # Модалка «другая страна» (#170): HH ждёт явного подтверждения. До клика
        # «Все равно откликнуться» отклик точно не отправлен — безопасно ждать
        # решения владельца; молчание/ошибка = отказ (fail-safe, класс B).
        approved = False
        if on_foreign_modal is not None:
            try:
                approved = bool(await on_foreign_modal())
            except Exception as exc:
                _log.warning("[part_hh] модалка «другая страна»: подтверждение владельца "
                             "не получено (%s)", type(exc).__name__)
        if not approved:
            _log.info("[part_hh] модалка «другая страна»: отклик отменён "
                      "(нет подтверждения владельца)")
            return {"status": "foreign_declined",
                    "detail": "вакансия в другой стране: HH просит подтверждение, "
                              "владелец не подтвердил — отклик не отправлен",
                    "screenshot": await _shot(page, screenshots_dir, "foreign_modal")}
        confirm = await _unique_visible(page.get_by_role("button", name=_FOREIGN_CONFIRM_ACTION))
        if confirm is None:
            return {"status": "unknown",
                    "detail": "модалка «другая страна»: кнопка подтверждения не найдена; "
                              "проверь «Мои отклики» перед повтором",
                    "screenshot": await _shot(page, screenshots_dir, "foreign_modal_no_button")}
        await confirm.click()
        state = await _wait_for_response_state(page)
        if state == "foreign_modal":
            return {"status": "unknown",
                    "detail": "модалка «другая страна» не закрылась после подтверждения; "
                              "проверь «Мои отклики» перед повтором",
                    "screenshot": await _shot(page, screenshots_dir, "foreign_modal_stuck")}
    if state == 'blocked':
        return {"status": "blocked", "detail": "капча во время отклика", "sent_possible": True,
                "screenshot": await _shot(page, screenshots_dir, 'captcha')}
    if state == "questionnaire":
        return {"status": "questionnaire", "detail": "анкета работодателя — ответь вручную",
                "screenshot": await _shot(page, screenshots_dir, "questionnaire")}
    if not _same_vacancy(vacancy_url, page.url):
        return {"status": "unknown", "detail": "страница изменилась после отклика; проверь HH перед повтором",
                "screenshot": ""}
    if state == "sent":
        if resume_hash or resume_title:
            _log.warning('[part_hh] АНОМАЛИЯ: отклик ушёл сразу, выбор резюме «%s» НЕ применён — использовано резюме HH по умолчанию', resume_title)
        try:
            # page.url, а не vacancy_url: после редиректа на региональный поддомен
            # (spb.hh.ru, B93) строгий _same_origin внутри досылки согласован только
            # с фактическим адресом; страница выше уже проверена _same_vacancy.
            delivery = await _add_letter_after_sent(
                page, cover_letter, expected_url=page.url) if cover_letter else False
        except Exception as exc:
            # The application is already confirmed; a chat/DOM error cannot undo it.
            _log.warning("[part_hh] отклик отправлен, но досылка письма прервана (%s)", type(exc).__name__)
            delivery = None
        if delivery is not True:
            _log.warning("[part_hh] АНОМАЛИЯ: отклик ушёл сразу, письмо не подтверждено (delivery=%s)", delivery)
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
    warned_block_unknown = False

    async def midflow_blocked(sent_possible):
        nonlocal warned_block_unknown
        state = await is_blocked(page)
        if state is None and not warned_block_unknown:
            _log.warning('[part_hh] HH block state unknown during application')
            warned_block_unknown = True
        if state is True:
            return {"status": "blocked", "detail": "капча во время отклика",
                    "sent_possible": sent_possible, "screenshot": await _shot(page, screenshots_dir, 'captcha')}
        return None

    blocked = await midflow_blocked(False)
    if blocked:
        return blocked
    warn = page.locator(SEL_HIDDEN_RESUME).first
    try:
        if await warn.count() > 0 and await warn.is_visible():
            return {"status": "failed",
                    "detail": "резюме скрыто от работодателей (поменяй видимость на «Видно всем») — отклик не отправлен",
                    "screenshot": await _shot(page, screenshots_dir, "hidden_resume")}
    except Exception as exc:
        # fail-open (отсутствие предупреждения — норма), но не молча: WARN в лог (CLAUDE.md, класс B).
        _log.warning("[part_hh] проверка скрытого резюме не удалась (%s)", type(exc).__name__)

    sel = await _select_resume(page, resume_hash, resume_title)
    if sel == 'failed':
        return {"status": "failed",
                "detail": f"не удалось выбрать резюме «{resume_title}»; отклик не отправлен",
                "screenshot": await _shot(page, screenshots_dir, "resume_select_failed")}

    if on_status and on_status("drafted") is False:
        return {"status": "cancelled", "detail": "отклик отменён до подтверждения HH",
                "screenshot": ""}

    shot = await _shot(page, screenshots_dir, "letter_form")

    # если прячется поле письма за тоглом — раскрыть
    toggle_error = False
    try:
        toggle = page.locator(SEL_LETTER_TOGGLE).first
        if await toggle.count() > 0 and await toggle.is_visible():
            await toggle.click()
            await page.wait_for_timeout(800)
    except Exception as exc:
        _log.warning("[part_hh] тоггл письма не нажался (%s)", type(exc).__name__)
        toggle_error = True

    blocked = await midflow_blocked(False)
    if blocked:
        return blocked
    # вставить сопроводительное, если есть поле
    letter_filled = False
    deadline = asyncio.get_running_loop().time() + _LETTER_FIELD_TIMEOUT_MS / 1000
    while True:
        letter = await _visible_match(page.locator(SEL_LETTER_INPUT))
        if letter is not None or not cover_letter:
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))
    if cover_letter and letter is None:
        result = {"status": "failed", "detail": "поле сопроводительного не раскрылось; отклик не отправлен",
                  "screenshot": shot}
        if not toggle_error:
            result["markup_missing"] = "letter_field"
        return result
    if cover_letter:
        try:
            if not _same_vacancy(vacancy_url, page.url):
                return {"status": "unknown", "detail": "страница изменилась до ввода письма; проверь HH",
                        "screenshot": ""}
            await letter.fill(cover_letter)
            await page.wait_for_timeout(500)
        except Exception as exc:
            _log.warning("[part_hh] не удалось заполнить модальное письмо (%s)", type(exc).__name__)
            return {"status": "failed",
                    "detail": f"не удалось вставить сопроводительное; отклик не отправлен ({type(exc).__name__})",
                    "screenshot": shot}
        try:
            filled_value = await letter.input_value()
        except Exception as exc:
            _log.warning("[part_hh] не удалось перечитать поле письма (%s)", type(exc).__name__)
            filled_value = ""
        if not filled_value.strip():
            return {"status": "failed",
                    "detail": "сопроводительное не вставилось в поле; отклик не отправлен",
                    "screenshot": shot}
        letter_filled = True

    shot = await _shot(page, screenshots_dir, "before_submit")

    submit = await _visible_match(page.locator(SEL_SUBMIT))
    if submit is None:
        return {"status": "unknown",
                "detail": "форма отклика закрылась до подтверждения; проверь «Мои отклики» перед повтором",
                "screenshot": shot}
    if not _same_vacancy(vacancy_url, page.url):
        return {"status": "unknown", "detail": "страница изменилась до отправки письма; проверь HH",
                "screenshot": ""}
    blocked = await midflow_blocked(False)
    if blocked:
        return blocked
    if on_status and on_status("submitting") is False:
        return {"status": "cancelled", "detail": "отклик отменён до отправки HH",
                "screenshot": shot}
    await submit.click()
    # HH can leave the submit button spinning for several seconds. Do not close the
    # browser context after a short fixed sleep; wait for an explicit result, bounded.
    deadline = asyncio.get_running_loop().time() + _SUBMIT_CONFIRM_TIMEOUT_MS / 1000
    body2 = ""
    while True:
        blocked = await midflow_blocked(True)
        if blocked:
            return blocked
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
