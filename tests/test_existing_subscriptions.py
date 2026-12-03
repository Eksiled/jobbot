import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import core.config as config
from core.config import Config, Profile
from core.db import DB
from part_tg_monitor.channel_onboard import (
    classify_unlisten,
    cleanup_sets,
    existing_channels,
    existing_enqueue,
    existing_pending_due,
    existing_pending_next_at,
    existing_report_text,
    existing_summary_text,
    existing_verdict,
    existing_words_match,
    job_words_match,
    parse_existing_state,
)
from part_tg_monitor.channel_onboard_io import (
    enqueue_existing_subscriptions,
    existing_subs_once,
    start_existing_subscriptions,
)


@pytest.mark.parametrize(('text', 'word', 'expected'), [
    ('workout', 'work', False), ('through', 'hr', False), ('jobsite', 'job', False),
    ('ВАКАНСИИ', 'вакан*', True), ('удалёнка', 'удаленка', True), ('JOB!', 'job', True),
])
def test_job_word_boundaries(text, word, expected):
    assert job_words_match(text, [word]) is expected


def test_profile_keywords_use_prefix_semantics():
    assert existing_words_match('Рекрутеры', [], ['рекрут'])
    assert not existing_words_match('through', [], ['hr'])


def entity(name, title='Jobs', **kwargs):
    fields = dict(username=name, title=title, broadcast=True, megagroup=False,
                  access_hash=123, id=42)
    fields.update(kwargs)
    return SimpleNamespace(**fields)


def test_only_public_broadcast_channels_are_selected():
    good = entity('jobs')
    assert existing_channels([good, entity(None), entity('group', megagroup=True),
                              entity('chat', broadcast=False), entity('user', broadcast=False),
                              entity('nohash', access_hash=None)]) == [good]


def make_context(tmp_path, monkeypatch, entities):
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    db = DB(tmp_path / 'test.sqlite')
    cfg = Config()
    cfg.onboard.enabled = True
    cfg.tg_monitor.channels = []
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg, profile=Profile()),
        tg_onboard_lock=asyncio.Lock(), monitoring_active=True, tg_flood_until=0,
        tg_dialogs_cache=None, tg_dialogs_cached_at=0, tg_onboard_listen=Mock(),
        notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger('test-existing'),
        background_status={'tg_existing_subs': {}})
    client = SimpleNamespace(get_dialogs=AsyncMock(return_value=entities), get_messages=AsyncMock())
    def index(dialogs):
        return {e.username: e for e in dialogs if e.username}

    return ctx, client, index


async def enqueue_and_start(ctx, client, index, key):
    await enqueue_existing_subscriptions(ctx, key)
    return await start_existing_subscriptions(ctx, client, index, key)


def test_start_without_pending_does_nothing(tmp_path, monkeypatch):
    ctx, client, index = make_context(tmp_path, monkeypatch, [entity('jobs')])
    assert asyncio.run(start_existing_subscriptions(ctx, client, index, 'p')) is None
    client.get_dialogs.assert_not_awaited()
    assert parse_existing_state(ctx.db.get_meta('existing_subs_state'))['pending'] == []
    ctx.db.close()


@pytest.mark.parametrize('disabled', ['onboard', 'loop', 'missing_status'])
def test_diagnostics_does_not_queue_when_disabled(tmp_path, monkeypatch, disabled):
    from core.diagnostics import queue_existing_subscriptions

    ctx, client, _ = make_context(tmp_path, monkeypatch, [])
    ctx.db.set_meta('existing_subs_state', json.dumps({'pending': ['other']}))
    if disabled == 'onboard':
        ctx.app.cfg.onboard.enabled = False
    elif disabled == 'loop':
        ctx.background_status = {}
    else:
        del ctx.background_status
    assert asyncio.run(queue_existing_subscriptions(ctx, 'p')) == (
        'Проверка подписок выключена — включи онбординг каналов в настройках.')
    assert parse_existing_state(ctx.db.get_meta('existing_subs_state'))['pending'] == ['other']
    client.get_dialogs.assert_not_awaited()
    ctx.db.close()


def test_catalog_hit_is_listened_without_join_attempt(tmp_path, monkeypatch):
    ctx, client, index = make_context(tmp_path, monkeypatch, [entity('jobs')])
    ctx.db.upsert_catalog_channel('jobs', quality_score=10)
    ctx.db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies'")
    ctx.db.conn.commit()
    before = ctx.db.onboard_attempts_since('2000')
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    row = ctx.db.onboard_list()[0]
    assert (row['mode'], row['status'], row['was_member'], row['settings_ok']) == ('push', 'active', 1, 0)
    assert ctx.db.onboard_attempts_since('2000') == before
    assert ctx.tg_onboard_listen.call_count == 1
    assert cleanup_sets([row], ['jobs']) == (set(), set())
    assert classify_unlisten('jobs', [row], [], []) == 'stop_keep'
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    assert ctx.tg_onboard_listen.call_count == 1
    ctx.db.close()


def test_unlabeled_queued_and_labeled_ignored(tmp_path, monkeypatch):
    ctx, client, index = make_context(tmp_path, monkeypatch,
        [entity('unknown', 'Other'), entity('unlabeled', 'Job'), entity('judged', 'Jobs')])
    ctx.db.upsert_catalog_channel('unlabeled')
    ctx.db.upsert_catalog_channel('judged')
    ctx.db.conn.execute("UPDATE channel_catalog SET purpose='other' WHERE username='judged'")
    ctx.db.conn.commit()
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert {x['username']: x['stage'] for x in state['queue']} == {'unknown': 'about', 'unlabeled': 'read'}
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    assert len(json.loads(ctx.db.get_meta('existing_subs_state'))['queue']) == 2
    ctx.db.close()


def test_verdicts(monkeypatch):
    import core.catalog as catalog
    now = datetime.now(UTC)
    posts = [dict(text='job vacancy', date=int(now.timestamp()), id=f'jobs/{n}') for n in range(5)]
    options = dict(now=now, min_posts=5, min_job_share=.3, spam_cutoff=.5,
                   aggregator_streak=5, employer_hosts=[], allow_channels=[], username='jobs',
                   active_days=30, recent_days=90)
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1)
    assert existing_verdict(posts[:4], **options) == 'too_few'
    old = [dict(p, date=int((now - timedelta(days=91)).timestamp())) for p in posts]
    assert existing_verdict(old, **options) == 'dead'
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 0)
    assert existing_verdict(posts, **options) == 'low_jobs'
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1)
    assert existing_verdict([dict(p, text='casino') for p in posts], **options) == 'spam'
    monkeypatch.setattr(catalog, 'aggregator_streak', lambda *a, **k: 6)
    assert existing_verdict(posts, **options) == 'aggregator'
    options['allow_channels'] = ['jobs']
    assert existing_verdict(posts, **options) == 'ok'


def test_verdict_rejects_posts_without_usable_dates():
    now = datetime.now(UTC)
    posts = [dict(text='job vacancy', date=None, id=str(n)) for n in range(5)]
    assert existing_verdict(posts, now=now, min_posts=5, min_job_share=.3, spam_cutoff=.5,
                            aggregator_streak=5, employer_hosts=[], allow_channels=[],
                            username='jobs', active_days=30, recent_days=90) == 'dead'


class FakeTelegram:
    def __init__(self, dialogs):
        self.get_dialogs = AsyncMock(return_value=dialogs)
        self.get_messages = AsyncMock()
        self.full = AsyncMock()

    async def __call__(self, request):
        return await self.full(request)


def test_about_stages_and_summary(tmp_path, monkeypatch):
    channel = entity('other', 'Other')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    client = FakeTelegram([channel])
    client.full.return_value = SimpleNamespace(full_chat=SimpleNamespace(about='nothing relevant'))
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['done'] == {'other': 'no_words'}
    asyncio.run(existing_subs_once(ctx, client, index))
    asyncio.run(existing_subs_once(ctx, client, index))
    assert ctx.notifier.send.await_count == 1
    ctx.db.close()


def test_about_match_advances_to_read(tmp_path, monkeypatch):
    channel = entity('other', 'Other')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    client = FakeTelegram([channel])
    client.full.return_value = SimpleNamespace(full_chat=SimpleNamespace(about='Remote jobs'))
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['queue'][0]['stage'] == 'read'
    ctx.db.close()


def test_worker_retry_and_unavailable(tmp_path, monkeypatch):
    class ChannelPrivateError(Exception):
        pass

    channel = entity('jobs')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    client = FakeTelegram([channel])
    client.get_messages.side_effect = [TimeoutError('temporary'), ChannelPrivateError()]
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['queue'][0]['attempts'] == 1 and not state['done']
    asyncio.run(existing_subs_once(ctx, client, index))
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['done'] == {'jobs': 'unavailable'}
    ctx.db.close()


def test_worker_ok_adds_catalog_and_listens(tmp_path, monkeypatch):
    import core.catalog as catalog
    channel = entity('jobs')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    client = FakeTelegram([channel])
    client.get_messages.return_value = [SimpleNamespace(id=n, message='job vacancy',
        date=datetime.now(UTC), entities=[], buttons=[]) for n in range(1, 6)]
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1.0)
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    row = ctx.db.existing_catalog_row('jobs')
    assert (row['source'], row['kind'], row['purpose'], row['liveness']) == (
        'tg_existing', 'channel', 'vacancies', 'active_30d')
    assert ctx.db.onboard_list()[0]['was_member'] == 1
    assert ctx.tg_onboard_listen.call_count == 1
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['done'] == {'jobs': 'ok'}
    ctx.db.close()


def test_flood_does_not_consume_attempt(tmp_path, monkeypatch):
    from telethon.errors import FloodWaitError

    channel = entity('jobs')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    client = FakeTelegram([channel])
    client.get_messages.side_effect = FloodWaitError(request=None, capture=60)
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['queue'][0]['attempts'] == 0 and not state['done']
    assert ctx.tg_flood_until > 0
    ctx.db.close()


def test_summary_failure_preserves_notification(tmp_path, monkeypatch):
    ctx, _, index = make_context(tmp_path, monkeypatch, [])
    ctx.db.set_meta('existing_subs_state', json.dumps(
        {'queue': [], 'done': {'jobs': 'too_few'}, 'listened': [], 'notify': True}))
    ctx.notifier.send.side_effect = [RuntimeError('temporary'), None]
    asyncio.run(existing_subs_once(ctx, FakeTelegram([]), index))
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['notify']
    asyncio.run(existing_subs_once(ctx, FakeTelegram([]), index))
    assert not json.loads(ctx.db.get_meta('existing_subs_state'))['notify']
    ctx.db.close()


def test_existing_enqueue_preserves_failure_on_duplicate():
    failure = {'attempts': 2, 'next_at': '2026-01-01T00:00:00+00:00'}
    state = {'pending': ['other'], 'pending_fail': {'p': failure}}
    assert existing_enqueue(state, 'p') is True
    assert existing_enqueue(state, 'p') is False
    assert state == {'pending': ['other', 'p'], 'pending_fail': {'p': failure}}


@pytest.mark.parametrize('locked', [True, False])
def test_diagnostics_queues_without_telegram(tmp_path, monkeypatch, locked):
    from core.diagnostics import queue_existing_subscriptions

    ctx, client, _ = make_context(tmp_path, monkeypatch, [])
    if not locked:
        ctx.tg_onboard_lock = None
    notice = 'Проверю твои подписки в фоне — итог пришлю отдельным сообщением.'
    assert asyncio.run(queue_existing_subscriptions(ctx, 'p')) == notice
    assert asyncio.run(queue_existing_subscriptions(ctx, 'p')) == notice
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['pending'] == ['p']
    client.get_dialogs.assert_not_awaited()
    client.get_messages.assert_not_awaited()
    ctx.db.close()


def test_worker_skips_paused_monitor(tmp_path, monkeypatch):
    ctx, client, index = make_context(tmp_path, monkeypatch, [entity('jobs')])
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    ctx.monitoring_active = False
    asyncio.run(existing_subs_once(ctx, client, index))
    client.get_messages.assert_not_awaited()
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['queue'][0]['attempts'] == 0
    ctx.db.close()


def test_unlabeled_existing_catalog_metrics_are_updated(tmp_path, monkeypatch):
    import core.catalog as catalog
    channel = entity('jobs')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    ctx.db.upsert_catalog_channel('jobs', source='import', posts_seen=0)
    client = FakeTelegram([channel])
    client.get_messages.return_value = [SimpleNamespace(id=n, message='job vacancy',
        date=datetime.now(UTC), entities=[], buttons=[]) for n in range(1, 6)]
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1.0)
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    row = ctx.db.existing_catalog_row('jobs')
    assert (row['source'], row['purpose'], row['posts_seen']) == ('import', 'vacancies', 5)
    ctx.db.close()


@pytest.mark.parametrize('raw', ['{broken', '[]', 'null'])
def test_invalid_state_is_empty_and_warned(raw, caplog):
    assert parse_existing_state(raw) == {'queue': [], 'done': {}, 'listened': [], 'notify': False,
                                         'reported': [], 'day': None, 'checked': [], 'pending': [],
                                         'pending_fail': {}}
    assert 'Invalid existing subscription state' in caplog.text


def test_partial_invalid_state_keeps_valid_items(caplog):
    item = dict(username='jobs', peer_id=42, access_hash=123, stage='read', title='Jobs', attempts=0)
    state = parse_existing_state(json.dumps({'queue': [item, {}, dict(item, peer_id='42'),
        dict(item, stage='bad')], 'done': {'a': 'ok', 'b': 1}, 'listened': ['a', 3]}))
    assert state['queue'] == [item]
    assert state['done'] == {'a': 'ok'} and state['listened'] == ['a']
    assert 'Invalid existing subscription queue item' in caplog.text


def test_report_plural_and_summary():
    assert existing_report_text(['a'], 2) == (
        'Твои подписки: уже слушаю 1 канал с вакансиями из каталога: @a. '
        'Ещё 2 канала по названию или описанию похожи на вакансии — проверю их в фоне по одному и пришлю итог.')
    assert existing_summary_text({'listened': ['a', 'b'], 'done': {'a': 'ok', 'c': 'spam', 'd': 'gave_up'}}) == (
        'Проверка твоих подписок завершена. Добавил в прослушку: @a, @b. Не подошли: 1. '
        'Не удалось проверить: 1 — попробую при следующем запуске.')


def test_exhausted_retry_can_be_queued_again(tmp_path, monkeypatch):
    channel = entity('jobs')
    ctx, client, index = make_context(tmp_path, monkeypatch, [channel])
    ctx.app.cfg.onboard.existing_max_attempts = 1
    client.get_messages.side_effect = TimeoutError('temporary')
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['done'] == {'jobs': 'gave_up'}
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert [item['username'] for item in state['queue']] == ['jobs'] and not state['done']
    ctx.db.close()


@pytest.mark.parametrize('change,verdict', [
    ('unsubscribed', 'not_member'), ('enqueued', 'known'), ('removed', 'known'),
    ('rejected', 'catalog_rejected'), ('other_purpose', 'catalog_rejected'),
    ('insert_race', 'known'),
])
def test_worker_revalidates_before_listening(tmp_path, monkeypatch, change, verdict):
    import core.catalog as catalog
    channel = entity('jobs')
    ctx, client, index = make_context(tmp_path, monkeypatch, [channel])
    client.get_messages.return_value = [SimpleNamespace(id=n, message='job vacancy',
        date=datetime.now(UTC), entities=[], buttons=[]) for n in range(1, 6)]
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1.0)
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    if change == 'unsubscribed':
        # A fresh CI runner's monotonic clock can itself be below the 120-second cache TTL.
        ctx.tg_dialogs_cached_at -= 121
        client.get_dialogs.return_value = []
    elif change == 'enqueued':
        ctx.db.onboard_enqueue_with_peer([('jobs', 7, 42, 123)])
        before = dict(ctx.db.onboard_list()[0])
    elif change == 'removed':
        config.REMOVED_CHANNELS_PATH.write_text('@jobs\n', encoding='utf-8')
    elif change in ('rejected', 'other_purpose'):
        ctx.db.upsert_catalog_channel('jobs')
        if change == 'rejected':
            ctx.db.conn.execute("UPDATE channel_catalog SET status='rejected' WHERE username='jobs'")
        else:
            ctx.db.conn.execute("UPDATE channel_catalog SET purpose='other' WHERE username='jobs'")
        ctx.db.conn.commit()
    else:
        monkeypatch.setattr(ctx.db, 'onboard_insert_existing', lambda *args: False)
    asyncio.run(existing_subs_once(ctx, client, index))
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['done'] == {'jobs': verdict}
    ctx.tg_onboard_listen.assert_not_called()
    if change in ('unsubscribed', 'enqueued', 'removed'):
        assert ctx.db.existing_catalog_row('jobs') is None
    if change == 'enqueued':
        assert dict(ctx.db.onboard_list()[0]) == before
    ctx.db.close()


def test_catalog_hit_insert_race_does_not_listen(tmp_path, monkeypatch):
    ctx, client, index = make_context(tmp_path, monkeypatch, [entity('jobs')])
    ctx.db.upsert_catalog_channel('jobs')
    ctx.db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies'")
    ctx.db.conn.commit()
    monkeypatch.setattr(ctx.db, 'onboard_insert_existing', lambda *args: False)
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    ctx.tg_onboard_listen.assert_not_called()
    ctx.db.close()


def test_summary_counts_only_current_batch():
    state = {'listened': ['old', 'new'], 'done': {'old': 'ok', 'x': 'spam', 'new': 'ok', 'y': 'low_jobs'},
             'reported': ['old', 'x']}
    text = existing_summary_text(state)
    assert '@new' in text and '@old' not in text
    assert 'Не подошли: 1.' in text


def test_daily_cap_counts_channel_once_and_resets(tmp_path, monkeypatch):
    import core.timeutils as timeutils
    ctx, _, index = make_context(tmp_path, monkeypatch, [entity('first', 'Other'), entity('second')])
    ctx.app.cfg.onboard.existing_daily_cap = 1
    client = FakeTelegram([entity('first', 'Other'), entity('second')])
    client.full.return_value = SimpleNamespace(full_chat=SimpleNamespace(about='jobs'))
    client.get_messages.return_value = []
    monkeypatch.setattr(timeutils, 'local_day_bounds_utc', lambda cfg: ('', '', '2026-01-01'))
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(existing_subs_once(ctx, client, index))
    asyncio.run(existing_subs_once(ctx, client, index))
    assert not asyncio.run(existing_subs_once(ctx, client, index))
    assert client.get_messages.await_count == 1
    monkeypatch.setattr(timeutils, 'local_day_bounds_utc', lambda cfg: ('', '', '2026-01-02'))
    asyncio.run(existing_subs_once(ctx, client, index))
    assert client.get_messages.await_count == 2
    ctx.db.close()


@pytest.mark.parametrize('reason', ['paused', 'backoff', 'flood'])
def test_pending_start_runs_once_after_recovery(tmp_path, monkeypatch, reason):
    from telethon.errors import FloodWaitError
    ctx, _, index = make_context(tmp_path, monkeypatch, [entity('jobs')])
    client = FakeTelegram([entity('jobs')])
    if reason == 'paused':
        ctx.monitoring_active = False
    elif reason == 'backoff':
        ctx.tg_flood_until = float('inf')
    else:
        client.get_dialogs.side_effect = [FloodWaitError(request=None, capture=60), [entity('jobs')]]
    assert asyncio.run(enqueue_and_start(ctx, client, index, 'p')) is None
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['pending'] == ['p']
    ctx.monitoring_active, ctx.tg_flood_until = True, 0
    ctx.notifier.send.side_effect = RuntimeError('offline')
    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert not state['pending'] and len(state['queue']) == 1
    ctx.db.close()


def test_failed_pending_start_rotates_and_processes_queue(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboard_io
    from core.diagnostics import queue_existing_subscriptions

    channel = entity('other', 'Other')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    client = FakeTelegram([channel])
    client.full.return_value = SimpleNamespace(full_chat=SimpleNamespace(about='nothing relevant'))
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    asyncio.run(queue_existing_subscriptions(ctx, 'failing'))
    asyncio.run(queue_existing_subscriptions(ctx, 'next'))
    start = AsyncMock(side_effect=[RuntimeError('failed'), None])
    monkeypatch.setattr(onboard_io, 'start_existing_subscriptions', start)

    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['pending'] == ['next', 'failing']
    assert state['pending_fail']['failing']['attempts'] == 1
    assert not state['queue'] and state['done']['other'] == 'no_words'
    asyncio.run(existing_subs_once(ctx, client, index))
    assert start.await_args_list[1].args[3] == 'next'
    ctx.db.close()


def test_direction_is_persisted_to_catalog(tmp_path, monkeypatch):
    import core.catalog as catalog
    ctx, _, index = make_context(tmp_path, monkeypatch, [entity('jobs')])
    ctx.app.profiles = {'p': SimpleNamespace(direction='hr')}
    client = FakeTelegram([entity('jobs')])
    client.get_messages.return_value = [SimpleNamespace(id=n, message='job', date=datetime.now(UTC),
                                                        entities=[], buttons=[]) for n in range(5)]
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1)
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    assert json.loads(ctx.db.get_meta('existing_subs_state'))['queue'][0]['direction'] == 'hr'
    asyncio.run(existing_subs_once(ctx, client, index))
    assert ctx.db.existing_catalog_row('jobs')['purpose_direction'] == 'hr'
    ctx.db.close()


def test_summary_marks_gave_up_and_requeue_clears_reported(tmp_path, monkeypatch):
    ctx, client, index = make_context(tmp_path, monkeypatch, [entity('jobs')])
    ctx.db.set_meta('existing_subs_state', json.dumps({'done': {'jobs': 'gave_up'}, 'notify': True}))
    asyncio.run(existing_subs_once(ctx, client, index))
    assert 'jobs' in json.loads(ctx.db.get_meta('existing_subs_state'))['reported']
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert 'jobs' not in state['reported'] and 'jobs' not in state['done']
    ctx.db.close()


def test_link_only_posts_reach_aggregator(monkeypatch):
    import core.catalog as catalog
    now = datetime.now(UTC)
    posts = [dict(text='job', date=now.timestamp(), id=str(i)) for i in range(5)]
    posts.append(dict(text='', links=[{'url': 'https://example.org'}], buttons=[], date=now.timestamp()))
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1)
    seen = []
    monkeypatch.setattr(catalog, 'aggregator_streak', lambda items, **kw: seen.extend(items) or 6)
    assert existing_verdict(posts, now=now, min_posts=5, min_job_share=.3, spam_cutoff=.5,
                            aggregator_streak=5, employer_hosts=[], allow_channels=[], username='x',
                            active_days=30, recent_days=90) == 'aggregator'
    assert len(seen) == 6


def test_existing_rows_excluded_from_completion(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    db.onboard_insert_existing('existing', 1, 2)
    db.onboard_enqueue_with_peer([('ordinary', 1, 2, 3)])
    db.onboard_mark('ordinary', done_at=datetime.now(UTC).isoformat())
    assert db.onboard_done_since('2000') == 1
    db.close()


def test_configured_liveness_and_validation(monkeypatch):
    from pydantic import ValidationError

    import core.catalog as catalog
    from core.config import OnboardCfg
    with pytest.raises(ValidationError):
        OnboardCfg(liveness_active_days=10, liveness_recent_days=9)
    monkeypatch.setattr(catalog, 'job_rate', lambda texts: 1)
    now = datetime.now(UTC)
    posts = [dict(text='job', date=(now - timedelta(days=11)).timestamp(), id=str(i)) for i in range(5)]
    assert existing_verdict(posts, now=now, min_posts=5, min_job_share=.3, spam_cutoff=.5,
                            aggregator_streak=5, employer_hosts=[], allow_channels=[], username='x',
                            active_days=5, recent_days=10) == 'dead'


def test_removed_channels_helper_and_invalid_state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    config.REMOVED_CHANNELS_PATH.write_text(' # comment\n @JoBs \n\n', encoding='utf-8')
    assert config.removed_channels() == {'jobs'}
    config.add_removed_channel('JOBS')
    assert config.REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').count('JoBs') == 1
    state = parse_existing_state(json.dumps({'day': 'bad', 'checked': ['x'], 'pending': [1]}))
    assert state['day'] is None and state['checked'] == [] and state['pending'] == []


def test_pending_backoff_and_due():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert [existing_pending_next_at(now, n, 10, 35) - now for n in range(1, 5)] == [
        timedelta(minutes=n) for n in (10, 20, 35, 35)]
    assert existing_pending_next_at(now, 1, 40, 5) == now + timedelta(minutes=40)
    failure = {'next_at': (now + timedelta(minutes=10)).isoformat()}
    assert not existing_pending_due(failure, now)
    assert existing_pending_due(failure, now + timedelta(minutes=10))


def test_pending_failure_state_validation(caplog):
    future = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    failures = {'good': {'attempts': 2, 'next_at': future},
                'bad': {'attempts': True, 'next_at': future},
                'naive': {'attempts': 1, 'next_at': '2026-01-01T00:00:00'},
                'gone': {'attempts': 1, 'next_at': future}}
    state = parse_existing_state(json.dumps({'pending': ['good', 'bad', 'naive'],
                                             'pending_fail': failures}))
    assert state['pending_fail'] == {'good': failures['good']}
    assert 'Invalid existing subscription pending failure' in caplog.text


def test_pending_not_due_skips_to_other_key_and_queue(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboard_io

    channel = entity('other', 'Other')
    ctx, _, index = make_context(tmp_path, monkeypatch, [channel])
    client = FakeTelegram([channel])
    client.full.return_value = SimpleNamespace(full_chat=SimpleNamespace(about='nothing relevant'))
    asyncio.run(enqueue_and_start(ctx, client, index, 'p'))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    state['pending'] = ['waiting', 'due']
    state['pending_fail'] = {'waiting': {'attempts': 1,
        'next_at': (datetime.now(UTC) + timedelta(days=1)).isoformat()}}
    ctx.db.set_meta('existing_subs_state', json.dumps(state))
    start = AsyncMock(side_effect=RuntimeError('failed'))
    monkeypatch.setattr(onboard_io, 'start_existing_subscriptions', start)
    asyncio.run(existing_subs_once(ctx, client, index))
    assert start.await_args.args[3] == 'due'
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['done']['other'] == 'no_words'
    asyncio.run(existing_subs_once(ctx, client, index))
    assert start.await_count == 1
    ctx.db.close()


@pytest.mark.parametrize('notification_fails', [False, True])
def test_pending_attempt_ceiling_drops_and_notifies_once(tmp_path, monkeypatch, caplog, notification_fails):
    import part_tg_monitor.channel_onboard_io as onboard_io

    ctx, client, index = make_context(tmp_path, monkeypatch, [])
    ctx.app.cfg.onboard.existing_pending_max_attempts = 2
    ctx.db.set_meta('existing_subs_state', json.dumps({'pending': ['p'], 'pending_fail': {
        'p': {'attempts': 1, 'next_at': (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}}}))
    monkeypatch.setattr(onboard_io, 'start_existing_subscriptions', AsyncMock(side_effect=RuntimeError('failed')))
    if notification_fails:
        ctx.notifier.send.side_effect = RuntimeError('offline')
    asyncio.run(existing_subs_once(ctx, client, index))
    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['pending'] == [] and state['pending_fail'] == {}
    ctx.notifier.send.assert_awaited_once_with(
        'Проверить твои подписки не получилось — несколько попыток подряд упали, подробности в логе.')
    assert 'gave up pending start' in caplog.text
    if notification_fails:
        assert 'pending failure notification failed' in caplog.text
    ctx.db.close()


def test_pending_success_clears_failures(tmp_path, monkeypatch):
    ctx, client, index = make_context(tmp_path, monkeypatch, [])
    ctx.db.set_meta('existing_subs_state', json.dumps({'pending': ['p'], 'pending_fail': {
        'p': {'attempts': 2, 'next_at': (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}}}))
    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['pending'] == [] and state['pending_fail'] == {}
    ctx.db.close()


def test_pending_flood_deferral_preserves_failures(tmp_path, monkeypatch):
    from telethon.errors import FloodWaitError

    ctx, client, index = make_context(tmp_path, monkeypatch, [])
    failure = {'attempts': 2, 'next_at': (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
    ctx.db.set_meta('existing_subs_state', json.dumps({'pending': ['p'], 'pending_fail': {'p': failure}}))
    client.get_dialogs.side_effect = FloodWaitError(request=None, capture=60)
    asyncio.run(existing_subs_once(ctx, client, index))
    state = json.loads(ctx.db.get_meta('existing_subs_state'))
    assert state['pending'] == ['p'] and state['pending_fail'] == {'p': failure}
    ctx.db.close()


def test_verdict_requires_liveness_thresholds():
    with pytest.raises(TypeError):
        existing_verdict([], now=datetime.now(UTC), min_posts=1, min_job_share=.3,
                         spam_cutoff=.5, aggregator_streak=5, employer_hosts=[],
                         allow_channels=[], username='x')
