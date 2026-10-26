"""HH: разбор даты публикации + ранжирование свежесть×мэтч + «горящая» (чистые функции)."""
from datetime import datetime, timedelta, timezone

from core.config import HhCfg
from part_hh import ranking

CFG = HhCfg()
NOW = datetime(2026, 10, 26, 12, 0, 0, tzinfo=timezone.utc)


# ---------- parse_hh_date ----------

def test_parse_date_prefers_jsonld():
    dt = ranking.parse_hh_date("2026-10-26T18:41:05.844+03:00",
                               "2026-10-20T00:00:00Z", "Вакансия опубликована 1 января 2020")
    assert dt is not None and dt.year == 2026 and dt.month == 10 and dt.day == 26


def test_parse_date_time_attr_z():
    dt = ranking.parse_hh_date(None, "2026-10-26T15:41:05.844Z", None)
    assert dt is not None and dt.tzinfo is not None and dt.hour == 15


def test_parse_date_russian_text_fallback():
    dt = ranking.parse_hh_date(None, None, "Вакансия опубликована 26 октября 2026 в Москве")
    assert dt is not None and (dt.year, dt.month, dt.day) == (2026, 10, 26)


def test_parse_date_garbage_is_none():
    assert ranking.parse_hh_date(None, None, None) is None
    assert ranking.parse_hh_date("не дата", "тоже нет", "без даты") is None


# ---------- freshness ----------

def test_freshness_today_is_max():
    assert ranking.freshness(NOW.isoformat(), NOW, CFG.vacancy_max_age_days) == 1.0


def test_freshness_old_is_zero():
    old = (NOW - timedelta(days=CFG.vacancy_max_age_days + 5)).isoformat()
    assert ranking.freshness(old, NOW, CFG.vacancy_max_age_days) == 0.0


def test_freshness_middle_between():
    mid = (NOW - timedelta(days=CFG.vacancy_max_age_days / 2)).isoformat()
    f = ranking.freshness(mid, NOW, CFG.vacancy_max_age_days)
    assert 0.0 < f < 1.0


def test_freshness_unknown_is_neutral():
    assert ranking.freshness(None, NOW, CFG.vacancy_max_age_days) == 0.3


# ---------- priority ----------

def test_priority_fresher_wins_at_equal_match():
    fresh_hi = ranking.priority(60, 1.0, CFG)
    fresh_lo = ranking.priority(60, 0.1, CFG)
    assert fresh_hi > fresh_lo


def test_priority_higher_match_wins_at_equal_freshness():
    assert ranking.priority(90, 0.5, CFG) > ranking.priority(40, 0.5, CFG)


# ---------- is_hot ----------

def test_is_hot_needs_both_fresh_and_high_match():
    fresh = (NOW - timedelta(hours=2)).isoformat()
    assert ranking.is_hot(CFG.hot_min_match, fresh, NOW, CFG) is True
    # свежая, но низкий мэтч
    assert ranking.is_hot(CFG.hot_min_match - 1, fresh, NOW, CFG) is False
    # высокий мэтч, но старая
    old = (NOW - timedelta(hours=CFG.hot_max_age_hours + 10)).isoformat()
    assert ranking.is_hot(95, old, NOW, CFG) is False


def test_is_hot_unknown_date_is_not_hot():
    assert ranking.is_hot(95, None, NOW, CFG) is False


# ---------- split_and_sort (порядок показа карточек скрининга) ----------

def _card(prio, hot, tag):
    # контракт: (priority, hot, v, info, pub); для сортировки важны [0],[1]
    return (prio, hot, {"id": tag}, {}, None)


def test_split_separates_hot_from_rest():
    cards = [_card(0.9, False, "a"), _card(0.8, True, "b"), _card(0.5, False, "c")]
    hot, rest = ranking.split_and_sort(cards)
    assert [c[2]["id"] for c in hot] == ["b"]
    assert [c[2]["id"] for c in rest] == ["a", "c"]   # по убыванию приоритета


def test_split_sorts_each_group_desc():
    cards = [_card(0.3, True, "lo"), _card(0.7, True, "hi"),
             _card(0.1, False, "r_lo"), _card(0.6, False, "r_hi")]
    hot, rest = ranking.split_and_sort(cards)
    assert [c[2]["id"] for c in hot] == ["hi", "lo"]
    assert [c[2]["id"] for c in rest] == ["r_hi", "r_lo"]


def test_split_empty():
    assert ranking.split_and_sort([]) == ([], [])
