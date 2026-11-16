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
import json
import logging
import re
import time
from datetime import datetime

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import append_extra_channel
from core.context import AppContext
from core.flood import in_flood_backoff
from core.timeutils import local_day_start_utc, tz_of
from part_tg_monitor.discovery import (
    DISCOVERY_LOCK,
    add_auto_tier,
    auto_tier_candidates,
    harvest_similar_from,
    review_candidates,
    screen_candidates,
)

log = logging.getLogger('jobbot')

OK_STATES = {'running', 'завершено', 'проход закончен', 'няня: страница откликов доступна'}

_SAMPLE = (
    "Привет! Это тестовый черновик, чтобы проверить кнопки.\n"
    "Нажми «Отправить», «Пропустить» или «Редактировать» — я сообщу, что ты выбрал."
)

_bg_tasks: set = set()


def _remember_preview(previews, message_id, value):
    previews[message_id] = value
    while len(previews) > 20:
        previews.pop(next(iter(previews)))


_CLEANUP_LEGACY_WARNING = (
    'ВНИМАНИЕ: в этом блоке могут быть каналы, на которые ты подписался сам до бота — '
    'проверь список перед подтверждением.'
)

_HELP = (
    "Команды:\n"
    "/status — состояние бота\n"
    "/health — фоновые задачи, Discovery, FloodWait и наблюдавшиеся ограничения\n"
    "/settings — общие настройки профиля (профили, роли, формат, LLM)\n"
    "/panel — панель управления кнопками\n"
    "/addrole <слово> — добавить роль HH в пул (поиск по справочнику)\n"
    "/screen — вкл/выкл фоновый скрининг HH (мэтчи карточкой с кнопкой)\n"
    "/hh_on — возобновить HH после паузы по капче/блоку\n"
    "/nanny — прочитать статусы откликов HH (приглашения/отказы) сейчас\n"
    "/linkedin — запустить поиск вакансий LinkedIn сейчас\n"
    "/invites — HH-приглашения, ждущие подтверждения (реальный собес / анкета / автоотбивка)\n"
    "/deferred — отложенные вакансии (HH + TG)\n"
    "/summary — сводка за вчера (вручную)\n"
    "/metrics — метрики: собесы, воронка TG+HH, исходы, response-rate по дням\n"
    "/responded <id> [reply|interview|offer|reject|viewed] — отметить исход отклика (viewed = просмотрено; id: HH, TG, habr:<id>, li:<id>)\n"
    "/iter <label> — веха итерации на таймлайне метрик\n"
    "/stop — остановить парсинг и HH-прогон, выгрузить модель из GPU\n"
    "/resume — возобновить мониторинг\n"
    "/channels — очередь каналов из каталога\n"
    "/channels_status — состояние очереди каналов\n"
    "/cleanup — убрать добавленные каналы\n"
    "/unlisten @канал — убрать один канал из прослушки\n"
    "/new_channels — просветить кандидатов: годные добавляю сам, пограничные → /review\n"
    "/review — очередь ревью: пограничные по ценности каналы, добавить кнопкой\n"
    "/similar — собрать «похожие каналы» Telegram в кандидаты (целевое расширение)\n"
    "/autopilot_off — остановить TG-автопилот\n"
    "/autopilot_on — вернуть режим TG-автопилота из config\n"
    "/shadow — отчёт теневого режима\n"
    "/outreach_on — снова включить TG-аутрич после авто-паузы по спам-флагу (PeerFlood)\n"
    "/no_contact — вакансии без контакта (добить вручную)\n"
    "/tg_replies — проверить TG-переписку с рекрутёрами сейчас: свои сообщения = отклик вручную, ответы = исход (собес/отказ/оффер/ответ)\n"
    "/ping — проверка связи\n"
    "/test — проверка подтверждения (кнопки)\n"
    "/help — этот список"
)


def help_text(cfg):
    if getattr(cfg, 'resumes', None):
        from core.settings_menu import ROLES_PATH_HINT
        return _HELP.replace('/addrole <слово> — добавить роль HH в пул (поиск по справочнику)',
                             f'{ROLES_PATH_HINT} — добавить роль HH в пул (поиск по справочнику)')
    return _HELP


_previews = {}
_cleanup_previews = {}


async def show_onboard(ctx: AppContext, msg: Message) -> None:
    from core.direction import direction_label
    rows, breakdown, dropped = _onboard_candidates(ctx, with_breakdown=True)
    if not rows:
        if ctx.db.catalog_labeled_count() == 0:
            await msg.answer('В каталоге нет размеченных каналов — каталог приходит с кодом и '
                             'загружается при старте бота: обнови код (git pull) и '
                             'перезапусти бота. Если не помогло — при старте был сбой '
                             'загрузки каталога, посмотри уведомление или лог.')
        else:
            await msg.answer('Подходящих каналов для очереди не найдено.')
        return
    breakdown = breakdown or {}
    general = breakdown.get('mixed', 0)
    targeted = sum(value for key, value in breakdown.items() if key != 'mixed')
    names = ', '.join('@' + row[0] for row in rows[:10])
    cfg = ctx.app.cfg.onboard
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=f'✅ Подключать эти каналы по одному (~{cfg.daily_cap}/день)',
        callback_data='onb:go')]])
    shown = {key: value for key, value in breakdown.items() if value}
    detail = ('по направлениям: ' + ' · '.join(
        f'{direction_label(key)} {value}' for key, value in shown.items()) + '\n'
        if shown else '')
    quota = cfg.starter_general
    if general > quota:
        detail += (f'Общих больше {quota}: целевых каналов не хватило, '
                   f'недостающие {general - quota} добраны общими.\n')
    elif general < quota and dropped:
        detail += (f'Общих меньше {quota}: в остальных общих каналах нет вакансий '
                   'по словам профиля.\n')
    sent = await msg.answer(f'Найдено {len(rows)} каналов: целевых {targeted}, общих {general} '
                            '(по меткам каталога: вакансии, живые; '
                            f'spam < {cfg.spam_cutoff})\n{names}\n{detail}'
                            'Подключение идёт фоном по одному каналу за тик; '
                            'статус — /channels_status',
                            reply_markup=kb)
    _remember_preview(_previews, sent.message_id, rows)


async def show_onboard_status(ctx: AppContext, msg: Message) -> None:
    import time

    from part_tg_monitor.channel_onboard import progress_text
    counts = ctx.db.onboard_counts()
    status = progress_text(counts, sum(counts.values()))
    if ctx.db.get_meta('onboard_push_paused'):
        status += '\nPush-онбординг на паузе: достигнут лимит подписок Telegram.'
    next_run = ctx.background_status.get('tg_onboard', {}).get('next_run')
    if next_run is not None:
        status += f'\nСледующий тик примерно через {max(0, int(next_run - time.monotonic()))} с.'
    await msg.answer(status)


async def show_cleanup(ctx: AppContext, msg: Message) -> None:
    queue, legacy = _cleanup_blocks(ctx)
    requested = {row['username'] for row in ctx.db.onboard_list(status='requested')} & queue
    def describe(names):
        shown = ', '.join('@' + name for name in sorted(names)[:25])
        return shown + (' …' if len(names) > 25 else '') if names else 'нет'
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f'Убрать все добавленные очередью ({len(queue)})',
                              callback_data='onb:clean:queue')],
        [InlineKeyboardButton(text=f'Убрать все добавленные раньше ({len(legacy)})',
                              callback_data='onb:clean:legacy')]])
    sent = await msg.answer(
        f'Добавлены очередью: {len(queue)}\n'
        'push — отпишусь, pull — перестану читать (подписки не было)\n'
        f'{describe(queue)}\n'
        + (f'из них ждут одобрения заявки: {len(requested)} — {describe(requested)}\n'
           if requested else '')
        + f'Добавлены раньше (discovery / вручную): {len(legacy)}\n{describe(legacy)}\n'
        + _CLEANUP_LEGACY_WARNING, reply_markup=kb)
    _remember_preview(_cleanup_previews, sent.message_id, (queue, legacy))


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
        await msg.answer(help_text(ctx.app.cfg), reply_markup=kb)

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

    previews = _previews
    cleanup_previews = _cleanup_previews
    unlisten_previews = {}

    async def on_onboard(msg: Message) -> None:
        await show_onboard(ctx, msg)

    async def on_onboard_status(msg: Message) -> None:
        await show_onboard_status(ctx, msg)

    async def on_cleanup(msg: Message) -> None:
        await show_cleanup(ctx, msg)

    async def on_unlisten(msg: Message) -> None:
        parts = (msg.text or '').split()
        raw = parts[1] if len(parts) == 2 else ''
        match = re.fullmatch(r'(?:(?:https?://)?t\.me/|@)?([A-Za-z0-9_]{4,32})', raw,
                             flags=re.IGNORECASE)
        if match is None:
            await msg.answer('Использование: /unlisten @username')
            return
        name = match.group(1).lower()
        action, legacy = _unlisten_choice(ctx, name)
        if action is None:
            await msg.answer('Канал не в прослушке')
            return
        description = {'leave': 'отпишусь и перестану слушать',
                       'leave_if': 'перестану читать; отпишусь, если подписка есть',
                       'stop': 'перестану читать, подписки не было',
                       'request': ('заявка на вступление ждёт одобрения — перестану её ждать и читать канал; '
                                   'если заявку уже одобрили — отпишусь'),
                       'stop_keep': 'перестану слушать, твою подписку НЕ трогаю'}[action]
        warning = ('\nдобавлен раньше — если подписывался сам, подписка всё равно будет снята'
                   if legacy else '')
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f'✅ Убрать @{name}', callback_data=f'onb:unl:go:{name}'),
            InlineKeyboardButton(text='Отмена', callback_data='onb:unl:no')]])
        sent = await msg.answer(f'@{name}: {description}.{warning}', reply_markup=kb)
        _remember_preview(unlisten_previews, sent.message_id, (name, action, legacy))

    async def on_onboard_cb(cb: CallbackQuery) -> None:
        if cb.data.startswith('onb:unl:'):
            choice = unlisten_previews.pop(cb.message.message_id, None)
            if choice is None:
                await cb.answer('Подтверждение устарело; вызови /unlisten @канал снова.', show_alert=True)
                return
            name, action, legacy = choice
            if cb.data == 'onb:unl:no':
                await cb.answer('Отменено')
                return
            if cb.data != f'onb:unl:go:{name}' or _unlisten_choice(ctx, name) != (action, legacy):
                await cb.answer('Состояние изменилось; вызови /unlisten @канал снова.', show_alert=True)
                return
            task = asyncio.create_task(_run_unlisten(ctx, name, action, legacy))
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)
            await cb.answer('Убираю канал из прослушки')
            return
        if cb.data == 'onb:go':
            preview = previews.pop(cb.message.message_id, None)
            if preview is None:
                await cb.answer('Предпросмотр устарел; открой заново: Панель → Telegram → Очередь каналов (или /channels).', show_alert=True)
                return
            # Revalidate exclusions, but only enqueue exactly the previously shown choices.
            allowed = _onboard_still_eligible(ctx)
            ctx.db.onboard_enqueue([row for row in preview if row[0] in allowed])
            await cb.answer('Каналы поставлены в очередь')
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                ctx.log.warning('[onboard] не удалось убрать кнопку', exc_info=True)
            return
        if cb.data not in ('onb:clean:queue', 'onb:clean:legacy'):
            await cb.answer()
            return
        if ctx.tg_cleanup_task is not None and not ctx.tg_cleanup_task.done():
            await cb.answer('Очистка уже выполняется.', show_alert=True)
            return
        block = cb.data.rsplit(':', 1)[-1]
        preview = cleanup_previews.pop(cb.message.message_id, None)
        if preview is None:
            await cb.answer('Предпросмотр устарел; открой заново: Панель → Telegram → Очередь каналов (или /cleanup).', show_alert=True)
            return
        selected = preview[0 if block == 'queue' else 1]
        task = asyncio.create_task(_run_onboard_cleanup(ctx, block, selected))
        ctx.tg_cleanup_task = task
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
        await cb.answer('Очистка запущена')

    async def on_deferred(msg: Message) -> None:
        from part_hh.runner import show_deferred
        task = asyncio.create_task(show_deferred(ctx))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    dp.message.register(on_onboard, Command('channels'), F.from_user.id == owner)
    dp.message.register(on_onboard_status, Command('channels_status'), F.from_user.id == owner)
    dp.message.register(on_cleanup, Command('cleanup'), F.from_user.id == owner)
    dp.message.register(on_unlisten, Command('unlisten'), F.from_user.id == owner)
    dp.callback_query.register(on_onboard_cb, F.data.startswith('onb:'), F.from_user.id == owner)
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


def _channels_status(total, config_count, counts):
    extra = max(0, total - config_count)
    return (f"📢 Каналы: слушаю {total:,}\n"
            f"   конфиг {config_count:,} · авто-добавленные {extra:,}\n"
            f"   очередь: подписан {counts.get(('push', 'active'), 0):,} · "
            f"без подписки {counts.get(('pull', 'active'), 0):,}").replace(',', ' ')


def _hashtag_status(enabled, run, enqueued, enqueue_cap, calls, call_cap, next_minutes, paid_guard=False):
    def number(value):
        return f'{value:,}'.replace(',', ' ') if isinstance(value, int) else str(value)

    title = '🏷 Хэштег-поиск'
    if not enabled and not paid_guard:
        return f'{title}: выключен'
    if run is None:
        last = 'ещё не было запусков'
    elif run == 'invalid':
        last = 'нет данных'
    else:
        direction = f"[{run['direction']}] " if run.get('direction') else ''
        tag = direction + (f"#{run['tag']}, " if run['tag'] else '')
        last = (f"последний — {tag}{run['time']}\n"
                f"   постов {number(run['posts'])} → прошли фильтр {number(run['passed'])} → "
                f"новых каналов {number(run['new_channels'])}")
        if run['stopped']:
            last += f" · остановка: {run['stopped']}"
        last += f"\n   квота: {number(run['remains_before'])} → {number(run['remains_after'])}"
    if paid_guard:
        return f'{title}: ⛔ остановлен — поиск начал тратить платную квоту\n   {last}'
    next_text = f'\n   следующий через {next_minutes} мин' if next_minutes is not None else ''
    separator = ' · ' if isinstance(run, dict) else '\n   '
    return (f'{title}: {last}{separator}сегодня: в очередь {number(enqueued)}/{number(enqueue_cap)} · '
            f'запросов {number(calls)}/{number(call_cap)}{next_text}')


def _read_hashtag_status(ctx):
    cfg = ctx.app.cfg.hashtag
    paid_guard = bool(ctx.db.get_meta('hashtag_paid_guard'))
    if not cfg.enabled and not paid_guard:
        return _hashtag_status(False, None, 0, cfg.auto_enqueue_daily_cap, 0, cfg.daily_call_cap, None)
    try:
        raw = ctx.db.get_meta('hashtag_last_run')
        run = json.loads(raw) if raw is not None else None
        if raw is not None:
            if not isinstance(run, dict):
                raise ValueError('last run is not an object')
            for key in ('pages', 'posts', 'passed', 'new_channels', 'enqueued'):
                if type(run[key]) is not int or run[key] < 0:
                    raise ValueError(f'invalid {key}')
            for key in ('remains_before', 'remains_after'):
                if run[key] is not None and (type(run[key]) is not int or run[key] < 0):
                    raise ValueError(f'invalid {key}')
            if not isinstance(run['tag'], str) or run['stopped'] not in (None, 'flood', 'paid', 'cap', 'error'):
                raise ValueError('invalid tag or stop reason')
            ts = datetime.fromisoformat(run['ts'])
            if ts.tzinfo is None:
                raise ValueError('timestamp has no timezone')
            run['time'] = ts.astimezone(tz_of(ctx.app.cfg)).strftime('%d.%m %H:%M')
            for key in ('remains_before', 'remains_after'):
                if run[key] is None:
                    run[key] = 'нет данных'
    except Exception:
        log.warning('[status] invalid hashtag_last_run', exc_info=True)
        run = 'invalid'
    try:
        since = local_day_start_utc(ctx.app.cfg)
        enqueued = ctx.db.hashtag_action_count_since('enqueue', since)
        calls = ctx.db.hashtag_action_count_since('search_call', since)
        next_run = ctx.background_status.get('tg_hashtag', {}).get('next_run')
        minutes = max(0, int((next_run - time.monotonic()) / 60)) if next_run is not None else None
    except Exception:
        log.warning('[status] hashtag counters unavailable', exc_info=True)
        enqueued = calls = 'нет данных'
        minutes = None
    result = _hashtag_status(True, run, enqueued, cfg.auto_enqueue_daily_cap,
                             calls, cfg.daily_call_cap, minutes, paid_guard)
    try:
        from core.direction import active_directions, direction_label
        from part_tg_monitor.hashtag_discovery import direction_tag_lists, target_shares
        directions = active_directions(ctx.app)
        eligible = direction_tag_lists(cfg, directions)
        shares = target_shares(list(eligible), cfg.direction_weights)
        calls_by = ctx.db.hashtag_action_count_by_direction_since('search_call', since, cfg.target_direction)
        queued_by = ctx.db.hashtag_action_count_by_direction_since('enqueue', since, cfg.target_direction)
        new_by = ctx.db.catalog_direction_counts(since=since, source='tg_hashtag')
        totals = ctx.db.catalog_direction_counts()
        total_calls = sum(calls_by.values())
        for d in directions:
            share = 100 * calls_by.get(d, 0) / total_calls if total_calls else 0
            target = 100 * shares.get(d, 0)
            no_tags = ' · нет тегов' if d not in eligible else ''
            result += (f'\n   {direction_label(d)}: запросы {calls_by.get(d, 0)} ({share:.0f}% / {target:.0f}%)'
                       f'{no_tags}'
                       f' · каталог +{new_by.get(d, 0)} · очередь +{queued_by.get(d, 0)}')
        result += '\n   Каталог: ' + (' · '.join(
            f'{direction_label(direction) if direction else "не размечено"} {count}' for direction, count in
            sorted(totals.items(), key=lambda item: item[0] or '')) or 'пусто')
    except Exception:
        log.warning('[status] hashtag direction counters unavailable', exc_info=True)
        result += '\n   По направлениям: нет данных'
    return result


def _classify_background_tasks(bg):
    ok, warnings = [], []
    for name, item in sorted(bg.items()):
        task_state = item.get('state', item.get('phase', 'нет данных'))
        if task_state == 'ждёт профиль':
            continue
        if task_state in OK_STATES:
            ok.append(f"✓ {name.removeprefix('scheduler:')}")
        elif name == 'tg_backfill' and task_state == 'переподключение/догон истории':
            ok.append(f'⟳ {name}')
        else:
            warnings.append(f"   ⚠️ {name}: {task_state}")
    return ok, warnings


def _status_text(ctx: AppContext) -> str:
    from core.onboard_gate import DRAFT_KV_KEY, status_line
    ready = bool(getattr(ctx, 'profiles_ready_cached', False))
    draft = False
    if not ready:
        try:
            draft = bool(ctx.db.get_meta(DRAFT_KV_KEY))
        except Exception:
            log.warning('[status] onboarding draft unavailable', exc_info=True)
    profile_line = status_line(ready=ready, draft_exists=draft)
    state = "▶️ работает" if ctx.monitoring_active else "⏸ остановлен"
    m = ctx.app.cfg.models
    try:
        channels = _channels_status(len(ctx.app.cfg.tg_monitor.channels),
                                    len(ctx.app.config_file_channels), ctx.db.onboard_counts())
    except Exception:
        log.warning('[status] channel counts unavailable', exc_info=True)
        channels = '📢 Каналы: нет данных'
    total, digested = ctx.db.tg_status_counts()
    llm = f"{m.provider} ({m.relevance})" if ctx.textgen is not None else "выключена"
    cand = ctx.db.count_candidates("candidate")
    added = ctx.db.count_candidates("added")
    review = ctx.db.count_candidates_by_tier("review")
    bg = ctx.background_status
    ok, warnings = _classify_background_tasks(bg)
    bg_line = '⚙️ Фон: ' + (' · '.join(ok) if ok else
                            ('нет данных' if bg else 'состояние не зарегистрировано'))
    if warnings:
        bg_line += '\n' + '\n'.join(warnings)
    waiting = sum(item.get('state') == 'ждёт профиль' for item in bg.values())
    if waiting:
        bg_line += f'\n⏸ фон ждёт первого профиля: {waiting} задач'
    return (
        (f"{profile_line}\n" if profile_line else "")
        + f"📡 Мониторинг: {state}\n"
        f"{channels}\n"
        f"🧠 LLM-фильтр: {llm}\n"
        + f"📊 Вакансий обработано: {total:,} · в дайджест: {digested:,}\n".replace(',', ' ')
        + (f"🔎 Каналы-кандидаты: {cand:,} на скрининг · добавлено ботом {added:,} · "
           f"на ревью {review:,}\n").replace(',', ' ')
        +
        f"{bg_line}\n"
        f"{_read_hashtag_status(ctx)}\n"
        f"(/new_channels — просветить · /review — пограничные)"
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


def _channel_file_lines(path):
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding='utf-8').splitlines()
            if line.strip() and not line.lstrip().startswith('#')]


def _eligible_catalog_rows(ctx, *, with_samples):
    """Catalog rows eligible by labels minus monitored / removed / already queued."""
    from core.config import REMOVED_CHANNELS_PATH
    from part_tg_monitor.channel_onboard import select_candidates
    return select_candidates(
        ctx.db.onboard_catalog_candidates(ctx.app.cfg.onboard.spam_cutoff,
                                          with_samples=with_samples),
        ctx.app.cfg.tg_monitor.channels, _channel_file_lines(REMOVED_CHANNELS_PATH),
        ctx.db.onboard_list())


def _onboard_still_eligible(ctx):
    """Usernames still eligible for the queue — light re-check for `onb:go`:
    no ranking, no `sample_posts`, no word regex."""
    from part_tg_monitor.channel_onboard import normalize
    return {normalize(row['username'])
            for row in _eligible_catalog_rows(ctx, with_samples=False)}


def _onboard_candidates(ctx, *, with_breakdown=False, directions=None, targeted=None,
                        general=None):
    """Ranked starter set for the /channels preview (all profile directions, config
    quotas) or, with explicit `directions`/`targeted`/`general`, for the post-questionnaire
    starter run (#150 К6). `with_breakdown=True` → (assigned, breakdown, dropped) —
    dropped = general rows irrelevant to profile words."""
    from core.direction import active_directions, profile_target_domains, profile_word_sets
    from part_tg_monitor.channel_onboard import starter_set
    cfg = ctx.app.cfg.onboard
    selected = _eligible_catalog_rows(ctx, with_samples=True)
    directions = active_directions(ctx.app) if directions is None else directions
    if not directions:
        ctx.log.warning('[onboard] skipping direction-based channel assignment: no profile directions')
        return ([], None, 0) if with_breakdown else []
    assigned, breakdown, dropped = starter_set(
        selected, directions, words=profile_word_sets(ctx.app),
        domain_priority=profile_target_domains(ctx.app),
        targeted_per_direction=cfg.starter_targeted if targeted is None else targeted,
        general_count=cfg.starter_general if general is None else general,
        weak_min_posts=cfg.weak_label_min_posts)
    if with_breakdown:
        return assigned, breakdown, dropped
    return assigned


async def queue_existing_subscriptions(ctx, profile_key: str) -> str:
    """Queue a registered subscription check, or report that it is disabled."""
    if (not ctx.app.cfg.onboard.enabled
            or 'tg_existing_subs' not in (getattr(ctx, 'background_status', None) or {})):
        return 'Проверка подписок выключена — включи онбординг каналов в настройках.'
    from part_tg_monitor.channel_onboard_io import enqueue_existing_subscriptions

    await enqueue_existing_subscriptions(ctx, profile_key)
    return 'Проверю твои подписки в фоне — итог пришлю отдельным сообщением.'


class StarterReport(str):
    """Текст отчёта о стартовых каналах + СТРУКТУРНЫЙ итог: `queued` — сколько каналов реально поставлено
    в очередь сейчас (0 — не поставлено: нет направления / пустой каталог / уже подключены / гонка)."""
    queued: int = 0

    def __new__(cls, text: str, queued: int = 0):
        obj = super().__new__(cls, text)
        obj.queued = queued
        return obj


def start_starter_channels(ctx, profile_key: str) -> StarterReport:
    """#150 К6 — вход анкеты сразу после сводки: поставить стартовые каналы профиля без подтверждения.

    Возвращает текст отчёта (его шлёт вызывающий), он же — `StarterReport` с `.queued`. Подробности квот — в
    `_start_starter`."""
    text, queued = _start_starter(ctx, profile_key)
    return StarterReport(text, queued)


def _start_starter(ctx, profile_key: str) -> tuple[str, int]:
    """#150 К6 — entry point for the questionnaire right after the summary: queue the
    starter channels for profile `profile_key` without confirmation and return the
    report text (lists of channels) for the caller to send.

    Quotas: `onboard.starter_targeted` rows with `purpose_direction` = the profile
    direction + `onboard.starter_general` general rows, general only once per install;
    a direction's shortage is filled from general rows. A direction that already got
    its starter set gets nothing new (2а); a quota counts as given only when at least one
    channel of it was queued. Joins start after every starter row is on reading (1в).
    Rows go in as pull (read without subscription, resolved one per onboard tick) with
    `join_state='wanted'`; the onboard loop joins them in the background within the
    daily cap. Never calls Telegram."""
    import json

    from core.direction import direction_label, profile_direction
    from part_tg_monitor.channel_onboard import (
        STARTER_META_KEY,
        parse_starter_state,
        prune_starter_profiles,
        split_starter,
        starter_already_text,
        starter_quota,
        starter_report_text,
        starter_same_profile,
        starter_same_profile_text,
        starter_state_after,
    )
    cfg = ctx.app.cfg.onboard
    # Single-profile installation: no `profiles` dict, the one profile is `app.profile`.
    profiles = getattr(ctx.app, 'profiles', None) or {profile_key: getattr(ctx.app, 'profile', None)}
    profile = profiles.get(profile_key)
    direction = profile_direction(profile) if profile is not None else None
    if direction is None:
        ctx.log.warning('[onboard] стартовые каналы: у профиля %r нет направления', profile_key)
        return ('Стартовые каналы не подключил: у профиля не указано направление. '
                'Добрать каналы можно командой /channels.'), 0
    # Compare-and-set on the starter meta: a concurrent run for another profile makes
    # the enqueue return None, then the quotas are recomputed from the fresh state.
    for _ in range(3):
        raw = ctx.db.get_meta(STARTER_META_KEY)
        state = prune_starter_profiles(parse_starter_state(raw), profiles)
        if starter_same_profile(state, profile_key, direction):
            return starter_same_profile_text(), 0
        quota = starter_quota(state, direction, targeted=cfg.starter_targeted,
                              general=cfg.starter_general)
        if quota is None:
            # Another profile of this direction got the set: remember this profile too,
            # so its own repeat is told apart (2б).
            covered = json.dumps(starter_state_after(state, direction, profile_key,
                                                     targeted_given=False, general_given=False))
            if ctx.db.onboard_enqueue_starter([], meta_key=STARTER_META_KEY, expected_meta=raw,
                                              meta_value=lambda inserted, covered=covered: covered) is None:
                continue
            return starter_already_text(direction_label(direction)), 0
        targeted_due, general_due = quota
        assigned, breakdown, _ = _onboard_candidates(
            ctx, with_breakdown=True, directions=[direction], targeted=targeted_due,
            general=general_due)
        if not assigned and ctx.db.catalog_labeled_count() == 0:
            ctx.log.warning('[onboard] стартовые каналы: в каталоге нет размеченных каналов')
            return ('Стартовые каналы не подключил: каталог каналов пуст. Обнови код и '
                    'перезапусти бота, потом добери каналы командой /channels.'), 0
        targeted, general = split_starter(assigned, breakdown, direction)
        scores = {name: score for name, _, score in assigned}

        def meta_value(inserted, state=state, targeted=targeted, general=general):
            done = set(inserted)
            return json.dumps(starter_state_after(
                state, direction, profile_key, targeted_given=any(name in done for name in targeted),
                general_given=any(name in done for name in general)))

        inserted = ctx.db.onboard_enqueue_starter(
            [(name, scores[name]) for name in targeted + general],
            meta_key=STARTER_META_KEY, expected_meta=raw, meta_value=meta_value)
        if inserted is not None:
            break
    else:
        ctx.log.warning('[onboard] стартовые каналы: состояние меняется параллельно, не поставил')
        return 'Стартовые каналы не подключил — повтори позже или добери командой /channels.', 0
    inserted = set(inserted)
    ctx.db.log('tg_onboard', 'starter_enqueued', target=profile_key,
               detail=f'dir={direction} targeted={len(targeted)} general={len(general)} '
                      f'inserted={len(inserted)}')
    return starter_report_text([name for name in targeted if name in inserted],
                               [name for name in general if name in inserted],
                               direction_label(direction), tick_minutes=cfg.tick_minutes,
                               daily_cap=cfg.daily_cap), len(inserted)


def _unlisten_choice(ctx, username):
    from core.config import EXTRA_CHANNELS_PATH
    from part_tg_monitor.channel_onboard import classify_unlisten, normalize

    rows = ctx.db.onboard_list()
    extras = _channel_file_lines(EXTRA_CHANNELS_PATH)
    action = classify_unlisten(username, rows, ctx.app.cfg.tg_monitor.channels, extras,
                               getattr(ctx.app, 'config_file_channels', set()))
    row = next((item for item in rows if normalize(item['username']) == username), None)
    legacy = (action == 'leave' and normalize(username) in {normalize(name) for name in extras}
              and not (row is not None and row['status'] == 'active' and row['mode'] == 'push'))
    return action, legacy


async def _run_unlisten(ctx, name, action, legacy):
    from core.flood import flood_seconds, set_flood_backoff

    try:
        if ctx.tg_unlisten_channel is None or ctx.tg_onboard_lock is None:
            await ctx.notifier.send('Telegram-мониторинг недоступен; повтори /unlisten позже.')
            return
        async with ctx.tg_onboard_lock:
            if _unlisten_choice(ctx, name) != (action, legacy):
                await ctx.notifier.send('Состояние канала изменилось; повтори /unlisten.')
                return
            if action in ('leave', 'leave_if', 'request') and in_flood_backoff(ctx):
                await ctx.notifier.send('FloodWait: канал не убран, повтори /unlisten позже.')
                return
            result = await ctx.tg_unlisten_channel(name, action in ('leave', 'leave_if', 'request'))
        if result == 'not_found':
            if action == 'request':
                await ctx.notifier.send(f'✅ @{name} убран: заявку больше не жду.')
            elif action == 'leave_if':
                await ctx.notifier.send(f'✅ @{name} убран: подписки в диалогах нет, снял с прослушки.')
            else:
                await ctx.notifier.send('Подписку в диалогах не нашёл — снял только с прослушки; '
                                        'если подписка осталась, отпишись вручную.')
        else:
            await ctx.notifier.send(f'✅ @{name} убран из прослушки.')
    except Exception as exc:
        secs = flood_seconds(exc)
        if secs is not None:
            set_flood_backoff(ctx, secs)
        ctx.log.warning('[onboard] не удалось убрать @%s: %s', name, exc)
        await ctx.notifier.send(f'Не удалось убрать @{name}; повтори /unlisten позже.')


def _cleanup_blocks(ctx):
    from core.config import EXTRA_CHANNELS_PATH, REMOVED_CHANNELS_PATH
    from part_tg_monitor.channel_onboard import cleanup_sets, normalize
    queue, legacy = cleanup_sets(ctx.db.onboard_list(), _channel_file_lines(EXTRA_CHANNELS_PATH))
    removed = {normalize(name) for name in _channel_file_lines(REMOVED_CHANNELS_PATH)}
    return queue, legacy - removed


async def _run_onboard_cleanup(ctx, block, selected):
    """Use one dialogs snapshot, and revalidate ownership immediately before each leave."""
    import random

    from core.db import utcnow_iso
    from core.flood import flood_seconds, set_flood_backoff
    from part_tg_monitor import _index_dialogs_by_username
    from part_tg_monitor.channel_onboard import row_may_leave
    from part_tg_monitor.channel_onboard_io import dialogs_index

    selected = sorted(set(selected) & _cleanup_blocks(ctx)[0 if block == 'queue' else 1])
    done = 0
    try:
        if ctx.tg_client is None or ctx.tg_cleanup_channel is None or ctx.tg_onboard_lock is None:
            raise RuntimeError('Telegram monitoring is unavailable')
        if in_flood_backoff(ctx):
            await ctx.notifier.send(f'Очистка на паузе из-за FloodWait: убрано 0, осталось {len(selected)}.')
            return
        try:
            dialogs = await dialogs_index(ctx, ctx.tg_client, _index_dialogs_by_username)
        except Exception as exc:
            secs = flood_seconds(exc)
            if secs is not None:
                set_flood_backoff(ctx, secs)
            ctx.log.warning('[onboard] cleanup get_dialogs: %s', exc)
            await ctx.notifier.send(f'Очистка не начата: убрано 0, осталось {len(selected)}.')
            return
        no_dialogs = not dialogs
        deferred = 0
        if no_dialogs:
            # Класс B (#164 Ю2): пустой снимок ≠ «подписок нет». Строки, где отписка не
            # нужна, снимаем с прослушки; требующие отписки оставляем до появления связи.
            ctx.log.warning('[onboard] cleanup: пустой снимок диалогов')
        for index, name in enumerate(selected):
            if in_flood_backoff(ctx):
                break
            try:
                async with ctx.tg_onboard_lock:
                    if in_flood_backoff(ctx):
                        break
                    current = _cleanup_blocks(ctx)[0 if block == 'queue' else 1]
                    if name not in current:
                        continue
                    rows = {r['username']: r for r in ctx.db.onboard_list()}
                    row = rows.get(name)
                    leave = row_may_leave(row)
                    if leave and no_dialogs:
                        deferred += 1
                        continue
                    if await ctx.tg_cleanup_channel(name, leave, dialogs) is False:
                        continue
                    if row is not None:
                        ctx.db.onboard_mark(name, status='left', left_at=utcnow_iso())
                    if leave and ctx.db.get_meta('onboard_push_paused'):
                        ctx.db.set_meta('onboard_push_paused', '')
                    done += 1
            except Exception as exc:
                secs = flood_seconds(exc)
                if secs is not None:
                    set_flood_backoff(ctx, secs)
                ctx.log.warning('[onboard] cleanup @%s: %s', name, exc)
                if secs is not None:
                    break
            if index + 1 < len(selected) and not in_flood_backoff(ctx):
                await asyncio.sleep(random.uniform(*ctx.app.cfg.onboard.cleanup_delay_seconds))
        remaining = len(set(selected) & _cleanup_blocks(ctx)[0 if block == 'queue' else 1])
        text = f'Очистка завершена: убрано {done}, осталось {remaining}.'
        if deferred:
            tail = deferred % 100
            word = ('каналов' if 11 <= tail <= 14 else 'канал' if tail % 10 == 1
                    else 'канала' if 2 <= tail % 10 <= 4 else 'каналов')
            text += (f'\nОтписку от {deferred} {word} отложил — не удалось проверить '
                     'подписки, повтори позже.')
        await ctx.notifier.send(text)
    except Exception:
        ctx.log.exception('[onboard] cleanup failed')
        await ctx.notifier.send(f'Ошибка очистки: убрано {done}, проверь /cleanup.')
