"""Previous local day's activity, with a pure presentation layer."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, time, timedelta, tzinfo

from core.autopilot import effective_mode, shadow_ready, shadow_stats
from core.scoring import best_key_from_scores


def profile_breakdown(score_jsons, habr_best_keys, linkedin_best_keys=()) -> dict[str, int]:
    result = {}
    for raw in score_jsons:
        try:
            key = best_key_from_scores(json.loads(raw))
        except (ValueError, TypeError):
            continue
        if isinstance(key, str) and key:
            result[key] = result.get(key, 0) + 1
    for key in (*habr_best_keys, *linkedin_best_keys):
        if isinstance(key, str) and key:
            result[key] = result.get(key, 0) + 1
    return result


def avg(values) -> float:
    return sum(values) / len(values) if values else 0.0


def fmt_delta(value, average) -> str:
    if average is None or (average == 0 and value == 0):
        return ""
    v, a = round(value, 1), round(average, 1)
    if v == a:
        return " (= ср. 7д)"
    return f" ({'↑' if v > a else '↓'} к ср. 7д {average:.1f})"


def is_empty_day(day_funnel, counts) -> bool:
    return not any([day_funnel.get('tg', {}).get('seen', 0),
                    day_funnel.get('hh', {}).get('scanned', 0), counts.get('habr_seen', 0),
                    counts.get('linkedin_seen', 0),
                    *(counts.get(k, 0) for k in ('hh_sent_bot', 'hh_sent_manual', 'tg_dm', 'tg_email', 'ext_manual')),
                    *counts.get('outcomes', {}).values()])


def _optional_blocks(data: dict) -> list[str]:
    c = data['counts']
    blocks = []
    pending = data.get('invites', {}).get('pending', 0)
    if pending:
        blocks.append(f"⏳ HH-приглашений ждут подтверждения: {pending} — /invites")
    nr = data.get('no_reaction', {})
    if nr.get('total', 0) or nr.get('silence', 0) or c.get('needs_manual', 0) or c.get('deferred', 0):
        blocks.append(f"⏳ Ждут тебя\n  Без реакции (старше {data['no_reaction_days']} дн.): {nr.get('total', 0)} · тишина после отклика {nr.get('silence', 0)}\n  Руками (needs_manual): {c.get('needs_manual', 0)}\n  📌 Отложено: {c.get('deferred', 0)}")
    failures = data.get('failures', [])
    if failures:
        blocks.append("⚠️ Сбои\n" + "\n".join(f"  {line}" for line in failures))
    channels = c.get('new_channels', {})
    if any(channels.values()):
        blocks.append(f"🆕 Новые каналы: discovery {channels.get('discovery', 0)} · хэштеги {channels.get('hashtag', 0)} · подключено {channels.get('onboarded', 0)}")
    auto = data.get('autopilot')
    if auto and auto['mode'] == 'on':
        blocks.append(f"🤖 Автопилот TG: отправил вчера {auto['sent']}")
    elif auto and auto['mode'] == 'shadow':
        stats = auto['shadow']
        percent = '—' if stats['precision'] is None else f"{stats['precision']:.0%}"
        line = (f"🤖 Тень автопилота ({auto['window']} дн): отправил бы {stats['would_send']}"
                f" · совпало с тобой {stats['agreed']}/{stats['decided']} ({percent})"
                f" · ты отправил, а он нет: {stats['missed']} · заблокировал {stats['blocked']}")
        reasons = ', '.join(f'{name} {count}' for name, count in stats.get('top_reasons', [])[:3])
        if reasons:
            line += ' · отказы: ' + reasons
        blocks.append(line + (' · ✅ можно включать' if auto['ready'] else ''))
    return blocks


def render_summary(data: dict) -> str:
    f, c = data['funnel'], data['counts']
    if is_empty_day(f, c):
        return '\n\n'.join([f"🤖 Сводка за {data['date']}: работал, новых 0.", *_optional_blocks(data)])
    history = data.get('history', [])
    def delta(value, getter):
        return fmt_delta(value, avg([getter(h) for h in history]) if history else None)
    tg, hh = f['tg'], f['hh']
    blocks = [f"🤖 Сводка за {data['date']}",
              "📥 Нашёл\n"
              f"  TG: постов {tg['seen']} → вакансий {tg['relevant']}{delta(tg['relevant'], lambda h: h['funnel']['tg']['relevant'])}\n"
              f"  HH: проверено {hh['scanned']} → мэтчей {hh['matched']}{delta(hh['matched'], lambda h: h['funnel']['hh']['matched'])}"]
    if data.get('habr_enabled'):
        blocks[-1] += f"\n  Habr: {c.get('habr_seen', 0)} → мэтчей {c.get('habr_matched', 0)}"
    if data.get('linkedin_enabled'):
        blocks[-1] += f"\n  LinkedIn: {c.get('linkedin_seen', 0)} → мэтчей {c.get('linkedin_matched', 0)}"
    profiles = data.get('profiles', {})
    if profiles:
        blocks[-1] += "\n  По профилям: " + ' · '.join(f"{k} {v}" for k, v in sorted(profiles.items(), key=lambda item: (-item[1], item[0])))
    bot, manual, dm, email, ext = (c.get(k, 0) for k in ('hh_sent_bot', 'hh_sent_manual', 'tg_dm', 'tg_email', 'ext_manual'))
    applied = bot + manual + dm + email + ext
    outcomes = c.get('outcomes', {})
    if applied or any(outcomes.values()):
        blocks.append("📤 Сделано\n"
                      f"  Отклики: HH {bot + manual} (бот {bot} · руками {manual}) · TG-ЛС {dm} · email {email} · по ссылке {ext}{delta(applied, lambda h: h['applied'])}\n"
                      f"  💬 Ответили (без итога): {outcomes.get('reply', 0)} · собесы (подтверждённые) {outcomes.get('interview', 0)} · офферы {outcomes.get('offer', 0)} · отказы {outcomes.get('reject', 0)}")
    blocks.extend(_optional_blocks(data))
    return '\n\n'.join(blocks)


def failure_lines(
    hh_blocked_since: str | None, tg_flood_until: str | None, now: datetime,
    tz: tzinfo, log: logging.Logger | None = None, *, events: dict[str, int] | None = None,
) -> list[str]:
    lines = []
    labels = (('flood_wait', 'FloodWait TG'), ('captcha', 'капча HH'),
              ('relogin', 'разлогин HH'), ('analysis_unparsed', 'анализ LLM не распознан'),
              ('auto_deferred', 'авто-отложено HH'))
    parts = [f'{label} {events[key]}' for key, label in labels if events and events.get(key)]
    if parts:
        lines.append('За вчера: ' + ' · '.join(parts))
    if hh_blocked_since:
        try:
            blocked = datetime.fromisoformat(hh_blocked_since)
            if blocked.tzinfo is None:
                blocked = blocked.replace(tzinfo=UTC)
            since = f" с {blocked.astimezone(tz):%d.%m %H:%M}"
        except (ValueError, TypeError):
            if log:
                log.warning('[daily_summary] invalid HH blocked time: %r', hh_blocked_since)
            since = ''
        lines.append(f"HH на паузе (капча/разлогин){since} — /hh_on после решения")
    if tg_flood_until:
        try:
            until = datetime.fromisoformat(tg_flood_until)
            if until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            if until > now:
                lines.append(f"TG: пауза FloodWait до {until.astimezone(tz):%d.%m %H:%M}")
        except (ValueError, TypeError):
            if log:
                log.warning('[daily_summary] invalid TG FloodWait time: %r', tg_flood_until)
    return lines


def should_send(now_local: datetime, send_hhmm: str, last_sent_date: str | None) -> bool:
    hour, minute = map(int, send_hhmm.split(':'))
    return now_local.time().replace(tzinfo=None) >= time(hour, minute) and last_sent_date != now_local.date().isoformat()


_send_lock = asyncio.Lock()
_tasks = set()


def _start_task(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def summary_keyboard():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='📌 Отложенные', callback_data='dsum:deferred'),
        InlineKeyboardButton(text='📊 Подробно', callback_data='dsum:metrics')]])


def collect(ctx) -> dict:
    from core.metrics import no_reaction_cutoff
    from core.timeutils import local_day_bounds_utc, tz_of
    cfg, db = ctx.app.cfg, ctx.db
    s, u, date = local_day_bounds_utc(cfg, -1)
    counts = db.daily_summary_counts(s, u)
    history = []
    for offset in range(-8, -1):
        start, until, _ = local_day_bounds_utc(cfg, offset)
        day_counts = db.daily_summary_counts(start, until)
        history.append({'funnel': db.funnel(start, until),
                        'applied': sum(day_counts[k] for k in ('hh_sent_bot', 'hh_sent_manual', 'tg_dm', 'tg_email', 'ext_manual'))})
    now = datetime.now(tz_of(cfg))
    try:
        acfg = cfg.tg_outreach
        mode = effective_mode(cfg.general.autopilot, bool(db.get_meta('tg_autopilot_stopped')))
        since = (datetime.now(UTC) - timedelta(days=acfg.shadow_window_days)).isoformat()
        stats = shadow_stats(db.tg_autopilot_shadow_rows(since), datetime.now(UTC), acfg.shadow_silence_days)
        autopilot = {'mode': mode, 'sent': int(db.get_meta('tg_outreach_auto_sent:' + date) or 0),
                     'shadow': stats, 'ready': shadow_ready(stats, acfg.shadow_min_samples, acfg.shadow_target),
                     'window': acfg.shadow_window_days}
    except Exception:
        ctx.log.warning('[daily_summary] не удалось собрать данные автопилота', exc_info=True)
        autopilot = None
    return {'autopilot': autopilot, 'date': date, 'funnel': db.funnel(s, u), 'counts': counts, 'invites': db.invite_counts(),
            'history': history,
            'profiles': profile_breakdown(
                counts['profile_scores'], counts['habr_best_keys'], counts.get('linkedin_best_keys', ()),
            ),
            'habr_enabled': cfg.habr.enabled,
            'linkedin_enabled': getattr(getattr(cfg, 'linkedin', None), 'enabled', False),
            'no_reaction': db.no_reaction(no_reaction_cutoff(now, cfg.metrics.no_reaction_days), cfg.metrics.no_reaction_since),
            'no_reaction_days': cfg.metrics.no_reaction_days,
            'failures': failure_lines(db.get_meta('hh_blocked'), db.get_meta('tg_flood_until_utc'),
                                      now, tz_of(cfg), ctx.log, events=db.failure_event_counts(s, u))}


async def send_daily_summary(ctx, *, force=False) -> bool:
    from core.timeutils import tz_of
    async with _send_lock:
        try:
            now = datetime.now(tz_of(ctx.app.cfg))
            if not force and not should_send(now, ctx.app.cfg.metrics.daily_summary_time, ctx.db.get_meta('daily_summary_last')):
                return False
            text = await asyncio.to_thread(lambda: render_summary(collect(ctx)))
            await ctx.notifier.send(text, parse_mode=None, reply_markup=summary_keyboard())
            if not force:
                ctx.db.set_meta('daily_summary_last', now.date().isoformat())
            return True
        except Exception:
            ctx.log.exception('[daily_summary] send failed')
            if not force:
                try:
                    today = datetime.now(tz_of(ctx.app.cfg)).date().isoformat()
                    if ctx.db.get_meta('daily_summary_fail_alert') != today:
                        await ctx.notifier.send('⚠️ Не удалось отправить ежедневную сводку.', parse_mode=None)
                        ctx.db.set_meta('daily_summary_fail_alert', today)
                except Exception:
                    ctx.log.warning('[daily_summary] failure alert failed', exc_info=True)
            return False


async def start_no_reaction(ctx):
    from core.metrics import no_reaction_cutoff

    cfg = ctx.app.cfg
    days = cfg.metrics.no_reaction_days

    def collect_items():
        cutoff = no_reaction_cutoff(datetime.now(UTC), days)
        since = cfg.metrics.no_reaction_since
        return ctx.db.no_reaction_items(cutoff, since), ctx.db.no_reaction(cutoff, since)['total']

    items, total = await asyncio.to_thread(collect_items)
    from part_hh.runner import show_no_reaction
    _start_task(show_no_reaction(ctx, items, total, days))


async def setup(ctx):
    from aiogram import F
    from aiogram.filters import Command

    from core.metrics import render_metrics
    from core.timeutils import tz_of
    cfg = ctx.app.cfg
    if not cfg.metrics.daily_summary_enabled:
        ctx.log.info('[daily_summary] disabled')
        return
    hour, minute = map(int, cfg.metrics.daily_summary_time.split(':'))
    from core.background import defer_until_ready
    defer_until_ready(ctx, 'job:daily_summary', lambda: ctx.scheduler.add_job(send_daily_summary, 'cron', hour=hour, minute=minute, timezone=tz_of(cfg), args=[ctx], id='daily_summary', replace_existing=True))
    defer_until_ready(ctx, 'job:daily_summary_catchup', lambda: ctx.scheduler.add_job(send_daily_summary, 'interval', minutes=30, args=[ctx], id='daily_summary_catchup', replace_existing=True))
    defer_until_ready(ctx, 'daily_summary_initial', lambda: asyncio.get_running_loop().call_later(60, lambda: _start_task(send_daily_summary(ctx))))
    dp = ctx.notifier.dp
    owner = F.from_user.id == ctx.notifier.owner_id

    async def deferred(cb):
        from part_hh.runner import show_deferred
        await cb.answer()
        _start_task(show_deferred(ctx))

    async def noreact(cb):
        await cb.answer()
        await start_no_reaction(ctx)

    async def metrics(cb):
        await cb.answer()
        text = await asyncio.to_thread(render_metrics, ctx)
        await ctx.notifier.send(text, parse_mode=None)

    async def summary(msg):
        await send_daily_summary(ctx, force=True)

    dp.callback_query.register(deferred, F.data == 'dsum:deferred', owner)
    dp.callback_query.register(noreact, F.data == 'dsum:noreact', owner)
    dp.callback_query.register(metrics, F.data == 'dsum:metrics', owner)
    dp.message.register(summary, Command('summary'), owner)
