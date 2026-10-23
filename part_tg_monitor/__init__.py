"""ЧАСТЬ 1 — Telegram-мониторинг без аутрича (нулевой риск).

Telethon под user-аккаунтом слушает каналы из config.tg_monitor.channels,
прогоняет каждое новое сообщение через двухступенчатый фильтр
(ключевые слова -> опционально LLM), релевантное пересылает в digest_chat
и пишет в tg_vacancies (дедуп по source_channel + message_id).

Логин делается один раз отдельным скриптом:  python -m part_tg_monitor.login
(создаёт файл сессии). Здесь используется уже готовая сессия.
"""
from __future__ import annotations

import asyncio

from telethon import TelegramClient, events
from telethon.tl.types import MessageEntityTextUrl

from core.config import TG_SESSION_PATH
from core.context import AppContext
from part_tg_monitor.filtering import (
    classify_apply,
    extract_contact,
    has_relocation,
    keyword_match,
    work_format,
)

_client: TelegramClient | None = None  # держим ссылку, чтобы не собрал GC


async def setup(ctx: AppContext) -> None:
    cfg = ctx.app.cfg.tg_monitor
    s = ctx.app.settings

    if not s.tg_api_id or not s.tg_api_hash:
        ctx.log.warning("[part_tg_monitor] TG_API_ID/TG_API_HASH не заданы — мониторинг выключен")
        return
    if not cfg.channels:
        ctx.log.warning("[part_tg_monitor] список каналов пуст (config.tg_monitor.channels)")
        return

    client = TelegramClient(str(TG_SESSION_PATH), s.tg_api_id, s.tg_api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        ctx.log.warning(
            "[part_tg_monitor] Telethon не авторизован. Выполни один раз: "
            "python -m part_tg_monitor.login"
        )
        await client.disconnect()
        return

    digest = await _resolve(client, cfg.digest_chat, ctx) if cfg.digest_chat else None
    if digest is None:
        ctx.log.warning("[part_tg_monitor] дайджест-чат не настроен/не резолвится — "
                        "релевантные вакансии не будут пересылаться (только в БД)")

    entities = []
    for ch in cfg.channels:
        ent = await _resolve(client, ch, ctx)
        if ent is not None:
            entities.append(ent)
    if not entities:
        ctx.log.warning("[part_tg_monitor] не удалось резолвить ни одного канала — "
                        "проверь, что аккаунт подписан на них")
        await client.disconnect()
        return

    monitored = {c.lstrip("@").lower() for c in cfg.channels}
    handler = _make_handler(ctx, digest, monitored)
    entities_list = list(entities)   # изменяемый список (для горячего добавления)

    def _register() -> None:
        client.add_event_handler(handler, events.NewMessage(chats=entities_list))

    def _unregister() -> None:
        client.remove_event_handler(handler)

    _register()

    # /stop /resume — пауза/возобновление парсинга.
    ctx.tg_pause = _unregister
    ctx.tg_resume = _register

    # Горячее добавление канала (discovery): подписка + перерегистрация обработчика.
    async def add_channel(username: str) -> bool:
        uname = username.lstrip("@")
        # не возвращаем каналы, убранные пруннингом (removed_channels.txt)
        from core.config import REMOVED_CHANNELS_PATH
        if REMOVED_CHANNELS_PATH.exists():
            removed = {l.strip().lstrip("@").lower()
                       for l in REMOVED_CHANNELS_PATH.read_text(encoding="utf-8").splitlines()
                       if l.strip()}
            if uname.lower() in removed:
                return False
        ent = await _resolve(client, username, ctx)
        if ent is None:
            return False
        try:
            from telethon.tl.functions.channels import JoinChannelRequest
            await client(JoinChannelRequest(ent))
        except Exception as e:
            # Не глотаем молча: алертим, чтобы ты подписался руками (капчу/проверку на
            # бота мы не обходим). Канал всё равно добавляем в прослушку — как
            # подпишешься вручную, посты пойдут.
            name = type(e).__name__
            if name != "UserAlreadyParticipantError":
                secs = getattr(e, "seconds", None)
                if name == "FloodWaitError" and secs:
                    import time as _t
                    ctx.tg_flood_until = _t.monotonic() + secs + 30   # пауза авто-подписок
                why = (f"FloodWait {secs}s (слишком частые подписки) — авто-подписки на паузе"
                       if name == "FloodWaitError"
                       else f"{name} — возможна проверка на бота/капча или закрытый вход")
                try:
                    await ctx.notifier.send(
                        f"⚠️ @{uname}: не удалось подписаться автоматически: {why}.\n"
                        f"Подпишись вручную → t.me/{uname} (канал уже в прослушке).")
                except Exception:
                    pass
        entities_list.append(ent)
        _unregister()
        _register()
        monitored.add(uname.lower())
        # обновляем и список в конфиге, чтобы /status показывал верное число
        handle = "@" + uname
        if handle not in cfg.channels:
            cfg.channels.append(handle)
        return True

    ctx.tg_add_channel = add_channel

    # Убрать канал из пула (авто-пруннинг): снять с прослушки, исключить при старте, отписаться.
    async def remove_channel(username: str) -> bool:
        uname = username.lstrip("@").lower()
        entities_list[:] = [e for e in entities_list
                            if (getattr(e, "username", "") or "").lower() != uname]
        _unregister()
        _register()
        monitored.discard(uname)
        cfg.channels[:] = [c for c in cfg.channels if c.lstrip("@").lower() != uname]
        from core.config import add_removed_channel
        try:
            add_removed_channel(username)
        except Exception:
            pass
        try:   # отписаться — освобождаем подписку, меньше шума
            from telethon.tl.functions.channels import LeaveChannelRequest
            ent = await _resolve(client, username, ctx)
            if ent is not None:
                await client(LeaveChannelRequest(ent))
        except Exception:
            pass
        return True

    ctx.tg_remove_channel = remove_channel

    # /resume (и старт): переподключить клиента, если связь отвалилась (напр. после
    # сна компа), и досмотреть пропущенное за сутки.
    async def resume_backfill() -> None:
        try:
            if not client.is_connected():
                ctx.log.info("[part_tg_monitor] Telethon переподключается…")
                await client.connect()
        except Exception:
            ctx.log.exception("[part_tg_monitor] переподключение не удалось")
        await _backfill(ctx, client, digest, monitored, list(entities_list))
    ctx.tg_backfill = resume_backfill

    # Health-check: раз в N минут пингуем связь; мертва (напр. после сна компа) ->
    # переподключаемся и догоняем пропущенное, без ручного /resume.
    async def _health_check() -> None:
        if not ctx.monitoring_active:
            return
        try:
            if client.is_connected():
                await asyncio.wait_for(client.get_me(), timeout=15)
                return   # связь жива
        except Exception:
            pass
        try:
            ctx.log.warning("[part_tg_monitor] health-check: связь мертва — переподключаюсь")
            try:
                await client.disconnect()
            except Exception:
                pass
            await client.connect()
            if await client.is_user_authorized():
                await ctx.notifier.send("🔄 Связь Telegram восстановлена, догоняю пропущенное.")
                await resume_backfill()
        except Exception:
            ctx.log.exception("[part_tg_monitor] health-check reconnect не удался")
    ctx.scheduler.add_job(_health_check, "interval", minutes=3, id="tg_health")

    global _client
    _client = client
    ctx.tg_client = client
    ctx.log.info("[part_tg_monitor] слушаю %d канал(ов); вакансии -> в бота",
                 len(entities_list))

    # Костыль: при старте догнать посты за сутки — НО только если прошло ≥12ч с прошлого
    # бэкфилла (частые рестарты не гоняют проверку заново; /resume и reconnect — безусловны).
    if _hours_since_last_backfill(ctx) >= _BACKFILL_MIN_GAP_HOURS:
        asyncio.create_task(resume_backfill())
    else:
        ctx.log.info("[part_tg_monitor] бэкфилл при старте пропущен (<%dч с прошлого)",
                     _BACKFILL_MIN_GAP_HOURS)

    # Фоновое авторасширение пула каналов (похожие -> скрининг -> авто-добавление, тихо).
    from part_tg_monitor.discovery import discovery_loop
    asyncio.create_task(discovery_loop(ctx))


# --------------------------- обработка сообщений ---------------------------
def _make_handler(ctx: AppContext, digest, monitored: set[str]):
    async def handler(event) -> None:
        try:
            msg = event.message
            if not (msg.message or "").strip():
                return
            chat = await event.get_chat()
            await _process_message(ctx, event.client, digest, monitored, chat, msg)
        except Exception:
            ctx.log.exception("[part_tg_monitor] ошибка обработки сообщения")

    return handler


async def _process_message(ctx: AppContext, client, digest, monitored: set[str],
                           chat, msg, *, backfill: bool = False) -> bool:
    """Обработать одно сообщение: фильтр -> запись в БД -> пересылка в дайджест.
    Общий путь для live-обработчика и бэкфилла. Возвращает True, если переслано."""
    text = msg.message or ""
    if not text.strip():
        return False
    source = _chat_key(chat)
    mid = msg.id

    # снежный ком: собрать упомянутые/форварднутые каналы в кандидаты (только live)
    if not backfill:
        dcfg = ctx.app.cfg.discovery
        if dcfg.enabled and dcfg.snowball:
            try:
                from part_tg_monitor.discovery import harvest
                harvest(ctx, msg, monitored, source)
            except Exception:
                ctx.log.exception("[discovery] ошибка харвестинга")

    if ctx.db.tg_seen(source, mid):
        return False

    relevance, matched, reason = await _classify(ctx, text)
    contact = extract_contact(text)
    # ссылки отклика бывают спрятаны за гиперссылкой (entities), не в тексте
    apply_text = text
    hidden = _entity_urls(msg)
    if hidden:
        apply_text = text + "\n" + "\n".join(hidden)
    apply_method, apply_url = classify_apply(apply_text, contact)
    vac_id = ctx.db.add_tg_vacancy(
        source, mid, text, matched_keywords=matched,
        relevance=relevance, recruiter_contact=contact,
        apply_method=apply_method, apply_url=apply_url, status="new",
    )
    ctx.db.log("tg_monitor", "backfill" if backfill else "ingest",
               target=f"{source}/{mid}", result=relevance,
               detail=(reason or matched or "")[:500])

    if relevance in ("relevant", "maybe"):
        # дедуп по содержимому: тот же пост из другого канала уже пересылали
        from core.db import content_hash
        if ctx.db.tg_content_digested(content_hash(text)):
            ctx.db.update_tg_vacancy(vac_id, status="duplicate")
            ctx.log.info("[part_tg_monitor] дубль (уже пересылали): %s/%s", source, mid)
            return False
        # Всё релевантное шлём В БОТА (как и HH-карточки), не в Избранное.
        # Бот не состоит в каналах, поэтому шлём текст + ссылку на оригинал.
        note = _note(source, matched, reason, contact, apply_method, apply_url)
        link = f"https://t.me/{source.lstrip('@')}/{mid}" if source.startswith("@") else ""
        parts = [note]
        if link:
            parts.append(link)
        parts.append("")
        parts.append(text.strip())
        try:
            await ctx.notifier.send("\n".join(parts))
            ctx.db.update_tg_vacancy(vac_id, status="digested")
            return True
        except Exception:
            ctx.log.exception("[part_tg_monitor] не удалось отправить вакансию в бота")
    return False


# Бэкфилл истории при старте (временный костыль): досмотреть посты за последние
# сутки, чтобы поймать то, что вышло, пока бот был выключен. Идемпотентно (tg_seen).
_BACKFILL_HOURS = 24
_BACKFILL_SCAN_LIMIT = 40   # максимум последних постов на канал для просмотра
_BACKFILL_MIN_GAP_HOURS = 12   # при старте бэкфилл только если прошло столько с прошлого


def _hours_since_last_backfill(ctx: AppContext) -> float:
    """Часов с последнего завершённого бэкфилла (по маркеру в action_log)."""
    row = ctx.db.conn.execute(
        "SELECT ts FROM action_log WHERE module='tg_monitor' AND action='backfill_done' "
        "ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return 1e9
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(row["ts"])
        return (datetime.now(timezone.utc) - t).total_seconds() / 3600
    except Exception:
        return 1e9


async def _backfill(ctx: AppContext, client, digest, monitored: set[str],
                    entities: list) -> None:
    from datetime import datetime, timedelta, timezone
    cutoff = datetime.now(timezone.utc) - timedelta(hours=_BACKFILL_HOURS)
    try:
        await ctx.notifier.send(
            f"🕓 Досматриваю историю за {_BACKFILL_HOURS} ч "
            f"по {len(entities)} каналам (догоняю пропущенное)…")
    except Exception:
        pass
    scanned = relevant = 0
    for ent in entities:
        if not ctx.monitoring_active:
            break
        try:
            async for msg in client.iter_messages(ent, limit=_BACKFILL_SCAN_LIMIT):
                if not ctx.monitoring_active:
                    break
                if msg.date and msg.date < cutoff:
                    break   # сообщения идут от новых к старым -> дальше только старее
                if not (msg.message or "").strip():
                    continue
                scanned += 1
                if await _process_message(ctx, client, digest, monitored, ent, msg,
                                          backfill=True):
                    relevant += 1
        except Exception:
            ctx.log.exception("[part_tg_monitor] бэкфилл: ошибка по каналу")
        await asyncio.sleep(1)   # лёгкая пауза между каналами (анти-флуд)
    ctx.log.info("[part_tg_monitor] бэкфилл завершён: просмотрено %d, релевантных %d",
                 scanned, relevant)
    try:
        ctx.db.log("tg_monitor", "backfill_done", result="ok",
                   detail=f"scanned={scanned} rel={relevant}")   # маркер для гейта при старте
    except Exception:
        pass
    try:
        await ctx.notifier.send(
            f"🕓 История досмотрена: просмотрел {scanned}, релевантных — {relevant}. "
            f"Дальше ловлю новые посты онлайн.")
    except Exception:
        pass


async def _classify(ctx: AppContext, text: str) -> tuple[str, str, str]:
    """-> (relevance, matched_str, reason). relevance: relevant/rejected/maybe."""
    f = ctx.app.cfg.tg_monitor.filter
    decision, matched, reason = keyword_match(text, f.keywords, f.stop_words)
    matched_str = ", ".join(matched)

    # стоп-слово — всегда финальный отказ
    if decision == "reject" and reason.startswith("стоп-слово"):
        return "rejected", matched_str, reason

    keyword_passed = decision == "pass"

    # Фильтр формата (дёшево, до LLM): режем ТОЛЬКО явный офис без релокации.
    # Remote / Hybrid / «не указано» / с релокацией — оставляем.
    if keyword_passed and f.require_remote:
        if work_format(text) == "onsite" and not has_relocation(text):
            return "rejected", matched_str, "формат: офис без релокации"

    run_llm = f.use_llm and (keyword_passed or not f.llm_on_keyword_match_only)

    if not run_llm:
        return ("relevant" if keyword_passed else "rejected"), matched_str, reason

    if ctx.textgen is None:
        # LLM хотели, но ключа нет: прошедшие по ключам помечаем maybe (не теряем)
        return ("maybe" if keyword_passed else "rejected"), matched_str, "LLM недоступен (нет ключа)"

    # LLM с одной повторной попыткой. При устойчивом сбое — status 'error'
    # (НЕ пересылаем, чтобы не мусорить в дайджест непрофильтрованным).
    for attempt in (1, 2):
        try:
            rel, llm_reason = await asyncio.to_thread(
                ctx.textgen.relevance, text, ctx.app.profile
            )
            return ("relevant" if rel else "rejected"), matched_str, llm_reason
        except Exception as e:
            ctx.log.warning("[part_tg_monitor] LLM relevance сбой (попытка %d): %s",
                            attempt, e)
            if attempt == 1:
                await asyncio.sleep(3)
    return "error", matched_str, "LLM недоступен — вакансия не переслана"


# --------------------------- вспомогательное ---------------------------
async def _resolve(client: TelegramClient, ref: str, ctx: AppContext):
    try:
        r = ref.strip()
        if r.lower() in ("me", "self"):
            return await client.get_me()  # «Избранное» (Saved Messages)
        target = int(r) if r.lstrip("-").isdigit() else r
        return await client.get_entity(target)
    except Exception as e:
        ctx.log.warning("[part_tg_monitor] не удалось резолвить %r: %s", ref, e)
        return None


def _chat_key(chat) -> str:
    uname = getattr(chat, "username", None)
    return f"@{uname}" if uname else str(getattr(chat, "id", "unknown"))


def _entity_urls(msg) -> list[str]:
    """URL, спрятанные за гиперссылками (MessageEntityTextUrl)."""
    out = []
    for ent in (getattr(msg, "entities", None) or []):
        if isinstance(ent, MessageEntityTextUrl) and ent.url:
            out.append(ent.url)
    return out


_APPLY_LABEL = {
    "telegram": "📨 отклик: Telegram",
    "email": "✉️ отклик: email",
    "hh": "🟥 отклик: HH",
    "linkedin": "💼 отклик: LinkedIn",
    "site": "🌐 отклик: сайт",
    "none": "отклик: не указан",
}


def _note(source: str, matched: str, reason: str, contact: str | None,
          apply_method: str = "none", apply_url: str | None = None) -> str:
    bits = [f"🔎 {source}"]
    if matched:
        bits.append(f"ключи: {matched}")
    if reason:
        bits.append(reason)
    label = _APPLY_LABEL.get(apply_method, "отклик: ?")
    target = contact if apply_method == "telegram" else apply_url
    bits.append(label + (f" → {target}" if target else ""))
    return " | ".join(bits)
