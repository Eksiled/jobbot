"""Окно бэкфилла привязано к факту простоя (баг: /resume гонял досмотр за сутки
при 2-минутной паузе). Проверяем чистый расчёт окна, формат длительности и kv-маркер."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from core.config import TgMonitorCfg
from core.db import DB
from part_tg_monitor import _backfill, _backfill_cutoff, _fmt_gap, _fmt_published

_NOW = datetime(2026, 10, 25, 18, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize("last_seen, expected", [
    pytest.param(_NOW - timedelta(minutes=2), _NOW - timedelta(minutes=2), id="recent-outage"),
    pytest.param(_NOW - timedelta(hours=30), _NOW - timedelta(hours=24), id="capped-outage"),
    pytest.param(None, _NOW - timedelta(hours=24), id="no-marker"),
])
def test_backfill_cutoff(last_seen, expected):
    assert _backfill_cutoff(_NOW, last_seen, 24) == expected


def test_fmt_gap():
    assert _fmt_gap(30) == "меньше минуты"
    assert _fmt_gap(300) == "~5 мин"
    assert _fmt_gap(3 * 3600) == "~3.0 ч"


def test_fmt_published_local_tz_bold():
    dt = datetime(2026, 10, 25, 14, 30, tzinfo=UTC)
    # Asia/Dubai = UTC+4 -> 18:30, жирная HTML-строка для карточки
    assert _fmt_published(dt, "Asia/Dubai") == "📅 <b>Опубликовано: 25.10.2026, 18:30</b>"
    assert _fmt_published(None, "Asia/Dubai") == ""


def _backfill_ctx(monitoring: bool, meta: dict, sent: list):
    async def fake_send(text, **k):
        sent.append(text)
    db = SimpleNamespace(
        get_meta=lambda key: meta.get(key),
        set_meta=lambda key, val: meta.__setitem__(key, val),
        log=lambda *a, **k: None,
    )
    log = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                          exception=lambda *a, **k: None)
    return SimpleNamespace(db=db, log=log, monitoring_active=monitoring, background_status={},
                           app=SimpleNamespace(cfg=SimpleNamespace(tg_monitor=TgMonitorCfg())),
                           notifier=SimpleNamespace(send=fake_send))


def test_backfill_interrupted_keeps_marker():
    # /stop во время бэкфилла (monitoring_active=False) -> маркер НЕ двигаем,
    # иначе недосмотренные каналы считались бы обработанными и посты терялись (находка #1).
    meta, sent = {}, []
    ctx = _backfill_ctx(monitoring=False, meta=meta, sent=sent)
    asyncio.run(_backfill(ctx, client=None, digest=None, monitored=set(),
                          entities=["ch1", "ch2"]))
    assert "tg_last_seen" not in meta   # прерванный проход маркер не трогает
    assert sent == []                   # и итогом не рапортует


def test_backfill_complete_sets_marker():
    # полный проход (пустой пул -> нечего читать) -> маркер записан, итог отправлен
    meta, sent = {}, []
    ctx = _backfill_ctx(monitoring=True, meta=meta, sent=sent)
    asyncio.run(_backfill(ctx, client=None, digest=None, monitored=set(), entities=[]))
    assert "tg_last_seen" in meta
    assert sent


def test_kv_meta_roundtrip(tmp_path):
    db = DB(str(tmp_path / "t.sqlite"))
    try:
        assert db.get_meta("tg_last_seen") is None     # нет -> None
        db.set_meta("tg_last_seen", "2026-10-25T18:00:00+00:00")
        assert db.get_meta("tg_last_seen") == "2026-10-25T18:00:00+00:00"
        db.set_meta("tg_last_seen", "2026-10-25T19:00:00+00:00")   # upsert
        assert db.get_meta("tg_last_seen") == "2026-10-25T19:00:00+00:00"
    finally:
        db.close()
