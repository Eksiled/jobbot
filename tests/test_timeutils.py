"""Единые функции времени/таймзоны (core/timeutils.py)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from core.timeutils import (
    local_day_bounds_utc,
    local_day_start_utc,
    local_hour,
    tz_of,
)


def _cfg(tz: str = "Europe/Moscow"):
    return SimpleNamespace(general=SimpleNamespace(timezone=tz))


def test_tz_of_fallback_utc_on_bad_name():
    assert tz_of(_cfg("Not/AZone")) == timezone.utc


def test_bounds_ordered_and_valid_iso():
    s, u, d = local_day_bounds_utc(_cfg(), 0)
    assert s < u
    datetime.fromisoformat(s)   # валидный ISO
    datetime.fromisoformat(u)
    assert len(d) == 10 and d[4] == "-" and d[7] == "-"


def test_offset_minus_one_is_previous_day():
    s0, u0, _ = local_day_bounds_utc(_cfg(), 0)
    s1, u1, _ = local_day_bounds_utc(_cfg(), -1)
    assert s1 < s0
    # конец вчерашнего локального дня == начало сегодняшнего
    assert datetime.fromisoformat(u1) == datetime.fromisoformat(s0)


def test_local_day_start_matches_bounds():
    cfg = _cfg()
    assert local_day_start_utc(cfg, 0) == local_day_bounds_utc(cfg, 0)[0]


def test_local_hour_in_range():
    assert 0 <= local_hour(_cfg()) <= 23
