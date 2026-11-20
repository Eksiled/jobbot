"""Цикл HH: сбор выдачи -> фильтр новых -> сопроводительное -> подтверждение
владельцем -> обработка одной из трёх веток HH. С дневным лимитом, рандомными
задержками и стопом на капче. /hh_test не нажимает «Откликнуться», так как на HH
первый клик в некоторых случаях сразу отправляет отклик.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from core import catalogs, letter_cv, style_gate
from core.agency import (
    AGENCY,
    AGENCY_BADGE,
    AGENCY_CLIENT,
    AGENCY_UNKNOWN,
    agency_verdict,
    apply_agency_cap,
)
from core.code_phrase import confirm_lines, phrase_keys, safe_phrases
from core.config import PROJECT_ROOT, profile_is_empty
from core.context import AppContext
from core.db import utcnow_iso
from core.hh_dedup import dedup_roles, hh_canonical_key
from core.hh_delivery import tg_hh_block_reason
from core.language_req import (
    cap_profiles,
    language_gate_score,
    language_settings,
    required_for,
)
from core.letter_flags import detect_flags, display_warnings, flag_lines
from core.notify import CHOOSE_BACK, CHOOSE_CANCEL
from core.onboard_gate import PROFILE_REQUIRED_TEXT
from core.relocation import (
    OFFICE_CUT_REASON,
    RELOC_ABROAD,
    RELOCATION_BADGE,
    apply_relocation_penalty,
    office_format,
    relocation_verdict,
)
from core.remote_geo import geo_eligible_profiles, relocation_ready_codes
from core.scoring import (
    ProfileScores,
    best_key_from_scores,
    build_hh_search,
    ctx_profiles,
    effective_cv_path,
    gate_profiles,
    match_lines,
    profile_choices_for_vacancy,
    profile_for_vacancy,
    reason_line,
    resolve_resume_ids,
    resume_binding_for_key,
    score_profiles,
    threshold_for_key,
)
from core.scoring_v2 import format_accepting_profiles, profile_country
from core.scoring_v2_shadow import v2_of
from core.scoring_v2_shadow_io import scores_from_json, scoring_v2_enabled, v2_button_row, with_v2
from core.text_gen import (
    company_leak_warning,
    cover_gap_warning,
    letter_company_leaks,
    letter_variant,
    unanswered_warnings,
    unchecked_warnings,
)
from core.text_match import first_forbidden
from core.timeutils import local_day_start_utc
from part_hh import block, canary, parser, ranking
from part_hh.apply import apply_to_vacancy
from part_hh.block import paused, report_block, report_relogin
from part_hh.browser import hh_page
from part_hh.link_check import build_link_check_prompt, link_check_warning, parse_link_check
from part_tg_monitor.filtering import gate_eligible_profiles, profile_keyword_gate

SCREENSHOTS = PROJECT_ROOT / "data" / "screenshots" / "hh"
TRIAGE_OPTIONS = [("apply", "✍️ Откликнуться"), ("defer", "📌 Отложить"),
                  ("decline", "❌ Не интересно")]
DECIDE_OPTIONS = [("send", "✍️ Да, написать отклик"), ("defer", "📌 Отложить"),
                  ("skip", "⏭ Пропустить")]
_TG_HH_ACTIVE: set[str] = set()
_TG_HH_TASKS: set[asyncio.Task] = set()
_ANALYSIS_FAILS: dict[str, int] = {}
_DIALOG_ACTIVE: set[str] = set()
_SUBMIT_PAUSED = object()
_profile_missing_logged = False
_missing_roles_alert_lock = asyncio.Lock()
# Ограничиваем память: старый избыток очереди отбрасывается, как до #279.
_HH_PENDING_MAX = 500


def _pending_cards(cards, limit=_HH_PENDING_MAX):
    """Keep the first occurrence of each card, bounded by the queue limit."""
    unique = {}
    for card in cards:
        unique.setdefault(card['id'], card)
    return dict(list(unique.items())[:limit]), max(0, len(unique) - limit)


class HHAnalysisUnparsed(Exception):
    pass


def _analysis_unparsed(info) -> bool:
    return (not isinstance(info, dict) or info.get('reason') == 'ответ LLM не распознан'
            or type(info.get('score')) is not int)


class HHGeoLocked(Exception):
    def __init__(self, countries):
        self.countries = countries


class HHOfficeCut(Exception):
    pass


async def _analyze_profiles(ctx, text, profiles=None):
    if profiles is None:
        profiles = ctx_profiles(ctx) or {'default': ctx.app.profile}
    cfg = getattr(ctx.app, 'cfg', None)
    cap = language_settings(cfg, profiles)
    cut_format = office_format(text) if getattr(text, 'description_found', True) else None
    format_profiles = format_accepting_profiles(profiles, cut_format) if cut_format else None
    profiles, lock = geo_eligible_profiles(profiles, text, cfg)
    if not profiles:
        raise HHGeoLocked(lock)
    if cut_format:
        profiles = {key: profile for key, profile in profiles.items() if key in format_profiles}
        if not profiles:
            raise HHOfficeCut()
    analyses = []

    def analyze_profile(vacancy_text, profile):
        analysis = ctx.textgen.analyze_vacancy(vacancy_text, profile)
        if _analysis_unparsed(analysis):
            raise HHAnalysisUnparsed()
        analyses.append(analysis)
        return analysis.get('score', 0), analysis.get('reason', '')

    result = await asyncio.to_thread(score_profiles, analyze_profile, text, profiles)
    verdicts = {key: relocation_verdict(text, profile_country(profile), relocation_ready_codes(profile, ctx.app.cfg)) for key, profile in profiles.items()}
    agency_verdicts = {agency_verdict(text, a.get('domain') or '', a.get('company') or '') for a in analyses}
    agency = AGENCY if AGENCY in agency_verdicts and AGENCY_CLIENT not in agency_verdicts else AGENCY_UNKNOWN
    caps = {key: getattr(profile, 'agency_cap', None) for key, profile in profiles.items()}
    required = required_for(text, analyses)
    language_scores = cap_profiles(result.scores, required, profiles, cap)
    scores = apply_agency_cap(language_scores, agency, caps)
    general = getattr(cfg, 'general', None)
    scores = apply_relocation_penalty(scores, verdicts, getattr(general, 'relocation_penalty', 15))
    best_key = best_key_from_scores(scores)
    gate_score = language_gate_score(
        result.scores, language_scores, result.best_score, scores[best_key]['score'],
    )
    raw_score = result.scores[best_key]['score']
    for key, analysis in zip(profiles, analyses, strict=False):
        analysis.update(scores[key])
    info = dict(zip(profiles, analyses, strict=False))[best_key]
    info['raw_score'] = raw_score
    info['language_gate_score'] = gate_score
    info['_required_languages'] = sorted(required)
    info['relocation_flag'] = verdicts[best_key] == RELOC_ABROAD
    info['agency_flag'] = agency == AGENCY
    return ProfileScores(scores, best_key, scores[best_key]['score'], scores[best_key]['reason']), info


async def _link_check(ctx, post_text, hh_title, hh_text) -> str | None:
    try:
        prompt = build_link_check_prompt(post_text, hh_title, hh_text)
        raw = await asyncio.to_thread(ctx.textgen.classify_short, prompt, 120)
        verdict, reason = parse_link_check(raw)
    except Exception as exc:
        ctx.log.warning('[part_hh] link check failed: %s', type(exc).__name__)
        verdict, reason = None, ''
    return link_check_warning(verdict, reason)


@dataclass
class ApplyDialogOutcome:
    action: str
    chosen_key: str | None = None
    cover_text: str | None = None


def _fit_card(card: str, url: str, limit: int = 3500) -> str:
    if len(card) <= limit:
        return card
    return card[:max(0, limit - len(url) - 2)] + '…\n' + url


def _v2_row_for(ctx, vac_id) -> list:
    """Ряд кнопки «разбивка v2» по сохранённой строке HH; нет v2 / сбой чтения → пусто."""
    try:
        row = ctx.db.hh_get(vac_id)
        return v2_button_row('hh', vac_id, row['match_scores']) if row is not None else []
    except Exception as exc:
        ctx.log.warning('[part_hh] кнопка разбивки v2 не собрана: %s', type(exc).__name__)
        return []


def _chosen_match(row, key) -> int | None:
    """#264: мэтч выбранного профиля/резюме из `match_scores` вакансии (число фактов в письме); нет оценки — `None` (тогда по оценке конструктора)."""
    scores = scores_from_json(row['match_scores']) if row is not None and 'match_scores' in row.keys() else None
    entry = scores.get(key) if scores and key else None
    score = entry.get('score') if isinstance(entry, dict) else None
    return score if type(score) is int else None


async def run_apply_dialog(ctx, *, vac_id, url, title, decide_card, triage_card: str | None,
                           salary='', score=None, canonical_key=None, include_decide=True,
                           text=None, warning: str | None = None) -> ApplyDialogOutcome:
    """Проводит владельца через выбор резюме, письма и разбор отмены."""
    nf = ctx.notifier
    delivered_marked = False
    cover_cache = {}
    retry_state = 'DECIDE' if include_decide else 'CHOOSE'
    while True:
        state = retry_state
        triage_requested = False
        while True:
            if state == 'DECIDE':
                v2_row = _v2_row_for(ctx, vac_id)
                choice = await nf.triage(
                    _fit_card(decide_card or f'{title}\n{url}', url), DECIDE_OPTIONS,
                    header='Откликнуться на эту вакансию?',
                    **({'extra_rows': [v2_row]} if v2_row else {}))
                if not delivered_marked and canonical_key is not None:
                    ctx.db.mark_hh_canonical_delivered(canonical_key)
                    delivered_marked = True
                if choice == 'defer':
                    if not ctx.db.hh_update_pre_send(vac_id, status='deferred', skip_reason='отложено владельцем'):
                        await nf.send('Статус вакансии уже изменился; не откладываю.')
                        return ApplyDialogOutcome('handled')
                    await nf.send('📌 Отложено — смотри /deferred')
                    return ApplyDialogOutcome('handled')
                if choice != 'send':
                    reason = (f'владелец пропустил (match {score}%)' if score is not None
                              else 'владелец пропустил')
                    if not ctx.db.hh_update_pre_send(vac_id, status='skipped', skip_reason=reason):
                        await nf.send('Статус вакансии уже изменился; пропуск не записан.')
                    return ApplyDialogOutcome('handled')
                if ctx.hh_stop_requested:
                    await nf.send('⏸ HH: прогон остановлен по /stop.')
                    return ApplyDialogOutcome('stopped')
                state = 'CHOOSE'
            elif state == 'CHOOSE':
                options, default_key = profile_choices_for_vacancy(ctx, ctx.db.hh_get(vac_id), '[hh]')
                if len(options) >= 2:
                    chosen = await nf.choose(
                        header='Каким резюме откликаемся?', options=options,
                        default_key=default_key, allow_cancel=True, allow_back=include_decide)
                    if chosen == CHOOSE_BACK:
                        if include_decide:
                            state = 'DECIDE'
                            continue
                        triage_requested = True
                        break
                    if chosen == CHOOSE_CANCEL:
                        triage_requested = True
                        break
                else:
                    chosen = default_key
                state = 'COVER'
            else:
                if not text:
                    async with _guarded_page(ctx) as page:
                        text = await parser.fetch_vacancy_text(page, url)
                profile = ctx.app.profile_for(chosen)
                if chosen not in cover_cache:
                    if style_gate.style_missing(ctx) and await style_gate.ask(ctx) != style_gate.GO:
                        return ApplyDialogOutcome('style')
                    await nf.send('✍️ Пишу сопроводительное…')
                    variant = letter_variant(style_gate.voice_of(ctx))
                    cv_texts = await _cv_texts(ctx, chosen)
                    draft = await asyncio.to_thread(ctx.textgen.cover_letter_draft, text, profile, title=title, cfg=ctx.app.cfg, cv_texts=cv_texts,
                                               match_score=_chosen_match(ctx.db.hh_get(vac_id), chosen))
                    cover_cache[chosen] = (draft.text, variant, draft.low_facts, draft.intro, draft.unanswered, draft.unchecked)
                cover, variant, low_facts, intro, unanswered, unchecked = cover_cache[chosen]
                if not ctx.db.hh_save_cover_draft(vac_id, cover, variant=variant, profile_key=chosen):
                    await nf.send(f'⏭ Отклик на «{title}» отменён: статус уже изменился.')
                    return ApplyDialogOutcome('handled')
                warns = _guard_cover(ctx, cover, salary, text, intro) + unanswered_warnings(unanswered) + unchecked_warnings(unchecked)
                base = phrase_keys(cover, text)
                header = _cover_header(base + 'Сопроводительное — отправляем отклик?', warns)
                if warning:
                    header = f'{warning}\n\n{header}'
                header = company_leak_warning(letter_company_leaks(cover, profile)) + header
                if low_facts:      # #262: в CV не нашлось фактов под вакансию — письмо без доказательств, решает человек
                    header = LOW_FACTS_WARNING + header
                decision = await nf.confirm(
                    cover, header=header,
                    allow_edit=True, allow_back=True,
                    send_label='✅ Отправить отклик', skip_label='⏭ Отмена')
                if decision.action == 'back':
                    if len(options) >= 2:
                        state = 'CHOOSE'
                        continue
                    if include_decide:
                        state = 'DECIDE'
                        continue
                    triage_requested = True
                elif decision.action == 'send':
                    return ApplyDialogOutcome('submit', chosen_key=chosen, cover_text=decision.text)
                else:
                    triage_requested = True
                break
        if triage_requested:
            if ctx.hh_stop_requested:
                ctx.db.hh_update_pre_send(vac_id, status='skipped', skip_reason='прервано по /stop')
                return ApplyDialogOutcome('stopped')
            if triage_card is None:
                row = ctx.db.hh_get(vac_id)
                triage_card = _deferred_card(row, ctx_profiles(ctx)) if row else ''
            if not triage_card:
                triage_card = f'📌 {title}\n{url}'
            choice = await nf.triage(
                triage_card, TRIAGE_OPTIONS, header='Отклик отменён — что делаем с вакансией?')
            if choice == 'apply':
                if ctx.hh_stop_requested:
                    return ApplyDialogOutcome('stopped')
                retry_state = 'CHOOSE'
                continue
            if choice == 'defer':
                ctx.db.hh_update_pre_send(vac_id, status='deferred', skip_reason='отложено владельцем')
            elif choice == 'decline':
                ctx.db.hh_decline_if_pre_send(vac_id)
        return ApplyDialogOutcome('handled')


def resolve_hh_area(country: str, country_names_ru) -> list[int]:
    name = country_names_ru.get(country)
    if not isinstance(name, str) or not name.strip():
        return []
    return [area_id for area_id, area_name in catalogs.all_hh_areas().items()
            if area_name.casefold() == name.strip().casefold()]


def _recovered_best_key(recovery, log):
    try:
        scores = json.loads(recovery.get("match_scores") or "{}")
    except (TypeError, ValueError):
        log.warning("[part_hh] invalid recovered match scores")
        return None
    return best_key_from_scores(scores)


async def _human_delay(pair) -> None:
    lo, hi = pair
    await asyncio.sleep(random.uniform(lo, hi))


HH_NO_KEYWORDS_REASON = "в вакансии нет ключевых слов профиля"


def gate_skip_reason(kw_reason: str) -> str:
    """Человекочитаемая причина среза HH-гейта из reason keyword-гейта по профилям.

    'role_exclude: X' (у профиля был ключ, но роль нецелевая) отделяем от «нет ключей
    профиля», чтобы перескрин был самодиагностируемым (класс B: не схлопывать разные
    вердикты в один). HH-гейт глобальные стоп-слова не применяет."""
    if kw_reason.startswith("role_exclude"):
        token = kw_reason.split(":", 1)[1].strip() if ":" in kw_reason else ""
        return f"role_exclude: {token}".strip().rstrip(":")
    return HH_NO_KEYWORDS_REASON


def _fmt_pub(published_iso: str | None) -> str | None:
    """ISO-дату публикации → 'DD.MM.YYYY' для карточки (или None, если нет/битая)."""
    if not published_iso:
        return None
    try:
        dt = datetime.fromisoformat(published_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.strftime("%d.%m.%Y")


def _format_card(v: dict, info: dict, published_at: str | None = None, row=None, profiles=None) -> str:
    """Карточка вакансии для подтверждения: ссылка + краткое описание (п.3/4).
    Формат/домен/зарплата/компания — из analyze_vacancy. Без сопроводительного."""
    lines = [f"🟥 HH: {v['title']}", f"🏢 {v['company']}"]
    try:
        scores = json.loads(row['match_scores'] or '{}') if row is not None else None
    except (ValueError, TypeError, KeyError, IndexError):
        scores = None
    lines.extend(match_lines(scores, profiles, info.get('score'), show_v2=True))
    if not any(line.startswith('💬 ') for line in lines):
        reason = reason_line(info.get('reason'))
        if reason:
            lines.append(reason)
    if info.get('relocation_flag'):
        lines.insert(1, RELOCATION_BADGE)
    if info.get('agency_flag'):
        lines.insert(2 if info.get('relocation_flag') else 1, AGENCY_BADGE)
    if info.get("summary"):
        lines.append(f"📝 {info['summary']}")
    meta = []
    if info.get("format"):
        meta.append(f"формат: {info['format']}")
    if info.get("domain"):
        meta.append(f"домен: {info['domain']}")
    if meta:
        lines.append("• " + " · ".join(meta))
    salary = info.get("salary") or "не указана"
    lines.append(f"💰 з/п: {salary} (ожидания: {info.get('salary_fit', 'не указана')})")
    company = info.get("company") or ""
    if company and company.lower() != "не указана":
        lines.append(f"ℹ️ о компании: {company}")
    pub = _fmt_pub(published_at)
    if pub:
        lines.append(f"📅 опубликовано {pub}")
    lines.append(v["url"])
    return "\n".join(lines)


def _deferred_card(row, profiles=None) -> str:
    keys = row.keys()
    lines = []
    if 'title' in keys:
        lines.append(f"📌 {row['title']}")
    try:
        recommendation = json.loads((row['recommendation_data'] if 'recommendation_data' in keys else None) or '{}')
        if isinstance(recommendation, dict) and recommendation.get('relocation_flag'):
            lines.append(RELOCATION_BADGE)
        if isinstance(recommendation, dict) and recommendation.get('agency_flag'):
            lines.append(AGENCY_BADGE)
    except (ValueError, TypeError):
        pass
    if 'company' in keys and row['company']:
        lines.append(f"🏢 {row['company']}")
    try:
        scores = json.loads((row['match_scores'] if 'match_scores' in keys else None) or '{}')
        lines.extend(match_lines(
            scores, profiles, row['match_score'] if 'match_score' in keys else None, show_v2=True))
    except (ValueError, TypeError, KeyError, IndexError):
        lines.extend(match_lines(
            None, profiles, row['match_score'] if 'match_score' in keys else None, show_v2=True))
    if 'url' in keys and row['url'] is not None:
        lines.append(row['url'])
    return "\n".join(lines)


async def _show_external_deferred(
    ctx, rows, getter, card_fn, minimal_card_fn, options, mark_fn,
    applied_action, decline_action, source_label, id_column, on_final=None,
):
    from aiogram.types import InlineKeyboardButton

    nf = ctx.notifier
    for row in rows:
        if ctx.hh_stop_requested:
            break
        try:
            cur = getter(row[id_column])
            if cur is None or cur['status'] != 'deferred':
                continue
            extra = [[InlineKeyboardButton(text='🌐 Открыть', url=cur['url'])]] if cur['url'] else None
            try:
                card = card_fn(ctx, cur)
            except Exception:
                ctx.log.warning(f'[part_hh] Не удалось построить карточку {source_label}', exc_info=True)
                card = minimal_card_fn(cur)
            choice = await nf.triage(card, options,
                                     header="Отложенная вакансия:", extra_rows=extra)
        except Exception:
            ctx.log.warning(f'[part_hh] Не удалось обработать отложенную вакансию {source_label}', exc_info=True)
            try:
                url = row['url']
                await nf.send(f'Не удалось показать отложенную вакансию {source_label}, проверьте её вручную.'
                              + ('\n' + url if url else ''))
            except Exception:
                ctx.log.warning(f'[part_hh] Не удалось отправить уведомление об ошибке {source_label}', exc_info=True)
            continue
        if ctx.hh_stop_requested:
            break
        try:
            if choice in ('applied', 'decline'):
                action = applied_action if choice == 'applied' else decline_action
                updated = mark_fn(ctx, cur[id_column], action, ('deferred',))
                if updated and on_final is not None:
                    await on_final(ctx, cur[id_column], cur['url'])
                message = ("✅ Отметил как отклик." if choice == 'applied'
                           else "👎 Убрал из отложенных.")
                message = message if updated else "Статус вакансии уже изменился."
            elif choice == 'defer':
                current = getter(row[id_column])
                message = ("📌 Оставил в отложенных." if current is not None
                              and current['status'] == 'deferred'
                              else "Статус вакансии уже изменился.")
            else:
                continue
        except Exception:
            ctx.log.warning(f'[part_hh] Не удалось сохранить выбор по вакансии {source_label}', exc_info=True)
            try:
                url = cur['url'] or row['url']
                await nf.send(f'Не удалось сохранить выбор по вакансии {source_label}, проверьте её вручную.'
                              + ('\n' + url if url else ''))
            except Exception:
                ctx.log.warning(f'[part_hh] Не удалось отправить уведомление об ошибке {source_label}', exc_info=True)
            continue
        try:
            await nf.send(message)
        except Exception:
            ctx.log.warning(f'[part_hh] Не удалось обработать результат вакансии {source_label}', exc_info=True)


async def show_deferred(ctx: AppContext) -> None:
    nf = ctx.notifier
    if ctx.hh_deferred_active:
        await nf.send("Просмотр отложенных уже идёт.")
        return
    ctx.hh_deferred_active = True
    try:
        rows = ctx.db.hh_deferred()
        tg_rows = ctx.db.tg_deferred()
        habr_rows = ctx.db.habr_deferred()
        linkedin_rows = ctx.db.linkedin_deferred()
        if not rows and not tg_rows and not habr_rows and not linkedin_rows:
            await nf.send("📭 Отложенных вакансий нет.")
            return
        if not ctx.hh_running:
            ctx.hh_stop_requested = False
        for row in rows:
            if ctx.hh_stop_requested:
                break
            cur = ctx.db.hh_get(row['vacancy_id'])
            if cur is None or cur['status'] != 'deferred':
                continue
            choice = await nf.triage("🌐 HH: " + _deferred_card(cur, ctx_profiles(ctx)), TRIAGE_OPTIONS,
                                     header="Отложенная вакансия:")
            if choice == 'apply':
                if ctx.hh_stop_requested:
                    break
                await apply_single(ctx, cur['vacancy_id'], dry_run=False)
            elif choice == 'defer':
                await nf.send("📌 Оставил в отложенных.")
            elif choice == 'decline':
                if ctx.db.hh_decline_if_pre_send(cur['vacancy_id']):
                    await nf.send("❌ Убрал из отложенных.")
                else:
                    await nf.send("Статус вакансии уже изменился.")
        if tg_rows:
            from part_tg_outreach import (
                _send_lock,
                deferred_mail,
                outreach_task,
                tg_deferred_card,
                tg_deferred_open,
                tg_deferred_options,
                tg_hh_already_applied,
            )

            for row in tg_rows:
                if ctx.hh_stop_requested:
                    break
                cur = ctx.db.get_tg_vacancy(row['id'])
                if cur is None or cur['outreach_status'] != 'deferred':
                    continue
                choice = await nf.triage("✈️ TG: " + tg_deferred_card(cur, profile_country(profile_for_vacancy(ctx, cur)), ctx_profiles(ctx), profile=profile_for_vacancy(ctx, cur), cfg=ctx.app.cfg), tg_deferred_options(cur),
                                         header="Отложенная вакансия:")
                if ctx.hh_stop_requested:
                    break
                cur = ctx.db.get_tg_vacancy(row['id'])
                if cur is None or cur['outreach_status'] != 'deferred':
                    if choice == 'manual':
                        await nf.send("Статус вакансии уже изменился.")
                    continue
                if choice == 'write':
                    try:
                        await outreach_task(ctx, row['id'])
                    except Exception:
                        ctx.log.warning('[part_hh] Не удалось подготовить отклик', exc_info=True)
                        try:
                            await nf.send('Не удалось подготовить отклик, проверьте вакансию вручную.')
                        except Exception:
                            ctx.log.warning('[part_hh] Не удалось отправить уведомление', exc_info=True)
                elif choice == 'open':
                    await tg_deferred_open(ctx, cur)
                elif choice == 'manual':
                    async with _send_lock:
                        cur = ctx.db.get_tg_vacancy(row['id'])
                        hh_applied = (cur is not None and cur['outreach_status'] == 'deferred'
                                      and tg_hh_already_applied(ctx, cur))
                        updated = (cur is not None and cur['outreach_status'] == 'deferred' and not hh_applied
                                   and ctx.db.tg_mark_applied_manual(row['id'], utcnow_iso()))
                    await nf.send("На HH уже есть отклик — не дублирую." if hh_applied else
                                  "✅ Отметил как отклик." if updated else "Статус вакансии уже изменился.")
                elif choice == 'mail':
                    try:
                        await deferred_mail(ctx, row['id'])
                    except Exception:
                        ctx.log.warning('[part_hh] Не удалось подготовить черновик письма', exc_info=True)
                        try:
                            await nf.send('Не удалось подготовить черновик письма, проверьте вакансию вручную.')
                        except Exception:
                            ctx.log.warning('[part_hh] Не удалось отправить уведомление', exc_info=True)
                elif choice == 'defer':
                    await nf.send("📌 Оставил в отложенных.")
                elif choice == 'decline':
                    ctx.db.update_tg_vacancy(row['id'], outreach_status='declined')
                    await nf.send("🚫 Убрал из отложенных.")
        if habr_rows:
            from part_habr import HABR_DEFERRED_OPTIONS, habr_mark
            from part_habr.card_state import refresh_card
            from part_habr.runner import habr_card, habr_card_minimal

            await _show_external_deferred(
                ctx, habr_rows, ctx.db.habr_get, habr_card, habr_card_minimal,
                HABR_DEFERRED_OPTIONS, habr_mark, 'habrapplied', 'habrskip', 'Хабра', 'habr_id', on_final=refresh_card,
            )
        if linkedin_rows:
            from part_linkedin import LINKEDIN_DEFERRED_OPTIONS, linkedin_mark
            from part_linkedin.runner import linkedin_card, linkedin_card_minimal

            await _show_external_deferred(
                ctx, linkedin_rows, ctx.db.linkedin_get, linkedin_card, linkedin_card_minimal,
                LINKEDIN_DEFERRED_OPTIONS, linkedin_mark, 'liapplied', 'liskip', 'LinkedIn', 'linkedin_id',
            )
    finally:
        ctx.hh_deferred_active = False
        if not ctx.hh_running:
            ctx.hh_stop_requested = False


NO_REACTION_EMPTY = "⏳ Без реакции — пусто."


def _tg_still_no_reaction(row) -> bool:
    return (row is not None and row['status'] == 'digested'
            and row['user_feedback'] is None and row['outcome'] is None
            and row['outreach_status'] in (None, 'pending', 'no_contact', 'needs_manual'))


# Причины needs_manual (skip_reason), по которым бот сам ставит статус. Повтор ботом из «⏳ Пропущенное»
# предлагается только для причин из allowlist; остальное (анкета, «отклик мог уйти», `unknown` с произвольным
# detail, прерванный процесс, пустая/нераспознанная причина) — без кнопки: безопасная сторона.
MANUAL_REASON_QUESTIONNAIRE = "анкета работодателя"
MANUAL_REASON_FOREIGN = "зарубежная вакансия — подтверждение «другая страна» не получено"
_RETRY_SAFE_MANUAL_REASONS = frozenset({MANUAL_REASON_FOREIGN})
# Статусы после apply_single, означающие «отклик не ушёл и новой осмысленной причины нет» → вернуть needs_manual.
_RETRY_UNRESOLVED_STATUSES = ('matched', 'failed', 'drafted')


def can_retry_manual(skip_reason: str | None) -> bool:
    """Безопасно и осмысленно ли повторить отклик ботом по needs_manual с этой причиной (allowlist, точное сравнение)."""
    return skip_reason in _RETRY_SAFE_MANUAL_REASONS


async def _retry_manual_apply(ctx: AppContext, vid: str) -> None:
    """Повтор отклика по needs_manual: проверки паузы ДО requeue; неудача → needs_manual с прежней причиной."""
    nf = ctx.notifier
    if block.markup_paused(ctx):
        await nf.send(block.MARKUP_PAUSE_NOTICE)
        return
    if paused(ctx):
        await nf.send("HH на паузе из-за блока — повтор отклика отложен, вакансия осталась в ручных.")
        return
    fresh = ctx.db.hh_get(vid)
    if fresh is None or fresh['status'] != 'needs_manual' or not can_retry_manual(fresh['skip_reason']):
        await nf.send("Статус вакансии уже изменился.")
        return
    prev_reason = fresh['skip_reason']
    if not ctx.db.hh_requeue_if_needs_manual(vid):
        await nf.send("Статус вакансии уже изменился.")
        return
    ctx.db.log('hh', 'manual_retry', target=vid, result='ok')
    await apply_single(ctx, vid, dry_run=False)
    if ctx.db.hh_restore_needs_manual(vid, prev_reason, _RETRY_UNRESOLVED_STATUSES):
        ctx.db.log('hh', 'manual_retry', target=vid, result='restored')
        await nf.send("🔁 Повтор не удался — вакансия осталась в ручных (причина прежняя).")


async def show_no_reaction(ctx: AppContext, items, total, days) -> None:
    nf = ctx.notifier
    if ctx.hh_deferred_active:
        await nf.send("Просмотр отложенных уже идёт.")
        return
    ctx.hh_deferred_active = True
    try:
        if not ctx.hh_running:
            ctx.hh_stop_requested = False
        if not items:
            await nf.send(NO_REACTION_EMPTY)
            return
        if total > len(items):
            await nf.send(f"⏳ Без реакции (старше {days} дн.): {total}. Показываю {len(items)} лучших по мэтчу.")
        else:
            await nf.send(f"⏳ Без реакции (старше {days} дн.): {len(items)}.")
        from aiogram.types import InlineKeyboardButton

        from part_tg_outreach import (
            _send_lock,
            deferred_mail,
            outreach_task,
            tg_deferred_card,
            tg_deferred_open,
            tg_deferred_options,
            tg_hh_already_applied,
        )

        for item in items:
            if ctx.hh_stop_requested:
                break
            if item['source'] == 'hh':
                vid = item['vacancy_id']
                cur = ctx.db.hh_get(vid)
                if cur is None or cur['status'] not in ('matched', 'needs_manual', 'drafted'):
                    continue
                manual = cur['status'] == 'needs_manual'
                options = ([('manual', '✅ Откликнулся вручную'), ('decline', '❌ Не интересно')]
                           if manual else TRIAGE_OPTIONS)
                if manual and can_retry_manual(cur['skip_reason']):
                    options = [('retry', '🔁 Попробовать откликнуться ботом'), *options]
                extra = None
                if manual and cur['url']:
                    extra = [[InlineKeyboardButton(text='🌐 Открыть на HH', url=cur['url'])]]
                choice = await nf.triage("🌐 HH: " + _deferred_card(cur, ctx_profiles(ctx)), options,
                                         header="Без реакции:", extra_rows=extra)
                if choice == 'apply':
                    if ctx.hh_stop_requested:
                        break
                    await apply_single(ctx, vid, dry_run=False)
                elif manual and choice == 'retry':
                    if ctx.hh_stop_requested:
                        break
                    await _retry_manual_apply(ctx, vid)
                elif manual and choice in ('manual', 'decline'):
                    updated = (ctx.db.hh_mark_manual_if_needs_manual(vid) if choice == 'manual'
                               else ctx.db.hh_decline_if_needs_manual(vid))
                    if updated:
                        ctx.db.log('hh', 'manual_applied' if choice == 'manual' else 'declined',
                                   target=vid, result='ok')
                    await nf.send(("✅ Отметил как отклик вручную." if choice == 'manual' else "❌ Убрал.")
                                  if updated else "Статус вакансии уже изменился.")
                elif choice in ('defer', 'decline'):
                    if choice == 'defer':
                        updated = ctx.db.hh_update_pre_send(vid, status='deferred', skip_reason='отложено владельцем')
                    else:
                        updated = ctx.db.hh_decline_if_pre_send(vid)
                    if updated:
                        await nf.send("📌 Отложил." if choice == 'defer' else "❌ Убрал.")
                    else:
                        cur = ctx.db.hh_get(vid)
                        if cur is not None and cur['status'] == 'needs_manual':
                            await nf.send("Нужен ручной отклик по ссылке — статус не меняю.")
                        else:
                            await nf.send("Статус вакансии уже изменился.")
                continue
            row_id = item['id']
            cur = ctx.db.get_tg_vacancy(row_id)
            if not _tg_still_no_reaction(cur):
                continue
            previous_status = cur['outreach_status']
            options = ([('manual', '✅ Откликнулся вручную'), ('decline', '🚫 Не интересно')]
                       if previous_status == 'needs_manual' else tg_deferred_options(cur))
            choice = await nf.triage(
                "✈️ TG: " + tg_deferred_card(cur, profile_country(profile_for_vacancy(ctx, cur)), ctx_profiles(ctx), profile=profile_for_vacancy(ctx, cur), cfg=ctx.app.cfg),
                options, header="Без реакции:")
            if ctx.hh_stop_requested:
                break
            async with _send_lock:
                cur = ctx.db.get_tg_vacancy(row_id)
                if not _tg_still_no_reaction(cur) or cur['outreach_status'] != previous_status:
                    choice = 'changed'
                elif choice == 'manual':
                    if previous_status != 'needs_manual' and 'manual' not in dict(tg_deferred_options(cur)):
                        choice = 'changed'
                    elif tg_hh_already_applied(ctx, cur):
                        choice = 'hh'
                    elif not ctx.db.tg_mark_applied_manual(row_id, utcnow_iso()):
                        choice = 'changed'
                elif choice == 'defer':
                    ctx.db.update_tg_vacancy(row_id, outreach_status='deferred')
                elif choice == 'decline':
                    ctx.db.update_tg_vacancy(row_id, outreach_status='declined')
            if choice == 'changed':
                await nf.send("Статус вакансии уже изменился.")
                continue
            if choice == 'hh':
                await nf.send("На HH уже есть отклик — не дублирую.")
                continue
            if choice in ('write', 'open', 'mail'):
                try:
                    if choice == 'write':
                        await outreach_task(ctx, row_id)
                    elif choice == 'open':
                        await tg_deferred_open(ctx, cur)
                    else:
                        await deferred_mail(ctx, row_id)
                except Exception:
                    message = ('Не удалось подготовить черновик письма' if choice == 'mail'
                               else 'Не удалось подготовить отклик')
                    ctx.log.warning('[part_hh] %s', message, exc_info=True)
                    try:
                        await nf.send(message + ', проверьте вакансию вручную.')
                    except Exception:
                        ctx.log.warning('[part_hh] Не удалось отправить уведомление', exc_info=True)
            elif choice == 'defer':
                await nf.send("📌 Отложил.")
            elif choice == 'decline':
                await nf.send("🚫 Убрал.")
            elif choice == 'manual':
                await nf.send("✅ Отметил как отклик вручную.")
    finally:
        ctx.hh_deferred_active = False
        if not ctx.hh_running:
            ctx.hh_stop_requested = False


_PREVIEW_SCAN = 12   # /hh_test: сколько вакансий просмотреть, не гоняя всю выдачу
_HH_LOCK = asyncio.Lock()   # один доступ к профилю HH за раз (скрининг/отклик/тест не сталкиваются)


class HHPaused(Exception):
    pass


class HHBusy(Exception):
    pass


async def ensure_resume_ids(ctx, page) -> None:
    if ctx.hh_resume_ids_resolved:
        return
    try:
        cached = json.loads(ctx.db.get_meta('hh_resume_ids') or '{}')
        if not isinstance(cached, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in cached.items()
        ):
            cached = {}
    except Exception as exc:
        ctx.log.warning('[part_hh] Не удалось прочитать кэш ID резюме: %s', type(exc).__name__)
        cached = {}
    for key, value in cached.items():
        ctx.resume_ids.setdefault(key, value)
    if not any(b.hh_title for b in ctx.app.cfg.resumes):
        ctx.hh_resume_ids_resolved = True
        return
    try:
        entries = await parser.collect_resume_ids(page, ctx.app.cfg.hh.base_url)
        if not entries:
            ctx.hh_resume_ids_attempts += 1
            ctx.log.warning('[part_hh] ID резюме не найдены')
            if ctx.hh_resume_ids_attempts >= 3:
                ctx.log.warning('[part_hh] Прекращаем поиск ID резюме до перезапуска процесса')
                ctx.hh_resume_ids_resolved = True
            return
        resolved = resolve_resume_ids(ctx.app.cfg.resumes, entries)
        for binding in ctx.app.cfg.resumes:
            if binding.hh_title:
                if binding.key in resolved:
                    ctx.resume_ids[binding.key] = resolved[binding.key]
                else:
                    ctx.resume_ids.pop(binding.key, None)
        valid_keys = {b.key for b in ctx.app.cfg.resumes}
        for key in list(ctx.resume_ids):
            if key not in valid_keys:
                ctx.resume_ids.pop(key)
        ctx.db.set_meta('hh_resume_ids', json.dumps(ctx.resume_ids))
        ctx.hh_resume_ids_resolved = True
        ctx.log.info('[part_hh] Найдено ID резюме: %d', len(resolved))
    except (parser.HHBlocked, parser.HHCheckUnknown):
        raise
    except Exception as exc:
        ctx.log.warning('[part_hh] Не удалось получить ID резюме: %s', type(exc).__name__)


@asynccontextmanager
async def _guarded_page(ctx):
    async with _HH_LOCK:
        if paused(ctx):
            raise HHPaused
        async with hh_page(cfg=ctx.app.cfg.hh) as page:
            yield page


async def list_hh_resumes(ctx) -> list[tuple[str, str]]:
    if _HH_LOCK.locked():
        raise HHBusy
    async with _guarded_page(ctx) as page:
        return await parser.collect_resume_ids(page, ctx.app.cfg.hh.base_url)

from core.hh_delivery import delivery_lock as _HH_CARD_LOCK  # noqa: E402 (поздний импорт против циклической зависимости)


async def _cv_texts(ctx, key) -> list[str]:
    """Тексты CV профиля `key` для письма-конструктора (#262; язык письма выбирается по тексту)."""
    cv_path = effective_cv_path(ctx, key)
    return await asyncio.to_thread(letter_cv.cv_texts, ctx.app.root, cv_path) if cv_path else []


LOW_FACTS_WARNING = '⚠️ Мало фактов для письма: в резюме не нашлось строк под эту вакансию. Проверь письмо перед отправкой.\n\n'


def _guard_cover(ctx, cover: str, salary_text: str = "", vacancy_text: str = "", intro: str = "") -> list[str]:
    """LetterGuard: проверка письма на чужие числа/ссылки/контакты (инъекция из вакансии).
    Возвращает список нарушений (пусто = чисто). Не блокирует — только предупреждает."""
    from core.letter_guard import extract_numbers, from_profile
    try:
        guard = from_profile(ctx.app.profile)
        warns = guard.check(cover, extra_numbers=extract_numbers(salary_text))
    except Exception as exc:
        ctx.log.exception("[part_hh] LetterGuard check failed")
        warns = [f"не удалось проверить письмо ({type(exc).__name__}); проверь вручную"]
    flags = detect_flags(cover, vacancy_text, [*safe_phrases(vacancy_text), intro])
    _, phrase_warns = confirm_lines(cover, vacancy_text)
    warns.extend(phrase_warns)
    if cover_gap_warning(cover):
        warns.append("стиль: проверь шаблоны/оправдательные перефразы")
    warns.extend(flag_lines(flags))
    return warns


def _cover_header(base: str, warns: list[str]) -> str:
    if not warns:
        return base
    return ("⚠️ Проверь письмо (возможны ошибки стиля или инъекция из вакансии):\n• "
            + "\n• ".join(display_warnings(warns)) + "\n\n" + base)


def manual_needed_keyboard(vac_id: str):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Откликнулся вручную", callback_data=f"hhmanual:{vac_id}"),
        InlineKeyboardButton(text="❌ Не интересно", callback_data=f"hhmdecline:{vac_id}"),
    ]])


def _apply_kb(vac_id: str, scores=None):
    """Кнопки фоновой карточки: отклик, отложить или «не интересно» (+ разбивка v2, если есть)."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    rows = [[
        InlineKeyboardButton(text="✍️ Откликнуться", callback_data=f"hhapply:{vac_id}"),
        InlineKeyboardButton(text="📌 Отложить", callback_data=f"hhdefer:{vac_id}"),
        InlineKeyboardButton(text="👎 Не интересно", callback_data=f"hhskip:{vac_id}"),
    ]]
    v2_row = v2_button_row('hh', vac_id, scores)
    if v2_row:
        rows.append(v2_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _shadow_v2(ctx, vac_id, text, scores, best_key, required=None):
    """Скоринг v2 в тени для победителя: посчитать и дописать в `match_scores` строки HH.

    Возвращает оценки для карточки: с v2, если он посчитан И сохранён, иначе исходные. Не бросает.
    """
    try:
        shadow = await with_v2(ctx, text, scores, best_key, required=required)
        if shadow is scores:
            return scores
        if ctx.db.hh_update_pre_send(vac_id, match_scores=json.dumps(shadow, ensure_ascii=False)):
            return shadow
        ctx.log.warning('[part_hh] оценка v2 не сохранена: статус вакансии уже изменился')
    except Exception as exc:
        ctx.log.warning('[part_hh] оценка v2 не сохранена: %s', type(exc).__name__, exc_info=True)
    return scores


def _success_notice(title: str, url: str) -> str:
    return f"✅ Откликнулся: {title}\n{url}"


def _vacancy_url(base_url: str, vacancy_id: str) -> str:
    """Build recovery/callback links from the configured HTTPS host and numeric ID."""
    if not isinstance(vacancy_id, str) or not re.fullmatch(r"[0-9]+", vacancy_id):
        raise ValueError("Некорректный ID вакансии HH")
    try:
        base = urlsplit(base_url)
        if (base.scheme != "https" or not base.hostname or base.username or base.password
                or (base.port or 443) != 443 or base.path not in ("", "/")
                or base.query or base.fragment):
            raise ValueError("Некорректный адрес HH")
    except (TypeError, ValueError) as exc:
        raise ValueError("Некорректный адрес HH") from exc
    return f"{base_url.rstrip('/')}/vacancy/{vacancy_id}"


async def _ensure_v2(ctx, vac_id, text, required=None) -> bool:
    """Досчитать v2 победителя для карточки, которая сейчас уйдёт владельцу. Не бросает.

    Идемпотентно: у победителя уже есть v2 (в т.ч. восстановленная карточка) → LLM не зовём.
    Нет текста вакансии (восстановленная карточка без v2) → пропуск. True = v2 дописан в строку.
    """
    try:
        if not text or not scoring_v2_enabled(ctx):
            return False
        row = ctx.db.hh_get(vac_id)
        scores = scores_from_json(row['match_scores']) if row is not None else None
        if not scores or v2_of(scores) is not None:
            return False
        return await _shadow_v2(
            ctx, vac_id, text, scores, best_key_from_scores(scores), required=required,
        ) is not scores
    except Exception as exc:
        ctx.log.warning('[part_hh] оценка v2 не посчитана: %s', type(exc).__name__, exc_info=True)
        return False


def _dedup_roles(ctx) -> tuple[str, ...]:
    """Роли всех профилей (target_roles + adjacent_roles) для hh_canonical_key."""
    return dedup_roles(gate_profiles(ctx))


def _screen_card_pending(ctx, v, cfg, roles=()) -> bool:
    """Пойдёт ли карточка скрининга владельцу — те же условия, что под локом, но без записей в БД."""
    try:
        row = ctx.db.hh_get(v["id"])
        if not row or row["status"] != "matched" or row["recommendation_delivered_at"]:
            return False
        if ctx.db.hh_delivered(v["id"]):
            return False
        return not ctx.db.hh_canonical_seen(hh_canonical_key(v["company"], v["title"], roles),
                                            cfg.dedup_region_days)
    except Exception as exc:
        ctx.log.warning('[part_hh] проверка карточки перед v2 не удалась: %s', type(exc).__name__)
        return False


async def _send_screen_results(ctx: AppContext, cards: list, cfg, roles=None) -> int:
    """Разослать карточки скрининга в порядке приоритета: сперва «горящие» (свежие+высокий
    мэтч) мгновенным пингом, затем остальные по убыванию свежесть×мэтч. Квоту НЕ используем
    как блокатор показа — только для пометки «сверх лимита» у горящих."""
    nf = ctx.notifier
    if roles is None:
        roles = _dedup_roles(ctx)
    hot, rest = ranking.split_and_sort(cards)

    over_quota = False
    sent_today = 0
    if hot:
        sent_today = ctx.db.hh_sent_since(local_day_start_utc(ctx.app.cfg))
        over_quota = sent_today >= cfg.daily_limit

    delivered = 0
    for _prio, is_hot, v, info, pub, *tail in hot + rest:
        text = tail[0] if tail else ''
        # Скоринг v2 в тени — ДО лока доставки: LLM-вызов не держит другие карточки (TG/HH).
        # Сначала дешёвая проверка «карточка ещё пойдёт» (без записей), полные проверки — ниже под локом.
        if text and _screen_card_pending(ctx, v, cfg, roles):
            required = info.get('_required_languages') if info else None
            await _ensure_v2(
                ctx, v["id"], text, required=set(required) if required is not None else None,
            )
        async with _HH_CARD_LOCK:
            row = ctx.db.hh_get(v["id"])
            if not row or row["status"] != "matched" or row["recommendation_delivered_at"]:
                continue
            entry = v2_of(scores_from_json(row['match_scores'])) or {}
            llm_format = entry.get('work_format')
            llm_cut = office_format(f"{v.get('title', '')}\n{text}", llm_format=llm_format, fmt='unclear') if text and llm_format else None
            if llm_cut:
                winner = best_key_from_scores(scores_from_json(row['match_scores']))
                profiles = ctx_profiles(ctx) or {'default': getattr(ctx.app, 'profile', None)}
                if winner not in format_accepting_profiles(profiles, llm_cut):
                    ctx.db.hh_update_pre_send(v['id'], status='skipped', skip_reason=OFFICE_CUT_REASON)
                    ctx.log.info('[part_hh] пропуск «%s» (%s)', v['title'], OFFICE_CUT_REASON)
                    continue
            if ctx.db.hh_delivered(v["id"]):
                ctx.db.hh_update_pre_send(v["id"], recommendation_delivered_at=utcnow_iso())
                continue
            key = hh_canonical_key(v["company"], v["title"], roles)
            if ctx.db.hh_canonical_seen(key, cfg.dedup_region_days):
                ctx.db.hh_update_pre_send(v["id"], status="skipped",
                                          skip_reason="дубль вакансии (другой регион)")
                continue
            note = (f"\n⚠️ Дневной лимит бота исчерпан ({sent_today}/{cfg.daily_limit}) — "
                    f"это отклик сверх лимита." if is_hot and over_quota else "")
            prefix = "🔥 Горящая вакансия (свежая + высокий мэтч):\n" if is_hot else ""
            await nf.bot.send_message(nf.owner_id, prefix + _format_card(v, info, pub, row, ctx_profiles(ctx)) + note,
                                      reply_markup=_apply_kb(v["id"], row["match_scores"]))
            ctx.db.mark_hh_delivered(v["id"])
            ctx.db.mark_hh_canonical_delivered(key)
            ctx.db.hh_update_pre_send(v["id"], recommendation_delivered_at=utcnow_iso())
            delivered += 1
    return delivered


def _hh_search_has_roles(search) -> bool:
    return bool(search.professional_role)


def missing_roles_alert_decision(bindings, single_roles, alerted):
    missing = ({b.key for b in bindings if not b.professional_role} if bindings
               else ({'__single__'} if not single_roles else set()))
    return missing - set(alerted), set(alerted) - missing


async def _alert_missing_roles(ctx):
    async with _missing_roles_alert_lock:
        await _alert_missing_roles_locked(ctx)


async def _alert_missing_roles_locked(ctx):
    key = 'hh_roles_missing_alerted'
    raw = ctx.db.get_meta(key)
    try:
        alerted = json.loads(raw) if raw else []
        if not isinstance(alerted, list) or not all(isinstance(x, str) for x in alerted):
            raise ValueError('expected list of keys')
    except (ValueError, TypeError):
        ctx.log.warning('[part_hh] invalid missing roles alert state', exc_info=True)
        alerted = []
    bindings = ctx.app.cfg.resumes
    pending, cleared = missing_roles_alert_decision(bindings, ctx.app.cfg.hh.search.professional_role, alerted)
    saved = set(alerted) - cleared
    if cleared:
        ctx.db.set_meta(key, json.dumps(sorted(saved), ensure_ascii=False))
    labels = {b.key: b.title or b.key for b in bindings}
    for binding_key in sorted(pending):
        if binding_key == '__single__' and not bindings:
            message = '⚠️ Роли HH не заданы — поиск на HH пропущен. Задай в /panel → ⚙️ Настройки → 👔 Роли'
        else:
            message = (f'⚠️ У профиля «{labels[binding_key]}» не заданы роли HH — на HH он не ищется. '
                       'Задай в /panel → ⚙️ Настройки → 👔 Роли')
        try:
            sent = await ctx.notifier.send(message)
            if sent is None:
                raise ValueError('notification was not sent')
        except Exception:
            ctx.log.warning('[part_hh] failed to send missing roles alert for %s', binding_key, exc_info=True)
            continue
        saved.add(binding_key)
        ctx.db.set_meta(key, json.dumps(sorted(saved), ensure_ascii=False))


async def run_hh_cycle(ctx: AppContext, dry_run: bool = True,
                       max_apply: int | None = None, preview: bool = False,
                       screen_only: bool = False, max_scan: int | None = None) -> None:
    """screen_only=True — фоновый режим: НЕ блокируем подтверждением, а шлём карточку
    мэтча с кнопкой «Откликнуться» и идём дальше (max_scan — размер батча)."""
    global _profile_missing_logged
    if not dry_run and not screen_only and block.markup_paused(ctx):
        await ctx.notifier.send(block.MARKUP_PAUSE_NOTICE)
        return
    if paused(ctx):
        return
    cfg = ctx.app.cfg.hh
    negation = ctx.app.cfg.tg_monitor.filter.negation   # #158: shared keyword-gate negation rules
    nf = ctx.notifier
    await _alert_missing_roles(ctx)

    if ctx.textgen is None:
        if not screen_only:
            await nf.send("HH: LLM недоступна — генерация невозможна. Останов.")
        return

    remaining = 10 ** 9   # в скрининге лимит откликов не действует (мы не отправляем)
    if not screen_only:
        since = local_day_start_utc(ctx.app.cfg)
        sent_today = ctx.db.hh_sent_since(since)       # только отклики бота
        manual_today = ctx.db.hh_manual_since(since)   # твои ручные — отдельно, не в квоту
        remaining = cfg.daily_limit - sent_today
        if remaining <= 0:
            await nf.send(f"HH: дневной лимит бота исчерпан ({sent_today}/{cfg.daily_limit}). "
                          f"Твоих ручных сегодня: {manual_today} (в квоту не идут).")
            return
        await nf.send(f"HH: запускаю прогон ({'DRY-RUN' if dry_run else 'РЕАЛЬНЫЙ'}). "
                      f"Лимит бота на сегодня: {remaining} из {cfg.daily_limit} "
                      f"(твоих ручных сегодня: {manual_today}).")
    # Кооперативная остановка: /stop выставит hh_stop_requested — проверяем в цикле.
    ctx.hh_running = True
    if not ctx.hh_deferred_active:
        ctx.hh_stop_requested = False
    applied = scanned = shown = 0
    best = None                     # (score, v, info) — лучшая из НЕ прошедших порог
    now = datetime.now(UTC)   # один момент для расчёта свежести батча
    interactive_cards: list = []
    matched_cards: list = []        # screen_only: копим прошедших порог → сортируем свежесть×мэтч
    style_keys: list = []           # правило 4б: канон-ключи карточек, возвращённых в поток («Не сейчас»)
    batch_keys: set = set()         # канон-ключи уже накопленных карточек (дедуп регион-дублей в батче)
    dedup_role_names = _dedup_roles(ctx)   # роли всех профилей для регион-дедупа (раз на цикл)
    delivery_started = False
    consecutive_analysis_failures = 0
    pending_source = None
    try:
        # лок (один доступ к профилю HH) + браузер — оба освобождаются на выходе
        async with _guarded_page(ctx) as page:
            await ensure_resume_ids(ctx, page)
            profiles = ctx_profiles(ctx) or {"default": ctx.app.profile}
            search = build_hh_search(cfg, ctx.app.cfg.resumes, profiles,
                                     lambda country: resolve_hh_area(country, ctx.app.cfg.onboard_form.country_names_ru))
            key = parser.build_search_url(cfg.base_url, search)
            if ctx.hh_pending_key != key:
                if ctx.hh_pending_key and ctx.hh_pending:
                    ctx.log.info('[part_hh] параметры поиска изменились — очередь необработанных сброшена')
                ctx.hh_pending = {}
                ctx.hh_pending_key = key
            if not _hh_search_has_roles(search):
                ctx.log.warning("[part_hh] роли HH не заданы — поиск пропущен")
                return
            try:
                vacs = await parser.collect_vacancies(
                    page, cfg.base_url, search, is_seen=lambda vid: vid in ctx.hh_pending or ctx.db.hh_get(vid) is not None,
                    max_pages=cfg.max_pages_per_pass, page_delay=cfg.page_delay_seconds,
                    stop_seen_share=cfg.stop_seen_share,
                )
            except (parser.HHBlocked, parser.HHCheckUnknown) as exc:
                try:
                    cards = [*getattr(exc, 'collected', []), *ctx.hh_pending.values()]
                    ctx.hh_pending, dropped = _pending_cards(
                        v for v in cards if not v.get('_recovery') and ctx.db.hh_get(v['id']) is None)
                    ctx.log.info('[part_hh] очередь необработанных: %d, отброшено по лимиту: %d',
                                 len(ctx.hh_pending), dropped)
                except Exception:
                    ctx.log.warning('[part_hh] не удалось пересчитать очередь необработанных вакансий', exc_info=True)
                raise
            ctx.log.info("[part_hh] собрано %d вакансий", len(vacs))
            collected_ids = {v['id'] for v in vacs}
            vacs += [card for vid, card in ctx.hh_pending.items() if vid not in collected_ids]

            new = []
            recovery_rows = ctx.db.hh_recovery_candidates(ctx.run_id)
            recover_by_id = {row["vacancy_id"]: row for row in recovery_rows}
            for v in vacs:
                existing = ctx.db.hh_get(v["id"])
                if existing:
                    if v["id"] not in recover_by_id:
                        continue
                    v = dict(v)
                    v["_recovery"] = dict(existing)
                    recover_by_id.pop(v["id"], None)
                hay = v["title"] + "\n" + v["company"]
                if not v.get("_recovery") and first_forbidden(hay, cfg.stop_words, negation) is not None:
                    ctx.db.add_hh(v["id"], v["title"], v["company"], v["url"], status="skipped")
                    ctx.db.update_hh(v["id"], skip_reason="стоп-слово")
                    continue
                new.append(v)
            # Reissue pre-send work even when HH no longer returns the vacancy in the
            # current search page. It still requires a fresh user confirmation.
            for row in recover_by_id.values():
                try:
                    url = _vacancy_url(cfg.base_url, row["vacancy_id"])
                except ValueError:
                    ctx.log.warning("[part_hh] восстановление пропущено: некорректный ID/адрес HH")
                    continue
                new.append({"id": row["vacancy_id"], "title": row["title"] or "",
                            "company": row["company"] or "", "url": url,
                            "_recovery": dict(row)})

            pending_source = new
            scan_cap = max_scan or (_PREVIEW_SCAN if preview else len(new))
            if screen_only and not new:
                return   # фон: нечего показывать — тихо выходим (finally освободит лок)
            if not screen_only:
                await nf.send(f"HH: новых вакансий — {len(new)}. "
                              f"Оцениваю соответствие профилю"
                              f"{f' (первые {scan_cap})' if preview and len(new) > scan_cap else ''}…")

            for v in new:
                if ctx.hh_stop_requested:
                    await nf.send("⏸ HH: прогон остановлен по /stop.")
                    break
                if applied >= remaining or (max_apply and applied >= max_apply):
                    break
                if not screen_only and (len(interactive_cards) >= remaining or
                                        (max_apply and len(interactive_cards) >= max_apply)):
                    break
                if scanned >= scan_cap:
                    break
                recovery = v.get("_recovery")
                current = ctx.db.hh_get(v["id"])
                if recovery and (not current or current["status"] != recovery["status"]):
                    continue
                # Пред-скоринг дедуп регион-дублей (до LLM): batch_keys ловит дубль внутри текущего
                # батча (ещё не доставленного), hh_canonical_seen — доставленный в прошлом батче/скане.
                # Не дробим глобальную сортировку свежесть×мэтч (в отличие от раннего флуша).
                key = hh_canonical_key(v["company"], v["title"], dedup_role_names)
                if key in batch_keys or ctx.db.hh_canonical_seen(key, cfg.dedup_region_days):
                    ctx.db.add_hh(v["id"], v["title"], v["company"], v["url"], status="found")
                    ctx.db.hh_update_pre_send(v["id"], status="skipped",
                                              skip_reason="дубль вакансии (другой регион)")
                    continue
                if recovery and recovery["status"] in ("matched", "drafted"):
                    try:
                        info = json.loads(recovery.get("recommendation_data") or "")
                    except (TypeError, json.JSONDecodeError):
                        info = None
                else:
                    info = None
                ctx.db.add_hh(v["id"], v["title"], v["company"], v["url"], status="found")
                if recovery and recovery["status"] in ("found", "failed"):
                    if not ctx.db.hh_update_pre_send(v["id"], status="found"):
                        continue
                if not recovery or recovery["status"] in ("found", "failed"):
                    if not ctx.db.hh_update_pre_send(v["id"], last_attempt_run=ctx.run_id):
                        continue

                if info is not None:
                    text = ""
                    published_at = recovery.get("published_at")
                else:
                    text = await parser.fetch_vacancy_text(page, v["url"])
                    description_found = getattr(text, 'description_found', True)
                    published_at = await parser.parse_published_at(page)   # для ранжирования свежесть×мэтч
                profiles = ctx_profiles(ctx) or {'default': ctx.app.profile}
                if info is None:
                    # Ключ профиля в заголовке или описании и отсев нецелевых ролей
                    # этого профиля. HH-поиск общий на все резюме -> вакансия проходит,
                    # если проходит хотя бы для одного профиля (глобальные стоп-слова
                    # TG здесь не применяются, как и раньше).
                    gate = profile_keyword_gate(f"{v.get('title', '')}\n{text}", profiles, (), negation)
                    if not gate.passed:
                        skip = gate_skip_reason(gate.reason)
                        if not ctx.db.hh_update_pre_send(
                            v["id"], status="skipped", skip_reason=skip
                        ):
                            continue
                        ctx.log.info("[part_hh] пропуск «%s» (%s)", v["title"], skip)
                        continue
                    profiles = {key: profiles[key] for key in gate.profiles}
                    cut_format = office_format(text) if description_found else None
                    if cut_format and not format_accepting_profiles(profiles, cut_format):
                        if not ctx.db.hh_update_pre_send(
                            v["id"], status="skipped", skip_reason=OFFICE_CUT_REASON
                        ):
                            continue
                        ctx.log.info("[part_hh] пропуск «%s» (%s)", v["title"], OFFICE_CUT_REASON)
                        continue
                # Короткая пауза на чтение (не антибан-задержка): длинная пауза нужна
                # только после реального отклика, не между простым скорингом.
                if info is None:
                    await asyncio.sleep(random.uniform(2, 6))
                if ctx.hh_stop_requested:
                    await nf.send("⏸ HH: прогон остановлен по /stop.")
                    break

                # единый анализ: match-скор (с учётом з/п) + краткое описание (формат,
                # домен, компания, зарплата). По одному LLM-вызову на профиль.
                best_key = _recovered_best_key(recovery, ctx.log) if info is not None else None
                if info is None:
                    try:
                        result, info = await _analyze_profiles(ctx, text, profiles)
                    except HHOfficeCut:
                        ctx.db.hh_update_pre_send(v['id'], status='skipped', skip_reason=OFFICE_CUT_REASON)
                        continue
                    except HHGeoLocked as exc:
                        ctx.db.hh_update_pre_send(
                            v['id'], status='skipped',
                            skip_reason=f"удалёнка только {', '.join(sorted(exc.countries))}",
                        )
                        continue
                    except Exception as exc:
                        vac_id = v['id']
                        ctx.log.warning('[part_hh] analysis failed vacancy=%s: %s', vac_id, type(exc).__name__)
                        try:
                            ctx.db.log('hh', 'analysis_unparsed', target=vac_id, result='event',
                                       detail=type(exc).__name__)
                        except Exception:
                            ctx.log.warning('HH analysis event logging failed', exc_info=True)
                        failures = _ANALYSIS_FAILS.get(vac_id, 0) + 1
                        _ANALYSIS_FAILS[vac_id] = failures
                        consecutive_analysis_failures += 1
                        if failures >= 3:
                            ctx.db.hh_update_pre_send(vac_id, status='failed',
                                skip_reason='анализ LLM не распознан (3 попытки)', last_attempt_run=ctx.run_id)
                            ctx.log.warning('[part_hh] analysis failed three times vacancy=%s', vac_id)
                        else:
                            ctx.db.hh_update_pre_send(vac_id, status='found', last_attempt_run=None)
                        if consecutive_analysis_failures >= 3:
                            ctx.log.warning('[part_hh] LLM analysis failing repeatedly; stopping this run')
                            break
                        continue
                    consecutive_analysis_failures = 0
                    _ANALYSIS_FAILS.pop(v['id'], None)
                    best_key = result.best_key
                    if not ctx.db.hh_update_pre_send(
                        v["id"], match_scores=json.dumps(result.scores, ensure_ascii=False),
                        match_score=result.best_score, match_reason=result.best_reason,
                    ):
                        continue
                score = info["score"]
                scanned += 1
                if best is None or score > best[0]:
                    best = (score, v, info)
                threshold = threshold_for_key(cfg, ctx.app.cfg.resumes, best_key)
                raw_score = info.get('raw_score', score)
                gate_score = min(raw_score, info.get('language_gate_score', raw_score))
                if gate_score < threshold:
                    if not ctx.db.hh_update_pre_send(v["id"], status="skipped",
                                     skip_reason=f"match {gate_score}% < {threshold}%"):
                        continue
                    ctx.log.info("[part_hh] пропуск «%s» (match %d%%)", v["title"], score)
                    continue

                shown += 1
                if not ctx.db.hh_update_pre_send(v["id"], status="matched", published_at=published_at,
                                 recommendation_data=json.dumps(info, ensure_ascii=False),
                                 last_recommended_run=ctx.run_id,
                                 recommendation_delivered_at=None):
                    continue
                if screen_only:
                    # фон: не блокируем и не шлём сразу — копим, чтобы разослать карточки
                    # отсортированными по свежесть×мэтч (горящие первыми) в конце батча.
                    fresh = ranking.freshness(published_at, now, cfg.vacancy_max_age_days)
                    prio = ranking.priority(score, fresh, cfg)
                    hot = ranking.is_hot(score, published_at, now, cfg)
                    matched_cards.append((prio, hot, v, info, published_at, text))
                    batch_keys.add(key)   # регион-дубли дальше по батчу отсекутся до скоринга
                    continue
                interactive_cards.append((v, info, published_at, key, text, score))
        for v, info, published_at, key, text, score in interactive_cards:
            if not dry_run and profile_is_empty(ctx.app.profile):
                if not _profile_missing_logged:
                    _profile_missing_logged = True
                    ctx.log.warning('[part_hh] interactive applying skipped: profile missing')
                    await ctx.notifier.send(PROFILE_REQUIRED_TEXT)
                break
            if ctx.hh_stop_requested or applied >= remaining or (max_apply and applied >= max_apply):
                break
            if ctx.db.hh_canonical_seen(key, cfg.dedup_region_days):
                ctx.db.hh_update_pre_send(v['id'], status='skipped',
                                          skip_reason='дубль вакансии (другой регион)')
                continue
            # Скоринг v2 в тени — прямо перед показом карточки, после проверок стопа/квоты/дублей.
            required = info.get('_required_languages')
            await _ensure_v2(
                ctx, v['id'], text, required=set(required) if required is not None else None,
            )
            row = ctx.db.hh_get(v['id'])
            entry = v2_of(scores_from_json(row['match_scores'])) if row else None
            llm_format = (entry or {}).get('work_format')
            llm_cut = office_format(f"{v.get('title', '')}\n{text}", llm_format=llm_format, fmt='unclear') if text and llm_format else None
            profiles = ctx_profiles(ctx) or {'default': ctx.app.profile}
            winner = best_key_from_scores(scores_from_json(row['match_scores'])) if row else None
            if llm_cut and winner not in format_accepting_profiles(profiles, llm_cut):
                ctx.db.hh_update_pre_send(v['id'], status='skipped', skip_reason=OFFICE_CUT_REASON)
                ctx.log.info('[part_hh] пропуск «%s» (%s)', v['title'], OFFICE_CUT_REASON)
                continue
            card = _format_card(v, info, published_at, row, ctx_profiles(ctx))
            outcome = await _dialog_guarded(
                ctx, vac_id=v['id'], url=v['url'], title=v['title'],
                decide_card=card, triage_card=card,
                salary=info.get('salary', ''), score=score, canonical_key=key,
                include_decide=True, text=text)
            if outcome.action == 'stopped':
                break
            if outcome.action == 'style':
                # карточка снова придёт в следующем цикле; до конца цикла ключ остаётся «доставленным» (без дубля)
                style_keys.append(key)
                continue
            if outcome.action == 'handled':
                continue

            res = await _submit_locked(ctx, v['id'], v['url'], outcome.cover_text,
                                       outcome.chosen_key, dry_run=dry_run)
            if res is _SUBMIT_PAUSED:
                break
            if res is None:
                continue
            st = res["status"]
            ctx.log.info("[part_hh] отклик vacancy=%s status=%s detail=%s",
                         v["id"], st, res.get("detail", ""))
            if st == "sent":
                # skip_reason=None: инвариант «у отправленного отклика нет
                # метки среза» (не тащить до-send заметки в воронку).
                ctx.db.update_hh(v["id"], status="sent", sent_at=utcnow_iso(),
                                 applied_by="bot", skip_reason=None, cover_letter=outcome.cover_text,
                                 **({'letter_variant': 'undelivered'} if res.get('letter_attached') is False
                                    and not res.get('letter_delivery_uncertain') else {}))
                applied += 1
                # лениво: циклический импорт при старте main.py
                from part_onboard import voice_learning_flow
                voice_learning_flow.schedule(ctx, outcome.chosen_key)
                from part_onboard import phrase_offer_flow
                _row = ctx.db.hh_get(v['id'])
                phrase_offer_flow.schedule(ctx, _row['bot_draft'] if _row and 'bot_draft' in _row.keys() else None, outcome.cover_text, outcome.chosen_key)
                if res.get("letter_delivery_uncertain"):
                    await nf.send(f"✅ Отклик отправлен: {v['title']}, результат отправки "
                                  f"сопроводительного не подтверждён. Сначала проверь чат "
                                  f"с работодателем, не отправляй письмо повторно, если оно "
                                  f"уже появилось:\n{v['url']}")
                elif res.get("letter_attached") is False:
                    await nf.send(f"✅ Отклик отправлен: {v['title']}, но HH не подтвердил "
                                  f"добавление сопроводительного. Открой чат и добавь "
                                  f"письмо вручную:\n{v['url']}")
                else:
                    await nf.send(_success_notice(v['title'], v['url']))
            elif st == "cancelled":
                await nf.send(f"⏭ Отклик на «{v['title']}» отменён: статус уже изменился.")
            elif st == "dry_run":
                ctx.db.update_hh(v["id"], status="drafted")
                await nf.send(f"🧪 DRY-RUN «{v['title']}»: {res['detail']}")
            elif st == "already":
                ctx.db.update_hh(v["id"], status="skipped", skip_reason="уже откликались")
            elif st == "relogin":
                await report_relogin(ctx)
                break
            elif st == "blocked":
                await _handle_apply_result(ctx, v['id'], v['title'], v['url'], res, outcome.cover_text)
                break
            elif st == "check_unknown":
                await nf.send(f"⚠️ Не удалось проверить блокировку HH — отклик на «{v['title']}» пропущен, повтори позже:\n{v['url']}")
                break
            elif st == "questionnaire":
                ctx.db.update_hh(v["id"], status="needs_manual",
                                 skip_reason=MANUAL_REASON_QUESTIONNAIRE)
                await nf.send(f"📋 У «{v['title']}» анкета работодателя — авто-отклик не "
                              f"шлю, ответь вручную:\n{v['url']}",
                              reply_markup=manual_needed_keyboard(v['id']))
            elif st == "foreign_declined":
                ctx.db.update_hh(v["id"], status="needs_manual",
                                 skip_reason=MANUAL_REASON_FOREIGN)
                await nf.send(f"🌍 Отклик на «{v['title']}» не отправлен: вакансия в другой "
                              f"стране, подтверждения нет. Если хочешь откликнуться — "
                              f"сделай это вручную на сайте:\n{v['url']}",
                              reply_markup=manual_needed_keyboard(v['id']))
            elif st == "unknown":
                detail = res.get("detail", "HH не подтвердил результат отправки")
                ctx.db.update_hh(v["id"], status="needs_manual", skip_reason=detail)
                await nf.send(f"⚠️ Проверь отклик вручную: {v['title']} — {detail}\n{v['url']}",
                              reply_markup=manual_needed_keyboard(v['id']))
            else:
                ctx.db.update_hh(v["id"], status="failed", skip_reason=res.get("detail", ""))
                await nf.send(f"⚠️ Не вышло: {v['title']} — {res.get('detail','')}")
            if res.get('markup_missing'):
                await block.report_markup_broken(ctx, source='modal', text=canary.format_modal_alert(v['url'], res.get('screenshot', '')))
                break
            await _human_delay(cfg.delay_seconds)

        # Итог и рассылка выполняются без браузерной блокировки.
        if not screen_only:
            if shown == 0 and applied == 0:
                msg = (f"HH: просмотрел {scanned} вакансий — ни одной с мэтчем "
                       f"≥ {cfg.min_match_score}%.")
                if best is not None:
                    msg += f"\nЛучшая: «{best[1]['title']}» — {best[0]}%."
                await nf.send(msg)
                if preview and best is not None:
                    await nf.send("👀 Показываю лучшую для примера — как теперь выглядит "
                                  "карточка (она ниже порога, отклик не предлагаю):")
                    await nf.send(_format_card(best[1], best[2], row=ctx.db.hh_get(best[1]['id']), profiles=ctx_profiles(ctx)))
            else:
                await nf.send(f"HH: прогон завершён. "
                              f"{'Откликов' if not dry_run else 'DRY-RUN проб'}: {applied}. "
                              f"Показано карточек: {shown}, просмотрено: {scanned}.")

        # Браузер и лок уже освобождены — теперь шлём отсортированные карточки скрининга.
        if screen_only and matched_cards:
            delivery_started = True
            delivered = await _send_screen_results(ctx, matched_cards, cfg, dedup_role_names)
            await nf.send(f"🔎 Скрининг HH: показал {delivered} подходящих "
                          f"(просмотрено {scanned}).")
    except HHPaused:
        if screen_only and not delivery_started:
            ctx.db.hh_release_unsent_batch(ctx.run_id)
    except parser.HHCheckUnknown:
        if screen_only and not delivery_started:
            ctx.db.hh_release_unsent_batch(ctx.run_id)
        ctx.log.warning('[part_hh] HH block state unknown; skip this run')
    except parser.HHLoggedOut:
        if screen_only and not delivery_started:
            ctx.db.hh_release_unsent_batch(ctx.run_id)
        await report_relogin(ctx)
    except parser.HHBlocked:
        if screen_only and not delivery_started:
            ctx.db.hh_release_unsent_batch(ctx.run_id)
        await report_block(ctx)
    except Exception as e:
        if screen_only and not delivery_started:
            ctx.db.hh_release_unsent_batch(ctx.run_id)
        ctx.log.exception("[part_hh] ошибка цикла")
        if not screen_only:
            await nf.send(f"HH: ошибка прогона — {e}")
    finally:
        if pending_source is not None:
            try:
                ctx.hh_pending, dropped = _pending_cards(
                    v for v in pending_source if not v.get('_recovery') and ctx.db.hh_get(v['id']) is None)
                ctx.log.info('[part_hh] очередь необработанных: %d, отброшено по лимиту: %d',
                             len(ctx.hh_pending), dropped)
            except Exception:
                ctx.log.warning("[part_hh] не удалось пересчитать очередь необработанных вакансий", exc_info=True)
        if not screen_only:
            ctx.db.hh_release_recommendations([card[0]['id'] for card in interactive_cards])
            for style_key in style_keys:
                ctx.db.unmark_hh_canonical_delivered(style_key)
        ctx.hh_running = False
        if not ctx.hh_deferred_active:
            ctx.hh_stop_requested = False


async def _defer_markup_draft(ctx, vac_id):
    row = ctx.db.hh_get(vac_id)
    if row and row['status'] == 'drafted':
        if not ctx.db.hh_update_pre_send(vac_id, status='deferred'):
            ctx.log.warning('[part_hh] could not defer drafted vacancy %s', vac_id)
        else:
            ctx.db.log('hh', 'auto_deferred', target=vac_id, result='event', detail='markup')
    await ctx.notifier.send(block.MARKUP_PAUSE_NOTICE + '\nВакансия отложена — найдёшь в /deferred.')


async def _ask_foreign_apply(ctx, vac_id, timeout_s: int = 300):
    """HITL-подтверждение модалки HH «другая страна» (#170): спрашиваем владельца,
    нажимать ли «Все равно откликнуться». Молчание за timeout_s, отмена или ошибка —
    отказ (fail-safe, отклик не отправляется)."""
    row = ctx.db.hh_get(vac_id)
    title = row['title'] if row else vac_id
    try:
        choice = await asyncio.wait_for(
            ctx.notifier.choose(
                header=(f"🌍 «{title}» — HH: вакансия в другой стране.\n"
                        "Отклик НЕ отправлен: HH просит подтверждение.\n"
                        "Нажать «Все равно откликнуться»?"),
                options=[("apply", "🌍 Всё равно откликнуться"),
                         ("skip", "❌ Не откликаться")],
                default_key="skip", allow_cancel=True),
            timeout=timeout_s)
    except TimeoutError:
        ctx.log.warning("[part_hh] модалка «другая страна»: нет ответа владельца за %d с — "
                        "отклик отменён", timeout_s)
        return False
    except Exception as exc:
        ctx.log.warning("[part_hh] модалка «другая страна»: запрос подтверждения не удался (%s)",
                        type(exc).__name__)
        return False
    approved = choice == "apply"
    ctx.log.info("[part_hh] модалка «другая страна»: решение владельца — %s",
                 "откликнуться" if approved else "отказ")
    return approved


async def _submit_locked(ctx, vac_id, url, cover_text, chosen_key, *, dry_run, release_claim=False):
    if not dry_run and profile_is_empty(ctx.app.profile):
        if release_claim:
            row = ctx.db.hh_get(vac_id)
            if row and row['status'] == 'drafted':
                ctx.db.hh_update_pre_send(vac_id, status='matched')
        await ctx.notifier.send(PROFILE_REQUIRED_TEXT)
        return _SUBMIT_PAUSED
    try:
        async with _guarded_page(ctx) as page:
            row = ctx.db.hh_get(vac_id)
            if not row or row['status'] not in ('matched', 'drafted'):
                title = row['title'] if row else vac_id
                await ctx.notifier.send(f'⏭ Отклик на «{title}» отменён: статус уже изменился.')
                return None
            if not dry_run and block.markup_paused(ctx):
                if release_claim:
                    ctx.db.hh_update_pre_send(vac_id, status='matched')
                    await ctx.notifier.send(block.MARKUP_PAUSE_NOTICE)
                else:
                    await _defer_markup_draft(ctx, vac_id)
                return _SUBMIT_PAUSED
            rh, rt = resume_binding_for_key(ctx, chosen_key)
            return await apply_to_vacancy(
                page, url, cover_text, SCREENSHOTS, dry_run=dry_run,
                resume_hash=rh, resume_title=rt,
                on_status=lambda status: ctx.db.hh_set_apply_status(vac_id, status),
                on_foreign_modal=lambda: _ask_foreign_apply(ctx, vac_id))
    except HHPaused:
        row = ctx.db.hh_get(vac_id)
        if release_claim and row and row['status'] == 'drafted':
            ctx.db.hh_update_pre_send(vac_id, status='matched')
        elif row and row['status'] == 'drafted' and ctx.db.hh_update_pre_send(vac_id, status='deferred'):
            ctx.db.log('hh', 'auto_deferred', target=vac_id, result='event', detail='paused')
            await ctx.notifier.send('HH на паузе — отклик не отправлен. Вакансия отложена — найдёшь в /deferred.')
        return _SUBMIT_PAUSED


async def _dialog_guarded(ctx, **kwargs):
    vac_id = kwargs['vac_id']
    if vac_id in _DIALOG_ACTIVE:
        await ctx.notifier.send('По этой вакансии уже открыт диалог отклика — заверши его.')
        return ApplyDialogOutcome('handled')
    _DIALOG_ACTIVE.add(vac_id)
    try:
        return await run_apply_dialog(ctx, **kwargs)
    finally:
        _DIALOG_ACTIVE.discard(vac_id)


async def apply_single(ctx: AppContext, vac_id: str, dry_run: bool = False) -> None:
    """Отклик на одну вакансию по кнопке из фонового скрининга: открыть, написать
    сопроводительное, показать на подтверждение, отправить. Сериализовано через лок."""
    if not dry_run and profile_is_empty(ctx.app.profile):
        await ctx.notifier.send(PROFILE_REQUIRED_TEXT)
        return
    if not dry_run and block.markup_paused(ctx):
        await _defer_markup_draft(ctx, vac_id)
        return
    if paused(ctx):
        return
    nf = ctx.notifier
    row = ctx.db.hh_get(vac_id)
    if vac_id in _DIALOG_ACTIVE:
        await nf.send('По этой вакансии уже открыт диалог отклика — заверши его.')
        return
    if not row:
        await nf.send("Вакансия не найдена в базе.")
        return
    if row["status"] in {"sent", "skipped", "declined", "needs_manual", "submitting"}:
        await nf.send("Этот отклик уже обработан или требует ручной проверки; повторно не отправляю.")
        return
    if ctx.textgen is None:
        await nf.send("HH: LLM недоступна — сопроводительное не написать.")
        return
    try:
        url = _vacancy_url(ctx.app.cfg.hh.base_url, vac_id)
    except ValueError:
        ctx.log.warning("[part_hh] отклик остановлен: некорректный ID/адрес HH")
        await nf.send("Некорректный адрес вакансии HH; отклик остановлен.")
        return
    title = row["title"]
    try:
        # лок + браузер — оба освобождаются на выходе
        async with _guarded_page(ctx) as page:
            await ensure_resume_ids(ctx, page)
            current = ctx.db.hh_get(vac_id)
            if not current or current["status"] in {
                    "sent", "skipped", "declined", "needs_manual", "submitting"}:
                await nf.send("Этот отклик уже обработан или требует ручной проверки; повторно не отправляю.")
                return
            text = await parser.fetch_vacancy_text(page, url)
        try:
            scores = json.loads(current['match_scores'] or '{}')
        except (ValueError, TypeError, KeyError, IndexError):
            scores = {}
        best_key = best_key_from_scores(scores)
        entry = scores.get(best_key) if best_key is not None else None
        score_val = entry.get('score') if isinstance(entry, dict) else None
        outcome = await _dialog_guarded(
            ctx, vac_id=vac_id, url=url, title=title, decide_card=None,
            triage_card=None, salary='', score=score_val, canonical_key=None,
            include_decide=False, text=text)
        if outcome.action in ('handled', 'stopped', 'style'):
            return
        res = await _submit_locked(ctx, vac_id, url, outcome.cover_text, outcome.chosen_key, dry_run=dry_run)
        if res is not None and res is not _SUBMIT_PAUSED:
            await _handle_apply_result(ctx, vac_id, title, url, res, outcome.cover_text)
    except HHPaused:
        return
    except parser.HHCheckUnknown:
        ctx.log.warning('[part_hh] HH block state unknown; skip this run')
    except parser.HHLoggedOut:
        await report_relogin(ctx)
    except parser.HHBlocked:
        await report_block(ctx)
    except Exception as e:
        ctx.log.exception("[part_hh] apply_single")
        await nf.send(f"HH: ошибка отклика — {e}")


async def _handle_apply_result(ctx, vac_id, title, url, res, cover_text):
    nf = ctx.notifier
    st = res["status"]
    ctx.log.info("[part_hh] отклик vacancy=%s status=%s detail=%s",
                 vac_id, st, res.get("detail", ""))
    if st == "sent":
        ctx.db.update_hh(vac_id, status="sent", sent_at=utcnow_iso(),
                         applied_by="bot", skip_reason=None, cover_letter=cover_text,
                         **({'letter_variant': 'undelivered'} if res.get('letter_attached') is False
                            and not res.get('letter_delivery_uncertain') else {}))
        row = ctx.db.hh_get(vac_id)
        # лениво: циклический импорт при старте main.py
        from part_onboard import voice_learning_flow
        voice_learning_flow.schedule(ctx, (row["letter_profile"] if row and "letter_profile" in row.keys() else None) or "")
        from part_onboard import phrase_offer_flow
        phrase_offer_flow.schedule(ctx, row['bot_draft'] if row and 'bot_draft' in row.keys() else None, cover_text, (row['letter_profile'] if row and 'letter_profile' in row.keys() else None) or None)
        if res.get("letter_delivery_uncertain"):
            await nf.send(f"✅ Отклик отправлен: {title}, результат отправки "
                          f"сопроводительного не подтверждён. Сначала проверь чат "
                          f"с работодателем, не отправляй письмо повторно, если оно "
                          f"уже появилось:\n{url}")
        elif res.get("letter_attached") is False:
            await nf.send(f"✅ Отклик отправлен: {title}, но HH не подтвердил "
                          f"добавление сопроводительного. Открой чат и добавь "
                          f"письмо вручную:\n{url}")
        else:
            await nf.send(_success_notice(title, url))
    elif st == "cancelled":
        await nf.send(f"⏭ Отклик на «{title}» отменён: статус уже изменился.")
    elif st == "dry_run":
        await nf.send(f"🧪 DRY-RUN «{title}»: {res['detail']}")
    elif st == "already":
        ctx.db.update_hh(vac_id, status="skipped", skip_reason="уже откликались")
        await nf.send(f"Уже откликались: {title}")
    elif st == "relogin":
        await report_relogin(ctx)
    elif st == "blocked":
        if res.get('sent_possible'):
            ctx.db.update_hh(vac_id, status='needs_manual',
                             skip_reason='капча во время отклика — проверь «Мои отклики»')
        else:
            row = ctx.db.hh_get(vac_id)
            if row and row['status'] == 'submitting':
                ctx.db.hh_set_apply_status(vac_id, 'drafted')
            if ctx.db.hh_update_pre_send(vac_id, status='deferred', skip_reason='капча HH'):
                ctx.db.log('hh', 'auto_deferred', target=vac_id, result='event', detail='captcha')
        try:
            await report_block(ctx)
        except Exception:
            ctx.log.warning('HH block reporting failed', exc_info=True)
        if res.get('sent_possible'):
            await nf.send(f'⚠️ HH: капча во время отклика на «{title}» — отклик мог уйти. '
                          f'Проверь «Мои отклики» на HH перед повтором:\n{url}')
        else:
            await nf.send(f'🧩 HH: капча во время отклика на «{title}» — отклик НЕ ушёл. '
                          f'Вакансия отложена — найдёшь в /deferred.\n{url}')
    elif st == "check_unknown":
        await nf.send(f"⚠️ Не удалось проверить блокировку HH — отклик на «{title}» пропущен, повтори позже:\n{url}")
    elif st == "questionnaire":
        ctx.db.update_hh(vac_id, status="needs_manual",
                         skip_reason=MANUAL_REASON_QUESTIONNAIRE)
        await nf.send(f"📋 У «{title}» анкета работодателя — авто-отклик не шлю, "
                      f"ответь вручную:\n{url}", reply_markup=manual_needed_keyboard(vac_id))
    elif st == "foreign_declined":
        ctx.db.update_hh(vac_id, status="needs_manual",
                         skip_reason=MANUAL_REASON_FOREIGN)
        await nf.send(f"🌍 Отклик на «{title}» не отправлен: вакансия в другой стране, "
                      f"подтверждения нет. Если хочешь откликнуться — сделай это вручную "
                      f"на сайте:\n{url}", reply_markup=manual_needed_keyboard(vac_id))
    elif st == "unknown":
        detail = res.get("detail", "HH не подтвердил результат отправки")
        ctx.db.update_hh(vac_id, status="needs_manual", skip_reason=detail)
        await nf.send(f"⚠️ Проверь отклик вручную: {title} — {detail}\n{url}",
                      reply_markup=manual_needed_keyboard(vac_id))
    else:
        ctx.db.update_hh(vac_id, status="failed", skip_reason=res.get("detail", ""))
        await nf.send(f"⚠️ Не вышло: {title} — {res.get('detail','')}")
    if res.get('markup_missing'):
        await block.report_markup_broken(ctx, source='modal', text=canary.format_modal_alert(url, res.get('screenshot', '')))


def _manual_apply_profiles(ctx, hh_text, title, tg_text) -> dict:
    """Prefer profiles matching HH text, then profiles matching the TG post."""
    profiles = ctx_profiles(ctx) or {'default': ctx.app.profile}
    negation = ctx.app.cfg.tg_monitor.filter.negation   # #158: same rules as the HH cycle
    hh_profiles = gate_eligible_profiles(f"{title}\n{hh_text}", profiles, (), llm_without_keywords=False,
                                         negation=negation)
    if hh_profiles:
        return hh_profiles
    tg_profiles = gate_eligible_profiles(tg_text, profiles, (), llm_without_keywords=False, negation=negation)
    if tg_profiles:
        return tg_profiles
    # Profiles may have changed since the TG card was sent; allow all as a last resort.
    return profiles

async def apply_from_tg(ctx, tg_vac_id: int, hh_id: str) -> None:
    if profile_is_empty(ctx.app.profile):
        await ctx.notifier.send(PROFILE_REQUIRED_TEXT)
        return
    if block.markup_paused(ctx):
        await ctx.notifier.send(block.MARKUP_PAUSE_NOTICE)
        return
    if paused(ctx):
        return
    if not getattr(ctx, 'hh_running', False) and not getattr(ctx, 'hh_deferred_active', False):
        ctx.hh_stop_requested = False
    nf = ctx.notifier
    if hh_id in _DIALOG_ACTIVE:
        await nf.send('По этой вакансии уже открыт диалог отклика — заверши его.')
        return
    try:
        url = _vacancy_url(ctx.app.cfg.hh.base_url, hh_id)
    except ValueError:
        ctx.log.warning('[part_hh] некорректный ID/адрес HH')
        await nf.send('Некорректный адрес вакансии HH; отклик остановлен.')
        return
    if ctx.textgen is None:
        await nf.send('HH: LLM недоступна — сопроводительное не написать.')
        return
    tg = ctx.db.get_tg_vacancy(tg_vac_id)
    if not tg:
        await nf.send('Вакансия не найдена в базе.')
        return
    reason = tg_hh_block_reason(ctx.db.hh_get(hh_id))
    if reason:
        await nf.send(f'{reason}\n{url}')
        return
    await nf.send('🟦 Открываю вакансию на HH…')
    claimed = submit_started = False
    try:
        async with _guarded_page(ctx) as page:
            await ensure_resume_ids(ctx, page)
            text = await parser.fetch_vacancy_text(page, url)
            if not text:
                await nf.send(f'Не удалось прочитать вакансию HH — открой вручную:\n{url}')
                return
            title, company = await parser.read_vacancy_header(page)
            title = title or f'HH {hh_id}'
            current = ctx.db.hh_get(hh_id)
            reason = tg_hh_block_reason(current)
            if reason:
                await nf.send(f'{reason}\n{url}')
                return
            ctx.db.add_hh(hh_id, title, company, url, status='found')
            if not ctx.db.hh_reopen_for_manual_apply(hh_id, ctx.run_id):
                current = ctx.db.hh_get(hh_id)
                if current and current['status'] == 'drafted':
                    await nf.send(f'По этой вакансии HH уже идёт отклик (карточка HH или прерванный диалог) — заверши его или запусти /hh.\n{url}')
                else:
                    await nf.send('Статус вакансии уже изменился; отклик не запускаю.')
                return
            claimed = True
            current = ctx.db.hh_get(hh_id)
            updates = {}
            if not current['title']:
                updates['title'] = title
            if not current['company'] and company:
                updates['company'] = company
            if updates:
                ctx.db.update_hh(hh_id, **updates)
        info, score, scores = {}, None, None
        try:
            profiles = _manual_apply_profiles(ctx, text, title, tg['text'])
            result, info = await _analyze_profiles(ctx, text, profiles)
            scores = result.scores
            score = result.best_score
            if not ctx.db.hh_update_pre_send(
                hh_id, match_scores=json.dumps(result.scores, ensure_ascii=False),
                match_score=score, match_reason=result.best_reason,
                recommendation_data=json.dumps(info, ensure_ascii=False),
            ):
                await nf.send('Статус вакансии уже изменился; отклик не запускаю.')
                return
        except HHOfficeCut:
            ctx.db.hh_update_pre_send(hh_id, status='skipped', skip_reason=OFFICE_CUT_REASON)
            await nf.send('Отклик не запускаю: формат вакансии — офис/гибрид, ни один профиль его не принимает.')
            return
        except HHGeoLocked as exc:
            ctx.db.hh_update_pre_send(
                hh_id, status='skipped',
                skip_reason=f"удалёнка только {', '.join(sorted(exc.countries))}",
            )
            return
        except Exception as exc:
            ctx.log.warning('[part_hh] scoring failed: %s', type(exc).__name__)
            if isinstance(exc, HHAnalysisUnparsed):
                try:
                    ctx.db.log('hh', 'analysis_unparsed', target=hh_id, result='event',
                               detail=type(exc).__name__)
                except Exception:
                    ctx.log.warning('HH analysis event logging failed', exc_info=True)
            info, score, scores = {'agency_flag': agency_verdict(text) == AGENCY}, None, None
            if not ctx.db.hh_update_pre_send(
                hh_id, match_scores=None, match_score=None, match_reason=None,
                recommendation_data=None,
            ):
                await nf.send('Статус вакансии уже изменился; отклик не запускаю.')
                return
        if scores is not None:
            # Скоринг v2 в тени (вне try v1: сбой v2 не должен выглядеть как сбой оценки v1).
            # Карточка этой вакансии показывается всегда — порога здесь нет.
            required = info.get('_required_languages')
            scores = await _shadow_v2(
                ctx, hh_id, text, scores, best_key_from_scores(scores),
                required=set(required) if required is not None else None,
            )
        warning = await _link_check(ctx, tg['text'], title, text)
        card = f'🟦 {title}\n{company}'
        for line in match_lines(scores, ctx_profiles(ctx), score, show_v2=True):
            card += f'\n{line}'
        if info.get('relocation_flag'):
            card += f'\n{RELOCATION_BADGE}'
        if info.get('agency_flag'):
            card += f'\n{AGENCY_BADGE}'
        if warning:
            card += f'\n{warning}'
        v2_row = v2_button_row('hh', hh_id, scores)
        if v2_row:
            from aiogram.types import InlineKeyboardMarkup
            await nf.send(card, reply_markup=InlineKeyboardMarkup(inline_keyboard=[v2_row]))
        else:
            await nf.send(card)
        outcome = await _dialog_guarded(
            ctx, vac_id=hh_id, url=url, title=title, decide_card=None,
            triage_card=None, salary=info.get('salary', ''), score=score,
            canonical_key=None, include_decide=False, text=text, warning=warning)
        if outcome.action == 'style':
            # правило 4б: владелец не стал откликаться без стиля — вернуть вакансию в обычный статус
            if claimed and not ctx.db.hh_update_pre_send(hh_id, status='matched'):
                ctx.log.warning('[part_hh] could not release HH claim for %s', hh_id)
            return
        if outcome.action in ('handled', 'stopped'):
            return
        if block.markup_paused(ctx):
            if claimed and not ctx.db.hh_update_pre_send(hh_id, status='matched'):
                ctx.log.warning('[part_hh] could not release HH claim for %s', hh_id)
            await nf.send(block.MARKUP_PAUSE_NOTICE)
            return
        submit_started = True
        res = await _submit_locked(ctx, hh_id, url, outcome.cover_text, outcome.chosen_key,
                                   dry_run=False, release_claim=True)
        if res is None or res is _SUBMIT_PAUSED:
            return
        if res['status'] == 'check_unknown':
            if not ctx.db.hh_update_pre_send(hh_id, status='matched'):
                ctx.log.warning('[part_hh] could not release HH claim for %s', hh_id)
        await _handle_apply_result(ctx, hh_id, title, url, res, outcome.cover_text)
    except HHPaused:
        if claimed and not submit_started:
            ctx.db.hh_update_pre_send(hh_id, status='matched')
        return
    except Exception as exc:
        if claimed:
            try:
                row = ctx.db.hh_get(hh_id) if submit_started else None
                should_release = (not submit_started or isinstance(exc, parser.HHCheckUnknown)
                                  or (row and row['status'] == 'drafted'))
                if should_release and not ctx.db.hh_update_pre_send(hh_id, status='matched'):
                    ctx.log.warning('[part_hh] could not release HH claim for %s', hh_id)
            except Exception:
                ctx.log.warning('[part_hh] could not release HH claim for %s', hh_id, exc_info=True)
        if isinstance(exc, parser.HHCheckUnknown):
            ctx.log.warning('[part_hh] HH block state unknown; skip this run')
        elif isinstance(exc, parser.HHLoggedOut):
            await report_relogin(ctx)
        elif isinstance(exc, parser.HHBlocked):
            await report_block(ctx)
        else:
            ctx.log.exception('[part_hh] apply_from_tg')
            await nf.send(f'HH: ошибка отклика — {exc}')
