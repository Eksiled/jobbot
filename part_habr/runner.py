"""Habr collection, scoring and delivery."""
import asyncio
import json
import random
from dataclasses import asdict
from datetime import UTC, datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.background import background_sleep, mark_progress
from core.language_req import capped_analysis, language_settings, required_for
from core.relocation import office_format
from core.remote_geo import geo_eligible_profiles
from core.scoring import score_profiles, threshold_for_key
from core.scoring_v2 import all_remote_only, format_accepting_profiles
from core.scoring_v2_shadow import v2_of, v2_warnings
from core.scoring_v2_shadow_io import scores_from_json, v2_button_row, with_v2
from core.timeutils import local_hour
from part_habr import client
from part_habr.card_state import remember_card
from part_habr.divisions import effective_divisions
from part_habr.logic import (
    HabrVacancy,
    division_matches,
    format_card,
    is_fresh,
    is_transient_analysis,
    next_sleep_seconds,
    norm_key,
    normalize_division,
    parse_list,
    parse_meta,
    parse_vacancy_page,
    scoring_text,
)

_LOCK = asyncio.Lock()


class _UnparsedAnalysis(Exception):
    pass


def card_kb(habr_id, url, scores=None):
    rows = [
        [InlineKeyboardButton(text='🔗 Открыть', url=url),
         InlineKeyboardButton(text='✅ Откликнулся вручную', callback_data=f'habrapplied:{habr_id}')],
        [InlineKeyboardButton(text='📌 Отложить', callback_data=f'habrdefer:{habr_id}'),
         InlineKeyboardButton(text='👎 Не интересно', callback_data=f'habrskip:{habr_id}')]]
    v2_row = v2_button_row('habr', habr_id, scores)
    if v2_row:
        rows.append(v2_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _vacancy(row):
    return HabrVacancy(row['habr_id'], row['title'] or '', row['company'] or '', row['url'] or '',
        json.loads(row['divisions'] or '[]'), row['grade'] or '', row['salary'] or '',
        row['predicted_salary'] or '', json.loads(row['skills'] or '[]'),
        json.loads(row['locations'] or '[]'), bool(row['remote']), row['published_at'], False)


async def _analyze(ctx, text, profiles=None):
    profiles = profiles or getattr(ctx.app, 'profiles', None) or {'default': ctx.app.profile}
    analyses = {}
    def analyze(vacancy_text, profile):
        info = ctx.textgen.analyze_vacancy(vacancy_text, profile)
        if is_transient_analysis(info):
            raise _UnparsedAnalysis('unparsed analysis')
        analyses[id(profile)] = info
        return info['score'], info.get('reason', '')
    result = await asyncio.to_thread(score_profiles, analyze, text, profiles)
    return result, {key: analyses[id(profile)] for key, profile in profiles.items()}


def habr_card_minimal(row):
    lines = [f"🟪 Хабр: {row['title'] or 'вакансия'} (#{row['habr_id']})"]
    if row['company']:
        lines.append(row['company'])
    if row['url']:
        lines.append(row['url'])
    return '\n'.join(lines)


def habr_card(ctx, row):
    vac = _vacancy(row)
    info = json.loads(row['analysis_info'] or '{}')
    info.setdefault('score', row['best_score'])
    status = ctx.db.hh_status_by_key(norm_key(vac.company, vac.title))
    v2 = v2_of(scores_from_json(row['match_scores']))
    return format_card(vac, info, status, v2['score'] if v2 else None,
                       v2_warnings(v2) if v2 else ())


async def _deliver(ctx, row, counters):
    vac = _vacancy(row)
    try:
        scores = scores_from_json(row['match_scores'])
        message_id = await ctx.notifier.send(habr_card(ctx, row),
                                             reply_markup=card_kb(vac.habr_id, vac.url, scores))
        if isinstance(message_id, int):
            remember_card(ctx, vac.habr_id, message_id)
        ctx.db.habr_mark_delivered(vac.habr_id)
        counters['sent'] += 1
    except Exception as exc:
        counters['errors'] += 1
        ctx.log.warning('[habr] delivery failed: %s', type(exc).__name__)


def _bump(ctx, ident, cfg, counters):
    counters['errors'] += 1
    status = ctx.db.habr_bump_attempt(ident, cfg.max_attempts)
    if status == 'failed':
        ctx.log.warning('[habr] vacancy %s failed after %s attempts', ident, cfg.max_attempts)


async def run_habr_pass(ctx):
    async with _LOCK:
        cfg = ctx.app.cfg.habr
        remote_only = all_remote_only(ctx.app.profiles or {'default': ctx.app.profile})
        counts = dict.fromkeys(('pages', 'new', 'filtered', 'incomplete', 'scored', 'sent', 'pending', 'errors', 'geo_cut', 'office_cut'), 0)
        unmatched = set()
        divisions = await effective_divisions(ctx)   # вручную заданные или подобранные по ролям профиля (#186)
        wanted = {normalize_division(title) for title in divisions}
        requests = 0
        result = 'ok'
        async def request(fn, *args):
            nonlocal requests
            if requests:
                await asyncio.sleep(random.uniform(*cfg.request_pause))
            requests += 1
            return await fn(*args)
        try:
            for page in range(1, cfg.max_pages + 1):
                payload = await request(client.fetch_list_page, cfg.base_url, page, cfg.per_page, remote_only)
                counts['pages'] += 1
                vacancies = parse_list(payload, cfg.base_url)
                seen = ctx.db.habr_seen_ids([v.habr_id for v in vacancies])
                unseen = [v for v in vacancies if v.habr_id not in seen]
                for vac in vacancies:
                    for division in vac.divisions:
                        if wanted and normalize_division(division) not in wanted:
                            unmatched.add(division)
                for vac in unseen:
                    if divisions and not vac.divisions:
                        counts['incomplete'] += 1
                        continue
                    filtered = ((remote_only and not vac.remote) or vac.archived or
                        not is_fresh(vac.published_at, datetime.now(UTC), cfg.max_age_days) or
                        not division_matches(vac, divisions))
                    fields = asdict(vac)
                    fields.pop('archived')
                    for name in ('divisions', 'skills', 'locations'):
                        fields[name] = json.dumps(fields[name], ensure_ascii=False)
                    fields['norm_key'] = norm_key(vac.company, vac.title)
                    if ctx.db.habr_insert(fields, 'filtered' if filtered else 'pending'):
                        counts['new'] += 1
                        counts['filtered'] += int(filtered)
                if (isinstance(payload, dict) and payload.get('list') == []) or page >= parse_meta(payload)[1]:
                    break
            for row in ctx.db.habr_undelivered(cfg.max_details):
                await _deliver(ctx, row, counts)
            for row in ctx.db.habr_pending(cfg.max_details):
                if ctx.textgen is None:
                    ctx.log.warning('[habr] textgen unavailable; pending vacancies retained')
                    break
                html = await request(client.fetch_vacancy_html, row['url'])
                if not html:
                    ctx.db.habr_set_status(row['habr_id'], ('pending',), 'gone')
                    continue
                description = parse_vacancy_page(html)
                if not description:
                    ctx.log.warning('[habr] vacancy %s has no JobPosting description', row['habr_id'])
                    _bump(ctx, row['habr_id'], cfg, counts)
                    continue
                profiles = getattr(ctx.app, 'profiles', None) or {'default': ctx.app.profile}
                cut_format = None if row['remote'] else office_format(f"{row['title']}\n{description}")
                format_profiles = format_accepting_profiles(profiles, cut_format) if cut_format else None
                if cut_format and not format_profiles:
                    ctx.db.habr_set_status(row['habr_id'], ('pending',), 'filtered')
                    counts['filtered'] += 1
                    counts['office_cut'] += 1
                    ctx.log.info('[habr] %s filtered: office/hybrid', row['habr_id'])
                    continue
                text = scoring_text(_vacancy(row), description)
                geo_text = f"{row['title']}\n{description}"
                eligible, lock = geo_eligible_profiles(profiles, geo_text, ctx.app.cfg)
                if cut_format and eligible:
                    eligible = {key: profile for key, profile in eligible.items() if key in format_profiles}
                    if not eligible:
                        ctx.db.habr_set_status(row['habr_id'], ('pending',), 'filtered')
                        counts['filtered'] += 1
                        counts['office_cut'] += 1
                        continue
                if not eligible:
                    ctx.db.habr_set_status(row['habr_id'], ('pending',), 'filtered')
                    counts['filtered'] += 1
                    counts['geo_cut'] += 1
                    ctx.log.info('[habr] %s filtered: удалёнка только %s', row['habr_id'], ', '.join(sorted(lock)))
                    continue
                try:
                    scores, info = await _analyze(ctx, text, eligible)
                except _UnparsedAnalysis as exc:
                    ctx.log.warning('[habr] analysis failed: %s', type(exc).__name__)
                    _bump(ctx, row['habr_id'], cfg, counts)
                    continue
                except Exception as exc:
                    ctx.log.warning('[habr] analysis failed: %s', type(exc).__name__)
                    counts['errors'] += 1
                    status = ctx.db.habr_bump_llm_error(row['habr_id'], cfg.max_llm_errors)
                    if status == 'error':
                        ctx.log.warning('[habr] vacancy %s set to error after %s LLM errors', row['habr_id'], cfg.max_llm_errors)
                    break
                counts['scored'] += 1
                profiles = getattr(ctx.app, 'profiles', None) or {'default': ctx.app.profile}
                cap = language_settings(ctx.app.cfg, profiles)
                required = required_for(text, info.values())
                scores, info = capped_analysis(scores, required, eligible, cap, info)
                threshold = threshold_for_key(ctx.app.cfg.hh, ctx.app.cfg.resumes, scores.best_key)
                status = 'matched' if scores.best_score >= threshold else 'below'
                saved_scores = scores.scores
                if status == 'matched':
                    # Скоринг v2 в тени: только победитель и только прошедшие порог (идут в карточку).
                    saved_scores = await with_v2(
                        ctx, text, saved_scores, scores.best_key, required=required,
                    )
                    entry = v2_of(saved_scores) or {}
                    llm_format = entry.get('work_format')
                    llm_cut = office_format(f"{row['title']}\n{description}", llm_format=llm_format, fmt='unclear') if not row['remote'] and llm_format else None
                    if llm_cut and scores.best_key not in format_accepting_profiles(profiles, llm_cut):
                        status = 'filtered'
                        counts['filtered'] += 1
                        counts['office_cut'] += 1
                        ctx.log.info('[habr] %s filtered: office/hybrid (v2)', row['habr_id'])
                ctx.db.habr_save_score(row['habr_id'], status, json.dumps(saved_scores, ensure_ascii=False),
                    scores.best_key, scores.best_score, json.dumps(info, ensure_ascii=False))
                if status == 'matched':
                    await _deliver(ctx, ctx.db.habr_get(row['habr_id']), counts)
        except client.HabrUnavailable as exc:
            result = 'unavailable'
            counts['errors'] += 1
            ctx.log.warning('[habr] unavailable: %s', type(exc).__name__)
        finally:
            ctx.log.info('[habr] unmatched divisions: %s', ', '.join(sorted(unmatched)[:40]))
            counts['pending'] = ctx.db.habr_count('pending')
            ctx.db.log('habr', 'pass', result=result, detail=json.dumps(counts, ensure_ascii=False))
        return counts


async def habr_loop(ctx):
    await background_sleep(ctx, 'habr', 120, 'стартовая пауза')
    while True:
        try:
            cfg = ctx.app.cfg.habr
            mark_progress(ctx, 'habr', 'проверка условий')
            if not cfg.enabled or not ctx.monitoring_active:
                delay = 600
            elif not cfg.hours[0] <= local_hour(ctx.app.cfg) < cfg.hours[1]:
                delay = 900
            else:
                mark_progress(ctx, 'habr', 'поиск вакансий')
                await run_habr_pass(ctx)
                delay = next_sleep_seconds(cfg.interval_hours)
        except Exception as exc:
            mark_progress(ctx, 'habr', 'ошибка цикла', error=type(exc).__name__)
            ctx.log.exception('[habr] ошибка фонового цикла')
            delay = 1800
        await background_sleep(ctx, 'habr', delay)
