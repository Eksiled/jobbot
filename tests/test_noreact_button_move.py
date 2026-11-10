import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from core import daily_summary, settings_menu
from core.metrics import no_reaction_cutoff
from part_hh import runner


def test_summary_keyboard_has_only_deferred_and_metrics():
    rows = daily_summary.summary_keyboard().inline_keyboard
    assert [[b.callback_data for b in row] for row in rows] == [
        ['dsum:deferred', 'dsum:metrics']]
    assert all('Без реакции' not in b.text for row in rows for b in row)


def test_settings_no_reaction_delegates(monkeypatch):
    dp = NS(message=NS(register=Mock()), callback_query=NS(register=Mock()))
    ctx = NS(app=NS(cfg=NS()), notifier=NS(dp=dp, owner_id=123), log=Mock())
    start = AsyncMock()
    monkeypatch.setattr(daily_summary, 'start_no_reaction', start)
    asyncio.run(settings_menu.setup(ctx))
    registration = dp.callback_query.register.call_args.args
    cb = NS(data='set:do_noreact', answer=AsyncMock(), from_user=NS(id=123))
    assert all(f.resolve(cb) for f in registration[1:])
    cb.from_user.id = 124
    assert not all(f.resolve(cb) for f in registration[1:])
    asyncio.run(registration[0](cb))
    start.assert_awaited_once_with(ctx)
    cb.answer.assert_awaited_once_with()


def test_start_no_reaction_collects_and_schedules(monkeypatch):
    now = datetime(2026, 11, 10, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr(daily_summary, 'datetime', clock)
    items = [{'source': 'hh'}]
    db = NS(no_reaction_items=Mock(return_value=items), no_reaction=Mock(return_value={'total': 4}))
    metrics = NS(no_reaction_days=3, no_reaction_since='2026-01-01')
    ctx = NS(app=NS(cfg=NS(metrics=metrics)), db=db)
    show = AsyncMock()
    monkeypatch.setattr(runner, 'show_no_reaction', show)

    async def run():
        await daily_summary.start_no_reaction(ctx)
        await asyncio.gather(*daily_summary._tasks)

    asyncio.run(run())
    cutoff = no_reaction_cutoff(now, 3)
    db.no_reaction_items.assert_called_once_with(cutoff, metrics.no_reaction_since)
    db.no_reaction.assert_called_once_with(cutoff, metrics.no_reaction_since)
    clock.now.assert_called_once_with(UTC)
    show.assert_awaited_once_with(ctx, items, 4, 3)


def test_legacy_callback_registered_and_delegates(monkeypatch):
    dp = NS(message=NS(register=Mock()), callback_query=NS(register=Mock()))
    metrics = NS(daily_summary_enabled=True, daily_summary_time='09:00')
    cfg = NS(metrics=metrics, general=NS(timezone='UTC'))
    ctx = NS(app=NS(cfg=cfg), notifier=NS(dp=dp, owner_id=123), scheduler=NS(add_job=Mock()))
    start = AsyncMock()
    monkeypatch.setattr(daily_summary, 'start_no_reaction', start)

    async def run():
        await daily_summary.setup(ctx)
        registrations = [c.args for c in dp.callback_query.register.call_args_list]
        cb = NS(data='dsum:noreact', answer=AsyncMock(), from_user=NS(id=123))
        matching = [r for r in registrations if all(f.resolve(cb) for f in r[1:])]
        assert len(matching) == 1
        cb.from_user.id = 124
        assert not all(f.resolve(cb) for f in matching[0][1:])
        await matching[0][0](cb)
        cb.answer.assert_awaited_once_with()
        start.assert_awaited_once_with(ctx)

    asyncio.run(run())
