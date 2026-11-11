import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core import daily_summary, flood
from core.db import DB
from part_hh import block, runner


def test_analysis_rejects_invalid_results():
    assert runner._analysis_unparsed(None)
    assert runner._analysis_unparsed({'score': True})
    assert runner._analysis_unparsed({'score': 0, 'reason': 'ответ LLM не распознан'})
    assert not runner._analysis_unparsed({'score': 0, 'reason': 'real score'})


def test_partial_analysis_failure_rejects_all_profiles():
    profiles = {'a': object(), 'b': object()}
    textgen = SimpleNamespace(analyze_vacancy=Mock(side_effect=[
        {'score': 80, 'reason': 'ok'}, {'score': 0, 'reason': 'ответ LLM не распознан'},
    ]))
    ctx = SimpleNamespace(app=SimpleNamespace(profiles=profiles, profile=profiles['a']), textgen=textgen)
    with pytest.raises(runner.HHAnalysisUnparsed):
        asyncio.run(runner._analyze_profiles(ctx, 'vacancy'))


def test_flood_event_failure_does_not_prevent_backoff():
    db = SimpleNamespace(log=Mock(side_effect=RuntimeError()), set_meta=Mock())
    ctx = SimpleNamespace(db=db, log=Mock(), tg_flood_until=0)
    flood.set_flood_backoff(ctx, 10)
    assert ctx.tg_flood_until > 0
    db.log.assert_called_once_with('tg', 'flood_wait', result='event', detail='10')
    ctx.log.warning.assert_called()


def test_flood_event_and_summary_order(tmp_path):
    db = DB(tmp_path / 'flood.db')
    ctx = SimpleNamespace(db=db, log=logging.getLogger(__name__), tg_flood_until=0)
    flood.set_flood_backoff(ctx, 10)
    rows = db.conn.execute('SELECT module, action, result FROM action_log').fetchall()
    assert [tuple(row) for row in rows] == [('tg', 'flood_wait', 'event')]
    events = dict(flood_wait=1, captcha=2, relogin=3, analysis_unparsed=4, auto_deferred=5)
    lines = daily_summary.failure_lines(None, None, datetime.now(UTC), UTC, events=events)
    assert lines == ['За вчера: FloodWait TG 1 · капча HH 2 · разлогин HH 3 · '
                     'анализ LLM не распознан 4 · авто-отложено HH 5']
    events['relogin'] = 0
    assert 'разлогин HH' not in daily_summary.failure_lines(None, None, datetime.now(UTC), UTC, events=events)[0]
    db.close()


@pytest.mark.parametrize(('report', 'action'), [(block.report_block, 'captcha'),
                                                  (block.report_relogin, 'relogin')])
def test_block_events_are_deduplicated(report, action, tmp_path):
    db = DB(tmp_path / 'events.db')
    ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()),
                          log=logging.getLogger(__name__))
    asyncio.run(report(ctx))
    asyncio.run(report(ctx))
    assert db.failure_event_counts('0000', '9999') == {action: 1}
    assert ctx.notifier.send.await_count == 1
    db.close()


def test_event_counts_window_and_summary(tmp_path):
    db = DB(tmp_path / 'events.db')
    for ts, module, action, result in [
        ('2026-01-01', 'tg', 'flood_wait', 'event'),
        ('2026-01-02', 'hh', 'captcha', 'event'),
        ('2026-01-02', 'hh', 'relogin', 'event'),
        ('2026-01-02', 'hh', 'captcha', 'other'),
        ('2026-01-03', 'hh', 'auto_deferred', 'event'),
    ]:
        db.conn.execute('INSERT INTO action_log(ts,module,action,result) VALUES (?,?,?,?)',
                        (ts, module, action, result))
    events = db.failure_event_counts('2026-01-02', '2026-01-03')
    assert events == {'captcha': 1, 'relogin': 1}
    lines = daily_summary.failure_lines('2026-01-01T00:00:00+00:00', None,
                                        datetime.now(UTC), UTC, events=events)
    assert lines[0] == 'За вчера: капча HH 1 · разлогин HH 1'
    assert 'HH на паузе' in lines[1]
    db.close()


def test_submit_rechecks_status_under_lock(monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def page(ctx):
        async with runner._HH_LOCK:
            yield object()

    apply = AsyncMock()
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    db = SimpleNamespace(hh_get=lambda _: {'status': 'sent', 'title': 'Role'})
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(profile=SimpleNamespace(headline='Recruiter')), notifier=SimpleNamespace(send=AsyncMock()))
    assert asyncio.run(runner._submit_locked(ctx, '1', 'url', 'cover', 'a', dry_run=False)) is None
    apply.assert_not_awaited()


def test_dialog_guard_rejects_concurrent_dialog(monkeypatch):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def dialog(ctx, **kwargs):
            entered.set()
            await release.wait()
            return runner.ApplyDialogOutcome('handled')

        monkeypatch.setattr(runner, 'run_apply_dialog', dialog)
        notifier = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(notifier=notifier)
        task = asyncio.create_task(runner._dialog_guarded(ctx, vac_id='1'))
        await entered.wait()
        await runner._dialog_guarded(ctx, vac_id='1')
        notifier.send.assert_awaited_once_with('По этой вакансии уже открыт диалог отклика — заверши его.')
        release.set()
        await task
        assert '1' not in runner._DIALOG_ACTIVE

    asyncio.run(scenario())


@pytest.mark.parametrize(('possible', 'status'), [(False, 'deferred'), (True, 'needs_manual')])
def test_captcha_result_recovers_inflight_row(monkeypatch, tmp_path, possible, status):
    db = DB(tmp_path / 'captcha.db')
    db.add_hh('123', 'Role', 'Company', 'https://hh.ru/vacancy/123', status='matched')
    assert db.hh_set_apply_status('123', 'submitting')
    notifier = SimpleNamespace(send=AsyncMock())
    ctx = SimpleNamespace(db=db, notifier=notifier, log=logging.getLogger(__name__))
    report = AsyncMock()
    monkeypatch.setattr(runner, 'report_block', report)
    asyncio.run(runner._handle_apply_result(ctx, '123', 'Role', 'url',
                {'status': 'blocked', 'sent_possible': possible}, 'cover'))
    report.assert_awaited_once()
    assert db.hh_get('123')['status'] == status
    assert db.failure_event_counts('0000', '9999') == ({} if possible else {'auto_deferred': 1})
    db.close()


@pytest.mark.parametrize(('possible', 'status'), [(False, 'deferred'), (True, 'needs_manual')])
def test_captcha_alert_failure_preserves_transition(monkeypatch, tmp_path, possible, status):
    db = DB(tmp_path / 'captcha.db')
    db.add_hh('123', status='matched')
    assert db.hh_set_apply_status('123', 'submitting')
    ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger(__name__))
    monkeypatch.setattr(runner, 'report_block', AsyncMock(side_effect=RuntimeError('alert')))
    asyncio.run(runner._handle_apply_result(ctx, '123', 'Role', 'url',
                                           {'status': 'blocked', 'sent_possible': possible}, 'cover'))
    assert db.hh_get('123')['status'] == status
    ctx.notifier.send.assert_awaited_once()
    db.close()
