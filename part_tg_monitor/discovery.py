"""Discovery — авторасширение пула каналов.

harvest_*  — снежный ком: собираем потенциальные каналы-источники из потока,
             который и так читаем (t.me-ссылки, @упоминания, источник форварда).
screen_*   — скрининг кандидата: резолвим канал, тянем последние посты, прогоняем
             через наш фильтр (ключи+формат -> LLM) и считаем долю релевантных.

Всё работает на уже авторизованном Telethon-клиенте (ctx.tg_client), без подписки
на кандидатов (публичные каналы читаются и так).
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timedelta, timezone

from telethon.tl.types import Channel, MessageEntityTextUrl

from core.context import AppContext
from core.db import utcnow_iso
from part_tg_monitor.filtering import has_relocation, keyword_match, work_format

_RE_TME = re.compile(r"(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})", re.I)
# служебные пути t.me, которые не являются каналами
_SKIP = {"joinchat", "s", "share", "addstickers", "addemoji", "proxy", "socks",
         "iv", "c", "bg", "setlanguage", "addlist", "list", "boost", "m"}


def harvest_usernames(msg) -> set[str]:
    """Потенциальные каналы из сообщения -> set username (нижний регистр).

    Берём только надёжные сигналы «поделились каналом»: t.me-ссылки (явные и
    скрытые) и источник форварда. Голые @упоминания НЕ берём — это в основном
    контакты рекрутеров (шум), скрининг их всё равно отсеет как «не канал».
    """
    found: set[str] = set()
    text = msg.message or ""
    for m in _RE_TME.finditer(text):
        found.add(m.group(1).lower())
    for ent in (getattr(msg, "entities", None) or []):
        if isinstance(ent, MessageEntityTextUrl) and ent.url:
            mm = _RE_TME.search(ent.url)
            if mm:
                found.add(mm.group(1).lower())
    # источник форварда (сильный сигнал: пост пришёл из другого канала)
    try:
        fwd = msg.forward
        chat = getattr(fwd, "chat", None) if fwd is not None else None
        uname = getattr(chat, "username", None) if chat is not None else None
        if uname:
            found.add(uname.lower())
    except Exception:
        pass
    # отсекаем служебные пути, инвайты (+) и ботов (username оканчивается на bot)
    return {u for u in found
            if u not in _SKIP and not u.startswith("+") and not u.endswith("bot")}


def harvest(ctx: AppContext, msg, monitored: set[str], seen_in: str) -> None:
    """Снежный ком: новые каналы из сообщения -> в кандидаты (source=snowball)."""
    for u in harvest_usernames(msg):
        if u in monitored or ctx.db.candidate_exists(u):
            continue
        ctx.db.add_candidate(u, source="snowball", seen_in=seen_in)


async def screen_channel(ctx: AppContext, username: str) -> dict:
    """Просветить канал: резолв -> посты -> фильтр -> relevance_rate. Пишет в БД."""
    f = ctx.app.cfg.tg_monitor.filter
    dcfg = ctx.app.cfg.discovery
    client = ctx.tg_client
    try:
        ent = await client.get_entity(username)
    except Exception as e:
        secs = getattr(e, "seconds", None)
        if type(e).__name__ == "FloodWaitError" or secs:
            # Резолв юзернеймов упёрся в FloodWait — НЕ помечаем invalid (канал цел),
            # ставим общий бэкофф и выходим, чтобы не хаммерить резолв (продлевает флуд).
            ctx.tg_flood_until = time.monotonic() + (secs or 300) + 30
            ctx.log.warning("[discovery] скрининг на паузе: FloodWait %ss (резолв юзернеймов)", secs)
            return {"username": username, "status": "candidate", "flood": True}
        ctx.log.warning("[discovery] %s -> invalid: сбой резолва get_entity (%s): %s",
                        username, type(e).__name__, str(e)[:120])
        ctx.db.update_candidate(username, status="invalid")
        return {"username": username, "status": "invalid", "reason": str(e)[:80]}

    # только публичные каналы-вещатели
    if not isinstance(ent, Channel) or not getattr(ent, "broadcast", False):
        ctx.db.update_candidate(username, status="invalid")
        return {"username": username, "status": "invalid", "reason": "не канал"}

    title = getattr(ent, "title", "") or ""
    subs = getattr(ent, "participants_count", None)
    if subs is None:   # get_entity часто не отдаёт счётчик — тянем полную инфу
        try:
            from telethon.tl.functions.channels import GetFullChannelRequest
            full = await client(GetFullChannelRequest(ent))
            subs = full.full_chat.participants_count
        except Exception:
            subs = None

    try:
        msgs = await client.get_messages(ent, limit=dcfg.screen_posts)
    except Exception as e:
        ctx.log.warning("[discovery] %s -> invalid: сбой get_messages (%s): %s",
                        username, type(e).__name__, str(e)[:120])
        ctx.db.update_candidate(username, title=title, subscribers=subs,
                                status="invalid")
        return {"username": username, "status": "invalid", "reason": str(e)[:80]}

    posts = [m.message for m in msgs if m and (m.message or "").strip()]
    relevant = 0
    for text in posts:
        decision, matched, _ = keyword_match(text, f.keywords, f.stop_words)
        if decision != "pass" or not matched:
            continue
        if f.require_remote and work_format(text) == "onsite" and not has_relocation(text):
            continue
        if ctx.textgen is not None:
            try:
                rel, _ = await asyncio.to_thread(ctx.textgen.relevance, text, ctx.app.profile)
                if rel:
                    relevant += 1
            except Exception:
                relevant += 1   # LLM недоступен — засчитываем прошедшего по ключам
        else:
            relevant += 1

    screened = len(posts)
    rate = (relevant / screened) if screened else 0.0
    ctx.db.update_candidate(username, title=title, subscribers=subs,
                            screened_posts=screened, relevant_posts=relevant,
                            relevance_rate=round(rate, 3), status="screened",
                            screened_at=utcnow_iso())
    return {"username": username, "status": "screened", "title": title,
            "subscribers": subs, "screened": screened, "relevant": relevant,
            "rate": rate}


async def harvest_similar(ctx: AppContext, max_source: int | None = None) -> dict:
    """«Похожие каналы» Telegram (channels.getChannelRecommendations) из наших каналов
    -> в кандидаты (source=similar). Точнее снежного кома: рекомендатель Telegram
    группирует каналы по теме, поэтому из HR-канала приходят другие HR-каналы."""
    import random

    from telethon.tl.functions.channels import GetChannelRecommendationsRequest

    client = ctx.tg_client
    cfg = ctx.app.cfg.tg_monitor
    monitored = {c.lstrip("@").lower() for c in cfg.channels}
    sources = cfg.channels[:max_source] if max_source else list(cfg.channels)
    checked = added = 0
    for ch in sources:
        if not ctx.monitoring_active:
            break
        try:
            ent = await client.get_entity(ch)
            res = await client(GetChannelRecommendationsRequest(channel=ent))
        except Exception as e:
            ctx.log.debug("[discovery] similar %s: %s", ch, e)
            await asyncio.sleep(random.uniform(1.0, 2.5))
            continue
        checked += 1
        for chat in getattr(res, "chats", []) or []:
            uname = getattr(chat, "username", None)
            if not uname:
                continue
            u = uname.lower()
            if u in monitored or ctx.db.candidate_exists(u):
                continue
            if ctx.db.add_candidate(u, source="similar",
                                    title=getattr(chat, "title", None),
                                    subscribers=getattr(chat, "participants_count", None),
                                    seen_in=ch):
                added += 1
                monitored.add(u)   # не дублировать в этом же проходе
        await asyncio.sleep(random.uniform(1.0, 2.5))   # анти-флуд
    return {"checked": checked, "added": added}


async def screen_candidates(ctx: AppContext, limit: int | None = None) -> list[dict]:
    """Просветить непросмотренных кандидатов (status=candidate), с паузами."""
    import random
    dcfg = ctx.app.cfg.discovery
    lo, hi = dcfg.screen_delay_seconds
    # Во время FloodWait резолв юзернеймов не делаем — только продлевает флуд.
    if getattr(ctx, "tg_flood_until", 0.0) and time.monotonic() < ctx.tg_flood_until:
        return []
    rows = ctx.db.get_candidates(status="candidate", limit=limit or dcfg.max_candidates)
    results = []
    for row in rows:
        if not ctx.monitoring_active:
            break
        res = await screen_channel(ctx, row["username"])
        if res.get("flood"):   # упёрлись в FloodWait — стоп батч, не хаммерим резолв
            break
        results.append(res)
        await asyncio.sleep(random.uniform(lo, hi))   # не долбим Telethon
    return results


def _is_good(r, dcfg) -> bool:
    return (((r["relevance_rate"] or 0) >= dcfg.min_relevance_rate
             or (r["relevant_posts"] or 0) >= dcfg.min_relevant_posts)
            and (r["subscribers"] is None or r["subscribers"] >= dcfg.min_subscribers))


async def _auto_add_one(ctx: AppContext) -> None:
    """Авто-добавить ОДИН лучший годный канал. Анти-флуд: не чаще одного за тик
    (интервал между подписками) + бэкофф, если Telegram прислал FloodWait."""
    dcfg = ctx.app.cfg.discovery
    if ctx.tg_add_channel is None:
        return
    # Бэкофф: пока Telegram просил ждать (FloodWait) — не подписываемся.
    if getattr(ctx, "tg_flood_until", 0.0) and time.monotonic() < ctx.tg_flood_until:
        return
    # Дневной лимит (0 = без лимита).
    if dcfg.auto_daily_cap:
        try:
            tz = __import__("zoneinfo").ZoneInfo(ctx.app.cfg.general.timezone)
        except Exception:
            tz = timezone.utc
        start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0) \
            .astimezone(timezone.utc).isoformat()
        added_today = ctx.db.conn.execute(
            "SELECT COUNT(*) AS c FROM action_log WHERE module='discovery' "
            "AND action='auto_add' AND ts>=?", (start,)).fetchone()["c"]
        if added_today >= dcfg.auto_daily_cap:
            return
    top = [r for r in ctx.db.get_candidates(status="screened") if _is_good(r, dcfg)]
    if not top:
        return
    r = top[0]   # get_candidates сортирует по relevance_rate desc
    try:
        ok = await ctx.tg_add_channel(r["username"])
    except Exception:
        ctx.log.exception("[discovery] авто-добавление %s", r["username"])
        return
    if ok:
        from core.config import append_extra_channel
        try:
            append_extra_channel(r["username"])
        except Exception:
            pass
        ctx.db.update_candidate(r["username"], status="added")
        ctx.db.log("discovery", "auto_add", target=r["username"], result="ok")
        rate = int((r["relevance_rate"] or 0) * 100)
        await ctx.notifier.send(
            f"➕ Авто-добавил канал @{r['username']} в пул "
            f"(релевантность {rate}%, {r['relevant_posts']} HR-постов). "
            f"/autodiscover — выключить.")


async def prune_stale_channels(ctx: AppContext) -> dict:
    """Убрать из пула каналы без HR-постов дольше prune_days (продан/сменил тему/затих).
    Защита от ложного удаления: канал должен наблюдаться дольше порога (есть посты
    старше cutoff). Удаляет через ctx.tg_remove_channel (отписка + removed_channels.txt)."""
    dcfg = ctx.app.cfg.discovery
    if not dcfg.prune_enabled or ctx.tg_remove_channel is None:
        return {"pruned": 0}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=dcfg.prune_days)).isoformat()
    to_prune: list[str] = []
    for ch in list(ctx.app.cfg.tg_monitor.channels):
        src = "@" + ch.lstrip("@")
        first = ctx.db.conn.execute(
            "SELECT MIN(created_at) m FROM tg_vacancies WHERE source_channel=?",
            (src,)).fetchone()["m"]
        if first is None or first > cutoff:
            continue   # нет данных или наблюдаем меньше порога — рано судить
        last_rel = ctx.db.conn.execute(
            "SELECT MAX(created_at) m FROM tg_vacancies WHERE source_channel=? "
            "AND (relevance='relevant' OR status='digested')", (src,)).fetchone()["m"]
        ref = last_rel or first
        if ref < cutoff:   # последний релевантный (или вообще первый пост) старше порога
            to_prune.append(ch.lstrip("@"))
    for u in to_prune:
        if not ctx.monitoring_active:
            break
        try:
            await ctx.tg_remove_channel(u)
            ctx.db.log("discovery", "prune", target="@" + u, result="ok")
            weeks = dcfg.prune_days / 7
            await ctx.notifier.send(
                f"➖ Убрал @{u} из пула — нет HR-постов ≥{weeks:.1f} нед "
                f"(вероятно продан/сменил тему или затих). Вернуть — убери из "
                f"data/removed_channels.txt.")
        except Exception:
            ctx.log.exception("[discovery] пруннинг %s", u)
    return {"pruned": len(to_prune)}


async def discovery_loop(ctx: AppContext) -> None:
    """Фоновое авторасширение + пруннинг: периодически собирает похожие каналы,
    просвечивает кандидатов, САМ добавляет годные и убирает протухшие — тихо, без аппрувов."""
    await asyncio.sleep(150)   # дать старту/бэкфиллу
    last_harvest = 0.0
    last_prune = time.monotonic()   # не пруннить сразу на старте
    while True:
        dcfg = ctx.app.cfg.discovery
        try:
            if dcfg.auto_enabled and ctx.monitoring_active and ctx.tg_client is not None:
                now = time.monotonic()
                if now - last_harvest > dcfg.similar_every_hours * 3600:
                    try:
                        res = await harvest_similar(ctx)
                        ctx.log.info("[discovery] похожие: +%d кандидатов", res.get("added", 0))
                    except Exception:
                        ctx.log.exception("[discovery] harvest_similar в цикле")
                    last_harvest = now
                await screen_candidates(ctx, limit=dcfg.screen_per_tick)   # просветить пачку за тик
                await _auto_add_one(ctx)
                if now - last_prune > dcfg.prune_every_hours * 3600:
                    try:
                        pr = await prune_stale_channels(ctx)
                        if pr["pruned"]:
                            ctx.log.info("[discovery] пруннинг: убрано %d", pr["pruned"])
                    except Exception:
                        ctx.log.exception("[discovery] prune в цикле")
                    last_prune = now
        except Exception:
            ctx.log.exception("[discovery] фоновый цикл")
        await asyncio.sleep(max(1, ctx.app.cfg.discovery.auto_interval_min) * 60)
