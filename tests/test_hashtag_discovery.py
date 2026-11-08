import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config, HashtagDiscoveryCfg, Profile
from core.db import DB
from part_tg_monitor.channel_onboard import may_activate, pull_pause, silent_pull_rows
from part_tg_monitor.hashtag_discovery import (
    attribute_quota,
    broadcast_keys,
    calls_left,
    channel_candidates,
    clean_tag,
    direction_hit,
    direction_tag_lists,
    enqueue_room,
    next_tag,
    norm_text,
    pick_direction,
    post_rows,
    real_rows,
    score_candidate,
    select_new,
    target_shares,
)
from part_tg_monitor.hashtag_discovery_io import hashtag_tick, search_tag


def row(cid, text='vacancy', views=21, **kwargs):
    return dict(channel_id=cid, username=f'channel{cid}', access_hash=cid + 100,
                title='title', text=text, views=views, is_broadcast=True, **kwargs)


def test_tags_and_limits():
    assert clean_tag(' #HeLLo ') == 'hello'
    assert clean_tag('#bad/name') is None
    assert next_tag(['#A', 'bad name', '#B'], 1) == ('b', 0)
    assert next_tag([], 9) == (None, 9)
    assert calls_left(12, 10) == 0 and enqueue_room(2, 5) == 3


def test_attribute_quota():
    assert attribute_quota(10, [10, 9]) == ('ok', 1)
    assert attribute_quota(10, [9, 8]) == ('paid', 0)
    assert attribute_quota(10, [9]) == ('paid', 0)
    assert attribute_quota(10, [None]) == ('unknown', 0)
    assert attribute_quota(1, [10]) == ('unknown', 0)
    assert attribute_quota(0, [0]) == ('unknown', 0)


def test_profile_and_active_directions(caplog):
    from core.direction import active_directions, profile_direction

    assert profile_direction(Profile(direction='data', headline='Recruiter')) == 'data'
    assert profile_direction(Profile(target_roles=['Product manager'])) == 'product'
    assert profile_direction(Profile(headline='Recruiter and designer')) is None
    assert profile_direction(Profile(headline='through')) is None
    assert Profile(direction='other').direction == ''
    assert 'Invalid profile direction' in caplog.text
    app = NS(profile=Profile(), profiles={}, cfg=Config())
    assert active_directions(app) == ['hr']
    app.profiles = {'p': Profile(direction='product'), 'h': Profile(direction='hr')}
    assert active_directions(app) == ['product', 'hr']
    app.profile = Profile(direction='hr')
    assert active_directions(app) == ['product', 'hr']
    app.profile = Profile()
    app.profiles = {}
    app.cfg.hashtag.target_direction = None
    assert active_directions(app) == []


def test_direction_scheduler():
    counts = {'hr': 0, 'product': 0}
    for _ in range(1000):
        direction = pick_direction(['hr', 'product'], {'hr': .6, 'product': .4}, counts)
        counts[direction] += 1
    assert counts == {'hr': 600, 'product': 400}
    assert pick_direction(['product'], {}, counts) == 'product'
    assert pick_direction([], {}, counts) is None


def test_direction_tag_lists_and_target_shares():
    cfg = HashtagDiscoveryCfg(tags=['#HR', 'bad tag'], direction_tags={
        'hr': ['ignored'], 'product': ['bad tag'], 'data': ['#DATA']})
    eligible = direction_tag_lists(cfg, ['hr', 'product', 'data', 'sales'])
    assert eligible == {'hr': ['#HR', 'bad tag'], 'data': ['#DATA']}
    assert target_shares([], {}) == {}
    assert target_shares(list(eligible), {'hr': .6}) == pytest.approx({'hr': 6 / 11, 'data': 5 / 11})


def test_missing_tag_warning_once_per_direction(tmp_path, monkeypatch, caplog):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.app.profiles = {'p': Profile(direction='product'), 'd': Profile(direction='data')}
    ctx.app.cfg.hashtag.direction_tags = {'product': ['bad tag'], 'data': []}
    monkeypatch.setattr(io, '_warned_missing_tags', set())
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    with caplog.at_level(logging.WARNING):
        asyncio.run(hashtag_tick(ctx, None))
        asyncio.run(hashtag_tick(ctx, None))
    assert caplog.text.count('no valid tags for direction product') == 1
    assert caplog.text.count('no valid tags for direction data') == 1


def test_active_directions_after_reload(tmp_path):
    from core.config import reload_profiles
    from core.direction import active_directions

    path = tmp_path / 'profile.yaml'
    path.write_text('direction: hr\n', encoding='utf-8')
    cfg = Config(resumes=[{'key': 'first', 'title': 'First', 'profile': 'profile.yaml'}])
    app = NS(root=tmp_path, cfg=cfg, profile=Profile(direction='hr'), profiles={})
    assert reload_profiles(app)
    path.write_text('direction: product\n', encoding='utf-8')
    assert reload_profiles(app)
    assert active_directions(app) == ['product']


def test_target_direction_uses_legacy_tags(tmp_path, monkeypatch):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.app.cfg.hashtag.tags = ['legacy']
    ctx.app.cfg.hashtag.direction_tags = {'hr': ['override']}
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    run = AsyncMock(return_value={})
    monkeypatch.setattr(io, '_run_tag', run)
    asyncio.run(hashtag_tick(ctx, None))
    assert run.await_args.args[4] == 'legacy'
    assert run.await_args.args[-1] == 'hr'


def test_no_direction_uses_legacy_rotation_and_filter(tmp_path, monkeypatch):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.app.cfg.hashtag.target_direction = None
    ctx.app.cfg.hashtag.tags = ['one', 'two', 'three']
    ctx.db.set_meta('hashtag_next_index', '1')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    search = AsyncMock(return_value=([], 1, False, None, [10]))
    monkeypatch.setattr(io, 'search_tag', search)
    filter_rows = Mock(wraps=io.real_rows)
    monkeypatch.setattr(io, 'real_rows', filter_rows)
    asyncio.run(hashtag_tick(ctx, None))
    assert search.await_args.args[2] == 'two'
    assert search.await_args.args[-1] is None
    assert filter_rows.call_args.kwargs['direction'] is None
    assert ctx.db.get_meta('hashtag_next_index') == '2'
    assert ctx.db.get_meta('hashtag_next_index:None') is None


def test_direction_configuration_validation():
    with pytest.raises(ValueError):
        HashtagDiscoveryCfg(direction_tags={'other': ['x']})
    with pytest.raises(ValueError):
        HashtagDiscoveryCfg(direction_weights={'hr': 0})


def test_product_tick_and_legacy_rotation(tmp_path, monkeypatch):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.app.profile = Profile(direction='hr')
    ctx.app.profiles = {'product': Profile(direction='product')}
    ctx.db.log('tg_hashtag', 'search_call', detail='dir=hr')
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    chat = NS(id=1, username='channel1', title='title', access_hash=101, broadcast=True)
    msg = NS(peer_id=NS(channel_id=1), id=1, date=None,
             message='vacancy product manager remote', views=50)
    async def client(request, **kwargs):
        if type(request).__name__ == 'CheckSearchPostsFloodRequest':
            return NS(remains=10)
        return NS(messages=[msg], chats=[chat], next_rate=None)
    result = asyncio.run(hashtag_tick(ctx, client))
    assert result['catalog'] == result['enqueued'] == 1
    assert ctx.db.get_catalog(direction='product')[0]['username'] == 'channel1'
    assert ctx.db.hashtag_action_count_by_direction_since('search_call', '2000') == {'hr': 1, 'product': 1}
    assert ctx.db.hashtag_action_count_by_direction_since('enqueue', '2000') == {'product': 1}
    assert json.loads(ctx.db.get_meta('hashtag_last_run'))['direction'] == 'product'
    ctx.app.profiles = {}
    ctx.app.cfg.hashtag.tags = ['one', 'two', 'three']
    ctx.db.set_meta('hashtag_next_index', '1')
    asyncio.run(hashtag_tick(ctx, client))
    assert ctx.db.get_meta('hashtag_next_index:hr') == '2'
    assert json.loads(ctx.db.get_meta('hashtag_last_run'))['tag'] == 'two'


def test_status_direction_funnel(tmp_path):
    from core.diagnostics import _read_hashtag_status

    ctx = context(tmp_path)
    ctx.background_status = {}
    ctx.app.profile = Profile(direction='hr')
    ctx.app.profiles = {'h': Profile(direction='hr'), 'p': Profile(direction='product')}
    ctx.db.log('tg_hashtag', 'search_call')  # legacy entries belong to target_direction
    ctx.db.log('tg_hashtag', 'search_call', detail='dir=product')
    ctx.db.log('tg_hashtag', 'enqueue', detail='dir=product')
    ctx.db.insert_hashtag_catalog_channel('prod', source='tg_hashtag', direction='product')
    ctx.db.insert_hashtag_catalog_channel('unlabeled', source='other')
    text = _read_hashtag_status(ctx)
    assert 'HR / рекрутинг: запросы 1 (50% / 60%)' in text
    assert 'Продукт / проекты: запросы 1 (50% / 40%) · каталог +1 · очередь +1' in text
    assert 'не размечено 1' in text
    ctx.app.cfg.hashtag.direction_tags['product'] = ['bad tag']
    text = _read_hashtag_status(ctx)
    assert 'Продукт / проекты: запросы 1 (50% / 0%) · нет тегов' in text
    assert 'HR / рекрутинг: запросы 1 (50% / 100%)' in text


def test_filter_and_candidates():
    rows = [row(1, 'vacancy', 20), row(1, 'vacancy salary', 21), row(2, 'nothing', 21),
            row(1, 'vacancy spam'), row(2, 'vacancy spam'), row(3, 'vacancy spam'),
            row(4, 'vacancy unique'), row(5, 'vacancy unique')]
    assert norm_text('Hello!!! WORLD') == 'hello world'
    assert norm_text('vacancy spam') in broadcast_keys(rows, 3)
    real = real_rows(rows)
    assert real == [rows[1], rows[6], rows[7]]
    candidates = channel_candidates(rows, real)
    first = next(c for c in candidates if c['channel_id'] == 1)
    assert first['posts_seen'] == 3 and first['job_posts'] == 1
    assert first['spam_share'] == pytest.approx(1 / 3)
    assert score_candidate(first)[1] in ('drop', 'keep', 'shortlist')
    rows[6]['is_broadcast'] = False
    rows[7]['username'] = ''
    assert len(channel_candidates(rows, real)) == 1


def test_direction_gate_strips_tags_and_preserves_default():
    rows = [row(1, 'Ищем водителя-экспедитора #вакансия #hr'),
            row(2, 'Ищем рекрутера в финтех, полный цикл подбора'),
            row(3, '#recruiter crypto signals pump')]
    assert not direction_hit(rows[0]['text'], 'hr')
    assert direction_hit(rows[1]['text'], 'hr')
    assert not direction_hit(rows[2]['text'], 'hr')
    assert not direction_hit('through #hr', 'hr')
    assert real_rows(rows, direction='hr', min_job_signal=0) == [rows[1]]
    assert real_rows(rows, direction=None) == real_rows(rows)
    assert rows[0] in real_rows(rows, direction=None)


@pytest.mark.parametrize('value', ['other', 'unknown'])
def test_target_direction_validation(value):
    with pytest.raises(ValueError):
        HashtagDiscoveryCfg(target_direction=value)
    assert HashtagDiscoveryCfg().target_direction == 'hr'
    assert HashtagDiscoveryCfg(target_direction=None).target_direction is None
    assert HashtagDiscoveryCfg(target_direction='engineering').target_direction == 'engineering'


def test_post_rows_and_exclusions():
    message = NS(peer_id=NS(channel_id=1), id=3, date=None, message='job', views=22)
    chat = NS(id=1, username='Name', title='T', access_hash=12, broadcast=True)
    assert post_rows([message], [chat])[0]['username'] == 'name'
    candidates = [dict(username=x, real_posts=n, avg_views=n) for n, x in enumerate(
        ['@Cat', 'Mon', 'Removed', 'Queued', 'New'], 1)]
    result = select_new(candidates, catalog_names=['cat'], monitored=['@MON'],
                        removed=['removed'], queued=[{'username': '@queued'}])
    assert [c['username'] for c in result] == ['New']


def test_onboarding_rules():
    cached = dict(mode='pull', peer_id=1, access_hash=2)
    assert may_activate(cached, 30, 30, False)
    assert not may_activate(dict(cached, access_hash=None), 30, 30, False)
    assert not may_activate(cached, 0, 30, True)
    assert pull_pause([2, 5], 3, NS(uniform=lambda *_: 4)) == 20
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=14)
    old = (now - timedelta(days=20)).isoformat()
    recent = now.isoformat()
    rows = [dict(username='old', mode='pull', status='active', done_at=old),
            dict(username='recent', mode='pull', status='active', done_at=old),
            dict(username='young', mode='pull', status='active', done_at=recent),
            dict(username='push', mode='push', status='active', done_at=old)]
    assert silent_pull_rows(rows, {'recent': recent}, cutoff) == [rows[0]]
    assert silent_pull_rows(rows, {}, cutoff, read_ok={'recent'}) == [rows[1]]
    assert silent_pull_rows(rows, {}, cutoff, read_ok=set()) == []


def context(tmp_path):
    db = DB(tmp_path / 'test.sqlite')
    cfg = Config()
    cfg.hashtag.enabled = True
    cfg.hashtag.tags = ['job']
    cfg.hashtag.page_delay_seconds = [0, 0]
    return NS(db=db, app=NS(cfg=cfg, profile=Profile(), profiles={}), monitoring_active=True, tg_flood_until=0,
              tg_onboard_lock=asyncio.Lock(), log=logging.getLogger('test-hashtag'),
              notifier=NS(send=AsyncMock()))


def test_tick_happy_paid_and_unknown(tmp_path, monkeypatch):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    monkeypatch.setattr(io, 'search_tag', AsyncMock(return_value=(
        [row(1, 'vacancy recruiter'), row(2, 'vacancy driver #hr')], 1, False, None, [10])))
    result = asyncio.run(hashtag_tick(ctx, None))
    saved = json.loads(ctx.db.get_meta('hashtag_last_run'))
    assert saved['posts'] == 2
    assert saved['passed'] == saved['new_channels'] == saved['enqueued'] == 1
    assert saved['remains_before'] == saved['remains_after'] == 10
    assert result['catalog'] == result['enqueued'] == 1
    queued = ctx.db.onboard_list()[0]
    assert queued['mode'] == 'pull' and queued['peer_id'] == 1 and queued['access_hash'] == 101
    assert ctx.notifier.send.await_count == 1
    io.search_tag.return_value = ([], 1, False, None, [9])
    assert asyncio.run(hashtag_tick(ctx, None))['paid']
    assert json.loads(ctx.db.get_meta('hashtag_last_run'))['stopped'] == 'paid'
    assert ctx.db.get_meta('hashtag_paid_guard')
    ctx.db.set_meta('hashtag_paid_guard', '')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=None))
    io.search_tag.reset_mock()
    assert asyncio.run(hashtag_tick(ctx, None)) is None
    io.search_tag.assert_not_awaited()


def test_baseline_persisted_during_search_and_kept_on_ok(tmp_path, monkeypatch, caplog):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))

    async def client(request, **kwargs):
        assert ctx.db.get_meta('hashtag_quota_baseline') == '10'
        if type(request).__name__ == 'CheckSearchPostsFloodRequest':
            return NS(remains=10)
        return NS(messages=[], chats=[], next_rate=None)

    asyncio.run(hashtag_tick(ctx, client))
    assert ctx.db.get_meta('hashtag_quota_baseline') == '10'
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=9))
    monkeypatch.setattr(io, 'search_tag', AsyncMock(return_value=([], 1, False, None, [9])))
    asyncio.run(hashtag_tick(ctx, None))
    assert 'quota dropped outside our calls' in caplog.text
    assert not ctx.db.get_meta('hashtag_paid_guard')
    assert ctx.db.get_meta('hashtag_quota_baseline') == '9'


def test_search_pagination_cap_and_missing_hash(tmp_path):
    ctx = context(tmp_path)
    ctx.app.cfg.hashtag.daily_call_cap = 1
    chat = NS(id=1, username='a', title='a', access_hash=7, broadcast=True)
    message = NS(peer_id=NS(channel_id=1), id=1, date=None, message='job', views=30)
    async def client(request, **kwargs):
        if type(request).__name__ == 'CheckSearchPostsFloodRequest':
            return NS(remains=10)
        return NS(messages=[message], chats=[chat], next_rate=1)
    rows, calls, flooded, stop, remains = asyncio.run(search_tag(ctx, client, 'job', 3, [0, 0]))
    assert len(rows) == calls == 1 and not flooded
    assert stop == 'cap'
    ctx.app.cfg.hashtag.daily_call_cap = 3
    chat.access_hash = None
    rows, calls, flooded, stop, remains = asyncio.run(search_tag(ctx, client, 'job', 3, [0, 0]))
    assert len(rows) == calls == 1 and not flooded
    assert stop is None


def test_flood_and_enqueue_cap(tmp_path, monkeypatch):
    from telethon.errors import FloodWaitError

    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    client = AsyncMock(side_effect=FloodWaitError(request=None, capture=30))
    _, calls, flooded, stop, _ = asyncio.run(search_tag(ctx, client, 'job', 3, [0, 0]))
    assert flooded and calls == 1 and ctx.tg_flood_until > 0
    assert stop == 'flood'
    ctx.tg_flood_until = 0
    ctx.app.cfg.hashtag.auto_enqueue_daily_cap = 1
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    monkeypatch.setattr(io, 'search_tag', AsyncMock(return_value=(
        [row(1, 'vacancy recruiter alpha'), row(2, 'vacancy recruiter beta')], 1, False, None, [10])))
    result = asyncio.run(hashtag_tick(ctx, None))
    assert result['channels'] == 2 and result['catalog'] == result['enqueued'] == 1
    assert len(ctx.db.catalog_names()) == 1
    ctx.app.cfg.hashtag.auto_enqueue_daily_cap = 2
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    result = asyncio.run(hashtag_tick(ctx, None))
    assert result['catalog'] == result['enqueued'] == 1
    assert len(ctx.db.onboard_list()) == 2


def test_top_of_loop_flood_processes_fetched_rows(tmp_path, monkeypatch):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.app.cfg.hashtag.pages_per_run = 2
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    checks = iter([False, False, False, True])
    monkeypatch.setattr(io, 'in_flood_backoff', lambda _: next(checks, False))
    chat = NS(id=1, username='channel1', title='title', access_hash=101, broadcast=True)
    message = NS(peer_id=NS(channel_id=1), id=1, date=None, message='Ищем рекрутера, полный цикл подбора персонала', views=30)
    async def client(request, **kwargs):
        if type(request).__name__ == 'CheckSearchPostsFloodRequest':
            return NS(remains=10)
        return NS(messages=[message], chats=[chat], next_rate=1)
    result = asyncio.run(hashtag_tick(ctx, client))
    saved = json.loads(ctx.db.get_meta('hashtag_last_run'))
    assert result['enqueued'] == 1 and len(ctx.db.onboard_list()) == 1
    assert saved['stopped'] == 'flood' and saved['passed'] == 1


def test_unknown_quota_preserves_search_stop(tmp_path, monkeypatch):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    monkeypatch.setattr(io, 'search_tag', AsyncMock(return_value=([], 1, False, 'cap', [None])))
    asyncio.run(hashtag_tick(ctx, None))
    assert json.loads(ctx.db.get_meta('hashtag_last_run'))['stopped'] == 'cap'


def test_cached_pull_activation_does_not_resolve(tmp_path):
    from part_tg_monitor.channel_onboard_io import process_one

    ctx = context(tmp_path)
    ctx.tg_onboard_lock = asyncio.Lock()
    ctx.db.onboard_enqueue_with_peer([('cached', 0, 1, 10)])
    row_data = ctx.db.onboard_next_queued()
    client = NS(get_dialogs=AsyncMock(return_value=[]), get_entity=AsyncMock(),
                get_input_entity=AsyncMock())
    asyncio.run(process_one(ctx, client, row_data, None, lambda _: {}))
    client.get_entity.assert_not_awaited()
    client.get_input_entity.assert_not_awaited()
    assert ctx.db.onboard_list()[0]['status'] == 'active'
    assert ctx.db.onboard_attempts_since('2000-01-01') == 0


def test_stale_baseline_is_external(tmp_path, monkeypatch, caplog):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.db.set_meta('hashtag_quota_baseline', '10')
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=9))
    search = AsyncMock(return_value=([], 1, False, None, [9]))
    monkeypatch.setattr(io, 'search_tag', search)
    asyncio.run(hashtag_tick(ctx, None))
    search.assert_awaited_once()
    assert not ctx.db.get_meta('hashtag_paid_guard')
    assert 'quota dropped outside our calls' in caplog.text


def test_page_checks_order_and_failures(tmp_path):
    from telethon.errors import FloodWaitError

    ctx = context(tmp_path)
    chat = NS(id=1, username='a', title='a', access_hash=7, broadcast=True)
    msg = NS(peer_id=NS(channel_id=1), id=1, date=None, message='job', views=30)
    events = []
    async def client(request, **kwargs):
        assert ctx.tg_onboard_lock.locked()
        assert kwargs['flood_sleep_threshold'] == 0
        name = type(request).__name__
        events.append(name)
        if name == 'CheckSearchPostsFloodRequest':
            return NS(remains=10)
        return NS(messages=[msg], chats=[chat], next_rate=1)
    *_, remains = asyncio.run(search_tag(ctx, client, 'job', 2, [0, 0]))
    assert events == ['SearchPostsRequest', 'CheckSearchPostsFloodRequest'] * 2
    assert remains == [10, 10]
    assert ctx.db.get_meta('hashtag_quota_baseline') == '10'
    for error in (FloodWaitError(request=None, capture=30), RuntimeError('check failed')):
        ctx.tg_flood_until = 0
        client_mock = AsyncMock(side_effect=[NS(messages=[msg], chats=[chat], next_rate=1), error])
        rows, calls, flooded, stop, remains = asyncio.run(search_tag(ctx, client_mock, 'job', 2, [0, 0]))
        assert calls == 1 and remains == [None] and client_mock.await_count == 2
        assert rows == post_rows([msg], [chat])
        assert flooded == isinstance(error, FloodWaitError)
        assert stop == ('flood' if flooded else 'error')
        if flooded:
            assert ctx.tg_flood_until > 0
    ctx.tg_flood_until = 0
    client_mock = AsyncMock(side_effect=RuntimeError('search failed'))
    rows, calls, flooded, stop, remains = asyncio.run(search_tag(ctx, client_mock, 'job', 2, [0, 0]))
    assert rows == [] and calls == 1 and not flooded and stop == 'error' and remains == []


def test_tick_external_and_paid_windows(tmp_path, monkeypatch, caplog):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    monkeypatch.setattr(io.config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed')
    monkeypatch.setattr(io, 'check_remains', AsyncMock(return_value=10))
    search = AsyncMock(return_value=([row(1, 'vacancy recruiter')], 2, False, None, [10, 9]))
    monkeypatch.setattr(io, 'search_tag', search)
    result = asyncio.run(hashtag_tick(ctx, None))
    assert result['enqueued'] == 1 and not ctx.db.get_meta('hashtag_paid_guard')
    assert 'quota drop not attributed to hashtag search' in caplog.text
    search.return_value = ([], 2, False, None, [9, 8])
    assert asyncio.run(hashtag_tick(ctx, None))['paid']
    markup = ctx.notifier.send.await_args.kwargs['reply_markup']
    assert markup.inline_keyboard[0][0].callback_data == 'htg:resume'


def test_guard_alert_retry(tmp_path, monkeypatch, caplog):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.notifier.send.side_effect = [RuntimeError('send failed'), None]
    asyncio.run(io._paid_guard(ctx, 10, 9, 1))
    assert ctx.db.get_meta('hashtag_paid_guard') == 'paid'
    assert json.loads(ctx.db.get_meta('hashtag_guard_alert_pending')) == {
        'before': 10, 'after': 9, 'pages': 1}
    assert 'failed to send guard alert' in caplog.text
    check = AsyncMock()
    monkeypatch.setattr(io, 'check_remains', check)
    client = AsyncMock()
    assert asyncio.run(hashtag_tick(ctx, client)) is None
    check.assert_not_awaited()
    client.assert_not_awaited()
    assert ctx.notifier.send.await_count == 2
    first, second = ctx.notifier.send.await_args_list
    assert first.args == second.args
    assert second.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'htg:resume'
    assert not ctx.db.get_meta('hashtag_guard_alert_pending')
    assert ctx.db.get_meta('hashtag_paid_guard') == 'paid'


def test_guard_alert_invalid_pending_details(tmp_path, caplog):
    import part_tg_monitor.hashtag_discovery_io as io

    ctx = context(tmp_path)
    ctx.db.set_meta('hashtag_paid_guard', 'paid')
    ctx.db.set_meta('hashtag_guard_alert_pending', '1')
    asyncio.run(io._send_pending_guard_alert(ctx))
    assert 'invalid pending guard alert details' in caplog.text
    message = ctx.notifier.send.await_args
    assert 'до ?, после ?, страниц ?' in message.args[0]
    assert message.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'htg:resume'
    assert not ctx.db.get_meta('hashtag_guard_alert_pending')


def test_resume_handler(tmp_path):
    from part_tg_monitor.hashtag_discovery_io import register_hashtag_handlers

    ctx = context(tmp_path)
    handlers = []
    def register(*filters):
        return lambda handler: handlers.append(handler) or handler
    ctx.notifier.dp = NS(callback_query=register)
    ctx.notifier.owner_id = 123
    register_hashtag_handlers(ctx)
    cb = NS(answer=AsyncMock(), message=NS(edit_reply_markup=AsyncMock()))
    ctx.db.set_meta('hashtag_paid_guard', 'paid')
    ctx.db.set_meta('hashtag_quota_baseline', '10')
    ctx.db.set_meta('hashtag_guard_alert_pending', 'pending')
    asyncio.run(handlers[0](cb))
    assert not ctx.db.get_meta('hashtag_paid_guard')
    assert not ctx.db.get_meta('hashtag_quota_baseline')
    assert not ctx.db.get_meta('hashtag_guard_alert_pending')
    cb.answer.assert_awaited_with('Включено')
    ctx.notifier.send.assert_awaited_once()
    cb.message.edit_reply_markup.assert_awaited_with(reply_markup=None)
    asyncio.run(handlers[0](cb))
    cb.answer.assert_awaited_with('Хэштег-поиск уже включён')
    assert ctx.notifier.send.await_count == 1

def test_pull_loop_prunes_only_after_active_pass(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as io

    ctx = context(tmp_path)
    events = []

    async def run_once(active, flooded):
        ctx.monitoring_active = active
        monkeypatch.setattr(io, 'in_flood_backoff', lambda _: flooded)

        async def stop(*_):
            raise RuntimeError('stop loop')

        monkeypatch.setattr(io, 'background_sleep', stop)
        monkeypatch.setattr(io, 'pull_pass', AsyncMock(side_effect=lambda *_: events.append('pass') or {'ok'}))
        monkeypatch.setattr(io, 'prune_silent_pull', AsyncMock(side_effect=lambda _, names: events.append(names)))
        with pytest.raises(RuntimeError, match='stop loop'):
            await io.pull_loop(ctx, None, None, None, None)

    asyncio.run(run_once(False, False))
    asyncio.run(run_once(True, True))
    assert events == []
    asyncio.run(run_once(True, False))
    assert events == ['pass', {'ok'}]
