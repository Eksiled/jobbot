"""Автовключение источников после ПЕРВОЙ анкеты установки (#177): I/O-оболочка над core/sources_autoenable.

Вызывается из `form_flow._finish` в самом конце, один раз на установку (только первый профиль).
Фоновые циклы HH/discovery/LinkedIn уже запущены (или отложены до готового профиля) и перечитывают
`ctx.app.cfg` на каждом проходе — рестарт не нужен; HH-цикл подхватит флаг в пределах ~10 минут.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import sources_autoenable as sa
from core.config import read_overrides, set_override
from core.scoring import effective_roles

_LOG = logging.getLogger(__name__)


def _apply(ctx, decision: sa.Decision, write) -> bool:
    """Применить решение к живому конфигу и overrides. False — записать не удалось (конфиг откатили)."""
    if not decision.enable and not sa.source_is_on(ctx.app.cfg, decision.source):
        return True   # и так выключен — писать нечего
    if decision.enable and decision.source == sa.HABR and sa.source_is_on(ctx.app.cfg, sa.HABR):
        return True   # Хабр включён по умолчанию (#186, 2а): не пишем в overrides — значение остаётся неявным
    if not decision.enable and decision.source == sa.HH:
        # Фон HH без ролей: гасим только в живом конфиге, в overrides НЕ пишем — отсутствие ключа и есть сигнал
        # «пользователь не трогал», по нему первый /addrole включит фон сам (без ролей цикл HH ничего не ищет).
        sa.set_cfg_path(ctx.app.cfg, sa.SOURCE_KEYS[sa.HH][0], False)
        return True
    return sa.set_source(ctx.app.cfg, decision.source, decision.enable, write)


async def apply_autoenable(ctx, binding, *, first_profile: bool, starter_ok: bool, probe=None,
                           write=set_override, roles_hint: str):
    """Решить и ЗАПИСАТЬ включение источников; вернуть `(текст, клавиатура)` для `send` или None (нечего сообщать).

    Ничего не делает не на первой анкете установки. Источник, уже заданный в overrides (даже `false`), не
    трогаем. Сбой пробы LinkedIn — не вердикт: источник остаётся выключенным, текст честный. Отправку
    сообщения делает вызывающий отдельно: сбой Telegram не отменяет уже записанное.
    """
    if not first_profile:
        return None
    try:
        overrides = read_overrides()
    except Exception:
        _LOG.warning("Could not read the overrides; sources are not auto-enabled", exc_info=True)
        return None
    explicit = frozenset(s for s in sa.SOURCES if sa.is_explicit(overrides, s))
    li_probe = None
    if sa.LINKEDIN not in explicit and not ctx.app.cfg.linkedin.enabled:
        if probe is None:
            from part_linkedin.source import probe_guest_search as probe
        try:
            li_probe = await asyncio.to_thread(probe)
        except Exception:
            _LOG.warning("The LinkedIn availability probe crashed", exc_info=True)
            li_probe = sa.PROBE_UNKNOWN
    decisions = sa.plan_autoenable(has_hh_roles=bool(effective_roles(binding)), starter_ok=starter_ok,
                                   linkedin_probe=li_probe, explicit=explicit)
    failed = frozenset(d.source for d in decisions if not _apply(ctx, d, write))
    text, buttons = sa.build_message(decisions, explicit, failed, roles_hint=roles_hint,
                                     habr_custom_divisions=bool(ctx.app.cfg.habr.divisions))
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"set:{sa.CB_OFF_PREFIX}{source}")]
        for label, source in buttons]) if buttons else None
    return text, markup


async def send(message, result) -> None:
    """Отправить итоговое сообщение; сбой отправки — WARN (источники уже включены)."""
    if result is None:
        return
    text, markup = result
    try:
        await message.answer(text, reply_markup=markup)
    except Exception:
        _LOG.warning("Could not send the sources auto-enable message", exc_info=True)
