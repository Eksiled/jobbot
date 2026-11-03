import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from core.anomalies import detect, evaluate
from core.anomaly_job import check_anomalies
from core.config import Config
from core.db import DB


def funnel(scanned=10, matched=0, seen=1):
    return {"hh": {"scanned": scanned, "matched": matched}, "tg": {"seen": seen}}


def test_hh_match_boundaries():
    cfg = Config()
    assert not detect(funnel(9), [funnel()], cfg)
    assert not detect(funnel(), [], cfg)
    assert len(detect(funnel(), [funnel()], cfg)) == 1
    assert not detect(funnel(matched=1), [funnel()], cfg)
    assert not detect(funnel(), [{}], cfg)


def test_zero_activity_rules_and_missing_data():
    cfg = Config()
    cfg.hh.screen_enabled = True
    assert len(detect(funnel(0, 0, 1), [], cfg)) == 1
    assert len(detect(funnel(1, 0, 0), [], cfg)) == 1
    assert len(detect({**funnel(0, 0, 0), "_active": True}, [], cfg)) == 2
    assert not detect(funnel(0, 0, 0), [], cfg)
    assert not detect({}, [], cfg)
    assert evaluate({"_active": True}, [], cfg) == {"A": None, "B": None, "C": None}
    cfg.hh.screen_enabled = False
    assert not detect(funnel(0, 0, 1), [], cfg)


def test_job_dedup_reset_failure_and_date_gap(tmp_path, monkeypatch):
    db = DB(tmp_path / "db.sqlite")
    cfg = Config()
    send = AsyncMock()
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg), log=Mock(),
                          notifier=SimpleNamespace(send=send))
    monkeypatch.setattr('core.anomaly_job._local_day_bounds_utc', lambda ctx: ('start', 'end', '2026-11-03'))
    today = funnel()
    monkeypatch.setattr(db, 'funnel', lambda *_: today)
    db.save_daily_metric('2026-11-02', 'v', json.dumps(funnel()))
    async def run():
        await check_anomalies(ctx)
        await check_anomalies(ctx)
        assert send.await_count == 1
        today['hh']['matched'] = 1
        await check_anomalies(ctx)
        today['hh']['matched'] = 0
        send.side_effect = RuntimeError('send failed')
        await check_anomalies(ctx)
        assert not db.alert_active('A')
        send.side_effect = None
        await check_anomalies(ctx)
        assert send.await_count == 3
        assert db.alert_active('A')
    asyncio.run(run())
    db.close()


def test_job_gap_and_read_failure_preserve_marker(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    cfg = Config()
    send = AsyncMock()
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg), log=Mock(),
                          notifier=SimpleNamespace(send=send))
    monkeypatch.setattr('core.anomaly_job._local_day_bounds_utc', lambda ctx: ('s', 'e', '2026-11-03'))
    monkeypatch.setattr(db, 'funnel', lambda *_: funnel())
    db.save_daily_metric('2026-11-01', 'v', json.dumps(funnel()))
    db.log('alerts', 'sent', target='A')
    asyncio.run(check_anomalies(ctx))
    assert db.alert_active('A') and send.await_count == 0
    monkeypatch.setattr(db, 'get_daily_metrics', Mock(side_effect=RuntimeError('read failed')))
    asyncio.run(check_anomalies(ctx))
    assert db.alert_active('A') and ctx.log.warning.called
    db.close()
