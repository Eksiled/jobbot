"""Manual, owner-confirmed Telegram outreach."""
from __future__ import annotations

import asyncio
import time

from aiogram import F
from aiogram.filters import Command
from telethon.tl.types import User

from core.db import utcnow_iso
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.timeutils import local_day_bounds_utc
from part_tg_outreach.routing import contact_key, entity_route, target_username

_resolve_lock = asyncio.Lock()
_send_lock = asyncio.Lock()
_last_resolve = 0.0
_active = set()


def _day_key(ctx):
    return "tg_outreach_sent:" + local_day_bounds_utc(ctx.app.cfg)[2]


def _count(ctx, key):
    return int(ctx.db.get_meta(key) or 0)


def _limited(ctx, key):
    return _count(ctx, key) >= ctx.app.cfg.tg_outreach.daily_limit


async def _available(ctx):
    if ctx.db.get_meta("tg_outreach_disabled"):
        await ctx.notifier.send("Аутрич отключён после спам-флага. Разберись с аккаунтом и включи: /outreach_on")
        return False
    if in_flood_backoff(ctx):
        await ctx.notifier.send("Telegram-бэкофф активен, попробуйте позже.")
        return False
    if _limited(ctx, _day_key(ctx)):
        await ctx.notifier.send("Дневной лимит аутрича исчерпан.")
        return False
    return True


def _manual_link(vacancy):
    return "\n" + vacancy["apply_url"] if vacancy["apply_url"] else ""


async def _resolve(ctx, username):
    global _last_resolve
    async with _resolve_lock:
        delay = 2.0 - (time.monotonic() - _last_resolve)
        if delay > 0:
            await asyncio.sleep(delay)
        _last_resolve = time.monotonic()
        return await ctx.tg_client.get_entity(username)


async def outreach_task(ctx, vac_id):
    vacancy = ctx.db.get_tg_vacancy(vac_id)
    if vacancy is None or vacancy["apply_method"] != "telegram" or vacancy["origin_kind"] == "forward":
        await ctx.notifier.send("Вакансия недоступна для TG-аутрича.")
        return
    if vacancy["outreach_status"] in ("sent", "needs_manual"):
        await ctx.notifier.send("Вакансия уже обработана; проверьте её вручную.")
        return
    username = target_username(vacancy["recruiter_contact"], vacancy["sender_username"])
    if not username:
        ctx.db.update_tg_vacancy(vac_id, outreach_status="no_contact")
        await ctx.notifier.send("Юзернейма нет — откройте вакансию вручную." + _manual_link(vacancy))
        return
    if not await _available(ctx):
        return
    try:
        ent = await _resolve(ctx, username)
    except Exception as exc:
        secs = flood_seconds(exc)
        ctx.log.warning("[tg_outreach] ошибка резолва %s", username, exc_info=True)
        if secs is not None:
            set_flood_backoff(ctx, secs)
            await ctx.notifier.send("Telegram FloodWait, аутрич на паузе.")
        else:
            await ctx.notifier.send(f"Не удалось найти {username}, откройте вручную." + _manual_link(vacancy))
        return
    if entity_route(isinstance(ent, User), bool(getattr(ent, "bot", False)),
                    bool(getattr(ent, "megagroup", False) or getattr(ent, "broadcast", False))) != "send":
        await ctx.notifier.send(f"Это бот, канал или группа; откройте вручную: https://t.me/{username[1:]}")
        return
    contact_meta_key = "tg_outreach_contacted:" + contact_key(username)
    prev = ctx.db.get_meta(contact_meta_key)
    header = f"Аутрич рекрутёру {username}"
    if prev is not None:
        header = f"⚠️ Контакту {username} уже писали (вакансия #{prev}). {header}"
    draft = await asyncio.to_thread(ctx.textgen.outreach, vacancy["text"], ctx.app.profile)
    decision = await ctx.notifier.confirm(draft, header=header)
    if decision.action == "skip":
        ctx.db.update_tg_vacancy(vac_id, outreach_status="skipped")
        return
    if decision.action != "send" or not decision.text.strip():
        await ctx.notifier.send("Пустой или неподтверждённый черновик не отправлен.")
        return
    async with _send_lock:
        if not await _available(ctx):
            return
        key = _day_key(ctx)
        try:
            await ctx.tg_client.send_message(ent, decision.text)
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
                ctx.db.update_tg_vacancy(vac_id, outreach_status="pending")
                await ctx.notifier.send("Telegram FloodWait, аутрич на паузе.")
            else:
                ctx.db.update_tg_vacancy(vac_id, outreach_status="needs_manual")
                await ctx.notifier.send("Отправка не удалась, проверьте вручную.")
            return
        # Record the sent status before notifying: notification failure must not cause a resend.
        ctx.db.update_tg_vacancy(vac_id, outreach_text=decision.text,
                                 outreach_status="sent", outreach_sent_at=utcnow_iso())
        ctx.db.set_meta(contact_meta_key, str(vac_id))
        ctx.db.set_meta(key, str(_count(ctx, key) + 1))
    await ctx.notifier.send(f"Отправлено {username}.")


async def mail_task(ctx, vac_id):
    vacancy = ctx.db.get_tg_vacancy(vac_id)
    if vacancy is None or vacancy["apply_method"] != "email":
        await ctx.notifier.send("Email-вакансия не найдена.")
        return
    draft = await asyncio.to_thread(ctx.textgen.outreach, vacancy["text"], ctx.app.profile)
    await ctx.notifier.send(f"Черновик письма. Отправьте вручную: {vacancy['apply_url'] or vacancy['recruiter_contact'] or 'адрес в вакансии'}\n\n{draft}")


async def _run(ctx, vac_id, kind):
    try:
        await (outreach_task(ctx, vac_id) if kind == "tgout" else mail_task(ctx, vac_id))
    except Exception:
        ctx.log.warning("[tg_outreach] ошибка задачи", exc_info=True)
        try:
            await ctx.notifier.send("Не удалось подготовить отклик, проверьте вакансию вручную.")
        except Exception:
            ctx.log.warning("[tg_outreach] не удалось уведомить владельца", exc_info=True)
    finally:
        _active.discard((kind, vac_id))


async def setup(ctx):
    async def callback(cb):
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
        await cb.answer()
        _active.add(key)
        asyncio.create_task(_run(ctx, vac_id, kind))
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            ctx.log.warning("[tg_outreach] не удалось убрать кнопку", exc_info=True)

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
