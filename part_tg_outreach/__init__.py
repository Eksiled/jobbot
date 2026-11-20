"""Manual, owner-confirmed Telegram outreach."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

from aiogram import F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from telethon.tl.types import User

from core import letter_cv, style_gate
from core.agency import AGENCY, AGENCY_BADGE, agency_verdict
from core.autopilot import (
    Check,
    autopilot_checks,
    effective_mode,
    first_failure,
    in_quiet_hours,
    owner_decision,
    shadow_ready,
    shadow_stats,
    shadow_threshold_table,
)
from core.catalog import low_info_post
from core.code_phrase import confirm_lines, phrase_keys, safe_phrases
from core.config import TgResolveCfg, profile_is_empty
from core.cv_store import cv_path_allowed
from core.db import utcnow_iso
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.hh_delivery import extract_hh_ids, hh_already_applied
from core.letter_flags import detect_flags, display_warnings, flag_lines
from core.letter_guard import from_profile
from core.letter_lang import is_russian
from core.notify import CHOOSE_CANCEL
from core.onboard_gate import PROFILE_REQUIRED_TEXT
from core.relocation import (
    RELOC_ABROAD,
    RELOCATION_BADGE,
    relocation_verdict,
)
from core.remote_geo import relocation_ready_codes
from core.resolve_gate import (
    SRC_OUTREACH,
    ResolveDeferred,
    is_permanent_resolve_error,
    resolve_entity,
)
from core.scoring import (
    LOW_INFO_BADGE,
    _scores_of,
    best_key_from_scores,
    ctx_profiles,
    effective_cv_path,
    match_lines,
    profile_choices_for_vacancy,
    profile_for_vacancy,
)
from core.scoring_v2 import missing_scoring_fields, profile_country
from core.text_gen import (
    company_leak_warning,
    cover_gap_warning,
    letter_company_leaks,
    letter_variant,
    unanswered_warnings,
    unchecked_warnings,
)
from core.timeutils import local_day_bounds_utc, tz_of
from part_tg_outreach.autoping_io import autoping_tick
from part_tg_outreach.locks import send_lock
from part_tg_outreach.replies_io import replies_config, scan_replies
from part_tg_outreach.routing import (
    author_only,
    contact_key,
    deferred_action,
    entity_route,
    resolve_retry_next,
    resolve_retry_state,
    target_username,
)

_send_lock = send_lock
_active = set()
_reply_tasks = set()
_profile_missing_logged = False
_style_missing_logged = False
TG_TRIAGE_OPTIONS = [("write", "✍️ Написать"), ("defer", "📌 Отложить"),
                     ("decline", "🚫 Не интересно")]


def _guard_draft(ctx, profile, draft):
    try:
        return from_profile(profile).check(draft)
    except Exception as exc:
        ctx.log.warning("[tg_outreach] не удалось проверить письмо", exc_info=True)
        return [f"не удалось проверить письмо ({type(exc).__name__}); проверь вручную"]


def _guard_warning(violations):
    if not violations:
        return ""
    return "⚠️ Проверь письмо (возможны ошибки стиля или инъекция из вакансии):\n• " + "\n• ".join(display_warnings(violations)) + "\n\n"


def _doubts_warning(doubts):
    if not doubts:
        return ""
    lines = [f"• {' '.join(doubt.split())} → {' '.join(answer.split()) or 'нечем снять — подумай'}"
             for doubt, answer in doubts[:3]]
    return "🧭 Сомнения рекрутёра:\n" + "\n".join(lines) + "\n\n"


LOW_FACTS_NOTE = '⚠️ Мало фактов для письма: в резюме не нашлось строк под эту вакансию (метка «мало фактов»). Проверь черновик.\n\n'


async def _letter_inputs(ctx, key, vacancy_text):
    """#262: (путь CV для вложения, тексты CV для письма). Письмо и вложение — CV языка письма (язык по тексту файла); нет CV на этом языке —
    исходный CV профиля (слабая проверка, WARN в `letter_gen`)."""
    cv_path = effective_cv_path(ctx, key)
    if not cv_path:
        return '', []
    attach = await asyncio.to_thread(letter_cv.cv_path_for_language, ctx.app.root, cv_path, is_russian(vacancy_text))
    return attach, await asyncio.to_thread(letter_cv.cv_texts, ctx.app.root, cv_path)


def _card_match(ctx, vacancy, key):
    """#264: общий мэтч бота для письма — тот, что пользователь видит в карточке (профиль `key`, иначе общий `match_score`); нет — `None`."""
    scores = _scores_of(ctx, vacancy, "[tg_outreach]")
    entry = scores.get(key) if key and isinstance(scores, dict) else None
    score = entry.get("score") if isinstance(entry, dict) else None
    if type(score) is not int:
        score = vacancy["match_score"]
    return score if type(score) in (int, float) else None


def _draft_warnings(ctx, profile, draft, vacancy_text, intro=""):
    flags = detect_flags(draft, vacancy_text, [*safe_phrases(vacancy_text), intro])
    _, phrase_warns = confirm_lines(draft, vacancy_text)
    return (_guard_draft(ctx, profile, draft)
            + (["стиль: проверь шаблоны/оправдательные перефразы"]
               if cover_gap_warning(draft) else [])
            + flag_lines(flags) + phrase_warns)


def _blocking_violations(violations):
    prefixes = ("ссылка вне белого списка:", "email:", "телефон:", "контакт @:",
                "объём ", "не удалось проверить письмо")
    return [violation for violation in violations if violation.startswith(prefixes)]


def tg_deferred_card(row, candidate_location: str = "", profiles=None, *, profile=None, cfg=None):
    keys = row.keys()
    parts = [f"#{str(row['id'])[:500]}" if 'id' in keys else "Вакансия"]
    scores = None
    if 'match_scores' in keys and row['match_scores']:
        try:
            scores = json.loads(row['match_scores'])
        except (ValueError, TypeError, KeyError, IndexError):
            pass
    score = row['match_score'] if 'match_score' in keys else None
    parts.extend(match_lines(scores, profiles, score, show_v2=True))
    if relocation_verdict(row['text'] if 'text' in keys and row['text'] else '', candidate_location,
                          relocation_ready_codes(profile, cfg) if profile is not None else ()) == RELOC_ABROAD:
        parts.append(RELOCATION_BADGE)
    if agency_verdict(row['text'] if 'text' in keys and row['text'] else '') == AGENCY:
        parts.append(AGENCY_BADGE)
    apply_text = '\n'.join(filter(None, (row[key] if key in keys else None
                                         for key in ('text', 'apply_url'))))
    if low_info_post(apply_text):
        parts.append(LOW_INFO_BADGE)
    text_index = len(parts) + int('source_channel' in keys and bool(row['source_channel']))
    for key in ('source_channel', 'apply_url'):
        if key in keys and row[key]:
            value = str(row[key])
            parts.append(value[:500] + ('…' if len(value) > 500 else ''))
    if 'text' in keys and row['text']:
        value = str(row['text'])
        budget = 3800 - len('\n'.join(parts)) - 1
        text = value if len(value) <= budget else value[:budget - 1] + '…'
        parts.insert(text_index, text)
    return "\n".join(parts)


def _tg_deferred_action(row):
    keys = row.keys()
    return deferred_action(*(row[key] if key in keys else None
                             for key in ('apply_method', 'apply_url', 'origin_kind')))


def tg_hh_already_applied(ctx, row):
    ids = extract_hh_ids((row['text'] or '') + '\n' + (row['apply_url'] or ''))
    return hh_already_applied(ctx.db.hh_get(ident) for ident in ids)


def tg_deferred_options(row):
    action, details = _tg_deferred_action(row)
    if action == 'show':
        return TG_TRIAGE_OPTIONS[1:]
    label = details[0] if action == 'open' else (
        '✉️ Черновик письма' if action == 'mail' else TG_TRIAGE_OPTIONS[0][1])
    manual = [('manual', '✅ Откликнулся вручную')] if action == 'open' else []
    return [(action, label), *manual, *TG_TRIAGE_OPTIONS[1:]]


async def tg_deferred_open(ctx, row):
    action, details = _tg_deferred_action(row)
    if action != 'open':
        try:
            await ctx.notifier.send('Ссылка для отклика недоступна.')
        except Exception:
            ctx.log.warning('[tg_outreach] не удалось отправить уведомление', exc_info=True)
        return
    label, url = details
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, url=url)]])
    try:
        await ctx.notifier.send('Откройте ссылку для отклика:', reply_markup=markup)
    except Exception:
        ctx.log.warning('[tg_outreach] не удалось отправить кнопку ссылки', exc_info=True)
        try:
            await ctx.notifier.send(f'Ссылка для отклика: {url}')
        except Exception:
            ctx.log.warning('[tg_outreach] не удалось отправить ссылку', exc_info=True)


def _day_key(ctx):
    return "tg_outreach_sent:" + local_day_bounds_utc(ctx.app.cfg)[2]


def _count(ctx, key):
    return int(ctx.db.get_meta(key) or 0)


def _limited(ctx, key):
    return _count(ctx, key) >= ctx.app.cfg.tg_outreach.daily_limit


async def _available(ctx, *, skip_limit=False):
    if ((skip_limit and not ctx.db.get_meta("tg_outreach_disabled") and not in_flood_backoff(ctx))
            or (not skip_limit and _can_send(ctx))):
        return True
    if ctx.db.get_meta("tg_outreach_disabled"):
        await ctx.notifier.send("Аутрич отключён после спам-флага. Разберись с аккаунтом и включи: /outreach_on")
        return False
    if in_flood_backoff(ctx):
        await ctx.notifier.send("Telegram-бэкофф активен, попробуйте позже.")
        return False
    if not skip_limit and _limited(ctx, _day_key(ctx)):
        await ctx.notifier.send("Дневной лимит аутрича исчерпан.")
        return False
    return True


def _can_send(ctx):
    return (not ctx.db.get_meta("tg_outreach_disabled") and not in_flood_backoff(ctx)
            and not _limited(ctx, _day_key(ctx)))


def _manual_link(vacancy):
    return "\n" + vacancy["apply_url"] if vacancy["apply_url"] else ""


async def _resolve(ctx, username):
    """Резолв получателя — только через общий гейт (замок, пауза, общий суточный бюджет, FloodWait; #7)."""
    return await resolve_entity(ctx, ctx.tg_client, username, SRC_OUTREACH)


def _resolve_retry_key(vac_id):
    return f"tg_outreach_resolve_retry:{vac_id}"


def _resolve_retry_wait(ctx, vac_id):
    """Автопилот: вакансия в паузе после транзиентных сбоев резолва — пропускаем, не жжём бюджет каждый тик."""
    _, until = resolve_retry_state(ctx.db.get_meta(_resolve_retry_key(vac_id)))
    return until > datetime.now(UTC).timestamp()


def _clear_resolve_retry(ctx, vac_id):
    if ctx.db.get_meta(_resolve_retry_key(vac_id)):
        ctx.db.set_meta(_resolve_retry_key(vac_id), "")


async def _autopilot_resolve_failed(ctx, vacancy, username):
    """Транзиентный сбой резолва в автопилоте: растущая пауза; по исчерпании попыток — needs_manual С ЯВНОЙ причиной
    (это не вердикт «юзернейма нет»: Telegram не ответил)."""
    cfg = getattr(ctx.app.cfg, "tg_resolve", None) or TgResolveCfg()
    key = _resolve_retry_key(vacancy["id"])
    fails = resolve_retry_state(ctx.db.get_meta(key))[0] + 1
    exhausted, raw = resolve_retry_next(fails, datetime.now(UTC).timestamp(), cfg.vacancy_retry_base_minutes,
                                        cfg.vacancy_retry_limit)
    if not exhausted:
        ctx.db.set_meta(key, raw)
        ctx.log.info("[tg_outreach] автопилот: временный сбой резолва %s (%d/%d), повтор позже",
                     username, fails, cfg.vacancy_retry_limit)
        return
    ctx.db.set_meta(key, "")
    current = ctx.db.get_tg_vacancy(vacancy["id"])
    if current is not None and current["outreach_status"] in (None, "pending"):
        ctx.db.update_tg_vacancy(vacancy["id"], outreach_status="needs_manual")
        await ctx.notifier.send(
            f"Автопилот не смог проверить {username} (вакансия #{vacancy['id']}) за {cfg.vacancy_retry_limit} попыток из-за "
            "временных сбоев Telegram — это не значит, что юзернейма нет. Проверь вручную." + _manual_link(vacancy))


async def _prepare(ctx, vacancy, *, silent=False):
    async def notice(message):
        if not silent:
            await ctx.notifier.send(message)

    def mark_needs_manual_if_pending():
        current = ctx.db.get_tg_vacancy(vacancy["id"])
        if current is not None and current["outreach_status"] in (None, "pending"):
            ctx.db.update_tg_vacancy(vacancy["id"], outreach_status="needs_manual")
        else:
            ctx.log.info("[tg_outreach] статус вакансии %s изменился; needs_manual не записан", vacancy["id"])

    if vacancy is None or vacancy["apply_method"] != "telegram" or vacancy["origin_kind"] == "forward":
        await notice("Вакансия недоступна для TG-аутрича.")
        return
    if vacancy["outreach_status"] in ("sent", "needs_manual", "declined"):
        await notice("Вакансия уже обработана; проверьте её вручную.")
        return
    username = target_username(vacancy["recruiter_contact"], vacancy["sender_username"], allow_author=not silent)
    if not username and silent and author_only(vacancy["recruiter_contact"], vacancy["sender_username"]):
        ctx.log.info("[tg_outreach] вакансия %s: контакт не опубликован, автору поста автопилот не пишет", vacancy["id"])
        return
    if not username:
        ctx.db.update_tg_vacancy(vacancy["id"], outreach_status="no_contact")
        await notice("Юзернейма нет — откройте вакансию вручную." + _manual_link(vacancy))
        return
    if not (_can_send(ctx) if silent else await _available(ctx)):
        return
    try:
        ent = await _resolve(ctx, username)
    except ResolveDeferred as exc:
        # Гейт отказал до сети (общий бэкофф / суточный бюджет резолвов): не вердикт, статус не трогаем.
        ctx.log.info("[tg_outreach] резолв %s отложен гейтом (%s)", username, exc.reason)
        await notice("Лимит резолвов Telegram на сегодня исчерпан, попробуйте позже." if exc.reason == "budget"
                     else "Telegram-бэкофф активен, попробуйте позже.")
        return
    except Exception as exc:
        secs = flood_seconds(exc)
        ctx.log.warning("[tg_outreach] ошибка резолва %s", username, exc_info=True)
        if secs is not None:
            set_flood_backoff(ctx, secs)
            await notice("Telegram FloodWait, аутрич на паузе.")
        elif is_permanent_resolve_error(exc, username):
            if silent:
                mark_needs_manual_if_pending()
            await notice(f"Не удалось найти {username}, откройте вручную." + _manual_link(vacancy))
        else:
            # Сбой ≠ вердикт (класс B): сеть/«Request was unsuccessful»/таймаут — не «юзернейма нет»; статус не трогаем.
            await notice(f"Не удалось проверить {username} (временный сбой Telegram), попробуйте позже."
                         + _manual_link(vacancy))
            if silent:
                await _autopilot_resolve_failed(ctx, vacancy, username)
        return
    _clear_resolve_retry(ctx, vacancy["id"])
    if entity_route(isinstance(ent, User), bool(getattr(ent, "bot", False)),
                    bool(getattr(ent, "megagroup", False) or getattr(ent, "broadcast", False))) != "send":
        if silent:
            mark_needs_manual_if_pending()
        await notice(f"Это бот, канал или группа; откройте вручную: https://t.me/{username[1:]}")
        return
    return ent, username


async def outreach_task(ctx, vac_id):
    if profile_is_empty(ctx.app.profile):
        await ctx.notifier.send(PROFILE_REQUIRED_TEXT)
        return
    vacancy = ctx.db.get_tg_vacancy(vac_id)
    if vacancy is None:
        await ctx.notifier.send('Вакансия не найдена.')
        return
    # нужно local/smoke (вне git), не удалять
    is_test = vacancy is not None and bool(dict(vacancy).get('is_test', 0))
    if is_test and (vacancy['apply_method'] != 'telegram' or vacancy['origin_kind'] == 'forward'
                    or vacancy['outreach_status'] in ('sent', 'needs_manual', 'declined')):
        await ctx.notifier.send('Вакансия недоступна для TG-аутрича.')
        return
    prepared = ('me', 'Saved Messages') if is_test else await _prepare(ctx, vacancy)
    if not prepared:
        return
    ent, username = prepared
    contact_meta_key = "tg_outreach_contacted:" + contact_key(username)
    prev = None if is_test else ctx.db.get_meta(contact_meta_key)
    header = ("🧪 Смоук: письмо уйдёт в Избранное (Saved Messages), НЕ рекрутёру"
              if is_test else f"Аутрич рекрутёру {username}")
    if not is_test and author_only(vacancy["recruiter_contact"], vacancy["sender_username"]):
        header += "\nℹ️ Контакт в вакансии не опубликован — пишем автору поста."
    if prev is not None:
        header = f"⚠️ Контакту {username} уже писали (вакансия #{prev}). {header}"
    options, default_key = profile_choices_for_vacancy(ctx, vacancy, "[tg_outreach]")
    while True:
        chosen = await ctx.notifier.choose(header="Каким профилем пишем?", options=options,
                                           default_key=default_key, allow_cancel=True, allow_back=False)
        if chosen != CHOOSE_CANCEL:
            profile = ctx.app.profile_for(chosen)
            if style_gate.style_missing(ctx) and await style_gate.ask(ctx) != style_gate.GO:
                return
            variant = letter_variant(style_gate.voice_of(ctx))
            cv_path, cv_texts = await _letter_inputs(ctx, chosen, vacancy["text"])
            result = await asyncio.to_thread(ctx.textgen.outreach_draft, vacancy["text"], profile,
                                             with_signature=False, has_cv=bool(cv_path), cfg=ctx.app.cfg, cv_texts=cv_texts,
                                             match_score=_card_match(ctx, vacancy, chosen))
            draft = result.text
            draft_header = ((LOW_FACTS_NOTE if result.low_facts else "") + company_leak_warning(result.company_leak)
                            + _guard_warning(_draft_warnings(ctx, profile, draft, vacancy["text"], result.intro) + unanswered_warnings(result.unanswered) + unchecked_warnings(result.unchecked))
                            + phrase_keys(draft, vacancy["text"]) + _doubts_warning(result.doubts) + header)
            decision = await ctx.notifier.confirm(draft, header=draft_header, allow_back=True)
            if decision.action == "back":
                continue
            if decision.action == "send" and decision.text.strip():
                await _deliver(ctx, vac_id, ent, username, decision.text,
                               expected_status=vacancy['outreach_status'], cv_path=cv_path,
                               bot_draft=draft, letter_variant=variant, letter_profile=chosen)
                return
            if decision.action != "skip":
                await ctx.notifier.send("Пустой или неподтверждённый черновик не отправлен.")
                return
        choice = await ctx.notifier.triage(tg_deferred_card(vacancy, profile_country(profile_for_vacancy(ctx, vacancy)), ctx_profiles(ctx), profile=profile_for_vacancy(ctx, vacancy), cfg=ctx.app.cfg), TG_TRIAGE_OPTIONS,
                                          header="Аутрич отменён — что делаем с вакансией?")
        if choice == "write":
            continue
        async with _send_lock:
            current = ctx.db.get_tg_vacancy(vac_id)
            if current is None or current["outreach_status"] != vacancy["outreach_status"]:
                choice = "changed"
            elif choice == "defer":
                ctx.db.update_tg_vacancy(vac_id, outreach_status="deferred")
            elif choice == "decline":
                ctx.db.update_tg_vacancy(vac_id, outreach_status="declined")
        if choice == "changed":
            await ctx.notifier.send("Статус вакансии уже изменился.")
        elif choice == "defer":
            await ctx.notifier.send("📌 Оставил в отложенных.")
        elif choice == "decline":
            await ctx.notifier.send("🚫 Убрал.")
        return


def _tg_len(s: str) -> int:
    return len(s.encode('utf-16-le')) // 2


def _autopilot_mode(ctx):
    return effective_mode(ctx.app.cfg.general.autopilot, bool(ctx.db.get_meta('tg_autopilot_stopped')))


def _auto_day_key(ctx):
    return 'tg_outreach_auto_sent:' + local_day_bounds_utc(ctx.app.cfg)[2]


async def _deliver(ctx, vac_id, ent, username, text, *, letter_variant, auto=False, expected_status=None, cv_path="", bot_draft=None, letter_profile=None):
    if profile_is_empty(ctx.app.profile):
        await ctx.notifier.send(PROFILE_REQUIRED_TEXT)
        return
    contact_meta_key = "tg_outreach_contacted:" + contact_key(username)
    async with _send_lock:
        current = ctx.db.get_tg_vacancy(vac_id)
        # нужно local/smoke (вне git), не удалять
        is_test = current is not None and bool(dict(current).get('is_test', 0))
        if is_test and (ent != 'me' or auto):
            ctx.log.error('[tg_outreach] refused unsafe test vacancy target')
            await ctx.notifier.send('🧪 Отправка тестовой вакансии остановлена: неверный адресат.')
            return
        if auto and (_autopilot_mode(ctx) != 'on' or
                     in_quiet_hours(datetime.now(tz_of(ctx.app.cfg)).hour,
                                    ctx.app.cfg.tg_outreach.autopilot_quiet_start,
                                    ctx.app.cfg.tg_outreach.autopilot_quiet_end) or
                     _count(ctx, _auto_day_key(ctx)) >= ctx.app.cfg.tg_outreach.autopilot_daily_limit):
            return
        if auto:
            available = _can_send(ctx)
        elif is_test:
            available = await _available(ctx, skip_limit=True)
        else:
            available = await _available(ctx)
        if not available:
            return
        if not auto:
            if current is None or current["outreach_status"] != expected_status:
                await ctx.notifier.send("Вакансия уже обработана; проверьте её вручную.")
                return
        if auto:
            if current is None or current["outreach_status"] not in (None, "pending"):
                return
            if ctx.db.get_meta(contact_meta_key) is not None:
                ctx.db.update_tg_vacancy(vac_id, outreach_status="skipped")
                return
        key = _day_key(ctx)
        try:
            path = cv_path_allowed(ctx.app.root, cv_path) if cv_path else None
        except (OSError, RuntimeError) as exc:
            ctx.log.warning("[tg_outreach] не удалось проверить путь CV", exc_info=True)
            ctx.db.update_tg_vacancy(vac_id, outreach_status="needs_manual")
            await ctx.notifier.send(f"Не удалось проверить путь CV ({type(exc).__name__}) — отправка остановлена.")
            return
        if cv_path and path is None:
            ctx.log.warning("[tg_outreach] cv_path вне data/cv: %s", cv_path)
            ctx.db.update_tg_vacancy(vac_id, outreach_status="needs_manual")
            await ctx.notifier.send(f"cv_path вне data/cv — отправка остановлена: {cv_path}")
            return
        if path is not None and not path.is_file():
            ctx.log.warning("[tg_outreach] CV-файл не найден: %s", path)
            ctx.db.update_tg_vacancy(vac_id, outreach_status="needs_manual")
            await ctx.notifier.send(f"CV-файл не найден: {path} — поправь cv_path")
            return
        ctx.db.update_tg_vacancy(vac_id, outreach_status="sending")
        try:
            if path is None:
                await ctx.tg_client.send_message(ent, text)
            elif _tg_len(text) <= 1024:
                await ctx.tg_client.send_file(ent, path, caption=text)
            else:
                await ctx.tg_client.send_message(ent, text)
        except Exception as exc:
            ctx.log.warning("[tg_outreach] ошибка отправки %s", username, exc_info=True)
            name = type(exc).__name__
            secs = flood_seconds(exc)
            if name == "PeerFloodError":
                ctx.db.set_meta("tg_outreach_disabled", utcnow_iso())
                ctx.db.update_tg_vacancy(vac_id, outreach_status="needs_manual")
                await ctx.notifier.send("Аккаунт под спам-флагом (PeerFlood). Аутрич отключён — "
                                        "разберись с аккаунтом и включи вручную: /outreach_on")
            elif name in ("UserPrivacyRestrictedError", "UserIsBlockedError"):
                ctx.db.update_tg_vacancy(vac_id, outreach_status="needs_manual")
                await ctx.notifier.send(f"ЛС закрыты, откройте вручную: https://t.me/{username[1:]}")
            elif secs is not None:
                set_flood_backoff(ctx, secs)
                status = "deferred" if not auto and expected_status == "deferred" else "pending"
                ctx.db.update_tg_vacancy(vac_id, outreach_status=status)
                await ctx.notifier.send("Telegram FloodWait, аутрич на паузе.")
            else:
                ctx.db.update_tg_vacancy(vac_id, outreach_status="needs_manual")
                await ctx.notifier.send("Отправка не удалась, проверьте вручную.")
            return
        if auto:
            ctx.db.set_meta(_auto_day_key(ctx), str(_count(ctx, _auto_day_key(ctx)) + 1))
        # Record the sent status before notifying: notification failure must not cause a resend.
        pair = ({"bot_draft": bot_draft, "letter_variant": letter_variant, "letter_profile": letter_profile}
                if bot_draft is not None else {})
        ctx.db.update_tg_vacancy(vac_id, outreach_text=text,
                                 outreach_status="sent", outreach_sent_at=utcnow_iso(), outreach_by="bot", **pair)
        if not is_test:
            ctx.db.set_meta(contact_meta_key, str(vac_id))
            ctx.db.set_meta(key, str(_count(ctx, key) + 1))
        if auto:
            ctx.db.set_meta("tg_outreach_auto_attempts:" + str(vac_id), "0")
        if path is not None and _tg_len(text) > 1024:
            try:
                await ctx.tg_client.send_file(ent, path)
            except Exception:
                ctx.log.warning("[tg_outreach] текст отправлен, CV не доставлен %s", username, exc_info=True)
                await ctx.notifier.send(f"⚠️ Текст ушёл, а CV не отправилось — пришли CV {username} вручную")
    if letter_profile and not is_test:
        # лениво: на уровне модуля — циклический импорт при старте main.py
        from part_onboard import voice_learning_flow
        voice_learning_flow.schedule(ctx, letter_profile)      # #190 Ч3: фоновая проверка правок, не ждёт кнопок
        from part_onboard import phrase_offer_flow
        phrase_offer_flow.schedule(ctx, bot_draft, text, letter_profile)      # #262: правки приветствия/завершения/представления
    await ctx.notifier.send(f"Отправлено {username}.")


_shadow_attempts = {}


def _autopilot_draft_block(ctx, profile, draft, vacancy_text, username=None):
    companies = letter_company_leaks(draft, profile)
    if companies:
        return 'company', companies
    flags = detect_flags(draft, vacancy_text, safe_phrases(vacancy_text))
    if username is not None:
        ctx.log.info("[tg_outreach] нейро-флаги %s: %s", username, flags)
    violations = _guard_draft(ctx, profile, draft)
    numbers = [v for v in violations if v.startswith('число вне профиля:')]
    if numbers and username is not None:
        ctx.log.warning("[tg_outreach] числа вне профиля %s: %s", username, numbers)
    blocking = _blocking_violations(violations)
    _, phrase_warns = confirm_lines(draft, vacancy_text)
    if phrase_warns:
        return 'phrase', phrase_warns
    if blocking:
        return 'blocking', blocking
    return None


def _candidate_batches(query, *args):
    seen = set()
    limit = 20
    while True:
        rows = query(*args, limit=limit)
        for row in rows:
            if row['id'] not in seen:
                seen.add(row['id'])
                yield row
        if len(rows) < limit:
            return
        limit *= 5


async def _shadow_tick(ctx):
    cfg = ctx.app.cfg.tg_outreach
    since = (datetime.now(UTC) - timedelta(days=cfg.shadow_silence_days)).isoformat()
    rows = _candidate_batches(ctx.db.tg_autopilot_shadow_candidates, cfg.shadow_min_match, since)
    warned = set()
    for vacancy in rows:
        scores = _scores_of(ctx, vacancy, "[tg_outreach]")
        best_key = best_key_from_scores(scores)
        if best_key in warned:
            continue
        score = scores.get(best_key, {}).get('score', vacancy['match_score']) if best_key else vacancy['match_score']
        profiles = getattr(ctx.app, 'profiles', None)
        if profiles and (best_key is None or best_key not in profiles):
            _warn_skipped_profile(ctx, warned, best_key, None)
            continue
        profile = ctx.app.profile_for(best_key)
        missing = missing_scoring_fields(profile)
        if missing:
            _warn_skipped_profile(ctx, warned, best_key, 'профиль неполный: ' + ', '.join(missing))
            continue
        text = vacancy['text'] or ''
        username = target_username(vacancy['recruiter_contact'], vacancy['sender_username'], allow_author=False)
        checks = autopilot_checks(text, profile, ctx.app.cfg, profiles=getattr(ctx.app, 'profiles', None) or {'default': profile},
                                  score=score, username=username)
        reason = None
        if not username:
            reason = ('контакт не опубликован (только автор поста)'
                      if author_only(vacancy['recruiter_contact'], vacancy['sender_username'])
                      else 'нет юзернейма рекрутёра')
        elif (contacted := ctx.db.get_meta('tg_outreach_contacted:' + contact_key(username))) is not None and contacted != str(vacancy['id']):
            reason = 'рекрутёру уже писали'
        if reason is None and not first_failure(checks):
            start, end, _ = local_day_bounds_utc(ctx.app.cfg)
            if ctx.db.tg_autopilot_shadow_send_count(start, end) >= cfg.autopilot_daily_limit:
                ctx.log.info('[tg_outreach] shadow daily cap reached; candidate deferred')
                return
        break
    else:
        return
    draft = None
    if reason is None and not first_failure([c for c in checks if c.name != 'match']):
        low_facts = False
        try:
            _cv_path, cv_texts = await _letter_inputs(ctx, best_key, text)
            result = await asyncio.to_thread(ctx.textgen.outreach_draft, text, profile, with_signature=False, has_cv=bool(_cv_path),
                                             doubts=[], cfg=ctx.app.cfg, cv_texts=cv_texts, match_score=score)
            draft, low_facts = result.text, result.low_facts
        except RuntimeError:
            ctx.log.warning('[tg_outreach] shadow draft failed', exc_info=True)
        if not draft or not draft.strip():
            attempts = _shadow_attempts.get(vacancy['id'], 0) + 1
            _shadow_attempts[vacancy['id']] = attempts
            if attempts < 3:
                return
            draft_reason = 'черновик не сгенерировался'
        else:
            block = _autopilot_draft_block(ctx, profile, draft, text, username)
            draft_reason = ('мало фактов для письма' if low_facts else
                            'просьба вакансии без ответа' if result.unanswered or result.unchecked else
                            'кодовая фраза требует проверки' if block and block[0] == 'phrase' else
                            'название компании: ' + ', '.join(block[1][:3]) if block and block[0] == 'company' else
                            'подозрительное содержимое: ' + '; '.join(block[1][:3]) if block else '')
        checks.append(Check('draft', not draft_reason, draft_reason or 'проверен'))
    failure = first_failure(checks)
    if failure:
        reason = f'{failure.name}: {failure.detail}'
    verdict = 'send' if not reason and any(c.name == 'draft' and c.ok for c in checks) else 'block'
    ctx.db.add_tg_autopilot_shadow(vacancy['id'], verdict, reason, score, best_key, draft,
                                   [c._asdict() for c in checks])
    _shadow_attempts.pop(vacancy['id'], None)
    ctx.log.info('[tg_outreach] shadow %s: %s', vacancy['id'], verdict)


def _warn_skipped_profile(ctx, warned, key, detail):
    if key not in warned:
        warned.add(key)
        ctx.log.warning('[tg_outreach] автопилот: профиль %r: %s — его вакансии пропускаются',
                        key, detail or 'профиль-победитель не найден')


STYLE_NOTICE_KEY = 'tg_autopilot_style_notice'          # last successful notice
STYLE_NOTICE_TRY_KEY = 'tg_autopilot_style_notice_try'    # last attempt (backoff after a send failure)
STYLE_NOTICE_RETRY = timedelta(hours=1)


def _stamp_age_ok(ctx, key, limit):
    """True when the stamp under `key` is absent or older than `limit` (a bad stamp is WARNed and ignored)."""
    value = ctx.db.get_meta(key)
    if not value:
        return True
    try:
        return datetime.now(UTC) - datetime.fromisoformat(value) >= limit
    except ValueError:
        ctx.log.warning('[tg_outreach] bad %s value; ignoring it', key)
        return True


async def _style_idle_notice(ctx):
    """Tell the owner once per `autopilot_style_notice_hours` that the live autopilot idles for lack of a style.

    The caller invokes it only when there are send candidates (nothing to send — no notice).

    A send failure is not «sent» (no success stamp) but is retried no sooner than `STYLE_NOTICE_RETRY`.
    """
    hours = ctx.app.cfg.tg_outreach.autopilot_style_notice_hours
    if not (_stamp_age_ok(ctx, STYLE_NOTICE_KEY, timedelta(hours=hours))
            and _stamp_age_ok(ctx, STYLE_NOTICE_TRY_KEY, STYLE_NOTICE_RETRY)):
        return
    ctx.db.set_meta(STYLE_NOTICE_TRY_KEY, utcnow_iso())
    try:
        await ctx.notifier.send(style_gate.AUTOPILOT_NOTICE_TEXT, reply_markup=style_gate.manner_keyboard())
    except Exception as exc:
        ctx.log.warning('[tg_outreach] could not send the style notice: %s', type(exc).__name__)
        return
    ctx.db.set_meta(STYLE_NOTICE_KEY, utcnow_iso())


async def autopilot_tick(ctx):
    global _profile_missing_logged, _style_missing_logged
    if profile_is_empty(ctx.app.profile):
        if not _profile_missing_logged:
            ctx.log.warning('[tg_outreach] автопилот заблокирован: профиль отсутствует')
            _profile_missing_logged = True
        return
    try:
        mode = _autopilot_mode(ctx)
        cfg = ctx.app.cfg.tg_outreach
        if mode == 'off' or in_quiet_hours(datetime.now(tz_of(ctx.app.cfg)).hour, cfg.autopilot_quiet_start, cfg.autopilot_quiet_end):
            return
        if mode == 'shadow':
            if not _can_send(ctx):
                return
            await _shadow_tick(ctx)
            return
        if not _can_send(ctx) or _count(ctx, _auto_day_key(ctx)) >= cfg.autopilot_daily_limit:
            return
        if style_gate.style_missing(ctx):
            # правило 4б: без одобренного стиля автопилот не шлёт (статусы вакансий не меняем; тень это не гейтит)
            if not _style_missing_logged:
                ctx.log.warning('[tg_outreach] автопилот не отправляет: манера письма не настроена')
                _style_missing_logged = True
            # уведомляем только в дни, когда автопилот отправил бы (есть кандидаты); нет кандидатов — тишина
            if next(_candidate_batches(ctx.db.tg_outreach_autopilot_candidates, cfg.autopilot_min_match), None) is not None:
                await _style_idle_notice(ctx)
            return
        _style_missing_logged = False
        rows = _candidate_batches(ctx.db.tg_outreach_autopilot_candidates, cfg.autopilot_min_match)
        warned = set()
        for vacancy in rows:
            # нужно local/smoke (вне git), не удалять
            if dict(vacancy).get('is_test', 0):
                ctx.log.error('[tg_outreach] test vacancy returned by autopilot query')
                return
            if vacancy["outreach_status"] not in (None, "pending"):
                return
            if _resolve_retry_wait(ctx, vacancy["id"]):
                continue   # пауза после транзиентных сбоев резолва этой вакансии
            scores = _scores_of(ctx, vacancy, "[tg_outreach]")
            best_key = best_key_from_scores(scores)
            if best_key in warned:
                continue
            score = scores.get(best_key, {}).get('score', vacancy['match_score']) if best_key else vacancy['match_score']
            profiles = getattr(ctx.app, 'profiles', None)
            if profiles and (best_key is None or best_key not in profiles):
                _warn_skipped_profile(ctx, warned, best_key, None)
                continue
            profile = ctx.app.profile_for(best_key)
            missing = missing_scoring_fields(profile)
            if missing:
                _warn_skipped_profile(ctx, warned, best_key, 'профиль неполный: ' + ', '.join(missing))
                continue
            if author_only(vacancy['recruiter_contact'], vacancy['sender_username']):
                ctx.log.info('[tg_outreach] автопилот пропустил %s: контакт не опубликован (только автор поста)', vacancy['id'])
                continue
            username = target_username(vacancy['recruiter_contact'], vacancy['sender_username'], allow_author=False)
            failure = first_failure(autopilot_checks(vacancy['text'] or '', profile, ctx.app.cfg,
                                                      profiles=profiles or {'default': profile},
                                                      score=score, username=username))
            block_reason = f'{failure.name}: {failure.detail}' if failure else None
            break
        else:
            return
        if block_reason:
            async with _send_lock:
                current = ctx.db.get_tg_vacancy(vacancy["id"])
                if current is None or current["outreach_status"] not in (None, "pending"):
                    return
                ctx.db.update_tg_vacancy(vacancy["id"], outreach_status="needs_manual")
            ctx.log.info("[tg_outreach] автопилот пропустил %s: %s", vacancy["id"], block_reason)
            await ctx.notifier.send(f"Автопилот не отправил вакансию #{vacancy['id']}: {block_reason}. Проверь вручную.")
            return
        prepared = await _prepare(ctx, vacancy, silent=True)
        if not prepared:
            return
        ent, username = prepared
        current = ctx.db.get_tg_vacancy(vacancy["id"])
        if current is None or current["outreach_status"] not in (None, "pending"):
            return
        if ctx.db.get_meta("tg_outreach_contacted:" + contact_key(username)) is not None:
            ctx.db.update_tg_vacancy(vacancy["id"], outreach_status="skipped")
            return
        variant = letter_variant(style_gate.voice_of(ctx))
        cv_path, cv_texts = await _letter_inputs(ctx, best_key, vacancy["text"])
        low_facts = False
        try:
            result = await asyncio.to_thread(ctx.textgen.outreach_draft, vacancy["text"], profile, with_signature=False,
                                             has_cv=bool(cv_path), doubts=[], cfg=ctx.app.cfg, cv_texts=cv_texts, match_score=score)
            draft, low_facts = result.text, result.low_facts
        except RuntimeError as exc:
            ctx.log.warning("[tg_outreach] ошибка генерации черновика: %s", type(exc).__name__)
            draft = ""
        if not draft or not draft.strip():
            ctx.log.warning("[tg_outreach] пустой черновик автопилота")
            current = ctx.db.get_tg_vacancy(vacancy["id"])
            if current is None or current["outreach_status"] not in (None, "pending"):
                return
            attempts_key = "tg_outreach_auto_attempts:" + str(vacancy["id"])
            attempts = _count(ctx, attempts_key) + 1
            ctx.db.set_meta(attempts_key, str(attempts))
            if attempts >= 3:
                ctx.db.update_tg_vacancy(vacancy["id"], outreach_status="needs_manual")
            return
        block = (('low_facts', []) if low_facts else ('unanswered', result.unanswered or result.unchecked)
                 if result.unanswered or result.unchecked else _autopilot_draft_block(ctx, profile, draft, vacancy["text"], username))
        if block:
            kind, detail = block
            async with _send_lock:
                current = ctx.db.get_tg_vacancy(vacancy["id"])
                if current is None or current["outreach_status"] not in (None, "pending"):
                    return
                ctx.db.update_tg_vacancy(vacancy["id"], outreach_status="needs_manual")
            if kind == 'low_facts':
                ctx.log.info("[tg_outreach] автопилот пропустил %s: мало фактов для письма", username)
                await ctx.notifier.send(f"Автопилот не отправил черновик {username}: мало фактов для письма (в резюме не нашлось строк под вакансию). Проверь вручную.")
            elif kind == 'unanswered':
                ctx.log.info("[tg_outreach] автопилот пропустил %s: просьба вакансии без ответа", username)
                await ctx.notifier.send(f"Автопилот не отправил черновик {username}: вакансия просит в отклике то, на что письмо не отвечает («{detail[0]}»). Проверь вручную.")
            elif kind == 'company':
                ctx.log.info("[tg_outreach] автопилот пропустил %s: название компании: %s", username, ', '.join(detail))
                await ctx.notifier.send(f"Автопилот не отправил черновик {username}: осталось название компании ({', '.join(detail)}). Проверь вручную.")
            elif kind == 'phrase':
                phrase_warns = detail
                ctx.log.warning("[tg_outreach] кодовая фраза требует проверки %s: %s", username, phrase_warns)
                await ctx.notifier.send(f"Автопилот не отправил черновик {username}: кодовая фраза работодателя требует ручной проверки ({phrase_warns[0]}). Проверь вручную.")
            else:
                blocking = detail
                ctx.log.warning("[tg_outreach] подозрительный черновик %s: %s", username, blocking)
                await ctx.notifier.send(f"Автопилот не отправил черновик {username}: подозрительное содержимое ({'; '.join(blocking[:3])}). Проверь вручную.")
            return
        await _deliver(ctx, vacancy["id"], ent, username, draft, auto=True,
                       cv_path=cv_path, bot_draft=draft, letter_variant=variant, letter_profile=best_key)
    except Exception:
        ctx.log.warning("[tg_outreach] ошибка автопилота", exc_info=True)


async def mail_task(ctx, vac_id):
    if profile_is_empty(ctx.app.profile):
        await ctx.notifier.send(PROFILE_REQUIRED_TEXT)
        return
    vacancy = ctx.db.get_tg_vacancy(vac_id)
    if vacancy is None or vacancy["apply_method"] != "email":
        await ctx.notifier.send("Email-вакансия не найдена.")
        return
    profile = profile_for_vacancy(ctx, vacancy, "[tg_outreach]")
    if style_gate.style_missing(ctx) and await style_gate.ask(ctx) != style_gate.GO:
        return
    email_key = best_key_from_scores(_scores_of(ctx, vacancy, "[tg_outreach]"))
    _cv_path, cv_texts = await _letter_inputs(ctx, email_key, vacancy["text"])
    result = await asyncio.to_thread(ctx.textgen.outreach_draft, vacancy["text"], profile,
                                     has_cv=True, cfg=ctx.app.cfg, cv_texts=cv_texts, match_score=_card_match(ctx, vacancy, email_key))
    draft = result.text
    warning = _guard_warning(_draft_warnings(ctx, profile, draft, vacancy["text"], result.intro) + unanswered_warnings(result.unanswered) + unchecked_warnings(result.unchecked))
    keys = phrase_keys(draft, vacancy["text"])
    await ctx.notifier.send(f"{LOW_FACTS_NOTE if result.low_facts else ''}{company_leak_warning(result.company_leak)}{warning}{keys}{_doubts_warning(result.doubts)}Черновик письма. Отправьте вручную: {vacancy['apply_url'] or vacancy['recruiter_contact'] or 'адрес в вакансии'}\n\n{draft}")


async def deferred_mail(ctx, vac_id):
    key = ('tgmail', vac_id)
    if key in _active:
        await ctx.notifier.send('Уже обрабатывается.')
        return
    _active.add(key)
    try:
        await mail_task(ctx, vac_id)
    finally:
        _active.discard(key)


async def _run(ctx, vac_id, kind):
    try:
        if kind == "tgout":
            vacancy = ctx.db.get_tg_vacancy(vac_id)
            if vacancy is not None and vacancy["outreach_status"] in ("deferred", "declined"):
                await ctx.notifier.send("Вакансия отложена или отклонена.")
                return
        await (outreach_task(ctx, vac_id) if kind == "tgout" else mail_task(ctx, vac_id))
    except Exception:
        ctx.log.warning("[tg_outreach] ошибка задачи", exc_info=True)
        try:
            await ctx.notifier.send("Не удалось подготовить отклик, проверьте вакансию вручную.")
        except Exception:
            ctx.log.warning("[tg_outreach] не удалось уведомить владельца", exc_info=True)
    finally:
        _active.discard((kind, vac_id))


async def _replies_job(ctx, announce=False):
    try:
        await scan_replies(ctx, announce=announce)
    except Exception:
        ctx.log.exception('[tg_replies] scan failed')
        try:
            await ctx.notifier.send('Не удалось проверить TG-отклики.')
        except Exception:
            ctx.log.warning('[tg_replies] notification failed', exc_info=True)


def start_replies_scan(ctx) -> asyncio.Task:
    task = asyncio.create_task(_replies_job(ctx, announce=True))
    _reply_tasks.add(task)
    task.add_done_callback(_reply_tasks.discard)
    return task


async def setup(ctx):
    from core.background import defer_until_ready
    defer_until_ready(ctx, "job:tg_replies", lambda: ctx.scheduler.add_job(
        _replies_job, "interval", hours=replies_config(ctx.app.cfg).every_hours,
        id="tg_replies", args=[ctx], next_run_time=datetime.now(UTC) + timedelta(minutes=5)))

    async def replies_command(_message):
        start_replies_scan(ctx)

    ctx.notifier.dp.message.register(replies_command, Command("tg_replies"))
    defer_until_ready(ctx, "job:tg_outreach_autopilot", lambda: ctx.scheduler.add_job(autopilot_tick, "interval", args=[ctx],
                          minutes=ctx.app.cfg.tg_outreach.autopilot_interval_min,
                          id="tg_outreach_autopilot"))
    defer_until_ready(ctx, "job:tg_autoping", lambda: ctx.scheduler.add_job(autoping_tick, "interval", args=[ctx],
                          minutes=ctx.app.cfg.tg_outreach.autoping.interval_min,
                          id="tg_autoping"))
    async def autopilot_off(message):
        ctx.db.set_meta('tg_autopilot_stopped', utcnow_iso())
        await message.answer('🛑 Автопилот TG остановлен (режим off). Вернуть: /autopilot_on')

    async def autopilot_on(message):
        ctx.db.set_meta('tg_autopilot_stopped', '')
        await message.answer(f'Автопилот TG: режим {_autopilot_mode(ctx)} (из config)')

    async def shadow_report(message):
        cfg = ctx.app.cfg.tg_outreach
        now = datetime.now(UTC)
        since = (now - timedelta(days=cfg.shadow_window_days)).isoformat()
        rows = ctx.db.tg_autopilot_shadow_rows(since)
        stats = shadow_stats(rows, now, cfg.shadow_silence_days)
        percent = '—' if stats['precision'] is None else f"{stats['precision']:.0%}"
        ready = shadow_ready(stats, cfg.shadow_min_samples, cfg.shadow_target)
        reasons = ', '.join(f'{reason}: {count}' for reason, count in stats['top_reasons']) or '—'
        lines = [f'Автопилот TG: режим {_autopilot_mode(ctx)}',
                 f"Отправил бы: {stats['would_send']} · решено: {stats['decided']} · совпало: {stats['agreed']} ({percent})",
                 f"Пропущено: {stats['missed']} · заблокировано: {stats['blocked']} ({reasons}) · кап: {stats['capped']}",
                 '✅ критерий включения выполнен' if ready else
                 f'⏳ нужно ≥{cfg.shadow_min_samples} решённых и ≥{cfg.shadow_target:.0%}']
        for item in shadow_threshold_table(rows, now, cfg.shadow_silence_days):
            pct = '—' if item['precision'] is None else f"{item['precision']:.0%}"
            lines.append(f"порог {item['threshold']}: отправил бы {item['would_send']} · совпало {item['agreed']}/{item['decided']} ({pct})")
        for row in [row for row in rows if row['verdict'] == 'send'][:10]:
            decision = owner_decision(row['outreach_status'], row['vacancy_created_at'], now, cfg.shadow_silence_days)
            label = {'yes': '✅ отправил', 'no': '❌ нет', None: '… ждёт'}[decision]
            score = f"{row['score']}%" if row['score'] is not None else '—'
            lines.append(f"#{row['vacancy_id']} · {score} · {label}")
        await message.answer('\n'.join(lines))

    ctx.notifier.dp.message.register(autopilot_off, Command('autopilot_off'))
    ctx.notifier.dp.message.register(autopilot_on, Command('autopilot_on'))
    ctx.notifier.dp.message.register(shadow_report, Command('shadow'))
    async def callback(cb):
        if profile_is_empty(ctx.app.profile):
            await cb.answer('Профиль не найден — пройди /onboard', show_alert=True)
            return
        try:
            kind, raw_id = cb.data.split(":", 1)
            vac_id = int(raw_id)
            if vac_id <= 0:
                raise ValueError("invalid id")
        except (ValueError, AttributeError):
            await cb.answer("Некорректная вакансия")
            return
        key = (kind, vac_id)
        if key in _active:
            await cb.answer("Уже обрабатывается")
            return
        _active.add(key)
        try:
            await cb.answer()
            asyncio.create_task(_run(ctx, vac_id, kind))
        except BaseException:
            _active.discard(key)
            raise
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            ctx.log.warning("[tg_outreach] не удалось убрать кнопку", exc_info=True)

    async def on_skip_cb(cb):
        # Парсим id ДО общего try (как в callback) — битый payload ≠ сбой сохранения.
        try:
            _, raw_id = cb.data.split(":", 1)
            vac_id = int(raw_id)
            if vac_id <= 0:
                raise ValueError("invalid id")
        except (ValueError, AttributeError):
            await cb.answer("Некорректная вакансия")
            return
        # Гард от параллельного дабл-клика (как у tgout: один вердикт на вакансию, без двойного declined).
        key = ("tgskip", vac_id)
        if key in _active:
            await cb.answer("Уже обрабатывается")
            return
        _active.add(key)
        try:
            try:
                vacancy = ctx.db.get_tg_vacancy(vac_id)
                if vacancy is None:
                    await cb.answer("Вакансия не найдена")
                    return
                if vacancy["outreach_status"] == "sent":
                    await cb.answer("Статус уже изменился")
                    return
                if vacancy["user_feedback"] is not None:
                    await cb.answer("Уже отмечено", show_alert=False)
                    return
                ctx.db.update_tg_vacancy(vac_id, user_feedback="disliked", feedback_at=utcnow_iso())
            except Exception:
                ctx.log.warning("[tg_outreach] не удалось сохранить отзыв", exc_info=True)
                await cb.answer("Не удалось сохранить отметку, попробуйте ещё раз")
                return
            # нужно local/smoke (вне git), не удалять
            if not dict(vacancy).get('is_test', 0):
                try:
                    ctx.db.log("tg", "declined", target=str(vac_id), result="ok")
                except Exception:
                    ctx.log.warning("[tg_outreach] не удалось записать метрику отказа", exc_info=True)
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                ctx.log.warning("[tg_outreach] не удалось убрать кнопку", exc_info=True)
            await cb.answer("👎 Отмечено: не интересно")
        finally:
            _active.discard(key)

    async def on_defer_cb(cb):
        try:
            _, raw_id = cb.data.split(":", 1)
            vac_id = int(raw_id)
            if vac_id <= 0:
                raise ValueError("invalid id")
        except (ValueError, AttributeError):
            await cb.answer("Некорректная вакансия")
            return
        key = ("tgdefer", vac_id)
        if ("tgout", vac_id) in _active or key in _active:
            await cb.answer("Уже обрабатывается")
            return
        _active.add(key)
        try:
            try:
                async with _send_lock:
                    vacancy = ctx.db.get_tg_vacancy(vac_id)
                    if vacancy is None:
                        result = "missing"
                    elif vacancy["outreach_status"] == "deferred":
                        result = "already"
                    elif vacancy["outreach_status"] in (None, "pending", "no_contact"):
                        ctx.db.update_tg_vacancy(vac_id, outreach_status="deferred")
                        result = "ok"
                    else:
                        result = "changed"
            except Exception:
                ctx.log.warning("[tg_outreach] не удалось отложить вакансию", exc_info=True)
                await cb.answer("Не удалось отложить, попробуйте ещё раз")
                return
            if result == "missing":
                await cb.answer("Вакансия не найдена")
                return
            if result == "already":
                await cb.answer("Уже в отложенных")
                return
            if result == "changed":
                await cb.answer("Статус уже изменился; не откладываю.", show_alert=True)
                return
            # нужно local/smoke (вне git), не удалять
            if not dict(vacancy).get('is_test', 0):
                try:
                    ctx.db.log("tg", "deferred", target=str(vac_id), result="ok")
                except Exception:
                    ctx.log.warning("[tg_outreach] не удалось записать метрику отложения", exc_info=True)
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                ctx.log.warning("[tg_outreach] не удалось убрать кнопку", exc_info=True)
            await cb.answer("📌 Отложено — смотри /deferred")
        finally:
            _active.discard(key)

    async def on_applied_cb(cb):
        try:
            _, raw_id = cb.data.split(":", 1)
            vac_id = int(raw_id)
            if vac_id <= 0:
                raise ValueError("invalid id")
        except (ValueError, AttributeError):
            await cb.answer("Некорректная вакансия")
            return
        key = ("tgapplied", vac_id)
        if ("tgout", vac_id) in _active or key in _active:
            await cb.answer("Уже обрабатывается")
            return
        _active.add(key)
        try:
            try:
                async with _send_lock:
                    vacancy = ctx.db.get_tg_vacancy(vac_id)
                    if vacancy is None:
                        result = "missing"
                    elif vacancy["user_feedback"] is not None:
                        result = "changed"
                    elif vacancy["outreach_status"] == "sent":
                        result = "already"
                    elif vacancy["outreach_status"] not in (None, "pending", "no_contact", "needs_manual", "deferred"):
                        result = "changed"
                    elif tg_hh_already_applied(ctx, vacancy):
                        result = "hh"
                    else:
                        result = "ok" if ctx.db.tg_mark_applied_manual(vac_id, utcnow_iso()) else "already"
            except Exception:
                ctx.log.warning("[tg_outreach] не удалось отметить отклик", exc_info=True)
                await cb.answer("Не удалось отметить, попробуйте ещё раз")
                return
            if result == "missing":
                await cb.answer("Вакансия не найдена")
                return
            if result == "already":
                await cb.answer("Уже отмечено как отклик")
                return
            if result == "changed":
                await cb.answer("Статус уже изменился")
                return
            if result == "hh":
                await cb.answer("На HH уже есть отклик — не дублирую")
                return
            # нужно local/smoke (вне git), не удалять
            if not dict(vacancy).get('is_test', 0):
                try:
                    ctx.db.log("tg", "applied_manual", target=str(vac_id), result="ok")
                except Exception:
                    ctx.log.warning("[tg_outreach] не удалось записать метрику отклика", exc_info=True)
            try:
                markup = cb.message.reply_markup
                rows = [[button for button in row if button.url] for row in markup.inline_keyboard] if markup else []
                rows = [row for row in rows if row]
                await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
            except Exception:
                ctx.log.warning("[tg_outreach] не удалось обновить кнопки", exc_info=True)
            await cb.answer("✅ Отметил как отклик")
        finally:
            _active.discard(key)

    # owner-гейт глобальный (_OwnerOnlyMiddleware в notify.py) — как и у tgout/tgmail ниже
    ctx.notifier.dp.callback_query.register(on_skip_cb, F.data.startswith("tgskip:"))
    ctx.notifier.dp.callback_query.register(on_defer_cb, F.data.startswith("tgdefer:"))
    ctx.notifier.dp.callback_query.register(on_applied_cb, F.data.startswith("tgapplied:"))
    ctx.notifier.dp.callback_query.register(callback, F.data.startswith("tgout:"))
    ctx.notifier.dp.callback_query.register(callback, F.data.startswith("tgmail:"))

    async def enable_outreach(_message):
        ctx.db.set_meta("tg_outreach_disabled", "")
        await ctx.notifier.send("Аутрич включён.")

    ctx.notifier.dp.message.register(enable_outreach, Command("outreach_on"))

    async def no_contact(message):
        rows = ctx.db.tg_no_contact_list()
        if not rows:
            await message.answer("Вакансий без контакта нет", parse_mode=None)
            return
        entries = []
        for row in rows:
            snippet = " ".join((row["text"] or "").split())[:80]
            entry = f"#{row['id']} · {row['source_channel'] or 'источник неизвестен'}\n{snippet}"
            if row["apply_url"]:
                entry += f"\n{row['apply_url']}"
            entries.append(entry)
        await ctx.notifier.send("\n\n".join(entries))

    ctx.notifier.dp.message.register(no_contact, Command("no_contact"))
