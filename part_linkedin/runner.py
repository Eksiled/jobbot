"""Collect and score LinkedIn guest vacancies."""
import asyncio
import json
import random
import re
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.background import background_sleep, mark_progress
from core.language_req import capped_analysis, language_settings, required_for
from core.relocation import office_format
from core.remote_geo import country_resolver, expand_countries, geo_eligible_profiles
from core.repeat_rule import is_repeat, text_head
from core.scoring import score_profiles
from core.scoring_v2 import format_accepting_profiles
from core.scoring_v2_shadow import v2_of, v2_warnings
from core.scoring_v2_shadow_io import scores_from_json, v2_button_row, with_v2
from core.timeutils import local_hour, tz_of
from part_linkedin.logic import (
    backoff_hours_for,
    default_queries,
    effective_posted_within,
    format_card,
    is_fresh,
    is_stale_pending,
    is_transient_analysis,
    last_pass_due,
    location_country,
    location_in_profile_countries,
    next_sleep_seconds,
    norm_key,
    parse_posted_within,
    profile_country_set,
    profile_locations,
    query_plan,
    remote_anywhere,
    rotation_cycle_hours,
    scoring_text,
    work_format_of,
)
from part_linkedin.source import (
    LinkedInMarkupChanged,
    LinkedInUnavailable,
    LinkedInVacancy,
    make_source,
)

_LOCK = asyncio.Lock()
_MANUAL_TASKS: set[asyncio.Task] = set()


class _UnparsedAnalysis(Exception):
    pass

def _is_worldwide(location):
    return location.strip().casefold() == 'worldwide'

def card_kb(linkedin_id, url, scores=None):
    rows = [[InlineKeyboardButton(text='🔗 Открыть', url=url), InlineKeyboardButton(text='✅ Откликнулся вручную', callback_data=f'liapplied:{linkedin_id}')], [InlineKeyboardButton(text='📌 Отложить', callback_data=f'lidefer:{linkedin_id}'), InlineKeyboardButton(text='👎 Не интересно', callback_data=f'liskip:{linkedin_id}')]]
    v2 = v2_button_row('linkedin', linkedin_id, scores)
    if v2:
        rows.append(v2)
    return InlineKeyboardMarkup(inline_keyboard=rows)

def _vacancy(row):
    return LinkedInVacancy(*(row[k] for k in ('linkedin_id', 'title', 'company', 'company_slug', 'location', 'url', 'posted_at', 'salary')))

def linkedin_card_minimal(row):
    return f"🟦 LinkedIn: {row['title'] or 'вакансия'} (#{row['linkedin_id']})\n{row['company'] or ''}\n{row['url'] or ''}"

def linkedin_card(ctx, row):
    vac = _vacancy(row)
    info = json.loads(row['analysis_info'] or '{}')
    info.setdefault('score', row['best_score'])
    key = norm_key(vac.company, vac.title)
    hh = ctx.db.hh_status_by_key(key)
    habr = ctx.db.habr_status_by_key(key) if hh is None else None
    duplicate = f'HH (статус: {hh})' if hh is not None else f'Хабр (статус: {habr})' if habr is not None else None
    v2 = v2_of(scores_from_json(row['match_scores']))
    return format_card(
        vac, info, detail_salary=row['detail_salary'],
        unclear_format=row['work_format'] == 'unclear', dup_status=duplicate,
        v2_score=v2['score'] if v2 else None, v2_warnings=v2_warnings(v2) if v2 else (),
    )

def _backoff_remaining(ctx):
    raw = ctx.db.get_meta('linkedin_backoff_until')
    try:
        until = datetime.fromisoformat(raw) if raw else None
    except (ValueError, TypeError):
        ctx.log.warning('[linkedin] invalid backoff timestamp')
        return 0
    if until and until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return (until - datetime.now(UTC)).total_seconds() if until else 0


def backoff_time(ctx):
    """Return the active backoff's end time in the owner's timezone."""
    if _backoff_remaining(ctx) <= 0:
        return None
    until = datetime.fromisoformat(ctx.db.get_meta('linkedin_backoff_until'))
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return until.astimezone(tz_of(ctx.app.cfg)).strftime('%H:%M')


async def _manual_pass(ctx):
    try:
        counts = await run_linkedin_pass(ctx, skip_if_busy=True)
        if counts['result'] == 'busy':
            message = 'LinkedIn: проход уже идёт (фоновый), ручной запуск пропущен'
        elif counts['result'] == 'backoff':
            message = f"LinkedIn: пауза после ограничения LinkedIn до {backoff_time(ctx)}"
        else:
            message = (
                f"LinkedIn: проход завершён — найдено {counts['found']} · новых {counts['new']}"
                f" · подошло {counts['matched']} · отсечено (офис/гибрид) {counts['remote_cut'] + counts.get('remote_cut_llm', 0)}"
            )
            if counts.get('geo_cut', 0):
                message += f" · отсечено по стране {counts['geo_cut']}"
            if counts.get('geo_scope_cut', 0):
                message += f" · отсечено вне географии поиска {counts['geo_scope_cut']}"
            if counts.get('repeat', 0):
                message += f" · повторов в других странах {counts['repeat']}"
            if counts['errors']:
                message += f" · ошибок {counts['errors']}"
            if counts['result'] == 'unavailable':
                message += f" · остановлен: ограничение LinkedIn, пауза до {backoff_time(ctx)}"
    except Exception:
        ctx.log.warning('[linkedin] manual pass failed', exc_info=True)
        message = 'LinkedIn: ошибка ручного прохода'
    try:
        await ctx.notifier.send(message)
    except Exception:
        ctx.log.warning('[linkedin] manual notification failed', exc_info=True)


async def start_manual_pass(ctx) -> str:
    if _LOCK.locked() or any(not task.done() for task in _MANUAL_TASKS):
        return 'LinkedIn: проход уже идёт'
    until = backoff_time(ctx)
    if until:
        return f'LinkedIn: пауза после ограничения LinkedIn до {until} (местное время)'
    task = asyncio.create_task(_manual_pass(ctx))
    _MANUAL_TASKS.add(task)
    task.add_done_callback(_MANUAL_TASKS.discard)
    return 'LinkedIn: проход запущен…'


def _repeat_rec(row):
    return {'company': row['company'], 'company_slug': row['company_slug'], 'title': row['title'],
            'text_head': row['desc_sig'], 'date': row['posted_at'] or row['created_at']}


def _is_repeat_of_delivered(ctx, row):
    """B97: та же вакансия уже доставлена (другая страна)? `None`/нет данных — не повтор, шлём."""
    cfg = ctx.app.cfg.linkedin
    mine = _repeat_rec(row)
    return any(
        is_repeat(mine, _repeat_rec(peer), window_days=cfg.dedup_window_days, min_words=cfg.dedup_min_words,
                  min_overlap=cfg.dedup_text_overlap) is True
        for peer in ctx.db.linkedin_delivered_peers(row['norm_key'], row['linkedin_id'])
    )


async def _deliver(ctx, row, counts):
    if _is_repeat_of_delivered(ctx, row):
        ctx.db.linkedin_set_status(row['linkedin_id'], ('matched',), 'repeat')
        counts['repeat'] += 1
        ctx.log.info('[linkedin] %s repeat of delivered vacancy; not sent', row['linkedin_id'])
        return
    try:
        await ctx.notifier.send(linkedin_card(ctx, row), reply_markup=card_kb(row['linkedin_id'], row['url'], scores_from_json(row['match_scores'])))
        ctx.db.linkedin_mark_delivered(row['linkedin_id'])
        counts['sent'] += 1
    except Exception as exc:
        counts['errors'] += 1
        ctx.log.warning('[linkedin] delivery failed: %s', type(exc).__name__)

async def _analyze(ctx, text, profiles):
    analyses = {}
    def analyze(vacancy_text, profile):
        info = ctx.textgen.analyze_vacancy(vacancy_text, profile)
        if is_transient_analysis(info):
            raise _UnparsedAnalysis()
        analyses[id(profile)] = info
        return info['score'], info.get('reason', '')
    scores = await asyncio.to_thread(score_profiles, analyze, text, profiles)
    return scores, {key: analyses[id(profile)] for key, profile in profiles.items()}

def _bump(ctx, ident, max_attempts):
    if ctx.db.linkedin_bump_attempt(ident, max_attempts) == 'failed':
        ctx.log.warning('[linkedin] vacancy %s failed after %s attempts', ident, max_attempts)


async def run_linkedin_pass(ctx, source=None, *, skip_if_busy=False):
    counts = dict.fromkeys(
        ('pages', 'found', 'new', 'matched', 'filtered', 'scored', 'sent',
         'pending', 'errors', 'repeat', 'remote_cut', 'remote_cut_llm', 'geo_cut', 'geo_scope_cut', 'unclear',
         'stale', 'search_skipped'),
        0,
    )
    if skip_if_busy and _LOCK.locked():
        counts['result'] = 'busy'
        return counts
    async with _LOCK:
        cfg = ctx.app.cfg.linkedin
        if _backoff_remaining(ctx) > 0:
            ctx.log.info('[linkedin] pass skipped during backoff')
            counts['result'] = 'backoff'
            return counts
        source = source or make_source(cfg)
        result, requests = 'ok', 0
        async def request(fn, *args):
            nonlocal requests
            if requests:
                await asyncio.sleep(random.uniform(*cfg.request_pause))
            requests += 1
            return await fn(*args)
        try:
            now = datetime.now(UTC)
            stale_ids = [row['linkedin_id'] for row in ctx.db.linkedin_pending_ages()
                         if is_stale_pending(row['posted_at'], row['created_at'], now, cfg.pending_stale_days,
                                             tz_of(ctx.app.cfg))]
            counts['stale'] = ctx.db.linkedin_mark_stale(stale_ids)
            if counts['stale']:
                ctx.log.info('[linkedin] expired %s stale pending vacancies', counts['stale'])
            pending = ctx.db.linkedin_count('pending')
            if pending > cfg.max_pending:
                counts['search_skipped'] = 1
                ctx.log.info('[linkedin] search skipped: %s pending > max_pending', pending)
            profiles = getattr(ctx.app, 'profiles', None) or {'default': ctx.app.profile}
            allowed = profile_country_set(profiles, ctx.app.cfg)
            resolver = country_resolver(ctx.app.cfg)
            queries = cfg.queries or default_queries(profiles)
            locations = cfg.locations
            scope_countries_resolved = True
            if locations:
                names = {loc.casefold(): loc for loc in reversed(locations)}
                locations = [names[key] for key in dict.fromkeys(loc.casefold() for loc in locations)]
                resolved = [(loc, location_country(loc, resolver)) for loc in locations if not _is_worldwide(loc)]
                unresolved = [loc for loc, country in resolved if country is None]
                if unresolved:
                    scope_countries_resolved = False
                    ctx.log.warning('[linkedin] unresolved explicit locations: %s', ', '.join(unresolved))
                explicit_countries = {country for _, country in resolved if country is not None}
                allowed = allowed.union(expand_countries(explicit_countries, ctx.app.cfg))
            if not locations:
                locations = profile_locations(profiles, cfg.location_names)
                if not locations:
                    ctx.log.warning('[linkedin] no profile countries; searching Worldwide only')
                if not any(_is_worldwide(loc) for loc in locations):
                    locations.append('Worldwide')
            pairs = query_plan(
                [q + ' remote' if cfg.append_remote and not re.search(r'\bremote\b', q, re.I) else q
                 for q in queries],
                locations,
            )
            posted_within = effective_posted_within(cfg.posted_within, cfg.pending_stale_days)
            window = parse_posted_within(posted_within)
            effective_pages = min(cfg.pages_per_query, cfg.max_pages)
            cycle_hours = rotation_cycle_hours(
                len(pairs), cfg.pages_per_query, cfg.max_pages, cfg.interval_hours,
            )
            if window is not None and cycle_hours * 3600 > window:
                ctx.log.warning(
                    '[linkedin] rotation of %s pairs exceeds search window; use fewer queries or larger max_pages',
                    len(pairs),
                )
            if not pairs:
                ctx.log.warning('[linkedin] no query/location pairs; search skipped')
            try:
                cursor = int(ctx.db.get_meta('linkedin_query_cursor') or 0)
            except (TypeError, ValueError):
                ctx.log.warning('[linkedin] invalid query cursor', exc_info=True)
                cursor = 0
            processed = 0
            for index in range(0 if counts['search_skipped'] else len(pairs)):
                if counts['pages'] >= cfg.max_pages:
                    break
                query, location = pairs[(cursor + index) % len(pairs)]
                complete = False
                for page in range(effective_pages):
                    if counts['pages'] >= cfg.max_pages:
                        break
                    vacancies = await request(source.search, query, location, posted_within, page * 10)
                    counts['pages'] += 1
                    counts['found'] += len(vacancies)
                    ctx.db.set_meta('linkedin_markup_fail_streak', '0')
                    ctx.db.set_meta('linkedin_markup_alerted', '0')
                    seen = ctx.db.linkedin_seen_ids([v.linkedin_id for v in vacancies])
                    if seen and not _is_worldwide(location):
                        ctx.db.linkedin_country_origin_many(seen)
                    for vac in vacancies:
                        if vac.linkedin_id in seen:
                            continue
                        now = datetime.now(UTC)
                        filtered = not is_fresh(vac.posted_at, now, cfg.max_age_days)
                        stale = not filtered and is_stale_pending(
                            vac.posted_at, None, now, cfg.pending_stale_days, tz_of(ctx.app.cfg),
                        )
                        fields = asdict(vac)
                        fields['norm_key'] = norm_key(vac.company, vac.title)
                        fields['search_origin'] = 'worldwide' if _is_worldwide(location) else 'country'
                        status = 'filtered' if filtered else 'stale' if stale else 'pending'
                        if ctx.db.linkedin_insert(fields, status):
                            counts['new'] += 1
                            counts['filtered'] += int(filtered)
                            counts['stale'] += int(stale)
                    if not vacancies:
                        complete = True
                        break
                else:
                    complete = True
                if not complete:
                    break
                processed += 1
                ctx.db.set_meta('linkedin_query_cursor', str((cursor + processed) % len(pairs)))
            for row in ctx.db.linkedin_undelivered(cfg.max_details):
                await _deliver(ctx, row, counts)
            for row in ctx.db.linkedin_pending(cfg.max_details):
                ident = row['linkedin_id']
                vac = _vacancy(row)
                if (scope_countries_resolved
                        and location_in_profile_countries(vac.location, allowed, resolver) is False
                        and not remote_anywhere(vac.title, vac.location)):
                    ctx.db.linkedin_save_score(ident, 'filtered', None, None, None,
                                               search_origin='scope_cut')
                    counts['geo_scope_cut'] += 1
                    counts['filtered'] += 1
                    continue
                if ctx.textgen is None:
                    ctx.log.warning('[linkedin] textgen unavailable; pending retained')
                    break
                detail = await request(source.fetch_detail, ident)
                if detail is None:
                    ctx.db.linkedin_set_status(ident, ('pending',), 'gone')
                    continue
                ctx.db.linkedin_save_detail(ident, detail.salary, text_head(detail.description, cfg.dedup_text_words))
                if not detail.description:
                    ctx.log.warning('[linkedin] vacancy %s has no description', ident)
                    _bump(ctx, ident, cfg.max_attempts)
                    counts['errors'] += 1
                    continue
                fmt = work_format_of(vac, detail.description)
                counts['unclear'] += int(fmt == 'unclear')
                format_text = f'{vac.title}\n{vac.location}\n{detail.description}'
                cut_format = office_format(format_text, fmt=fmt)
                eligible = format_accepting_profiles(profiles, cut_format) if cut_format else dict(profiles)
                if cut_format and not eligible:
                    ctx.db.linkedin_save_score(ident, 'filtered', None, None, None, work_format=fmt)
                    counts['remote_cut'] += 1
                    counts['filtered'] += 1
                    continue
                text = scoring_text(vac, detail)
                geo_text = f'{vac.title}\n{detail.description}'
                geo_eligible, lock = geo_eligible_profiles(profiles, geo_text, ctx.app.cfg, vac.location)
                if cut_format and geo_eligible:
                    eligible = {key: profile for key, profile in geo_eligible.items() if key in eligible}
                    if not eligible:
                        ctx.db.linkedin_save_score(ident, 'filtered', None, None, None, work_format=fmt)
                        counts['remote_cut'] += 1
                        counts['filtered'] += 1
                        continue
                else:
                    eligible = {key: profile for key, profile in eligible.items() if key in geo_eligible}
                if not eligible:
                    ctx.db.linkedin_save_score(ident, 'filtered', None, None, None, work_format=fmt)
                    counts['geo_cut'] += 1
                    counts['filtered'] += 1
                    ctx.log.info('[linkedin] %s filtered: удалёнка только %s', ident, ', '.join(sorted(lock)))
                    continue
                card_country = location_in_profile_countries(vac.location, allowed, resolver)
                detail_country = location_in_profile_countries(detail.location, allowed, resolver)
                known = [country for country in (card_country, detail_country) if country is not None]
                if (((row['search_origin'] != 'country' and not any(known))
                     or (scope_countries_resolved and known and not any(known)))
                        and not remote_anywhere(vac.title, vac.location, detail.location, detail.description)):
                    ctx.db.linkedin_save_score(ident, 'filtered', None, None, None, work_format=fmt,
                                               search_origin='scope_cut')
                    counts['geo_scope_cut'] += 1
                    counts['filtered'] += 1
                    ctx.log.info('[linkedin] %s filtered outside search scope: %s', ident, vac.location)
                    continue
                try:
                    scores, info = await _analyze(ctx, text, eligible)
                except _UnparsedAnalysis:
                    ctx.log.warning('[linkedin] unparsed analysis')
                    _bump(ctx, ident, cfg.max_attempts)
                    counts['errors'] += 1
                    continue
                except Exception as exc:
                    ctx.log.warning('[linkedin] analysis failed: %s', type(exc).__name__)
                    status = ctx.db.linkedin_bump_llm_error(ident, cfg.max_llm_errors)
                    if status == 'error':
                        ctx.log.warning('[linkedin] vacancy %s reached LLM error limit', ident)
                    counts['errors'] += 1
                    break
                counts['scored'] += 1
                cap = language_settings(ctx.app.cfg, profiles)
                required = required_for(text, info.values())
                scores, info = capped_analysis(scores, required, eligible, cap, info)
                status = 'matched' if scores.best_score >= cfg.min_match_score else 'below'
                saved = scores.scores
                if status == 'matched':
                    saved = await with_v2(ctx, text, saved, scores.best_key, required=required)
                entry = v2_of(saved)
                llm_format = entry.get('work_format') if entry else None
                llm_cut = office_format(format_text, llm_format=llm_format, fmt=fmt) if llm_format and fmt == 'unclear' else None
                if status == 'matched' and llm_cut and scores.best_key not in format_accepting_profiles(profiles, llm_cut):
                    status = 'filtered'
                    counts['remote_cut_llm'] += 1
                    counts['filtered'] += 1
                    ctx.log.info('[linkedin] %s filtered: офис по разбору LLM (%s)', ident, llm_format)
                ctx.db.linkedin_save_score(ident, status, json.dumps(saved, ensure_ascii=False), scores.best_key, scores.best_score, json.dumps(info, ensure_ascii=False), fmt)
                if status == 'matched':
                    counts['matched'] += 1
                    await _deliver(ctx, ctx.db.linkedin_get(ident), counts)
        except LinkedInUnavailable as exc:
            if isinstance(exc, LinkedInMarkupChanged) and not counts['pages']:
                try:
                    streak = int(ctx.db.get_meta('linkedin_markup_fail_streak') or 0) + 1
                except (TypeError, ValueError):
                    ctx.log.warning('[linkedin] invalid markup streak', exc_info=True)
                    streak = 1
                ctx.db.set_meta('linkedin_markup_fail_streak', str(streak))
                if streak >= 3 and ctx.db.get_meta('linkedin_markup_alerted') != '1':
                    try:
                        await ctx.notifier.send(
                            'LinkedIn: 3 прохода подряд выдача не разбирается — похоже, '
                            'поменялась вёрстка, проверь part_linkedin/selectors.yaml'
                        )
                        ctx.db.set_meta('linkedin_markup_alerted', '1')
                    except Exception:
                        ctx.log.warning('[linkedin] markup alert failed', exc_info=True)
            result = 'unavailable'
            counts['errors'] += 1
            if isinstance(exc, LinkedInMarkupChanged):
                pause = cfg.backoff_steps_hours[0]
            else:
                try:
                    streak = int(ctx.db.get_meta('linkedin_backoff_streak') or 0)
                    if streak < 0:
                        raise ValueError('negative streak')
                except (TypeError, ValueError):
                    ctx.log.warning('[linkedin] invalid backoff streak')
                    streak = 0
                streak += 1
                ctx.db.set_meta('linkedin_backoff_streak', str(streak))
                pause = backoff_hours_for(streak, cfg.backoff_steps_hours)
            ctx.log.warning('[linkedin] unavailable: %s; backoff %s hours', exc, pause)
            ctx.db.set_meta('linkedin_backoff_until', (datetime.now(UTC) + timedelta(hours=pause)).isoformat())
        else:
            if requests > 0:
                ctx.db.set_meta('linkedin_backoff_streak', '0')
            ctx.db.set_meta('linkedin_last_pass_at', datetime.now(UTC).isoformat())
        finally:
            counts['pending'] = ctx.db.linkedin_count('pending')
            ctx.db.log('linkedin', 'pass', result=result, detail=json.dumps(counts, ensure_ascii=False))
        counts['result'] = result
        return counts

async def linkedin_loop(ctx):
    await background_sleep(ctx, 'linkedin', 180, 'стартовая пауза')
    while True:
        try:
            cfg = ctx.app.cfg.linkedin
            mark_progress(ctx, 'linkedin', 'проверка условий')
            if not cfg.enabled or not ctx.monitoring_active:
                delay = 600
            elif not cfg.hours[0] <= local_hour(ctx.app.cfg) < cfg.hours[1]:
                delay = 900
            else:
                remaining = _backoff_remaining(ctx)
                if remaining > 0:
                    delay = max(600, remaining)
                else:
                    last = ctx.db.get_meta('linkedin_last_pass_at')
                    now = datetime.now(UTC)
                    state, remaining = last_pass_due(last, now, cfg.interval_hours)
                    if state == 'invalid':
                        ctx.log.warning('[linkedin] invalid last pass timestamp')
                    elif state == 'future':
                        ctx.log.warning('[linkedin] last pass timestamp in the future')
                        ctx.db.set_meta('linkedin_last_pass_at', now.isoformat())
                    if remaining > 0:
                        delay = max(600, remaining)
                    else:
                        mark_progress(ctx, 'linkedin', 'поиск вакансий')
                        counts = await run_linkedin_pass(ctx, skip_if_busy=True)
                        delay = 600 if counts['result'] == 'busy' else next_sleep_seconds(cfg.interval_hours)
        except Exception as exc:
            mark_progress(ctx, 'linkedin', 'ошибка цикла', error=type(exc).__name__)
            ctx.log.exception('[linkedin] ошибка фонового цикла')
            delay = 1800
        await background_sleep(ctx, 'linkedin', delay)
