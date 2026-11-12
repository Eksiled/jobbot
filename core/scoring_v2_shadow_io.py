"""Скоринг v2 «в тени» — I/O: LLM-вызов, проверка на старте, кнопка разбивки.

Чистая часть — `core/scoring_v2_shadow.py`. Ничто здесь не влияет на v1: любая ошибка v2 →
WARN в лог и `None` (карточка уходит без строки v2), доставка не срывается.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from aiogram import F
from aiogram.types import InlineKeyboardButton

from core.language_req import language_settings, language_warning, missing_languages
from core.scoring_v2 import effective_scoring, resolve_preset, score_v2
from core.scoring_v2_shadow import (
    NO_V2_TEXT,
    SEND_FAILED_TEXT,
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
V2_LLM_TIMEOUT = 20.0
# Свой маленький пул потоков для v2: зависшие вызовы v2 не занимают общий пул `asyncio.to_thread`,
# которым пользуется v1. Слот освобождается, когда поток реально закончил (а не по таймауту ожидания).
V2_MAX_WORKERS = 2
_V2_EXECUTOR = ThreadPoolExecutor(max_workers=V2_MAX_WORKERS, thread_name_prefix="scoring-v2")
_V2_SLOTS = threading.BoundedSemaphore(V2_MAX_WORKERS)
_ALERT_TASKS: set = set()


def scoring_v2_enabled(ctx) -> bool:
    """Флаг `AppContext.scoring_v2_enabled`; контекст без атрибута (тесты/урезанный) = выключено."""
    return getattr(ctx, "scoring_v2_enabled", False) is True


async def _extract_facts(ctx, vacancy_text, profile, timeout):
    """LLM-вызов v2 в выделенном пуле. Пул занят → `_Busy` сразу, без очереди; таймаут → TimeoutError."""
    slots = _V2_SLOTS
    if not slots.acquire(blocking=False):
        raise _Busy
    try:
        future = _V2_EXECUTOR.submit(ctx.textgen.extract_match_facts, vacancy_text, profile)
    except BaseException:
        slots.release()
        raise
    future.add_done_callback(lambda _future: slots.release())
    return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)


class _Busy(Exception):
    pass


def _profiles(ctx) -> dict:
    app = ctx.app
    return getattr(app, "profiles", None) or {"default": getattr(app, "profile", None)}


async def compute_v2(
    ctx, vacancy_text, winner_profile, timeout: float | None = None, *, required=None,
) -> dict | None:
    """Запись v2 для профиля-победителя или None. Выключено / нет LLM → None БЕЗ вызова LLM.

    `timeout` — потолок ожидания LLM в секундах; None → `V2_LLM_TIMEOUT` (TG передаёт свой, короче).

    Любой сбой (исключение, таймаут `V2_LLM_TIMEOUT`, занятый пул v2, сломанная текущая конфигурация,
    нераспознанные факты, нет пресета, нет балла) → None + WARN; никогда 0.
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
            limit = V2_LLM_TIMEOUT if timeout is None else timeout
            facts = await _extract_facts(ctx, vacancy_text, winner_profile, limit)
        except _Busy:
            ctx.log.warning("[scoring_v2] пул v2 занят (%d зависших вызовов); v2 пропущен", V2_MAX_WORKERS)
            return None
        except TimeoutError:
            ctx.log.warning("[scoring_v2] LLM не ответила за %s с; v2 пропущен", limit)
            return None
        if not isinstance(facts, dict):
            ctx.log.warning("[scoring_v2] факты вакансии не извлечены; v2 пропущен")
            return None
        cap, base = language_settings(ctx.app.cfg, _profiles(ctx))
        scoring = effective_scoring(winner_profile, base)
        preset = resolve_preset(ctx.app.cfg, scoring)
        if preset is None:
            ctx.log.warning("[scoring_v2] пресет %r не найден; v2 пропущен", scoring.preset)
            return None
        entry = v2_entry(score_v2(facts, scoring, preset), preset.name, facts.get('work_format'))
        missing = missing_languages(
            vacancy_text if required is None else required, winner_profile, base,
        )
        if entry is not None and missing and entry['score'] > cap:
            entry['raw_language'] = entry['score']
            entry['score'] = cap
            entry['warnings'].append(language_warning(missing))
        if entry is None:
            ctx.log.warning("[scoring_v2] нет данных для оценки; v2 пропущен")
        return entry
    except Exception as exc:
        ctx.log.warning("[scoring_v2] расчёт v2 не удался: %s", type(exc).__name__, exc_info=True)
        return None


async def with_v2(
    ctx, vacancy_text, scores, best_key, timeout: float | None = None, *, required=None,
) -> dict:
    """`scores` с записью v2 у победителя — или ТОТ ЖЕ объект `scores`, если v2 нет. Не бросает.

    Остальные профили не оцениваются (один LLM-вызов на вакансию). Сохраняет результат вызывающий.
    """
    try:
        if not scoring_v2_enabled(ctx) or not isinstance(scores, dict) or best_key not in scores:
            return scores
        entry = await compute_v2(
            ctx, vacancy_text, _profiles(ctx).get(best_key), timeout, required=required,
        )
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


def _current_errors(ctx) -> list[str]:
    app = ctx.app
    return check_scoring_v2(app.cfg, getattr(app, "profiles", None), getattr(app, "profile", None))


async def _alert_errors(ctx, errors: list[str]) -> None:
    shown = errors[:_MAX_ERRORS_SHOWN]
    more = len(errors) - len(shown)
    message = ("⚠️ Скоринг v2 выключен: ошибки в настройках. Основная оценка работает как раньше.\n"
               + "\n".join(f"• {error}" for error in shown)
               + (f"\n…и ещё {more} (см. лог)" if more > 0 else ""))
    try:
        await ctx.notifier.send(message[:3500])
    except Exception as exc:
        ctx.log.warning("[scoring_v2] уведомление об ошибках не отправлено: %s", type(exc).__name__)


async def init_scoring_v2(ctx) -> bool:
    """Проверка конфигурации v2 на старте → `ctx.scoring_v2_enabled`. Старт не блокирует.

    Ошибки → WARN в лог + ОДНО уведомление владельцу, v2 выключен; v1 работает как раньше.
    """
    errors = _current_errors(ctx)
    ctx.scoring_v2_enabled = not errors
    if not errors:
        ctx.log.info("[scoring_v2] конфигурация в порядке — v2 считается в тени")
        return True
    for error in errors:
        ctx.log.warning("[scoring_v2] ошибка конфигурации: %s", error)
    await _alert_errors(ctx, errors)
    return False


def revalidate_scoring_v2(ctx) -> bool:
    """Перепроверка после перечитывания профилей на лету: флаг `scoring_v2_enabled` в ОБЕ стороны.

    Сломали → выключить + WARN + одно уведомление владельцу (только при переходе вкл→выкл; уже
    выключен и всё ещё сломан → только лог). Починили → включить + строка в лог. Синхронная и не
    бросает: уведомление уходит отдельной задачей и не задерживает ответ владельцу.
    """
    if not hasattr(ctx, "scoring_v2_enabled"):
        return False   # урезанный контекст (тесты): v2 не инициализировался — ничего не трогаем
    log = getattr(ctx, "log", None) or logging.getLogger("jobbot")
    try:
        was_enabled = scoring_v2_enabled(ctx)
        errors = _current_errors(ctx)
        ctx.scoring_v2_enabled = not errors
        if not errors:
            if not was_enabled:
                log.info("[scoring_v2] конфигурация исправлена — v2 снова считается в тени")
            return True
        for error in errors:
            log.warning("[scoring_v2] ошибка конфигурации после правки профилей: %s", error)
        if was_enabled:
            task = asyncio.get_running_loop().create_task(_alert_errors(ctx, errors))
            _ALERT_TASKS.add(task)
            task.add_done_callback(_ALERT_TASKS.discard)
        return False
    except Exception as exc:
        log.warning("[scoring_v2] перепроверка конфигурации не удалась: %s", type(exc).__name__, exc_info=True)
        return scoring_v2_enabled(ctx)


def _stored_scores(ctx, src: str, ident: str):
    if src == "tg":
        row = ctx.db.get_tg_vacancy(int(ident))
    elif src == "hh":
        row = ctx.db.hh_get(ident)
    elif src == "linkedin":
        row = ctx.db.linkedin_get(ident)
    else:
        row = ctx.db.habr_get(ident)
    return scores_from_json(row["match_scores"]) if row is not None else None


def breakdown_text(ctx, src: str, ident) -> str | None:
    """Текст разбивки v2 по сохранённой записи вакансии (БД, без пересчёта); нет строки/v2 → None.

    Один рендер для кнопки «🧪 разбивка v2» и для проверок `/smoke`. Ошибки чтения БД летят наружу.
    """
    return format_breakdown(v2_of(_stored_scores(ctx, src, str(ident))))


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
            text = breakdown_text(ctx, *parsed)
        except Exception as exc:
            ctx.log.warning("[scoring_v2] разбивка не прочитана: %s", type(exc).__name__, exc_info=True)
            text = None
        if text is None:
            await cb.answer(NO_V2_TEXT)
            return
        try:
            await ctx.notifier.send(text)
        except Exception as exc:
            ctx.log.warning("[scoring_v2] разбивка не отправлена: %s", type(exc).__name__, exc_info=True)
            await cb.answer(SEND_FAILED_TEXT)
            return
        await cb.answer()

    ctx.notifier.dp.callback_query.register(
        on_breakdown, F.data.startswith("v2b:"), F.from_user.id == ctx.notifier.owner_id)
