import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telethon.errors import FloodWaitError

import core.config as config
from core.config import Config
from core.db import DB
from core.diagnostics import _run_unlisten, setup
from part_tg_monitor import _index_dialogs_by_username
from part_tg_monitor.channel_onboard import classify_unlisten, detect_manual_unsubscribes
from part_tg_monitor.channel_onboard_io import (
    check_manual_unsubscribes,
    reconcile_manual_unsubscribes,
)


def _ctx(tmp_path):
    return SimpleNamespace(
        db=DB(tmp_path / 'db.sqlite'), app=SimpleNamespace(cfg=Config()),
        notifier=SimpleNamespace(send=AsyncMock(), dp=MagicMock(), owner_id=7),
        log=logging.getLogger('unlisten-test'), tg_flood_until=0,
        tg_onboard_lock=asyncio.Lock(), monitoring_active=True,
    )


def _row(name, mode='push', member=0, status='active'):
    return dict(username=name, mode=mode, was_member=member, status=status)


def _snapshot(ctx, *entities):
    sequence = ctx.db.next_onboard_observation()
    result = _index_dialogs_by_username([SimpleNamespace(entity=entity) for entity in entities])
    result.observation_seq = sequence
    return result


def test_detection_normalizes_and_rejects_suspicious_snapshots():
    rows = [_row('Aaaa'), _row('Bbbb', member=1), _row('Cccc'), _row('Dddd')]
    assert detect_manual_unsubscribes(rows, {'@AAAA', 'bbbb', 'other'}) == (['cccc', 'dddd'], False)
    assert detect_manual_unsubscribes(rows, {'other'}) == ([], True)
    assert detect_manual_unsubscribes(rows, set()) == ([], True)
    assert detect_manual_unsubscribes(rows[:2], {'other'}) == (['aaaa', 'bbbb'], False)


def test_unlisten_classification_protects_personal_and_pull_channels():
    rows = [_row('queue'), _row('personal', member=1), _row('reader', 'pull', 1),
            _row('old', member=1, status='left')]
    monitored = ['@QUEUE', 'personal', 'legacy', 'plain', 'old']
    extras = ['legacy', 'old']
    assert classify_unlisten('QUEUE', rows, monitored, extras) == 'leave'
    assert classify_unlisten('legacy', rows, monitored, extras) == 'leave'
    assert classify_unlisten('reader', rows, monitored, extras) == 'stop'
    assert classify_unlisten('personal', rows, monitored, extras) == 'stop_keep'
    assert classify_unlisten('old', rows, monitored, extras) == 'stop_keep'
    assert classify_unlisten('plain', rows, monitored, extras) == 'stop_keep'
    assert classify_unlisten('missing', rows, monitored, extras) is None


def test_requested_unlisten_and_leave_guard(tmp_path, monkeypatch):
    from part_tg_monitor import _unlisten_may_leave

    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    ctx.db.onboard_enqueue([('pending', 'pull', 1)])
    ctx.db.onboard_mark('pending', status='requested')
    row = ctx.db.onboard_list()[0]
    assert classify_unlisten('pending', [row], [], []) == 'request'
    assert classify_unlisten('pending', [row], [], [], ['pending']) == 'stop_keep'
    assert _unlisten_may_leave('pending', row, [])

    async def unlisten(name, leave):
        assert leave
        ctx.db.onboard_mark(name, status='left')
        return 'not_found'

    ctx.tg_unlisten_channel = unlisten
    asyncio.run(_run_unlisten(ctx, 'pending', 'request', False))
    assert ctx.db.onboard_list()[0]['status'] == 'left'
    assert ctx.notifier.send.await_args.args[0] == '✅ @pending убран: заявку больше не жду.'
    ctx.db.close()


def test_reconcile_suspicious_result_makes_no_changes(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([(name, 'push', 1) for name in ('aaaa', 'bbbb', 'cccc')])
    for row in ctx.db.onboard_list():
        ctx.db.onboard_mark(row['username'], status='active')
    remove = AsyncMock(return_value=True)
    asyncio.run(reconcile_manual_unsubscribes(
        ctx, _snapshot(ctx, SimpleNamespace(username='some_other')), remove))
    remove.assert_not_awaited()
    assert all(row['status'] == 'active' for row in ctx.db.onboard_list())
    assert 'неполным' in ctx.notifier.send.await_args.args[0]
    ctx.db.close()


def test_periodic_unsubscribe_does_not_leave_and_reports_once(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1), ('present', 'push', 2)])
    ctx.db.onboard_mark('gone', status='active', was_member=1)
    ctx.db.onboard_mark('present', status='active')
    calls = []
    async def unlisten(name, leave, *, last_error=None):
        calls.append((name, leave, last_error))
        ctx.db.onboard_mark(name, status='left', last_error=last_error)
        return True
    ctx.tg_unlisten_channel = unlisten
    class Client:
        async def get_dialogs(self):
            return [SimpleNamespace(entity=SimpleNamespace(username='present'))]
        async def get_entity(self, name):
            raise AssertionError('must not resolve')
    asyncio.run(check_manual_unsubscribes(ctx, Client(), _index_dialogs_by_username))
    assert not calls
    assert next(row for row in ctx.db.onboard_list() if row['username'] == 'gone')['missing_in_dialogs'] == 1
    asyncio.run(check_manual_unsubscribes(ctx, Client(), _index_dialogs_by_username))
    assert calls == [('gone', False, 'owner_unsubscribed')]
    assert ctx.notifier.send.await_count == 1
    assert '@gone' in ctx.notifier.send.await_args.args[0]
    ctx.db.close()


def test_failed_dialog_fetch_is_not_unsubscribe_verdict(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    ctx.tg_unlisten_channel = AsyncMock()
    class Client:
        async def get_dialogs(self):
            raise FloodWaitError(request=None, capture=30)
    asyncio.run(check_manual_unsubscribes(ctx, Client(), _index_dialogs_by_username))
    ctx.tg_unlisten_channel.assert_not_awaited()
    assert ctx.db.onboard_list()[0]['status'] == 'active'
    assert ctx.tg_flood_until > 0
    ctx.db.close()


def test_unlisten_reclassifies_and_flood_requires_retry(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    ctx.db.onboard_enqueue([('channel', 'push', 1)])
    ctx.db.onboard_mark('channel', status='active')
    ctx.tg_unlisten_channel = AsyncMock(side_effect=FloodWaitError(request=None, capture=30))
    asyncio.run(_run_unlisten(ctx, 'channel', 'leave', False))
    assert ctx.tg_flood_until > 0
    assert 'повтори' in ctx.notifier.send.await_args.args[0]
    ctx.tg_flood_until = 0
    ctx.db.onboard_mark('channel', was_member=1)
    ctx.tg_unlisten_channel.reset_mock()
    asyncio.run(_run_unlisten(ctx, 'channel', 'leave', False))
    ctx.tg_unlisten_channel.assert_not_awaited()
    ctx.db.close()


def test_unlisten_command_validates_and_confirmation_is_single_use(tmp_path, monkeypatch):
    import core.diagnostics as diagnostics
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    ctx.app.cfg.tg_monitor.channels = ['@plain']
    async def worker(*args):
        pass
    monkeypatch.setattr(diagnostics, '_run_unlisten', worker)
    asyncio.run(setup(ctx))
    handler = next(call.args[0] for call in ctx.notifier.dp.message.register.call_args_list
                   if call.args[0].__name__ == 'on_unlisten')
    callback = next(call.args[0] for call in ctx.notifier.dp.callback_query.register.call_args_list
                    if call.args[0].__name__ == 'on_onboard_cb')
    answer = AsyncMock(return_value=SimpleNamespace(message_id=42))
    message = SimpleNamespace(text='/unlisten https://t.me/plain', answer=answer)
    cb = SimpleNamespace(data='onb:unl:go:plain', message=SimpleNamespace(message_id=42),
                         answer=AsyncMock())
    async def run():
        await handler(message)
        await callback(cb)
        await asyncio.sleep(0)
        await callback(cb)
    asyncio.run(run())
    assert 'подписку НЕ трогаю' in answer.await_args.args[0]
    assert cb.answer.await_args_list[-1].kwargs['show_alert']
    message.text = '/unlisten t.me/a/b'
    asyncio.run(handler(message))
    assert 'Использование' in answer.await_args.args[0]
    ctx.db.close()


def test_startup_unsubscribe_is_removed_before_channel_matching(tmp_path, monkeypatch):
    from part_tg_monitor import _match_channels, _reconcile_startup_unsubscribes
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    ctx.app.cfg.tg_monitor.channels = ['@Gone', '@Present']
    ctx.db.onboard_enqueue([('gone', 'push', 1), ('present', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    ctx.db.onboard_mark('present', status='active')
    dialogs = _snapshot(ctx, SimpleNamespace(username='present'))
    completed, missing = asyncio.run(_reconcile_startup_unsubscribes(ctx, dialogs))
    assert completed and missing == {'gone'}
    assert ctx.app.cfg.tg_monitor.channels == ['@Gone', '@Present']
    dialogs = _snapshot(ctx, SimpleNamespace(username='present'))
    asyncio.run(_reconcile_startup_unsubscribes(ctx, dialogs))
    assert ctx.app.cfg.tg_monitor.channels == ['@Present']
    assert _match_channels(ctx.app.cfg.tg_monitor.channels, dialogs)[1] == []
    row = next(row for row in ctx.db.onboard_list() if row['username'] == 'gone')
    assert row['status'] == 'left' and row['last_error'] == 'owner_unsubscribed'
    assert '@gone' in config.REMOVED_CHANNELS_PATH.read_text(encoding='utf-8')
    ctx.db.close()


def test_unlisten_cancel_never_schedules_network(tmp_path, monkeypatch):
    import core.diagnostics as diagnostics
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    ctx.app.cfg.tg_monitor.channels = ['@plain']
    worker = AsyncMock()
    monkeypatch.setattr(diagnostics, '_run_unlisten', worker)
    asyncio.run(setup(ctx))
    handler = next(call.args[0] for call in ctx.notifier.dp.message.register.call_args_list
                   if call.args[0].__name__ == 'on_unlisten')
    callback = next(call.args[0] for call in ctx.notifier.dp.callback_query.register.call_args_list
                    if call.args[0].__name__ == 'on_onboard_cb')
    msg = SimpleNamespace(text='/unlisten plain', answer=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    cb = SimpleNamespace(data='onb:unl:no', message=SimpleNamespace(message_id=1), answer=AsyncMock())
    async def run():
        await handler(msg)
        await callback(cb)
    asyncio.run(run())
    worker.assert_not_awaited()
    ctx.db.close()


def test_leave_uses_dialogs_without_resolving_and_rejects_empty(tmp_path):
    from part_tg_monitor import _leave_from_dialogs
    ctx = _ctx(tmp_path)
    class Client:
        def __init__(self):
            self.calls = []
            self.empty = False
        async def get_dialogs(self):
            return [] if self.empty else [SimpleNamespace(entity=SimpleNamespace(username='channel'))]
        async def get_entity(self, name):
            raise AssertionError('must not resolve')
        async def __call__(self, request):
            self.calls.append(type(request).__name__)
    client = Client()
    asyncio.run(_leave_from_dialogs(ctx, client, 'channel'))
    assert client.calls == ['LeaveChannelRequest']
    client.empty = True
    try:
        asyncio.run(_leave_from_dialogs(ctx, client, 'channel'))
    except RuntimeError:
        pass
    else:
        raise AssertionError('empty dialogs cannot confirm a leave')
    assert client.calls == ['LeaveChannelRequest']
    ctx.db.close()


def test_config_channels_override_queue_and_legacy_provenance(tmp_path, monkeypatch):
    from core.diagnostics import _unlisten_choice
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    config.EXTRA_CHANNELS_PATH.write_text('@channel\n', encoding='utf-8')
    ctx.app.config_file_channels = {'channel'}
    ctx.app.cfg.tg_monitor.channels = ['@channel']
    ctx.db.onboard_enqueue([('channel', 'push', 1)])
    ctx.db.onboard_mark('channel', status='active', was_member=0)
    assert _unlisten_choice(ctx, 'channel') == ('stop_keep', False)
    assert classify_unlisten('channel', ctx.db.onboard_list(), ['channel'], ['channel'],
                             {'CHANNEL'}) == 'stop_keep'
    ctx.db.close()


def test_config_channels_captured_before_extra_merge(tmp_path, monkeypatch):
    config_file = tmp_path / 'config.yaml'
    config_file.write_text('tg_monitor:\n  channels: ["@Owned"]\n', encoding='utf-8')
    extras = tmp_path / 'extra.txt'
    extras.write_text('@Owned\n@Added\n', encoding='utf-8')
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', extras)
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    monkeypatch.setattr(config, 'OVERRIDES_PATH', tmp_path / 'overrides.yaml')
    app = config.load_app(config_path=config_file, profile_path=tmp_path / 'profile.yaml',
                          config_local_path=tmp_path / 'local.yaml',
                          profile_local_path=tmp_path / 'profile.local.yaml')
    assert app.config_file_channels == {'owned'}
    assert app.cfg.tg_monitor.channels == ['@Owned', '@Added']


def test_two_strikes_persist_and_seen_channel_clears_strike(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1), ('present', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    ctx.db.onboard_mark('present', status='active')
    remove = AsyncMock(return_value=True)
    asyncio.run(reconcile_manual_unsubscribes(ctx, _snapshot(ctx, SimpleNamespace(username='present')), remove))
    ctx.db.close()
    ctx.db = DB(tmp_path / 'db.sqlite')
    assert next(row for row in ctx.db.onboard_list() if row['username'] == 'gone')['missing_in_dialogs'] == 1
    asyncio.run(reconcile_manual_unsubscribes(ctx, _snapshot(ctx, SimpleNamespace(username='present'),
                                                            SimpleNamespace(username='gone')), remove))
    assert next(row for row in ctx.db.onboard_list() if row['username'] == 'gone')['missing_in_dialogs'] == 0
    asyncio.run(reconcile_manual_unsubscribes(ctx, _snapshot(ctx, SimpleNamespace(username='present')), remove))
    remove.assert_not_awaited()
    asyncio.run(reconcile_manual_unsubscribes(ctx, _snapshot(ctx, SimpleNamespace(username='present')), remove))
    remove.assert_awaited_once_with('gone')
    ctx.db.close()


def test_leave_uses_fresh_dialogs_and_reports_absence(tmp_path, monkeypatch):
    from part_tg_monitor import _leave_from_dialogs
    ctx = _ctx(tmp_path)
    ctx.tg_dialogs_cache = {'channel': object()}
    ctx.tg_dialogs_cached_at = float('inf')
    class Client:
        calls = 0
        async def get_dialogs(self):
            self.calls += 1
            return [SimpleNamespace(entity=SimpleNamespace(username='different'))]
        async def __call__(self, request):
            raise AssertionError('must not leave a stale cached dialog')
    client = Client()
    assert asyncio.run(_leave_from_dialogs(ctx, client, 'channel')) is False
    assert client.calls == 1
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    ctx.db.onboard_enqueue([('channel', 'push', 1)])
    ctx.db.onboard_mark('channel', status='active')
    ctx.tg_unlisten_channel = AsyncMock(return_value='not_found')
    asyncio.run(_run_unlisten(ctx, 'channel', 'leave', False))
    assert ctx.notifier.send.await_args.args[0] == (
        'Подписку в диалогах не нашёл — снял только с прослушки; '
        'если подписка осталась, отпишись вручную.')
    ctx.db.close()


def test_periodic_timestamp_only_advances_after_completed_check(tmp_path):
    from part_tg_monitor.channel_onboard_io import maybe_check_manual_unsubscribes
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    ctx.tg_unsubscribe_checked_at = None
    ctx.tg_unlisten_channel = AsyncMock(return_value=True)
    class Client:
        async def get_dialogs(self):
            return []
    client = Client()
    assert not asyncio.run(maybe_check_manual_unsubscribes(ctx, client, _index_dialogs_by_username))
    assert ctx.tg_unsubscribe_checked_at is None
    assert not asyncio.run(maybe_check_manual_unsubscribes(ctx, client, _index_dialogs_by_username))
    assert ctx.tg_unsubscribe_checked_at is None
    ctx.db.close()


def test_cancel_username_confirmation_cannot_collide(tmp_path, monkeypatch):
    import core.diagnostics as diagnostics
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    ctx.app.cfg.tg_monitor.channels = ['@cancel']
    worker = AsyncMock()
    monkeypatch.setattr(diagnostics, '_run_unlisten', worker)
    asyncio.run(setup(ctx))
    handler = next(call.args[0] for call in ctx.notifier.dp.message.register.call_args_list
                   if call.args[0].__name__ == 'on_unlisten')
    callback = next(call.args[0] for call in ctx.notifier.dp.callback_query.register.call_args_list
                    if call.args[0].__name__ == 'on_onboard_cb')
    msg = SimpleNamespace(text='/unlisten cancel', answer=AsyncMock(return_value=SimpleNamespace(message_id=9)))
    cb = SimpleNamespace(data='onb:unl:go:cancel', message=SimpleNamespace(message_id=9), answer=AsyncMock())
    async def run():
        await handler(msg)
        keyboard = msg.answer.await_args.kwargs['reply_markup'].inline_keyboard[0]
        assert keyboard[0].callback_data == 'onb:unl:go:cancel'
        assert keyboard[1].callback_data == 'onb:unl:no'
        assert all(len(button.callback_data.encode()) <= 64 for button in keyboard)
        await callback(cb)
        await asyncio.sleep(0)
    asyncio.run(run())
    worker.assert_awaited_once()
    ctx.db.close()


def test_leave_guard_protects_config_channel_even_if_queue_claims_it(tmp_path):
    from part_tg_monitor import _unlisten_may_leave
    row = _row('channel', member=0)
    assert not _unlisten_may_leave('channel', row, {'@CHANNEL'})
    assert _unlisten_may_leave('channel', row, set())


def test_periodic_retry_fetches_fresh_after_suspicious_snapshot(tmp_path):
    from part_tg_monitor.channel_onboard_io import maybe_check_manual_unsubscribes
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    ctx.tg_unsubscribe_checked_at = None
    ctx.tg_unlisten_channel = AsyncMock(return_value=True)
    class Client:
        calls = 0
        async def get_dialogs(self):
            self.calls += 1
            if self.calls == 1:
                return []
            return [SimpleNamespace(entity=SimpleNamespace(username='other'))]
    client = Client()
    assert not asyncio.run(maybe_check_manual_unsubscribes(ctx, client, _index_dialogs_by_username))
    assert ctx.tg_unsubscribe_checked_at is None
    assert asyncio.run(maybe_check_manual_unsubscribes(ctx, client, _index_dialogs_by_username))
    assert ctx.tg_unsubscribe_checked_at is not None and client.calls == 2
    ctx.tg_unlisten_channel.assert_not_awaited()
    ctx.db.close()


def test_renamed_and_usernameless_dialogs_match_by_peer_id(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('former_name', 'push', 1), ('missing', 'push', 1)])
    ctx.db.onboard_mark('former_name', status='active', peer_id=111, missing_in_dialogs=1)
    ctx.db.onboard_mark('missing', status='active', peer_id=222)
    dialogs = _snapshot(ctx, SimpleNamespace(username=None, id=111),
                        SimpleNamespace(username='renamed', id=333))
    remove = AsyncMock(return_value=True)
    asyncio.run(reconcile_manual_unsubscribes(ctx, dialogs, remove))
    rows = {row['username']: row for row in ctx.db.onboard_list()}
    assert rows['former_name']['missing_in_dialogs'] == 0
    assert rows['former_name']['status'] == 'active'
    assert rows['missing']['missing_in_dialogs'] == 1
    remove.assert_not_awaited()
    ctx.db.close()


def test_second_strike_requires_new_dialog_snapshot(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1), ('present', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    ctx.db.onboard_mark('present', status='active')
    snapshot = _snapshot(ctx, SimpleNamespace(username='present', id=2))
    remove = AsyncMock(return_value=True)
    asyncio.run(reconcile_manual_unsubscribes(ctx, snapshot, remove))
    completed, _ = asyncio.run(reconcile_manual_unsubscribes(ctx, snapshot, remove))
    assert not completed
    remove.assert_not_awaited()
    fresh = _snapshot(ctx, SimpleNamespace(username='present', id=2))
    asyncio.run(reconcile_manual_unsubscribes(ctx, fresh, remove))
    remove.assert_awaited_once_with('gone')
    ctx.db.close()


def test_periodic_checks_fetch_fresh_despite_cache(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    ctx.tg_unlisten_channel = AsyncMock(return_value=True)
    class Client:
        calls = 0
        async def get_dialogs(self):
            self.calls += 1
            return [SimpleNamespace(entity=SimpleNamespace(username='other', id=2))]
    client = Client()
    asyncio.run(check_manual_unsubscribes(ctx, client, _index_dialogs_by_username))
    asyncio.run(check_manual_unsubscribes(ctx, client, _index_dialogs_by_username))
    assert client.calls == 2
    ctx.tg_unlisten_channel.assert_awaited_once()
    ctx.db.close()


def test_push_activation_saves_peer_id_even_without_access_hash(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboarding_io
    from part_tg_monitor.channel_onboard import JoinOutcome, JoinResult
    from part_tg_monitor.channel_onboard_io import process_one
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(onboarding_io, 'append_extra_channel', lambda name: None)
    for name, outcome, status in [('joined', JoinOutcome.JOINED, 'queued'),
                                  ('owned', JoinOutcome.ALREADY_MEMBER, 'queued'),
                                  ('recovered', JoinOutcome.JOINED, 'joining')]:
        ctx.db.onboard_enqueue([(name, 'push', 1)])
        ctx.db.onboard_mark(name, status=status)
        async def join(username, *, _outcome=outcome, **kwargs):
            return JoinResult(_outcome, SimpleNamespace(id=123, access_hash=None))
        row = next(item for item in ctx.db.onboard_list() if item['username'] == name)
        asyncio.run(process_one(ctx, None, row, join, None))
        row = next(item for item in ctx.db.onboard_list() if item['username'] == name)
        assert row['peer_id'] == 123 and row['status'] == 'active'
    ctx.db.close()


def test_fetch_started_before_strike_cannot_confirm_it(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.db.onboard_enqueue([('gone', 'push', 1)])
    ctx.db.onboard_mark('gone', status='active')
    first = _snapshot(ctx, SimpleNamespace(username='other'))
    overlapping = _snapshot(ctx, SimpleNamespace(username='other'))
    remove = AsyncMock(return_value=True)
    asyncio.run(reconcile_manual_unsubscribes(ctx, first, remove))
    completed, _ = asyncio.run(reconcile_manual_unsubscribes(ctx, overlapping, remove))
    assert not completed
    remove.assert_not_awaited()
    fresh = _snapshot(ctx, SimpleNamespace(username='other'))
    asyncio.run(reconcile_manual_unsubscribes(ctx, fresh, remove))
    remove.assert_awaited_once_with('gone')
    ctx.db.close()


def _expired(ctx, name='late', member=0, bot=1, requested_at='2000-01-01T00:00:00+00:00'):
    ctx.db.onboard_enqueue([(name, 'pull', 1)])
    ctx.db.onboard_mark(name, status='active', mode='pull', peer_id=1, access_hash=2,
                        was_member=member, requested_at=requested_at, bot_joined=bot,
                        last_error='request_expired')
    return next(r for r in ctx.db.onboard_list() if r['username'] == name)


def test_expired_request_approved_later_may_leave(tmp_path):
    """#164 О2/Ц1: отписываемся только от подписки бота; подписку владельца и чистый pull не трогаем."""
    from part_tg_monitor import _unlisten_may_leave
    from part_tg_monitor.channel_onboard import row_may_leave

    ctx = _ctx(tmp_path)
    late = _expired(ctx)
    owned = _expired(ctx, 'mine', member=1)
    plain = _expired(ctx, 'plain', bot=0, requested_at=None)
    assert row_may_leave(late) and not row_may_leave(owned) and not row_may_leave(plain)
    assert row_may_leave(None)
    assert _unlisten_may_leave('late', late, []) and not _unlisten_may_leave('late', late, ['@late'])
    assert not _unlisten_may_leave('mine', owned, []) and not _unlisten_may_leave('plain', plain, [])
    rows = [late, owned, plain]
    assert classify_unlisten('late', rows, [], []) == 'leave_if'  # Ш1
    assert classify_unlisten('mine', rows, [], []) == 'stop'
    assert classify_unlisten('plain', rows, [], []) == 'stop'
    ctx.db.close()


def test_leave_if_unlisten_not_found_message(tmp_path):
    """Ш1: нет подписки в диалогах → сообщение «снял с прослушки»; отписка запрошена."""
    ctx = _ctx(tmp_path)
    _expired(ctx)
    ctx.tg_unlisten_channel = AsyncMock(return_value='not_found')
    asyncio.run(_run_unlisten(ctx, 'late', 'leave_if', False))
    ctx.tg_unlisten_channel.assert_awaited_once_with('late', True)
    assert 'подписки в диалогах нет' in ctx.notifier.send.call_args.args[0]
    ctx.db.close()


def test_cleanup_channel_leaves_expired_request(tmp_path, monkeypatch):
    """Прод-путь /cleanup: отписка от подписки бота, пустой список диалогов ≠ «нет подписки»."""
    import pytest

    from part_tg_monitor import _cleanup_channel

    ctx = _ctx(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    _expired(ctx, 'late')
    _expired(ctx, 'mine', member=1)
    _expired(ctx, 'plain', bot=0, requested_at=None)
    client = AsyncMock()
    removed = []
    entity = SimpleNamespace(id=1, access_hash=2)

    def remove(name, row):
        removed.append(name)

    async def run(name, leave, dialogs):
        return await _cleanup_channel(ctx, client, remove, name, leave, dialogs)

    dialogs = {'late': entity, 'mine': entity, 'plain': entity}
    assert asyncio.run(run('late', True, dialogs)) is True
    assert client.await_count == 1 and removed == ['late']
    client.reset_mock()
    assert asyncio.run(run('mine', True, dialogs)) is True
    assert asyncio.run(run('plain', True, dialogs)) is True
    client.assert_not_awaited()
    with pytest.raises(RuntimeError):
        asyncio.run(run('late', True, {}))
    assert removed == ['late', 'mine', 'plain']
    ctx.db.close()


def test_run_cleanup_empty_dialogs_defers_only_unsubscribes(tmp_path, monkeypatch):
    """#164 Ю2: пустой снимок — без отписки; строки без отписки снимаются, остальные откладываются."""
    import core.diagnostics as diag
    import part_tg_monitor.channel_onboard_io as io

    ctx = _ctx(tmp_path)
    ctx.app.cfg.onboard.cleanup_delay_seconds = [0, 0]
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    _expired(ctx, 'late')
    _expired(ctx, 'mine', member=1)
    _expired(ctx, 'plain', bot=0, requested_at=None)
    ctx.tg_client = object()
    calls = []

    async def cleanup(name, leave, dialogs):
        calls.append((name, leave))
        return True

    ctx.tg_cleanup_channel = cleanup

    async def empty(*args, **kwargs):
        return {}

    monkeypatch.setattr(io, 'dialogs_index', empty)
    asyncio.run(diag._run_onboard_cleanup(ctx, 'queue', ['late', 'mine', 'plain']))
    assert sorted(calls) == [('mine', False), ('plain', False)]
    text = ctx.notifier.send.call_args.args[0]
    assert 'убрано 2' in text and 'Отписку от 1 каналов отложил' in text
    ctx.db.close()
