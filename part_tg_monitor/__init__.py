"""ЧАСТЬ 1 — Telegram-мониторинг без аутрича (нулевой риск).

Telethon под user-аккаунтом слушает каналы из config.tg_monitor.channels,
прогоняет каждое новое сообщение через двухступенчатый фильтр
(ключевые слова -> опционально LLM), релевантное пересылает в digest_chat
и пишет в tg_vacancies (дедуп по source_channel + message_id).

Логин делается один раз отдельным скриптом:  python -m part_tg_monitor.login
(создаёт файл сессии). Здесь используется уже готовая сессия.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from telethon import TelegramClient, events
from telethon.tl.types import InputPeerSelf, MessageEntityTextUrl, PeerUser, User

from core.agency import AGENCY, AGENCY_BADGE, agency_verdict, apply_agency_cap
from core.background import call_with_timeout
from core.catalog import low_info_post
from core.config import TG_SESSION_PATH
from core.context import AppContext
from core.db import utcnow_iso
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.hh_delivery import (
    delivery_decision,
    extract_hh_ids,
    hh_already_applied,
    tg_hh_block_reason,
)
from core.hh_delivery import delivery_lock as _delivery_lock
from core.language_req import (
    cap_profiles,
    language_gate_score,
    language_settings,
    required_languages,
)
from core.relocation import (
    OFFICE_CUT_REASON,
    RELOC_ABROAD,
    RELOCATION_BADGE,
    apply_relocation_penalty,
    office_format,
    relocation_verdict,
)
from core.remote_geo import geo_eligible_profiles, relocation_ready_codes
from core.resolve_gate import (
    SRC_MONITOR_POOL,
    SRC_MONITOR_SENDER,
    ResolveDeferred,
    gate_of,
    resolve_entity,
)
from core.scoring import (
    LOW_INFO_BADGE,
    apply_low_info_cap,
    best_key_from_scores,
    ctx_profiles,
    match_lines,
    score_profiles,
)
from core.scoring_v2 import format_accepting_profiles, profile_country
from core.scoring_v2_shadow import v2_of
from core.scoring_v2_shadow_io import (
    v2_button_row,
    with_v2,
)
from part_tg_monitor.filtering import (
    NO_PROFILE_KEYWORDS_REASON,
    TG_NO_KEYWORDS_REASON,
    classify_apply,
    eligible_from_gate,
    extract_contact,
    first_telegram_contact,
    gate_eligible_profiles,
    profile_keyword_gate,
    profiles_with_keywords,
)
from part_tg_monitor.retry import retry_decision
from part_tg_outreach.routing import (
    button_route,
    hh_apply_route,
    manual_applied_allowed,
    target_username,
)

_client: TelegramClient | None = None  # держим ссылку, чтобы не собрал GC
_sent_ids: set[int] = set()
_inflight_ids: set[int] = set()
_RETRY_BATCH = 10
_RETRY_ALERT_KEY = "tg_retry_alert_pending"


def _vacancy_button_row(method, url, vac_id, origin_kind, hh_ids, hh_applied=False):
    row = []
    route = button_route(method, url, vac_id, origin_kind)
    hh_route = hh_apply_route(hh_ids, vac_id, url)
    for route_item in (route, hh_route):
        if route_item:
            label, kind, value = route_item
            row.append(InlineKeyboardButton(
                text=label, **{('url' if kind == 'url' else 'callback_data'): value}))
    if manual_applied_allowed(route, hh_route, hh_applied):
        row.append(InlineKeyboardButton(text="✅ Откликнулся вручную", callback_data=f"tgapplied:{vac_id}"))
    return row


def _hh_apply_ids(hh_ids, rows):
    return tuple(i for i, row in zip(hh_ids, rows, strict=True) if tg_hh_block_reason(row) is None)

# Паузы (сек) между попытками connect на старте. Переживаем кратковременную
# неготовность сети после ребута ПК (DNS/сетевой стек поднимаются не мгновенно):
# голый client.connect() сдаётся за ~5 быстрых попыток (~5 сек) и бросает
# ConnectionError -> регистрация части падает и TG-мониторинг (ядро продукта)
# молча не поднимается на ВСЮ сессию, до ручного рестарта (ломает set-and-forget).
_CONNECT_RETRY_BACKOFF = (5, 10, 20, 30, 30)


async def _connect_with_retry(
    client,
    ctx,
    backoff: tuple[int, ...] = _CONNECT_RETRY_BACKOFF,
    sleep=asyncio.sleep,
) -> None:
    """Подключить Telethon с ретраями на транзиентные сетевые сбои.

    Делает len(backoff)+1 попыток: между i-й и следующей ждём backoff[i] секунд.
    Ретраим ТОЛЬКО сетевые ошибки (OSError, включая ConnectionError). FloodWait НЕ
    ретраим (connect обычно не флудит, но перестраховка — не долбим аккаунт): ставим
    общий бэкофф резолва (set_flood_backoff) и пробрасываем. Прочие исключения
    пробрасываем сразу. Исчерпав попытки — пробрасываем последнюю сетевую ошибку
    наружу (main.py залогирует «Ошибка регистрации части part_tg_monitor»).
    """
    attempts = len(backoff) + 1
    for i in range(attempts):
        try:
            await call_with_timeout(
                client.connect(), ctx.app.cfg.tg_monitor.call_timeout_seconds)
            return
        except OSError as e:                   # ConnectionError ⊂ OSError
            secs = flood_seconds(e)
            if secs is not None:               # FloodWait — общий бэкофф + не ретраим
                set_flood_backoff(ctx, secs)
                raise
            if i >= attempts - 1:              # последняя попытка — пробрасываем наружу
                raise
            pause = backoff[i]
            ctx.log.warning(
                "[part_tg_monitor] connect не удался (попытка %d/%d): %s — ретрай через %dс",
                i + 1, attempts, e, pause,
            )
            await sleep(pause)


async def setup(ctx: AppContext) -> None:
    try:
        from part_tg_monitor.hashtag_discovery_io import register_hashtag_handlers
        register_hashtag_handlers(ctx)
    except Exception:
        ctx.log.warning('[tg_hashtag] handler registration failed', exc_info=True)
    try:
        from part_tg_monitor.post_search_io import register_post_search_handlers
        register_post_search_handlers(ctx)
    except Exception:
        ctx.log.warning('[tg_post_search] handler registration failed', exc_info=True)
    cfg = ctx.app.cfg.tg_monitor
    s = ctx.app.settings

    # Active push rows are also a durable source for subscriptions that were
    # already owned by the user and therefore never entered extra_channels.txt.
    if ctx.app.cfg.onboard.enabled:
        from core.config import REMOVED_CHANNELS_PATH
        removed = set()
        if REMOVED_CHANNELS_PATH.exists():
            removed = {line.strip().lstrip('@').lower() for line in
                       REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()}
        existing = {name.lstrip('@').lower() for name in cfg.channels}
        for row in ctx.db.onboard_list(status='active', mode='push'):
            if row['username'] not in existing and row['username'] not in removed:
                cfg.channels.append('@' + row['username'])
                existing.add(row['username'])

    if not s.tg_api_id or not s.tg_api_hash:
        ctx.log.warning("[part_tg_monitor] TG_API_ID/TG_API_HASH не заданы — мониторинг выключен")
        return
    if not cfg.channels and not ctx.app.cfg.onboard.enabled:
        ctx.log.warning("[part_tg_monitor] список каналов пуст (config.tg_monitor.channels)")
        return

    client = TelegramClient(str(TG_SESSION_PATH), s.tg_api_id, s.tg_api_hash)
    await _connect_with_retry(client, ctx)
    try:
        authorized = await call_with_timeout(
            client.is_user_authorized(), cfg.call_timeout_seconds)
    except TimeoutError:
        ctx.log.warning(
            "[part_tg_monitor] is_user_authorized: таймаут; мониторинг не запущен",
            exc_info=True)
        raise
    if not authorized:
        ctx.log.warning(
            "[part_tg_monitor] Telethon не авторизован. Выполни один раз: "
            "python -m part_tg_monitor.login"
        )
        await client.disconnect()
        return

    # Entity каналов берём из УЖЕ загруженных диалогов: get_dialogs() — ОДИН вызов
    # (messages.getDialogs), это НЕ ResolveUsername и он НЕ ловит resolve-FloodWait.
    # Так убираем пачку get_entity по всему пулу на старте — корень рецидивных FloodWait
    # (B29) — и мониторинг поднимается ДАЖЕ во время активного resolve-флуда.
    by_username: dict = {}
    dialogs_ok = False
    try:
        fetch_sequence = (ctx.db.next_onboard_observation()
                          if ctx.app.cfg.onboard.enabled else None)
        by_username = _index_dialogs_by_username(await call_with_timeout(
            client.get_dialogs(), cfg.call_timeout_seconds))
        by_username.observation_seq = fetch_sequence
        dialogs_ok = True
    except Exception as e:
        secs = flood_seconds(e)
        if secs is not None:   # getDialogs тоже бывает flood-лимитится → общий бэкофф, не долбим резолв
            set_flood_backoff(ctx, secs)
        ctx.log.warning("[part_tg_monitor] get_dialogs не удался (%s) — точечный резолв", e)

    startup_missing = ({row['username'] for row in ctx.db.onboard_list(status='active', mode='push')
                        if row['missing_in_dialogs']} if ctx.app.cfg.onboard.enabled else set())
    if dialogs_ok and ctx.app.cfg.onboard.enabled:
        import time

        completed = False
        try:
            completed, observed_missing = await _reconcile_startup_unsubscribes(ctx, by_username)
            if completed:
                startup_missing = observed_missing
            else:
                startup_missing |= observed_missing
            if completed:
                ctx.tg_unsubscribe_checked_at = time.monotonic()
        except Exception:
            ctx.log.warning('[tg_onboard] не удалось сообщить о проверке отписок', exc_info=True)
        ctx.tg_dialogs_cache = by_username if completed else None
        ctx.tg_dialogs_cached_at = time.monotonic() if completed else 0.0
        for row in ctx.db.onboard_list(status='active', mode='push'):
            entity = by_username.entities_by_id.get(row['peer_id'])
            if entity is not None:
                by_username.setdefault(row['username'], entity)

    digest = None
    if cfg.digest_chat:
        digest = _local_digest_target(cfg.digest_chat, by_username)
        if digest is None and not in_flood_backoff(ctx):   # резолв digest — не во время флуда
            digest = await _resolve(client, cfg.digest_chat, ctx)
        if digest is None:
            ctx.log.warning("[part_tg_monitor] дайджест-чат не резолвится (или флуд) — "
                            "релевантные вакансии не будут пересылаться (только в БД)")

    entities, missing = _match_channels(cfg.channels, by_username)

    # Каналы, которых нет в диалогах (не подписаны/приват/переименован) — точечный резолв,
    # но щадяще: только вне флуд-бэкоффа, не более discovery.startup_resolve_cap, и на первом
    # же FloodWait стоп (бэкофф ставит сам _resolve) — НЕ пачкой по всему пулу.
    if missing and not in_flood_backoff(ctx):
        resolve_missing = [ch for ch in missing if ch.lstrip('@').lower() not in startup_missing]
        for ch in _plan_startup_resolves(resolve_missing, ctx.app.cfg.discovery.startup_resolve_cap):
            ent = await _resolve(client, ch, ctx)
            if ent is not None:
                entities.append(ent)
            if in_flood_backoff(ctx):
                break

    not_up = len(cfg.channels) - len(entities)
    if not_up > 0:
        ctx.log.warning("[part_tg_monitor] %d канал(ов) не поднято (нет в диалогах/флуд) — "
                        "подхватятся при следующем старте после подписки/спада флуда", not_up)
    # Не молча: заметно урезанный пул (обычно get_dialogs не дал entity) → алерт в Telegram.
    # «set and forget» не должен тихо деградировать (урок B29 — тихий бейл мониторинга).
    if not_up and (not by_username or not_up >= max(5, len(cfg.channels) // 3)):
        try:
            await ctx.notifier.send(
                f"⚠️ TG-мониторинг поднялся урезанным: {len(entities)}/{len(cfg.channels)} "
                f"каналов ({not_up} не поднято). Вероятно get_dialogs не дал entity или активен "
                f"resolve-флуд. Проверь подписки/флуд и перезапусти после спада.")
        except Exception:
            ctx.log.exception("[part_tg_monitor] не смог отправить алерт о деградации пула")

    if not entities and not ctx.app.cfg.onboard.enabled:
        ctx.log.warning("[part_tg_monitor] ни одного канала не поднято "
                        "(get_dialogs пуст и точечный резолв не дал результата) — "
                        "проверь, что аккаунт подписан на каналы")
        await client.disconnect()
        return

    monitored = {c.lstrip("@").lower() for c in cfg.channels}
    handler = _make_handler(ctx, digest, monitored)
    entities_list = list(entities)   # изменяемый список (для горячего добавления)

    def _filter_current_channels() -> None:
        kept, names = _filter_inherited_channels(
            entities_list, monitored, getattr(ctx.app, 'config_file_channels', set()),
            ctx.app.cfg.tg_monitor.channels)
        entities_list[:] = kept
        monitored.intersection_update(names)

    def _register() -> None:
        _filter_current_channels()
        if entities_list:
            client.add_event_handler(handler, events.NewMessage(chats=entities_list))

    def _unregister() -> None:
        client.remove_event_handler(handler)

    from core.background import defer_until_ready
    defer_until_ready(ctx, "tg_live_handler", _register)

    # /stop /resume — пауза/возобновление парсинга.
    ctx.tg_pause = _unregister
    ctx.tg_resume = _register

    from part_tg_monitor.channel_onboard import JoinOutcome, JoinResult, normalize
    from part_tg_monitor.channel_onboard_io import join_channel as _join_channel

    ctx.tg_onboard_lock = asyncio.Lock()

    def _listen(uname, ent):
        if not any(normalize(c) == uname for c in cfg.channels):
            cfg.channels.append('@' + uname)
        if not any(uname in {normalize(getattr(e, 'username', '')),
                             *(normalize(n) for n in _iter_active_usernames(e))}
                   for e in entities_list):
            entities_list.append(ent)
            _unregister()
            if ctx.monitoring_active:
                _register()
        monitored.add(uname)

    async def join_channel(username: str, *, queue=False, recovering=False,
                           peer_id=None, access_hash=None, locked=False) -> JoinResult:
        from core.config import REMOVED_CHANNELS_PATH
        removed = set()
        if REMOVED_CHANNELS_PATH.exists():
            removed = {normalize(line) for line in
                       REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()}
        async def perform_join():
            def mark_joining():
                ctx.db.onboard_mark(username, status='joining')

            result = await _join_channel(
                ctx, client, username, _index_dialogs_by_username, removed,
                recovering=recovering, before_join=mark_joining if queue else None,
                peer_id=peer_id, access_hash=access_hash)
            if result.outcome in (JoinOutcome.JOINED, JoinOutcome.ALREADY_MEMBER):
                _listen(normalize(username), result.entity)
            return result
        if locked:
            return await perform_join()
        async with ctx.tg_onboard_lock:
            return await perform_join()

    async def add_channel(username: str) -> bool:
        result = await join_channel(username)
        if result.outcome in (JoinOutcome.JOINED, JoinOutcome.ALREADY_MEMBER):
            return True
        # Preserve the old manual/discovery contract when resolution succeeded but join
        # failed: listen anyway and ask the owner to subscribe manually.
        if result.entity is not None and result.outcome in (JoinOutcome.JOIN_FAILED, JoinOutcome.FLOOD):
            _listen(normalize(username), result.entity)
            try:
                await ctx.notifier.send(
                    f'⚠️ @{normalize(username)}: не удалось подписаться автоматически '
                    f'({result.error or result.outcome.value}). Подпишись вручную → '
                    f't.me/{normalize(username)} (канал уже в прослушке).')
            except Exception:
                ctx.log.warning('[part_tg_monitor] не удалось отправить алерт о подписке', exc_info=True)
            return True
        return False

    async def cleanup_channel(username: str, leave: bool, dialogs: dict) -> bool:
        return await _cleanup_channel(ctx, client, remove_listening, username, leave, dialogs)

    def remove_listening(uname, row):
        from core.config import add_removed_channel
        add_removed_channel(uname)
        peer_id = row['peer_id'] if row is not None else None
        entities_list[:] = [e for e in entities_list
                            if not _entity_matches_channel(e, uname, peer_id)]
        _unregister()
        if ctx.monitoring_active:
            _register()
        monitored.discard(uname)
        cfg.channels[:] = [c for c in cfg.channels if normalize(c) != uname]

    async def unlisten_channel(username: str, leave: bool, *, last_error=None) -> str:
        uname = normalize(username)
        rows = ctx.db.onboard_list()
        row = next((r for r in rows if normalize(r['username']) == uname), None)
        leave = leave and _unlisten_may_leave(uname, row,
                                             getattr(ctx.app, 'config_file_channels', set()))
        result = 'stopped'
        if leave:
            if in_flood_backoff(ctx):
                raise RuntimeError('FloodWait backoff')
            result = 'left' if await _leave_from_dialogs(ctx, client, uname) else 'not_found'
        remove_listening(uname, row)
        if row is not None:
            ctx.db.onboard_mark(uname, status='left', left_at=utcnow_iso(), last_error=last_error)
        return result

    ctx.tg_add_channel = add_channel
    ctx.tg_onboard_join = join_channel
    ctx.tg_onboard_listen = _listen
    ctx.tg_cleanup_channel = cleanup_channel
    ctx.tg_unlisten_channel = unlisten_channel

    # Убрать канал из пула (авто-пруннинг): снять с прослушки, исключить при старте, отписаться.
    async def remove_channel(username: str) -> bool:
        uname = username.lstrip("@").lower()
        row = next((r for r in ctx.db.onboard_list() if r['username'] == uname), None)
        peer_id = row['peer_id'] if row is not None else None
        entities_list[:] = [e for e in entities_list
                            if not _entity_matches_channel(e, uname, peer_id)]
        _unregister()
        _register()
        monitored.discard(uname)
        cfg.channels[:] = [c for c in cfg.channels if c.lstrip("@").lower() != uname]
        from core.config import add_removed_channel
        try:
            add_removed_channel(username)
        except Exception:
            ctx.log.warning('[part_tg_monitor] не удалось записать удалённый канал', exc_info=True)
        await _prune_membership(ctx, client, uname)
        return True

    ctx.tg_remove_channel = remove_channel

    # /resume (и старт): переподключить клиента, если связь отвалилась (напр. после
    # сна компа), и досмотреть пропущенное в окне tg_monitor.backfill_max_hours.
    state = ctx.tg_health = _HealthState()

    async def resume_backfill() -> None:
        from core.background import mark_progress
        async def run():
            try:
                mark_progress(ctx, "tg_backfill", "переподключение/догон истории")
                if not client.is_connected():
                    ctx.log.info("[part_tg_monitor] Telethon переподключается…")
                    timeout = ctx.app.cfg.tg_monitor.reconnect_timeout_seconds
                    await call_with_timeout(client.connect(), timeout)
                _filter_current_channels()
                await _backfill(ctx, client, digest, monitored, list(entities_list))
                mark_progress(ctx, "tg_backfill", "проход закончен")
            except BaseException as exc:
                _backfill_result(ctx, state, False)
                mark_progress(ctx, "tg_backfill", "ошибка", error=type(exc).__name__)
                raise
        await _serialized_backfill(state, run)
    async def resume_backfill_with_notification() -> None:
        try:
            await resume_backfill()
        except Exception as exc:
            ctx.log.warning("[part_tg_monitor] /resume backfill failed: %s: %s", type(exc).__name__, exc)
            reason = (f"timeout {cfg.reconnect_timeout_seconds:g}s" if isinstance(exc, TimeoutError)
                      else f"{type(exc).__name__}: {exc}")
            await _health_send(ctx, f"⚠️ Не удалось переподключиться к Telegram после /resume ({reason}). "
                               "Повторю автоматически, когда связь вернётся.")
    ctx.tg_backfill = resume_backfill_with_notification

    # Health-check: раз в N минут пингуем связь; мертва (напр. после сна компа) ->
    # переподключаемся и догоняем пропущенное, без ручного /resume.
    async def _health_check() -> None:
        await _health_tick(ctx, client, resume_backfill, state)
    defer_until_ready(ctx, "job:tg_health", lambda: ctx.scheduler.add_job(
        _health_check, "interval", minutes=3, id="tg_health", max_instances=1, coalesce=True))
    defer_until_ready(ctx, "job:tg_pulse", lambda: ctx.scheduler.add_job(
        _pulse_tick, "interval", minutes=5, id="tg_pulse", args=[ctx, state],
        max_instances=1, coalesce=True))
    defer_until_ready(ctx, "job:tg_retry", lambda: ctx.scheduler.add_job(_retry_pending, "interval",
                          minutes=getattr(ctx.app.cfg.tg_monitor, "retry_interval_minutes", 20),
                          args=[ctx], id="tg_retry", max_instances=1, coalesce=True))

    global _client
    _client = client
    ctx.tg_client = client
    ctx.log.info("[part_tg_monitor] слушаю %d канал(ов); вакансии -> в бота",
                 len(entities_list))

    # Догнать пропущенное при старте. Окно считает сам _backfill по маркеру last_seen
    # (ровно время простоя, с настраиваемым потолком) — частые рестарты читают по чуть-чуть,
    # а не сутки заново; при первом запуске (маркера нет) — за backfill_max_hours.
    defer_until_ready(ctx, "tg_startup_backfill", lambda: _start_backfill(ctx, state, resume_backfill))

    # Фоновое авторасширение пула каналов (похожие -> скрининг -> авто-добавление, тихо).
    from core.background import start_background_loop
    from part_tg_monitor.discovery import discovery_loop
    start_background_loop(ctx, "discovery", lambda: discovery_loop(ctx))
    if ctx.app.cfg.post_search.enabled:
        from part_tg_monitor.post_search_io import post_search_loop
        start_background_loop(ctx, 'tg_post_search', lambda: post_search_loop(ctx, client))
    if ctx.app.cfg.onboard.enabled:
        from part_tg_monitor.channel_onboard_io import existing_subs_loop, onboard_loop, pull_loop
        start_background_loop(ctx, 'tg_existing_subs',
                              lambda: existing_subs_loop(ctx, client, _index_dialogs_by_username))
        start_background_loop(ctx, 'tg_onboard',
                              lambda: onboard_loop(ctx, client, join_channel, _index_dialogs_by_username))
        start_background_loop(ctx, 'tg_pull',
                              lambda: pull_loop(ctx, client, digest, monitored, _process_message))
        if ctx.app.cfg.hashtag.enabled:
            from part_tg_monitor.hashtag_discovery_io import hashtag_loop
            start_background_loop(ctx, 'tg_hashtag', lambda: hashtag_loop(ctx, client))


# --------------------------- обработка сообщений ---------------------------
async def _reconcile_startup_unsubscribes(ctx, dialogs):
    from core.config import add_removed_channel
    from part_tg_monitor.channel_onboard_io import reconcile_manual_unsubscribes

    async def remove(name):
        add_removed_channel(name)
        ctx.db.onboard_mark(name, status='left', left_at=utcnow_iso(),
                            last_error='owner_unsubscribed')
        channels = ctx.app.cfg.tg_monitor.channels
        channels[:] = [channel for channel in channels if channel.lstrip('@').lower() != name]
        return True

    return await reconcile_manual_unsubscribes(ctx, dialogs, remove)


async def _cleanup_channel(ctx, client, remove_listening, username, leave, dialogs):
    """/cleanup: снять канал с прослушки и, если `row_may_leave`, отписаться (#164 О2).
    Пустой снимок диалогов ≠ «подписки нет» (класс B) — бросаем, канал остаётся в очереди."""
    from telethon.tl.functions.channels import LeaveChannelRequest

    from core.config import EXTRA_CHANNELS_PATH
    from part_tg_monitor.channel_onboard import cleanup_sets, normalize, row_may_leave
    uname = normalize(username)
    extras = (EXTRA_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()
              if EXTRA_CHANNELS_PATH.exists() else [])
    extras = [line for line in extras if line.strip() and not line.lstrip().startswith('#')]
    rows = ctx.db.onboard_list()
    queue, legacy = cleanup_sets(rows, extras)
    row = next((r for r in rows if normalize(r['username']) == uname), None)
    if uname not in queue and uname not in legacy:
        return False
    leave = leave and row_may_leave(row)
    if leave and not dialogs:
        raise RuntimeError('пустой список диалогов — повтори позже')
    if leave and uname in dialogs:
        await call_with_timeout(
            client(LeaveChannelRequest(dialogs[uname])),
            ctx.app.cfg.tg_monitor.call_timeout_seconds)
        from part_tg_monitor.channel_onboard_io import invalidate_dialogs
        invalidate_dialogs(ctx)
    remove_listening(uname, row)
    return True


def _unlisten_may_leave(username, row, config_channels):
    from part_tg_monitor.channel_onboard import row_may_leave
    owned = {channel.strip().lstrip('@').lower() for channel in config_channels}
    return username not in owned and row_may_leave(row)


async def _leave_from_dialogs(ctx, client, username):
    from telethon.tl.functions.channels import LeaveChannelRequest

    from part_tg_monitor.channel_onboard_io import dialogs_index, invalidate_dialogs
    invalidate_dialogs(ctx)
    dialogs = await dialogs_index(ctx, client, _index_dialogs_by_username)
    if not dialogs:
        raise RuntimeError('пустой список диалогов — повтори позже')
    if username in dialogs:
        await call_with_timeout(
            client(LeaveChannelRequest(dialogs[username])),
            ctx.app.cfg.tg_monitor.call_timeout_seconds)
        invalidate_dialogs(ctx)
        return True
    return False


def _entity_matches_channel(entity, username, peer_id):
    names = {(getattr(entity, 'username', '') or '').lower(),
             *(name.lower() for name in _iter_active_usernames(entity))}
    entity_id = getattr(entity, 'channel_id', None) or getattr(entity, 'id', None)
    return username in names or (peer_id is not None and entity_id == peer_id)


async def _prune_membership(ctx, client, username):
    """Record pruning but never leave an onboarding channel owned by the user."""
    from telethon.tl.functions.channels import LeaveChannelRequest

    rows = ctx.db.onboard_list()
    row = next((item for item in rows if item['username'] == username), None)
    if row is not None and (row['was_member'] or row['mode'] == 'pull'):
        ctx.db.onboard_mark(username, status='left', left_at=utcnow_iso())
        return
    try:
        from part_tg_monitor.channel_onboard_io import dialogs_index, invalidate_dialogs
        entity = (await dialogs_index(ctx, client, _index_dialogs_by_username)).get(username)
        if entity is not None:
            await call_with_timeout(
                client(LeaveChannelRequest(entity)),
                ctx.app.cfg.tg_monitor.call_timeout_seconds)
            invalidate_dialogs(ctx)
        if row is not None:
            ctx.db.onboard_mark(username, status='left', left_at=utcnow_iso())
    except Exception as exc:
        secs = flood_seconds(exc)
        if secs is not None:
            set_flood_backoff(ctx, secs)
        ctx.log.warning('[part_tg_monitor] не удалось отписаться от @%s: %s: %s',
                        username, type(exc).__name__, exc)


def _filter_inherited_channels(entities, monitored, config_file_channels, current_channels):
    from part_tg_monitor.channel_onboard import normalize
    current = {name.lstrip('@').lower() for name in current_channels}
    removed = set(config_file_channels) - current
    kept = [entity for entity in entities
            if not ({normalize(getattr(entity, 'username', '') or ''),
                     *(normalize(name) for name in _iter_active_usernames(entity))} & removed)]
    return kept, monitored - removed


def _make_handler(ctx: AppContext, digest, monitored: set[str]):
    async def handler(event) -> None:
        try:
            msg = event.message
            if not (msg.message or "").strip():
                return
            chat = await event.get_chat()
            await _process_message(ctx, event.client, digest, monitored, chat, msg)
        except Exception:
            ctx.log.exception("[part_tg_monitor] ошибка обработки сообщения")

    return handler


async def _process_message(ctx: AppContext, client, digest, monitored: set[str],
                           chat, msg, *, backfill: bool = False) -> bool:
    """Обработать одно сообщение: фильтр -> запись в БД -> пересылка в дайджест.
    Общий путь для live-обработчика и бэкфилла. Возвращает True, если переслано."""
    text = msg.message or ""
    if not text.strip():
        return False
    source = _chat_key(chat)
    mid = msg.id

    # снежный ком: собрать упомянутые/форварднутые каналы в кандидаты (только live)
    if not backfill:
        dcfg = ctx.app.cfg.discovery
        if dcfg.enabled and dcfg.snowball:
            try:
                from part_tg_monitor.discovery import harvest
                harvest(ctx, msg, monitored, source)
            except Exception:
                ctx.log.exception("[discovery] ошибка харвестинга")

    if ctx.db.tg_seen(source, mid):
        return False

    from part_tg_monitor.digest_split import split_digest
    links = _entity_links(msg)
    parts = split_digest(text, links, source=source.lstrip('@'))
    entries = [(part.index, part.text, part.urls, part.header) for part in parts] if parts else [
        (0, text, tuple(link[2] for link in links), '')]
    prepared = []
    for part_no, body, hidden, header in entries:
        relevance, matched, reason = await _classify(ctx, body)
        contact = extract_contact(body)
        apply_text = "\n".join((body, *hidden))
        apply_method, apply_url = classify_apply(apply_text, contact, body_text=body)
        if apply_method in ("none", "phone"):
            tg = first_telegram_contact(hidden, exclude=source.lstrip("@"))
            if tg:
                contact = tg
                apply_method = "telegram"
        prepared.append((part_no, body, apply_text, relevance, matched, reason, contact, apply_method, apply_url, header))
    sender_id, sender_username, origin_kind, origin_label = _message_origin(msg)
    async with _delivery_lock:
        # Another task may have processed this same message while we classified it.
        if ctx.db.tg_seen(source, mid):
            return False
        rows = []
        for part_no, body, _, relevance, matched, _, contact, apply_method, apply_url, _ in prepared:
            rows.append(dict(
                source_channel=source, message_id=mid, text=body, matched_keywords=matched, part_no=part_no,
                relevance=relevance, recruiter_contact=contact,
                apply_method=apply_method, apply_url=apply_url, status="new",
                sender_id=sender_id, sender_username=sender_username,
                origin_kind=origin_kind, origin_label=origin_label,
                published_at=_published_iso(getattr(msg, "date", None)),
                retry_last_at=utcnow_iso() if relevance == "error" else None,
            ))
        ids = ctx.db.add_tg_vacancy_parts(rows)
        pending = []
        for vac_id, (part_no, body, apply_text, relevance, matched, reason, contact, apply_method, apply_url, header) in zip(ids, prepared, strict=True):
            ctx.db.log("tg_monitor", "backfill" if backfill else "ingest",
                       target=f"{source}/{mid}#{part_no}" if part_no else f"{source}/{mid}", result=relevance,
                       detail=(reason or matched or "")[:500])

            if relevance in ("relevant", "maybe"):
                _inflight_ids.add(vac_id)
                pending.append((vac_id, part_no, body, apply_text, matched, reason, contact, apply_method, apply_url, header))

    delivered = False
    try:
        for vac_id, part_no, body, apply_text, matched, reason, contact, apply_method, apply_url, header in pending:
            try:
                result = await _deliver_row(
                    ctx, vac_id, text=body, apply_text=apply_text, source=source, mid=mid,
                    matched=matched, reason=reason, contact=contact, apply_method=apply_method,
                    apply_url=apply_url, sender_id=sender_id, sender_username=sender_username,
                    origin_kind=origin_kind, origin_label=origin_label,
                    published_dt=getattr(msg, "date", None), msg=msg,
                    part_info=(part_no, len(parts)) if part_no else None, context=header)
            except Exception:
                ctx.log.exception("[tg_monitor] delivery failed")
                result = "failed"
            if result == "failed":
                async with _delivery_lock:
                    ctx.db.update_tg_vacancy(vac_id, retry_last_at=utcnow_iso())
            delivered = delivered or result == "delivered"
            _inflight_ids.discard(vac_id)
    finally:
        for vac_id, *_ in pending:
            _inflight_ids.discard(vac_id)
    return delivered


# Потолок ожидания LLM-вызова скоринга v2 в TG (сек): вызов идёт под локом доставки.
_V2_TIMEOUT = 15.0
_V1_SCORING_CONCURRENCY = 2
_v1_scoring_sem = asyncio.Semaphore(_V1_SCORING_CONCURRENCY)


async def _deliver_row(ctx, vac_id, *, text, apply_text, source, mid, matched, reason,
                       contact, apply_method, apply_url, sender_id, sender_username,
                       origin_kind, origin_label, published_dt, msg=None, retry=False, part_info=None, context='',
                       trust_relevance=False):
    """Deliver or terminally discard a row; callers must not hold _delivery_lock."""
    f = ctx.app.cfg.tg_monitor.filter
    all_profiles = ctx_profiles(ctx) or {"default": getattr(ctx.app, "profile", None)}
    score_text = context + '\n\n' + apply_text if context else apply_text
    gate = profile_keyword_gate(text, all_profiles, f.stop_words, f.negation)
    eligible = eligible_from_gate(gate, all_profiles,
                                  llm_without_keywords=f.use_llm and not f.llm_on_keyword_match_only)
    if not eligible and trust_relevance and not gate.stop_word:
        eligible = {key: profile for key, profile in profiles_with_keywords(all_profiles).items()
                    if key not in gate.excluded}

    def _row_pending():
        current = ctx.db.get_tg_vacancy(vac_id)
        return current is not None and current['status'] == 'new' and vac_id not in _sent_ids

    if not eligible:
        async with _delivery_lock:
            if _row_pending():
                ctx.db.update_tg_vacancy(vac_id, status='new', relevance='rejected', matched_keywords=gate.reason if gate.stop_word else TG_NO_KEYWORDS_REASON)
        return 'terminal'
    if retry:
        cut_format = office_format(text)
        if cut_format:
            if not format_accepting_profiles(eligible, cut_format):
                async with _delivery_lock:
                    if _row_pending():
                        ctx.db.update_tg_vacancy(vac_id, status='new', relevance='rejected', matched_keywords=OFFICE_CUT_REASON)
                return 'terminal'
    hh_ids = extract_hh_ids(apply_text)
    from core.db import content_hash

    def _dedup(*, write=True):
        """HH-дедуп + контент-дедуп. None = дубль; запись только при write."""
        hh_rows = [ctx.db.hh_get(i) for i in hh_ids]
        show, hh_statuses = delivery_decision(hh_ids, {i for i in hh_ids if ctx.db.hh_delivered(i)},
                                              [row["status"] for row in hh_rows if row])
        if not show:
            if write:
                ctx.db.update_tg_vacancy(vac_id, status="duplicate")
            return None
        # дедуп по содержимому: тот же пост из другого канала уже пересылали
        exclude = ((source, mid),) if part_info else ()
        if (ctx.db.tg_content_digested(content_hash(text), apply_url, *exclude)
                or ctx.db.tg_similar_digested(source, contact, text, apply_url, *exclude)
                or ctx.db.tg_contained_digested(text, apply_url, *exclude)):
            if write:
                ctx.db.update_tg_vacancy(vac_id, status="duplicate")
                ctx.log.info("[part_tg_monitor] дубль (уже пересылали): %s/%s", source, mid)
            return None
        return _hh_apply_ids(hh_ids, hh_rows), hh_statuses, hh_already_applied(hh_rows)

    precheck = _dedup(write=False)
    if precheck is None:
        async with _delivery_lock:
            if not _row_pending():
                return 'terminal'
            if _dedup() is None:
                return "terminal"
            ctx.log.warning("[tg_monitor] duplicate precheck changed for vacancy %s", vac_id)
    score = None
    match_reason = None
    default_profile = next(iter(eligible.values()))
    agency = agency_verdict(apply_text)
    low_info = low_info_post(apply_text)
    low_info_cap = ctx.app.cfg.tg_monitor.low_info_cap
    verdict = relocation_verdict(apply_text, profile_country(default_profile), relocation_ready_codes(default_profile, ctx.app.cfg))
    cut_format = office_format(text)
    format_profiles = format_accepting_profiles(eligible, cut_format) if cut_format else None
    profiles = eligible
    cap = language_settings(ctx.app.cfg, profiles)
    profiles, geo_lock = geo_eligible_profiles(profiles, apply_text, ctx.app.cfg)
    if cut_format and profiles:
        profiles = {key: profile for key, profile in profiles.items() if key in format_profiles}
        if not profiles:
            async with _delivery_lock:
                if _row_pending() and _dedup() is not None:
                    ctx.db.update_tg_vacancy(vac_id, status='new', relevance='rejected', matched_keywords=OFFICE_CUT_REASON)
            return 'terminal'
    if not profiles:
        async with _delivery_lock:
            if _row_pending() and _dedup() is not None:
                ctx.db.update_tg_vacancy(
                    vac_id, status="low_match",
                    match_reason=f"удалёнка только {', '.join(sorted(geo_lock))}",
                )
        return "terminal"
    best_key = None
    if ctx.textgen is not None:
        try:
            # Bound burst LLM calls to avoid 429s and unscored cards.
            async with _v1_scoring_sem:
                result = await asyncio.to_thread(
                    score_profiles, ctx.textgen.match_score, score_text, profiles)
            verdicts = {key: relocation_verdict(apply_text, profile_country(profile), relocation_ready_codes(profile, ctx.app.cfg)) for key, profile in profiles.items()}
            caps = {key: getattr(profile, 'agency_cap', None) for key, profile in profiles.items()}
            required = required_languages(apply_text)
            language_scores = cap_profiles(result.scores, required, profiles, cap)
            scores = apply_agency_cap(language_scores, agency, caps)
            scores = apply_relocation_penalty(scores, verdicts, getattr(ctx.app.cfg.general, 'relocation_penalty', 15))
            scores = apply_low_info_cap(scores, low_info, low_info_cap)
            best_key = best_key_from_scores(scores)
            gate_score = language_gate_score(
                result.scores, language_scores, result.best_score, scores[best_key]['score'],
            )
            verdict = verdicts[best_key]
            match_scores = json.dumps(scores, ensure_ascii=False)
            score, match_reason = scores[best_key]['score'], scores[best_key]['reason']
        except Exception:
            ctx.log.warning("[part_tg_monitor] не удалось оценить мэтч с CV", exc_info=True)
    resolved_username = None
    if ((score is None or gate_score >= ctx.app.cfg.tg_monitor.min_match_score)
            and origin_kind == "original" and msg is not None
            and _dedup(write=False) is not None):
        resolved_username = await _sender_username(ctx, msg, sender_id, sender_username)

    async with _delivery_lock:
        if not _row_pending():
            return 'terminal'
        checked = _dedup()
        if checked is None:
            return "terminal"
        apply_ids, statuses, hh_applied = checked
        if score is not None:
            if gate_score < ctx.app.cfg.tg_monitor.min_match_score:
                ctx.db.update_tg_vacancy(vac_id, match_score=score,
                                         match_reason=match_reason, match_scores=match_scores,
                                         status="low_match")
                return "terminal"
            ctx.db.update_tg_vacancy(vac_id, match_score=score, match_reason=match_reason,
                                     match_scores=match_scores)
            # Скоринг v2 в тени: только победитель и только вакансия, прошедшая порог (идёт в карточку).
            # На доставку/порог/выбор профиля не влияет.
            # Считается под локом доставки (в отличие от v1), поэтому ожидание LLM короче общего: `_V2_TIMEOUT`.
            # Вызов идёт в отдельном пуле v2; пул занят или таймаут → карточка уходит без v2.
            shadow = await with_v2(
                ctx, apply_text, scores, best_key, timeout=_V2_TIMEOUT, required=required,
            )
            if shadow is not scores:
                try:
                    ctx.db.update_tg_vacancy(vac_id, match_scores=json.dumps(shadow, ensure_ascii=False))
                    scores = shadow
                except Exception:
                    ctx.log.warning("[part_tg_monitor] не удалось сохранить оценку v2", exc_info=True)
            entry = v2_of(shadow) or {}
            llm_format = entry.get('work_format')
            llm_cut = office_format(apply_text, llm_format=llm_format, fmt='unclear') if llm_format else None
            if llm_cut and best_key not in format_accepting_profiles(eligible, llm_cut):
                ctx.db.update_tg_vacancy(vac_id, status='new', relevance='rejected', matched_keywords=OFFICE_CUT_REASON)
                ctx.log.info('[part_tg_monitor] пропуск %s (%s)', vac_id, OFFICE_CUT_REASON)
                return 'terminal'
        if resolved_username and resolved_username != sender_username:
            sender_username = resolved_username
            origin_label = sender_username
            ctx.db.update_tg_vacancy(vac_id, sender_username=sender_username)
        # Автор-юзер оригинального поста без цели отклика или с телефоном: поднимаем метод
        # до telegram, чтобы появилась кнопка. apply_url НЕ трогаем — он входит в ключ
        # контент-дедупа (tg_content_digested); аутрич берёт адресата
        # из sender_username, кнопка telegram — callback (url не нужен), _note — из contact.
        if (apply_method in ("none", "phone") and origin_kind == "original"
                and isinstance(sender_id, int) and sender_id > 0 and sender_username):
            if target_username(None, sender_username):
                apply_method = "telegram"
                ctx.db.update_tg_vacancy(vac_id, apply_method=apply_method)
        # Всё релевантное шлём В БОТА (как и HH-карточки), не в Избранное.
        # Бот не состоит в каналах, поэтому шлём текст + ссылку на оригинал.
        import html
        note = _note(source, matched, reason, contact, apply_method, apply_url)
        link = f"https://t.me/{source.lstrip('@')}/{mid}" if source.startswith("@") else ""
        # Дата/время публикации поста — жирной строкой в каждой карточке (и live, и догон):
        # при догоне видно, что вакансия не сегодняшняя; при live — что свежак.
        when = _fmt_published(published_dt, ctx.app.cfg.general.timezone)
        parts = []
        if part_info:
            number, total = part_info
            parts.append(f"📑 Вакансия {number} из {total} в подборке" if total
                         else f"📑 Из подборки (вакансия {number})")
        if retry:
            parts.append("🔁 Доставлено повторно (сбой при первой обработке)")
        if when:
            parts.append(when)
        # parse_mode=HTML -> чужой текст (note/link/вакансия) обязательно экранируем.
        # quote=False: в HTML-body экранируем только & < >; ' и " трогать нельзя — Telegram
        # HTML не парсит &#x27;, апострофы бы ломали карточку.
        parts.append(html.escape(note, quote=False))
        if score is not None:
            parts.extend(html.escape(line, quote=False) for line in
                         match_lines(scores, ctx_profiles(ctx), score, show_v2=True))
        if verdict == RELOC_ABROAD:
            parts.append(RELOCATION_BADGE)
        if agency == AGENCY:
            parts.append(AGENCY_BADGE)
        if low_info:
            parts.append(html.escape(LOW_INFO_BADGE, quote=False))
        for status in statuses:
            parts.append(html.escape(f"⚠️ На HH уже обработана как «{status}»", quote=False))
        label = "🔁 Исходный источник" if origin_kind == "forward" else "👤 Опубликовал"
        parts.append(html.escape(f"{label}: {origin_label}", quote=False))
        if apply_method == "none":
            parts.append(html.escape("⚠️ Способ отклика не распознан — проверьте пост вручную.", quote=False))
        if link:
            parts.append(html.escape(link, quote=False))
        parts.append("")
        parts.append(html.escape(text.strip(), quote=False))
        try:
            rows = []
            first_row = []
            try:
                first_row = _vacancy_button_row(apply_method, apply_url, vac_id, origin_kind, apply_ids, hh_applied)
                if first_row:
                    rows.append(first_row)
            except (ValueError, TypeError):
                ctx.log.warning("[tg_monitor] не удалось создать кнопку", exc_info=True)
            rows.append([InlineKeyboardButton(text="📌 Отложить", callback_data=f"tgdefer:{vac_id}"),
                         InlineKeyboardButton(text="👎 Не интересно", callback_data=f"tgskip:{vac_id}")])
            v2_row = v2_button_row("tg", vac_id, scores) if score is not None else []
            if v2_row:
                rows.append(v2_row)
            markup = InlineKeyboardMarkup(inline_keyboard=rows)
            try:
                await ctx.notifier.send("\n".join(parts), parse_mode="HTML", reply_markup=markup)
            except TelegramBadRequest:
                # markup всегда непустой (кнопка «не интересно» есть на каждой карточке) —
                # при сбое доставки с кнопкой повторяем без неё.
                ctx.log.warning("[tg_monitor] карточка с кнопкой не доставлена, повторяем без кнопки", exc_info=True)
                await ctx.notifier.send("\n".join(parts), parse_mode="HTML")
        except Exception:
            ctx.log.exception("[part_tg_monitor] не удалось отправить вакансию в бота")
            return "failed"
        try:
            for hh_id in hh_ids:
                ctx.db.mark_hh_delivered(hh_id)
            ctx.db.update_tg_vacancy(vac_id, status="digested")
        except Exception:
            _sent_ids.add(vac_id)
            ctx.log.warning("[tg_monitor] bookkeeping failed for sent vacancy %s", vac_id, exc_info=True)
        return "delivered"


def _published_iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


async def _retry_pending(ctx, now=None):
    """Retry durable TG rows without accessing Telethon."""
    try:
        now = now or datetime.now(UTC)
        cfg = ctx.app.cfg.tg_monitor
        interval = getattr(cfg, "retry_interval_minutes", 20)
        max_age = getattr(cfg, "retry_max_age_hours", 48)
        cap = getattr(cfg, "retry_max_attempts", 5)
        expired = 0
        processed = 0
        for candidate in ctx.db.tg_retry_candidates():
            row = dict(candidate)
            vac_id = row["id"]
            if vac_id in _inflight_ids:
                continue
            count = row["retry_count"] or 0
            try:
                if vac_id in _sent_ids:
                    async with _delivery_lock:
                        if vac_id in _inflight_ids:
                            continue
                        try:
                            ctx.db.update_tg_vacancy(vac_id, status="digested")
                            _sent_ids.discard(vac_id)
                        except Exception:
                            ctx.log.warning("[tg_retry] bookkeeping failed for %s", vac_id, exc_info=True)
                    continue
                decision = retry_decision(row["created_at"], row["retry_last_at"], count, now,
                                          interval_min=interval, max_age_h=max_age,
                                          max_attempts=cap)
                if decision == "wait":
                    continue
                if decision == "due":
                    if processed >= _RETRY_BATCH:
                        continue
                    processed += 1
                relevance, matched, reason = row["relevance"], row["matched_keywords"], ""
                if decision == "due" and relevance == "error":
                    relevance, matched, reason = await _classify(ctx, row["text"])
                async with _delivery_lock:
                    if vac_id in _inflight_ids:
                        continue
                    if vac_id in _sent_ids:
                        try:
                            ctx.db.update_tg_vacancy(vac_id, status="digested")
                            _sent_ids.discard(vac_id)
                        except Exception:
                            ctx.log.warning("[tg_retry] bookkeeping failed for %s", vac_id, exc_info=True)
                        continue
                    current = ctx.db.get_tg_vacancy(vac_id)
                    if (not current or current["status"] != "new"
                            or (current["retry_count"] or 0) != count
                            or current["relevance"] != row["relevance"]):
                        continue
                    if decision == "expire":
                        _retry_alert(ctx, row, "expire")
                        ctx.db.update_tg_vacancy(vac_id, status="failed")
                        expired += 1
                        continue
                    if decision == "cap":
                        _retry_cap(ctx, row, count)
                        continue
                    if relevance == "rejected":
                        ctx.db.update_tg_vacancy(vac_id, relevance=relevance, matched_keywords=matched)
                        continue
                    if relevance in ("relevant", "maybe"):
                        ctx.db.update_tg_vacancy(vac_id, relevance=relevance, matched_keywords=matched)
                        _inflight_ids.add(vac_id)
                    else:
                        _retry_failure(ctx, row, count, cap, now)
                        continue
                try:
                    published = datetime.fromisoformat(row["published_at"]) if row["published_at"] else None
                    # Digest headers are not stored, so retries have no context.
                    result = await _deliver_row(
                            ctx, vac_id, text=row["text"],
                            apply_text="\n".join(filter(None, (row["text"], row["apply_url"]))),
                            source=row["source_channel"], mid=row["message_id"], matched=matched,
                            reason=reason, contact=row["recruiter_contact"],
                            apply_method=row["apply_method"], apply_url=row["apply_url"],
                            sender_id=row["sender_id"], sender_username=row["sender_username"],
                            origin_kind=row["origin_kind"], origin_label=row["origin_label"],
                            published_dt=published, retry=True,
                            part_info=(row["part_no"], None) if row["part_no"] else None,
                            trust_relevance=bool(row["part_no"] and row["relevance"] in ("relevant", "maybe")))
                    if result == "failed":
                        async with _delivery_lock:
                            current = ctx.db.get_tg_vacancy(vac_id)
                            if (current and current["status"] == "new"
                                    and (current["retry_count"] or 0) == count):
                                _retry_failure(ctx, row, count, cap, now)
                finally:
                    _inflight_ids.discard(vac_id)
            except Exception:
                ctx.log.warning("[tg_retry] row %s failed", vac_id, exc_info=True)
                try:
                    async with _delivery_lock:
                        current = ctx.db.get_tg_vacancy(vac_id)
                        if (vac_id not in _inflight_ids and current and current["status"] == "new"
                                and (current["retry_count"] or 0) == count):
                            _retry_failure(ctx, row, count, cap, now)
                except Exception:
                    ctx.log.warning("[tg_retry] could not record failure for %s", vac_id, exc_info=True)
        if expired:
            ctx.log.warning("[tg_retry] expired %d vacancies", expired)
        alerts = json.loads(ctx.db.get_meta(_RETRY_ALERT_KEY) or "[]")
        if alerts:
            total = alerts[0].get("total", len(alerts))
            expired_total = alerts[0].get("expired_total", 0)
            capped_total = total - expired_total
            reasons = []
            if capped_total:
                reasons.append(f"{capped_total} — исчерпаны попытки")
            if expired_total:
                reasons.append(f"{expired_total} — устарели (старше {max_age} ч без доставки)")
            message = f"⚠️ {total} вакансий не обработаны: {', '.join(reasons)}"
            links = [f"https://t.me/{r['source'].lstrip('@')}/{r['mid']}"
                     for r in alerts if r["source"].startswith("@")][:10]
            try:
                await ctx.notifier.send("\n".join([message, *links]))
                ctx.db.set_meta(_RETRY_ALERT_KEY, "[]")
            except Exception:
                ctx.log.warning("[tg_retry] alert delivery failed", exc_info=True)
    except Exception:
        ctx.log.exception("[tg_retry] job failed")


def _retry_alert(ctx, row, reason):
    alerts = json.loads(ctx.db.get_meta(_RETRY_ALERT_KEY) or "[]")
    if not any(item["id"] == row["id"] for item in alerts) and (
            not alerts or alerts[0].get("last_id") != row["id"]):
        total = alerts[0].get("total", len(alerts)) + 1 if alerts else 1
        expired_total = alerts[0].get("expired_total", 0) if alerts else 0
        if len(alerts) < 50:
            alerts.append({"id": row["id"], "source": row["source_channel"],
                           "mid": row["message_id"], "reason": reason})
        alerts[0]["total"] = total
        alerts[0]["expired_total"] = expired_total + (reason == "expire")
        alerts[0]["last_id"] = row["id"]
        ctx.db.set_meta(_RETRY_ALERT_KEY, json.dumps(alerts, ensure_ascii=False))


def _retry_cap(ctx, row, count, **fields):
    _retry_alert(ctx, row, "cap")
    ctx.db.update_tg_vacancy(row["id"], status="failed", **fields)
    ctx.log.warning("[tg_retry] vacancy %s failed after %d attempts", row["id"], count)


def _retry_failure(ctx, row, count, cap, now):
    count += 1
    fields = {"retry_count": count, "retry_last_at": now.isoformat()}
    if count >= cap:
        _retry_cap(ctx, row, count, **fields)
    else:
        ctx.db.update_tg_vacancy(row["id"], **fields)


# Бэкфилл истории: догнать посты, вышедшие пока мониторинг был офлайн (стоп/сон/обрыв).
# Окно = фактический простой (от last_seen до now), с настраиваемым потолком. Безопасно
# перекрывать (tg_seen + дедуп по content_hash), поэтому досматриваем всегда, но ровно пропуск:
# даже 2-минутная пауза в прайм-тайм не теряет вакансию, а короткая — читает пару постов.
_LAST_SEEN_KEY = "tg_last_seen"   # kv-маркер: докуда посты точно обработаны


@dataclass
class _HealthState:
    consecutive_failures: int = 0
    outage_seq: int = 0
    reconnect_alerted: bool = False
    pulse_alerted: bool = False
    backfill_running: int = 0
    backfill_incomplete: bool = False
    backfill_failures: int = 0
    backfill_lock: asyncio.Lock | None = None
    backfill_task: asyncio.Task | None = None
    reconnect_task: asyncio.Task | None = None
    next_backfill_retry: datetime = field(default_factory=lambda: datetime.min.replace(tzinfo=UTC))
    last_pulse: datetime = field(default_factory=lambda: datetime.now(UTC))


async def _serialized_backfill(state, run):
    state.backfill_running += 1
    try:
        if state.backfill_lock is None:
            state.backfill_lock = asyncio.Lock()
        async with state.backfill_lock:
            await run()
    finally:
        state.backfill_running -= 1


def _backfill_result(ctx, state, complete):
    state.backfill_incomplete = not complete
    if complete:
        state.backfill_failures = 0
        state.next_backfill_retry = datetime.min.replace(tzinfo=UTC)
    else:
        state.backfill_failures += 1
        minutes = min(240, ctx.app.cfg.tg_monitor.retry_interval_minutes *
                      2 ** min(state.backfill_failures - 1, 8))
        state.next_backfill_retry = datetime.now(UTC) + timedelta(minutes=minutes)


def _flood_backfill_retry(ctx):
    return datetime.now(UTC) + timedelta(seconds=ctx.tg_flood_until - time.monotonic())


def _start_backfill(ctx, state, resume_backfill):
    if in_flood_backoff(ctx):
        state.backfill_incomplete = True
        state.next_backfill_retry = _flood_backfill_retry(ctx)
        ctx.log.info("[part_tg_monitor] backfill отложен до конца FloodWait")
        return
    if state.backfill_task is not None and not state.backfill_task.done():
        return
    task = state.backfill_task = asyncio.create_task(resume_backfill())

    def finished(done):
        if not done.cancelled():
            exc = done.exception()
            if exc is not None:
                ctx.log.warning("[part_tg_monitor] backfill failed: %s", exc, exc_info=exc)

    task.add_done_callback(finished)


async def _health_send(ctx, text):
    try:
        timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
        await call_with_timeout(ctx.notifier.send(text), timeout)
        return True
    except Exception:
        ctx.log.warning("[part_tg_monitor] health notification failed", exc_info=True)
        return False


async def _health_tick(ctx, client, resume_backfill, state):
    if not ctx.monitoring_active:
        return
    cfg = ctx.app.cfg.tg_monitor
    try:
        if client.is_connected():
            timeout = cfg.call_timeout_seconds
            await call_with_timeout(client.get_me(), timeout)
            state.last_pulse = datetime.now(UTC)
            if not state.backfill_running and not state.backfill_incomplete:
                _touch_last_seen(ctx)
            if state.backfill_incomplete and state.last_pulse >= state.next_backfill_retry:
                _start_backfill(ctx, state, resume_backfill)
            state.consecutive_failures = 0
            if state.reconnect_alerted and await _health_send(ctx, "✅ TG-монитор снова на связи."):
                state.reconnect_alerted = False
            return
        reason = "клиент отключён"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
    state.outage_seq += 1
    state.backfill_incomplete = True
    ctx.log.warning("[part_tg_monitor] health-check: пинг не прошёл (%s) — переподключаюсь", reason)

    async def reconnect():
        try:
            await client.disconnect()
        except Exception:
            ctx.log.debug("[part_tg_monitor] disconnect failed", exc_info=True)
        await client.connect()
        return await client.is_user_authorized()

    try:
        if state.reconnect_task is not None and not state.reconnect_task.done():
            raise RuntimeError("предыдущая попытка переподключения ещё висит")
        timeout = cfg.reconnect_timeout_seconds
        state.reconnect_task = asyncio.create_task(reconnect())
        authorized = await call_with_timeout(state.reconnect_task, timeout)
        if not authorized:
            reason = "сессия не авторизована — нужен `python -m part_tg_monitor.login`"
        else:
            state.consecutive_failures = 0
            state.last_pulse = datetime.now(UTC)
            _start_backfill(ctx, state, resume_backfill)
            if await _health_send(ctx, "🔄 Связь Telegram восстановлена, догоняю пропущенное."):
                state.reconnect_alerted = False
            return
    except TimeoutError:
        reason = f"timeout {cfg.reconnect_timeout_seconds:g}s"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
    ctx.log.warning("[part_tg_monitor] health-check reconnect failed: %s", reason)
    state.consecutive_failures += 1
    if state.consecutive_failures >= cfg.reconnect_alert_after_failures and not state.reconnect_alerted:
        state.reconnect_alerted = await _health_send(
            ctx, f"⚠️ TG-монитор не может переподключиться к Telegram ({reason}). "
                 "Повторяю попытку каждые 3 мин; напишу, когда связь вернётся.")


def _pulse_verdict(now, last_pulse, backfill_progress_age_s, threshold_min, alerted):
    kind = None
    if (now - last_pulse).total_seconds() > threshold_min * 60:
        kind = "connection"
    elif backfill_progress_age_s is not None and backfill_progress_age_s > threshold_min * 60:
        kind = "backfill_stuck"
    if kind and not alerted:
        return "alert", kind
    if not kind and alerted:
        return "recovered", None
    return None, None


async def _pulse_tick(ctx, state):
    now = datetime.now(UTC)
    if not ctx.monitoring_active:
        state.last_pulse = now
        state.pulse_alerted = False
        return
    if ctx.tg_client is None:
        state.pulse_alerted = False
        return
    progress = ctx.background_status.get("tg_backfill", {}).get("last_progress")
    age = time.monotonic() - progress if progress is not None and state.backfill_running else None
    threshold = ctx.app.cfg.tg_monitor.pulse_alert_minutes
    verdict, kind = _pulse_verdict(now, state.last_pulse, age, threshold, state.pulse_alerted)
    if verdict == "alert":
        if kind == "connection" and state.reconnect_alerted:
            return
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(ctx.app.cfg.general.timezone)
        except Exception:
            zone = UTC
        stamp = state.last_pulse.astimezone(zone).strftime("%H:%M")
        if kind == "connection":
            text = (f"⚠️ TG-монитор молчит {threshold} мин: связь с Telegram не подтверждается "
                    f"(последний пульс {stamp} по местному времени). Если не поднимется сам — перезапусти бота.")
        else:
            text = (f"⚠️ Догон истории TG не двигается {threshold} мин — похоже, завис. "
                    "Если не сдвинется — перезапусти бота.")
        if await _health_send(ctx, text):
            state.pulse_alerted = True
    elif verdict == "recovered" and await _health_send(ctx, "✅ TG-монитор снова на связи."):
        state.pulse_alerted = False


def _get_last_seen(ctx: AppContext):
    """Момент (UTC), до которого мониторинг точно видел все посты. None — маркера ещё нет."""
    from datetime import datetime
    raw = ctx.db.get_meta(_LAST_SEEN_KEY)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except Exception as e:
        ctx.log.warning("[part_tg_monitor] битый маркер last_seen %r: %s", raw, e)
        return None


def _touch_last_seen(ctx: AppContext, when: str | None = None) -> None:
    """Сдвинуть маркер «досмотрено до». when=None -> сейчас (heartbeat онлайн); бэкфилл
    передаёт момент НАЧАЛА скана (а не конца), чтобы посты, вышедшие во время скана, попали
    в следующее окно (дедуп по content_hash защитит от повтора)."""
    try:
        ctx.db.set_meta(_LAST_SEEN_KEY, when or utcnow_iso())
    except Exception as e:
        ctx.log.warning("[part_tg_monitor] не удалось записать last_seen: %s", e)


def _backfill_cutoff(now, last_seen, max_hours: int):
    """Нижняя граница окна досмотра = max(now-max_hours, last_seen).
    Привязка к last_seen не теряет посты даже при коротком простое в прайм-тайм,
    потолок max_hours не даёт читать бесконечность после долгого выключения."""
    from datetime import timedelta
    floor = now - timedelta(hours=max_hours)
    if last_seen is None or last_seen < floor:
        return floor
    return last_seen


def _fmt_gap(seconds: float) -> str:
    """Человеческая длительность окна досмотра для сообщения."""
    m = int(seconds // 60)
    if m < 1:
        return "меньше минуты"
    if m < 60:
        return f"~{m} мин"
    return f"~{seconds / 3600:.1f} ч"


async def _backfill(ctx: AppContext, client, digest, monitored: set[str],
                    entities: list) -> None:
    from datetime import datetime

    from core.background import mark_progress
    now = datetime.now(UTC)
    cfg = ctx.app.cfg.tg_monitor
    state = getattr(ctx, "tg_health", None)
    if in_flood_backoff(ctx):
        if state:
            state.backfill_incomplete = True
            state.next_backfill_retry = _flood_backfill_retry(ctx)
        ctx.log.warning("[part_tg_monitor] backfill отложен до конца FloodWait")
        return
    outage_seq = state.outage_seq if state else None
    last_seen = _get_last_seen(ctx)
    cutoff = _backfill_cutoff(now, last_seen, cfg.backfill_max_hours)
    gap_s = (now - cutoff).total_seconds()
    scanned = relevant = 0
    failed = saturated = 0
    capped = last_seen is not None and last_seen < now - timedelta(hours=cfg.backfill_max_hours)
    completed = True   # прошли ВСЕ каналы? если прервали (/stop) — маркер двигать нельзя
    for ent in entities:
        if in_flood_backoff(ctx):
            ctx.log.warning("[part_tg_monitor] backfill прерван до конца FloodWait")
            completed = False
            break
        mark_progress(ctx, "tg_backfill", "чтение истории каналов")
        if not ctx.monitoring_active:
            completed = False
            break
        try:
            async def collect(channel=ent):
                items = []
                async for msg in client.iter_messages(channel, limit=cfg.backfill_scan_limit):
                    items.append(msg)
                    if msg.date and msg.date < cutoff:
                        break
                return items

            timeout = cfg.call_timeout_seconds * ((cfg.backfill_scan_limit + 99) // 100)
            messages = await call_with_timeout(
                collect(), timeout)
            if (len(messages) == cfg.backfill_scan_limit
                    and all(msg.date and msg.date >= cutoff for msg in messages)):
                saturated += 1
            for msg in messages:
                mark_progress(ctx, "tg_backfill", "обработка постов")
                if not ctx.monitoring_active:
                    completed = False
                    break
                if msg.date and msg.date < cutoff:
                    break   # сообщения идут от новых к старым -> дальше только старее
                if not (msg.message or "").strip():
                    continue
                scanned += 1
                if await _process_message(ctx, client, digest, monitored, ent, msg,
                                          backfill=True):
                    relevant += 1
        except Exception as exc:
            secs = flood_seconds(exc)
            ctx.log.warning("[part_tg_monitor] бэкфилл: канал %s: %s", ent, type(exc).__name__)
            if secs is not None or isinstance(exc, (TimeoutError, OSError)):
                failed += 1
            if secs is not None:
                set_flood_backoff(ctx, secs)
                break
        if not completed:
            break   # прервали внутри канала — не идём на следующий
        await asyncio.sleep(1)   # лёгкая пауза между каналами (анти-флуд)
    # Маркер двигаем ТОЛЬКО при полном проходе и на НАЧАЛО скана (now снят до цикла):
    # прерванный бэкфилл не помечает недосмотренные каналы обработанными (иначе теряем посты).
    outage_during_backfill = state is not None and state.outage_seq != outage_seq
    if outage_during_backfill:
        completed = False
    if completed and not failed:
        _touch_last_seen(ctx, when=now.isoformat())
    if state:
        _backfill_result(ctx, state, completed and not failed)
        if outage_during_backfill and not in_flood_backoff(ctx):
            state.next_backfill_retry = datetime.now(UTC)
        if in_flood_backoff(ctx):
            state.next_backfill_retry = max(state.next_backfill_retry, _flood_backfill_retry(ctx))
    if capped or saturated or failed:
        ctx.log.warning("[part_tg_monitor] бэкфилл: окно ограничено=%s, насыщенных каналов=%d, ошибок=%d",
                        capped, saturated, failed)
    ctx.log.info("[part_tg_monitor] бэкфилл %s за %s: просмотрено %d, релевантных %d",
                 "завершён" if completed else "прерван", _fmt_gap(gap_s), scanned, relevant)
    try:
        ctx.db.log("tg_monitor", "backfill_done", result="ok" if completed and not failed else "partial",
                   detail=f"gap_s={int(gap_s)} scanned={scanned} rel={relevant}")  # лог-событие (история/диагностика)
    except Exception:
        pass
    if not completed:
        return   # прерванный досмотр не рапортуем итогом — продолжит при следующем /resume
    try:
        if failed:
            text = f"⚠️ История просмотрена не полностью: ошибок каналов — {failed}, просмотрено постов — {scanned}."
        elif scanned == 0:
            text = f"🕓 За паузу ({_fmt_gap(gap_s)}) новых постов в каналах не было."
        else:
            text = (f"🕓 История досмотрена за {_fmt_gap(gap_s)}: просмотрел {scanned}, "
                    f"релевантных — {relevant}. Дальше ловлю новые онлайн.")
        if capped:
            text += f"\n⚠️ Простой длиннее окна догона ({cfg.backfill_max_hours} ч) — более ранние посты не просмотрены."
        if saturated:
            text += f"\n⚠️ В {saturated} канал(ах) постов больше лимита ({cfg.backfill_scan_limit}) — часть могла не попасть."
        timeout = cfg.call_timeout_seconds
        await call_with_timeout(ctx.notifier.send(text), timeout)
    except Exception:
        pass


async def _classify(ctx: AppContext, text: str) -> tuple[str, str, str]:
    """-> (relevance, matched_str, reason). relevance: relevant/rejected/maybe."""
    f = ctx.app.cfg.tg_monitor.filter
    profiles = ctx_profiles(ctx) or {"default": getattr(ctx.app, "profile", None)}
    gate = profile_keyword_gate(text, profiles, f.stop_words, f.negation)
    matched_str = ", ".join(gate.matched)

    # стоп-слово — всегда финальный отказ
    if gate.stop_word:
        return "rejected", matched_str, gate.reason

    keyword_passed = gate.passed
    reason = gate.reason
    if reason == NO_PROFILE_KEYWORDS_REASON:
        reason = TG_NO_KEYWORDS_REASON

    candidate_profiles = gate_eligible_profiles(text, profiles, f.stop_words,
                                                 llm_without_keywords=f.use_llm and not f.llm_on_keyword_match_only,
                                                 negation=f.negation)
    cut_format = office_format(text)
    if cut_format and candidate_profiles and not format_accepting_profiles(candidate_profiles, cut_format):
        return "rejected", matched_str, OFFICE_CUT_REASON

    run_llm = f.use_llm and (keyword_passed or not f.llm_on_keyword_match_only)

    if not run_llm:
        return ("relevant" if keyword_passed else "rejected"), matched_str, reason

    if not candidate_profiles:
        return "rejected", matched_str, reason

    if ctx.textgen is None:
        # LLM хотели, но ключа нет: прошедшие по ключам помечаем maybe (не теряем)
        return ("maybe" if keyword_passed else "rejected"), matched_str, "LLM недоступен (нет ключа)"

    # LLM с одной повторной попыткой. При устойчивом сбое — status 'error'
    # (НЕ пересылаем, чтобы не мусорить в дайджест непрофильтрованным).
    failed = False
    llm_reason = reason
    for profile in candidate_profiles.values():
        for attempt in (1, 2):
            try:
                rel, llm_reason = await asyncio.to_thread(ctx.textgen.relevance, text, profile)
                if rel is None:
                    raise ValueError('unknown relevance verdict')
                if rel:
                    return "relevant", matched_str, llm_reason
                break
            except Exception as e:
                ctx.log.warning("[part_tg_monitor] LLM relevance сбой (попытка %d): %s", attempt, e)
                if attempt == 1:
                    await asyncio.sleep(3)
                else:
                    failed = True
    if failed:
        return "error", matched_str, "LLM недоступен — вакансия не переслана"
    return "rejected", matched_str, llm_reason


# --------------------------- вспомогательное ---------------------------
def _local_digest_target(ref: str, by_username: dict):
    """Saved Messages needs no username resolution, even during FloodWait."""
    normalized = ref.strip().lower()
    if normalized in {"me", "self"}:
        return InputPeerSelf()
    return by_username.get(normalized.lstrip("@"))


async def _resolve(client: TelegramClient, ref: str, ctx: AppContext):
    try:
        r = ref.strip()
        if r.lower() in ("me", "self"):
            return await client.get_me()  # «Избранное» (Saved Messages)
        target = int(r) if r.lstrip("-").isdigit() else r
        return await resolve_entity(ctx, client, target, SRC_MONITOR_POOL)
    except ResolveDeferred as e:
        ctx.log.info("[part_tg_monitor] резолв %r отложен гейтом (%s)", ref, e.reason)
        return None
    except Exception as e:
        secs = flood_seconds(e)
        if secs is not None:
            # resolve-FloodWait: общий бэкофф (резолв/подписки на паузе), канал НЕ «плохой» (класс B)
            set_flood_backoff(ctx, secs)
            ctx.log.warning("[part_tg_monitor] резолв %r упёрся в FloodWait %ss — ставлю бэкофф",
                            ref, secs)
        else:
            ctx.log.warning("[part_tg_monitor] не удалось резолвить %r: %s", ref, e)
        return None


def _iter_active_usernames(entity):
    """Активные collectible-юзернеймы (Fragment) из entity.usernames, в порядке объявления.
    Неактивные (reserved) пропускаем. Общий источник для индекса диалогов и _entity_username."""
    for item in (getattr(entity, "usernames", None) or []):
        if not getattr(item, "active", True):
            continue
        un = getattr(item, "username", None)
        if un:
            yield str(un)


class _DialogsIndex(dict):
    def __init__(self):
        super().__init__()
        self.dialog_ids = set()
        self.entities_by_id = {}
        self.observation_seq = None


def _index_dialogs_by_username(dialogs) -> dict:
    """username (lower, без @) -> entity из уже загруженных диалогов. Чистая функция.
    get_dialogs() — один вызов (messages.getDialogs), НЕ ResolveUsername: берём entity
    подписанных каналов отсюда вместо пачки get_entity на старте (корень флудов, B29)."""
    out = _DialogsIndex()
    for d in (dialogs or []):
        ent = getattr(d, "entity", None)
        if ent is None:
            continue
        entity_id = getattr(ent, 'id', None) or getattr(ent, 'channel_id', None)
        if entity_id is not None:
            out.dialog_ids.add(entity_id)
            out.entities_by_id[entity_id] = ent
        uname = getattr(ent, "username", None)
        if uname:
            out[str(uname).lower()] = ent
        for un in _iter_active_usernames(ent):   # доп. (collectible) usernames
            out[un.lower()] = ent
    return out


def _match_channels(channels, by_username: dict):
    """Сопоставить каналы конфига с индексом диалогов по нормализованному username.
    -> (entities: list[entity подписанных], missing: list[handle не найденных]). Чистая функция."""
    entities, missing = [], []
    for ch in channels:
        ent = by_username.get(ch.lstrip("@").lower())
        if ent is not None:
            entities.append(ent)
        else:
            missing.append(ch)
    return entities, missing


def _plan_startup_resolves(missing, cap: int) -> list:
    """Сколько НЕ-из-диалогов каналов резолвить на старте: не более cap (анти-флуд). Чистая."""
    return list(missing[:max(0, cap)])


def _chat_key(chat) -> str:
    uname = getattr(chat, "username", None)
    return f"@{uname}" if uname else str(getattr(chat, "id", "unknown"))


def _entity_username(entity) -> str | None:
    username = getattr(entity, "username", None) if entity is not None else None
    if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
        return f"@{username}"
    for un in _iter_active_usernames(entity):
        if re.fullmatch(r"[A-Za-z0-9_]{1,32}", un):
            return f"@{un}"
    return None


async def _sender_username(ctx, msg, sender_id, username):
    """Resolve a direct user after precheck, serializing the budget and network call."""
    if username:
        return username
    sender = getattr(msg, "sender", None)
    peer = getattr(msg, "from_id", None)
    if not isinstance(sender_id, int) or sender_id <= 0:
        return None
    if not (isinstance(sender, User) or (sender is None and isinstance(peer, PeerUser))):
        return None
    if isinstance(sender, User) and sender.id != sender_id:
        return None
    if peer is not None and not isinstance(peer, PeerUser):
        return None
    if isinstance(peer, PeerUser) and peer.user_id != sender_id:
        return None
    try:   # дешёвые проверки (кэш, маркер сбоя, бэкофф, под-бюджет) — ДО общего замка: попадание в кэш не ждёт чужих резолвов
        done, value, plan = _sender_plan(ctx, sender_id)
    except Exception as exc:
        ctx.log.warning("[part_tg_monitor] не удалось получить username отправителя %s: %s", sender_id, exc)
        return None
    if done:
        return value
    async with gate_of(ctx).session(ctx, SRC_MONITOR_SENDER) as slot:
        fail_key = None
        resolving = False
        try:
            # Замок взят только ради реального сетевого резолва; пока ждали, мог дорезолвить параллельный вызов — перепроверка.
            done, value, plan = _sender_plan(ctx, sender_id)
            if done:
                return value
            client, key, fail_key, budget_key, used = plan
            # Reserve before the call, including failed attempts; the shared resolve gate serializes it.
            ctx.db.set_meta(budget_key, str(used + 1))
            resolving = True
            try:
                ent = await slot.get_entity(client, sender_id)
            except ResolveDeferred as deferred:
                # Gate refused before any network call (flood backoff / global budget): not a verdict, refund.
                ctx.db.set_meta(budget_key, str(used))
                ctx.log.info("[part_tg_monitor] resolve of sender %s deferred by gate (%s)", sender_id, deferred.reason)
                return None
            if not isinstance(ent, User) or ent.id != sender_id:
                raise ValueError("sender resolve returned a different entity")
            resolving = False
            username = _entity_username(ent)
            ctx.db.set_meta(key, username or "<no username>")
            return username
        except Exception as exc:
            secs = flood_seconds(exc)
            if secs is not None:
                set_flood_backoff(ctx, secs)
            elif resolving and fail_key is not None:
                try:
                    ctx.db.set_meta(fail_key, "1")
                except Exception:
                    ctx.log.warning("[part_tg_monitor] не удалось сохранить маркер ошибки резолва", exc_info=True)
            ctx.log.warning("[part_tg_monitor] не удалось получить username отправителя %s: %s",
                            sender_id, exc)
            return None


def _sender_plan(ctx, sender_id):
    """Чистая по сети проверка перед резолвом автора: (done, value, plan). done=True — ответ готов (кэш/запрет/бэкофф/бюджет),
    иначе plan=(client, cache_key, fail_key, budget_key, used) для резолва."""
    key = f"tg_user_uname:{sender_id}"
    cached = ctx.db.get_meta(key)
    if cached is not None:
        return True, (cached if cached.startswith("@") else None), None
    client = getattr(ctx, "tg_client", None)
    if client is None or in_flood_backoff(ctx):
        return True, None, None
    from core.timeutils import local_day_start_utc
    day = local_day_start_utc(ctx.app.cfg)
    fail_key = f"tg_user_uname_fail:{sender_id}:{day}"
    if ctx.db.get_meta(fail_key) is not None:
        return True, None, None
    budget_key = f"tg_sender_resolves:{day}"
    used = int(ctx.db.get_meta(budget_key) or 0)
    if used >= ctx.app.cfg.tg_monitor.sender_resolve_daily_cap:
        return True, None, None
    return False, None, (client, key, fail_key, budget_key, used)


def _entity_label(entity) -> str | None:
    """Use only information already present in the message; never resolve usernames."""
    if entity is None:
        return None
    username = _entity_username(entity)
    if username:
        return username
    name = getattr(entity, "title", None) or " ".join(
        str(part) for part in (getattr(entity, "first_name", None),
                               getattr(entity, "last_name", None)) if part)
    return " ".join(str(name).split())[:150] or None


def _message_origin(msg) -> tuple[int | None, str | None, str, str]:
    """Identify the sender and the original forward source using cached message data."""
    sender = getattr(msg, "sender", None)
    sender_id = getattr(msg, "sender_id", None)
    sender_id = sender_id if isinstance(sender_id, int) else None
    sender_label = _entity_label(sender)
    sender_username = _entity_username(sender)
    forward = getattr(msg, "forward", None)
    if forward is None and getattr(msg, "fwd_from", None) is None:
        return sender_id, sender_username, "original", sender_label or "неизвестен"

    header = forward or getattr(msg, "fwd_from", None)
    source_chat = _entity_label(getattr(header, "chat", None))
    source = source_chat or _entity_label(getattr(header, "sender", None))
    if not source:
        name = getattr(header, "from_name", None)
        source = " ".join(str(name).split())[:150] if name else None
    source = source or "скрыт или недоступен"
    post_id = getattr(header, "channel_post", None)
    channel_username = _entity_username(getattr(header, "chat", None))
    if channel_username and isinstance(post_id, int) and post_id > 0:
        source += f" — https://t.me/{channel_username[1:]}/{post_id}"
    return sender_id, sender_username, "forward", source


def _entity_links(msg) -> list[tuple[int, int, str]]:
    """Гиперссылки с координатами Telegram в UTF-16."""
    out = []
    for ent in (getattr(msg, "entities", None) or []):
        if isinstance(ent, MessageEntityTextUrl) and ent.url:
            out.append((ent.offset, ent.length, ent.url))
    return out


def _entity_urls(msg) -> list[str]:
    """URL, спрятанные за гиперссылками (MessageEntityTextUrl)."""
    return [url for _, _, url in _entity_links(msg)]


_APPLY_LABEL = {
    "telegram": "📨 отклик: Telegram",
    "email": "✉️ отклик: email",
    "hh": "🟥 отклик: HH",
    "linkedin": "💼 отклик: LinkedIn",
    "site": "🌐 отклик: сайт",
    "phone": "📞 телефон",
    "none": "отклик: не указан",
}


def _fmt_published(dt, tzname: str) -> str:
    """Жирная (HTML) строка «когда опубликован пост» для карточки. dt=None -> ''.
    Переводим из UTC (msg.date) в локальную TZ проекта."""
    if not dt:
        return ""
    import html
    import logging
    try:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo(tzname))
    except Exception as e:
        logging.getLogger("jobbot").warning(
            "[part_tg_monitor] TZ %r не зарезолвилась, дата в UTC: %s", tzname, e)
    return f"📅 <b>Опубликовано: {html.escape(dt.strftime('%d.%m.%Y, %H:%M'), quote=False)}</b>"


def _note(source: str, matched: str, reason: str, contact: str | None,
          apply_method: str = "none", apply_url: str | None = None) -> str:
    bits = [f"🔎 {source}"]
    if matched:
        bits.append(f"ключи: {matched}")
    if reason:
        bits.append(reason)
    label = _APPLY_LABEL.get(apply_method, "отклик: ?")
    target = contact if apply_method == "telegram" else apply_url
    bits.append(label + (f" → {target}" if target else ""))
    return " | ".join(bits)
