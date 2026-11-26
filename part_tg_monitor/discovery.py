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
import random
import re
import time
from datetime import UTC, datetime, timedelta

from telethon.tl.types import Channel, InputPeerChannel, MessageEntityTextUrl

from core.background import background_sleep, call_with_timeout, mark_progress
from core.catalog import aggregator_streak, is_aggregator
from core.context import AppContext
from core.db import utcnow_iso
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from core.resolve_gate import (  # noqa: F401 — классификаторы переехали в гейт; реэкспорт для тестов
    _PERMANENT_CHANNEL_ERRORS,
    SRC_DISCOVERY,
    SRC_SIMILAR,
    ResolveDeferred,
    can_resolve,
    is_network_error,
    is_permanent_resolve_error,
    resolve_entity,
)
from core.scoring import gate_profiles
from core.text_match import TG_SERVICE_PATHS
from core.timeutils import local_day_start_utc
from part_tg_monitor import channel_value
from part_tg_monitor.channel_onboard import has_recent_generic_vacancy, normalize
from part_tg_monitor.channel_onboard_io import telethon_post_dict
from part_tg_monitor.filtering import generic_vacancy, union_keywords
from part_tg_monitor.screen_profile import discovery_directions, neutral_screen_profile

# Один прогон скрининга discovery за раз: фон-цикл и ручные триггеры (/new_channels, /similar, кнопки,
# добавление из ревью) не перемешивают батчи. Сами резолвы сериализует общий гейт core/resolve_gate (#7).
DISCOVERY_LOCK = asyncio.Lock()
SCREEN_RULES_VERSION = 3
_SCREEN_RULES_KEY = f"discovery_screen_rules_v{SCREEN_RULES_VERSION}_since"


def _screen_rules_since(db) -> str:
    since = db.get_meta(_SCREEN_RULES_KEY)
    if since is None:
        since = utcnow_iso()
        db.set_meta(_SCREEN_RULES_KEY, since)
    return since


def _screen_is_current(screened_at, since: str) -> bool:
    try:
        screened = datetime.fromisoformat(screened_at)
        cutoff = datetime.fromisoformat(since)
        return screened > cutoff
    except (TypeError, ValueError):
        return False

_RE_TME = re.compile(r"(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})", re.I)
# служебные пути t.me, которые не являются каналами
_SKIP = TG_SERVICE_PATHS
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


def _defer_cached_peer(ctx, username: str, error: Exception) -> dict:
    if isinstance(error, (ValueError, TypeError)) or type(error).__name__ in {
        "ChannelInvalidError", "ChannelPrivateError", "PeerIdInvalidError",
    }:
        ctx.db.update_candidate(username, channel_id=None, access_hash=None,
                                peer_rejected_at=utcnow_iso())
        ctx.log.warning("[discovery] %s cached peer rejected: %s", username, type(error).__name__)
    else:
        ctx.db.update_candidate(username, screened_at=utcnow_iso())
        ctx.log.warning("[discovery] %s cached peer deferred after %s", username, type(error).__name__)
    return {"username": username, "status": "candidate", "deferred": True}


async def screen_channel(ctx: AppContext, username: str, peer_row=None) -> dict:
    """Просветить канал: резолв -> посты -> фильтр -> relevance_rate. Пишет в БД."""
    f = ctx.app.cfg.tg_monitor.filter
    dcfg = ctx.app.cfg.discovery
    kw_profiles = gate_profiles(ctx)
    if not union_keywords(kw_profiles):
        # Нет ключей ни в одном профиле: судить канал нечем -> отложить ДО резолва
        # (класс B: не выносить «нерелевантен» по отсутствию данных; резолв не тратим).
        ctx.log.warning('[discovery] %s screening deferred: no profile filter_keywords', username)
        return {"username": username, "status": "candidate", "retry": True}
    profile = neutral_screen_profile(discovery_directions(ctx.app)) if ctx.textgen is not None else None
    if ctx.textgen is not None and profile is None:
        ctx.log.warning('[discovery] %s screening deferred: no profile direction', username)
        return {"username": username, "status": "candidate", "retry": True}
    client = ctx.tg_client
    cached = peer_row is not None
    try:
        ent = (InputPeerChannel(peer_row["channel_id"], peer_row["access_hash"])
               if cached else await resolve_entity(ctx, client, username, SRC_DISCOVERY))
    except ResolveDeferred as e:
        # Гейт отказал (общий бэкофф/суточный бюджет) — не вердикт: кандидат остаётся, батч стоп.
        ctx.log.info("[discovery] %s: резолв отложен гейтом (%s)", username, e.reason)
        return {"username": username, "status": "candidate", "retry": True, "gate": True}
    except Exception as e:
        secs = flood_seconds(e)
        if secs is not None:
            # Резолв юзернеймов упёрся в FloodWait — НЕ помечаем invalid (канал цел),
            # ставим общий бэкофф и выходим, чтобы не хаммерить резолв (продлевает флуд).
            set_flood_backoff(ctx, secs)
            ctx.log.warning("[discovery] скрининг на паузе: FloodWait %ss (резолв юзернеймов)", secs)
            return {"username": username, "status": "candidate", "flood": True}
        if cached:
            return _defer_cached_peer(ctx, username, e)
        if is_network_error(e):
            # Потеря сети/обрыв Telethon — не вина кандидата: не считаем, не трогаем, стоп батча.
            ctx.log.warning("[discovery] %s resolve paused: сетевой сбой %s", username,
                            type(e).__name__)
            return {"username": username, "status": "candidate", "retry": True, "network": True}
        if not is_permanent_resolve_error(e, username):
            # прочий transient («Request was unsuccessful»): не вердикт, но не вечно — каждый
            # повтор тратит дневной бюджет резолвов (#178, B96). Батч идёт дальше (deferred),
            # кандидат уходит в конец очереди (get_screen_candidates).
            fails = ctx.db.record_resolve_failure(username, type(e).__name__)
            if fails < dcfg.resolve_fail_limit:
                ctx.log.warning("[discovery] %s resolve deferred after %s (сбоев %d/%d)", username,
                                type(e).__name__, fails, dcfg.resolve_fail_limit)
                return {"username": username, "status": "candidate", "deferred": True}
            ctx.log.warning("[discovery] %s -> invalid: %d сбоев резолва без успеха между ними (%s)",
                            username, fails, type(e).__name__)
            ctx.db.update_candidate(username, status="invalid")
            return {"username": username, "status": "invalid",
                    "reason": f"{fails} сбоев резолва: {type(e).__name__}"}
        ctx.log.warning("[discovery] %s -> invalid: сбой резолва get_entity (%s): %s",
                        username, type(e).__name__, str(e)[:120])
        ctx.db.update_candidate(username, status="invalid")
        return {"username": username, "status": "invalid", "reason": str(e)[:80]}

    if not cached:
        ctx.db.reset_resolve_failures(username)   # успешный резолв обнуляет счётчик сбоев (#178)

    # только публичные каналы-вещатели
    if not cached and (not isinstance(ent, Channel) or not getattr(ent, "broadcast", False)):
        ctx.db.update_candidate(username, status="invalid")
        return {"username": username, "status": "invalid", "reason": "не канал"}

    title = (peer_row["title"] or "") if cached else (getattr(ent, "title", "") or "")
    subs = peer_row["subscribers"] if cached else getattr(ent, "participants_count", None)
    if subs is None:   # get_entity часто не отдаёт счётчик — тянем полную инфу
        try:
            from telethon.tl.functions.channels import GetFullChannelRequest
            timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
            full = await call_with_timeout(client(GetFullChannelRequest(ent)), timeout)
            subs = full.full_chat.participants_count
        except Exception as e:
            if isinstance(e, TimeoutError):
                ctx.log.warning("[discovery] %s subscriber lookup timed out", username)
                return {"username": username, "status": "candidate", "retry": True}
            secs = flood_seconds(e)
            if secs is not None:
                set_flood_backoff(ctx, secs)
                ctx.log.warning("[discovery] %s subscriber lookup paused: FloodWait %ss",
                                username, secs)
                return {"username": username, "status": "candidate", "flood": True}
            if cached:
                return _defer_cached_peer(ctx, username, e)
            subs = None

    try:
        timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
        msgs = await call_with_timeout(client.get_messages(ent, limit=dcfg.screen_posts), timeout)
    except Exception as e:
        secs = flood_seconds(e)
        if secs is not None:
            set_flood_backoff(ctx, secs)
            ctx.log.warning("[discovery] %s post scan paused: FloodWait %ss", username, secs)
            return {"username": username, "status": "candidate", "flood": True}
        if cached:
            return _defer_cached_peer(ctx, username, e)
        if type(e).__name__ not in _PERMANENT_CHANNEL_ERRORS:
            ctx.log.warning("[discovery] %s post scan deferred after %s", username,
                            type(e).__name__)
            return {"username": username, "status": "candidate", "retry": True}
        ctx.log.warning("[discovery] %s -> invalid: сбой get_messages (%s): %s",
                        username, type(e).__name__, str(e)[:120])
        ctx.db.update_candidate(username, title=title, subscribers=subs,
                                status="invalid")
        return {"username": username, "status": "invalid", "reason": str(e)[:80]}

    credentials = {}
    if not cached and getattr(ent, "id", None) is not None and getattr(ent, "access_hash", None) is not None:
        credentials = {"channel_id": ent.id, "access_hash": ent.access_hash, "peer_rejected_at": None}
    try:
        posts = [m.message for m in msgs if m and (m.message or "").strip()]
        onboard = ctx.app.cfg.onboard
        converted = [telethon_post_dict(m, username) for m in msgs if m]
        converted = [p for p in converted if p['text'].strip() or p['links'] or p['buttons']]
        streak = 0
        reject = False
        if normalize(username) not in onboard.aggregator_allow_channels:
            streak = aggregator_streak(converted, employer_hosts=onboard.aggregator_link_hosts)
            reject = is_aggregator(streak, min_streak_exclusive=onboard.aggregator_streak)
    except Exception as exc:
        ctx.log.warning("[discovery] %s aggregator screening deferred: %s", username, type(exc).__name__)
        return {"username": username, "status": "candidate", "retry": True}
    if reject:
        _screen_rules_since(ctx.db)
        ctx.db.update_candidate(username, title=title, subscribers=subs, screened_posts=len(posts),
                                relevant_posts=0, relevance_rate=0, value_score=0, tier="skip",
                                status="rejected", screened_at=utcnow_iso(), **credentials)
        ctx.db.log("discovery", "reject", target=username, result="aggregator", detail=f"streak={streak}")
        ctx.log.info("[discovery] %s rejected as aggregator: streak=%d", username, streak)
        return {"username": username, "status": "rejected", "reason": "aggregator", "tier": "skip",
                "aggregator_streak": streak, "title": title, "subscribers": subs}
    relevant = 0
    for text in posts:
        if not generic_vacancy(text, f, kw_profiles):
            continue
        if ctx.textgen is None:
            is_relevant = True
        else:
            try:
                is_relevant, _ = await asyncio.to_thread(
                    ctx.textgen.relevance, text, profile)
                if is_relevant is None:
                    raise ValueError("unknown relevance verdict")
            except Exception as exc:
                ctx.log.warning("[discovery] %s LLM screening deferred: %s", username, type(exc).__name__)
                return {"username": username, "status": "candidate", "retry": True}
        relevant += bool(is_relevant)
        if relevant >= dcfg.value_relevant_full:
            break

    screened = len(posts)
    rate = (relevant / screened) if screened else 0.0
    # Pool value depends on generic HR volume and channel size.
    domain_posts = channel_value.count_domain_posts(posts, dcfg.value_domain_keywords)
    vscore = channel_value.value_score(
        relevant_posts=relevant, screened_posts=screened, relevance_rate=rate,
        subscribers=subs, domain_posts=domain_posts, cfg=dcfg)
    tier = channel_value.classify_tier(vscore, subs, dcfg)
    _screen_rules_since(ctx.db)
    ctx.db.update_candidate(username, title=title, subscribers=subs,
                            screened_posts=screened, relevant_posts=relevant,
                            relevance_rate=round(rate, 3), value_score=vscore,
                            tier=tier, status="screened", screened_at=utcnow_iso(), **credentials)
    return {"username": username, "status": "screened", "title": title,
            "subscribers": subs, "screened": screened, "relevant": relevant,
            "rate": rate, "value_score": vscore, "tier": tier,
            "domain_posts": domain_posts}


def _ingest_recommendations(ctx: AppContext, res, monitored: set[str], seen_in: str) -> int:
    """Каналы из channels.getChannelRecommendations -> в кандидаты (source=similar).
    Общий инжест для harvest_similar (по всему пулу) и harvest_similar_from (от одного
    канала). monitored пополняется, чтобы не дублировать в одном проходе. -> +новых."""
    added = 0
    for chat in getattr(res, "chats", []) or []:
        uname = getattr(chat, "username", None)
        if not uname:
            continue
        u = uname.lower()
        if u in monitored and not ctx.db.candidate_exists(u):
            continue
        broadcast = getattr(chat, "broadcast", False) and not getattr(chat, "megagroup", False)
        if ctx.db.add_candidate(u, source="similar",
                                title=getattr(chat, "title", None),
                                subscribers=getattr(chat, "participants_count", None),
                                seen_in=seen_in, channel_id=getattr(chat, "id", None) if broadcast else None,
                                access_hash=getattr(chat, "access_hash", None) if broadcast else None):
            added += 1
            monitored.add(u)
    return added


def _similar_begin(ctx) -> bool:
    """Persist the start time so restarts and manual triggers respect the interval."""
    now = time.time()
    last = float(ctx.db.get_meta("similar_last_started") or 0)
    if (not getattr(ctx, "monitoring_active", True) or in_flood_backoff(ctx)
            or now - last < ctx.app.cfg.discovery.similar_every_hours * 3600):
        return False
    ctx.db.set_meta("similar_last_started", str(now))
    return True


def _similar_flood(ctx, seconds):
    count = min(int(ctx.db.get_meta("similar_flood_count") or 0) + 1, 8)
    ctx.db.set_meta("similar_flood_count", str(count))
    set_flood_backoff(ctx, max(seconds, 300 * 2 ** (count - 1)))

async def harvest_similar(ctx: AppContext, max_source: int | None = None) -> dict:
    """Collect a bounded, rotating batch, with durable interval and FloodWait."""
    import random

    from telethon.tl.functions.channels import GetChannelRecommendationsRequest

    if ctx.tg_client is None or not _similar_begin(ctx):
        return {"checked": 0, "added": 0, "skipped": True}
    channels = list(ctx.app.cfg.tg_monitor.channels)
    monitored = {c.lstrip("@").lower() for c in channels}
    cap = min(max_source if max_source is not None else ctx.app.cfg.discovery.similar_source_cap,
              ctx.app.cfg.discovery.similar_source_cap)
    offset = int(ctx.db.get_meta("similar_cursor") or 0) % max(len(channels), 1)
    sources = (channels[offset:] + channels[:offset])[:max(0, cap)]
    checked = added = 0
    for index, ch in enumerate(sources):
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            return {"checked": checked, "added": added, "skipped": True}
        try:
            ent = await resolve_entity(ctx, ctx.tg_client, ch, SRC_SIMILAR)
            if in_flood_backoff(ctx):
                return {"checked": checked, "added": added, "skipped": True}
            timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
            res = await call_with_timeout(ctx.tg_client(GetChannelRecommendationsRequest(channel=ent)), timeout)
        except ResolveDeferred as exc:
            ctx.log.info("[discovery] similar: резолв отложен гейтом (%s)", exc.reason)
            return {"checked": checked, "added": added, "skipped": True}
        except Exception as exc:
            secs = flood_seconds(exc)
            if secs is not None:
                _similar_flood(ctx, secs)
                ctx.log.warning("[discovery] similar halted at %s: FloodWait %ss", ch, secs)
                return {"checked": checked, "added": added, "flood": True}
            ctx.log.warning("[discovery] similar failed for %s: %s", ch, type(exc).__name__)
            return {"checked": checked, "added": added, "error": True}
        checked += 1
        added += _ingest_recommendations(ctx, res, monitored, ch)
        ctx.db.set_meta("similar_cursor", str((offset + index + 1) % max(len(channels), 1)))
        await asyncio.sleep(random.uniform(1.0, 2.5))
    ctx.db.set_meta("similar_flood_count", "0")
    return {"checked": checked, "added": added}


async def harvest_similar_from(ctx: AppContext, channel: str) -> int | None:
    """Collect recommendations for a newly added channel, respecting FloodWait."""
    import random

    from telethon.tl.functions.channels import GetChannelRecommendationsRequest

    if ctx.tg_client is None or in_flood_backoff(ctx):
        return None
    monitored = {c.lstrip("@").lower() for c in ctx.app.cfg.tg_monitor.channels}
    try:
        ent = await resolve_entity(ctx, ctx.tg_client, channel, SRC_SIMILAR)
        if in_flood_backoff(ctx):
            return None
        timeout = ctx.app.cfg.tg_monitor.call_timeout_seconds
        res = await call_with_timeout(ctx.tg_client(GetChannelRecommendationsRequest(channel=ent)), timeout)
    except ResolveDeferred as exc:
        ctx.log.info("[discovery] similar_from %s: резолв отложен гейтом (%s)", channel, exc.reason)
        return None
    except Exception as exc:
        secs = flood_seconds(exc)
        if secs is not None:
            _similar_flood(ctx, secs)
            ctx.log.warning("[discovery] similar_from %s: FloodWait %ss", channel, secs)
        else:
            ctx.log.warning("[discovery] similar_from %s: %s", channel, type(exc).__name__)
        return None
    ctx.db.set_meta("similar_flood_count", "0")
    added = _ingest_recommendations(ctx, res, monitored, channel)
    await asyncio.sleep(random.uniform(1.0, 2.5))
    return added

async def screen_candidates(ctx: AppContext, limit: int | None = None) -> list[dict]:
    """Просветить кандидатов в пределах общего дневного бюджета резолвов."""
    import random
    dcfg = ctx.app.cfg.discovery
    lo, hi = dcfg.screen_delay_seconds
    # Во время FloodWait резолв юзернеймов не делаем — только продлевает флуд.
    if in_flood_backoff(ctx):
        return []
    if not union_keywords(gate_profiles(ctx)):
        # без ключей профилей скрининг отложен целиком: не резервируем резолвы впустую
        ctx.log.warning('[discovery] screening skipped: no profile filter_keywords')
        return []
    if getattr(ctx, 'textgen', None) is not None and neutral_screen_profile(discovery_directions(ctx.app)) is None:
        ctx.log.warning('[discovery] screening skipped: no profile direction')
        return []
    resolve_limit = dcfg.max_candidates if limit is None else max(0, limit)
    hash_limit = max(0, dcfg.screen_hashed_per_tick)
    rows = ctx.db.get_screen_candidates(hash_limit, resolve_limit)
    day_start = local_day_start_utc(ctx.app.cfg)
    results = []
    gate_logged = False
    for row in rows:
        if not ctx.monitoring_active:
            break
        hashed = row["channel_id"] is not None and row["access_hash"] is not None
        if hashed:
            res = await screen_channel(ctx, row["username"], row)
        else:
            if not can_resolve(ctx, SRC_DISCOVERY):
                # Гейт откажет (общий бюджет): без сети и без траты под-бюджета; кандидаты с peer (выше) идут как раньше.
                if not gate_logged:
                    ctx.log.info("[discovery] общий бюджет резолвов исчерпан — скрининг по юзернейму отложен")
                    gate_logged = True
                continue
            reserved, used = ctx.db.reserve_discovery_screen_resolve(
                day_start, dcfg.screen_resolve_daily_cap, row["username"])
            if not reserved:
                ctx.log.info("[discovery] дневной бюджет скрининга исчерпан: %d/%d резолвов",
                             used, dcfg.screen_resolve_daily_cap)
                break
            res = await screen_channel(ctx, row["username"])
            if res.get("gate"):
                ctx.db.release_discovery_screen_resolve(row["username"])   # отказ гейта до сети — под-бюджет не тратим
        if res.get("flood") or res.get("retry"):   # упёрлись в FloodWait — стоп батч, не хаммерим резолв
            break
        if res.get("deferred"):
            continue
        results.append(res)
        await asyncio.sleep(random.uniform(lo, hi))   # не долбим Telethon
    return results


def auto_tier_candidates(ctx: AppContext) -> list:
    """Кандидаты тира 'auto' (точно годные → авто-добавление), лучшие по ценности первыми."""
    return ctx.db.get_candidates_by_tier("auto")


def review_candidates(ctx: AppContext) -> list:
    """Кандидаты тира 'review' (на грани → очередь ручного ревью, pull-дайджест)."""
    return ctx.db.get_candidates_by_tier("review")


def backfill_tiers(ctx: AppContext) -> int:
    """Одноразово: проставить value_score+tier уже просвеченным до v2 каналам (tier IS NULL).
    Чистая переоценка по сохранённым метрикам (домен-сигнал — из названия, постов уже нет);
    БЕЗ резолвов/сети. -> сколько строк переоценено."""
    dcfg = ctx.app.cfg.discovery
    rows = ctx.db.discovery_untyped_screened()
    for r in rows:
        dp = channel_value.count_domain_posts([r["title"] or ""], dcfg.value_domain_keywords)
        vs = channel_value.value_score(
            relevant_posts=r["relevant_posts"] or 0, screened_posts=r["screened_posts"] or 0,
            relevance_rate=r["relevance_rate"] or 0.0, subscribers=r["subscribers"],
            domain_posts=dp, cfg=dcfg)
        ctx.db.update_candidate(r["username"], value_score=vs,
                                tier=channel_value.classify_tier(vs, r["subscribers"], dcfg))
    return len(rows)


async def add_auto_tier(ctx: AppContext, limit: int = 1) -> int:
    """Авто-добавить до `limit` каналов тира 'auto' (лучшие по ценности), ПО ОДНОМУ
    с паузой + FloodWait-бэкоффом. subscribe/join — самое бан-чувствительное место,
    поэтому задержка между подписками критична. -> сколько добавлено."""
    import random
    dcfg = ctx.app.cfg.discovery
    if ctx.tg_add_channel is None or limit <= 0:
        return 0
    rules_since = _screen_rules_since(ctx.db)
    lo, hi = dcfg.auto_add_delay_seconds
    added = tried = 0
    max_tries = limit + 3   # терпим пару неудачных подписок (приват/удалён), но не churn-им весь список
    for r in auto_tier_candidates(ctx):
        if added >= limit or tried >= max_tries or not ctx.monitoring_active:
            break
        if in_flood_backoff(ctx):   # Telegram просил ждать — не подписываемся
            break
        if not _screen_is_current(r["screened_at"], rules_since):
            ctx.db.update_candidate(r["username"], status="candidate", tier=None)
            continue
        if dcfg.auto_daily_cap:      # дневной лимит авто-добавлений (0 = без лимита)
            start = local_day_start_utc(ctx.app.cfg)
            added_today = ctx.db.discovery_auto_add_count_since(start)
            if added_today >= dcfg.auto_daily_cap:
                break
        if tried:   # пауза ПЕРЕД каждой подпиской кроме первой — независимо от исхода прошлой
            await asyncio.sleep(random.uniform(lo, hi))   # join бан-чувствителен (анти-флуд)
        tried += 1
        try:
            ok = await ctx.tg_add_channel(r["username"])
        except Exception:
            ctx.log.exception("[discovery] авто-добавление %s", r["username"])
            break
        if not ok:
            continue
        from core.config import append_extra_channel
        try:
            append_extra_channel(r["username"])
        except Exception:
            pass
        ctx.db.update_candidate(r["username"], status="added")
        ctx.db.log("discovery", "auto_add", target=r["username"], result="ok")
        added += 1
        rate = int((r["relevance_rate"] or 0) * 100)
        score = int(r["value_score"] or 0)
        await ctx.notifier.send(
            f"➕ Авто-добавил @{r['username']} в пул (ценность {score}/100, "
            f"релевантность {rate}%, {r['relevant_posts']} вакансий по профилю). /autodiscover — выкл.")
        await harvest_similar_from(ctx, r["username"])   # растущая сеть: похожие от нового канала
    return added


async def prune_stale_channels(ctx: AppContext) -> dict:
    """Убрать из пула каналы без вакансий по профилю дольше prune_days (продан/сменил тему/затих).
    Защита от ложного удаления: канал должен наблюдаться дольше порога (есть посты
    старше cutoff). Удаляет через ctx.tg_remove_channel (отписка + removed_channels.txt)."""
    dcfg = ctx.app.cfg.discovery
    if not dcfg.prune_enabled or ctx.tg_remove_channel is None:
        return {"pruned": 0}
    kw_profiles = gate_profiles(ctx)
    if not union_keywords(kw_profiles):
        # Без ключей профилей «нет вакансий» не отличить от «нечем проверить» -> не прунить.
        ctx.log.warning('[discovery] prune skipped: no profile filter_keywords')
        return {"pruned": 0}
    cutoff = (datetime.now(UTC) - timedelta(days=dcfg.prune_days)).isoformat()
    recent = {}
    for source, posts in ctx.db.tg_recent_texts_by_source(cutoff).items():
        recent.setdefault(normalize(source), []).extend(posts)
    cutoff_dt = datetime.fromisoformat(cutoff)
    to_prune: list[str] = []
    for ch in list(ctx.app.cfg.tg_monitor.channels):
        src = "@" + ch.lstrip("@")
        first, last_rel = ctx.db.tg_channel_activity(src)
        if first is None or first > cutoff:
            continue   # нет данных или наблюдаем меньше порога — рано судить
        ref = last_rel or first
        if (ref < cutoff and not has_recent_generic_vacancy(
                recent.get(normalize(src), ()), cutoff_dt, ctx.app.cfg.tg_monitor.filter,
                kw_profiles)):   # последний релевантный (или вообще первый пост) старше порога
            to_prune.append(ch.lstrip("@"))
    pruned = 0
    for i, u in enumerate(to_prune):
        if not ctx.monitoring_active or in_flood_backoff(ctx):
            break
        try:
            await ctx.tg_remove_channel(u)
            pruned += 1
            ctx.db.log("discovery", "prune", target="@" + u, result="ok")
            weeks = dcfg.prune_days / 7
            await ctx.notifier.send(
                f"➖ Убрал @{u} из пула — нет вакансий по профилю ≥{weeks:.1f} нед "
                f"(вероятно продан/сменил тему или затих). Вернуть — убери из "
                f"data/removed_channels.txt.")
        except Exception:
            ctx.log.exception("[discovery] пруннинг %s", u)
        if i + 1 < len(to_prune) and not in_flood_backoff(ctx):
            await asyncio.sleep(random.uniform(*dcfg.auto_add_delay_seconds))
    return {"pruned": pruned}


async def discovery_loop(ctx: AppContext) -> None:
    """Фоновое авторасширение + пруннинг: периодически собирает похожие каналы,
    просвечивает кандидатов, САМ добавляет годные и убирает протухшие — тихо, без аппрувов."""
    await background_sleep(ctx, "discovery", 150, "стартовая пауза")
    try:   # одноразовый тиринг ранее просвеченных (до v2) каналов — чистая переоценка, без резолвов
        n = backfill_tiers(ctx)
        if n:
            ctx.log.info("[discovery] тир проставлен %d ранее просвеченным каналам", n)
    except Exception:
        ctx.log.exception("[discovery] backfill_tiers")
    last_harvest = 0.0
    last_prune = time.monotonic()   # не пруннить сразу на старте
    while True:
        dcfg = ctx.app.cfg.discovery
        reason = "интервал между циклами"
        try:
            mark_progress(ctx, "discovery", "проверка условий")
            if dcfg.auto_enabled and ctx.monitoring_active and ctx.tg_client is not None:
                mark_progress(ctx, "discovery", "ожидание Discovery-lock")
                async with DISCOVERY_LOCK:   # не пересекаться с ручными триггерами (анти-флуд)
                    now = time.monotonic()
                    if not in_flood_backoff(ctx) and now - last_harvest > dcfg.similar_every_hours * 3600:
                        try:
                            mark_progress(ctx, "discovery", "сбор похожих каналов")
                            res = await harvest_similar(ctx)
                            if not res.get("skipped") and not res.get("flood") and not res.get("error"):
                                ctx.log.info("[discovery] похожие: +%d кандидатов", res["added"])
                        except Exception as exc:
                            mark_progress(ctx, "discovery", "ошибка сбора похожих", error=type(exc).__name__)
                            ctx.log.exception("[discovery] harvest_similar в цикле")
                        last_harvest = now
                    mark_progress(ctx, "discovery", "скрининг кандидатов")
                    await screen_candidates(ctx, limit=dcfg.screen_per_tick)   # пачку за тик
                    mark_progress(ctx, "discovery", "добавление готовых каналов")
                    await add_auto_tier(ctx, 1)   # один лучший тира 'auto' (по одному + пауза)
                    if now - last_prune > dcfg.prune_every_hours * 3600:
                        try:
                            mark_progress(ctx, "discovery", "проверка неактивных каналов")
                            pr = await prune_stale_channels(ctx)
                            if pr["pruned"]:
                                ctx.log.info("[discovery] пруннинг: убрано %d", pr["pruned"])
                        except Exception as exc:
                            mark_progress(ctx, "discovery", "ошибка пруннинга", error=type(exc).__name__)
                            ctx.log.exception("[discovery] prune в цикле")
                        last_prune = now
                if in_flood_backoff(ctx):
                    reason = "FloodWait-бэкофф"
                elif ctx.db.discovery_screen_resolves_since(local_day_start_utc(ctx.app.cfg)) >= dcfg.screen_resolve_daily_cap:
                    reason = "бюджет скрининга исчерпан"
            else:
                reason = "выключен / мониторинг на паузе / нет TG-клиента"
        except Exception as exc:
            mark_progress(ctx, "discovery", "ошибка цикла", error=type(exc).__name__)
            reason = "пауза после ошибки"
            ctx.log.exception("[discovery] фоновый цикл")
        await background_sleep(ctx, "discovery", max(1, ctx.app.cfg.discovery.auto_interval_min) * 60, reason)
