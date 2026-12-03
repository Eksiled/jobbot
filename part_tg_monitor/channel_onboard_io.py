"""Telegram I/O for the paced channel onboarding queue."""
from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from core.background import background_sleep, call_with_timeout, mark_progress
from core.config import add_removed_channel, append_extra_channel
from core.db import utcnow_iso
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.resolve_gate import SRC_ONBOARD, ResolveDeferred, can_resolve, resolve_entity
from core.scoring import gate_profiles
from core.timeutils import local_day_start_utc
from part_tg_monitor.channel_onboard import (
    JoinOutcome,
    JoinResult,
    cached_pull,
    completion_text,
    counts_as_join_attempt,
    detect_manual_unsubscribes,
    expired_request_fields,
    final_catch_up,
    join_step,
    may_activate,
    may_process,
    next_onboard_action,
    next_tick_seconds,
    pull_pause,
    silent_pull_rows,
)
from part_tg_monitor.tg_cancel import reconnect_cancel_as_network

_PERMANENT = {'ChannelPrivateError', 'UsernameNotOccupiedError', 'UsernameInvalidError',
              'ChannelInvalidError'}


def _existing_profiles(ctx, profile_key=None):
    from part_tg_monitor.filtering import union_keywords
    profiles = getattr(ctx.app, 'profiles', None) or {
        profile_key or 'default': getattr(ctx.app, 'profile', None)}
    return union_keywords({key: value for key, value in profiles.items() if value is not None})


def _save_existing(ctx, state):
    from part_tg_monitor.channel_onboard import EXISTING_SUBS_KEY
    ctx.db.set_meta(EXISTING_SUBS_KEY, json.dumps(state, ensure_ascii=False))


async def enqueue_existing_subscriptions(ctx, profile_key) -> bool:
    from part_tg_monitor.channel_onboard import (
        EXISTING_SUBS_KEY,
        existing_enqueue,
        parse_existing_state,
    )

    def enqueue():
        state = parse_existing_state(ctx.db.get_meta(EXISTING_SUBS_KEY))
        changed = existing_enqueue(state, profile_key)
        if changed:
            _save_existing(ctx, state)
        return changed

    if ctx.tg_onboard_lock is None:
        return enqueue()
    async with ctx.tg_onboard_lock:
        return enqueue()


async def start_existing_subscriptions(ctx, client, index_dialogs, profile_key):
    from core.config import removed_channels
    from core.direction import profile_direction
    from part_tg_monitor.channel_onboard import (
        EXISTING_SUBS_KEY,
        existing_channels,
        existing_report_text,
        existing_words_match,
        normalize,
        parse_existing_state,
    )

    async with ctx.tg_onboard_lock:
        state = parse_existing_state(ctx.db.get_meta(EXISTING_SUBS_KEY))
        if profile_key not in state['pending']:
            return None
        def defer():
            if profile_key not in state['pending']:
                state['pending'].append(profile_key)
            _save_existing(ctx, state)
            return None

        if not ctx.monitoring_active or in_flood_backoff(ctx):
            return defer()
        try:
            dialogs = await dialogs_index(ctx, client, index_dialogs)
        except Exception as exc:
            if flood_seconds(exc) is not None:
                return defer()
            raise
        state['pending'] = [key for key in state['pending'] if key != profile_key]
        state['pending_fail'].pop(profile_key, None)
        profiles = getattr(ctx.app, 'profiles', None) or {}
        profile = profiles.get(profile_key) if profiles else getattr(ctx.app, 'profile', None)
        direction = profile_direction(profile) if profile is not None else None
        excluded = list(ctx.app.cfg.tg_monitor.channels) + list(removed_channels())
        excluded += [row['username'] for row in ctx.db.onboard_list()]
        excluded += [name for name, verdict in state['done'].items() if verdict != 'gave_up']
        excluded += [item['username'] for item in state['queue']]
        words = _existing_profiles(ctx, profile_key)
        added, queued = [], 0
        for entity in existing_channels(dialogs.values(), excluded):
            name = normalize(entity.username)
            row = ctx.db.existing_catalog_row(name)
            if row is not None and row['purpose'] is not None:
                if (row['purpose'] == 'vacancies' and row['kind'] == 'channel'
                        and row['status'] != 'rejected'
                        and (row['spam_share'] is None or row['spam_share'] < ctx.app.cfg.onboard.spam_cutoff)):
                    if ctx.db.onboard_insert_existing(name, entity.id, entity.access_hash, row['quality_score']):
                        ctx.tg_onboard_listen(name, entity)
                        added.append(name)
                        state['done'].pop(name, None)
                continue
            if row is not None and row['status'] == 'rejected':
                continue
            title = getattr(entity, 'title', '') or ''
            stage = 'read' if existing_words_match(title, ctx.app.cfg.onboard.existing_job_words, words) else 'about'
            state['queue'].append(dict(username=name, peer_id=entity.id, access_hash=entity.access_hash,
                                       title=title, stage=stage, attempts=0, direction=direction))
            state['done'].pop(name, None)
            state['reported'] = [n for n in state['reported'] if n != name]
            state['listened'] = [n for n in state['listened'] if n != name]
            queued += 1
        if queued:
            state['notify'] = True
        _save_existing(ctx, state)
        return existing_report_text(added, queued)


def telethon_post_dict(message, username):
    text = getattr(message, 'message', None) or ''
    date = getattr(message, 'date', None)
    links = []
    for entity in getattr(message, 'entities', None) or []:
        url = getattr(entity, 'url', None)
        if url:
            # Telegram offsets count UTF-16 code units.
            raw = text.encode('utf-16-le')
            start = getattr(entity, 'offset', 0) * 2
            end = start + getattr(entity, 'length', 0) * 2
            links.append({'url': url, 'text': raw[start:end].decode('utf-16-le', errors='replace')})
    buttons = [{'url': button.url} for row in getattr(message, 'buttons', None) or []
               for button in row if getattr(button, 'url', None)]
    return {'text': text, 'id': f'{username}/{message.id}',
            'date': int(date.timestamp()) if date else None, 'links': links, 'buttons': buttons}


async def existing_subs_once(ctx, client, index_dialogs):
    from telethon.tl.functions.channels import GetFullChannelRequest
    from telethon.tl.types import InputChannel, InputPeerChannel

    from core.catalog import job_rate
    from core.catalog_labels import liveness
    from core.config import removed_channels
    from core.timeutils import local_day_bounds_utc
    from part_tg_monitor.channel_onboard import (
        EXISTING_SUBS_KEY,
        existing_finish,
        existing_pending_due,
        existing_pending_next_at,
        existing_retry,
        existing_summary_text,
        existing_verdict,
        existing_words_match,
        normalize,
        parse_existing_state,
    )
    from part_tg_monitor.post_search import ad_share

    if not ctx.monitoring_active or in_flood_backoff(ctx):
        return False
    state = parse_existing_state(ctx.db.get_meta(EXISTING_SUBS_KEY))
    now = datetime.now(UTC)
    key = next((key for key in state['pending']
                if existing_pending_due(state['pending_fail'].get(key), now)), None)
    if key is not None:
        try:
            report = await start_existing_subscriptions(ctx, client, index_dialogs, key)
        except Exception:
            ctx.log.warning('[tg_existing_subs] pending start failed', exc_info=True)
            dropped = False
            async with ctx.tg_onboard_lock:
                state = parse_existing_state(ctx.db.get_meta(EXISTING_SUBS_KEY))
                if key in state['pending']:
                    cfg = ctx.app.cfg.onboard
                    attempts = state['pending_fail'].get(key, {}).get('attempts', 0) + 1
                    state['pending'].remove(key)
                    if attempts >= cfg.existing_pending_max_attempts:
                        state['pending_fail'].pop(key, None)
                        dropped = True
                        ctx.log.warning('[tg_existing_subs] gave up pending start for %s', key)
                    else:
                        state['pending'].append(key)
                        next_at = existing_pending_next_at(datetime.now(UTC), attempts, cfg.tick_minutes,
                                                           cfg.existing_pending_backoff_max_minutes)
                        state['pending_fail'][key] = {'attempts': attempts, 'next_at': next_at.isoformat()}
                    _save_existing(ctx, state)
            if dropped:
                try:
                    await ctx.notifier.send(
                        'Проверить твои подписки не получилось — несколько попыток подряд упали, подробности в логе.')
                except Exception:
                    ctx.log.warning('[tg_existing_subs] pending failure notification failed', exc_info=True)
        else:
            state = parse_existing_state(ctx.db.get_meta(EXISTING_SUBS_KEY))
            if report is not None and key not in state['pending']:
                try:
                    await ctx.notifier.send(report)
                except Exception:
                    ctx.log.warning('[tg_existing_subs] pending report failed', exc_info=True)
            return True

    async with ctx.tg_onboard_lock:
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            return False
        state = parse_existing_state(ctx.db.get_meta(EXISTING_SUBS_KEY))
        if not state['queue']:
            if state['notify']:
                try:
                    await ctx.notifier.send(existing_summary_text(state))
                except Exception:
                    ctx.log.warning('[tg_existing_subs] summary failed', exc_info=True)
                else:
                    state['notify'] = False
                    state['reported'] = sorted(set(state['reported']) | set(state['listened'])
                                               | set(state['done']))
                    _save_existing(ctx, state)
            return False
        item = state['queue'][0]
        name = item['username']
        cfg = ctx.app.cfg.onboard
        day = local_day_bounds_utc(ctx.app.cfg)[2]
        if state['day'] != day:
            state['day'], state['checked'] = day, []
        if name not in state['checked']:
            if len(state['checked']) >= cfg.existing_daily_cap:
                _save_existing(ctx, state)
                return False
            state['checked'].append(name)
            _save_existing(ctx, state)
        try:
            timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
            if item['stage'] == 'about':
                with reconnect_cancel_as_network():
                    full = await call_with_timeout(client(
                        GetFullChannelRequest(InputChannel(item['peer_id'], item['access_hash']))), timeout)
                about = getattr(full.full_chat, 'about', '') or ''
                if existing_words_match(item['title'] + ' ' + about, cfg.existing_job_words,
                                        _existing_profiles(ctx)):
                    item['stage'] = 'read'
                else:
                    existing_finish(state, 'no_words')
            else:
                with reconnect_cancel_as_network():
                    messages = await call_with_timeout(client.get_messages(
                        InputPeerChannel(item['peer_id'], item['access_hash']),
                        limit=cfg.existing_read_posts), timeout)
                posts = [telethon_post_dict(m, name) for m in messages]
                posts = [p for p in posts if p['text'].strip() or p['links'] or p['buttons']]
                now = datetime.now(UTC)
                verdict = existing_verdict(posts, now=now, min_posts=cfg.existing_min_posts,
                    min_job_share=cfg.direction_min_job_share, spam_cutoff=cfg.spam_cutoff,
                    aggregator_streak=cfg.aggregator_streak, employer_hosts=cfg.aggregator_link_hosts,
                    allow_channels=cfg.aggregator_allow_channels, username=name,
                    active_days=cfg.liveness_active_days, recent_days=cfg.liveness_recent_days)
                if verdict == 'ok':
                    entity = (await dialogs_index(ctx, client, index_dialogs)).get(name)
                    removed = removed_channels()
                    if entity is None:
                        existing_finish(state, 'not_member')
                        _save_existing(ctx, state)
                        return True
                    if (name in {normalize(n) for n in removed}
                            or name in {normalize(row['username']) for row in ctx.db.onboard_list()}):
                        existing_finish(state, 'known')
                        _save_existing(ctx, state)
                        return True
                    text_posts = [p for p in posts if p['text'].strip()]
                    rate = job_rate([p['text'] for p in text_posts])
                    dates = [p['date'] for p in posts if p['date'] is not None]
                    last = datetime.fromtimestamp(max(dates), UTC).isoformat() if dates else None
                    fields = dict(channel_id=str(item['peer_id']), title=item['title'], posts_seen=len(text_posts),
                                  job_posts=round(rate * len(text_posts)), job_rate=rate,
                                  spam_share=ad_share(text_posts), last_post_ts=last)
                    ctx.db.insert_hashtag_catalog_channel(name, source='tg_existing', **fields)
                    ctx.db.label_existing_catalog(name, **fields,
                        direction=item.get('direction'), liveness=liveness(
                            dates, None, now=now,
                            active_days=cfg.liveness_active_days, recent_days=cfg.liveness_recent_days))
                    row = ctx.db.existing_catalog_row(name)
                    if row is None or row['status'] == 'rejected' or row['purpose'] != 'vacancies':
                        verdict = 'catalog_rejected'
                    elif ctx.db.onboard_insert_existing(name, entity.id, entity.access_hash):
                        ctx.tg_onboard_listen(name, entity)
                        state['listened'].append(name)
                    else:
                        verdict = 'known'
                existing_finish(state, verdict)
        except Exception as exc:
            if _error(ctx, exc) is None:
                if type(exc).__name__ in ('ChannelPrivateError', 'ChannelInvalidError'):
                    existing_finish(state, 'unavailable')
                else:
                    if existing_retry(state, cfg.existing_max_attempts):
                        ctx.log.warning('[tg_existing_subs] gave up @%s', name)
        _save_existing(ctx, state)
        return True


async def existing_subs_loop(ctx, client, index_dialogs):
    while True:
        mark_progress(ctx, 'tg_existing_subs', 'проверка подписок')
        worked = await existing_subs_once(ctx, client, index_dialogs)
        cfg = ctx.app.cfg.onboard
        delay = random.uniform(*cfg.existing_delay_seconds) if worked else cfg.tick_minutes * 60
        await background_sleep(ctx, 'tg_existing_subs', delay)


async def reconcile_manual_unsubscribes(ctx, dialogs, remove):
    rows = ctx.db.onboard_list(status='active', mode='push')
    if not rows:
        return True, set()
    dialog_ids = getattr(dialogs, 'dialog_ids', None)
    if dialog_ids is None:
        dialog_ids = {getattr(entity, 'id', None) or getattr(entity, 'channel_id', None)
                      for entity in dialogs.values()}
    observation_seq = getattr(dialogs, 'observation_seq', None)
    if observation_seq is None:
        ctx.log.warning('[tg_onboard] у списка диалогов нет метки нового получения')
        return False, set()
    gone, suspicious = detect_manual_unsubscribes(rows, dialogs, dialog_ids=dialog_ids)
    if suspicious:
        ctx.log.warning('[tg_onboard] список диалогов выглядит неполным')
        await ctx.notifier.send('Список диалогов выглядит неполным — ручные отписки не проверял')
        return False, set()
    removed = []
    completed = True
    missing = set(gone)
    for row in rows:
        if row['username'] not in missing and row['missing_in_dialogs']:
            ctx.db.onboard_mark(row['username'], missing_in_dialogs=0, missing_observed_at=None)
    for name in gone:
        try:
            row = next(item for item in rows if item['username'] == name)
            marker = row['missing_observed_at'] or ''
            if not row['missing_in_dialogs'] or not marker.startswith('seq:'):
                strike_seq = ctx.db.next_onboard_observation()
                ctx.db.onboard_mark(name, missing_in_dialogs=1,
                                    missing_observed_at=f'seq:{strike_seq}')
            elif not marker[4:].isdigit() or observation_seq <= int(marker[4:]):
                completed = False
            else:
                with reconnect_cancel_as_network():
                    was_removed = await remove(name)
                if was_removed:
                    removed.append(name)
                else:
                    completed = False
        except Exception:
            completed = False
            ctx.log.warning('[tg_onboard] не удалось убрать @%s', name, exc_info=True)
    if removed:
        names = ', '.join('@' + name for name in removed)
        await ctx.notifier.send(f'Заметил, что ты отписался от: {names} — '
                                'убрал их из прослушки (вернуть: убери строки из '
                                'data/removed_channels.txt).')
    return completed, missing


async def check_manual_unsubscribes(ctx, client, index_dialogs):
    async with ctx.tg_onboard_lock:
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            return False
        if not ctx.db.onboard_list(status='active', mode='push'):
            return False
        try:
            with reconnect_cancel_as_network():
                invalidate_dialogs(ctx)
                dialogs = await dialogs_index(ctx, client, index_dialogs)
                async def remove(name):
                    return await ctx.tg_unlisten_channel(name, False, last_error='owner_unsubscribed')
                completed, _ = await reconcile_manual_unsubscribes(ctx, dialogs, remove)
                if not completed:
                    invalidate_dialogs(ctx)
                return completed
        except Exception:
            invalidate_dialogs(ctx)
            ctx.log.warning('[tg_onboard] не удалось проверить ручные отписки', exc_info=True)
            return False


async def maybe_check_manual_unsubscribes(ctx, client, index_dialogs):
    now = time.monotonic()
    last = getattr(ctx, 'tg_unsubscribe_checked_at', None)
    if (not ctx.monitoring_active or in_flood_backoff(ctx)
            or (last is not None and now - last < 6 * 3600)):
        return False
    if await check_manual_unsubscribes(ctx, client, index_dialogs):
        ctx.tg_unsubscribe_checked_at = time.monotonic()
        return True
    return False


def invalidate_dialogs(ctx):
    ctx.tg_dialogs_cache = None
    ctx.tg_dialogs_cached_at = 0.0


async def dialogs_index(ctx, client, index_dialogs):
    cached = getattr(ctx, 'tg_dialogs_cache', None)
    if cached is not None and time.monotonic() - ctx.tg_dialogs_cached_at < 120:
        return cached
    try:
        fetch_sequence = ctx.db.next_onboard_observation()
        with reconnect_cancel_as_network():
            raw_dialogs = await call_with_timeout(
                client.get_dialogs(), ctx.app.cfg.tg_monitor.call_timeout_seconds)
            result = index_dialogs(raw_dialogs)
        if hasattr(result, 'observation_seq'):
            result.observation_seq = fetch_sequence
    except Exception as exc:
        _error(ctx, exc)
        raise
    if len(raw_dialogs or ()):  # пустой снимок = сбой/обрыв связи, не вердикт: не кэшируем, следующий вызов повторит
        ctx.tg_dialogs_cache = result
        ctx.tg_dialogs_cached_at = time.monotonic()
    return result


def _error(ctx, exc):
    secs = flood_seconds(exc)
    if secs is not None:
        set_flood_backoff(ctx, secs)
    ctx.log.warning('[tg_onboard] Telegram error: %s: %s', type(exc).__name__, exc)
    return secs


async def apply_settings(ctx, client, entity):
    """Idempotently mute and archive an already known entity, without resolving it."""
    from telethon.tl.functions.account import UpdateNotifySettingsRequest
    from telethon.tl.functions.folders import EditPeerFoldersRequest
    from telethon.tl.types import InputFolderPeer, InputNotifyPeer, InputPeerNotifySettings

    if in_flood_backoff(ctx):
        return False
    timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
    muted = archived = False
    try:
        with reconnect_cancel_as_network():
            peer = await call_with_timeout(client.get_input_entity(entity), timeout)
            await call_with_timeout(client(UpdateNotifySettingsRequest(
                peer=InputNotifyPeer(peer),
                settings=InputPeerNotifySettings(mute_until=2**31 - 1, silent=True))), timeout)
            muted = True
    except Exception as exc:
        _error(ctx, exc)
    if not in_flood_backoff(ctx):
        try:
            with reconnect_cancel_as_network():
                peer = await call_with_timeout(client.get_input_entity(entity), timeout)
                await call_with_timeout(
                    client(EditPeerFoldersRequest([InputFolderPeer(peer, folder_id=1)])), timeout)
                archived = True
        except Exception as exc:
            _error(ctx, exc)
    return muted and archived


async def join_channel(ctx, client, username, index_dialogs, removed, *,
                       recovering=False, before_join=None, peer_id=None, access_hash=None):
    """Preserve the durable joining marker across crashes and ambiguous failures."""
    from telethon.errors import RPCError
    from telethon.tl.functions.channels import JoinChannelRequest

    name = username.strip().lstrip('@').lower()
    if name in removed:
        return JoinResult(JoinOutcome.REMOVED)
    if in_flood_backoff(ctx):
        return JoinResult(JoinOutcome.FLOOD)
    try:
        entity = (await dialogs_index(ctx, client, index_dialogs)).get(name)
    except Exception as exc:
        secs = _error(ctx, exc)
        return JoinResult(JoinOutcome.FLOOD if secs is not None else JoinOutcome.NOT_RESOLVED,
                          error=type(exc).__name__)
    if entity is not None:
        if recovering:
            return JoinResult(JoinOutcome.JOINED, entity,
                              settings_ok=await apply_settings(ctx, client, entity))
        return JoinResult(JoinOutcome.ALREADY_MEMBER, entity)
    try:
        if peer_id is not None and access_hash is not None:
            from telethon.tl.types import InputPeerChannel
            entity = InputPeerChannel(peer_id, access_hash)
        else:
            with reconnect_cancel_as_network():
                entity = await resolve_entity(ctx, client, name, SRC_ONBOARD)
    except ResolveDeferred as exc:
        # Общий гейт резолвов отказал (бэкофф/суточный бюджет) — не вердикт и не сбой канала. Строка очереди не трогается;
        # пока бюджет исчерпан, очередь берёт только строки с сохранённым peer (cached_only в onboard_loop).
        ctx.log.info('[tg_onboard] %s: резолв отложен гейтом (%s)', name, exc.reason)
        return JoinResult(JoinOutcome.DEFERRED)
    except Exception as exc:
        secs = _error(ctx, exc)
        return JoinResult(JoinOutcome.FLOOD if secs is not None else JoinOutcome.NOT_RESOLVED,
                          error=type(exc).__name__)
    if before_join is not None:
        before_join()
    try:
        with reconnect_cancel_as_network():
            updates = await call_with_timeout(
                client(JoinChannelRequest(entity)), ctx.app.cfg.tg_monitor.call_timeout_seconds)
    except Exception as exc:
        if type(exc).__name__ == 'UserAlreadyParticipantError':
            if recovering:
                return JoinResult(JoinOutcome.JOINED, entity,
                                  settings_ok=await apply_settings(ctx, client, entity))
            return JoinResult(JoinOutcome.ALREADY_MEMBER, entity)
        secs = _error(ctx, exc)
        return JoinResult(JoinOutcome.FLOOD if secs is not None else JoinOutcome.JOIN_FAILED,
                          entity, type(exc).__name__, join_attempt_failed=isinstance(exc, RPCError),
                          join_ambiguous=not isinstance(exc, RPCError))
    invalidate_dialogs(ctx)
    for chat in getattr(updates, 'chats', None) or []:
        if (getattr(chat, 'username', '') or '').lower() == name:
            entity = chat
            break
    return JoinResult(JoinOutcome.JOINED, entity,
                      settings_ok=await apply_settings(ctx, client, entity))


def _persist_extra(ctx, name):
    """Remember a channel the bot subscribed to in extra_channels.txt (WARN on failure)."""
    try:
        append_extra_channel(name)
    except OSError:
        ctx.log.warning('[tg_onboard] failed to persist @%s in extra channels', name, exc_info=True)


async def _pause_push(ctx, error):
    """Telegram subscription limit: pause joins account-wide with one alert."""
    if not ctx.db.get_meta('onboard_push_paused'):
        ctx.db.set_meta('onboard_push_paused', error)
        await ctx.notifier.send('Достигнут лимит подписок Telegram — новые подписки на каналы '
                                'на паузе; освободи место (/cleanup) и повтори.')


def _record_error(ctx, row, reason, *, flood=False, joining=False):
    attempts = (row['attempts'] or 0) + 1
    status = 'failed' if not flood and reason in _PERMANENT else ('joining' if joining else 'queued')
    fields = {}
    if not flood and 'join_state' in row.keys() and row['join_state'] == 'wanted':
        # Starter row (#150 К6, 1а): only real failures count toward the set's wait.
        fields['read_failures'] = (row['read_failures'] or 0) + 1
    ctx.db.onboard_mark(row['username'], attempts=attempts, status=status, last_error=reason,
                        **fields)


async def process_one(ctx, client, row, join, index_dialogs):
    """One queue item per call, with no network retry inside this tick."""
    name = row['username']
    ctx.db.log('tg_onboard', 'activation_cached' if cached_pull(row) else 'activation_attempt',
               target=name)
    if row['mode'] == 'push':
        async with ctx.tg_onboard_lock:
            result = await join(name, queue=True, recovering=row['status'] == 'joining',
                                peer_id=row['peer_id'], access_hash=row['access_hash'], locked=True)
            if result.entity is not None:
                peer_id = (getattr(result.entity, 'channel_id', None)
                           or getattr(result.entity, 'id', None))
                access_hash = getattr(result.entity, 'access_hash', None)
                fields = {}
                if peer_id is not None:
                    fields['peer_id'] = peer_id
                if access_hash is not None:
                    fields['access_hash'] = access_hash
                if fields:
                    ctx.db.onboard_mark(name, **fields)
            if result.outcome == JoinOutcome.DEFERRED:
                pass   # отказ гейта ≠ сбой канала: ни attempts, ни last_error; повтор, когда гейт откроется
            elif result.outcome in (JoinOutcome.JOINED, JoinOutcome.ALREADY_MEMBER):
                ctx.db.onboard_mark(name, status='active',
                                    was_member=int(result.outcome == JoinOutcome.ALREADY_MEMBER),
                                    done_at=utcnow_iso(), last_error=None,
                                    settings_ok=int(result.settings_ok))
                if result.outcome == JoinOutcome.JOINED:
                    ctx.db.onboard_mark(name, bot_joined=1)
                    _persist_extra(ctx, name)
            elif result.outcome == JoinOutcome.REMOVED:
                ctx.db.onboard_mark(name, status='failed', last_error='removed')
            elif result.error == 'ChannelsTooMuchError':
                ctx.db.onboard_mark(name, status='queued', last_error=result.error)
                await _pause_push(ctx, result.error)
            elif result.error == 'InviteRequestSentError':
                ctx.db.onboard_mark(name, status='requested', last_error=result.error,
                                    last_attempt_at=utcnow_iso(), requested_at=utcnow_iso(),
                                    bot_joined=1)
            else:
                _record_error(ctx, row, result.error or result.outcome.value,
                              flood=result.outcome == JoinOutcome.FLOOD,
                              joining=result.join_ambiguous or
                              (row['status'] == 'joining' and not result.join_attempt_failed))
        return
    async with ctx.tg_onboard_lock:
        if in_flood_backoff(ctx):
            return
        try:
            with reconnect_cancel_as_network():
                dialogs = await dialogs_index(ctx, client, index_dialogs)
                entity = dialogs.get(name)
                was_member = entity is not None
                if cached_pull(row):
                    from telethon.tl.types import InputPeerChannel
                    peer = InputPeerChannel(row['peer_id'], row['access_hash'])
                elif entity is None:
                    if in_flood_backoff(ctx):
                        return
                    entity = await resolve_entity(ctx, client, name, SRC_ONBOARD)
                    peer = await call_with_timeout(
                        client.get_input_entity(entity), ctx.app.cfg.tg_monitor.call_timeout_seconds)
                else:
                    peer = await call_with_timeout(
                        client.get_input_entity(entity), ctx.app.cfg.tg_monitor.call_timeout_seconds)
                from telethon.tl.types import InputPeerChannel
                if not isinstance(peer, InputPeerChannel):
                    raise ValueError('not a channel')
                # Заявку отправил бот (`bot_joined`): канал в диалогах = её одобрили (в т.ч.
                # после срока), а не подписка владельца — was_member не ставим (#164 Ц1).
                ctx.db.onboard_mark(name, status='active',
                                    was_member=int(was_member and not row['bot_joined']),
                                    peer_id=peer.channel_id, access_hash=peer.access_hash,
                                    done_at=utcnow_iso(), last_error=None)
        except ResolveDeferred as exc:
            ctx.log.info('[tg_onboard] %s: резолв отложен гейтом (%s)', name, exc.reason)
            return
        except Exception as exc:
            secs = _error(ctx, exc)
            reason = type(exc).__name__
            if reason == 'ChannelPrivateError':
                ctx.db.onboard_mark(name, status='failed', last_error='private')
            else:
                _record_error(ctx, row, reason, flood=secs is not None)


async def join_one(ctx, row, join):
    """Background join of one pull starter row (#150 К6), via its cached peer — no
    username resolve. Counts toward the daily activation cap only when a real join
    request may have been sent (not for an own subscription / removed channel). On
    success the row turns push at once (live listening starts in `join`), with
    `join_state='final_read'` so `pull_pass` reads it one last time to cover the gap
    since its previous pull. Transient failures retry up to
    `onboard.starter_join_max_attempts`, then the channel stays read-only (pull)."""
    name = row['username']
    async with ctx.tg_onboard_lock:
        current = next((item for item in ctx.db.onboard_list(status='active', mode='pull')
                        if item['username'] == name and item['join_state'] == 'wanted'), None)
        if current is None or in_flood_backoff(ctx) or not ctx.monitoring_active:
            return
        result = await join(name, peer_id=current['peer_id'], access_hash=current['access_hash'],
                            locked=True)
        if counts_as_join_attempt(result.outcome):
            ctx.db.log('tg_onboard', 'activation_attempt', target=name, detail='join')
        step = join_step(result.outcome, result.error, _PERMANENT)
        if step == 'push':
            ctx.db.onboard_mark(name, mode='push', join_state='final_read', last_error=None,
                                settings_ok=int(result.settings_ok))
            if result.outcome == JoinOutcome.JOINED:
                ctx.db.onboard_mark(name, bot_joined=1)
            if not current['was_member']:
                _persist_extra(ctx, name)
        elif step == 'paused':
            ctx.db.onboard_mark(name, last_error=result.error)
            await _pause_push(ctx, result.error)
        elif step == 'requested':
            # Ла: the regular "waiting for approval" status, checked every 6 h by
            # check_requested; join_state stays 'wanted' until the approval.
            ctx.db.onboard_mark(name, status='requested', last_error=result.error,
                                last_attempt_at=utcnow_iso(), requested_at=utcnow_iso(),
                                bot_joined=1)
        elif step == 'stop':
            ctx.db.onboard_mark(name, join_state=None,
                                last_error=result.error or result.outcome.value)
            if result.outcome != JoinOutcome.REMOVED:
                # Зб: a permanent refusal is listed in the completion notice too.
                ctx.db.log('tg_onboard', 'join_gave_up', target=name,
                           detail=result.error or result.outcome.value)
        else:
            attempts = (current['join_attempts'] or 0) + 1
            exhausted = attempts >= ctx.app.cfg.onboard.starter_join_max_attempts
            if exhausted:
                ctx.log.warning('[tg_onboard] @%s: вступить не удалось за %d попыток (%s) — '
                                'оставляю чтение без подписки', name, attempts,
                                result.error or result.outcome.value)
                ctx.db.log('tg_onboard', 'join_gave_up', target=name, detail='attempts')
            ctx.db.onboard_mark(name, join_attempts=attempts,
                                join_state=None if exhausted else 'wanted',
                                last_error=result.error or result.outcome.value)


async def retry_one_settings(ctx, client, index_dialogs, row):
    """Retry one bot-owned channel from dialogs only; never resolve usernames."""
    async with ctx.tg_onboard_lock:
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            return
        current = next((item for item in ctx.db.onboard_list(status='active', mode='push')
                        if item['username'] == row['username']), None)
        if current is None or current['was_member'] or current['settings_ok']:
            return
        try:
            with reconnect_cancel_as_network():
                entity = (await dialogs_index(ctx, client, index_dialogs)).get(row['username'])
                if entity is None:
                    ctx.log.warning('[tg_onboard] @%s not found in dialogs for settings retry',
                                    row['username'])
                    ctx.db.onboard_mark(row['username'], settings_ok=2)
                    return
                if await apply_settings(ctx, client, entity):
                    ctx.db.onboard_mark(row['username'], settings_ok=1)
        except Exception as exc:
            _error(ctx, exc)


async def check_requested(ctx, client, index_dialogs, row):
    async with ctx.tg_onboard_lock:
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            return
        current = next((item for item in ctx.db.onboard_list(status='requested')
                        if item['username'] == row['username']), None)
        if current is None:
            return
        ctx.db.onboard_mark(row['username'], last_attempt_at=utcnow_iso())
        try:
            with reconnect_cancel_as_network():
                dialogs = await dialogs_index(ctx, client, index_dialogs)
                entity = dialogs.get(row['username'])
                if entity is None:
                    if not dialogs:
                        ctx.log.warning('[tg_onboard] empty dialogs snapshot, request check for @%s skipped',
                                        row['username'])
                        return
                    now = datetime.now(UTC)
                    cutoff = (now - timedelta(days=ctx.app.cfg.onboard.request_wait_days)).isoformat()
                    if current['requested_at'] is not None and current['requested_at'] <= cutoff:
                        fields = expired_request_fields(current)
                        ctx.db.onboard_mark(row['username'], **fields)
                        detail = 'pull' if fields['status'] == 'active' else 'queued'
                        ctx.db.log('tg_onboard', 'request_expired', target=row['username'], detail=detail)
                        ctx.log.info('[tg_onboard] request expired for @%s: %s', row['username'], detail)
                    elif current['join_state'] == 'request_only':
                        ctx.db.onboard_mark(row['username'], join_state='wanted')
                    return
                settings_ok = await apply_settings(ctx, client, entity)
                ctx.tg_onboard_listen(row['username'], entity)
                # Approved: a member now -> push (live reading). A starter row (#150 К6,
                # Ла) also gets one catch-up pull read for the time it waited.
                starter = ('join_state' in current.keys()
                           and current['join_state'] in ('wanted', 'request_only'))
                ctx.db.onboard_mark(row['username'], status='active', mode='push', was_member=0,
                                    bot_joined=1,
                                    join_state='final_read' if starter else current['join_state'],
                                    done_at=utcnow_iso(), settings_ok=int(settings_ok), last_error=None,
                                    peer_id=getattr(entity, 'id', None) or getattr(entity, 'channel_id', None),
                                    access_hash=getattr(entity, 'access_hash', None))
                append_extra_channel(row['username'])
        except Exception as exc:
            _error(ctx, exc)


def onboard_has_work(db, read_wait_attempts):
    """Pending onboarding work for the batch completion notice: queued activations or
    starter joins. Joins blocked by the subscription-limit pause are not pending (no
    progress until /cleanup) — the notice must not wait for them (#150 К6)."""
    return bool(db.onboard_next_queued(batch_only=True)
                or (not db.get_meta('onboard_push_paused')
                    and db.onboard_next_join(read_wait_attempts)))


async def onboard_loop(ctx, client, join, index_dialogs):
    cfg = ctx.app.cfg.onboard
    had_work = onboard_has_work(ctx.db, cfg.starter_read_wait_attempts)

    def ensure_batch_start():
        try:
            if ctx.db.get_meta('onboard_batch_started') is None:
                ctx.db.set_meta('onboard_batch_started', utcnow_iso())
        except Exception:
            ctx.log.warning('[tg_onboard] failed to persist batch start', exc_info=True)

    if had_work:
        ensure_batch_start()
    next_kind = 0
    settings_index = 0
    while True:
        await maybe_check_manual_unsubscribes(ctx, client, index_dialogs)
        for active in ctx.db.onboard_list(status='active', mode='push'):
            if not active['was_member']:
                try:
                    append_extra_channel(active['username'])
                except OSError:
                    ctx.log.warning('[tg_onboard] failed to persist extra channel', exc_info=True)
                    break
        attempts = ctx.db.onboard_attempts_since(local_day_start_utc(ctx.app.cfg))
        push_paused = bool(ctx.db.get_meta('onboard_push_paused'))
        # исчерпан дневной кап подписок ИЛИ общий бюджет резолвов гейта: берём только строки с сохранённым peer (сеть не нужна)
        cached_only = attempts >= cfg.daily_cap or not can_resolve(ctx, SRC_ONBOARD)
        row = ctx.db.onboard_next_queued(skip_push=push_paused, cached_only=cached_only)
        # Истёкшая заявка не открывает пакет (Р1); но за ней в очереди может стоять обычная
        # строка (LIMIT 1 отдал первой истёкшую) — тогда второй запрос по batch_only.
        if row and (not row['expired_request'] or ctx.db.onboard_next_queued(
                skip_push=push_paused, cached_only=cached_only, batch_only=True)):
            had_work = True
        if had_work:
            ensure_batch_start()
        can_activate = may_activate(row, attempts, cfg.daily_cap, in_flood_backoff(ctx))
        pending = [item for item in ctx.db.onboard_list(status='active', mode='push')
                   if not item['was_member'] and not item['settings_ok']]
        due = ctx.db.onboard_requested_due((datetime.now(UTC) - timedelta(hours=6)).isoformat())
        to_join = None if push_paused else ctx.db.onboard_next_join(cfg.starter_read_wait_attempts)
        if to_join:
            had_work = True
            ensure_batch_start()
        if ctx.monitoring_active and not in_flood_backoff(ctx):
            available = set()
            if can_activate:
                available.add('activation')
            if to_join and may_process(attempts, cfg.daily_cap, in_flood_backoff(ctx)):
                available.add('join')
            if pending:
                available.add('settings')
            if due:
                available.add('requested')
            action, next_kind = next_onboard_action(next_kind, available)
            if action == 'settings':
                item = pending[settings_index % len(pending)]
                settings_index += 1
                mark_progress(ctx, 'tg_onboard', 'настройка @' + item['username'])
                await retry_one_settings(ctx, client, index_dialogs, item)
            elif action == 'activation':
                mark_progress(ctx, 'tg_onboard', 'обработка @' + row['username'])
                await process_one(ctx, client, row, join, index_dialogs)
            elif action == 'requested':
                mark_progress(ctx, 'tg_onboard', 'проверка заявки @' + due['username'])
                await check_requested(ctx, client, index_dialogs, due)
            elif action == 'join':
                mark_progress(ctx, 'tg_onboard', 'подписка @' + to_join['username'])
                await join_one(ctx, to_join, join)
        if had_work and not onboard_has_work(ctx.db, cfg.starter_read_wait_attempts):
            counts = ctx.db.onboard_counts()
            gave_up = ()
            try:
                batch_started_iso = ctx.db.get_meta('onboard_batch_started')
                if not batch_started_iso:
                    raise ValueError('missing batch start')
                parsed_start = datetime.fromisoformat(batch_started_iso)
                if parsed_start.utcoffset() is None:
                    raise ValueError('batch start has no timezone')
                new = ctx.db.onboard_done_since(batch_started_iso)
                gave_up = ctx.db.onboard_join_gave_up_since(batch_started_iso)
            except Exception:
                ctx.log.warning('[tg_onboard] failed to count newly onboarded channels', exc_info=True)
                new = None
            try:
                await ctx.notifier.send(completion_text(new, counts, sum(counts.values()),
                                                        gave_up))
            finally:
                try:
                    ctx.db.delete_meta('onboard_batch_started')
                except Exception:
                    ctx.log.warning('[tg_onboard] failed to delete batch start', exc_info=True)
                had_work = False
        delay = next_tick_seconds(cfg.tick_minutes, cfg.tick_jitter_minutes, random)
        await background_sleep(ctx, 'tg_onboard', delay)


async def pull_pass(ctx, client, digest, monitored, process_message):
    from telethon.tl.types import InputPeerChannel

    cfg = ctx.app.cfg.onboard
    rows = ctx.db.onboard_pull_active()
    read_ok = set()
    for index, row in enumerate(rows):
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            break
        mark_progress(ctx, 'tg_pull', 'чтение @' + row['username'])
        try:
            with reconnect_cancel_as_network():
                async with ctx.tg_onboard_lock:
                    current = next((item for item in ctx.db.onboard_pull_active()
                                    if item['username'] == row['username']), None)
                    if current is None or not ctx.monitoring_active or in_flood_backoff(ctx):
                        continue
                    row = current
                    peer = InputPeerChannel(row['peer_id'], row['access_hash'])
                    last = row['last_msg_id']
                    kwargs = {'limit': cfg.pull_read_limit}
                    if last is not None:
                        kwargs.update(min_id=last, limit=None, reverse=True)
                    async def read_messages(peer=peer, kwargs=kwargs, last=last, row=row):
                        messages = []
                        async for message in client.iter_messages(peer, **kwargs):
                            messages.append(message)
                            if last is not None and len(messages) >= 500:
                                ctx.log.warning('[tg_pull] @%s reached the 500 message safety cap',
                                                row['username'])
                                break
                        return messages

                    messages = await call_with_timeout(
                        read_messages(), ctx.app.cfg.tg_monitor.call_timeout_seconds)
                cutoff = datetime.now(UTC) - timedelta(hours=cfg.pull_first_hours)
                source = SimpleNamespace(username=row['username'], id=row['peer_id'])
                processed_ids = []
                for message in sorted(messages, key=lambda item: item.id):
                    if last is None and message.date < cutoff:
                        continue
                    # Cleanup may have removed this channel while processing an earlier message.
                    if not any(item['username'] == row['username'] for item in ctx.db.onboard_pull_active()):
                        break
                    if (message.message or '').strip():
                        await process_message(ctx, client, digest, monitored, source, message, backfill=True)
                    processed_ids.append(message.id)
                cursor_ids = [message.id for message in messages] if last is None else processed_ids
                async with ctx.tg_onboard_lock:
                    current = next((item for item in ctx.db.onboard_pull_active()
                                    if item['username'] == row['username']), None)
                    if current is not None and current['last_msg_id'] == last:
                        if cursor_ids:
                            ctx.db.onboard_mark(row['username'], last_msg_id=max(cursor_ids))
                        if final_catch_up(row):
                            # Read began after the join: the gap is covered, from now on
                            # only the live listener reads this channel (#150 К6).
                            ctx.db.onboard_mark(row['username'], join_state=None)
                        read_ok.add(row['username'])
        except Exception as exc:
            secs = _error(ctx, exc)
            if secs is not None:
                break
            if type(exc).__name__ == 'ChannelPrivateError':
                async with ctx.tg_onboard_lock:
                    current = next((item for item in ctx.db.onboard_list()
                                    if item['username'] == row['username']), None)
                    if current is None or current['status'] in ('left', 'failed'):
                        pass
                    elif final_catch_up(current):
                        ctx.db.onboard_mark(row['username'], join_state=None, last_error='private')
                    elif current['status'] == 'requested':
                        ctx.db.onboard_mark(row['username'], join_state='request_only',
                                            last_error='private')
                    elif current['status'] == 'active' and current['mode'] == 'pull':
                        ctx.db.onboard_mark(row['username'], status='failed', last_error='private')
                    else:
                        ctx.log.warning('[tg_pull] @%s changed state during private read',
                                        row['username'])
        if index + 1 < len(rows):
            await asyncio.sleep(pull_pause(cfg.pull_delay_seconds, cfg.pull_max_requests_per_min, random))
    return read_ok


async def prune_silent_pull(ctx, read_ok):
    now = datetime.now(UTC)
    last = ctx.db.get_meta('pull_pruned_at')
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(days=1):
                return
        except (ValueError, TypeError):
            ctx.log.warning('[tg_pull] invalid prune timestamp', exc_info=True)
    cutoff = now - timedelta(days=ctx.app.cfg.onboard.pull_prune_days)
    async with ctx.tg_onboard_lock:
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            return
        relevant = {}
        for key, value in ctx.db.last_relevant_vacancies().items():
            if key:
                name = str(key).strip().lstrip('@').lower()
                relevant[name] = max(relevant.get(name, ''), value or '')
        recent = {}
        for key, posts in ctx.db.tg_recent_texts_by_source(cutoff.isoformat()).items():
            if key:
                recent.setdefault(str(key).strip().lstrip('@').lower(), []).extend(posts)
        rows = silent_pull_rows(ctx.db.onboard_list(status='active', mode='pull'), relevant, cutoff,
                                read_ok, recent_posts=recent, filter_cfg=ctx.app.cfg.tg_monitor.filter,
                                profiles=gate_profiles(ctx))
        for row in rows:
            add_removed_channel(row['username'])
            ctx.db.onboard_mark(row['username'], status='left', left_at=now.isoformat(),
                                last_error='pruned_silent')
    ctx.db.set_meta('pull_pruned_at', now.isoformat())
    if rows:
        await ctx.notifier.send(f'Убрано тихих pull-каналов: {len(rows)}')


async def pull_loop(ctx, client, digest, monitored, process_message):
    while True:
        if ctx.monitoring_active and not in_flood_backoff(ctx):
            read_ok = await pull_pass(ctx, client, digest, monitored, process_message)
            if read_ok and ctx.monitoring_active and not in_flood_backoff(ctx):
                await prune_silent_pull(ctx, read_ok)
        delay = max(1, ctx.app.cfg.onboard.pull_interval_min * 60 + random.uniform(-60, 60))
        await background_sleep(ctx, 'tg_pull', delay)
