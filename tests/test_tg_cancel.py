import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from core.config import Config
from core.db import DB
from part_tg_monitor import hashtag_discovery_io as hashtag
from part_tg_monitor.channel_onboard import JoinOutcome
from part_tg_monitor.channel_onboard_io import join_channel, process_one, pull_pass
from part_tg_monitor.tg_cancel import RequestCancelled, reconnect_cancel_as_network


def context(tmp_path):
    cfg = Config()
    cfg.onboard.pull_delay_seconds = [0, 0]
    return NS(db=DB(tmp_path / 'cancel.sqlite'), app=NS(cfg=cfg),
              log=logging.getLogger('test-cancel'), tg_flood_until=0,
              monitoring_active=True, background_status={}, tg_onboard_lock=asyncio.Lock())


def test_reconnect_cancel_and_other_exception():
    async def scenario():
        original = asyncio.CancelledError()
        with pytest.raises(RequestCancelled) as caught:
            with reconnect_cancel_as_network():
                raise original
        assert isinstance(caught.value, ConnectionError)
        assert caught.value.__cause__ is original
        error = ValueError('unchanged')
        with pytest.raises(ValueError) as caught:
            with reconnect_cancel_as_network():
                raise error
        assert caught.value is error
    asyncio.run(scenario())


async def cancel_while_waiting(operation, started):
    task = asyncio.create_task(operation)
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_context_propagates_real_cancel():
    async def scenario():
        started = asyncio.Event()
        async def operation():
            with reconnect_cancel_as_network():
                started.set()
                await asyncio.Event().wait()
        await cancel_while_waiting(operation(), started)
    asyncio.run(scenario())


def test_check_remains_reconnect(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    monkeypatch.setattr(hashtag, '_check_remains_locked', AsyncMock(side_effect=asyncio.CancelledError()))
    assert asyncio.run(hashtag.check_remains(ctx, None)) is None
    ctx.db.close()


def test_search_tag_reconnect_preserves_rows(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    chat = NS(id=1, username='a', title='a', access_hash=7, broadcast=True)
    message = NS(peer_id=NS(channel_id=1), id=1, date=None, message='job', views=30)
    page = NS(messages=[message], chats=[chat], next_rate=1)
    monkeypatch.setattr(hashtag, '_check_remains_locked', AsyncMock(return_value=10))
    client = AsyncMock(side_effect=[page, asyncio.CancelledError()])
    rows, calls, flooded, stop, remains = asyncio.run(hashtag.search_tag(ctx, client, 'job', 2, [0, 0]))
    assert len(rows) == 1 and calls == 2 and not flooded and stop == 'error'
    assert remains == [10] and ctx.tg_flood_until == 0
    ctx.db.close()


def test_search_tag_remains_reconnect_preserves_page(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    chat = NS(id=1, username='a', title='a', access_hash=7, broadcast=True)
    message = NS(peer_id=NS(channel_id=1), id=1, date=None, message='job', views=30)
    client = AsyncMock(return_value=NS(messages=[message], chats=[chat], next_rate=1))
    monkeypatch.setattr(hashtag, '_check_remains_locked', AsyncMock(side_effect=asyncio.CancelledError()))
    rows, calls, flooded, stop, remains = asyncio.run(hashtag.search_tag(ctx, client, 'job', 2, [0, 0]))
    assert len(rows) == calls == 1 and not flooded and stop == 'error'
    assert remains == [None] and ctx.tg_flood_until == 0
    ctx.db.close()


def test_search_tag_propagates_real_cancel(tmp_path):
    async def scenario():
        ctx = context(tmp_path)
        started = asyncio.Event()
        async def request(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()
        await cancel_while_waiting(hashtag.search_tag(ctx, request, 'job', 1, [0, 0]), started)
        ctx.db.close()
    asyncio.run(scenario())


def test_process_pull_reconnect_stays_queued(tmp_path):
    ctx = context(tmp_path)
    ctx.db.onboard_enqueue([('unstable', 'pull', 1)])
    client = NS(get_dialogs=AsyncMock(return_value=[]),
                get_entity=AsyncMock(side_effect=asyncio.CancelledError()))
    asyncio.run(process_one(ctx, client, ctx.db.onboard_next_queued(), None, lambda _: {}))
    row = ctx.db.onboard_list()[0]
    assert row['status'] == 'queued' and row['last_error'] == 'RequestCancelled'
    ctx.db.close()


def test_join_reconnect_is_ambiguous(tmp_path):
    ctx = context(tmp_path)
    class Client:
        get_dialogs = AsyncMock(return_value=[])
        get_entity = AsyncMock(return_value=NS(username='unstable'))
        async def __call__(self, request):
            raise asyncio.CancelledError()
    result = asyncio.run(join_channel(ctx, Client(), 'unstable', lambda _: {}, set()))
    assert result.outcome == JoinOutcome.JOIN_FAILED
    assert result.join_ambiguous and not result.join_attempt_failed
    ctx.db.close()


def test_pull_reconnect_continues_to_next_channel(tmp_path):
    ctx = context(tmp_path)
    ctx.db.onboard_enqueue([('first', 'pull', 2), ('second', 'pull', 1)])
    ctx.db.onboard_mark('first', status='active', peer_id=1, access_hash=11)
    ctx.db.onboard_mark('second', status='active', peer_id=2, access_hash=22)
    class Client:
        async def iter_messages(self, peer, **kwargs):
            if peer.channel_id == 1:
                raise asyncio.CancelledError()
            yield NS(id=4, date=datetime.now(UTC), message='job')
    process = AsyncMock()
    read_ok = asyncio.run(pull_pass(ctx, Client(), None, set(), process))
    rows = {row['username']: row for row in ctx.db.onboard_list()}
    assert read_ok == {'second'} and rows['first']['status'] == 'active'
    assert rows['first']['last_msg_id'] is None and rows['second']['last_msg_id'] == 4
    process.assert_awaited_once()
    ctx.db.close()


def test_pull_propagates_real_cancel(tmp_path):
    async def scenario():
        ctx = context(tmp_path)
        ctx.db.onboard_enqueue([('first', 'pull', 1)])
        ctx.db.onboard_mark('first', status='active', peer_id=1, access_hash=11)
        started = asyncio.Event()
        class Client:
            async def iter_messages(self, peer, **kwargs):
                started.set()
                await asyncio.Event().wait()
                yield None
        await cancel_while_waiting(pull_pass(ctx, Client(), None, set(), AsyncMock()), started)
        ctx.db.close()
    asyncio.run(scenario())
