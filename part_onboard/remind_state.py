"""Чистые правила напоминания о брошенной анкете (#150 К3): без I/O, время и пороги приходят аргументами.

Состояние живёт в черновике анкеты: `updated_at` (последний ответ), `reminded_at` (последнее напоминание),
`remind_off` («Не напоминать»). Свежесть считается от более позднего из двух времён.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from core.autopilot import in_quiet_hours

_LOG = logging.getLogger(__name__)

KEY_REMINDED = "reminded_at"
KEY_OFF = "remind_off"


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def is_off(draft: dict) -> bool:
    return draft.get(KEY_OFF) is True


def remindable(draft: dict) -> bool:
    """Напоминаем только о первой (не «пройти заново») и не дописанной анкете."""
    return not draft.get("redo") and draft.get("applied") is None and not is_off(draft)


def due(draft: dict, now: datetime, after_hours: int, local_hour: int, quiet_start: int, quiet_end: int) -> bool:
    """Пора ли напомнить. Время в черновике непонятное → «нет» (не вердикт, а пропуск; WARN в журнале)."""
    if not remindable(draft):
        return False
    last = None
    for key in ("updated_at", KEY_REMINDED):
        moment = _parse(draft.get(key))
        if draft.get(key) is not None and moment is None:
            _LOG.warning("Onboarding draft has an unreadable %s", key)
            return False
        if moment is not None and (last is None or moment > last):
            last = moment
    if last is None:
        _LOG.warning("Onboarding draft has no activity time; reminder skipped")
        return False
    if now - last < timedelta(hours=after_hours):
        return False
    return not in_quiet_hours(local_hour, quiet_start, quiet_end)


def mark_reminded(draft: dict, now: datetime) -> dict:
    return {**draft, KEY_REMINDED: now.isoformat()}


def mark_off(draft: dict) -> dict:
    return {**draft, KEY_OFF: True}
