import asyncio
import json
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import core.config as config
from core.config import Config, Profile
from core.db import DB
from part_tg_monitor.channel_onboard import JoinOutcome
from part_tg_monitor.channel_onboard_io import existing_subs_once, join_channel, pull_pass
from part_tg_monitor.hashtag_discovery_io import check_remains, search_tag
from part_tg_monitor.post_search_io import search_query


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    cfg = Config()
    cfg.tg_monitor.call_timeout_seconds = 0.02
    cfg.onboard.pull_delay_seconds = [0, 0]
    cfg.hashtag.page_delay_seconds = [0, 0]
    context = NS(
        db=DB(tmp_path / 'timeouts.sqlite'),
        app=NS(cfg=cfg, profile=Profile(), profiles={}),
        tg_onboard_lock=asyncio.Lock(), monitoring_active=True, tg_flood_until=0,
        tg_dialogs_cache=None, tg_dialogs_cached_at=0,
        tg_onboard_listen=AsyncMock(), notifier=NS(send=AsyncMock()),
        log=logging.getLogger('test-tg-timeouts-301'), background_status={},
    )
    yield context
    context.db.close()


async def hang(*args, **kwargs):
    await asyncio.Event().wait()


def test_pull_pass_hung_iterator_is_transient_and_releases_lock(ctx, caplog):
    ctx.db.onboard_enqueue([('pull', 'pull', 1)])
    ctx.db.onboard_mark('pull', status='active', peer_id=1, access_hash=2)

    async def iter_messages(*args, **kwargs):
        await asyncio.Event().wait()
        yield None

    async def scenario():
        result = await asyncio.wait_for(
            pull_pass(ctx, NS(iter_messages=iter_messages), None, set(), AsyncMock()), 0.5)
        assert result == set()
        assert not ctx.tg_onboard_lock.locked()

    asyncio.run(scenario())
    row = ctx.db.onboard_list()[0]
    assert (row['status'], row['last_msg_id'], row['last_error']) == ('active', None, None)
    assert 'TimeoutError' in caplog.text


def test_existing_pending_start_hung_dialogs_retries_without_verdict(ctx, caplog):
    ctx.db.set_meta('existing_subs_state', json.dumps({'pending': ['profile']}))
    client = NS(get_dialogs=AsyncMock(side_effect=hang))

    async def scenario():
        assert await asyncio.wait_for(existing_subs_once(ctx, client, lambda rows: {}), 0.5) is False
        assert not ctx.tg_onboard_lock.locked()

    asyncio.run(scenario())
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['pending'] == ['profile']
    assert state['pending_fail']['profile']['attempts'] == 1
    assert not state['done']
    assert 'TimeoutError' in caplog.text


def test_existing_subs_hung_read_retries_without_verdict(ctx, caplog):
    item = dict(username='jobs', peer_id=1, access_hash=2, title='Jobs', stage='read', attempts=0)
    ctx.db.set_meta('existing_subs_state', json.dumps({'queue': [item]}))
    client = NS(get_messages=AsyncMock(side_effect=hang))

    async def scenario():
        assert await asyncio.wait_for(existing_subs_once(ctx, client, lambda rows: {}), 0.5) is True
        assert not ctx.tg_onboard_lock.locked()

    asyncio.run(scenario())
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['queue'][0]['attempts'] == 1
    assert not state['done']
    assert 'TimeoutError' in caplog.text


def test_onboard_hung_join_is_ambiguous_not_permanent_failure(ctx, caplog):
    class Client:
        get_dialogs = AsyncMock(return_value=[])
        __call__ = AsyncMock(side_effect=hang)

    async def scenario():
        result = await asyncio.wait_for(
            join_channel(ctx, Client(), 'jobs', lambda rows: {}, set(), peer_id=1, access_hash=2), 0.5)
        assert result.outcome == JoinOutcome.JOIN_FAILED
        assert result.error == 'TimeoutError'
        assert result.join_ambiguous

    asyncio.run(scenario())
    assert 'TimeoutError' in caplog.text


def post_stats():
    return dict(queries=0, pages=0, posts=0, remains_before=None, remains_after=None)


def test_post_search_hung_request_stops_as_network_and_releases_lock(ctx, caplog):
    async def client(request, **kwargs):
        if type(request).__name__ == 'CheckSearchPostsFloodRequest':
            return NS(remains=10, wait_till=None)
        await asyncio.Event().wait()

    async def scenario():
        rows, stop = await asyncio.wait_for(search_query(ctx, client, 'jobs', post_stats()), 0.5)
        assert rows == [] and stop == 'network'
        assert not ctx.tg_onboard_lock.locked()

    asyncio.run(scenario())
    assert 'search or quota check failed' in caplog.text
    assert 'TimeoutError' in caplog.text


def test_hashtag_hung_search_retries_next_tick_and_releases_lock(ctx, caplog):
    async def scenario():
        rows, calls, flooded, stop, remains = await asyncio.wait_for(
            search_tag(ctx, hang, 'job', 1, [0, 0]), 0.5)
        assert (rows, calls, flooded, stop, remains) == ([], 1, False, 'error', [])
        assert not ctx.tg_onboard_lock.locked()

    asyncio.run(scenario())
    assert '[tg_hashtag] search failed' in caplog.text
    assert 'TimeoutError' in caplog.text


def test_hashtag_hung_quota_check_is_unknown_not_zero(ctx, caplog):
    assert asyncio.run(asyncio.wait_for(check_remains(ctx, hang), 0.5)) is None
    assert not ctx.tg_onboard_lock.locked()
    assert 'Hashtag quota check failed' in caplog.text


def test_setup_hung_dialogs_falls_back_without_blocking(monkeypatch, ctx, caplog):
    import part_tg_monitor as monitor
    import part_tg_monitor.hashtag_discovery_io as hashtag_io
    import part_tg_monitor.post_search_io as post_search_io

    ctx.app.settings = NS(tg_api_id=1, tg_api_hash='hash')
    ctx.app.cfg.onboard.enabled = False
    ctx.app.cfg.post_search.enabled = False
    ctx.app.cfg.tg_monitor.channels = ['channel']
    client = NS(is_user_authorized=AsyncMock(return_value=True),
                get_dialogs=AsyncMock(side_effect=hang), disconnect=AsyncMock())
    resolve = AsyncMock(return_value=None)
    monkeypatch.setattr(monitor, 'TelegramClient', lambda *args: client)
    monkeypatch.setattr(monitor, '_connect_with_retry', AsyncMock())
    monkeypatch.setattr(monitor, '_resolve', resolve)
    monkeypatch.setattr(hashtag_io, 'register_hashtag_handlers', lambda ctx: None)
    monkeypatch.setattr(post_search_io, 'register_post_search_handlers', lambda ctx: None)

    asyncio.run(asyncio.wait_for(monitor.setup(ctx), 0.5))

    resolve.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    assert 'get_dialogs не удался' in caplog.text
