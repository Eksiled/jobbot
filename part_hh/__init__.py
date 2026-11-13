"""ЧАСТЬ 2 — HH: автоотклик + сопроводительные (режим Б, Playwright).

Команды бота:
  /hh_test — безопасный тестовый прогон без нажатия «Откликнуться» (на HH первый клик
             иногда сразу отправляет отклик, поэтому полностью проверить отправку можно только /hh).
  /hh      — реальный прогон (отклики по подтверждению владельца).
  /screen  — вкл/выкл фоновый скрининг (батчами ищет мэтчи и шлёт карточки).

Фоновый скрининг: пока включён — батч из cfg.screen_batch вакансий, затем пауза
cfg.screen_pause_min минут, и снова. Мэтчи приходят карточкой с кнопкой «Откликнуться».

Логин в HH — один раз: python -m part_hh.login (см. part_hh/login.py).
"""
from __future__ import annotations

import asyncio
import random
import re

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from core.background import background_sleep, mark_progress
from core.config import set_override
from core.context import AppContext
from core.timeutils import local_hour
from part_hh import block
from part_hh.block import paused
from part_hh.invites_io import handle_invite_callback, show_invites
from part_hh.nanny import nanny_loop, run_nanny
from part_hh.runner import (
    _HH_CARD_LOCK,
    _TG_HH_ACTIVE,
    _TG_HH_TASKS,
    apply_from_tg,
    apply_single,
    run_hh_cycle,
)

_CANARY_TASKS: set[asyncio.Task] = set()


def parse_tg_hh_callback(data):
    match = re.fullmatch(r'tghh:([0-9]+):([0-9]+)', data or '')
    if not match:
        return None
    return int(match.group(1)), match.group(2)


async def setup(ctx: AppContext) -> None:
    dp = ctx.notifier.dp
    owner = ctx.notifier.owner_id

    async def on_invite_cb(cb: CallbackQuery) -> None:
        await handle_invite_callback(ctx, cb)

    async def on_invites(msg: Message) -> None:
        await show_invites(ctx, msg)

    async def on_hh_on(msg: Message) -> None:
        ctx.db.set_meta("hh_blocked", "")
        block.clear_markup_pause(ctx)
        await msg.answer("HH-операции возобновлены")

    async def on_canary(msg: Message) -> None:
        if any(not task.done() for task in _CANARY_TASKS):
            await msg.answer('Канарейка уже идёт')
            return
        from part_hh.canary_io import run_canary
        task = asyncio.create_task(run_canary(ctx, manual=True))
        _CANARY_TASKS.add(task)
        task.add_done_callback(_CANARY_TASKS.discard)
        await msg.answer('🐤 Канарейка HH: проверяю разметку (3–4 страницы, ~2 мин)…')

    async def on_markup_resume(cb: CallbackQuery) -> None:
        block.clear_markup_pause(ctx)
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            ctx.log.warning('HH: не удалось убрать кнопку возобновления', exc_info=True)
        await cb.answer('Отклики возобновлены')

    async def on_hh_test(msg: Message) -> None:
        await msg.answer("HH: безопасный dry-run. Покажу подходящую вакансию и письмо, "
                         "но не нажму «Откликнуться»: HH иногда отправляет отклик сразу.")
        asyncio.create_task(run_hh_cycle(ctx, dry_run=True, max_apply=1, preview=True))

    async def on_hh(msg: Message) -> None:
        await msg.answer("HH: реальный прогон — отклики по твоему подтверждению.")
        asyncio.create_task(run_hh_cycle(ctx, dry_run=False))

    async def on_nanny(msg: Message) -> None:
        await msg.answer("🧷 HH-няня: читаю твою страницу откликов HH…")
        asyncio.create_task(run_nanny(ctx, announce=True))

    async def on_screen(msg: Message) -> None:
        c = ctx.app.cfg.hh
        c.screen_enabled = not c.screen_enabled
        set_override(["hh", "screen_enabled"], c.screen_enabled)
        if c.screen_enabled:
            await msg.answer(
                f"🔎 Фоновый скрининг ВКЛЮЧЁН: батч {c.screen_batch} вакансий, "
                f"пауза {c.screen_pause_min} мин. Мэтчи буду слать карточкой с кнопкой "
                f"«Откликнуться». /screen — выключить.")
        else:
            await msg.answer("🔎 Фоновый скрининг ВЫКЛЮЧЕН. /screen — включить снова.")

    async def on_apply_cb(cb: CallbackQuery) -> None:
        if block.markup_paused(ctx):
            await cb.answer(block.MARKUP_PAUSE_NOTICE, show_alert=True)
            return
        if paused(ctx):
            await cb.answer("HH на паузе из-за блока. Реши капчу и введи /hh_on.", show_alert=True)
            return
        vac_id = cb.data.split(":", 1)[1]
        async with _HH_CARD_LOCK:
            if block.markup_paused(ctx):
                await cb.answer(block.MARKUP_PAUSE_NOTICE, show_alert=True)
                return
            if not ctx.db.hh_begin_apply(vac_id, ctx.run_id):
                await cb.answer("Статус уже изменился; отклик не запускаю.", show_alert=True)
                return
        await cb.answer("Открываю отклик…")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)   # кнопки убираем
        except Exception:
            pass
        asyncio.create_task(apply_single(ctx, vac_id, dry_run=False))

    async def on_tg_hh_cb(cb: CallbackQuery) -> None:
        if block.markup_paused(ctx):
            await cb.answer(block.MARKUP_PAUSE_NOTICE, show_alert=True)
            return
        parsed = parse_tg_hh_callback(cb.data)
        if parsed is None:
            await cb.answer('Некорректная кнопка', show_alert=True)
            return
        tg_id, hh_id = parsed
        vacancy = ctx.db.get_tg_vacancy(tg_id)
        if vacancy is None:
            await cb.answer('Вакансия не найдена', show_alert=True)
            return
        # нужно local/smoke (вне git), не удалять
        if dict(vacancy).get('is_test', 0):
            await cb.answer('🧪 Смоук: маршрут «Откликнуться через HH» работает, отклик НЕ выполняется', show_alert=True)
            return
        if paused(ctx):
            await cb.answer('HH на паузе из-за блока. Реши капчу и введи /hh_on.', show_alert=True)
            return
        if hh_id in _TG_HH_ACTIVE:
            await cb.answer('Уже обрабатывается')
            return
        _TG_HH_ACTIVE.add(hh_id)

        async def run():
            try:
                await apply_from_tg(ctx, tg_id, hh_id)
            finally:
                _TG_HH_ACTIVE.discard(hh_id)

        try:
            await cb.answer('Открываю отклик через HH…')
            task = asyncio.create_task(run())
            _TG_HH_TASKS.add(task)
            task.add_done_callback(_TG_HH_TASKS.discard)
        except BaseException:
            _TG_HH_ACTIVE.discard(hh_id)
            raise

    async def on_skip_cb(cb: CallbackQuery) -> None:
        vac_id = cb.data.split(":", 1)[1]
        async with _HH_CARD_LOCK:
            if not ctx.db.hh_decline_if_pre_send(vac_id):
                await cb.answer("Статус уже изменился; отклик не менял.", show_alert=True)
                return
        ctx.db.log("hh", "declined", target=vac_id, result="ok")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await cb.answer("👎 Отмечено: не интересно")

    async def on_defer_cb(cb: CallbackQuery) -> None:
        vac_id = cb.data.split(":", 1)[1]
        async with _HH_CARD_LOCK:
            if not ctx.db.hh_defer_if_matched(vac_id):
                row = ctx.db.hh_get(vac_id)
                if row and row["status"] == "deferred":
                    await cb.answer("Уже в отложенных")
                else:
                    await cb.answer("Статус уже изменился; не откладываю.", show_alert=True)
                return
        ctx.db.log("hh", "deferred", target=vac_id, result="ok")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            ctx.log.warning('[part_hh] не удалось убрать кнопки карточки', exc_info=True)
        await cb.answer("📌 Отложено — смотри /deferred")

    async def on_manual_cb(cb: CallbackQuery) -> None:
        vac_id = cb.data.split(":", 1)[1]
        async with _HH_CARD_LOCK:
            if not ctx.db.hh_mark_manual_if_needs_manual(vac_id):
                await cb.answer("Статус уже изменился.", show_alert=True)
                return
        ctx.db.log("hh", "manual_applied", target=vac_id, result="ok")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            ctx.log.warning('[part_hh] не удалось убрать кнопки карточки', exc_info=True)
        await cb.answer("✅ Отметил как отклик вручную")

    async def on_manual_decline_cb(cb: CallbackQuery) -> None:
        vac_id = cb.data.split(":", 1)[1]
        async with _HH_CARD_LOCK:
            if not ctx.db.hh_decline_if_needs_manual(vac_id):
                await cb.answer("Статус уже изменился.", show_alert=True)
                return
        ctx.db.log("hh", "declined", target=vac_id, result="ok")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            ctx.log.warning('[part_hh] не удалось убрать кнопки карточки', exc_info=True)
        await cb.answer("❌ Убрал")

    dp.message.register(on_hh_test, Command("hh_test"))
    dp.message.register(on_invites, Command("invites"), F.from_user.id == owner)
    dp.callback_query.register(on_invite_cb, F.data.startswith("hhinv:"), F.from_user.id == owner)
    dp.message.register(on_canary, Command("hh_canary"))
    dp.message.register(on_hh_on, Command("hh_on"))
    dp.message.register(on_hh, Command("hh"))
    dp.message.register(on_screen, Command("screen"))
    dp.message.register(on_nanny, Command("nanny"))
    dp.callback_query.register(on_apply_cb, F.data.startswith("hhapply:"),
                               F.from_user.id == owner)
    dp.callback_query.register(on_markup_resume, F.data == 'hhmarkup:resume', F.from_user.id == owner)
    dp.callback_query.register(on_tg_hh_cb, F.data.startswith("tghh:"),
                               F.from_user.id == owner)
    dp.callback_query.register(on_skip_cb, F.data.startswith("hhskip:"),
                               F.from_user.id == owner)
    dp.callback_query.register(on_defer_cb, F.data.startswith("hhdefer:"),
                               F.from_user.id == owner)
    dp.callback_query.register(on_manual_cb, F.data.startswith("hhmanual:"),
                               F.from_user.id == owner)
    dp.callback_query.register(on_manual_decline_cb, F.data.startswith("hhmdecline:"),
                               F.from_user.id == owner)

    # Фоновые циклы: скрининг + HH-няня (оба крутятся всегда, работают по тумблеру).
    from core.background import start_background_loop
    start_background_loop(ctx, "hh_screen", lambda: _screen_loop(ctx))
    start_background_loop(ctx, "hh_nanny", lambda: nanny_loop(ctx))
    from part_hh.canary_io import canary_loop
    start_background_loop(ctx, "hh_canary", lambda: canary_loop(ctx))

    ctx.log.info("[part_hh] команды /hh_test /hh /screen /nanny + скрининг + няня зарегистрированы")


def _within_hours(ctx: AppContext) -> bool:
    """Сейчас рабочие часы скрининга (по локальной таймзоне)? Анти-бан: не ночью."""
    h = ctx.app.cfg.hh.screen_hours
    if not h or len(h) != 2:
        return True
    return h[0] <= local_hour(ctx.app.cfg) < h[1]


async def _screen_loop(ctx: AppContext) -> None:
    await background_sleep(ctx, "hh_screen", 90, "стартовая пауза")
    while True:
        cfg = ctx.app.cfg.hh
        reason = ("выключен" if not cfg.screen_enabled else "мониторинг на паузе"
                  if not ctx.monitoring_active else "HH занят" if ctx.hh_running
                  else "вне рабочих часов" if not _within_hours(ctx) else "интервал между батчами")
        try:
            mark_progress(ctx, "hh_screen", "проверка условий")
            if (not paused(ctx) and cfg.screen_enabled and ctx.monitoring_active
                    and not ctx.hh_running and _within_hours(ctx)):
                # джиттер размера батча (не всегда ровно screen_batch) — анти-паттерн
                batch = max(1, cfg.screen_batch - random.randint(0, 4))
                mark_progress(ctx, "hh_screen", "поиск и скрининг вакансий")
                await run_hh_cycle(ctx, dry_run=True, screen_only=True, max_scan=batch)
        except Exception as exc:
            mark_progress(ctx, "hh_screen", "ошибка цикла", error=type(exc).__name__)
            reason = "пауза после ошибки"
            ctx.log.exception("[part_hh] ошибка фонового скрининга")
        cfg = ctx.app.cfg.hh   # перечитать (мог измениться тумблер/часы/пауза)
        if not cfg.screen_enabled:
            pause = 10.0
        elif not _within_hours(ctx):
            pause = 15.0   # вне рабочих часов — дремлем, чаще проверяем старт окна
        else:
            # рандомизированная пауза вокруг базовой (ровный интервал = робо-паттерн)
            pause = random.uniform(cfg.screen_pause_min, cfg.screen_pause_min * 1.6)
        await background_sleep(ctx, "hh_screen", max(1.0, pause) * 60, reason)
