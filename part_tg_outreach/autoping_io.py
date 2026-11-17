"""#116: авто-пинг молчащему рекрутёру — задача планировщика (режимы off/shadow/on, как автопилот TG-аутрича).

Отбор — чистое правило `autoping.eligible_pings`; здесь I/O: резолв (общий гейт `core/resolve_gate`), проверка диалога
(read-only: ответ мог прийти после последнего скана), фраза нейросети с кодовой проверкой и запасной фразой, отправка под
`send_lock`. Тень — только сообщение владельцу, без резолва и отправки. Не зовётся из хендлера сообщений (нет `confirm()`).
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from telethon.tl.types import User

from core import person_voice
from core.autopilot import in_quiet_hours
from core.db import utcnow_iso
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.letter_lang import is_russian, language_of
from core.letter_manner import manner_from_style, manner_rules
from core.resolve_gate import SRC_OUTREACH, ResolveDeferred, resolve_entity
from core.timeutils import local_day_bounds_utc, tz_of
from part_tg_outreach.autoping import (
    PingRow,
    build_ping_prompt,
    clean_phrase,
    eligible_pings,
    fallback_phrases,
    has_incoming,
    phrase_problem,
    pick_fallback,
)
from part_tg_outreach.locks import send_lock
from part_tg_outreach.replies import Msg, vacancy_title
from part_tg_outreach.routing import contact_key, entity_route, target_username

ROTATION_KEY = "tg_autoping_rotation"
MAX_TRIES_PER_TICK = 3   # резолвов за тик не больше (анти-бан: бюджет резолвов общий)
_HISTORY_LIMIT = 30       # сколько последних сообщений диалога читаем перед пингом


def autoping_mode(ctx) -> str:
    """off/shadow/on; стоп-кран автопилота (`/autopilot_off`) гасит и авто-пинг."""
    if ctx.db.get_meta("tg_autopilot_stopped"):
        return "off"
    return ctx.app.cfg.general.autopilot.tg_autoping_mode


def _day_key(ctx) -> str:
    return "tg_autoping_sent:" + local_day_bounds_utc(ctx.app.cfg)[2]


def _skip_key(contact: str) -> str:
    """Контакт, который по живой проверке диалога уже отвечал: больше не резолвим и не пингуем."""
    return "tg_autoping_skip:" + contact


def _shadow_key(vac_id: int, pings: int) -> str:
    return f"tg_autoping_shadow:{vac_id}:{pings}"


async def make_phrase(ctx, profile, outreach_text: str) -> tuple[str, str]:
    """Фраза пинга: нейросеть в манере человека → кодовая проверка; не прошла/недоступна → запасная фраза с ротацией.
    Возвращает (фраза, 'llm'|'fallback'); фразы нет вовсе (ни нейросети, ни запасных) → ('', 'none')."""
    cfg = ctx.app.cfg.tg_outreach.autoping
    russian = is_russian(outreach_text)
    if ctx.textgen is not None:
        voice = person_voice.load(ctx.db)
        parsed = manner_from_style(voice)
        rules = manner_rules(parsed[0], parsed[1], language_of(russian), edges=False) if parsed else ""
        prompt = build_ping_prompt(outreach_text, russian, rules, person_voice.samples(voice) or [], cfg.max_chars)
        try:
            raw = await asyncio.to_thread(ctx.textgen.classify_short, prompt, 80)
        except Exception as exc:
            ctx.log.warning("[autoping] нейросеть недоступна: %s", type(exc).__name__)
        else:
            phrase = clean_phrase(raw)
            problem = phrase_problem(phrase, russian, outreach_text, cfg.max_chars)
            if problem is None:
                return phrase, "llm"
            ctx.log.info("[autoping] фраза нейросети отклонена кодом: %s", problem)
    options = fallback_phrases(getattr(profile, "ping_phrases", None), cfg.fallback_phrases, russian)
    counter = int(ctx.db.get_meta(ROTATION_KEY) or 0)
    phrase = pick_fallback(options, counter)
    if phrase is None:
        return "", "none"
    ctx.db.set_meta(ROTATION_KEY, str(counter + 1))
    return phrase, "fallback"


def _targets(ctx, now: datetime):
    """[(PingTarget, row, username)] по чистому правилу; контакты без опубликованного юзернейма пропускаются."""
    cfg = ctx.app.cfg.tg_outreach.autoping
    rows, usernames, by_id = [], {}, {}
    for row in ctx.db.tg_autoping_rows():
        username = target_username(row["recruiter_contact"], row["sender_username"], allow_author=False)
        if not username:
            continue
        key = contact_key(username)
        usernames[key] = username
        by_id[row["id"]] = row
        rows.append(PingRow(row["id"], key, row["outreach_sent_at"], row["ping_count"] or 0, row["ping_last_at"],
                            row["outcome"], row["user_feedback"]))
    targets = eligible_pings(rows, ctx.db.tg_replied_usernames(), now, silence_days=cfg.silence_days,
                             max_pings=cfg.max_pings, max_age_days=cfg.max_age_days)
    return [(t, by_id[t.vac_id], usernames[t.contact]) for t in targets
            if not ctx.db.get_meta(_skip_key(t.contact))]


def _profile_of(ctx, row):
    return ctx.app.profile_for(row["letter_profile"])


async def _shadow(ctx, targets) -> None:
    cfg = ctx.app.cfg.tg_outreach.autoping
    lines = []
    for target, row, username in targets:
        if len(lines) >= cfg.daily_limit:
            break
        key = _shadow_key(target.vac_id, target.pings_before)
        if ctx.db.get_meta(key):
            continue
        phrase, source = await make_phrase(ctx, _profile_of(ctx, row), row["outreach_text"] or "")
        if not phrase:
            continue
        ctx.db.set_meta(key, utcnow_iso())
        title = vacancy_title(row["text"], row["id"])
        lines.append(f"• {username} — «{title}», тишина {target.silent_days:.0f} дн.: «{phrase}» ({source})")
    if lines:
        await ctx.notifier.send("👻 Тень авто-пинга: пингнул бы (ничего не отправлено):\n" + "\n".join(lines))


async def _send_ping(ctx, target, row, username) -> bool:
    """Один пинг. True — отправлен. Все проверки ДО отправки; отметка в БД — до `send_message` (не более одного пинга)."""
    try:
        ent = await resolve_entity(ctx, ctx.tg_client, username, SRC_OUTREACH)
    except ResolveDeferred as exc:
        ctx.log.info("[autoping] резолв %s отложен гейтом (%s)", username, exc.reason)
        return False
    except Exception as exc:
        secs = flood_seconds(exc)
        if secs is not None:
            set_flood_backoff(ctx, secs)
        ctx.log.warning("[autoping] сбой резолва %s (не вердикт, повторим позже)", username, exc_info=True)
        return False
    if entity_route(isinstance(ent, User), bool(getattr(ent, "bot", False)),
                    bool(getattr(ent, "megagroup", False) or getattr(ent, "broadcast", False))) != "send":
        ctx.log.info("[autoping] %s — не живой пользователь, пропуск", username)
        return False
    try:
        history = [Msg(m.id, "", bool(m.out), m.message or "", service=getattr(m, "action", None) is not None)
                   async for m in ctx.tg_client.iter_messages(ent, limit=_HISTORY_LIMIT)]
    except Exception as exc:
        secs = flood_seconds(exc)
        if secs is not None:
            set_flood_backoff(ctx, secs)
        ctx.log.warning("[autoping] не прочитал диалог %s (не вердикт, повторим позже)", username, exc_info=True)
        return False
    if has_incoming(history):
        ctx.log.info("[autoping] %s уже отвечал — пинг не нужен", username)
        ctx.db.set_meta(_skip_key(target.contact), utcnow_iso())
        return False
    phrase, source = await make_phrase(ctx, _profile_of(ctx, row), row["outreach_text"] or "")
    if not phrase:
        ctx.log.warning("[autoping] нет фразы (ни нейросети, ни запасных) для %s", username)
        return False
    async with send_lock:
        fresh = ctx.db.get_tg_vacancy(target.vac_id)
        if (fresh is None or (fresh["ping_count"] or 0) != (row["ping_count"] or 0)
                or (fresh["outcome"] or "") in ("reply", "interview", "offer", "reject") or fresh["user_feedback"]):
            return False
        if ctx.db.get_meta("tg_outreach_disabled") or in_flood_backoff(ctx):
            return False
        prev = (fresh["ping_count"] or 0, fresh["ping_last_at"], fresh["ping_text"])
        ctx.db.tg_mark_ping(target.vac_id, phrase, utcnow_iso())
        try:
            await ctx.tg_client.send_message(ent, phrase)
        except Exception as exc:
            name, secs = type(exc).__name__, flood_seconds(exc)
            ctx.log.warning("[autoping] ошибка отправки %s", username, exc_info=True)
            if name == "PeerFloodError":
                ctx.db.set_meta("tg_outreach_disabled", utcnow_iso())
                await ctx.notifier.send("Аккаунт под спам-флагом (PeerFlood). Аутрич и авто-пинг отключены — "
                                        "разберись с аккаунтом и включи вручную: /outreach_on")
            elif secs is not None:
                set_flood_backoff(ctx, secs)
                ctx.db.update_tg_vacancy(target.vac_id, ping_count=prev[0], ping_last_at=prev[1], ping_text=prev[2])
            # приватность/блок/прочее: отметка остаётся — повторно не лезем
            return False
        ctx.db.set_meta(_day_key(ctx), str(int(ctx.db.get_meta(_day_key(ctx)) or 0) + 1))
    ctx.db.log("tg", "autoping", result="ok", detail=f"vacancy={target.vac_id} source={source} silent_days={target.silent_days:.1f}")
    title = vacancy_title(row["text"], row["id"])
    await ctx.notifier.send(f"📨 Авто-пинг отправлен {username} («{title}», тишина {target.silent_days:.0f} дн.): «{phrase}»")
    return True


async def autoping_tick(ctx) -> None:
    try:
        mode = autoping_mode(ctx)
        cfg = ctx.app.cfg.tg_outreach
        if mode == "off" or in_quiet_hours(datetime.now(tz_of(ctx.app.cfg)).hour,
                                           cfg.autopilot_quiet_start, cfg.autopilot_quiet_end):
            return
        targets = _targets(ctx, datetime.now(UTC))
        if not targets:
            return
        if mode == "shadow":
            await _shadow(ctx, targets)
            return
        client = ctx.tg_client
        if (client is None or not client.is_connected() or ctx.db.get_meta("tg_outreach_disabled")
                or in_flood_backoff(ctx)
                or int(ctx.db.get_meta(_day_key(ctx)) or 0) >= cfg.autoping.daily_limit):
            return
        for target, row, username in targets[:MAX_TRIES_PER_TICK]:   # один пинг за тик; не прошедшим проверки идём дальше
            if await _send_ping(ctx, target, row, username):
                return
    except Exception:
        ctx.log.warning("[autoping] ошибка задачи", exc_info=True)
