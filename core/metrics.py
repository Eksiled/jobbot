"""Метрики по итерациям: воронка TG+HH, исходы, сравнение по дням и версиям.

Сырьё уже в БД (tg_vacancies, hh_applications, action_log) — это слой агрегации.
Команды:
  /metrics   — срез воронки (сегодня + 7 дней + всего) и response-rate + вехи версий
  /responded <id> [reply|interview|offer|reject] — отметить исход отклика
  /iter <label> — поставить веху итерации на таймлайн (для сравнения до/после)

Ежедневный снапшот в metrics_daily (планировщик) — durable-тренд с тегом версии.
Версия итерации — APP_VERSION (бампать при заметных изменениях).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from aiogram.filters import Command
from aiogram.types import Message

from core.context import AppContext

APP_VERSION = "0.1 (метрики)"   # ← бампать при заметных правках: это тег итерации

_OUTCOMES = {"reply": "ответ", "interview": "интервью", "offer": "оффер", "reject": "отказ"}


def _tz(ctx: AppContext):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(ctx.app.cfg.general.timezone)
    except Exception:
        return timezone.utc


def _local_day_bounds_utc(ctx: AppContext, day_offset: int = 0) -> tuple[str, str, str]:
    """(utc_start, utc_end, 'YYYY-MM-DD') для локального дня со сдвигом day_offset."""
    tz = _tz(ctx)
    start_local = (datetime.now(tz) + timedelta(days=day_offset)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return (start_local.astimezone(timezone.utc).isoformat(),
            end_local.astimezone(timezone.utc).isoformat(),
            start_local.strftime("%Y-%m-%d"))


def _fmt_funnel(f: dict) -> str:
    tg, hh, o = f["tg"], f["hh"], f["outcomes"]
    rate = (100 * f["replied"] / f["applied"]) if f["applied"] else 0
    lines = [
        f"📥 TG: увидено {tg['seen']} → релевантно {tg['relevant']} "
        f"(отсев {tg['rejected']}, дубли {tg['duplicate']}, ошибки {tg['error']})",
        f"🟥 HH: просмотрено {hh['scanned']} → мэтч {hh['matched']} "
        f"(ниже порога {hh['below']}) → откликов {hh['sent']} (+{hh['dry']} dry), "
        f"не интересно {hh.get('declined', 0)}",
        f"📨 Отклики {f['applied']} → ответы {f['replied']} ({rate:.0f}% response) · "
        f"интервью {o['interview']}, офферы {o['offer']}, отказы {o['reject']}",
    ]
    if f.get("errors"):
        lines.append(f"⚠️ ошибок: {f['errors']}")
    return "\n".join(lines)


def snapshot_today(ctx: AppContext) -> None:
    """Записать/обновить снапшот сегодняшней воронки (вызывается планировщиком)."""
    s, u, date = _local_day_bounds_utc(ctx, 0)
    f = ctx.db.funnel(s, u)
    ctx.db.save_daily_metric(date, APP_VERSION, json.dumps(f, ensure_ascii=False))


def render_metrics(ctx: AppContext) -> str:
    """Текстовый срез метрик — для команды /metrics и кнопки панели."""
    db = ctx.db
    s, u, today = _local_day_bounds_utc(ctx, 0)
    parts = [f"📊 Метрики — версия {APP_VERSION}", "", f"Сегодня ({today}):",
             _fmt_funnel(db.funnel(s, u)), "", "По дням:"]
    for off in range(-6, 1):
        ss, uu, d = _local_day_bounds_utc(ctx, off)
        fd = db.funnel(ss, uu)
        parts.append(
            f"  {d}: TG {fd['tg']['relevant']}рел/{fd['tg']['seen']} · "
            f"HH {fd['hh']['matched']}м/{fd['hh']['sent']}откл · отв {fd['replied']}")
    parts += ["", "Всего за всё время:", _fmt_funnel(db.funnel("0000", "9999"))]
    vers = db.conn.execute(
        "SELECT ts, detail FROM action_log WHERE module='core' "
        "AND action IN ('version','iter') ORDER BY id DESC LIMIT 6").fetchall()
    if vers:
        parts.append("\n🏷 Вехи версий/итераций:")
        parts += [f"  {v['ts'][:16]} — {v['detail']}" for v in vers]
    return "\n".join(parts)


async def setup(ctx: AppContext) -> None:
    dp = ctx.notifier.dp

    # Версия на старте -> в журнал: маркер итерации на таймлайне /metrics.
    try:
        last = ctx.db.conn.execute(
            "SELECT detail FROM action_log WHERE module='core' AND action='version' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if not last or last["detail"] != APP_VERSION:
            ctx.db.log("core", "version", detail=APP_VERSION)
    except Exception:
        pass

    async def on_metrics(msg: Message) -> None:
        await msg.answer(render_metrics(ctx))

    async def on_applied(msg: Message) -> None:
        args = (msg.text or "").split()
        if len(args) < 2:
            await msg.answer("Формат: /applied <id> — отметить, что ты откликнулся сам "
                             "(id вакансии HH или id строки TG). Попадёт в воронку откликов.")
            return
        where = ctx.db.mark_applied(args[1])
        if where:
            await msg.answer(f"✅ {where.upper()} #{args[1]}: отмечен как отклик. "
                             f"Исход потом — /responded {args[1]} reply|interview|offer|reject")
        else:
            await msg.answer(f"Не нашёл вакансию #{args[1]} в базе.")

    async def on_responded(msg: Message) -> None:
        args = (msg.text or "").split()
        if len(args) < 2:
            await msg.answer(
                "Формат: /responded <id> [reply|interview|offer|reject]\n"
                "id — vacancy_id HH или числовой id строки TG (из /metrics).\n"
                "Без статуса = reply (пришёл ответ).")
            return
        vac_id = args[1]
        outcome = args[2].lower() if len(args) > 2 else "reply"
        if outcome not in _OUTCOMES:
            await msg.answer("Статус: reply / interview / offer / reject")
            return
        where = ctx.db.mark_outcome(vac_id, outcome)
        if where:
            await msg.answer(f"✅ {where.upper()} #{vac_id}: {_OUTCOMES[outcome]} отмечен.")
        else:
            await msg.answer(f"Не нашёл отклик по #{vac_id}.")

    async def on_iter(msg: Message) -> None:
        bits = (msg.text or "").split(maxsplit=1)
        text = bits[1].strip() if len(bits) > 1 else APP_VERSION
        ctx.db.log("core", "iter", detail=text)
        await msg.answer(f"🏷 Веха итерации отмечена: {text}")

    dp.message.register(on_metrics, Command("metrics"))
    dp.message.register(on_applied, Command("applied"))
    dp.message.register(on_responded, Command("responded"))
    dp.message.register(on_iter, Command("iter"))
    ctx.log.info("[metrics] команды /metrics /applied /responded /iter зарегистрированы")
