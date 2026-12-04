import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.background import call_with_timeout
from core.config import TgMonitorCfg
from part_tg_monitor import (
    _backfill,
    _health_tick,
    _HealthState,
    _pulse_tick,
    _pulse_verdict,
    _serialized_backfill,
)


def context():
    meta = {}
    cfg = TgMonitorCfg(call_timeout_seconds=0.03, reconnect_timeout_seconds=0.03,
                       backfill_max_hours=1, backfill_scan_limit=2)
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(tg_monitor=cfg, general=SimpleNamespace(timezone="UTC"))),
        db=SimpleNamespace(get_meta=meta.get, set_meta=meta.__setitem__, log=lambda *a, **k: None),
        log=logging.getLogger("test_tg_health_300"), monitoring_active=True, background_status={},
        notifier=SimpleNamespace(send=AsyncMock()), tg_client=object())
    return ctx, meta


def test_timeout_ignores_suppressed_cancellation():
    async def run():
        release = asyncio.Event()
        async def hung():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            await call_with_timeout(hung(), 0.03)
        assert time.monotonic() - start < 0.5
        release.set()
        await asyncio.sleep(0)
    asyncio.run(run())


def test_timeout_propagates_result_exception_and_caller_cancellation():
    async def run():
        async def value():
            return 42
        async def fail():
            raise ValueError("failed")
        assert await call_with_timeout(value(), 1) == 42
        with pytest.raises(ValueError):
            await call_with_timeout(fail(), 1)
        async def self_cancel():
            raise asyncio.CancelledError
        with pytest.raises(ConnectionError, match="operation cancelled"):
            await call_with_timeout(self_cancel(), 1)
        cancelled = asyncio.Event()
        async def inner():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        task = asyncio.create_task(call_with_timeout(inner(), 10))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert cancelled.is_set()
    asyncio.run(run())


@pytest.mark.parametrize("ignore_cancel", [False, True])
def test_health_reconnect_retries_then_recovers(ignore_cancel, caplog):
    async def run():
        ctx, _ = context()
        state = _HealthState()
        release = asyncio.Event()
        async def hung():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if ignore_cancel:
                    await release.wait()
                else:
                    raise
        client = SimpleNamespace(is_connected=lambda: False, disconnect=AsyncMock(),
                                 connect=hung, is_user_authorized=AsyncMock(return_value=True))
        resume = AsyncMock()
        for _ in range(3):
            await _health_tick(ctx, client, resume, state)
            await asyncio.sleep(0)
        assert state.consecutive_failures == 3
        if ignore_cancel:
            assert client.disconnect.await_count == 1
        assert ctx.notifier.send.await_count == 1
        assert "timeout" in caplog.text
        if ignore_cancel:
            assert "предыдущая попытка" in caplog.text
            release.set()
            await asyncio.sleep(0)
        client.connect = AsyncMock()
        await _health_tick(ctx, client, resume, state)
        await asyncio.sleep(0)
        assert state.consecutive_failures == 0 and not state.reconnect_alerted
        assert ctx.notifier.send.await_count == 2
        assert "восстановлена" in ctx.notifier.send.await_args.args[0]
        resume.assert_awaited_once()
        release.set()
        await asyncio.sleep(0)
    asyncio.run(run())


def test_health_schedules_one_backfill_and_retries():
    async def run():
        ctx, meta = context()
        old = meta['tg_last_seen'] = '2026-01-01T00:00:00+00:00'
        state = _HealthState(backfill_incomplete=True)
        release = asyncio.Event()
        resume = AsyncMock(side_effect=release.wait)
        client = SimpleNamespace(is_connected=lambda: True, get_me=AsyncMock())
        await _health_tick(ctx, client, resume, state)
        await _health_tick(ctx, client, resume, state)
        await asyncio.sleep(0)
        assert resume.await_count == 1 and meta['tg_last_seen'] == old
        release.set()
        await state.backfill_task
        state.next_backfill_retry = datetime.now(UTC) + timedelta(minutes=1)
        await _health_tick(ctx, client, resume, state)
        assert resume.await_count == 1
        state.next_backfill_retry = datetime.now(UTC) - timedelta(seconds=1)
        await _health_tick(ctx, client, resume, state)
        await state.backfill_task
        assert resume.await_count == 2
    asyncio.run(run())


def test_backfills_are_serialized():
    async def run():
        state = _HealthState()
        entered, release = asyncio.Event(), asyncio.Event()
        active = 0
        peak = 0
        async def backfill():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            entered.set()
            await release.wait()
            active -= 1
        first = asyncio.create_task(_serialized_backfill(state, backfill))
        await entered.wait()
        second = asyncio.create_task(_serialized_backfill(state, backfill))
        await asyncio.sleep(0)
        assert state.backfill_running == 2 and active == 1
        release.set()
        await asyncio.gather(first, second)
        assert peak == 1 and state.backfill_running == 0
    asyncio.run(run())


def test_failed_reconnect_then_ping_keeps_marker():
    async def run():
        ctx, meta = context()
        old = meta['tg_last_seen'] = '2026-01-01T00:00:00+00:00'
        state = _HealthState()
        client = SimpleNamespace(is_connected=lambda: False, disconnect=AsyncMock(),
                                 connect=AsyncMock(side_effect=OSError()),
                                 is_user_authorized=AsyncMock())
        await _health_tick(ctx, client, AsyncMock(), state)
        client.is_connected = lambda: True
        client.get_me = AsyncMock()
        resume = AsyncMock()
        await _health_tick(ctx, client, resume, state)
        await state.backfill_task
        assert meta['tg_last_seen'] == old and resume.await_count == 1
    asyncio.run(run())


def test_backfill_permanent_error_and_cutoff(monkeypatch):
    async def run():
        ctx, meta = context()
        ctx.app.cfg.tg_monitor.backfill_scan_limit = 300
        old = meta['tg_last_seen'] = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        ctx.tg_health = _HealthState()
        yielded = []
        class Client:
            async def iter_messages(self, ent, limit):
                if ent == 'bad':
                    raise ValueError('private')
                for i in range(200):
                    yielded.append(i)
                    yield SimpleNamespace(date=datetime.now(UTC) - timedelta(minutes=31 if i == 110 else 1),
                                          message='')
        monkeypatch.setattr('part_tg_monitor.asyncio.sleep', AsyncMock())
        await _backfill(ctx, Client(), None, set(), ['bad', 'good'])
        assert len(yielded) == 111 and meta['tg_last_seen'] != old
        assert not ctx.tg_health.backfill_incomplete
    asyncio.run(run())


def test_backfill_flood_stops_and_schedules_retry(monkeypatch):
    async def run():
        ctx, meta = context()
        old = meta['tg_last_seen'] = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        ctx.tg_health = _HealthState()
        calls, backoffs = [], []
        class Client:
            async def iter_messages(self, ent, limit):
                calls.append(ent)
                raise ValueError('flood')
                yield
        monkeypatch.setattr('part_tg_monitor.flood_seconds', lambda exc: 42)
        monkeypatch.setattr('part_tg_monitor.set_flood_backoff', lambda ctx, secs: backoffs.append(secs))
        await _backfill(ctx, Client(), None, set(), ['bad', 'good'])
        assert calls == ['bad'] and backoffs == [42] and meta['tg_last_seen'] == old
        assert ctx.tg_health.next_backfill_retry > datetime.now(UTC)
        assert ctx.tg_health.backfill_failures == 1
        await _backfill(ctx, Client(), None, set(), ['bad'])
        assert ctx.tg_health.next_backfill_retry > datetime.now(UTC) + timedelta(minutes=39)
        assert ctx.tg_health.backfill_failures == 2
    asyncio.run(run())


def test_backfill_stops_when_shared_flood_backoff_starts(monkeypatch):
    async def run():
        ctx, meta = context()
        old = meta['tg_last_seen'] = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        state = ctx.tg_health = _HealthState()
        calls = []
        monkeypatch.setattr('time.monotonic', lambda: 1000.0)
        deadline = datetime.now(UTC) + timedelta(hours=1)

        class Client:
            async def iter_messages(self, ent, limit):
                calls.append(ent)
                ctx.tg_flood_until = time.monotonic() + 3600
                yield SimpleNamespace(date=datetime.now(UTC), message='')

        monkeypatch.setattr('part_tg_monitor.asyncio.sleep', AsyncMock())
        await _backfill(ctx, Client(), None, set(), ['first', 'second'])
        assert calls == ['first']
        assert meta['tg_last_seen'] == old
        assert state.backfill_incomplete
        assert state.next_backfill_retry >= deadline
    asyncio.run(run())


def test_flood_backoff_blocks_backfills_until_deadline(monkeypatch):
    async def run():
        ctx, meta = context()
        old = meta['tg_last_seen'] = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        state = ctx.tg_health = _HealthState()
        clock = [1000.0]
        monkeypatch.setattr('time.monotonic', lambda: clock[0])
        calls = []
        class Client:
            def is_connected(self):
                return True

            async def get_me(self):
                pass

            async def iter_messages(self, ent, limit):
                calls.append(ent)
                if len(calls) == 1:
                    raise ValueError('flood')
                yield SimpleNamespace(date=datetime.now(UTC), message='')

        monkeypatch.setattr('part_tg_monitor.flood_seconds', lambda exc: 3600)
        monkeypatch.setattr('part_tg_monitor.asyncio.sleep', AsyncMock())
        client = Client()
        await _backfill(ctx, client, None, set(), ['channel'])
        assert state.next_backfill_retry > datetime.now(UTC) + timedelta(minutes=59)
        clock[0] += 1200
        state.next_backfill_retry = datetime.now(UTC) - timedelta(seconds=1)
        async def resume():
            await _backfill(ctx, client, None, set(), ['channel'])
        await _health_tick(ctx, client, resume, state)
        assert state.backfill_task is None and calls == ['channel']
        await _backfill(ctx, client, None, set(), ['channel'])
        assert calls == ['channel'] and meta['tg_last_seen'] == old
        clock[0] = ctx.tg_flood_until + 1
        state.next_backfill_retry = datetime.now(UTC) - timedelta(seconds=1)
        await _health_tick(ctx, client, resume, state)
        await state.backfill_task
        assert calls == ['channel', 'channel'] and not state.backfill_incomplete
    asyncio.run(run())


@pytest.mark.parametrize('connected', [True, False])
def test_health_logs_ping_failure_reason(connected, caplog):
    async def run():
        ctx, _ = context()
        client = SimpleNamespace(is_connected=lambda: connected,
                                 get_me=AsyncMock(side_effect=OSError('ping broke')),
                                 disconnect=AsyncMock(), connect=AsyncMock(),
                                 is_user_authorized=AsyncMock(return_value=False))
        await _health_tick(ctx, client, AsyncMock(), _HealthState())
        assert ('OSError: ping broke' if connected else 'клиент отключён') in caplog.text
        assert caplog.text.count('пинг не прошёл') == 1
    asyncio.run(run())


def test_monitor_default_timeout():
    assert TgMonitorCfg().call_timeout_seconds == 90
    assert TgMonitorCfg(call_timeout_seconds=0.01).call_timeout_seconds == 0.01


def test_setup_startup_retry_and_resume_failure_notification(monkeypatch, caplog):
    async def run():
        import core.background as background
        import part_tg_monitor as monitor
        import part_tg_monitor.hashtag_discovery_io as hashtag_io
        import part_tg_monitor.post_search_io as post_search_io

        ctx, _ = context()
        ctx.background_ready = False
        ctx.app.settings = SimpleNamespace(tg_api_id=1, tg_api_hash='hash')
        ctx.app.cfg.onboard = SimpleNamespace(enabled=False)
        ctx.app.cfg.post_search = SimpleNamespace(enabled=False)
        ctx.app.cfg.tg_monitor.channels = ['channel']
        ctx.app.config_file_channels = {'channel'}
        client = SimpleNamespace(is_connected=lambda: False, connect=AsyncMock(side_effect=TimeoutError()),
                                 is_user_authorized=AsyncMock(return_value=True), get_dialogs=AsyncMock())
        monkeypatch.setattr(monitor, 'TelegramClient', lambda *args: client)
        monkeypatch.setattr(monitor, '_connect_with_retry', AsyncMock())
        monkeypatch.setattr(monitor, '_index_dialogs_by_username', lambda dialogs: {})
        monkeypatch.setattr(monitor, '_match_channels', lambda channels, dialogs: ([object()], []))
        monkeypatch.setattr(monitor, '_make_handler', lambda *args: None)
        monkeypatch.setattr(hashtag_io, 'register_hashtag_handlers', lambda ctx: None)
        monkeypatch.setattr(post_search_io, 'register_post_search_handlers', lambda ctx: None)
        monkeypatch.setattr(background, 'start_background_loop', lambda *args: None)
        await monitor.setup(ctx)
        callback = ctx.background_deferred['tg_startup_backfill'][1]
        background._run_callback(ctx, 'tg_startup_backfill', callback)
        await asyncio.gather(ctx.tg_health.backfill_task, return_exceptions=True)
        assert ctx.tg_health.backfill_incomplete
        assert not getattr(ctx, 'background_retry_tasks', set())
        assert client.connect.await_count == 1
        await ctx.tg_backfill()
        assert 'TimeoutError' in caplog.text
        assert 'timeout 0.03s' in ctx.notifier.send.await_args.args[0]
        assert 'после /resume' in ctx.notifier.send.await_args.args[0]
        assert ctx.tg_health.backfill_incomplete
        ctx.tg_health.next_backfill_retry = datetime.now(UTC) - timedelta(seconds=1)
        ping = SimpleNamespace(is_connected=lambda: True, get_me=AsyncMock())
        await _health_tick(ctx, ping, ctx.tg_backfill, ctx.tg_health)
        await ctx.tg_health.backfill_task
        assert client.connect.await_count == 3
        assert not getattr(ctx, 'background_retry_tasks', set())
    asyncio.run(run())


def test_unauthorized_and_failed_notification():
    async def run():
        ctx, _ = context()
        client = SimpleNamespace(is_connected=lambda: False, disconnect=AsyncMock(), connect=AsyncMock(),
                                 is_user_authorized=AsyncMock(return_value=False))
        state = _HealthState()
        ctx.notifier.send.side_effect = RuntimeError("offline")
        await _health_tick(ctx, client, AsyncMock(), state)
        await _health_tick(ctx, client, AsyncMock(), state)
        assert state.consecutive_failures == 2 and not state.reconnect_alerted
        ctx.notifier.send.side_effect = None
        await _health_tick(ctx, client, AsyncMock(), state)
        assert "part_tg_monitor.login" in ctx.notifier.send.await_args.args[0]
        assert state.reconnect_alerted
    asyncio.run(run())


def test_ping_does_not_move_marker_during_backfill():
    async def run():
        ctx, meta = context()
        meta['tg_last_seen'] = '2026-01-01T00:00:00+00:00'
        client = SimpleNamespace(is_connected=lambda: True, get_me=AsyncMock())
        await _health_tick(ctx, client, AsyncMock(), _HealthState(backfill_running=1))
        assert meta['tg_last_seen'] == '2026-01-01T00:00:00+00:00'
    asyncio.run(run())


def test_outage_during_backfill_retries_without_advancing_marker(monkeypatch):
    async def run():
        ctx, meta = context()
        old = meta['tg_last_seen'] = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        state = ctx.tg_health = _HealthState()
        processing, release = asyncio.Event(), asyncio.Event()

        class Client:
            connected = False

            def is_connected(self):
                return self.connected

            async def disconnect(self):
                pass

            async def connect(self):
                self.connected = True

            async def is_user_authorized(self):
                return True

            async def get_me(self):
                pass

            async def iter_messages(self, ent, limit):
                yield SimpleNamespace(date=datetime.now(UTC), message='post')

        async def process(*args, **kwargs):
            processing.set()
            await release.wait()
            return False

        monkeypatch.setattr('part_tg_monitor._process_message', process)
        client = Client()
        calls = 0

        async def resume():
            nonlocal calls
            calls += 1
            await _serialized_backfill(state, lambda: _backfill(ctx, client, None, set(), ['channel']))

        state.backfill_task = asyncio.create_task(resume())
        await processing.wait()
        await _health_tick(ctx, client, resume, state)
        assert state.outage_seq == 1 and calls == 1
        release.set()
        await state.backfill_task
        assert state.backfill_incomplete and meta['tg_last_seen'] == old
        assert state.next_backfill_retry <= datetime.now(UTC)
        await _health_tick(ctx, client, resume, state)
        await state.backfill_task
        assert calls == 2 and not state.backfill_incomplete
        assert meta['tg_last_seen'] != old
    asyncio.run(run())


@pytest.mark.parametrize('age,progress,alerted,expected', [
    (1, None, False, (None, None)), (1000, None, False, ('alert', 'connection')),
    (1, 1000, False, ('alert', 'backfill_stuck')), (1, None, True, ('recovered', None)),
    (1000, 1, False, ('alert', 'connection')), (1000, None, True, (None, None)),
])
def test_pulse_verdict(age, progress, alerted, expected):
    now = datetime.now(UTC)
    seen = now - timedelta(seconds=age)
    assert _pulse_verdict(now, seen, progress, 15, alerted) == expected


def test_pulse_alert_and_recovery():
    async def run():
        ctx, meta = context()
        state = _HealthState(last_pulse=datetime.now(UTC) - timedelta(hours=1))
        await _pulse_tick(ctx, state)
        await _pulse_tick(ctx, state)
        assert state.pulse_alerted and ctx.notifier.send.await_count == 1
        state.last_pulse = datetime.now(UTC)
        await _pulse_tick(ctx, state)
        await _pulse_tick(ctx, state)
        assert not state.pulse_alerted and ctx.notifier.send.await_count == 2
        ctx.monitoring_active = False
        await _pulse_tick(ctx, state)
        assert ctx.notifier.send.await_count == 2
    asyncio.run(run())


def test_pulse_suppresses_connection_alert_already_sent_by_health():
    async def run():
        ctx, _ = context()
        state = _HealthState(reconnect_alerted=True, last_pulse=datetime.now(UTC) - timedelta(hours=1))
        await _pulse_tick(ctx, state)
        assert not state.pulse_alerted
        ctx.notifier.send.assert_not_awaited()
        state.reconnect_alerted = False
        await _pulse_tick(ctx, state)
        assert state.pulse_alerted
        ctx.notifier.send.assert_awaited_once()
    asyncio.run(run())


def test_paused_pulse_refreshes_timestamp_before_resume():
    async def run():
        ctx, _ = context()
        state = _HealthState(pulse_alerted=True, last_pulse=datetime.now(UTC) - timedelta(hours=3))
        ctx.monitoring_active = False
        before = datetime.now(UTC)
        await _pulse_tick(ctx, state)
        assert state.last_pulse >= before and not state.pulse_alerted
        ctx.monitoring_active = True
        await _pulse_tick(ctx, state)
        ctx.notifier.send.assert_not_awaited()
    asyncio.run(run())


def test_backfill_timeout_and_window_warning(monkeypatch):
    async def run():
        ctx, meta = context()
        ctx.tg_health = _HealthState(backfill_running=1)
        old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        meta['tg_last_seen'] = old
        calls = []
        class Client:
            async def iter_messages(self, ent, limit):
                calls.append((ent, limit))
                if ent == 'bad':
                    await asyncio.Event().wait()
                else:
                    for _ in range(limit):
                        yield SimpleNamespace(date=datetime.now(UTC), message='')
        monkeypatch.setattr('part_tg_monitor.asyncio.sleep', AsyncMock())
        await _backfill(ctx, Client(), None, set(), ['bad', 'good'])
        assert calls == [('bad', 2), ('good', 2)]
        assert meta['tg_last_seen'] == old
        ctx.tg_health.backfill_running = 0
        ping = SimpleNamespace(is_connected=lambda: True, get_me=AsyncMock())
        await _health_tick(ctx, ping, AsyncMock(), ctx.tg_health)
        assert meta['tg_last_seen'] == old
        text = ctx.notifier.send.await_args.args[0]
        assert 'окна догона (1 ч)' in text and 'лимита (2)' in text
    asyncio.run(run())
