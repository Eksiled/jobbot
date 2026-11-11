"""Скоринг v2 «в тени» — I/O: LLM-вызов, проверка на старте, кнопка разбивки.

Чистая часть — `core/scoring_v2_shadow.py`. Ничто здесь не влияет на v1: любая ошибка v2 →
WARN в лог и `None` (карточка уходит без строки v2), доставка не срывается.
"""
from __future__ import annotations

import asyncio
import json

from aiogram import F
from aiogram.types import InlineKeyboardButton

from core.scoring_v2 import effective_scoring, resolve_preset, score_v2
from core.scoring_v2_shadow import (
    NO_V2_TEXT,
    V2_BUTTON_TEXT,
    attach_v2,
    check_scoring_v2,
    format_breakdown,
    parse_v2_callback,
    v2_callback_data,
    v2_entry,
    v2_of,
)

_MAX_ERRORS_SHOWN = 5
# Потолок ожидания LLM-вызова v2 (сек): зависший провайдер не должен держать доставку карточек.
V2_LLM_TIMEOUT = 45.0


def scoring_v2_enabled(ctx) -> bool:
    """Флаг `AppContext.scoring_v2_enabled`; контекст без атрибута (тесты/урезанный) = выключено."""
    return getattr(ctx, "scoring_v2_enabled", False) is True


def _profiles(ctx) -> dict:
    app = ctx.app
    return getattr(app, "profiles", None) or {"default": getattr(app, "profile", None)}


async def compute_v2(ctx, vacancy_text, winner_profile) -> dict | None:
    """Запись v2 для профиля-победителя или None. Выключено / нет LLM → None БЕЗ вызова LLM.

    Любой сбой (исключение, таймаут `V2_LLM_TIMEOUT`, сломанная текущая конфигурация, нераспознанные
    факты, нет пресета, нет балла) → None + WARN; никогда 0.
    """
    if not scoring_v2_enabled(ctx) or getattr(ctx, "textgen", None) is None:
        return None
    try:
        if winner_profile is None:
            ctx.log.warning("[scoring_v2] нет профиля-победителя; v2 пропущен")
            return None
        # Профили меняются на лету (/onboard), а флаг ставится только на старте: перепроверяем
        # ТЕКУЩУЮ конфигурацию до LLM-вызова — сломанная не должна тратить вызовы.
        app = ctx.app
        errors = check_scoring_v2(app.cfg, getattr(app, "profiles", None), getattr(app, "profile", None))
        if errors:
            ctx.log.warning("[scoring_v2] конфигурация сломана (ошибок: %d), v2 пропущен: %s", len(errors), errors[0])
            return None
        try:
            facts = await asyncio.wait_for(
                asyncio.to_thread(ctx.textgen.extract_match_facts, vacancy_text, winner_profile),
                timeout=V2_LLM_TIMEOUT)
        except TimeoutError:
            ctx.log.warning("[scoring_v2] LLM не ответила за %s с; v2 пропущен", V2_LLM_TIMEOUT)
            return None
        if not isinstance(facts, dict):
            ctx.log.warning("[scoring_v2] факты вакансии не извлечены; v2 пропущен")
            return None
        base = next(iter(_profiles(ctx).values()))
        scoring = effective_scoring(winner_profile, base)
        preset = resolve_preset(ctx.app.cfg, scoring)
        if preset is None:
            ctx.log.warning("[scoring_v2] пресет %r не найден; v2 пропущен", scoring.preset)
            return None
        entry = v2_entry(score_v2(facts, scoring, preset), preset.name)
        if entry is None:
            ctx.log.warning("[scoring_v2] нет данных для оценки; v2 пропущен")
        return entry
    except Exception as exc:
        ctx.log.warning("[scoring_v2] расчёт v2 не удался: %s", type(exc).__name__, exc_info=True)
        return None


async def with_v2(ctx, vacancy_text, scores, best_key) -> dict:
    """`scores` с записью v2 у победителя — или ТОТ ЖЕ объект `scores`, если v2 нет. Не бросает.

    Остальные профили не оцениваются (один LLM-вызов на вакансию). Сохраняет результат вызывающий.
    """
    try:
        if not scoring_v2_enabled(ctx) or not isinstance(scores, dict) or best_key not in scores:
            return scores
        entry = await compute_v2(ctx, vacancy_text, _profiles(ctx).get(best_key))
        return attach_v2(scores, best_key, entry) if entry is not None else scores
    except Exception as exc:
        ctx.log.warning("[scoring_v2] расчёт v2 не удался: %s", type(exc).__name__, exc_info=True)
        return scores


def scores_from_json(raw) -> dict | None:
    """`match_scores` из строки БД → dict; пусто/битое → None (без исключений)."""
    try:
        scores = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    return scores if isinstance(scores, dict) else None


def v2_button_row(src: str, ident, scores) -> list[InlineKeyboardButton]:
    """Ряд с кнопкой «🧪 разбивка v2» — только если у победителя есть v2; иначе пустой список.

    `scores` — разобранный `match_scores` или его JSON-строка из БД.
    """
    if isinstance(scores, str):
        scores = scores_from_json(scores)
    data = v2_callback_data(src, ident)
    if data is None or v2_of(scores) is None:
        return []
    return [InlineKeyboardButton(text=V2_BUTTON_TEXT, callback_data=data)]


async def init_scoring_v2(ctx) -> bool:
    """Проверка конфигурации v2 на старте → `ctx.scoring_v2_enabled`. Старт не блокирует.

    Ошибки → WARN в лог + ОДНО уведомление владельцу, v2 выключен; v1 работает как раньше.
    """
    app = ctx.app
    errors = check_scoring_v2(app.cfg, getattr(app, "profiles", None), getattr(app, "profile", None))
    ctx.scoring_v2_enabled = not errors
    if not errors:
        ctx.log.info("[scoring_v2] конфигурация в порядке — v2 считается в тени")
        return True
    for error in errors:
        ctx.log.warning("[scoring_v2] ошибка конфигурации: %s", error)
    shown = errors[:_MAX_ERRORS_SHOWN]
    more = len(errors) - len(shown)
    message = ("⚠️ Скоринг v2 выключен: ошибки в настройках. Основная оценка работает как раньше.\n"
               + "\n".join(f"• {error}" for error in shown)
               + (f"\n…и ещё {more} (см. лог)" if more > 0 else ""))
    try:
        await ctx.notifier.send(message[:3500])
    except Exception as exc:
        ctx.log.warning("[scoring_v2] уведомление об ошибках не отправлено: %s", type(exc).__name__)
    return False


def _stored_scores(ctx, src: str, ident: str):
    if src == "tg":
        row = ctx.db.get_tg_vacancy(int(ident))
    elif src == "hh":
        row = ctx.db.hh_get(ident)
    else:
        row = ctx.db.habr_get(ident)
    return scores_from_json(row["match_scores"]) if row is not None else None


async def setup(ctx) -> None:
    """Старт: проверка конфигурации + регистрация обработчика кнопки разбивки (только владелец)."""
    try:
        await init_scoring_v2(ctx)
    except Exception as exc:
        ctx.scoring_v2_enabled = False
        ctx.log.warning("[scoring_v2] проверка на старте упала: %s", type(exc).__name__, exc_info=True)

    async def on_breakdown(cb):
        parsed = parse_v2_callback(cb.data)
        if not parsed:
            await cb.answer("Некорректный идентификатор")
            return
        try:
            text = format_breakdown(v2_of(_stored_scores(ctx, *parsed)))
        except Exception as exc:
            ctx.log.warning("[scoring_v2] разбивка не прочитана: %s", type(exc).__name__, exc_info=True)
            text = None
        if text is None:
            await cb.answer(NO_V2_TEXT)
            return
        await ctx.notifier.send(text)
        await cb.answer()

    ctx.notifier.dp.callback_query.register(
        on_breakdown, F.data.startswith("v2b:"), F.from_user.id == ctx.notifier.owner_id)
