"""Единый детект и обработка FloodWait Telegram.

Резолв юзернеймов и подписки жёстко рейт-лимитятся Telegram (FloodWaitError).
Это самая дорогая зона проекта (два инцидента 23–24.10), поэтому «это флуд /
на сколько / ставим общий бэкофф» живёт в ОДНОМ месте, а не копипастой по модулям.

ctx.tg_flood_until (monotonic-дедлайн) читают discovery (скрининг/авто-добавление)
и мониторинг (авто-подписки): пока он в будущем — резолв/подписки на паузе, чтобы
не продлевать флуд.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

_FLOOD_PAD_SECONDS = 30      # запас поверх запрошенного ожидания
_FLOOD_DEDUP_SECONDS = 5      # повторный set_flood_backoff с тем же сроком в пределах этого — не событие
_FLOOD_DEFAULT_SECONDS = 300  # если Telegram не сообщил длительность — пауза по умолчанию


def flood_seconds(exc: Exception) -> int | None:
    """Если исключение — FloodWait Telegram, вернуть запрошенные секунды ожидания
    (0, если длительность не указана), иначе None.

    Telethon кладёт секунды в .seconds и зовёт класс FloodWaitError; ловим и по имени
    класса, и по наличию .seconds (на случай обёрнутых/смежных ошибок резолва)."""
    secs = getattr(exc, "seconds", None)
    if type(exc).__name__ == "FloodWaitError" or secs:
        try:
            return int(secs) if secs else 0
        except (TypeError, ValueError):
            return 0
    return None


def set_flood_backoff(ctx, secs: int | None) -> None:
    """Поставить общий бэкофф резолва/подписок до monotonic + secs + запас.
    secs=None/0 -> пауза по умолчанию (не оставляем аккаунт без бэкоффа)."""
    duration = (secs or _FLOOD_DEFAULT_SECONDS) + _FLOOD_PAD_SECONDS
    now = time.monotonic()
    if getattr(ctx, "tg_flood_until", 0) >= now + duration - _FLOOD_DEDUP_SECONDS:
        return   # тот же FloodWait уже учтён (гейт резолвов и вызывающий ставят бэкофф оба) — без дубля события
    ctx.tg_flood_until = max(getattr(ctx, "tg_flood_until", 0), now + duration)
    db = getattr(ctx, "db", None)
    if callable(getattr(db, "log", None)):
        try:
            db.log('tg', 'flood_wait', result='event', detail=str(secs or 0))
        except Exception:
            ctx.log.warning('[flood] не удалось записать событие', exc_info=True)
    if db is not None and callable(getattr(db, "set_meta", None)):
        until = datetime.now(UTC) + timedelta(seconds=ctx.tg_flood_until - now)
        try:
            db.set_meta("tg_flood_until_utc", until.isoformat())
        except Exception:
            ctx.log.warning("[flood] не удалось сохранить бэкофф; действует в памяти", exc_info=True)


def restore_flood_backoff(ctx) -> None:
    """Keep a Telegram cooldown across bot restarts; never make a probe to test it."""
    value = ctx.db.get_meta("tg_flood_until_utc")
    if not value:
        return
    try:
        deadline = datetime.fromisoformat(value)
        remaining = (deadline - datetime.now(UTC)).total_seconds()
    except (ValueError, TypeError):
        ctx.log.warning("[flood] некорректный сохранённый срок бэкоффа")
        return
    if remaining > 0:
        ctx.tg_flood_until = max(getattr(ctx, "tg_flood_until", 0), time.monotonic() + remaining)


def in_flood_backoff(ctx) -> bool:
    """Сейчас активен бэкофф по FloodWait? (резолв/подписки делать нельзя)."""
    until = getattr(ctx, "tg_flood_until", 0.0)
    return bool(until) and time.monotonic() < until
