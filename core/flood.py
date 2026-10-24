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

_FLOOD_PAD_SECONDS = 30      # запас поверх запрошенного ожидания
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
    ctx.tg_flood_until = time.monotonic() + (secs or _FLOOD_DEFAULT_SECONDS) + _FLOOD_PAD_SECONDS


def in_flood_backoff(ctx) -> bool:
    """Сейчас активен бэкофф по FloodWait? (резолв/подписки делать нельзя)."""
    until = getattr(ctx, "tg_flood_until", 0.0)
    return bool(until) and time.monotonic() < until
