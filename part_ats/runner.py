"""Collection, scoring and delivery of open board vacancies."""
import asyncio
import json
import math
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.background import background_sleep, mark_progress
from core.language_req import capped_analysis, language_settings, required_for
from core.relocation import office_format
from core.remote_geo import country_resolver, geo_eligible_profiles
from core.repeat_rule import is_repeat, text_head
from core.scoring import threshold_for_key
from core.scoring_v2 import format_accepting_profiles
from core.scoring_v2_shadow import v2_of, v2_warnings
from core.scoring_v2_shadow_io import scores_from_json, v2_button_row, with_v2
from core.timeutils import local_day_bounds_utc, local_hour
from core.vacancy_key import norm_key
from part_ats.logic import (
    format_card,
    is_fresh,
    location_verdict,
    next_sleep_seconds,
    scoring_text,
    title_gate,
)
from part_ats.sources import REMOTE_ONLY_SOURCES, BoardUnavailable, BoardVacancy, make_sources
from part_habr.runner import _analyze, _UnparsedAnalysis
from part_linkedin.logic import (
    backoff_hours_for,
    default_queries,
    last_pass_due,
    profile_country_set,
)

_LOCK = asyncio.Lock()


def card_kb(ident, url, scores=None):
    rows = [[InlineKeyboardButton(text='🔗 Открыть', url=url),
             InlineKeyboardButton(text='✅ Откликнулся вручную', callback_data=f'atsapplied:{ident}')],
            [InlineKeyboardButton(text='📌 Отложить', callback_data=f'atsdefer:{ident}'),
             InlineKeyboardButton(text='👎 Не интересно', callback_data=f'atsskip:{ident}')]]
    extra = v2_button_row('ats', ident, scores)
    if extra:
        rows.append(extra)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _vacancy(row):
    return BoardVacancy(row['source'], row['ext_id'], row['title'] or '', row['company'] or '',
                        tuple(json.loads(row['locations'] or '[]')), row['url'] or '', row['posted_at'],
                        row['salary'], row['description'])


def ats_card_minimal(row):
    from part_ats.sources import SOURCE_SITES, SOURCE_TITLES
    source = SOURCE_TITLES[row['source']]
    return f"🌍 {source}: {row['title'] or 'вакансия'}\n{row['company'] or ''}\n{row['url'] or ''}\nИсточник: {source} ({SOURCE_SITES[row['source']]})"


def ats_card(ctx, row):
    vac = _vacancy(row)
    info = json.loads(row['analysis_info'] or '{}')
    info.setdefault('score', row['best_score'])
    hh = ctx.db.hh_status_by_key(row['norm_key'])
    habr = ctx.db.habr_status_by_key(row['norm_key']) if hh is None else None
    status = f'HH (статус: {hh})' if hh is not None else f'Хабр (статус: {habr})' if habr is not None else None
    v2 = v2_of(scores_from_json(row['match_scores']))
    return format_card(vac, info, geo_unknown=bool(row['geo_unknown']), dup_status=status,
                       v2_score=v2['score'] if v2 else None, v2_warnings=v2_warnings(v2) if v2 else ())


async def _deliver(ctx, row, counts):
    ident = row['id']
    cfg = ctx.app.cfg.ats
    since = (datetime.now(UTC) - timedelta(days=cfg.dedup_window_days)).isoformat()
    def repeat_record(item):
        return {'company': item['company'], 'title': item['title'],
                'text_head': text_head(item['description'], cfg.dedup_text_words),
                'date': item['posted_at'] or item['created_at']}
    if any(is_repeat(repeat_record(row), repeat_record(peer), window_days=cfg.dedup_window_days,
                     min_words=cfg.dedup_min_words, min_overlap=cfg.dedup_text_overlap) is True
           for peer in ctx.db.ats_delivered_peers(row['norm_key'], ident, since)):
        ctx.db.ats_set_status(ident, ('matched',), 'duplicate')
        return
    try:
        await ctx.notifier.send(ats_card(ctx, row), reply_markup=card_kb(ident, row['url'], scores_from_json(row['match_scores'])))
        ctx.db.ats_mark_delivered(ident)
        counts['sent'] += 1
    except Exception as exc:
        counts['errors'] += 1
        ctx.log.warning('[ats] delivery failed: %s', type(exc).__name__)


def _timestamp(ctx, key):
    raw = ctx.db.get_meta(key)
    if not raw:
        return None
    try:
        date = datetime.fromisoformat(raw)
        return date if date.tzinfo else date.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        ctx.log.warning('[ats] invalid timestamp for %s', key)
        return None


def _request_budget(ctx):
    logged = False
    invalid_logged = False
    def budget():
        nonlocal logged, invalid_logged
        key = f'ats_requests:{local_day_bounds_utc(ctx.app.cfg)[2]}'
        raw = ctx.db.get_meta(key)
        try:
            count = int(raw) if raw is not None else 0
            if count < 0:
                raise ValueError
        except (TypeError, ValueError):
            if not invalid_logged:
                ctx.log.warning('[ats] invalid daily request counter')
                invalid_logged = True
            return False
        if count >= ctx.app.cfg.ats.max_requests_per_day:
            if not logged:
                ctx.log.info('[ats] daily request budget exhausted')
                logged = True
            return False
        ctx.db.set_meta(key, str(count + 1))
        return True
    return budget


async def run_ats_pass(ctx):
    async with _LOCK:
        cfg = ctx.app.cfg.ats
        counts = dict.fromkeys(('new', 'filtered', 'scored', 'sent', 'errors', 'pending'), 0)
        if not cfg.enabled:
            return counts
        profiles = getattr(ctx.app, 'profiles', None) or {'default': ctx.app.profile}
        allowed = profile_country_set(profiles, ctx.app.cfg)
        resolver = country_resolver(ctx.app.cfg)
        filter_cfg = ctx.app.cfg.tg_monitor.filter
        queries = default_queries(profiles)
        budget = _request_budget(ctx)
        for source in make_sources(ctx.app.cfg):
            now = datetime.now(UTC)
            until = _timestamp(ctx, f'ats_backoff_until:{source.name}')
            if until and until > now:
                continue
            if source.name == 'jobicy':
                last = ctx.db.get_meta('ats_last_fetch:jobicy')
                state, remaining = last_pass_due(last, now, 1)
                if state == 'future':
                    ctx.log.warning('[ats] Jobicy last fetch in future')
                    ctx.db.set_meta('ats_last_fetch:jobicy', now.isoformat())
                    continue
                if state == 'invalid':
                    ctx.log.warning('[ats] invalid Jobicy last fetch')
                if remaining > 0:
                    continue
                source.known = lambda ids: ctx.db.ats_seen_ids('jobicy', ids)
                ctx.db.set_meta('ats_last_fetch:jobicy', datetime.now(UTC).isoformat())
            try:
                source.budget = budget
                vacancies = await asyncio.to_thread(source.fetch, queries)
            except BoardUnavailable as exc:
                try:
                    streak = max(0, int(ctx.db.get_meta(f'ats_backoff_streak:{source.name}') or 0)) + 1
                except (TypeError, ValueError):
                    ctx.log.warning('[ats] invalid backoff streak')
                    streak = 1
                retry = exc.retry_after
                delay = (min(retry, 86400) if isinstance(retry, (int, float)) and math.isfinite(retry) and retry >= 0
                         else backoff_hours_for(streak, cfg.backoff_steps_hours) * 3600)
                ctx.db.set_meta(f'ats_backoff_streak:{source.name}', str(streak))
                ctx.db.set_meta(f'ats_backoff_until:{source.name}', (datetime.now(UTC) + timedelta(seconds=delay)).isoformat())
                ctx.log.warning('[ats] %s unavailable: %s', source.name, exc)
                counts['errors'] += 1
                continue
            ctx.db.set_meta(f'ats_backoff_streak:{source.name}', '0')
            seen = ctx.db.ats_seen_ids(source.name, [v.ext_id for v in vacancies])
            for vac in vacancies:
                if vac.ext_id in seen:
                    continue
                geo = location_verdict(vac.locations, allowed, resolver, cfg.region_aliases, cfg.anywhere_words, ctx.app.cfg)
                reason = ('stale' if not is_fresh(vac, cfg.max_age_days, now) else
                          'title' if not title_gate(vac.title, profiles, filter_cfg.stop_words, filter_cfg.negation) else
                          'geo' if geo is False else None)
                fields = asdict(vac)
                fields.update(locations=json.dumps(vac.locations, ensure_ascii=False), norm_key=norm_key(vac.company, vac.title),
                              geo_unknown=int(geo is None), reason=reason)
                if ctx.db.ats_insert(fields, 'filtered' if reason else 'pending'):
                    counts['new'] += 1
                    counts['filtered'] += bool(reason)
        for row in ctx.db.ats_undelivered(cfg.max_details):
            await _deliver(ctx, row, counts)
        for row in ctx.db.ats_pending(cfg.max_details):
            if ctx.textgen is None:
                ctx.log.warning('[ats] textgen unavailable; pending retained')
                break
            vac = _vacancy(row)
            passing = title_gate(vac.title, profiles, filter_cfg.stop_words, filter_cfg.negation)
            eligible = {key: profiles[key] for key in passing}
            reason = 'title' if not eligible else None
            remote_only = vac.source in REMOTE_ONLY_SOURCES
            if eligible and not remote_only:
                cut = office_format(f'{vac.title}\n{vac.description or ""}')
                if cut:
                    eligible = format_accepting_profiles(eligible, cut)
                if not eligible:
                    reason = 'format'
            if eligible:
                eligible, _ = geo_eligible_profiles(eligible, f'{vac.title}\n{vac.description or ""}', ctx.app.cfg,
                                                    location=', '.join(vac.locations))
                if not eligible:
                    reason = 'geo_text'
            if not eligible:
                ctx.db.ats_set_status(row['id'], ('pending',), 'filtered', reason=reason)
                counts['filtered'] += 1
                continue
            text = scoring_text(vac)
            try:
                scores, info = await _analyze(ctx, text, eligible)
            except _UnparsedAnalysis:
                ctx.log.warning('[ats] unparsed analysis')
                ctx.db.ats_bump_attempt(row['id'], cfg.max_attempts)
                counts['errors'] += 1
                continue
            except Exception as exc:
                ctx.log.warning('[ats] analysis failed: %s', type(exc).__name__)
                ctx.db.ats_bump_llm_error(row['id'], cfg.max_llm_errors)
                counts['errors'] += 1
                break
            required = required_for(text, info.values())
            scores, info = capped_analysis(scores, required, eligible, language_settings(ctx.app.cfg, profiles), info)
            status = 'matched' if scores.best_score >= threshold_for_key(ctx.app.cfg.hh, ctx.app.cfg.resumes, scores.best_key) else 'below'
            saved = scores.scores
            score_reason = None
            if status == 'matched':
                saved = await with_v2(ctx, text, saved, scores.best_key, required=required)
                v2 = v2_of(saved) or {}
                llm_format = v2.get('work_format')
                llm_cut = office_format(f'{vac.title}\n{vac.description or ""}', llm_format=llm_format, fmt='unclear') if llm_format and not remote_only else None
                if llm_cut and scores.best_key not in format_accepting_profiles(profiles, llm_cut):
                    status = 'filtered'
                    score_reason = 'format_llm'
                    counts['filtered'] += 1
            ctx.db.ats_save_score(row['id'], status, json.dumps(saved, ensure_ascii=False), scores.best_key,
                                  scores.best_score, json.dumps(info, ensure_ascii=False), reason=score_reason)
            counts['scored'] += 1
            if status == 'matched':
                await _deliver(ctx, ctx.db.ats_get(row['id']), counts)
        counts['pending'] = ctx.db.ats_count('pending')
        ctx.db.log('ats', 'pass', result='partial' if counts['errors'] else 'ok',
                   detail=json.dumps(counts, ensure_ascii=False))
        return counts


async def ats_loop(ctx):
    await background_sleep(ctx, 'ats', 180, 'стартовая пауза')
    while True:
        try:
            cfg = ctx.app.cfg.ats
            mark_progress(ctx, 'ats', 'проверка условий')
            if not cfg.enabled or not ctx.monitoring_active:
                delay = 600
            elif not cfg.hours[0] <= local_hour(ctx.app.cfg) < cfg.hours[1]:
                delay = 900
            else:
                mark_progress(ctx, 'ats', 'поиск вакансий')
                await run_ats_pass(ctx)
                delay = next_sleep_seconds(cfg.interval_hours)
        except Exception as exc:
            mark_progress(ctx, 'ats', 'ошибка цикла', error=type(exc).__name__)
            ctx.log.exception('[ats] ошибка фонового цикла')
            delay = 1800
        await background_sleep(ctx, 'ats', delay)
