"""Диагностические команды бота для живой проверки каркаса.

/ping  — проверка двусторонней связи (бот отвечает).
/test  — проверка human-in-the-loop: бот шлёт тестовый черновик с кнопками
         Отправить / Пропустить / Редактировать и сообщает твой выбор.
/help  — список команд.

ВАЖНО: confirm() запускаем отдельной задачей (asyncio.create_task), а не
await прямо в обработчике — иначе поллинг-петля бота заблокируется и не
обработает нажатие кнопки. Части вызывают confirm() из задач планировщика,
поэтому у них этой проблемы нет.
"""
from __future__ import annotations

import asyncio

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import append_extra_channel
from core.context import AppContext
from core.flood import in_flood_backoff
from core.timeutils import local_day_start_utc
from part_tg_monitor.discovery import (
    DISCOVERY_LOCK,
    add_auto_tier,
    auto_tier_candidates,
    harvest_similar_from,
    review_candidates,
    screen_candidates,
)

_SAMPLE = (
    "Привет! Это тестовый черновик, чтобы проверить кнопки.\n"
    "Нажми «Отправить», «Пропустить» или «Редактировать» — я сообщу, что ты выбрал."
)

_bg_tasks: set = set()

_HELP = (
    "Команды:\n"
    "/status — состояние бота\n"
    "/health — фоновые задачи, Discovery, FloodWait и наблюдавшиеся ограничения\n"
    "/settings — меню настроек (порог, роли, страны, лимит, LLM)\n"
    "/panel — панель управления кнопками\n"
    "/addrole <слово> — добавить роль HH в пул (поиск по справочнику)\n"
    "/addarea <слово> — добавить страну/регион HH в пул\n"
    "/screen — вкл/выкл фоновый скрининг HH (мэтчи карточкой с кнопкой)\n"
    "/hh_on — возобновить HH после паузы по капче/блоку\n"
    "/nanny — прочитать статусы откликов HH (приглашения/отказы) сейчас\n"
    "/deferred — просмотр отложенных вакансий HH\n"
    "/metrics — метрики: воронка TG+HH, исходы, response-rate по дням\n"
    "/responded <id> [reply|interview|offer|reject] — отметить исход отклика\n"
    "/iter <label> — веха итерации на таймлайне метрик\n"
    "/stop — остановить парсинг и HH-прогон, выгрузить модель из GPU\n"
    "/resume — возобновить мониторинг\n"
    "/new_channels — просветить кандидатов: годные добавляю сам, пограничные → /review\n"
    "/review — очередь ревью: пограничные по ценности каналы, добавить кнопкой\n"
    "/similar — собрать «похожие каналы» Telegram в кандидаты (целевое расширение)\n"
    "/outreach_on — снова включить TG-аутрич после авто-паузы по спам-флагу (PeerFlood)\n"
    "/no_contact — вакансии без контакта (добить вручную)\n"
    "/ping — проверка связи\n"
    "/test — проверка подтверждения (кнопки)\n"
    "/help — этот список"
)


async def setup(ctx: AppContext) -> None:
    dp = ctx.notifier.dp

    async def on_ping(msg: Message) -> None:
        await msg.answer("pong ✅ на связи")

    async def on_help(msg: Message) -> None:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⚙️ Настройки", callback_data="set:open")],
            [InlineKeyboardButton(text="📊 Статус", callback_data="set:do_status"),
             InlineKeyboardButton(text="🧪 HH-тест", callback_data="set:do_hhtest")],
        ])
        await msg.answer(_HELP, reply_markup=kb)

    async def on_test(msg: Message) -> None:
        await msg.answer("Отправляю тестовый черновик…")
        asyncio.create_task(_run_test(ctx))

    async def do_stop() -> None:
        """Логика /stop — переиспользуется командой и кнопкой панели."""
        if not ctx.monitoring_active and not ctx.hh_running and not ctx.hh_deferred_active:
            await ctx.notifier.send("⏸ Уже остановлено. /resume — возобновить.")
            return
        if ctx.tg_pause:
            ctx.tg_pause()
        ctx.monitoring_active = False
        hh_note = ""
        if ctx.hh_running or ctx.hh_deferred_active:
            ctx.hh_stop_requested = True   # HH-прогон прервётся на ближайшем шаге
            hh_note = " HH-прогон остановлю на ближайшем шаге."
        if ctx.textgen is not None:
            await asyncio.to_thread(ctx.textgen.unload)   # освобождаем VRAM
        ctx.db.log("control", "stop", result="ok")
        await ctx.notifier.send("⏸ Остановлено: парсинг каналов выключен, модель выгружена "
                                "из GPU." + hh_note + "\n/resume — возобновить.")
    ctx.do_stop = do_stop

    async def do_resume() -> None:
        """Логика /resume — переиспользуется командой и кнопкой панели."""
        if ctx.monitoring_active:
            await ctx.notifier.send("▶️ Мониторинг уже работает.")
            return
        if ctx.tg_resume:
            ctx.tg_resume()
        ctx.monitoring_active = True
        ctx.db.log("control", "resume", result="ok")
        await ctx.notifier.send("▶️ Возобновлено: слушаю каналы, переподключаюсь и "
                                "догоняю пропущенное за время паузы…")
        if ctx.tg_backfill:
            asyncio.create_task(ctx.tg_backfill())
    ctx.do_resume = do_resume

    async def on_stop(msg: Message) -> None:
        await do_stop()

    async def on_resume(msg: Message) -> None:
        await do_resume()

    async def on_status(msg: Message) -> None:
        await msg.answer(_status_text(ctx))

    async def on_health(msg: Message) -> None:
        from core.health import health_report
        await ctx.notifier.send(await health_report(ctx))

    async def on_new_channels(msg: Message) -> None:
        await msg.answer("🔎 Просвечиваю новых кандидатов-каналов… это займёт время, "
                         "покажу результат.")
        asyncio.create_task(_run_new_channels(ctx))

    async def on_similar(msg: Message) -> None:
        await msg.answer("🔗 Собираю «похожие каналы» Telegram из текущих — это пара минут…")
        asyncio.create_task(_run_similar(ctx))

    async def on_review(msg: Message) -> None:
        asyncio.create_task(_run_review(ctx))

    owner = ctx.notifier.owner_id

    async def on_review_cb(cb: CallbackQuery) -> None:
        _, action, username = cb.data.split(":", 2)
        if action == "add" and DISCOVERY_LOCK.locked():
            # Discovery занят (скрининг/сбор) — кнопку НЕ убираем, можно нажать позже.
            await cb.answer("⏳ Discovery занят, повтори чуть позже", show_alert=True)
            return
        try:
            await cb.message.edit_reply_markup(reply_markup=None)   # кнопки убираем
        except Exception:
            pass
        if action == "add":
            await cb.answer("Добавляю…")
            async with DISCOVERY_LOCK:   # join + триггерный similar — под локом (анти-флуд)
                added = await _add_approved(ctx, username)
                if added:
                    await ctx.notifier.send(f"✅ @{username} добавлен в прослушку.")
                    await harvest_similar_from(ctx, username)   # растущая сеть
            if not added:
                await ctx.notifier.send(f"⚠️ @{username} не удалось добавить.")
        else:
            ctx.db.update_candidate(username, status="rejected")
            await cb.answer("⏭ Пропущено")

    async def on_deferred(msg: Message) -> None:
        from part_hh.runner import show_deferred
        task = asyncio.create_task(show_deferred(ctx))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    dp.message.register(on_deferred, Command("deferred", "отложенные"))
    dp.message.register(on_status, Command("status"))
    dp.message.register(on_health, Command("health"))
    dp.message.register(on_stop, Command("stop"))
    dp.message.register(on_resume, Command("resume"))
    dp.message.register(on_new_channels, Command("new_channels"))
    dp.message.register(on_similar, Command("similar"))
    dp.message.register(on_review, Command("review"))
    dp.callback_query.register(on_review_cb, F.data.startswith("dcrev:"),
                               F.from_user.id == owner)
    dp.message.register(on_ping, Command("ping"))
    dp.message.register(on_help, Command("help"))
    dp.message.register(on_test, Command("test"))
    ctx.log.info("[diagnostics] команды /status /health /stop /resume /new_channels /similar "
                 "/review /ping /test /help /deferred /отложенные зарегистрированы")


def _status_text(ctx: AppContext) -> str:
    state = "▶️ работает" if ctx.monitoring_active else "⏸ остановлен"
    m = ctx.app.cfg.models
    channels = len(ctx.app.cfg.tg_monitor.channels)
    total, digested = ctx.db.tg_status_counts()
    llm = f"{m.provider} ({m.relevance})" if ctx.textgen is not None else "выключена"
    cand = ctx.db.count_candidates("candidate")
    added = ctx.db.count_candidates("added")
    review = ctx.db.count_candidates_by_tier("review")
    bg = ctx.background_status
    bg_line = ("Фоновые задачи: " + ", ".join(
        f"{name}={item.get('state', item.get('phase', 'нет данных'))}"
        for name, item in sorted(bg.items()))
        if bg else "Фоновые задачи: состояние не зарегистрировано")
    return (
        f"Мониторинг: {state}\n"
        f"Каналов: {channels}\n"
        f"LLM-фильтр: {llm}\n"
        f"Вакансий обработано: {total}, переслано в дайджест: {digested}\n"
        f"Каналы-кандидаты: {cand} в очереди на скрининг, добавлено ботом: {added}, "
        f"на ревью: {review}\n"
        f"{bg_line}\n"
        f"(/new_channels — просветить; /review — пограничные на добавление)"
    )


async def _run_new_channels(ctx: AppContext) -> None:
    """Просветить кандидатов: годные авто-добавить, пограничные → /review.
    Под DISCOVERY_LOCK — не пересекаться с фон-циклом/similar (анти-флуд резолва)."""
    if DISCOVERY_LOCK.locked():
        await ctx.notifier.send("⏳ Discovery сейчас занят (идёт скрининг/сбор каналов) — "
                                "повтори чуть позже.")
        return
    async with DISCOVERY_LOCK:
        await _new_channels_body(ctx)


async def _new_channels_body(ctx: AppContext) -> None:
    dcfg = ctx.app.cfg.discovery
    queued = ctx.db.count_candidates("candidate")
    if in_flood_backoff(ctx):
        # Резолв на паузе (FloodWait) — не скринить, иначе продлим флуд. Уже просвеченных
        # кандидатов всё равно покажем ниже; новых просветим позже.
        await ctx.notifier.send("⏳ Резолв каналов на паузе (FloodWait Telegram) — скрининг "
                                "новых кандидатов отложен, чтобы не продлевать флуд. "
                                "Показываю уже просвеченных.")
    elif queued:
        # ⚠️ Ограничиваем пачкой: раньше скринили ВЕСЬ пул (до max_candidates) за раз —
        # сотня резолвов юзернеймов подряд вызывала FloodWait ~22ч (инциденты 23–24.10).
        day_start = local_day_start_utc(ctx.app.cfg)
        used_today = ctx.db.discovery_screen_resolves_since(day_start)
        remaining_today = max(0, dcfg.screen_resolve_daily_cap - used_today)
        if remaining_today <= 0:
            await ctx.notifier.send(
                f"Дневной лимит Discovery исчерпан ({used_today}/{dcfg.screen_resolve_daily_cap} "
                "резолвов кандидатов). Продолжу скрининг завтра.")
        else:
            cap = min(dcfg.manual_screen_cap, remaining_today)
            await ctx.notifier.send(
                f"В очереди {queued} кандидат(ов), сегодня осталось {remaining_today}/"
                f"{dcfg.screen_resolve_daily_cap} резолвов; просвечиваю до {min(cap, queued)}…")
            screened = await screen_candidates(ctx, limit=min(cap, queued))
            if queued > len(screened):
                await ctx.notifier.send(
                    f"Просветил пачку ({len(screened)}); в очереди осталось "
                    f"~{max(0, queued - len(screened))}. Новые резолвы продолжатся "
                    "позже с учётом дневного бюджета.")
            used_after = ctx.db.discovery_screen_resolves_since(day_start)
            if used_after >= dcfg.screen_resolve_daily_cap:
                await ctx.notifier.send(
                    f"Дневной лимит Discovery исчерпан ({used_after}/"
                    f"{dcfg.screen_resolve_daily_cap}); продолжу скрининг завтра.")

    # Discovery v2: без confirm-each. Точно годные (тир 'auto') добавляем сами
    # (по одному + пауза + FloodWait-бэкофф); «на грани» (тир 'review') — в очередь /review.
    auto_q = auto_tier_candidates(ctx)
    review_q = review_candidates(ctx)
    if not auto_q and not review_q:
        await ctx.notifier.send("Новых годных каналов не нашёл (или все уже обработаны).")
        return
    added = await add_auto_tier(ctx, dcfg.manual_add_cap)
    left_auto = max(0, len(auto_q) - added)
    parts = [f"Готово. Авто-добавил каналов: {added}."]
    if left_auto:
        parts.append(f"Ещё {left_auto} годных в очереди — добавлю фоном по одному "
                     f"(или запусти /new_channels снова).")
    if review_q:
        parts.append(f"На грани по ценности — {len(review_q)}: /review (посмотреть и добавить).")
    await ctx.notifier.send(" ".join(parts))


def _review_kb(username: str):
    """Кнопки карточки ревью: добавить канал или отклонить."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="➕ Добавить", callback_data=f"dcrev:add:{username}"),
        InlineKeyboardButton(text="⏭ Пропустить", callback_data=f"dcrev:skip:{username}"),
    ]])


async def _run_review(ctx: AppContext) -> None:
    """Pull-дайджест каналов на ревью (тир 'review', пограничные по ценности): один вызов,
    карточки с кнопками — НЕ блокирующий confirm-each, добавляешь выборочно."""
    rows = review_candidates(ctx)
    if not rows:
        await ctx.notifier.send("🗂 На ревью пусто — пограничных каналов нет.")
        return
    shown = rows[:20]   # топ-20 по ценности, чтобы не заваливать
    await ctx.notifier.send(
        f"🗂 На ревью {len(rows)} канал(ов) (пограничные по ценности), показываю "
        f"{len(shown)} лучших — добавляй кнопкой:")
    for r in shown:
        subs = r["subscribers"] or "?"
        score = int(r["value_score"] or 0)
        card = (f"@{r['username']}\n{r['title'] or ''}\n"
                f"Ценность: {score}/100 · подписчиков: {subs}\n"
                f"Релевантность: {r['relevance_rate']:.0%} "
                f"({r['relevant_posts']}/{r['screened_posts']} постов)")
        await ctx.notifier.bot.send_message(ctx.notifier.owner_id, card,
                                            reply_markup=_review_kb(r["username"]))


async def _run_similar(ctx: AppContext) -> None:
    """Собрать «похожие каналы» Telegram в кандидаты, затем подсказать /new_channels.
    Под DISCOVERY_LOCK — не пересекаться с фон-циклом/скринингом (анти-флуд резолва)."""
    from part_tg_monitor.discovery import harvest_similar
    if DISCOVERY_LOCK.locked():
        await ctx.notifier.send("⏳ Discovery сейчас занят (идёт скрининг/сбор каналов) — "
                                "повтори чуть позже.")
        return
    async with DISCOVERY_LOCK:
        try:
            res = await harvest_similar(ctx)
        except Exception as e:
            ctx.log.exception("[discovery] harvest_similar")
            await ctx.notifier.send(f"🔗 Похожие каналы: ошибка — {type(e).__name__}. "
                                    f"(нужен Telethon с getChannelRecommendations)")
            return
    if res.get("skipped") or res.get("flood") or res.get("error"):
        await ctx.notifier.send("⏳ Сбор похожих каналов на паузе; повторите позже.")
        return
    await ctx.notifier.send(
        f"🔗 Похожие каналы: проверил {res['checked']} источников, новых кандидатов "
        f"+{res['added']}. Теперь /new_channels — просвечу и покажу на добавление.")


async def _add_approved(ctx: AppContext, username: str) -> bool:
    ok = False
    if ctx.tg_add_channel is not None:
        ok = await ctx.tg_add_channel(username)
    if ok:
        append_extra_channel(username)
        ctx.db.update_candidate(username, status="added")
        ctx.db.log("discovery", "add_channel", target=username, result="ok")
    return ok


async def _run_test(ctx: AppContext) -> None:
    decision = await ctx.notifier.confirm(_SAMPLE, header="🧪 Тест подтверждения")
    if decision.action == "send":
        await ctx.notifier.send(
            "Выбор: ОТПРАВИТЬ ✅\nТекст к отправке:\n" + decision.text
        )
    else:
        await ctx.notifier.send("Выбор: ПРОПУСТИТЬ ⏭")
    ctx.db.log("diagnostics", "test_confirm", result=decision.action)
