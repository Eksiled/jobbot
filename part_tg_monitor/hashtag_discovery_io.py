"""Paced Telegram hashtag discovery with a persistent paid-quota guard."""
from __future__ import annotations

import asyncio
import logging
import random

from core import config
from core.background import background_sleep, mark_progress
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.timeutils import local_day_start_utc
from part_tg_monitor.hashtag_discovery import (
    baseline_verdict,
    calls_left,
    channel_candidates,
    clean_tag,
    enqueue_room,
    next_tag,
    post_rows,
    quota_verdict,
    real_rows,
    score_candidate,
    select_new,
)

log = logging.getLogger(__name__)


async def check_remains(ctx, client):
    from telethon.tl.functions.channels import CheckSearchPostsFloodRequest

    try:
        async with ctx.tg_onboard_lock:
            if in_flood_backoff(ctx):
                return None
            try:
                result = await client(CheckSearchPostsFloodRequest(), flood_sleep_threshold=0)
            except Exception as exc:
                seconds = flood_seconds(exc)
                if seconds is not None:
                    set_flood_backoff(ctx, seconds)
                raise
        return result.remains
    except Exception:
        log.warning('Hashtag quota check failed', exc_info=True)
        return None


async def search_tag(ctx, client, tag, pages, delay_range):
    from telethon.tl.functions.channels import SearchPostsRequest
    from telethon.tl.types import InputPeerChannel, InputPeerEmpty

    rows, calls = [], 0
    rate, peer, offset = 0, InputPeerEmpty(), 0
    for page in range(pages):
        since = local_day_start_utc(ctx.app.cfg)
        if in_flood_backoff(ctx) or not calls_left(
                ctx.db.hashtag_action_count_since('search_call', since),
                ctx.app.cfg.hashtag.daily_call_cap):
            break
        try:
            async with ctx.tg_onboard_lock:
                if in_flood_backoff(ctx):
                    return rows, calls, True
                ctx.db.log('tg_hashtag', 'search_call', target=tag)
                calls += 1
                try:
                    result = await client(SearchPostsRequest(offset_rate=rate, offset_peer=peer,
                                          offset_id=offset, limit=50, hashtag=tag), flood_sleep_threshold=0)
                except Exception as exc:
                    seconds = flood_seconds(exc)
                    if seconds is not None:
                        set_flood_backoff(ctx, seconds)
                    raise
        except Exception as exc:
            ctx.log.warning('[tg_hashtag] search failed', exc_info=True)
            seconds = flood_seconds(exc)
            if seconds is not None:
                return rows, calls, True
            break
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
    return rows, calls, False


async def _paid_guard(ctx):
    ctx.db.set_meta('hashtag_paid_guard', 'paid')
    await ctx.notifier.send('Поиск по хэштегам начал расходовать платную квоту; '
                            'поиск каналов по хэштегам отключён.')


async def hashtag_tick(ctx, client):
    cfg = ctx.app.cfg.hashtag
    since = local_day_start_utc(ctx.app.cfg)
    if (not cfg.enabled or not ctx.monitoring_active or in_flood_backoff(ctx)
            or ctx.db.get_meta('hashtag_paid_guard') or not calls_left(
                ctx.db.hashtag_action_count_since('search_call', since), cfg.daily_call_cap)):
        return None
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
        if baseline_verdict(baseline, before) == 'paid':
            await _paid_guard(ctx)
            return {'paid': True}
    for raw in cfg.tags:
        if not clean_tag(raw):
            ctx.log.warning('[tg_hashtag] invalid tag: %r', raw)
    try:
        index = int(ctx.db.get_meta('hashtag_next_index') or 0)
    except ValueError:
        ctx.log.warning('[tg_hashtag] invalid tag index', exc_info=True)
        index = 0
    tag, index = next_tag(cfg.tags, index)
    if tag is None:
        return None
    ctx.db.set_meta('hashtag_next_index', str(index))
    if not ctx.db.get_meta('hashtag_quota_baseline'):
        ctx.db.set_meta('hashtag_quota_baseline', str(before))
    rows, calls, flooded = await search_tag(ctx, client, tag, cfg.pages_per_run,
                                            cfg.page_delay_seconds)
    if flooded:
        return {'tag': tag, 'calls': calls, 'flooded': True}
    verdict = quota_verdict(before, await check_remains(ctx, client))
    if verdict == 'paid':
        await _paid_guard(ctx)
        return {'tag': tag, 'calls': calls, 'paid': True}
    if verdict == 'unknown':
        ctx.log.warning('[tg_hashtag] quota after search unknown')
        if in_flood_backoff(ctx):
            return {'tag': tag, 'calls': calls, 'flooded': True}
    else:
        ctx.db.set_meta('hashtag_quota_baseline', '')
    real = real_rows(rows, min_views=cfg.min_views,
                     broadcast_min_channels=cfg.broadcast_min_channels,
                     min_job_signal=cfg.min_job_signal)
    candidates = channel_candidates(rows, real, cfg.broadcast_min_channels)
    try:
        removed = (config.REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()
                   if config.REMOVED_CHANNELS_PATH.exists() else [])
    except OSError:
        ctx.log.warning('[tg_hashtag] removed channels unavailable', exc_info=True)
        return None
    selected = select_new(candidates, catalog_names=ctx.db.catalog_names(),
                          monitored=ctx.app.cfg.tg_monitor.channels, removed=removed,
                          queued=ctx.db.onboard_list())
    room = enqueue_room(ctx.db.hashtag_action_count_since('enqueue', since),
                        cfg.auto_enqueue_daily_cap)
    added = enqueued = 0
    for c in selected:
        if not room:
            break
        if c['channel_id'] is None or c['access_hash'] is None:
            continue
        score, tier = score_candidate(c)
        if ctx.db.insert_hashtag_catalog_channel(
                c['username'], source='tg_hashtag', channel_id=str(c['channel_id']),
                title=c['title'], posts_seen=c['posts_seen'], job_posts=c['job_posts'],
                job_rate=c['job_posts'] / c['posts_seen'], avg_views=c['avg_views'],
                spam_share=c['spam_share'], quality_score=score, tier=tier):
            added += 1
            if room and c['channel_id'] is not None and c['access_hash'] is not None:
                inserted = ctx.db.onboard_enqueue_with_peer(
                    [(c['username'], score, c['channel_id'], c['access_hash'])])
                if inserted:
                    ctx.db.log('tg_hashtag', 'enqueue', target=c['username'])
                    enqueued += 1
                    room -= 1
    if added:
        await ctx.notifier.send(f'#{tag}: {len(rows)} постов, {len(candidates)} реальных каналов, '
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
