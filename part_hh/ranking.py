"""HH: разбор даты публикации + ранжирование свежесть×мэтч + «горящая» (чистые функции).

Доменная логика без сети/БД — тестируемо. Дата публикации приходит со страницы вакансии
(парсер в parser.py её извлекает); здесь — разбор строк в datetime и расчёт свежести/приоритета.

Мотив: при дефиците дневной квоты HH дефицитные отклики тратим на самые свежие+лучшие вперёд
(на HH ранний отклик = выше в списке у рекрутёра, пост живёт ~2 недели).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

# Русские месяцы в родительном падеже («26 октября 2026»).
_RU_MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
_RU_DATE_RE = re.compile(r"(\d{1,2})\s+([а-яё]+)\s+(\d{4})", re.IGNORECASE)


def _iso(s) -> datetime | None:
    """Разобрать ISO-строку в aware-datetime (UTC). 'Z' → +00:00. None/мусор/не-строка → None.
    Вход приходит из page.evaluate (JSON-LD datePosted / time[datetime]) — тип не гарантирован,
    поэтому ловим и не-ValueError (AttributeError/TypeError на числе/списке), чтобы не ронять прогон."""
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ru_text_date(text: str | None) -> datetime | None:
    """«Вакансия опубликована 26 октября 2026» → datetime (полночь UTC). Фолбэк, когда нет ISO."""
    if not text:
        return None
    m = _RU_DATE_RE.search(text.lower())
    if not m:
        return None
    day, mon_name, year = m.group(1), m.group(2), m.group(3)
    month = _RU_MONTHS.get(mon_name)
    if not month:
        return None
    try:
        return datetime(int(year), month, int(day), tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_hh_date(ld_date: str | None, time_attr: str | None,
                  visible_text: str | None) -> datetime | None:
    """Дата публикации вакансии по убыванию надёжности: JSON-LD datePosted →
    <time datetime> → видимый русский текст. Возвращает aware-UTC datetime или None."""
    return _iso(ld_date) or _iso(time_attr) or _ru_text_date(visible_text)


def freshness(published_iso: str | None, now: datetime, max_age_days: int) -> float:
    """Свежесть 0..1: сегодня → 1.0, старше max_age_days → 0.0, между — линейно.
    Неизвестная/битая дата → 0.3 (нейтрально: не топим и не выпячиваем)."""
    dt = _iso(published_iso)
    if dt is None:
        return 0.3
    age_days = (now - dt).total_seconds() / 86400.0
    if age_days <= 0:
        return 1.0
    horizon = max(1, max_age_days)
    if age_days >= horizon:
        return 0.0
    return round(1.0 - age_days / horizon, 4)


def priority(match_score: int, fresh: float, cfg) -> float:
    """Приоритет показа = взвешенная сумма нормированного мэтча и свежести (0..1)."""
    match_norm = max(0.0, min(1.0, (match_score or 0) / 100.0))
    return round(cfg.priority_match_weight * match_norm
                 + cfg.priority_freshness_weight * max(0.0, min(1.0, fresh)), 4)


def split_and_sort(cards: list) -> tuple[list, list]:
    """Разбить карточки скрининга на (горящие, остальные), каждую группу — по убыванию
    приоритета. Контракт карточки: кортеж, где c[0]=priority (float), c[1]=hot (bool).
    Чистая функция (тестируемо) — рассылка/квота остаются в runner (I/O)."""
    hot = sorted((c for c in cards if c[1]), key=lambda c: c[0], reverse=True)
    rest = sorted((c for c in cards if not c[1]), key=lambda c: c[0], reverse=True)
    return hot, rest


def is_hot(match_score: int, published_iso: str | None, now: datetime, cfg) -> bool:
    """«Горящая»: очень свежая (возраст ≤ hot_max_age_hours) И высокий мэтч (≥ hot_min_match).
    Без известной даты — не горящая (не спамим пингом на неопределённости)."""
    if (match_score or 0) < cfg.hot_min_match:
        return False
    dt = _iso(published_iso)
    if dt is None:
        return False
    age_hours = (now - dt).total_seconds() / 3600.0
    return 0 <= age_hours <= cfg.hot_max_age_hours
