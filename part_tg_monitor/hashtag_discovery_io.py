"""Paced Telegram hashtag discovery with a persistent paid-quota guard."""
from __future__ import annotations

import asyncio
import json
import logging
import random
from datetime import UTC, datetime

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import config
from core.background import background_sleep, call_with_timeout, mark_progress
from core.direction import active_directions
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.timeutils import local_day_start_utc
from part_tg_monitor.hashtag_discovery import (
    attribute_quota,
    calls_left,
    channel_candidates,
    clean_tag,
    direction_tag_lists,
    enqueue_room,
    next_tag,
    pick_direction,
    post_rows,
    real_rows,
    score_candidate,
    select_new,
)
from part_tg_monitor.tg_cancel import reconnect_cancel_as_network

log = logging.getLogger(__name__)
_warned_missing_tags: set[str] = set()


async def _check_flood_locked(client, timeout=90.0):
    from telethon.tl.functions.channels import CheckSearchPostsFloodRequest

    result = await call_with_timeout(
        client(CheckSearchPostsFloodRequest(), flood_sleep_threshold=0), timeout)
    value = getattr(result, 'wait_till', None)
    try:
        if isinstance(value, datetime):
            wait = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        elif isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            wait = datetime.fromtimestamp(value, UTC)
        else:
            wait = None
    except (ValueError, OverflowError, OSError):
        wait = None
    return result.remains, wait


async def _check_remains_locked(client, timeout=90.0):
    remains, _ = await _check_flood_locked(client, timeout)
    return remains


async def check_remains(ctx, client):
    try:
        async with ctx.tg_onboard_lock:
            if in_flood_backoff(ctx):
                return None
            try:
                with reconnect_cancel_as_network():
                    remains = await _check_remains_locked(
                        client, ctx.app.cfg.tg_monitor.call_timeout_seconds)
            except Exception as exc:
                seconds = flood_seconds(exc)
                if seconds is not None:
                    set_flood_backoff(ctx, seconds)
                raise
        return remains
    except Exception:
        log.warning('Hashtag quota check failed', exc_info=True)
        return None


async def search_tag(ctx, client, tag, pages, delay_range, direction=None):
    from telethon.tl.functions.channels import SearchPostsRequest
    from telethon.tl.types import InputPeerChannel, InputPeerEmpty

    timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
    rows, calls, page_remains = [], 0, []
    rate, peer, offset = 0, InputPeerEmpty(), 0
    for page in range(pages):
        since = local_day_start_utc(ctx.app.cfg)
        if in_flood_backoff(ctx):
            return rows, calls, False, 'flood', page_remains
        if not calls_left(
                ctx.db.hashtag_action_count_since('search_call', since),
                ctx.app.cfg.hashtag.daily_call_cap):
            return rows, calls, False, 'cap', page_remains
        try:
            async with ctx.tg_onboard_lock:
                if in_flood_backoff(ctx):
                    return rows, calls, True, 'flood', page_remains
                ctx.db.log('tg_hashtag', 'search_call', target=tag, detail=f'dir={direction}' if direction else None)
                calls += 1
                try:
                    with reconnect_cancel_as_network():
                        result = await call_with_timeout(client(
                            SearchPostsRequest(offset_rate=rate, offset_peer=peer,
                                               offset_id=offset, limit=50, hashtag=tag),
                            flood_sleep_threshold=0), timeout)
                    try:
                        with reconnect_cancel_as_network():
                            remains = await _check_remains_locked(client, timeout)
                    except Exception:
                        page_remains.append(None)
                        rows.extend(post_rows(result.messages, result.chats))
                        raise
                    page_remains.append(remains)
                    ctx.db.set_meta('hashtag_quota_baseline', str(remains))
                except Exception as exc:
                    seconds = flood_seconds(exc)
                    if seconds is not None:
                        set_flood_backoff(ctx, seconds)
                    raise
        except Exception as exc:
            ctx.log.warning('[tg_hashtag] search failed', exc_info=True)
            seconds = flood_seconds(exc)
            if seconds is not None:
                return rows, calls, True, 'flood', page_remains
            return rows, calls, False, 'error', page_remains
        rows.extend(post_rows(result.messages, result.chats))
        if not result.messages or not getattr(result, 'next_rate', None):
            break
        last = result.messages[-1]
        cid = getattr(getattr(last, 'peer_id', None), 'channel_id', None)
        chat = next((c for c in result.chats if c.id == cid), None)
        if chat is None or getattr(chat, 'access_hash', None) is None:
            break
        rate, peer, offset = result.next_rate, InputPeerChannel(chat.id, chat.access_hash), last.id
        if page + 1 < pages:
            await asyncio.sleep(random.uniform(*delay_range))
    return rows, calls, False, None, page_remains


async def _paid_guard(ctx, before, after, pages):
    ctx.db.set_meta('hashtag_paid_guard', 'paid')
    ctx.db.set_meta('hashtag_guard_alert_pending', json.dumps(
        {'before': before, 'after': after, 'pages': pages}))
    await _send_pending_guard_alert(ctx)


async def _send_pending_guard_alert(ctx):
    try:
        details = json.loads(ctx.db.get_meta('hashtag_guard_alert_pending'))
        before, after, pages = details['before'], details['after'], details['pages']
    except (TypeError, ValueError, KeyError):
        ctx.log.warning('[tg_hashtag] invalid pending guard alert details', exc_info=True)
        before = after = pages = '?'
    try:
        await _send_guard_alert(ctx, before, after, pages)
        ctx.db.set_meta('hashtag_guard_alert_pending', '')
    except Exception:
        ctx.log.warning('[tg_hashtag] failed to send guard alert', exc_info=True)


async def _send_guard_alert(ctx, before, after, pages):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text='Это был я — включить обратно', callback_data='htg:resume')]])
    await ctx.notifier.send(f'Квота поиска снизилась: до {before}, после {after}, страниц {pages}. '
                            'Поиск по хэштегам отключён. Причиной мог быть ручной поиск '
                            'по постам с этого аккаунта в то же время.', reply_markup=kb)


def register_hashtag_handlers(ctx):
    @ctx.notifier.dp.callback_query(F.data == 'htg:resume', F.from_user.id == ctx.notifier.owner_id)
    async def resume_hashtag(cb):
        enabled = bool(ctx.db.get_meta('hashtag_paid_guard'))
        ctx.db.set_meta('hashtag_guard_alert_pending', '')
        if enabled:
            ctx.db.set_meta('hashtag_paid_guard', '')
            ctx.db.set_meta('hashtag_quota_baseline', '')
            ctx.db.log('tg_hashtag', 'guard_reset')
            await cb.answer('Включено')
        else:
            await cb.answer('Хэштег-поиск уже включён')
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            ctx.log.warning('[tg_hashtag] failed to remove guard keyboard', exc_info=True)
        if enabled:
            await ctx.notifier.send('Хэштег-поиск снова включён — следующий такт по расписанию. '
                                    'Совет: ручной поиск по постам лучше делать со 2-го аккаунта.')


def _initial_stats(tag, before, after=None, stopped=None, direction=None):
    return dict(ts=datetime.now(UTC).isoformat(), tag=tag or '', direction=direction, pages=0, posts=0,
                passed=0, new_channels=0, enqueued=0, remains_before=before,
                remains_after=after, stopped=stopped)


async def hashtag_tick(ctx, client):
    if ctx.db.get_meta('hashtag_paid_guard'):
        if ctx.db.get_meta('hashtag_guard_alert_pending'):
            await _send_pending_guard_alert(ctx)
        return None
    cfg = ctx.app.cfg.hashtag
    since = local_day_start_utc(ctx.app.cfg)
    if (not cfg.enabled or not ctx.monitoring_active or in_flood_backoff(ctx)
            or not calls_left(
                ctx.db.hashtag_action_count_since('search_call', since), cfg.daily_call_cap)):
        return None
    directions = active_directions(ctx.app)
    if not directions:
        ctx.log.warning('[tg_hashtag] skipping search: no profile directions')
        return None
    available = direction_tag_lists(cfg, directions)
    for direction in directions:
        if direction not in available and direction not in _warned_missing_tags:
            ctx.log.warning('[tg_hashtag] no valid tags for direction %s', direction)
            _warned_missing_tags.add(direction)
    direction = pick_direction(list(available), cfg.direction_weights,
        ctx.db.hashtag_action_count_by_direction_since('search_call', since, cfg.target_direction))
    tags = available.get(direction, [])
    index_key = f'hashtag_next_index:{direction}'
    raw_index = ctx.db.get_meta(index_key)
    if direction is not None and raw_index is None and direction == cfg.target_direction:
        raw_index = ctx.db.get_meta('hashtag_next_index')
        if raw_index is not None:
            ctx.db.set_meta(index_key, raw_index)
    try:
        index = int(raw_index or 0)
    except ValueError:
        ctx.log.warning('[tg_hashtag] invalid tag index', exc_info=True)
        index = 0
    before = await check_remains(ctx, client)
    if before is None:
        return None
    baseline = ctx.db.get_meta('hashtag_quota_baseline')
    if baseline:
        try:
            baseline = int(baseline)
        except ValueError:
            ctx.log.warning('[tg_hashtag] invalid quota baseline', exc_info=True)
            return None
        if baseline > before:
            ctx.log.warning('[tg_hashtag] quota dropped outside our calls: baseline=%s before=%s',
                            baseline, before)
    ctx.db.set_meta('hashtag_quota_baseline', str(before))
    if direction is None:
        return None
    for raw in tags:
        if not clean_tag(raw):
            ctx.log.warning('[tg_hashtag] invalid tag: %r', raw)
    tag, index = next_tag(tags, index)
    if tag is None:
        return None
    ctx.db.set_meta(index_key, str(index))
    stats = _initial_stats(tag, before, direction=direction)
    try:
        return await _run_tag(ctx, client, cfg, since, tag, before, stats, direction)
    except Exception:
        stats['stopped'] = 'error'
        raise
    finally:
        try:
            ctx.db.set_meta('hashtag_last_run', json.dumps(stats, ensure_ascii=False))
        except Exception:
            ctx.log.warning('[tg_hashtag] failed to save last run', exc_info=True)


async def _run_tag(ctx, client, cfg, since, tag, before, stats, direction):
    rows, calls, flooded, stop, page_remains = await search_tag(ctx, client, tag, cfg.pages_per_run,
                                                  cfg.page_delay_seconds, direction)
    stats.update(pages=calls, posts=len(rows))
    after = next((value for value in reversed(page_remains) if value is not None), None)
    stats['remains_after'] = after
    verdict, external_drops = attribute_quota(before, page_remains)
    if external_drops:
        ctx.log.warning('[tg_hashtag] quota drop not attributed to hashtag search: %s', external_drops)
    if flooded:
        stats['stopped'] = 'flood'
        if verdict == 'paid':
            await _paid_guard(ctx, before, after, calls)
        return {'tag': tag, 'calls': calls, 'flooded': True}
    if verdict == 'paid':
        stats['stopped'] = 'paid'
        await _paid_guard(ctx, before, after, calls)
        return {'tag': tag, 'calls': calls, 'paid': True}
    stats['stopped'] = stop
    if verdict == 'unknown':
        ctx.log.warning('[tg_hashtag] quota after search unknown')
        if in_flood_backoff(ctx):
            stats['stopped'] = 'flood'
            return {'tag': tag, 'calls': calls, 'flooded': True}
        stats['stopped'] = stats['stopped'] or 'error'
    else:
        ctx.db.set_meta('hashtag_quota_baseline', str(after))
    real = real_rows(rows, min_views=cfg.min_views,
                     broadcast_min_channels=cfg.broadcast_min_channels,
                     min_job_signal=cfg.min_job_signal, direction=direction)
    stats['passed'] = len(real)
    candidates = channel_candidates(rows, real, cfg.broadcast_min_channels)
    try:
        removed = (config.REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()
                   if config.REMOVED_CHANNELS_PATH.exists() else [])
    except OSError:
        ctx.log.warning('[tg_hashtag] removed channels unavailable', exc_info=True)
        stats['stopped'] = 'error'
        return None
    selected = select_new(candidates, catalog_names=ctx.db.catalog_names(),
                          monitored=ctx.app.cfg.tg_monitor.channels, removed=removed,
                          queued=ctx.db.onboard_list())
    stats['new_channels'] = len(selected)
    room = enqueue_room(ctx.db.hashtag_action_count_since('enqueue', since),
                        cfg.auto_enqueue_daily_cap)
    added = enqueued = 0
    for c in selected:
        if not room:
            stats['stopped'] = stats['stopped'] or 'cap'
            break
        if c['channel_id'] is None or c['access_hash'] is None:
            continue
        score, tier = score_candidate(c)
        if ctx.db.insert_hashtag_catalog_channel(
                c['username'], source='tg_hashtag', channel_id=str(c['channel_id']),
                title=c['title'], posts_seen=c['posts_seen'], job_posts=c['job_posts'],
                job_rate=c['job_posts'] / c['posts_seen'], avg_views=c['avg_views'],
                spam_share=c['spam_share'], quality_score=score, tier=tier, direction=direction):
            added += 1
            if room and c['channel_id'] is not None and c['access_hash'] is not None:
                inserted = ctx.db.onboard_enqueue_with_peer(
                    [(c['username'], score, c['channel_id'], c['access_hash'])])
                if inserted:
                    ctx.db.log('tg_hashtag', 'enqueue', target=c['username'],
                               detail=f'dir={direction}' if direction else None)
                    enqueued += 1
                    stats['enqueued'] = enqueued
                    room -= 1
    if added:
        prefix = f'[{direction}] ' if direction else ''
        await ctx.notifier.send(f'{prefix}#{tag}: {len(rows)} постов, {len(candidates)} реальных каналов, '
                                f'+{added} в каталог, +{enqueued} в pull-очередь')
    return dict(tag=tag, calls=calls, posts=len(rows), channels=len(candidates),
                catalog=added, enqueued=enqueued)


async def hashtag_loop(ctx, client):
    while True:
        mark_progress(ctx, 'tg_hashtag', 'поиск')
        await hashtag_tick(ctx, client)
        cfg = ctx.app.cfg.hashtag
        delay = max(1, cfg.interval_hours * 3600 + random.uniform(
            -cfg.interval_jitter_minutes * 60, cfg.interval_jitter_minutes * 60))
        await background_sleep(ctx, 'tg_hashtag', delay)
