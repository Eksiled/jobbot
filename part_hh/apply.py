"""Отклик на вакансию HH через браузер.

Флоу: открыть вакансию -> «Откликнуться» -> (если появилось поле письма) вставить
сопроводительное -> submit -> скриншот + проверка «вы откликнулись».

dry_run=True — делает всё, КРОМЕ финального submit (для безопасного первого теста).
Любой признак капчи -> остановка (RuntimeError ловится выше).
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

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
                           screenshots_dir: Path, dry_run: bool = True) -> dict:
    """Откликнуться. -> {status, detail, screenshot}.
    status: sent / already / blocked / failed / dry_run / unknown."""
    await page.goto(vacancy_url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(2000)

    if await is_blocked(page):
        return {"status": "blocked", "detail": "капча/логин", "screenshot": ""}

    body = (await page.locator("body").inner_text()).lower()
    if "вы откликнулись" in body:
        return {"status": "already", "detail": "уже откликались", "screenshot": ""}

    respond = page.locator(SEL_RESPOND).first
    if await respond.count() == 0:
        return {"status": "failed", "detail": "кнопка «Откликнуться» не найдена",
                "screenshot": await _shot(page, screenshots_dir, "no_respond")}

    await respond.click()
    await page.wait_for_timeout(2500)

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
    letter = page.locator(SEL_LETTER_INPUT).first
    if cover_letter and await letter.count() > 0:
        try:
            await letter.fill(cover_letter)
            letter_filled = True
            await page.wait_for_timeout(500)
        except Exception:
            pass

    shot = await _shot(page, screenshots_dir, "before_submit")

    if dry_run:
        return {"status": "dry_run",
                "detail": f"дошли до submit (письмо вставлено: {letter_filled}), submit НЕ нажат",
                "screenshot": shot}

    submit = page.locator(SEL_SUBMIT).first
    if await submit.count() == 0:
        return {"status": "unknown",
                "detail": "кнопка подтверждения не найдена — проверь скриншот",
                "screenshot": shot}
    await submit.click()
    await page.wait_for_timeout(2500)

    body2 = (await page.locator("body").inner_text()).lower()
    applied = "вы откликнулись" in body2 or "отклик доставлен" in body2 or "отклик отправлен" in body2
    shot2 = await _shot(page, screenshots_dir, "after_submit")
    if applied:
        return {"status": "sent", "detail": f"письмо: {letter_filled}", "screenshot": shot2}
    # Не подтвердилось — частый случай: анкета работодателя (доп. вопросы). Это не ошибка,
    # а повод ответить вручную: отдельный статус, чтобы не слать ложное «Не вышло».
    if has_questionnaire(page.url, body2):
        return {"status": "questionnaire",
                "detail": "анкета работодателя — ответь вручную", "screenshot": shot2}
    return {"status": "unknown", "detail": f"письмо: {letter_filled}", "screenshot": shot2}
