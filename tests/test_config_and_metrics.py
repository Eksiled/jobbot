"""Тесты мёржа оверрайдов конфига и форматирования метрик."""
import types

import pytest
from pydantic import ValidationError

from core import metrics
from core.config import MetricsCfg, _deep_merge


def test_deep_merge_nested():
    base = {"hh": {"min_match_score": 25, "search": {"area": [113]}}, "x": 1}
    over = {"hh": {"min_match_score": 50, "search": {"schedule": "remote"}}}
    _deep_merge(base, over)
    assert base["hh"]["min_match_score"] == 50          # перезаписано
    assert base["hh"]["search"]["area"] == [113]        # не затёрто
    assert base["hh"]["search"]["schedule"] == "remote"  # добавлено
    assert base["x"] == 1                                # не тронуто


def test_deep_merge_empty_override():
    base = {"a": 1}
    _deep_merge(base, {})
    assert base == {"a": 1}


def _funnel(applied, replied, interview=0):
    return {
        "tg": {"seen": 100, "relevant": 5, "duplicate": 1, "rejected": 94, "error": 0},
        "hh": {"scanned": 10, "below": 5, "matched": 5, "sent": 2, "dry": 1},
        "applied": applied, "replied": replied,
        "outcomes": {"reply": 0, "interview": interview, "offer": 0, "reject": 0},
        "errors": 0,
    }


def test_fmt_funnel_response_rate():
    txt = metrics._fmt_funnel(_funnel(4, 1, interview=1), show_rate=True)
    assert "25% response" in txt       # 1 из 4
    assert "увидено 100" in txt
    assert "собес 1" in txt


def test_new_metrics_defaults_and_formatting():
    from datetime import UTC, datetime

    from core.config import Config
    cfg = Config()
    assert cfg.metrics.no_reaction_days == 3
    assert cfg.metrics.no_reaction_since == "2026-11-01T00:00:00+00:00"
    assert cfg.hh.nanny_max_pages == 6
    assert metrics.no_reaction_cutoff(datetime(2026, 11, 7, tzinfo=UTC), 3) == "2026-11-04T00:00:00+00:00"
    total = {"interviews": 4, "outcomes": {"offer": 2}}
    assert "всего 4 · за 7 дней 1 · офферы 2" in metrics._fmt_headline(total, {"interviews": 1})
    assert "без контакта 2" in metrics._fmt_no_reaction({"tg_no_contact": 2}, 3)
    assert "Показано 0" in metrics._fmt_funnel(_funnel(4, 1))


def test_metrics_since_validation():
    assert MetricsCfg(no_reaction_since="").no_reaction_since == ""
    with pytest.raises(ValidationError):
        MetricsCfg(no_reaction_since="invalid")


@pytest.mark.parametrize("value", [
    "2026-11-01T03:00:00+03:00",
    "2026-11-01",
    "2026-11-01T00:00:00Z",
])
def test_metrics_since_normalized_to_utc(value):
    assert MetricsCfg(no_reaction_since=value).no_reaction_since == "2026-11-01T00:00:00+00:00"


def test_fmt_funnel_zero_applied_no_div_error():
    txt = metrics._fmt_funnel(_funnel(0, 0), show_rate=True)
    assert "0% response" in txt         # не падаем на делении на ноль


def test_headline_uses_legacy_outcomes_when_interviews_missing():
    total = {"outcomes": {"interview": 2, "offer": 1}}
    assert "всего 3 · за 7 дней 4 · офферы 1" in metrics._fmt_headline(total, {"interviews": 4})
    total["interviews"] = 0
    assert "всего 0" in metrics._fmt_headline(total, {})
    assert metrics.APP_VERSION == '0.3 (метрики по времени события)'
    funnel = _funnel(1, 0)
    funnel['outcomes'].update(interview=2, offer=1)
    assert 'собес 3' in metrics._fmt_funnel(funnel)
    funnel['interviews'] = 0
    assert 'собес 0' in metrics._fmt_funnel(funnel)


def test_render_metrics_uses_outcome_window_for_week(monkeypatch):
    class FakeDB:
        def letter_variant_stats(self):
            return []

        def tg_ping_counts(self, since, until):
            return 2, 5

        def funnel(self, since, until, *, all_time=False):
            assert all_time == (since == "0000" and until == "9999")
            return _funnel(0, 0)

        def interviews_since(self, since, until):
            assert (since, until) == ("start-6", "end0")
            return {"interviews": 3, "offers": 1}

        def no_reaction(self, cutoff, since):
            assert since == "2026-11-01T00:00:00+00:00"
            return {}

        def action_log_milestones(self, limit):
            return []

    monkeypatch.setattr(metrics, "_local_day_bounds_utc",
                        lambda ctx, offset: (f"start{offset}", f"end{offset}", str(offset)))
    ctx = types.SimpleNamespace(db=FakeDB(), app=types.SimpleNamespace(
        cfg=types.SimpleNamespace(metrics=types.SimpleNamespace(
            no_reaction_days=3, no_reaction_since="2026-11-01T00:00:00+00:00"))))
    text = metrics.render_metrics(ctx)
    assert "за 7 дней 3" in text
    assert "📨 Авто-пинги рекрутёрам: сегодня 2 · всего 5" in text
    today = text.split("Сегодня (", 1)[1].split("По дням:", 1)[0]
    total = text.split("Всего за всё время:", 1)[1]
    assert "ответили 0 → собес" in today
    assert "% response" not in today
    assert "ответили 0 (0% response)" in total


def test_local_day_bounds_utc():
    ctx = types.SimpleNamespace(app=types.SimpleNamespace(
        cfg=types.SimpleNamespace(general=types.SimpleNamespace(timezone="Asia/Dubai"))))
    s, u, d = metrics._local_day_bounds_utc(ctx, 0)
    assert len(d) == 10 and d[4] == "-" and d[7] == "-"   # YYYY-MM-DD
    assert "T" in s and "T" in u and s < u                 # корректный диапазон
    # вчера < сегодня
    s_prev, _, d_prev = metrics._local_day_bounds_utc(ctx, -1)
    assert s_prev < s and d_prev < d
def test_tg_replies_config_defaults_and_metrics_compatibility():
    from core.config import TgOutreachCfg
    from core.metrics import _fmt_funnel
    cfg = TgOutreachCfg().replies
    assert (cfg.enabled, cfg.every_hours, cfg.dialogs_limit, cfg.messages_per_dialog, cfg.delay_seconds) == (True, 3, 300, 100, [1, 3])
    data = {'tg': {'seen': 0, 'relevant': 0, 'rejected': 0, 'duplicate': 0, 'error': 0},
            'hh': {'scanned': 0, 'matched': 0, 'below': 0, 'sent': 0, 'dry': 0},
            'outcomes': {'interview': 0, 'offer': 0, 'reject': 0}, 'applied': 0, 'replied': 0}
    assert 'TG 0 (руками 0)' in _fmt_funnel(data)
    data['applied_by'] = {'tg': 3, 'tg_manual': 2}
    assert 'TG 3 (руками 2)' in _fmt_funnel(data)
