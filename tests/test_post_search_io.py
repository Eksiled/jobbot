import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import PostSearchDiscoveryCfg
from core.db import DB
from part_tg_monitor import post_search_io as io
from part_tg_monitor.post_search import build_card


class FakeDB:
    def __init__(self):
        self.meta = {}
        self.actions = []
        self.enqueued = []
        self.catalog = []
        self.onboard_rows = []

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value

    def log(self, module, action, **kwargs):
        self.actions.append((module, action, kwargs))

    def post_search_action_count_since(self, action, since):
        return sum(entry[1] == action for entry in self.actions)

    def insert_hashtag_catalog_channel(self, name, **fields):
        self.catalog.append((name, fields))

    def onboard_enqueue_with_peer(self, rows):
        self.enqueued.extend(rows)
        return len(rows)

    def onboard_list(self):
        return list(self.onboard_rows)

    def catalog_tier(self, name):
        return None


def context():
    cfg = SimpleNamespace(post_search=PostSearchDiscoveryCfg(page_delay_seconds=[0, 0]),
                          tg_monitor=SimpleNamespace(call_timeout_seconds=90),
                          general=SimpleNamespace(timezone='UTC'))
    return SimpleNamespace(db=FakeDB(), app=SimpleNamespace(cfg=cfg),
                           tg_onboard_lock=asyncio.Lock(), log=logging.getLogger(__name__),
                           notifier=SimpleNamespace(send=AsyncMock()))


def stats():
    return dict(queries=0, pages=0, posts=0, remains_before=None, remains_after=None)


def page(date):
    chat = SimpleNamespace(id=1, access_hash=2, username='example', title='HR', broadcast=True)
    msg = SimpleNamespace(id=5, peer_id=SimpleNamespace(channel_id=1), date=date,
                          views=100, message='Вакансия рекрутер')
    return SimpleNamespace(messages=[msg], chats=[chat], next_rate=1)


def test_quota_zero_stops_before_search(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(0, None)))
        client = AsyncMock()
        counts = stats()
        rows, stop = await io.search_query(ctx, client, 'рекрутер', counts)
        assert not rows and stop == 'quota'
        assert counts['quota_wait_till'] is None
        io._check_flood_locked.assert_awaited_once()
        client.assert_not_awaited()

    asyncio.run(scenario())


def test_flood_check_parses_wait_till():
    from part_tg_monitor import hashtag_discovery_io as flood_io

    async def scenario():
        stamp = datetime(2026, 11, 13, 18, 40, tzinfo=UTC)
        client = AsyncMock(return_value=SimpleNamespace(remains=3, wait_till=int(stamp.timestamp())))
        assert await flood_io._check_flood_locked(client) == (3, stamp)
        assert await flood_io._check_remains_locked(client) == 3
        for value in (0, None, 'bad'):
            client.return_value.wait_till = value
            assert await flood_io._check_flood_locked(client) == (3, None)
        client.return_value.wait_till = stamp
        assert await flood_io._check_flood_locked(client) == (3, stamp)

    asyncio.run(scenario())


def test_retry_decisions():
    from zoneinfo import ZoneInfo

    tz = ZoneInfo('Asia/Dubai')
    day = datetime(2026, 11, 13).date()
    now = datetime(2026, 11, 13, 10, tzinfo=UTC)
    daily = now + timedelta(hours=10)
    wait = now + timedelta(hours=1)
    at = io._retry_at(wait, day, tz, 120)
    assert at == wait + timedelta(seconds=120)
    assert io._retry_at(datetime(2026, 11, 14, 9, tzinfo=UTC), day, tz, 60) is None
    entry = {'at': at.isoformat(), 'day': day.isoformat()}
    assert io._next_wake(now, daily, entry, tz, 120) == (at, 'retry')
    assert io._next_wake(at + timedelta(seconds=1), daily, entry, tz, 120)[1] == 'retry'
    assert io._next_wake(now, now + timedelta(minutes=1), entry, tz, 120)[1] == 'drop'
    assert io._next_wake(datetime(2026, 11, 14, 9, tzinfo=UTC), daily, entry, tz, 120)[1] == 'invalid'
    assert io._next_wake(now, daily, {'at': 'bad'}, tz, 120)[1] == 'invalid'
    assert io._next_wake(now, daily, None, tz, 120) == (daily, 'daily')
    assert io._next_wake(now, daily, {}, tz, 120) == (daily, 'invalid')


def test_retry_bound_is_local_noon_after_dst_change():
    from zoneinfo import ZoneInfo

    tz = ZoneInfo('Europe/Berlin')
    day = datetime(2026, 3, 28).date()
    assert io._retry_bound(day, tz) == datetime(2026, 3, 29, 12, tzinfo=tz).astimezone(UTC)


def test_retry_loop_consumes_retry_and_does_not_chain(monkeypatch):
    async def scenario():
        ctx = context()
        base = datetime(2026, 11, 13, tzinfo=UTC)

        class Clock(datetime):
            current = base

            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

        async def sleep(seconds):
            Clock.current += timedelta(seconds=seconds)

        calls = []

        async def run(ctx, client):
            calls.append((Clock.current, ctx.db.get_meta(io._RETRY_KEY)))
            if len(calls) == 3:
                raise RuntimeError('done')
            return {'stopped': 'quota', 'queries': 0,
                    'quota_wait_till': (Clock.current + timedelta(hours=1)).isoformat()}

        monkeypatch.setattr(io, 'datetime', Clock)
        monkeypatch.setattr(io.random, 'uniform', lambda a, b: 60 if a == 60 else 0)
        monkeypatch.setattr(io.asyncio, 'sleep', sleep)
        monkeypatch.setattr(io, 'mark_progress', lambda *args, **kwargs: None)
        monkeypatch.setattr(io, 'run_post_search', run)
        with pytest.raises(RuntimeError, match='done'):
            await io.post_search_loop(ctx, object())
        assert calls[1][0] - calls[0][0] == timedelta(hours=1, minutes=1)
        assert not calls[1][1] and not calls[2][1]
        assert calls[2][0] - calls[1][0] > timedelta(hours=1)

    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['future', 'past', 'expired', 'corrupt', 'empty', 'wrong_type'])
def test_retry_restart(monkeypatch, caplog, kind):
    async def scenario():
        ctx = context()
        base = datetime(2026, 11, 13, 0, tzinfo=UTC)

        class Clock(datetime):
            current = base

            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

        if kind in ('corrupt', 'empty', 'wrong_type'):
            ctx.db.set_meta(io._RETRY_KEY, {'corrupt': '{bad', 'empty': '{}', 'wrong_type': 'null'}[kind])
        else:
            at = base + timedelta(minutes=10 if kind == 'future' else -10)
            day = (base - timedelta(days=3) if kind == 'expired' else base).date()
            io._save_json(ctx, io._RETRY_KEY, {'at': at.isoformat(), 'day': day.isoformat()})

        async def sleep(seconds):
            Clock.current += timedelta(seconds=seconds)

        async def run(ctx, client):
            assert not ctx.db.get_meta(io._RETRY_KEY)
            raise RuntimeError('done')

        monkeypatch.setattr(io, 'datetime', Clock)
        monkeypatch.setattr(io.random, 'uniform', lambda a, b: 60 if a == 60 else 0)
        monkeypatch.setattr(io.asyncio, 'sleep', sleep)
        monkeypatch.setattr(io, 'mark_progress', lambda *args, **kwargs: None)
        monkeypatch.setattr(io, 'run_post_search', run)
        with pytest.raises(RuntimeError, match='done'):
            await io.post_search_loop(ctx, object())
        elapsed = Clock.current - base
        if kind == 'future':
            assert elapsed == timedelta(minutes=10)
        elif kind == 'past':
            assert elapsed == timedelta(minutes=1)
        else:
            assert elapsed > timedelta(minutes=10)
            assert 'invalid' in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize('wait,expected', [
    ('2026-11-13T18:40:00+00:00', '13.11 22:40'),
    (None, 'Telegram не сообщил'),
])
def test_manual_quota_message(monkeypatch, wait, expected):
    async def scenario():
        ctx = context()
        ctx.app.cfg.general.timezone = 'Asia/Dubai'
        handlers = []

        def register(*args):
            def decorator(handler):
                handlers.append(handler)
                return handler
            return decorator

        ctx.notifier.dp = SimpleNamespace(callback_query=register, message=register)
        ctx.notifier.owner_id = 1
        ctx.tg_client = object()
        result = dict(queries=0, pages=0, posts=0, hits=0, candidates=0,
                      previewed=0, carded=0, stopped='quota', quota_wait_till=wait)
        monkeypatch.setattr(io, 'run_post_search', AsyncMock(return_value=result))
        io.register_post_search_handlers(ctx)
        await handlers[1](SimpleNamespace(answer=AsyncMock()))
        await next(iter(io._MANUAL_TASKS))
        assert expected in ctx.notifier.send.await_args.args[0]
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_quota_wait_is_recorded(monkeypatch):
    async def scenario():
        ctx = context()
        wait = datetime(2026, 11, 13, 18, 40, tzinfo=UTC)
        check = AsyncMock(return_value=(0, wait))
        monkeypatch.setattr(io, '_check_flood_locked', check)
        counts = stats()
        _, stop = await io.search_query(ctx, object(), 'query', counts)
        assert stop == 'quota' and counts['quota_wait_till'] == wait.isoformat()
        check.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize('wait,warning', [
    (None, 'quota 0 without wait_till'),
    ('2026-11-16T00:00:00+00:00', 'quota retry exceeds bound'),
])
def test_daily_quota_without_usable_wait_does_not_schedule(monkeypatch, caplog, wait, warning):
    async def scenario():
        ctx = context()
        base = datetime(2026, 11, 13, tzinfo=UTC)

        class Clock(datetime):
            current = base

            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

        async def sleep(seconds):
            Clock.current += timedelta(seconds=seconds)

        calls = 0

        async def run(ctx, client):
            nonlocal calls
            calls += 1
            if calls == 2:
                assert not ctx.db.get_meta(io._RETRY_KEY)
                raise RuntimeError('done')
            return {'stopped': 'quota', 'queries': 0, 'quota_wait_till': wait}

        monkeypatch.setattr(io, 'datetime', Clock)
        monkeypatch.setattr(io.random, 'uniform', lambda a, b: 60 if a == 60 else 0)
        monkeypatch.setattr(io.asyncio, 'sleep', sleep)
        monkeypatch.setattr(io, 'mark_progress', lambda *args, **kwargs: None)
        monkeypatch.setattr(io, 'run_post_search', run)
        with pytest.raises(RuntimeError, match='done'):
            await io.post_search_loop(ctx, object())
        assert warning in caplog.text

    asyncio.run(scenario())


def test_daily_quota_after_queries_does_not_schedule(monkeypatch, caplog):
    async def scenario():
        import logging

        ctx = context()
        base = datetime(2026, 11, 13, tzinfo=UTC)

        class Clock(datetime):
            current = base

            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

        async def sleep(seconds):
            Clock.current += timedelta(seconds=seconds)

        monkeypatch.setattr(io, 'datetime', Clock)
        monkeypatch.setattr(io.random, 'uniform', lambda a, b: 60 if a == 60 else 0)
        monkeypatch.setattr(io.asyncio, 'sleep', sleep)
        monkeypatch.setattr(io, 'mark_progress', lambda *args, **kwargs: None)
        calls = 0

        async def run_once(ctx, client):
            nonlocal calls
            calls += 1
            if calls == 2:
                assert not ctx.db.get_meta(io._RETRY_KEY)
                raise RuntimeError('done')
            return {'stopped': 'quota', 'queries': 2,
                    'quota_wait_till': (Clock.current + timedelta(hours=1)).isoformat()}

        monkeypatch.setattr(io, 'run_post_search', run_once)
        with caplog.at_level(logging.INFO), pytest.raises(RuntimeError, match='done'):
            await io.post_search_loop(ctx, object())
        assert '[tg_post_search] quota exhausted after 2 queries; no retry' in caplog.text

    asyncio.run(scenario())


def test_paid_guard_stops_first_page(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(10, None)))
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[8]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'paid' and ctx.db.get_meta('post_search_paid_guard')
        assert client.await_count == 1
        ctx.notifier.send.assert_awaited_once()

    asyncio.run(scenario())


def test_paging_stops_on_oldest_post(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(10, None)))
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[9]))
        client = AsyncMock(return_value=page(datetime.now(UTC) - timedelta(days=61)))
        counts = stats()
        rows, stop = await io.search_query(ctx, client, 'рекрутер', counts)
        assert stop is None and client.await_count == 1
        assert not rows and counts['posts'] == 0

    asyncio.run(scenario())


def test_flood_stops_and_sets_backoff(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(side_effect=RuntimeError('flood')))
        monkeypatch.setattr(io, 'flood_seconds', lambda exc: 42)
        backoff = []
        monkeypatch.setattr(io, 'set_flood_backoff', lambda ctx, seconds: backoff.append(seconds))
        _, stop = await io.search_query(ctx, AsyncMock(), 'рекрутер', stats())
        assert stop == 'flood' and backoff == [42]

    asyncio.run(scenario())


def test_choices_persist_peer_and_rejection():
    async def scenario():
        ctx = context()
        candidate = dict(username='example', peer_id=1, access_hash=2, title='HR',
                         posts_in_preview=3, hr_vacancy_share=0.5, avg_views=100)
        io._save_json(ctx, 'post_search_pending', {'example': candidate, 'other': candidate})
        assert await io.handle_post_search_choice(ctx, 'add', 'example') == 'добавлен в чтение'
        assert ctx.db.enqueued == [('example', 50.0, 1, 2)]
        assert ctx.db.catalog[0][1]['source'] == 'tg_post_search'
        await io.handle_post_search_choice(ctx, 'no', 'other')
        assert io._read_json(ctx, 'post_search_rejected', list) == ['other']
        assert not io._read_json(ctx, 'post_search_pending', dict)

    asyncio.run(scenario())


def test_card_escapes_text_and_has_owner_choice_buttons():
    candidate = dict(username='example', title='<HR>', distinct_queries=2, hits=3,
                     hr_vacancy_share=0.5, remote_share=0, ad_share=0,
                     last_post_date='2026-11-10', language='ru', examples=['<job>'])
    text, buttons = build_card([candidate])
    assert '&lt;HR&gt;' in text and '&lt;job&gt;' in text
    assert 'язык: ru' in text
    assert buttons[0][0][1] == 'psd:add:example'
    assert buttons[0][1][1] == 'psd:no:example'

def test_later_page_quota_drop_triggers_guard(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(10, None)))
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[9, 9, 8]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'paid' and client.await_count == 2
        assert ctx.db.get_meta('post_search_paid_guard') == 'paid'

    asyncio.run(scenario())


def test_quota_changed_between_pages_stops_without_guard(monkeypatch, caplog):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(10, None)))
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[9, 8]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'quota_changed' and client.await_count == 1
        assert not ctx.db.get_meta('post_search_paid_guard')
        assert 'quota changed between pages' in caplog.text

    asyncio.run(scenario())


def test_zero_quota_can_continue_when_unchanged(monkeypatch):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.max_pages = 2
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(1, None)))
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[0, 0, 0]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop is None and client.await_count == 2
        assert not ctx.db.get_meta('post_search_paid_guard')

    asyncio.run(scenario())


def test_paid_rpc_error_triggers_guard(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(10, None)))
        client = AsyncMock(side_effect=RuntimeError('STARS_REQUIRED'))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'paid' and ctx.db.get_meta('post_search_paid_guard') == 'paid'
        ctx.notifier.send.assert_awaited_once()

    asyncio.run(scenario())


def test_invalid_meta_defaults_and_resets_pending(caplog):
    ctx = context()
    ctx.db.set_meta('post_search_pending', '[1]')
    ctx.db.set_meta('post_search_rejected', '{broken')
    assert io._read_json(ctx, 'post_search_pending', dict) == {}
    assert ctx.db.get_meta('post_search_pending') == '{}'
    assert io._read_json(ctx, 'post_search_rejected', list) == []
    assert 'invalid post_search_pending' in caplog.text
    assert 'invalid post_search_rejected' in caplog.text


def test_card_sent_skips_previews(monkeypatch):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.queries = []
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=None, channels=[])
        ctx.app.cfg.hashtag = SimpleNamespace(min_views=20, broadcast_min_channels=3)
        ctx.db.onboard_list = lambda: []
        ctx.db.log('tg_post_search', 'card_sent')
        fetch = AsyncMock()
        monkeypatch.setattr(io, 'fetch_preview', fetch)
        monkeypatch.setattr(io, 'aggregate_hits', lambda *args, **kwargs: [])
        result = await io.run_post_search(ctx, object())
        assert result['stopped'] == 'card_already_sent'
        fetch.assert_not_called()

    asyncio.run(scenario())


def test_catalog_tier_lookup(tmp_path):
    db = DB(tmp_path / 'catalog.sqlite')
    db.upsert_catalog_channel('example', tier='keep')
    assert db.catalog_tier('@EXAMPLE') == 'keep'
    assert db.catalog_tier('missing') is None


def test_manual_search_runs_in_background_and_rejects_duplicate(monkeypatch):
    async def scenario():
        ctx = context()
        handlers = []

        def register(*args):
            def decorator(handler):
                handlers.append(handler)
                return handler
            return decorator

        ctx.notifier.dp = SimpleNamespace(callback_query=register, message=register)
        ctx.notifier.owner_id = 1
        ctx.tg_client = object()
        release = asyncio.Event()

        async def search(ctx, client):
            await release.wait()
            return dict(queries=1, pages=2, posts=3, hits=4, candidates=5,
                        previewed=6, carded=7, stopped=None)

        monkeypatch.setattr(io, 'run_post_search', search)
        io.register_post_search_handlers(ctx)
        message = SimpleNamespace(answer=AsyncMock())
        await asyncio.wait_for(handlers[1](message), timeout=1)
        message.answer.assert_awaited_with('Поиск по постам запущен…')
        await handlers[1](message)
        message.answer.assert_awaited_with('Поиск по постам уже идёт')
        task = next(iter(io._MANUAL_TASKS))
        release.set()
        await task
        summary = ctx.notifier.send.await_args.args[0]
        assert all(value in summary for value in ('запросов: 1', 'страниц: 2', 'постов: 3',
                   'совпадений: 4', 'кандидатов: 5', 'превью: 6', 'в карточке: 7',
                   'остановка: нет'))
        await asyncio.sleep(0)
        assert not io._MANUAL_TASKS

    asyncio.run(scenario())


def test_manual_search_reports_exception(monkeypatch):
    async def scenario():
        ctx = context()
        handlers = []

        def register(*args):
            def decorator(handler):
                handlers.append(handler)
                return handler
            return decorator

        ctx.notifier.dp = SimpleNamespace(callback_query=register, message=register)
        ctx.notifier.owner_id = 1
        ctx.tg_client = object()
        monkeypatch.setattr(io, 'run_post_search', AsyncMock(side_effect=RuntimeError('failed')))
        io.register_post_search_handlers(ctx)
        await handlers[1](SimpleNamespace(answer=AsyncMock()))
        await next(iter(io._MANUAL_TASKS))
        ctx.notifier.send.assert_awaited_once_with('Ошибка поиска по постам')
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_request_cancellation_keeps_first_page(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(return_value=(10, None)))
        monkeypatch.setattr(io, '_check_remains_locked',
                            AsyncMock(side_effect=[9, asyncio.CancelledError()]))
        rows, stop = await io.search_query(
            ctx, AsyncMock(return_value=page(datetime.now(UTC))), 'рекрутер', stats())
        assert len(rows) == 1
        assert rows[0]['query'] == 'рекрутер'
        assert stop == 'network'

    asyncio.run(scenario())


def test_connection_error_is_network_stop(monkeypatch):
    async def scenario():
        monkeypatch.setattr(io, '_check_flood_locked', AsyncMock(side_effect=ConnectionError()))
        rows, stop = await io.search_query(context(), AsyncMock(), 'рекрутер', stats())
        assert rows == [] and stop == 'network'

    asyncio.run(scenario())


def test_task_cancellation_propagates(monkeypatch):
    async def scenario():
        entered = asyncio.Event()
        never = asyncio.Event()

        async def check(client, timeout):
            assert timeout == 90
            entered.set()
            await never.wait()

        monkeypatch.setattr(io, '_check_flood_locked', check)
        task = asyncio.create_task(io.search_query(context(), AsyncMock(), 'рекрутер', stats()))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


@pytest.mark.parametrize('stop', ['network', 'error'])
def test_partial_run_aggregates_and_saves_stop(monkeypatch, tmp_path, stop):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.queries = ['рекрутер']
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=None, channels=[])
        ctx.app.cfg.hashtag = SimpleNamespace(min_views=20, broadcast_min_channels=3)
        ctx.db.onboard_list = lambda: []
        ctx.db.catalog_tier = lambda name: None
        rows = [{'query': 'рекрутер'}]
        received = []
        monkeypatch.setattr(io, 'search_query', AsyncMock(return_value=(rows, stop)))
        monkeypatch.setattr(io, 'aggregate_hits',
                            lambda found, *args, **kwargs: received.append(found) or [])
        monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'missing')
        result = await io.run_post_search(ctx, object())
        assert received == [rows]
        assert result['stopped'] == stop
        assert json.loads(ctx.db.get_meta('post_search_last_run'))['stopped'] == stop

    asyncio.run(scenario())


def test_flood_run_skips_aggregation(monkeypatch):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.queries = ['рекрутер']
        monkeypatch.setattr(io, 'search_query', AsyncMock(return_value=([{'id': 1}], 'flood')))
        aggregate = AsyncMock()
        monkeypatch.setattr(io, 'aggregate_hits', aggregate)
        result = await io.run_post_search(ctx, object())
        assert result['stopped'] == 'flood'
        aggregate.assert_not_called()

    asyncio.run(scenario())


def test_partial_alert_retries_and_clears_pending():
    async def scenario():
        ctx = context()
        counts = dict(stopped=None, queries=1, pages=2, posts=3, candidates=4, carded=5,
                      remains_before=10, remains_after=9)
        await io._alert_partial_run(ctx, counts)
        ctx.notifier.send.assert_not_awaited()
        assert not ctx.db.get_meta('post_search_run_alert_pending')
        counts['stopped'] = 'network'
        ctx.notifier.send.side_effect = RuntimeError('offline')
        await io._alert_partial_run(ctx, counts)
        pending = ctx.db.get_meta('post_search_run_alert_pending')
        assert pending and 'обрыв связи' in pending
        ctx.notifier.send.side_effect = None
        assert await io.send_run_alert_pending(ctx)
        ctx.notifier.send.assert_awaited_with(pending)
        assert ctx.db.get_meta('post_search_run_alert_pending') == ''

    asyncio.run(scenario())


def test_partial_alert_appends_to_unsent_alert():
    async def scenario():
        ctx = context()
        ctx.notifier.send.side_effect = RuntimeError('offline')
        counts = dict(stopped='network', queries=1, pages=2, posts=3, candidates=4, carded=5,
                      remains_before=10, remains_after=9)
        await io._alert_partial_run(ctx, counts)
        first = ctx.db.get_meta('post_search_run_alert_pending')
        counts['stopped'] = 'error'
        await io._alert_partial_run(ctx, counts)
        pending = ctx.db.get_meta('post_search_run_alert_pending')
        assert pending.startswith(first + '\n\n')
        assert 'прерван (ошибка)' in pending
        assert ctx.notifier.send.await_count == 2

    asyncio.run(scenario())


def test_manual_partial_summary_retries(monkeypatch, tmp_path):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.queries = ['рекрутер']
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=None, channels=[])
        ctx.app.cfg.hashtag = SimpleNamespace(min_views=20, broadcast_min_channels=3)
        ctx.db.onboard_list = lambda: []
        ctx.db.log('tg_post_search', 'card_sent')
        monkeypatch.setattr(io, 'search_query', AsyncMock(return_value=([], 'network')))
        monkeypatch.setattr(io, 'aggregate_hits', lambda *args, **kwargs: [])
        monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'missing')
        handlers = []

        def register(*args):
            def decorator(handler):
                handlers.append(handler)
                return handler
            return decorator

        ctx.notifier.dp = SimpleNamespace(callback_query=register, message=register)
        ctx.notifier.owner_id = 1
        ctx.tg_client = object()
        ctx.notifier.send.side_effect = RuntimeError('offline')
        io.register_post_search_handlers(ctx)
        await handlers[1](SimpleNamespace(answer=AsyncMock()))
        await next(iter(io._MANUAL_TASKS))
        saved = json.loads(ctx.db.get_meta('post_search_last_run'))
        assert saved['stopped'] == 'network' and saved['card_already_sent'] is True
        pending = ctx.db.get_meta('post_search_run_alert_pending')
        assert 'Поиск по постам завершён' in pending
        assert 'обрыв связи' in pending and 'карточка уже была сегодня' in pending
        await io._alert_partial_run(ctx, saved)
        assert 'Карточка уже была сегодня.' in ctx.db.get_meta('post_search_run_alert_pending')
        ctx.notifier.send.side_effect = None
        assert await io.send_run_alert_pending(ctx)
        assert ctx.db.get_meta('post_search_run_alert_pending') == ''
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_concurrent_run_alert_sends_pending_once(monkeypatch):
    async def scenario():
        monkeypatch.setattr(io, '_ALERT_SEND_LOCK', asyncio.Lock())
        ctx = context()
        key = 'post_search_run_alert_pending'
        ctx.db.set_meta(key, 'pending')

        async def slow_send(text):
            await asyncio.sleep(0.01)

        ctx.notifier.send.side_effect = slow_send
        results = await asyncio.gather(io.send_run_alert_pending(ctx), io.send_run_alert_pending(ctx))
        assert results == [True, False]
        ctx.notifier.send.assert_awaited_once_with('pending')
        assert ctx.db.get_meta(key) == ''

    asyncio.run(scenario())


def test_run_alert_preserves_concurrent_changes():
    async def scenario():
        ctx = context()
        key = 'post_search_run_alert_pending'
        ctx.db.set_meta(key, 'first')

        async def append(text):
            ctx.db.set_meta(key, text + '\n\nsecond')

        ctx.notifier.send.side_effect = append
        assert await io.send_run_alert_pending(ctx)
        assert ctx.db.get_meta(key) == 'second'
        ctx.notifier.send.side_effect = lambda text: ctx.db.set_meta(key, 'rewritten')
        assert await io.send_run_alert_pending(ctx)
        assert ctx.db.get_meta(key) == 'rewritten'

    asyncio.run(scenario())


def test_run_alert_caps_entries_and_accumulates_dropped():
    async def scenario():
        ctx = context()
        ctx.notifier.send.side_effect = RuntimeError('offline')
        key = 'post_search_run_alert_pending'
        for index in range(15):
            await io._queue_run_alert(ctx, f'alert {index}')
        pending = ctx.db.get_meta(key)
        entries = pending.split('\n\n')
        assert 'ещё 5' in entries[0] and len(entries[1:]) == 10
        assert entries[-1] == 'alert 14' and len(pending) <= io._ALERT_MAX_CHARS
        ctx.db.set_meta(key, '')
        for index in range(5):
            await io._queue_run_alert(ctx, f'{index}' * 1500)
        pending = ctx.db.get_meta(key)
        assert 'ещё 3' in pending and pending.endswith('4' * 1500)
        assert len(pending) <= io._ALERT_MAX_CHARS
        await io._queue_run_alert(ctx, 'x' * 10000)
        pending = ctx.db.get_meta(key)
        assert 'ещё 5' in pending and pending.endswith('…')
        assert len(pending) <= io._ALERT_MAX_CHARS
        ctx.db.set_meta(key, '')
        await io._queue_run_alert(ctx, 'x' * 10000)
        pending = ctx.db.get_meta(key)
        assert len(pending) == io._ALERT_MAX_CHARS and pending.endswith('…')

    asyncio.run(scenario())


def test_run_alert_limits_legacy_send():
    async def scenario():
        ctx = context()
        ctx.db.set_meta('post_search_run_alert_pending', 'x' * 10000)
        assert await io.send_run_alert_pending(ctx)
        sent = ctx.notifier.send.await_args.args[0]
        assert sent == '…' + 'x' * 4000
        assert ctx.db.get_meta('post_search_run_alert_pending') == ''

    asyncio.run(scenario())


def test_removed_channels_read_error_reports_prior_card(monkeypatch):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.queries = []
        ctx.db.log('tg_post_search', 'card_sent')
        path = SimpleNamespace(exists=lambda: True, read_text=Mock(side_effect=OSError('unavailable')))
        monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', path)
        result = await io.run_post_search(ctx, object())
        assert result['stopped'] == 'error'
        assert result['card_already_sent'] is True

    asyncio.run(scenario())


def test_processing_error_overrides_network_stop(monkeypatch, tmp_path):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.queries = ['рекрутер']
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=None, channels=[])
        ctx.db.onboard_list = lambda: []
        ctx.app.cfg.hashtag = SimpleNamespace(min_views=20, broadcast_min_channels=3)
        monkeypatch.setattr(io, 'search_query', AsyncMock(return_value=([], 'network')))
        monkeypatch.setattr(io, 'aggregate_hits', lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError('processing failed')))
        monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'missing')
        with pytest.raises(RuntimeError, match='processing failed'):
            await io.run_post_search(ctx, object())
        assert json.loads(ctx.db.get_meta('post_search_last_run'))['stopped'] == 'error'

    asyncio.run(scenario())


def test_loop_alerts_and_propagates_processing_error(monkeypatch):
    async def scenario():
        ctx = context()
        ctx.notifier.send.side_effect = RuntimeError('offline')
        monkeypatch.setattr(io, 'mark_progress', lambda *args, **kwargs: None)
        monkeypatch.setattr(io.asyncio, 'sleep', AsyncMock())

        async def fail_run(ctx, client):
            io._save_json(ctx, 'post_search_last_run', dict(queries=1, pages=2, posts=3))
            raise RuntimeError('processing failed')

        monkeypatch.setattr(io, 'run_post_search', fail_run)
        with pytest.raises(RuntimeError, match='processing failed'):
            await io.post_search_loop(ctx, object())
        pending = ctx.db.get_meta('post_search_run_alert_pending')
        assert 'упал при обработке (RuntimeError)' in pending
        assert 'запросов 1, страниц 2, постов 3' in pending

    asyncio.run(scenario())


def found(name, peer_id, queries=1):
    return dict(username=name, peer_id=peer_id, access_hash=peer_id * 10, title=f'HR {name}',
                hits=2, distinct_queries=queries, avg_views=100, max_views=150,
                last_hit_date='2026-11-10', examples=['Вакансия рекрутер'])


def autoadd_context(monkeypatch, tmp_path, candidates, on_preview=None):
    """Context for run_post_search with search, previews and filters stubbed out."""
    ctx = context()
    from core.config import OnboardCfg
    ctx.app.cfg.onboard = OnboardCfg()
    ctx.app.cfg.post_search.queries = ['рекрутер']
    ctx.app.cfg.tg_monitor = SimpleNamespace(filter=None, channels=[])
    ctx.app.cfg.hashtag = SimpleNamespace(min_views=20, broadcast_min_channels=3)

    def preview(name):
        if on_preview:
            on_preview(ctx, name)
        return '<html></html>'

    info = dict(posts_in_preview=3, hr_vacancy_share=0.5, remote_share=0.0, ad_share=0.0,
                language='ru', last_post_date='2026-11-10T00:00:00+00:00')
    monkeypatch.setattr(io, 'search_query', AsyncMock(return_value=([], None)))
    monkeypatch.setattr(io, 'aggregate_hits', lambda *args, **kwargs: list(candidates))
    monkeypatch.setattr(io, 'fetch_preview', preview)
    monkeypatch.setattr(io, 'parse_preview_html', lambda html: [])
    monkeypatch.setattr(io, 'preview_stats', lambda posts, filter_cfg, **kwargs: dict(info))
    monkeypatch.setattr(io, 'preview_eligible', lambda stats, cfg, **kwargs: True)
    monkeypatch.setattr(io.random, 'uniform', lambda a, b: 0)
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'missing')
    return ctx


def notice_buttons(ctx):
    markup = ctx.notifier.send.await_args.kwargs['reply_markup']
    return [[button.callback_data for button in row] for row in markup.inline_keyboard]


def test_run_auto_adds_all_selected_and_sends_remove_notice(monkeypatch, tmp_path):
    """Regression: selected channels are added without approval; the notice offers removal."""
    async def scenario():
        ctx = autoadd_context(monkeypatch, tmp_path, [found('alpha', 1, 2), found('beta', 2)])
        client = Mock()
        result = await io.run_post_search(ctx, client)
        assert ctx.db.enqueued == [('alpha', 50.0, 1, 10), ('beta', 50.0, 2, 20)]
        assert [name for name, _ in ctx.db.catalog] == ['alpha', 'beta']
        assert all(fields['source'] == 'tg_post_search' for _, fields in ctx.db.catalog)
        assert result['added'] == 2 and result['carded'] == 2 and result['stopped'] is None
        ctx.notifier.send.assert_awaited_once()
        text = ctx.notifier.send.await_args.args[0]
        assert text.startswith('➕ Добавил на чтение 2 канала из поиска по постам:')
        assert 'не добавлен' not in text and len(text) < 4096
        assert notice_buttons(ctx) == [['psd:rm:alpha'], ['psd:rm:beta']]
        assert io._read_json(ctx, 'post_search_pending', dict) == {}
        logged = [(action, kwargs.get('target')) for _, action, kwargs in ctx.db.actions]
        assert ('auto_add', 'alpha') in logged and ('auto_add', 'beta') in logged
        assert sum(action == 'card_sent' for action, _ in logged) == 1
        assert json.loads(ctx.db.get_meta('post_search_last_run'))['added'] == 2
        # Anti-ban: peers come from search results, the client is never asked to resolve.
        client.get_entity.assert_not_called()
        assert client.mock_calls == []

    asyncio.run(scenario())


def test_run_skips_rejected_and_known_channels(monkeypatch, tmp_path):
    """Regression: a channel rejected or queued while previews load is not auto-added."""
    async def scenario():
        def on_preview(ctx, name):
            if name == 'alpha':
                io._save_json(ctx, 'post_search_rejected', ['beta'])
                ctx.db.onboard_rows.append({'username': 'gamma', 'status': 'left'})

        ctx = autoadd_context(monkeypatch, tmp_path,
                              [found('alpha', 1), found('beta', 2), found('gamma', 3)], on_preview)
        result = await io.run_post_search(ctx, Mock())
        assert ctx.db.enqueued == [('alpha', 50.0, 1, 10)]
        assert result['added'] == 1 and result['carded'] == 1
        assert notice_buttons(ctx) == [['psd:rm:alpha']]
        assert io._read_json(ctx, 'post_search_rejected', list) == ['beta']

    asyncio.run(scenario())


def test_run_second_notice_same_day_adds_nothing(monkeypatch, tmp_path):
    """Regression: the once-per-day notice guard also blocks automatic adds."""
    async def scenario():
        ctx = autoadd_context(monkeypatch, tmp_path, [found('alpha', 1)])
        ctx.db.log('tg_post_search', 'card_sent')
        result = await io.run_post_search(ctx, Mock())
        assert result['stopped'] == 'card_already_sent' and result['added'] == 0
        assert not ctx.db.enqueued and not ctx.db.catalog
        ctx.notifier.send.assert_not_awaited()

    asyncio.run(scenario())


def test_run_failed_add_keeps_pending_and_offers_retry(monkeypatch, tmp_path, caplog):
    """Regression (class B): a failed add is reported, stays pending and is not a rejection."""
    async def scenario():
        ctx = autoadd_context(monkeypatch, tmp_path, [found('alpha', 1, 2), found('beta', 2)])
        original = ctx.db.onboard_enqueue_with_peer

        def enqueue(rows):
            if rows[0][0] == 'beta':
                raise RuntimeError('database is <locked>')
            return original(rows)

        ctx.db.onboard_enqueue_with_peer = enqueue
        result = await io.run_post_search(ctx, Mock())
        assert ctx.db.enqueued == [('alpha', 50.0, 1, 10)]
        assert result['added'] == 1 and result['carded'] == 2
        text = ctx.notifier.send.await_args.args[0]
        assert text.startswith('➕ Добавил на чтение 1 канал из')
        assert '⚠️ не добавлен (RuntimeError)' in text
        assert notice_buttons(ctx) == [['psd:rm:alpha'], ['psd:add:beta']]
        pending = io._read_json(ctx, 'post_search_pending', dict)
        assert list(pending) == ['beta'] and pending['beta']['peer_id'] == 2
        assert io._read_json(ctx, 'post_search_rejected', list) == []
        assert 'cannot add @beta' in caplog.text
        assert not any(action == 'auto_add' and kwargs.get('target') == 'beta'
                       for _, action, kwargs in ctx.db.actions)
        # The retry button goes through the legacy pending-based path.
        ctx.db.onboard_enqueue_with_peer = original
        assert await io.handle_post_search_choice(ctx, 'add', 'beta') == 'добавлен в чтение'
        assert ctx.db.enqueued[-1] == ('beta', 50.0, 2, 20)
        assert io._read_json(ctx, 'post_search_pending', dict) == {}

    asyncio.run(scenario())


def test_already_queued_channel_counts_as_added(monkeypatch, tmp_path):
    """Regression: enqueue returning 0 means already queued, not a failure with a retry button."""
    async def scenario():
        ctx = autoadd_context(monkeypatch, tmp_path, [found('alpha', 1)])
        ctx.db.onboard_enqueue_with_peer = lambda rows: 0
        result = await io.run_post_search(ctx, Mock())
        assert result['added'] == 1
        assert notice_buttons(ctx) == [['psd:rm:alpha']]
        assert io._read_json(ctx, 'post_search_pending', dict) == {}

    asyncio.run(scenario())


def test_notice_send_failure_queues_plain_alert(monkeypatch, tmp_path, caplog):
    """Regression: if the notice cannot be sent, added channels still reach the owner."""
    async def scenario():
        ctx = autoadd_context(monkeypatch, tmp_path, [found('alpha', 1, 2), found('beta', 2)])
        original = ctx.db.onboard_enqueue_with_peer

        def enqueue(rows):
            if rows[0][0] == 'beta':
                raise RuntimeError('locked')
            return original(rows)

        ctx.db.onboard_enqueue_with_peer = enqueue
        ctx.notifier.send.side_effect = RuntimeError('offline')
        result = await io.run_post_search(ctx, Mock())
        assert result['added'] == 1 and result['carded'] == 2 and result['stopped'] is None
        pending = ctx.db.get_meta('post_search_run_alert_pending')
        assert '➕ Добавил на чтение из поиска по постам: @alpha ' in pending
        assert '/unlisten' in pending and 'не добавлены: @beta' in pending
        assert sum(entry[1] == 'card_sent' for entry in ctx.db.actions) == 1
        assert 'notice failed' in caplog.text
        assert list(io._read_json(ctx, 'post_search_pending', dict)) == ['beta']
        ctx.notifier.send.side_effect = None
        assert await io.send_run_alert_pending(ctx)
        assert ctx.db.get_meta('post_search_run_alert_pending') == ''

    asyncio.run(scenario())


def test_notice_send_cancellation_stores_alert_and_propagates(monkeypatch, tmp_path):
    """Regression: cancellation during the notice keeps a pending alert about added channels."""
    async def scenario():
        ctx = autoadd_context(monkeypatch, tmp_path, [found('alpha', 1)])
        ctx.notifier.send.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await io.run_post_search(ctx, Mock())
        assert ctx.db.enqueued == [('alpha', 50.0, 1, 10)]
        assert '@alpha' in ctx.db.get_meta('post_search_run_alert_pending')
        ctx.notifier.send.assert_awaited_once()
        saved = json.loads(ctx.db.get_meta('post_search_last_run'))
        assert saved['stopped'] == 'cancelled' and saved['added'] == 1
        # The day is consumed: channels were added, a second notice must not follow.
        assert saved['carded'] == 1
        assert sum(entry[1] == 'card_sent' for entry in ctx.db.actions) == 1

    asyncio.run(scenario())


def test_journal_failure_does_not_fail_the_add(monkeypatch, tmp_path, caplog):
    """Regression (class B): a failed action-log write keeps the queued channel as added."""
    async def scenario():
        ctx = autoadd_context(monkeypatch, tmp_path, [found('alpha', 1)])
        original = ctx.db.log

        def log(module, action, **kwargs):
            if action == 'auto_add':
                raise RuntimeError('journal locked')
            original(module, action, **kwargs)

        ctx.db.log = log
        result = await io.run_post_search(ctx, Mock())
        assert result['added'] == 1 and ctx.db.enqueued == [('alpha', 50.0, 1, 10)]
        text = ctx.notifier.send.await_args.args[0]
        assert 'не добавлен' not in text
        assert notice_buttons(ctx) == [['psd:rm:alpha']]
        assert io._read_json(ctx, 'post_search_pending', dict) == {}
        assert 'cannot log auto_add @alpha' in caplog.text

    asyncio.run(scenario())


def test_legacy_add_failure_keeps_pending(caplog):
    """Regression (class B): a failed manual add keeps the candidate for another retry."""
    async def scenario():
        ctx = context()
        candidate = dict(username='example', peer_id=1, access_hash=2, title='HR',
                         posts_in_preview=3, hr_vacancy_share=0.5, avg_views=100)
        io._save_json(ctx, 'post_search_pending', {'example': candidate})
        ctx.db.onboard_enqueue_with_peer = Mock(side_effect=RuntimeError('locked'))
        toast = await io.handle_post_search_choice(ctx, 'add', 'example')
        assert toast == 'Не удалось добавить, повтори позже'
        assert 'example' in io._read_json(ctx, 'post_search_pending', dict)
        assert io._read_json(ctx, 'post_search_rejected', list) == []
        assert 'cannot add @example' in caplog.text

    asyncio.run(scenario())


def remove_context():
    ctx = context()
    ctx.db.onboard_rows.append({'username': 'example', 'status': 'active'})

    async def unlisten(name, leave, *, last_error=None):
        ctx.db.onboard_rows[0]['status'] = 'left'
        return 'stopped'

    ctx.tg_unlisten_channel = AsyncMock(side_effect=unlisten)
    return ctx


def test_remove_stops_reading_and_is_idempotent():
    """Regression: «убрать» rejects the channel and unlistens once, without unsubscribing."""
    async def scenario():
        ctx = remove_context()
        assert await io.handle_post_search_remove(ctx, '@Example') == 'Убираю @example из чтения'
        await asyncio.gather(*list(io._REMOVE_TASKS))
        ctx.tg_unlisten_channel.assert_awaited_once_with(
            'example', False, last_error='post_search_removed')
        assert io._read_json(ctx, 'post_search_rejected', list) == ['example']
        assert ('tg_post_search', 'rm', {'target': 'example'}) in ctx.db.actions
        assert await io.handle_post_search_remove(ctx, 'example') == 'Уже убран'
        await asyncio.sleep(0)
        assert not io._REMOVE_TASKS
        ctx.tg_unlisten_channel.assert_awaited_once()
        assert io._read_json(ctx, 'post_search_rejected', list) == ['example']
        ctx.notifier.send.assert_not_awaited()

    asyncio.run(scenario())


def test_remove_double_click_unlistens_once():
    """Regression: two quick clicks spawn two workers, only the first one unlistens."""
    async def scenario():
        ctx = remove_context()
        await ctx.tg_onboard_lock.acquire()
        await io.handle_post_search_remove(ctx, 'example')
        await io.handle_post_search_remove(ctx, 'example')
        tasks = list(io._REMOVE_TASKS)
        assert len(tasks) == 2
        ctx.tg_unlisten_channel.assert_not_awaited()
        ctx.tg_onboard_lock.release()
        await asyncio.gather(*tasks)
        ctx.tg_unlisten_channel.assert_awaited_once()
        assert io._read_json(ctx, 'post_search_rejected', list) == ['example']

    asyncio.run(scenario())


def test_remove_unknown_channel_only_rejects():
    """Regression: a channel missing from the queue is rejected and reported as removed."""
    async def scenario():
        ctx = remove_context()
        assert await io.handle_post_search_remove(ctx, 'other') == 'Уже убран'
        ctx.tg_unlisten_channel.assert_not_awaited()
        assert io._read_json(ctx, 'post_search_rejected', list) == ['other']

    asyncio.run(scenario())


def test_remove_without_monitoring_rejects_and_retries_later():
    """Regression: with monitoring down the press is not final; the next one unlistens."""
    async def scenario():
        ctx = remove_context()
        unlisten, ctx.tg_unlisten_channel = ctx.tg_unlisten_channel, None
        toast = await io.handle_post_search_remove(ctx, 'example')
        assert toast == 'Не удалось снять (мониторинг недоступен), повтори'
        assert io._read_json(ctx, 'post_search_rejected', list) == ['example']
        assert not io._REMOVE_TASKS
        assert ctx.db.onboard_rows[0]['status'] == 'active'
        ctx.tg_unlisten_channel = unlisten
        assert await io.handle_post_search_remove(ctx, 'example') == 'Убираю @example из чтения'
        await asyncio.gather(*list(io._REMOVE_TASKS))
        unlisten.assert_awaited_once_with('example', False, last_error='post_search_removed')
        assert ctx.db.onboard_rows[0]['status'] == 'left'
        assert io._read_json(ctx, 'post_search_rejected', list) == ['example']

    asyncio.run(scenario())


def test_remove_retries_after_worker_failure():
    """Regression: a failed removal leaves the row active, so a second press unlistens again."""
    async def scenario():
        ctx = remove_context()
        ctx.tg_unlisten_channel = AsyncMock(side_effect=RuntimeError('boom'))
        assert await io.handle_post_search_remove(ctx, 'example') == 'Убираю @example из чтения'
        await asyncio.gather(*list(io._REMOVE_TASKS))
        ctx.notifier.send.assert_awaited_once_with(
            'Не удалось убрать @example; нажми «убрать» ещё раз позже.')
        assert ctx.db.onboard_rows[0]['status'] == 'active'
        assert await io.handle_post_search_remove(ctx, 'example') == 'Убираю @example из чтения'
        await asyncio.gather(*list(io._REMOVE_TASKS))
        assert ctx.tg_unlisten_channel.await_count == 2
        assert io._read_json(ctx, 'post_search_rejected', list) == ['example']

    asyncio.run(scenario())


def test_remove_failure_warns_and_notifies(caplog):
    """Regression (class B): a failed removal is logged and reported, not silently dropped."""
    async def scenario():
        ctx = remove_context()
        ctx.tg_unlisten_channel = AsyncMock(side_effect=RuntimeError('boom'))
        await io.handle_post_search_remove(ctx, 'example')
        await asyncio.gather(*list(io._REMOVE_TASKS))
        assert 'cannot remove @example' in caplog.text
        ctx.notifier.send.assert_awaited_once_with(
            'Не удалось убрать @example; нажми «убрать» ещё раз позже.')
        assert not any(action == 'rm' for _, action, _ in ctx.db.actions)

    asyncio.run(scenario())


def test_callback_routes_remove_and_legacy_choices():
    """Regression: psd:rm reaches the remove handler; old psd:add / psd:no cards still work."""
    async def scenario():
        ctx = remove_context()
        handlers = []

        def register(*args):
            def decorator(handler):
                handlers.append(handler)
                return handler
            return decorator

        ctx.notifier.dp = SimpleNamespace(callback_query=register, message=register)
        ctx.notifier.owner_id = 1
        candidate = dict(username='old', peer_id=1, access_hash=2, title='HR',
                         posts_in_preview=3, hr_vacancy_share=0.5, avg_views=100)
        io._save_json(ctx, 'post_search_pending', {'old': candidate, 'older': candidate})
        io.register_post_search_handlers(ctx)

        async def press(data):
            cb = SimpleNamespace(data=data, answer=AsyncMock())
            await handlers[0](cb)
            return cb.answer.await_args.args[0]

        assert await press('psd:rm:example') == 'Убираю @example из чтения'
        await asyncio.gather(*list(io._REMOVE_TASKS))
        ctx.tg_unlisten_channel.assert_awaited_once()
        assert await press('psd:add:old') == 'добавлен в чтение'
        assert ctx.db.enqueued == [('old', 50.0, 1, 2)]
        assert await press('psd:no:older') == 'Канал отклонён'
        assert io._read_json(ctx, 'post_search_rejected', list) == ['example', 'older']
        logged = [(action, kwargs.get('target')) for _, action, kwargs in ctx.db.actions]
        assert ('add', 'old') in logged and ('no', 'older') in logged

    asyncio.run(scenario())

