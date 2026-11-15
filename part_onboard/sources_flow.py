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


def _get_path(cfg, path: tuple[str, ...]):
    node = cfg
    for part in path:
        node = getattr(node, part)
    return node


def _live_value(cfg, source: str) -> bool:
    return any(_get_path(cfg, path) for path in sa.SOURCE_KEYS[source])


def _apply(ctx, decision: sa.Decision, write=set_override) -> bool:
    """Применить решение к живому конфигу и overrides. False — записать не удалось (конфиг откатили)."""
    cfg = ctx.app.cfg
    value = decision.enable
    if not value and not _live_value(cfg, decision.source):
        return True   # и так выключен — писать нечего
    before: dict[tuple[str, ...], object] = {}
    try:
        for path in sa.SOURCE_KEYS[decision.source]:
            before[path] = _get_path(cfg, path)
            sa.set_cfg_path(cfg, path, value)
            write(list(path), value)
    except Exception:
        _LOG.warning("Could not save the %s source switch", decision.source, exc_info=True)
        for path, old in before.items():
            sa.set_cfg_path(cfg, path, old)
        return False
    return True


async def autoenable(ctx, message, binding, *, first_profile: bool, starter_ok: bool,
                     probe=None, write=set_override, roles_hint: str) -> None:
    """Включить источники, для которых хватает данных, и одним сообщением сказать, что и почему.

    Ничего не делает не на первой анкете установки. Источник, уже заданный в overrides (даже `false`), не
    трогаем. Сбой пробы LinkedIn — не вердикт: источник остаётся выключенным, текст честный.
    """
    if not first_profile:
        return
    try:
        overrides = read_overrides()
    except Exception:
        _LOG.warning("Could not read the overrides; sources are not auto-enabled", exc_info=True)
        return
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
    text, buttons = sa.build_message(decisions, explicit, failed, roles_hint=roles_hint)
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"set:{sa.CB_OFF_PREFIX}{source}")]
        for label, source in buttons]) if buttons else None
    try:
        await message.answer(text, reply_markup=markup)
    except Exception:
        _LOG.warning("Could not send the sources auto-enable message", exc_info=True)
