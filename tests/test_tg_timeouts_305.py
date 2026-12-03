"""#305: оставшиеся вызовы Telethon не должны зависать без таймаута."""
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import User

import core.config as config
from core.config import Config, Profile
from core.db import DB
from part_tg_monitor import (
    _cleanup_channel,
    _connect_with_retry,
    _leave_from_dialogs,
    _prune_membership,
)
from part_tg_outreach.autoping_io import autoping_tick


async def hang(*args, **kwargs):
    await asyncio.Event().wait()


class HungLeaveClient:
    def __init__(self):
        self.leave_calls = 0

    async def get_dialogs(self):
        return [NS(entity=NS(username='channel'))]

    async def __call__(self, request):
        assert type(request).__name__ == 'LeaveChannelRequest'
        self.leave_calls += 1
        await hang()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    cfg = Config()
    cfg.tg_monitor.call_timeout_seconds = 0.01
    cfg.onboard.cleanup_delay_seconds = [0, 0]
    context = NS(
        db=DB(tmp_path / 'timeouts-305.sqlite'),
        app=NS(cfg=cfg, profile=Profile(), profiles={}, config_file_channels=set()),
        tg_onboard_lock=asyncio.Lock(), monitoring_active=True, tg_flood_until=0,
        tg_dialogs_cache=None, tg_dialogs_cached_at=0,
        notifier=NS(send=AsyncMock()), log=logging.getLogger('test-tg-timeouts-305'),
        background_status={},
    )
    context.app.profile_for = lambda key: context.app.profile
    yield context
    context.db.close()


def activate_channel(ctx, name='channel'):
    ctx.db.onboard_enqueue([(name, 'push', 1)])
    ctx.db.onboard_mark(name, status='active')


def test_cleanup_hung_leave_is_transient_and_releases_lock(ctx):
    activate_channel(ctx)
    remove = Mock()

    async def scenario():
        try:
            async with ctx.tg_onboard_lock:
                await _cleanup_channel(ctx, HungLeaveClient(), remove, 'channel', True,
                                       {'channel': object()})
        except TimeoutError:
            pass
        assert not ctx.tg_onboard_lock.locked()

    asyncio.run(asyncio.wait_for(scenario(), 0.5))

    remove.assert_not_called()
    assert ctx.db.onboard_list()[0]['status'] == 'active'


def test_unlisten_hung_leave_is_not_not_found_and_releases_lock(ctx):
    outcome = []

    async def scenario():
        try:
            async with ctx.tg_onboard_lock:
                await _leave_from_dialogs(ctx, HungLeaveClient(), 'channel')
        except TimeoutError:
            outcome.append('timeout')
        assert not ctx.tg_onboard_lock.locked()

    asyncio.run(asyncio.wait_for(scenario(), 0.5))

    assert outcome == ['timeout']


def test_prune_hung_leave_warns_without_false_left_status(ctx, caplog):
    activate_channel(ctx)

    with caplog.at_level(logging.WARNING):
        asyncio.run(asyncio.wait_for(_prune_membership(ctx, HungLeaveClient(), 'channel'), 0.5))

    assert ctx.db.onboard_list()[0]['status'] == 'active'
    assert 'TimeoutError' in caplog.text


def test_autoping_hung_history_retries_without_ping_or_reply_verdict(ctx, caplog):
    now = datetime.now(UTC)
    ctx.app.cfg.tg_outreach.autoping.enabled = True
    ctx.app.cfg.tg_outreach.autoping.quiet_start = 0
    ctx.app.cfg.tg_outreach.autoping.quiet_end = 0
    ctx.textgen = NS(classify_short=Mock(return_value='Актуально ещё?'))
    ctx.scheduler = NS(add_job=Mock())

    async def iter_messages(ent, limit=30):
        await hang()
        yield  # pragma: no cover

    ctx.tg_client = NS(get_entity=AsyncMock(return_value=User(id=7)), send_message=AsyncMock(),
                       is_connected=lambda: True, iter_messages=iter_messages)
    ctx.db.conn.execute(
        "INSERT INTO tg_vacancies (id, source_channel, message_id, text, created_at, apply_method, "
        "recruiter_contact, outreach_status, outreach_by, outreach_text, outreach_sent_at, status) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,'digested')",
        (1, 'ch', 1, 'Recruiter wanted', (now - timedelta(days=5)).isoformat(), 'telegram',
         '@bob_hr', 'sent', 'bot', 'Здравствуйте!', (now - timedelta(days=4)).isoformat()))
    ctx.db.conn.commit()
    ctx.db.set_meta('tg_autoping_started', (now - timedelta(days=30)).isoformat())

    with caplog.at_level(logging.WARNING):
        asyncio.run(asyncio.wait_for(autoping_tick(ctx), 0.5))

    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 0
    assert not ctx.db.get_meta('tg_autoping_skip:bob_hr')
    assert 'TimeoutError' in caplog.text


def test_start_connect_each_attempt_has_timeout_and_retries(ctx, caplog):
    class Client:
        def __init__(self):
            self.calls = 0

        async def connect(self):
            self.calls += 1
            await hang()

    client = Client()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(TimeoutError):
            asyncio.run(asyncio.wait_for(
                _connect_with_retry(client, ctx, backoff=(0,), sleep=fake_sleep), 0.5))

    assert client.calls == 2
    assert sleeps == [0]
    assert 'connect не удался' in caplog.text


def test_setup_hung_authorization_is_not_false_unauthorized(ctx, monkeypatch, caplog):
    import part_tg_monitor as monitor
    import part_tg_monitor.hashtag_discovery_io as hashtag_io
    import part_tg_monitor.post_search_io as post_search_io

    ctx.app.settings = NS(tg_api_id=1, tg_api_hash='hash')
    ctx.app.cfg.onboard.enabled = False
    ctx.app.cfg.post_search.enabled = False
    ctx.app.cfg.tg_monitor.channels = ['channel']
    client = NS(is_user_authorized=AsyncMock(side_effect=hang), disconnect=AsyncMock())
    monkeypatch.setattr(monitor, 'TelegramClient', lambda *args: client)
    monkeypatch.setattr(monitor, '_connect_with_retry', AsyncMock())
    monkeypatch.setattr(hashtag_io, 'register_hashtag_handlers', lambda ctx: None)
    monkeypatch.setattr(post_search_io, 'register_post_search_handlers', lambda ctx: None)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(TimeoutError):
            asyncio.run(asyncio.wait_for(monitor.setup(ctx), 0.5))

    client.disconnect.assert_not_awaited()
    assert 'Telethon не авторизован' not in caplog.text
    assert 'is_user_authorized' in caplog.text
    assert 'TimeoutError' in caplog.text
