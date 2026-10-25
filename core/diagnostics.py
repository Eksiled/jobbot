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

from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import append_extra_channel
from core.context import AppContext
from core.flood import in_flood_backoff
from part_tg_monitor.discovery import _is_good, screen_candidates

_SAMPLE = (
    "Привет! Это тестовый черновик, чтобы проверить кнопки.\n"
    "Нажми «Отправить», «Пропустить» или «Редактировать» — я сообщу, что ты выбрал."
)

_HELP = (
    "Команды:\n"
    "/status — состояние бота\n"
    "/settings — меню настроек (порог, роли, страны, лимит, LLM)\n"
    "/panel — панель управления кнопками\n"
    "/addrole <слово> — добавить роль HH в пул (поиск по справочнику)\n"
    "/addarea <слово> — добавить страну/регион HH в пул\n"
    "/screen — вкл/выкл фоновый скрининг HH (мэтчи карточкой с кнопкой)\n"
    "/nanny — прочитать статусы откликов HH (приглашения/отказы) сейчас\n"
    "/metrics — метрики: воронка TG+HH, исходы, response-rate по дням\n"
    "/responded <id> [reply|interview|offer|reject] — отметить исход отклика\n"
    "/iter <label> — веха итерации на таймлайне метрик\n"
    "/stop — остановить парсинг и HH-прогон, выгрузить модель из GPU\n"
    "/resume — возобновить мониторинг\n"
    "/new_channels — просветить новых кандидатов-каналов и показать на добавление\n"
    "/similar — собрать «похожие каналы» Telegram в кандидаты (целевое расширение)\n"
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
        if not ctx.monitoring_active and not ctx.hh_running:
            await ctx.notifier.send("⏸ Уже остановлено. /resume — возобновить.")
            return
        if ctx.tg_pause:
            ctx.tg_pause()
        ctx.monitoring_active = False
        hh_note = ""
        if ctx.hh_running:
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

    async def on_new_channels(msg: Message) -> None:
        await msg.answer("🔎 Просвечиваю новых кандидатов-каналов… это займёт время, "
                         "покажу результат.")
        asyncio.create_task(_run_new_channels(ctx))

    async def on_similar(msg: Message) -> None:
        await msg.answer("🔗 Собираю «похожие каналы» Telegram из текущих — это пара минут…")
        asyncio.create_task(_run_similar(ctx))

    dp.message.register(on_status, Command("status"))
    dp.message.register(on_stop, Command("stop"))
    dp.message.register(on_resume, Command("resume"))
    dp.message.register(on_new_channels, Command("new_channels"))
    dp.message.register(on_similar, Command("similar"))
    dp.message.register(on_ping, Command("ping"))
    dp.message.register(on_help, Command("help"))
    dp.message.register(on_test, Command("test"))
    ctx.log.info("[diagnostics] команды /status /stop /resume /new_channels /ping "
                 "/test /help зарегистрированы")


def _status_text(ctx: AppContext) -> str:
    state = "▶️ работает" if ctx.monitoring_active else "⏸ остановлен"
    m = ctx.app.cfg.models
    channels = len(ctx.app.cfg.tg_monitor.channels)
    digested = ctx.db.conn.execute(
        "SELECT COUNT(*) AS c FROM tg_vacancies WHERE status='digested'"
    ).fetchone()["c"]
    total = ctx.db.conn.execute(
        "SELECT COUNT(*) AS c FROM tg_vacancies"
    ).fetchone()["c"]
    llm = f"{m.provider} ({m.relevance})" if ctx.textgen is not None else "выключена"
    cand = ctx.db.count_candidates("candidate")
    added = ctx.db.count_candidates("added")
    return (
        f"Мониторинг: {state}\n"
        f"Каналов: {channels}\n"
        f"LLM-фильтр: {llm}\n"
        f"Вакансий обработано: {total}, переслано в дайджест: {digested}\n"
        f"Каналы-кандидаты: {cand} в очереди на скрининг, добавлено ботом: {added}\n"
        f"(/new_channels — просветить и добавить)"
    )


async def _run_new_channels(ctx: AppContext) -> None:
    """Просветить кандидатов и показать релевантных на добавление."""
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
        cap = dcfg.manual_screen_cap
        await ctx.notifier.send(
            f"В очереди {queued} кандидат(ов), просвечиваю до {min(cap, queued)} за раз "
            f"(резолв юзернеймов жёстко флуд-лимитится — щадяще)…")
        screened = await screen_candidates(ctx, limit=cap)
        if queued > cap:
            await ctx.notifier.send(
                f"Просветил пачку ({len(screened)}); в очереди осталось "
                f"~{max(0, queued - len(screened))}. Запусти /new_channels снова позже "
                f"(или фоновый авто-поиск сам добьёт).")

    # Канал годен, если доля релевантных ≥ порога ИЛИ есть абсолютный сигнал
    # (≥N релевантных постов в выборке) — нишевые каналы с редкими, но HR-постами
    # тоже полезны: добавили → каждый их пост всё равно проходит пост-фильтр.
    top = [r for r in ctx.db.get_candidates(status="screened") if _is_good(r, dcfg)]
    if not top:
        await ctx.notifier.send("Новых релевантных каналов не нашёл "
                                "(или все уже обработаны).")
        return

    await ctx.notifier.send(f"Нашёл {len(top)} релевантн(ых) канал(ов). "
                            f"Показываю по одному на подтверждение:")
    added = 0
    for r in top:
        subs = r["subscribers"] or "?"
        card = (f"@{r['username']}\n{r['title'] or ''}\n"
                f"Подписчиков: {subs}\n"
                f"Релевантность: {r['relevance_rate']:.0%} "
                f"({r['relevant_posts']}/{r['screened_posts']} постов)")
        decision = await ctx.notifier.confirm(
            card, header="➕ Добавить канал-источник?", allow_edit=False,
            send_label="➕ Добавить", skip_label="⏭ Пропустить",
        )
        if decision.action == "send":
            if await _add_approved(ctx, r["username"]):
                added += 1
                await ctx.notifier.send(f"✅ @{r['username']} добавлен в прослушку.")
            else:
                await ctx.notifier.send(f"⚠️ @{r['username']} не удалось добавить.")
        else:
            ctx.db.update_candidate(r["username"], status="rejected")
    await ctx.notifier.send(f"Готово. Добавлено каналов: {added}.")


async def _run_similar(ctx: AppContext) -> None:
    """Собрать «похожие каналы» Telegram в кандидаты, затем подсказать /new_channels."""
    from part_tg_monitor.discovery import harvest_similar
    try:
        res = await harvest_similar(ctx)
    except Exception as e:
        ctx.log.exception("[discovery] harvest_similar")
        await ctx.notifier.send(f"🔗 Похожие каналы: ошибка — {type(e).__name__}. "
                                f"(нужен Telethon с getChannelRecommendations)")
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
