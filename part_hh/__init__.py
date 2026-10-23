"""ЧАСТЬ 2 — HH: автоотклик + сопроводительные (режим Б, Playwright).

Команды бота:
  /hh_test — тестовый прогон (dry-run: сбор, сопроводительное, подтверждение,
             клик «Откликнуться» и скриншот, но БЕЗ финальной отправки).
  /hh      — реальный прогон (отклики по подтверждению владельца).
  /screen  — вкл/выкл фоновый скрининг (батчами ищет мэтчи и шлёт карточки).

Фоновый скрининг: пока включён — батч из cfg.screen_batch вакансий, затем пауза
cfg.screen_pause_min минут, и снова. Мэтчи приходят карточкой с кнопкой «Откликнуться».

Логин в HH — один раз: python -m part_hh.login (см. part_hh/login.py).
"""
from __future__ import annotations

import asyncio
import random
from datetime import datetime

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from core.config import set_override
from core.context import AppContext
from part_hh.nanny import nanny_loop, run_nanny
from part_hh.runner import apply_single, run_hh_cycle


async def setup(ctx: AppContext) -> None:
    dp = ctx.notifier.dp
    owner = ctx.notifier.owner_id

    async def on_hh_test(msg: Message) -> None:
        await msg.answer("HH: тестовый прогон (dry-run, без реальной отправки). "
                         "Соберу вакансии и покажу карточку…")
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
        vac_id = cb.data.split(":", 1)[1]
        await cb.answer("Открываю отклик…")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)   # кнопки убираем
        except Exception:
            pass
        asyncio.create_task(apply_single(ctx, vac_id, dry_run=False))

    async def on_skip_cb(cb: CallbackQuery) -> None:
        vac_id = cb.data.split(":", 1)[1]
        ctx.db.update_hh(vac_id, status="declined", skip_reason="не интересно (владелец)")
        ctx.db.log("hh", "declined", target=vac_id, result="ok")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await cb.answer("👎 Отмечено: не интересно")

    dp.message.register(on_hh_test, Command("hh_test"))
    dp.message.register(on_hh, Command("hh"))
    dp.message.register(on_screen, Command("screen"))
    dp.message.register(on_nanny, Command("nanny"))
    dp.callback_query.register(on_apply_cb, F.data.startswith("hhapply:"),
                               F.from_user.id == owner)
    dp.callback_query.register(on_skip_cb, F.data.startswith("hhskip:"),
                               F.from_user.id == owner)

    # Фоновые циклы: скрининг + HH-няня (оба крутятся всегда, работают по тумблеру).
    asyncio.create_task(_screen_loop(ctx))
    asyncio.create_task(nanny_loop(ctx))

    ctx.log.info("[part_hh] команды /hh_test /hh /screen /nanny + скрининг + няня зарегистрированы")


def _within_hours(ctx: AppContext) -> bool:
    """Сейчас рабочие часы скрининга (по локальной таймзоне)? Анти-бан: не ночью."""
    h = ctx.app.cfg.hh.screen_hours
    if not h or len(h) != 2:
        return True
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(ctx.app.cfg.general.timezone)
    except Exception:
        tz = None
    hour = datetime.now(tz).hour
    return h[0] <= hour < h[1]


async def _screen_loop(ctx: AppContext) -> None:
    await asyncio.sleep(90)   # дать боту подняться и догнать бэкфилл
    if ctx.app.cfg.hh.screen_enabled:
        try:
            await ctx.notifier.send(
                "🔎 Фоновый скрининг HH активен — работает параллельно с мониторингом "
                "каналов. Подходящие вакансии буду слать карточкой с кнопкой «Откликнуться».")
        except Exception:
            pass
    while True:
        cfg = ctx.app.cfg.hh
        try:
            if (cfg.screen_enabled and ctx.monitoring_active
                    and not ctx.hh_running and _within_hours(ctx)):
                # джиттер размера батча (не всегда ровно screen_batch) — анти-паттерн
                batch = max(1, cfg.screen_batch - random.randint(0, 4))
                await run_hh_cycle(ctx, dry_run=True, screen_only=True, max_scan=batch)
        except Exception:
            ctx.log.exception("[part_hh] ошибка фонового скрининга")
        cfg = ctx.app.cfg.hh   # перечитать (мог измениться тумблер/часы/пауза)
        if not cfg.screen_enabled:
            pause = 10.0
        elif not _within_hours(ctx):
            pause = 15.0   # вне рабочих часов — дремлем, чаще проверяем старт окна
        else:
            # рандомизированная пауза вокруг базовой (ровный интервал = робо-паттерн)
            pause = random.uniform(cfg.screen_pause_min, cfg.screen_pause_min * 1.6)
        await asyncio.sleep(max(1.0, pause) * 60)
