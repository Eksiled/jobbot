"""Единые функции времени/таймзоны из конфига.

«Локальный день» (границы суток в UTC), текущий локальный час и таймзона считались
в 4 местах (метрики, HH-скрининг, discovery-лимит, HH-прогон), каждый со своим
`ZoneInfo(...)` и fallback. Теперь — один источник, чтобы воронка/лимиты/пруннинг
не разъехались в трактовке «сегодня».

Чистые функции (кроме обращения к datetime.now) — легко тестировать.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo


def tz_of(cfg) -> tzinfo:
    """Таймзона из cfg.general.timezone; UTC, если имя неизвестно/недоступно."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(cfg.general.timezone)
    except Exception:
        return timezone.utc


def local_day_bounds_utc(cfg, day_offset: int = 0) -> tuple[str, str, str]:
    """(utc_start_iso, utc_end_iso, 'YYYY-MM-DD') для локального дня со сдвигом day_offset.

    Начало локальных суток переводится в UTC — так БД (где время в UTC) фильтруется
    по границам именно локального дня пользователя."""
    tz = tz_of(cfg)
    start_local = (datetime.now(tz) + timedelta(days=day_offset)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return (start_local.astimezone(timezone.utc).isoformat(),
            end_local.astimezone(timezone.utc).isoformat(),
            start_local.strftime("%Y-%m-%d"))


def local_day_start_utc(cfg, day_offset: int = 0) -> str:
    """UTC-ISO начала локального дня (для «отправлено/добавлено сегодня»)."""
    return local_day_bounds_utc(cfg, day_offset)[0]


def local_hour(cfg) -> int:
    """Текущий час в локальной таймзоне (0–23) — для рабочих часов скрининга."""
    return datetime.now(tz_of(cfg)).hour
