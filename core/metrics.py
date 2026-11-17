"""Метрики по итерациям: воронка TG+HH, исходы, сравнение по дням и версиям.

Сырьё уже в БД (tg_vacancies, hh_applications, action_log) — это слой агрегации.
Команды:
  /metrics   — срез воронки (сегодня + 7 дней + всего) и response-rate + вехи версий
  /responded <id> [reply|interview|offer|reject|viewed] — отметить исход отклика
  /iter <label> — поставить веху итерации на таймлайн (для сравнения до/после)

Ежедневный снапшот в metrics_daily (планировщик) — durable-тренд с тегом версии.
Версия итерации — APP_VERSION (бампать при заметных изменениях).
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from aiogram.filters import Command
from aiogram.types import Message

from core.context import AppContext
from core.timeutils import local_day_bounds_utc

APP_VERSION = "0.3 (метрики по времени события)"   # ← бампать при заметных правках: это тег итерации

_OUTCOMES = {"reply": "ответ", "interview": "интервью", "offer": "оффер", "reject": "отказ", "viewed": "просмотрено"}


def no_reaction_cutoff(now: datetime, days: int) -> str:
    return (now.astimezone(UTC) - timedelta(days=days)).isoformat()


def _interviews(data: dict) -> int:
    outcomes = data.get('outcomes', {})
    return data.get('interviews', outcomes.get('interview', 0) + outcomes.get('offer', 0))


def _fmt_headline(total: dict, week: dict) -> str:
    interviews = _interviews(total)
    pending = total.get('invites', {}).get('pending', 0)
    return (f"🎯 Собесы: всего {interviews} · за 7 дней {week.get('interviews', 0)} · "
            f"офферы {total.get('outcomes', {}).get('offer', 0)}"
            + (f" · ⏳ ждут подтверждения {pending}" if pending else ""))


def _fmt_no_reaction(data: dict, days: int) -> str:
    return (f"🧺 Без реакции (старше {days} дн.): TG {data.get('tg', 0)} "
            f"(без контакта {data.get('tg_no_contact', 0)}) · HH {data.get('hh', 0)} · "
            f"🔇 тишина после отклика {data.get('silence', 0)}")


def _local_day_bounds_utc(ctx: AppContext, day_offset: int = 0) -> tuple[str, str, str]:
    """(utc_start, utc_end, 'YYYY-MM-DD') для локального дня — делегирует в core.timeutils."""
    return local_day_bounds_utc(ctx.app.cfg, day_offset)


def _fmt_funnel(f: dict, *, show_rate: bool = False) -> str:
    tg, hh, o = f["tg"], f["hh"], f["outcomes"]
    habr, linkedin = f.get('habr', {}), f.get('linkedin', {})
    rate = (100 * f["replied"] / f["applied"]) if f["applied"] else 0
    by = f.get("applied_by", {})
    lines = [
        f"📥 TG: увидено {tg['seen']} → релевантно {tg['relevant']} "
        f"(отсев {tg['rejected']}, дубли {tg['duplicate']}, ошибки {tg['error']}), "
        f"не интересно {tg.get('declined', 0)}",
        f"🟥 HH: просмотрено {hh['scanned']} → мэтч {hh['matched']} "
        f"(ниже порога {hh['below']}) → откликов {hh['sent']} (+{hh['dry']} dry), "
        f"не интересно {hh.get('declined', 0)}, отложено {hh.get('deferred', 0)}",
        f"🟦 Хабр: увидено {habr.get('seen', 0)} → мэтч {habr.get('matched', 0)} → откликнулся {habr.get('applied', by.get('habr', 0))} · "
        f"LinkedIn: увидено {linkedin.get('seen', 0)} → мэтч {linkedin.get('matched', 0)} → откликнулся {linkedin.get('applied', by.get('linkedin', 0))}",
        f"🧮 Все источники: увидено {tg.get('relevant', 0) + hh.get('scanned', 0) + habr.get('seen', 0) + linkedin.get('seen', 0)} "
        f"→ мэтч {tg.get('relevant', 0) + hh.get('matched', 0) + habr.get('matched', 0) + linkedin.get('matched', 0)} "
        f"→ откликнулся {f.get('applied', 0)} → ответили {f.get('replied', 0)} → собес {_interviews(f)}",
        f"📨 Показано {f.get('shown', {}).get('total', 0)} → откликнулся {f['applied']} "
        f"(бот {by.get('bot', 0)} · руками {by.get('manual', 0)} · TG {by.get('tg', 0)} (руками {by.get('tg_manual', 0)}) · Хабр {by.get('habr', 0)} · LinkedIn {by.get('linkedin', 0)}) → "
        f"ответили {f['replied']}" + (f" ({rate:.0f}% response)" if show_rate else "")
        + f" → собес {_interviews(f)} → оффер {o.get('offer', 0)}",
        f"   отдельно: 👁 просмотрено {f.get('viewed', o.get('viewed', 0))} · ❌ отказы {f.get('rejects', o.get('reject', 0))}",
    ]
    if 'invites' in f:
        invites = f['invites']
        lines.append(f"   приглашения HH: ⏳ ждут подтверждения {invites.get('pending', 0)} · "
                     f"📋 анкеты {invites.get('form', 0)} · ❌ автоотбивки {invites.get('auto', 0)}")
    if f.get("errors"):
        lines.append(f"⚠️ ошибок: {f['errors']}")
    return "\n".join(lines)


# `tone` is historical (the tone step was removed in #195): old rows are still shown, after the current labels.
_VARIANT_LABELS = {'axes': 'три оси + манера (с 17.11)', 'axes_neutral': 'три оси, нейтральный тон (с 17.11)',
                   'manner': 'манера кандидата (прежние)', 'neutral': 'нейтральный тон (прежние)', 'tone': 'тон кандидата (старые)'}


def _fmt_letter_variants(stats: list[dict]) -> str:
    if not stats:
        return ""

    def sort_key(row):
        variant = row['variant']
        # Current labels first (axes, axes_neutral, then the earlier manner, neutral), then historical ones (tone, base/voice of the removed 50/50 test).
        return (0 if variant == 'axes' else 1 if variant == 'axes_neutral'
                else 2 if variant == 'manner' else 3 if variant == 'neutral'
                else 5 if variant is None else 4,
                variant or '')

    def percent(value, total):
        return f"{round(100 * value / total)}%" if total else "—"

    lines = ["✍️ Письма по вариантам (всё время):"]
    for row in sorted(stats, key=sort_key):
        sent, paired = row['sent'], row['with_pair']
        edited = (f"{row['edited']} ({percent(row['edited'], paired)} из {paired} с парой)"
                  if paired else "—")
        label = _VARIANT_LABELS.get(row['variant'], row['variant']) if row['variant'] is not None else "до разметки"
        lines.append(f"  {label}: отправлено {sent} · правил {edited} · "
                     f"ответили {row['replied']} ({percent(row['replied'], sent)}) · "
                     f"собес {row['interviews']} ({percent(row['interviews'], sent)})")
    sums = {key: sum(row[key] for row in stats) for key in
            ('edited_sent', 'edited_interviews', 'unedited_sent', 'unedited_interviews')}
    lines.append(f"  правленые vs неправленые: собес {sums['edited_interviews']}/{sums['edited_sent']} "
                 f"vs {sums['unedited_interviews']}/{sums['unedited_sent']}")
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
    total = db.funnel("0000", "9999", all_time=True)
    week_start, _, _ = _local_day_bounds_utc(ctx, -6)
    week = db.interviews_since(week_start, u)
    days = ctx.app.cfg.metrics.no_reaction_days
    parts = [f"📊 Метрики — версия {APP_VERSION}", _fmt_headline(total, week), "", f"Сегодня ({today}):",
             _fmt_funnel(db.funnel(s, u)), "", "По дням:"]
    for off in range(-6, 1):
        ss, uu, d = _local_day_bounds_utc(ctx, off)
        fd = db.funnel(ss, uu)
        parts.append(
            f"  {d}: TG {fd['tg']['relevant']}рел/{fd['tg']['seen']} · "
            f"HH {fd['hh']['matched']}м/{fd['hh']['sent']}откл · отв {fd['replied']}")
    parts += ["", "Всего за всё время:", _fmt_funnel(total, show_rate=True)]
    pings_today, pings_total = db.tg_ping_counts(s, u)
    parts += ["", f"📨 Авто-пинги рекрутёрам: сегодня {pings_today} · всего {pings_total}"]
    letters = _fmt_letter_variants(db.letter_variant_stats())
    if letters:
        parts += ["", letters]
    parts += ["",
              _fmt_no_reaction(db.no_reaction(no_reaction_cutoff(datetime.now(UTC), days),
                                             ctx.app.cfg.metrics.no_reaction_since), days)]
    vers = db.action_log_milestones(6)
    if vers:
        parts.append("\n🏷 Вехи версий/итераций:")
        parts += [f"  {v['ts'][:16]} — {v['detail']}" for v in vers]
    return "\n".join(parts)


async def setup(ctx: AppContext) -> None:
    dp = ctx.notifier.dp

    # Версия на старте -> в журнал: маркер итерации на таймлайне /metrics.
    try:
        if ctx.db.last_version_milestone() != APP_VERSION:
            ctx.db.log("core", "version", detail=APP_VERSION)
    except Exception:
        ctx.log.exception("[metrics] не удалось записать версию в action_log")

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
                             f"Исход потом — /responded {args[1]} reply|interview|offer|reject|viewed")
        else:
            await msg.answer(f"Не нашёл вакансию #{args[1]} в базе.")

    async def on_responded(msg: Message) -> None:
        args = (msg.text or "").split()
        if len(args) < 2:
            await msg.answer(
                "Формат: /responded <id> [reply|interview|offer|reject|viewed]\n"
                "id — vacancy_id HH, числовой id строки TG (из /metrics), "
                "habr:<id> для Хабра или li:<id> для LinkedIn (id — из ссылки вакансии).\n"
                "Без статуса = reply (пришёл ответ).")
            return
        vac_id = args[1]
        outcome = args[2].lower() if len(args) > 2 else "reply"
        if outcome not in _OUTCOMES:
            await msg.answer("Статус: reply / interview / offer / reject / viewed")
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
