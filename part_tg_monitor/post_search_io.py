"""Guarded, paced global post search with automatic channel add and owner notice."""
from __future__ import annotations

import asyncio
import json
import random
import re
from datetime import UTC, date, datetime, time, timedelta
from html import unescape

from aiogram import F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import config
from core.background import call_with_timeout, mark_progress
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.scoring import app_gate_profiles, default_queries, gate_profiles
from core.timeutils import local_day_start_utc, tz_of
from part_tg_monitor.channel_onboard import normalize
from part_tg_monitor.channel_preview import fetch_preview, parse_preview_html
from part_tg_monitor.hashtag_discovery import post_rows
from part_tg_monitor.hashtag_discovery_io import _check_flood_locked, _check_remains_locked
from part_tg_monitor.post_search import (
    aggregate_hits,
    build_notice,
    card_order,
    preview_eligible,
    preview_stats,
)
from part_tg_monitor.tg_cancel import reconnect_cancel_as_network

_RUN_LOCK = asyncio.Lock()
_ALERT_SEND_LOCK = asyncio.Lock()
_MANUAL_TASKS = set()
_REMOVE_TASKS = set()
_FAIL_REASON_MAX = 60
_PARTIAL_STOPS = ('network', 'error')
_ALERT_RETRY_SECONDS = 600


_ALERT_MAX_ENTRIES = 10
_ALERT_MAX_CHARS = 3500
_ALERT_HEADER = '…и ещё '
_ALERT_HEADER_END = ' более ранних уведомлений'
_RETRY_KEY = 'post_search_retry_at'


def _profile_queries(app, configured):
    if configured:
        return [q.strip() for q in configured if q.strip()]
    return default_queries({key: profile for key, profile in app_gate_profiles(app).items() if profile is not None})


def _read_json(ctx, key, expected):
    raw = ctx.db.get_meta(key)
    if not raw:
        return expected()
    try:
        value = json.loads(raw)
        if not isinstance(value, expected):
            raise ValueError('unexpected type')
        return value
    except (ValueError, TypeError):
        ctx.log.warning('[tg_post_search] invalid %s', key, exc_info=True)
        value = expected()
        if key == 'post_search_pending':
            _save_json(ctx, key, value)
        return value


def _save_json(ctx, key, value):
    ctx.db.set_meta(key, json.dumps(value, ensure_ascii=False))


def _parse_utc(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _retry_bound(day, tz):
    return datetime.combine(day + timedelta(days=1), time(12), tzinfo=tz).astimezone(UTC)


def _retry_at(wait_till, run_local_date, tz, jitter_seconds):
    at = wait_till.astimezone(UTC) + timedelta(seconds=jitter_seconds)
    return at if at <= _retry_bound(run_local_date, tz) else None


def _next_wake(now, daily_target, entry, tz, jitter_seconds):
    """Return the next target and its daily, retry, drop, or invalid mode."""
    if entry is None:
        return daily_target, 'daily'
    try:
        at = _parse_utc(entry['at'])
        day = date.fromisoformat(entry['day'])
        if at is None or at > _retry_bound(day, tz) or now.astimezone(UTC) > _retry_bound(day, tz):
            raise ValueError('invalid or expired retry')
    except (KeyError, TypeError, ValueError, OverflowError):
        return daily_target, 'invalid'
    if at <= now.astimezone(UTC):
        at = now.astimezone(UTC) + timedelta(seconds=jitter_seconds)
        if at > _retry_bound(day, tz):
            return daily_target, 'invalid'
    if daily_target.astimezone(UTC) <= at:
        return daily_target, 'drop'
    return at, 'retry'


async def _guard_alert(ctx):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text='Это был я — включить обратно', callback_data='psd:resume')]])
    try:
        await ctx.notifier.send('Квота поиска по постам снизилась неожиданно. '
                                'Поиск отключён до подтверждения.', reply_markup=keyboard)
        ctx.db.set_meta('post_search_guard_alert_pending', '')
    except Exception:
        ctx.log.warning('[tg_post_search] guard alert failed', exc_info=True)


async def _paid_guard(ctx):
    ctx.db.set_meta('post_search_paid_guard', 'paid')
    ctx.db.set_meta('post_search_guard_alert_pending', '1')
    await _guard_alert(ctx)


async def send_run_alert_pending(ctx):
    """Send a pending partial-run alert, retaining it on failure."""
    async with _ALERT_SEND_LOCK:
        text = ctx.db.get_meta('post_search_run_alert_pending')
        if not text:
            return False
        try:
            with reconnect_cancel_as_network():
                await ctx.notifier.send('…' + text[-4000:] if len(text) > 4000 else text)
        except Exception:
            ctx.log.warning('[tg_post_search] run alert failed', exc_info=True)
            return False
        current = ctx.db.get_meta('post_search_run_alert_pending') or ''
        if current.startswith(text):
            ctx.db.set_meta('post_search_run_alert_pending', current[len(text):].lstrip('\n'))
        return True


def _store_run_alert(ctx, text):
    """Append an alert to the pending queue without sending (safe on cancellation)."""
    pending = ctx.db.get_meta('post_search_run_alert_pending')
    entries = pending.split('\n\n') if pending else []
    dropped = 0
    if entries and entries[0].startswith(_ALERT_HEADER):
        header = entries.pop(0).removeprefix(_ALERT_HEADER).removesuffix(_ALERT_HEADER_END)
        try:
            dropped = max(0, int(header))
        except ValueError:
            ctx.log.warning('[tg_post_search] invalid alert header: %s', header)
    entries.append(text if len(text) <= _ALERT_MAX_CHARS else text[:_ALERT_MAX_CHARS - 1] + '…')

    def combined():
        header = [f'{_ALERT_HEADER}{dropped}{_ALERT_HEADER_END}'] if dropped else []
        return '\n\n'.join(header + entries)

    while len(entries) > 1 and (len(entries) > _ALERT_MAX_ENTRIES
                                or len(combined()) > _ALERT_MAX_CHARS):
        entries.pop(0)
        dropped += 1
    if len(combined()) > _ALERT_MAX_CHARS:
        limit = _ALERT_MAX_CHARS - len(combined()) + len(entries[0])
        entries[0] = entries[0][:limit - 1] + '…'
    ctx.db.set_meta('post_search_run_alert_pending', combined())


async def _queue_run_alert(ctx, text):
    _store_run_alert(ctx, text)
    await send_run_alert_pending(ctx)


async def _alert_partial_run(ctx, stats):
    if stats['stopped'] not in _PARTIAL_STOPS:
        return
    reason = 'обрыв связи' if stats['stopped'] == 'network' else 'ошибка'
    text = (f"⚠️ Поиск по постам прерван ({reason}): запросов {stats['queries']}, "
            f"страниц {stats['pages']}, постов {stats['posts']}, "
            f"кандидатов {stats['candidates']}, в карточке {stats['carded']}. "
            f"Квота: {stats['remains_before']} → {stats['remains_after']}.")
    if stats.get('card_already_sent'):
        text += ' Карточка уже была сегодня.'
    await _queue_run_alert(ctx, text)


async def search_query(ctx, client, query, stats):
    """Search one query, checking quota after each page; never request paid Stars."""
    from telethon.tl.functions.channels import SearchPostsRequest
    from telethon.tl.types import InputPeerChannel, InputPeerEmpty

    cfg = ctx.app.cfg.post_search
    timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
    rows = []
    rate, peer, offset = 0, InputPeerEmpty(), 0
    previous = None
    cutoff = datetime.now(UTC) - timedelta(days=cfg.max_age_days)
    for page in range(cfg.max_pages):
        if in_flood_backoff(ctx):
            return rows, 'flood'
        try:
            with reconnect_cancel_as_network():
                async with ctx.tg_onboard_lock:
                    if in_flood_backoff(ctx):
                        return rows, 'flood'
                    if page == 0:
                        if ctx.db.post_search_action_count_since('search_call', local_day_start_utc(ctx.app.cfg)) >= cfg.daily_queries:
                            return rows, 'cap'
                        previous, wait_till = await _check_flood_locked(client, timeout)
                        if stats['remains_before'] is None:
                            stats['remains_before'] = previous
                        stats['remains_after'] = previous
                        if previous is None or previous <= 0:
                            if previous == 0:
                                stats['quota_wait_till'] = wait_till.astimezone(UTC).isoformat() if wait_till else None
                            return rows, 'quota' if previous is not None else 'error'
                        ctx.db.log('tg_post_search', 'search_call', target=query)
                        stats['queries'] += 1
                    else:
                        before = await _check_remains_locked(client, timeout)
                        stats['remains_after'] = before
                        if before is None:
                            return rows, 'error'
                        if before != previous:
                            ctx.log.warning('[tg_post_search] quota changed between pages: %s -> %s',
                                            previous, before)
                            return rows, 'quota_changed'
                    result = await call_with_timeout(client(
                        SearchPostsRequest(query=query, offset_rate=rate, offset_peer=peer,
                                           offset_id=offset, limit=50),
                        flood_sleep_threshold=0), timeout)
                    stats['pages'] += 1
                    fresh_messages = [m for m in result.messages
                                      if getattr(m, 'date', None) and m.date >= cutoff]
                    page_rows = post_rows(fresh_messages, result.chats)
                    rows.extend({**row, 'query': query} for row in page_rows)
                    stats['posts'] += len(page_rows)
                    ctx.db.log('tg_post_search', 'page', target=query, detail=str(len(page_rows)))
                    after = await _check_remains_locked(client, timeout)
                    stats['remains_after'] = after
                    if after is None:
                        return rows, 'error'
                    paid = previous - after > (1 if page == 0 else 0)
                    previous = after
        except Exception as exc:
            if re.search(r'STARS|PAID', f'{type(exc).__name__} {exc}', re.I):
                ctx.log.warning('[tg_post_search] paid search requirement', exc_info=True)
                await _paid_guard(ctx)
                return rows, 'paid'
            seconds = flood_seconds(exc)
            if seconds is not None:
                set_flood_backoff(ctx, seconds)
            ctx.log.warning('[tg_post_search] search or quota check failed', exc_info=True)
            if seconds is not None:
                return rows, 'flood'
            if isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError, TimeoutError)):
                return rows, 'network'
            return rows, 'error'
        if paid:
            await _paid_guard(ctx)
            return rows, 'paid'
        dates = [m.date for m in result.messages if getattr(m, 'date', None)]
        if not result.messages or (dates and min(dates) < cutoff) or not getattr(result, 'next_rate', None):
            break
        last = result.messages[-1]
        cid = getattr(getattr(last, 'peer_id', None), 'channel_id', None)
        chat = next((c for c in result.chats if c.id == cid), None)
        if chat is None or getattr(chat, 'access_hash', None) is None:
            break
        rate, peer, offset = result.next_rate, InputPeerChannel(chat.id, chat.access_hash), last.id
        if page + 1 < cfg.max_pages:
            await asyncio.sleep(random.uniform(*cfg.page_delay_seconds))
    return rows, None


def _subscribers(html):
    match = re.search(r'<div class="tgme_page_extra">([^<]+)', html)
    return unescape(match.group(1)).strip() if match else None


async def run_post_search(ctx, client):
    """Run discovery once, auto-add the selected channels and send one owner notice."""
    stats = dict(ts=datetime.now(UTC).isoformat(), queries=0, pages=0, posts=0, hits=0,
                 candidates=0, previewed=0, carded=0, added=0, remains_before=None, remains_after=None,
                 stopped=None, card_already_sent=False, quota_wait_till=None)
    if _RUN_LOCK.locked():
        stats['stopped'] = 'running'
        return stats
    async with _RUN_LOCK:
        try:
            if ctx.db.get_meta('post_search_paid_guard'):
                if ctx.db.get_meta('post_search_guard_alert_pending'):
                    await _guard_alert(ctx)
                stats['stopped'] = 'paid_guard'
                return stats
            cfg = ctx.app.cfg.post_search
            queries = _profile_queries(ctx.app, cfg.queries)
            if not queries:
                ctx.log.warning('[tg_post_search] no target_roles in profiles')
            if queries:
                day = datetime.now(tz_of(ctx.app.cfg)).date().toordinal()
                start = (day * cfg.daily_queries) % len(queries)
                queries = (queries[start:] + queries[:start])[:cfg.daily_queries]
            rows = []
            for query in queries:
                found, stop = await search_query(ctx, client, query, stats)
                rows.extend(found)
                if stop:
                    stats['stopped'] = stop
                    break
            if stats['stopped'] in ('paid', 'flood', 'quota_changed'):
                return stats
            try:
                removed = (config.REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()
                           if config.REMOVED_CHANNELS_PATH.exists() else [])
            except OSError:
                ctx.log.warning('[tg_post_search] removed channels unavailable', exc_info=True)
                stats['stopped'] = stats['stopped'] or 'error'
                stats['card_already_sent'] = bool(ctx.db.post_search_action_count_since(
                    'card_sent', local_day_start_utc(ctx.app.cfg)))
                return stats
            rejected = _read_json(ctx, 'post_search_rejected', list)
            kw_profiles = gate_profiles(ctx)
            candidates = aggregate_hits(rows, ctx.app.cfg.tg_monitor.filter, profiles=kw_profiles,
                monitored=ctx.app.cfg.tg_monitor.channels, queued=ctx.db.onboard_list(),
                removed=removed, rejected=rejected, min_views=ctx.app.cfg.hashtag.min_views,
                broadcast_min_channels=ctx.app.cfg.hashtag.broadcast_min_channels)
            stats['hits'] = sum(c['hits'] for c in candidates)
            stats['candidates'] = len(candidates)
            ctx.db.log('tg_post_search', 'candidates', detail=str(len(candidates)))
            if ctx.db.post_search_action_count_since('card_sent', local_day_start_utc(ctx.app.cfg)):
                stats['card_already_sent'] = True
                stats['stopped'] = stats['stopped'] or 'card_already_sent'
                return stats
            selected = []
            preview_used = ctx.db.post_search_action_count_since(
                'preview', local_day_start_utc(ctx.app.cfg))
            for index, candidate in enumerate(candidates[:max(0, cfg.preview_cap - preview_used)]):
                if index or preview_used:
                    await asyncio.sleep(random.uniform(2, 5))
                try:
                    ctx.db.log('tg_post_search', 'preview', target=candidate['username'])
                    html = await asyncio.to_thread(fetch_preview, candidate['username'])
                    if not html:
                        continue
                    posts = parse_preview_html(html)
                    stats['previewed'] += 1
                    onboard = ctx.app.cfg.onboard
                    info = preview_stats(posts, ctx.app.cfg.tg_monitor.filter, profiles=kw_profiles,
                                         employer_hosts=onboard.aggregator_link_hosts)
                    limit = (None if normalize(candidate['username']) in onboard.aggregator_allow_channels
                             else onboard.aggregator_streak)
                    if preview_eligible(info, cfg, aggregator_streak_max=limit):
                        selected.append({**candidate, **info, 'subscribers': _subscribers(html),
                                         'tier': ctx.db.catalog_tier(candidate['username'])})
                except Exception:
                    ctx.log.warning('[tg_post_search] preview failed', exc_info=True)
            # Choices can arrive while web previews are being fetched.
            rejected_now = {normalize(name) for name in _read_json(ctx, 'post_search_rejected', list)}
            queued_now = {normalize(row['username']) for row in ctx.db.onboard_list()}
            selected = [c for c in selected if c['username'] not in rejected_now | queued_now]
            if ctx.db.post_search_action_count_since('card_sent', local_day_start_utc(ctx.app.cfg)):
                stats['card_already_sent'] = True
                stats['stopped'] = stats['stopped'] or 'card_already_sent'
                return stats
            selected = card_order(selected, cfg.card_max)
            # Trim for the worst case: every channel carries a failure line.
            while selected and len(build_notice(
                    selected, {c['username']: 'x' * _FAIL_REASON_MAX for c in selected},
                    cfg.card_max)[0]) > 3900:
                selected.pop()
            if selected:
                # Persist first: a failed add must stay pending for the manual retry button.
                pending = _read_json(ctx, 'post_search_pending', dict)
                pending.update({c['username']: c for c in selected})
                _save_json(ctx, 'post_search_pending', pending)
                failed = {}
                for candidate in selected:
                    ok, reason = _add_candidate(ctx, candidate, 'auto_add')
                    if ok:
                        stats['added'] += 1
                        pending.pop(candidate['username'], None)
                    else:
                        failed[candidate['username']] = reason or 'ошибка'
                _save_json(ctx, 'post_search_pending', pending)
                text, buttons = build_notice(selected, failed, cfg.card_max)
                markup = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
                    for row in buttons])
                # Channels are already added: the owner must learn about them either way.
                names = ', '.join('@' + c['username'] for c in selected
                                  if c['username'] not in failed) or 'ничего'
                fallback = (f'➕ Добавил на чтение из поиска по постам: {names} '
                            '(уведомление с кнопками не ушло; убрать — /unlisten @канал)')
                if failed:
                    fallback += '; не добавлены: ' + ', '.join('@' + name for name in failed)
                try:
                    await ctx.notifier.send(text, parse_mode='HTML', reply_markup=markup)
                except asyncio.CancelledError:
                    # The adds happened: keep the alert and consume the day before leaving.
                    _store_run_alert(ctx, fallback)
                    stats['carded'] = len(selected)
                    ctx.db.log('tg_post_search', 'card_sent', detail=str(len(selected)))
                    raise
                except Exception:
                    ctx.log.warning('[tg_post_search] notice failed', exc_info=True)
                    await _queue_run_alert(ctx, fallback)
                stats['carded'] = len(selected)
                ctx.db.log('tg_post_search', 'card_sent', detail=str(len(selected)))
            return stats
        except asyncio.CancelledError:
            stats['stopped'] = 'cancelled'
            raise
        except Exception:
            stats['stopped'] = 'error'
            raise
        finally:
            _save_json(ctx, 'post_search_last_run', stats)


def _add_candidate(ctx, candidate, action='auto_add'):
    """Put a candidate into the catalog and the pull queue using its search peer.

    Returns ``(ok, reason)``. A failure is not a verdict: it is logged and reported,
    never written to ``post_search_rejected``. No username resolution happens here.
    """
    name = normalize(candidate.get('username'))
    try:
        ctx.db.insert_hashtag_catalog_channel(name, source='tg_post_search',
            channel_id=str(candidate['peer_id']), title=candidate['title'],
            posts_seen=candidate['posts_in_preview'], job_rate=candidate['hr_vacancy_share'],
            avg_views=candidate['avg_views'])
        queued = ctx.db.onboard_enqueue_with_peer(
            [(name, 50.0, candidate['peer_id'], candidate['access_hash'])])
    except Exception as exc:
        ctx.log.warning('[tg_post_search] cannot add @%s', name, exc_info=True)
        return False, type(exc).__name__[:_FAIL_REASON_MAX]
    try:
        # Zero inserted rows means the channel is already in the queue: not a failure.
        ctx.db.log('tg_post_search', action, target=name,
                   detail=None if queued else 'already_queued')
    except Exception:
        # The channel is queued; a journal failure must not turn it into a failed add.
        ctx.log.warning('[tg_post_search] cannot log %s @%s', action, name, exc_info=True)
    return True, None


async def handle_post_search_choice(ctx, action, username):
    """Persist an owner's add/reject choice; return a callback response."""
    name = normalize(username)
    pending = _read_json(ctx, 'post_search_pending', dict)
    candidate = pending.get(name)
    if not candidate:
        return 'Уже обработано или карточка устарела'
    if action == 'no':
        rejected = _read_json(ctx, 'post_search_rejected', list)
        if name not in rejected:
            rejected.append(name)
            _save_json(ctx, 'post_search_rejected', rejected)
        ctx.db.log('tg_post_search', action, target=name)
    elif action == 'add':
        ok, _ = _add_candidate(ctx, candidate, 'add')
        if not ok:
            return 'Не удалось добавить, повтори позже'
    else:
        return 'Неизвестное действие'
    pending.pop(name)
    _save_json(ctx, 'post_search_pending', pending)
    return 'добавлен в чтение' if action == 'add' else 'Канал отклонён'


def _onboard_row(ctx, name):
    return next((row for row in ctx.db.onboard_list()
                 if normalize(row['username']) == name), None)


async def _remove_worker(ctx, name):
    """Stop reading a channel under the onboarding lock; pull mode never unsubscribes."""
    try:
        async with ctx.tg_onboard_lock:
            row = _onboard_row(ctx, name)
            if row is None or row['status'] == 'left':
                return
            await ctx.tg_unlisten_channel(name, False, last_error='post_search_removed')
        ctx.db.log('tg_post_search', 'rm', target=name)
    except Exception:
        ctx.log.warning('[tg_post_search] cannot remove @%s', name, exc_info=True)
        try:
            await ctx.notifier.send(f'Не удалось убрать @{name}; нажми «убрать» ещё раз позже.')
        except Exception:
            ctx.log.warning('[tg_post_search] remove failure alert failed', exc_info=True)


async def handle_post_search_remove(ctx, username):
    """Reject an auto-added channel and stop reading it in the background; return a toast."""
    name = normalize(username)
    rejected = _read_json(ctx, 'post_search_rejected', list)
    if name not in rejected:
        rejected.append(name)
        _save_json(ctx, 'post_search_rejected', rejected)
    row = _onboard_row(ctx, name)
    if row is None or row['status'] == 'left':
        return 'Уже убран'
    if (getattr(ctx, 'tg_unlisten_channel', None) is None
            or getattr(ctx, 'tg_onboard_lock', None) is None):
        # The row stays non-left, so the next press tries to unlisten again.
        return 'Не удалось снять (мониторинг недоступен), повтори'
    task = asyncio.create_task(_remove_worker(ctx, name))
    _REMOVE_TASKS.add(task)
    task.add_done_callback(_REMOVE_TASKS.discard)
    return f'Убираю @{name} из чтения'


def register_post_search_handlers(ctx):
    """Register owner-only choice/remove, guard reset and manual search handlers."""
    @ctx.notifier.dp.callback_query(F.data.startswith('psd:'), F.from_user.id == ctx.notifier.owner_id)
    async def choice(cb):
        parts = cb.data.split(':')
        if parts == ['psd', 'resume']:
            ctx.db.set_meta('post_search_paid_guard', '')
            ctx.db.set_meta('post_search_guard_alert_pending', '')
            ctx.db.log('tg_post_search', 'guard_reset')
            await cb.answer('Включено')
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                ctx.log.warning('[tg_post_search] cannot remove guard keyboard', exc_info=True)
        elif len(parts) == 3 and parts[1] in ('add', 'no', 'rm'):
            if parts[1] == 'rm':
                await cb.answer(await handle_post_search_remove(ctx, parts[2]))
            else:
                await cb.answer(await handle_post_search_choice(ctx, parts[1], parts[2]))

    @ctx.notifier.dp.message(Command('post_search'), F.from_user.id == ctx.notifier.owner_id)
    async def manual(message):
        client = getattr(ctx, 'tg_client', None)
        if client is None:
            await message.answer('Telegram недоступен')
            return
        if _RUN_LOCK.locked() or any(not task.done() for task in _MANUAL_TASKS):
            await message.answer('Поиск по постам уже идёт')
            return

        async def run_manual():
            try:
                stats = await run_post_search(ctx, client)
                stop_reason = {
                    None: 'нет', 'running': 'поиск уже идёт', 'paid_guard': 'защита квоты',
                    'paid': 'снижение квоты', 'flood': 'ограничение Telegram',
                    'error': 'ошибка', 'network': 'обрыв связи', 'cancelled': 'отменён',
                    'quota': 'квота исчерпана', 'cap': 'дневной лимит',
                    'quota_changed': 'квота изменилась',
                    'card_already_sent': 'карточка уже была сегодня',
                }.get(stats['stopped'], 'неизвестная причина')
                if stats.get('card_already_sent') and stats['stopped'] != 'card_already_sent':
                    stop_reason += '; карточка уже была сегодня'
                quota_line = ''
                if stats['stopped'] == 'quota':
                    wait = _parse_utc(stats.get('quota_wait_till'))
                    quota_line = (f"\nКвота поиска вернётся ~{wait.astimezone(tz_of(ctx.app.cfg)):%d.%m %H:%M} (местное время)."
                                  if wait else '\nКогда вернётся квота — Telegram не сообщил.')
                await _queue_run_alert(ctx,
                    f"Поиск по постам завершён: запросов: {stats['queries']}, "
                    f"страниц: {stats['pages']}, постов: {stats['posts']}, "
                    f"совпадений: {stats['hits']}, кандидатов: {stats['candidates']}, "
                    f"превью: {stats['previewed']}, в карточке: {stats['carded']}, "
                    f"добавлено: {stats.get('added', 0)}, "
                    f"остановка: {stop_reason}{quota_line}")
            except Exception:
                ctx.log.warning('[tg_post_search] manual run failed', exc_info=True)
                await _queue_run_alert(ctx, 'Ошибка поиска по постам')

        task = asyncio.create_task(run_manual())
        _MANUAL_TASKS.add(task)
        task.add_done_callback(_MANUAL_TASKS.discard)
        await message.answer('Поиск по постам запущен…')


async def post_search_loop(ctx, client):
    """Run at most once per local day at the configured hour plus jitter."""
    while True:
        await send_run_alert_pending(ctx)
        mark_progress(ctx, 'tg_post_search', 'ожидание')
        now = datetime.now(tz_of(ctx.app.cfg))
        cfg = ctx.app.cfg.post_search
        target = now.replace(hour=cfg.run_hour_local, minute=0, second=0, microsecond=0)
        target += timedelta(minutes=random.uniform(0, cfg.jitter_minutes))
        if target <= now:
            target += timedelta(days=1)
        raw = ctx.db.get_meta(_RETRY_KEY)
        try:
            entry = json.loads(raw) if raw else None
            if raw and not isinstance(entry, dict):
                raise ValueError('unexpected type')
        except (ValueError, TypeError):
            entry = {}
        target, mode = _next_wake(
            now, target, entry, tz_of(ctx.app.cfg), random.uniform(60, 300))
        retry = mode == 'retry'
        if mode in ('drop', 'invalid'):
            if mode == 'invalid':
                ctx.log.warning('[tg_post_search] invalid or expired retry')
            ctx.db.set_meta(_RETRY_KEY, '')
        remaining = (target.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
        while remaining > 0:
            chunk = min(remaining, _ALERT_RETRY_SECONDS)
            mark_progress(ctx, 'tg_post_search', 'ожидание повтора' if retry else 'ожидание', delay=remaining)
            await asyncio.sleep(chunk)
            remaining -= chunk
            await send_run_alert_pending(ctx)
        if retry:
            ctx.db.set_meta(_RETRY_KEY, '')
        mark_progress(ctx, 'tg_post_search', 'поиск (повтор)' if retry else 'поиск')
        try:
            stats = await run_post_search(ctx, client)
        except Exception as exc:
            saved = _read_json(ctx, 'post_search_last_run', dict)
            await _queue_run_alert(
                ctx, f"⚠️ Поиск по постам упал при обработке ({type(exc).__name__}): "
                f"запросов {saved.get('queries', 0)}, страниц {saved.get('pages', 0)}, "
                f"постов {saved.get('posts', 0)}; карточка могла не уйти.")
            raise
        await _alert_partial_run(ctx, stats)
        if stats['stopped'] == 'quota':
            if stats['queries'] > 0:
                ctx.log.info('[tg_post_search] quota exhausted after %s queries; no retry', stats['queries'])
            elif retry:
                ctx.log.warning('[tg_post_search] retry stopped: quota 0')
            else:
                wait = _parse_utc(stats.get('quota_wait_till'))
                if wait is None:
                    ctx.log.warning('[tg_post_search] quota 0 without wait_till; next daily run')
                else:
                    day = target.astimezone(tz_of(ctx.app.cfg)).date()
                    at = _retry_at(wait, day, tz_of(ctx.app.cfg), random.uniform(60, 300))
                    if at is None:
                        ctx.log.warning('[tg_post_search] quota retry exceeds bound')
                    else:
                        _save_json(ctx, _RETRY_KEY, {'at': at.isoformat(), 'day': day.isoformat()})
                        ctx.log.info('[tg_post_search] quota retry scheduled at %s', at.isoformat())
