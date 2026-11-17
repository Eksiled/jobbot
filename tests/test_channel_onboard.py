import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telethon.errors import FloodWaitError
from telethon.tl.types import InputPeerChannel

import core.config as config
from core.config import Config, Profile
from core.db import DB
from core.diagnostics import _CLEANUP_LEGACY_WARNING, _remember_preview, _run_onboard_cleanup, setup
from part_tg_monitor import _entity_matches_channel, _index_dialogs_by_username, _prune_membership
from part_tg_monitor.channel_onboard import (
    JoinOutcome,
    JoinResult,
    cleanup_sets,
    completion_text,
    may_process,
    next_onboard_action,
    next_tick_seconds,
    progress_text,
    select_candidates,
    starter_set,
    word_match,
    words_pattern,
)
from part_tg_monitor.channel_onboard_io import (
    check_requested,
    dialogs_index,
    invalidate_dialogs,
    join_channel,
    process_one,
    pull_pass,
    retry_one_settings,
)


def test_channel_commands_do_not_claim_cv_onboard():
    dp = MagicMock()
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          log=logging.getLogger('test-onboard'))
    asyncio.run(setup(ctx))
    commands = {call.args[0].__name__: call.args[1].commands
                for call in dp.message.register.call_args_list}
    assert commands['on_onboard'] == ('channels',)
    assert commands['on_onboard_status'] == ('channels_status',)
    assert all('onboard' not in names for names in commands.values())


def _crow(name, direction='mixed', score=0, **fields):
    row = dict(username=name, purpose_direction=direction, quality_score=score, kind='channel',
               posts_seen=50, tier='keep', domain=None, title=None, sample_posts=None)
    row.update(fields)
    return row


def _pick3(rows, directions=('hr',), *, words=None, priority=None, targeted=10, general=20, weak=5):
    return starter_set(rows, list(directions), words=words, domain_priority=priority,
                       targeted_per_direction=targeted, general_count=general,
                       weak_min_posts=weak)


def _pick(*args, **kwargs):
    """(assigned, breakdown) — most tests do not care about the dropped count."""
    return _pick3(*args, **kwargs)[:2]


def _names(result):
    return [name for name, _, _ in result[0]]


def test_select_candidates_excludes_monitored_removed_queued():
    rows = [{'username': n, 'quality_score': s} for n, s in [('@A', 9), ('b', 8), ('C', 7), ('d', 6)]]
    assert [row['username'] for row in select_candidates(rows, {'a'}, {'@B'}, {'c'})] == ['d']


def test_starter_set_targeted_mixed_and_other():
    rows = [_crow('hr1', 'hr', 1), _crow('prod', 'product', 9), _crow('mix', 'mixed', 2),
            _crow('oth', 'other', 99), _crow('none', None, 99), _crow('sales', 'sales', 99)]
    result = _pick(rows, ['hr'])
    assert result == ([('hr1', 'push', 1), ('mix', 'push', 2)], {'hr': 1, 'mixed': 1})
    assert _names(_pick(rows, ['hr', 'product'])) == ['hr1', 'prod', 'mix']
    # 'mixed' is never a targeted direction.
    assert _pick(rows, ['mixed', 'hr'])[1] == {'hr': 1, 'mixed': 1}


def test_starter_set_quota_per_direction():
    rows = [_crow('hr_a', 'hr', 3), _crow('hr_b', 'hr', 2), _crow('hr_c', 'hr', 1),
            _crow('pm_a', 'product', 2), _crow('pm_b', 'product', 1),
            _crow('mix_a', 'mixed', 3), _crow('mix_b', 'mixed', 2), _crow('mix_c', 'mixed', 1)]
    assigned, breakdown = _pick(rows, ['hr', 'product'], targeted=2, general=1)
    assert [name for name, _, _ in assigned] == ['hr_a', 'hr_b', 'pm_a', 'pm_b', 'mix_a']
    assert {mode for _, mode, _ in assigned} == {'push'}
    assert breakdown == {'hr': 2, 'product': 2, 'mixed': 1}


def test_starter_set_shortage_grows_general():
    rows = [_crow('hr_a', 'hr', 1)] + [_crow(f'mix_{i}', 'mixed', 10 - i) for i in range(5)]
    assigned, breakdown = _pick(rows, ['hr'], targeted=3, general=1)
    assert [name for name, _, _ in assigned] == ['hr_a', 'mix_0', 'mix_1', 'mix_2']
    assert breakdown == {'hr': 1, 'mixed': 3}


def test_starter_set_general_short_gives_fewer():
    rows = [_crow('mix_a', 'mixed', 2), _crow('mix_b', 'mixed', 1), _crow('oth', 'other', 5)]
    assert _pick(rows, ['hr'], targeted=3, general=1) == (
        [('mix_a', 'push', 2), ('mix_b', 'push', 1)], {'hr': 0, 'mixed': 2})


def test_starter_set_weak_chat_last_but_selected_when_room():
    rows = [_crow('weak_chat', score=100, kind='chat', posts_seen=2),
            _crow('solid_chat', score=50, kind='chat', posts_seen=5),
            _crow('channel', score=1)]
    assert _names(_pick(rows, targeted=0, general=2)) == ['solid_chat', 'channel']
    assert _names(_pick(rows, targeted=0, general=3)) == ['solid_chat', 'channel', 'weak_chat']
    # A channel with few posts is not a weak label: only chats are.
    rows = [_crow('few_posts', score=100, posts_seen=0), _crow('other', score=1)]
    assert _names(_pick(rows, targeted=0, general=1)) == ['few_posts']


def test_starter_set_order_title_share_domain_tier_score():
    hit = json.dumps(['Recruiter wanted', 'Senior recruiter'])
    half = json.dumps(['Recruiter wanted', 'Designer wanted'])
    rows = [_crow('chan_q2', score=10, tier='keep'),
            _crow('chan_q', score=50, tier='keep'),
            _crow('chan_tier', score=0, tier='shortlist'),
            _crow('chan_dom', score=0, tier='drop', domain='crypto'),
            _crow('chan_half', score=100, tier='shortlist', domain='crypto', sample_posts=half),
            _crow('chan_full', score=0, tier='drop', sample_posts=hit),
            _crow('chan_title', score=0, tier='drop', title='Recruiter jobs')]
    result = _pick(rows, words={'mixed': ['recruiter']}, priority={'mixed': ['crypto']})
    assert _names(result) == ['chan_title', 'chan_full', 'chan_half', 'chan_dom', 'chan_tier',
                              'chan_q', 'chan_q2']


def test_starter_set_targeted_bucket_uses_direction_words():
    rows = [_crow('dev_jobs', 'engineering', 9), _crow('qa_hub', 'engineering', 1),
            _crow('mix_dev', 'mixed', 9), _crow('mix_qa', 'mixed', 1)]
    words = {'engineering': ['qa'], 'mixed': ['qa']}
    assert _names(_pick(rows, ['engineering'], words=words, targeted=1, general=1)) == [
        'qa_hub', 'mix_qa']


def test_word_match_is_word_boundary_not_substring():
    pattern = words_pattern(['qa', 'hr', 'ta manager', 'рекрут'])
    row = _crow('aquarium_squad', title='Aquarium squad walks through',
                sample_posts=json.dumps(['aquarium', 'squad', 'through', 'task manager']))
    assert word_match(row, pattern) == (False, 0.0)
    assert word_match(_crow('jun_qa'), pattern) == (True, 0.0)
    assert word_match(_crow('x', title='HRBP вакансии'), pattern)[0]
    row = _crow('x', sample_posts=json.dumps(['Ищем рекрутера', 'QA engineer', 'nothing', 'TA Manager']))
    assert word_match(row, pattern) == (False, 0.75)


def test_words_pattern_empty_is_neutral():
    assert words_pattern([]) is None
    assert words_pattern(['', '  ']) is None
    row = _crow('qa', title='qa', sample_posts=json.dumps(['qa']))
    assert word_match(row, None) == (False, 0.0)
    rows = [_crow('b_qa', score=1), _crow('a_plain', score=2)]
    assert _names(_pick(rows, words={'mixed': []})) == ['a_plain', 'b_qa']
    assert _names(_pick(rows)) == ['a_plain', 'b_qa']


def test_bad_sample_posts_treated_as_none_with_one_warning(caplog):
    rows = [_crow('bad_json', score=3, sample_posts='not json'),
            _crow('bad_shape', score=2, sample_posts='{"a": 1}'),
            _crow('bad_items', score=1, sample_posts='[1, 2]'),
            _crow('good', score=0, sample_posts=json.dumps(['qa needed']))]
    with caplog.at_level(logging.WARNING):
        result = _pick(rows, words={'mixed': ['qa']})
    assert _names(result) == ['good', 'bad_json', 'bad_shape', 'bad_items']
    warnings = [r for r in caplog.records if 'sample_posts' in r.getMessage()]
    assert len(warnings) == 1 and 'bad_json' in warnings[0].getMessage()
    assert word_match(rows[0], words_pattern(['qa'])) == (False, 0.0)


def test_starter_set_deduplicates_normalized_usernames():
    rows = [_crow(' @Alpha ', score=3), _crow('alpha', score=9), _crow('', score=99)]
    assert _pick(rows) == ([('alpha', 'push', 3)], {'hr': 0, 'mixed': 1})


def test_second_call_gives_next_batch():
    rows = [_crow(f'mix_{i}', score=10 - i) for i in range(4)]
    first = _pick(select_candidates(rows, [], [], []), targeted=0, general=2)[0]
    assert [name for name, _, _ in first] == ['mix_0', 'mix_1']
    queued = [{'username': name} for name, _, _ in first]
    second = _pick(select_candidates(rows, [], [], queued), targeted=0, general=2)[0]
    assert [name for name, _, _ in second] == ['mix_2', 'mix_3']


def test_starter_set_sqlite_rows(tmp_path):
    db = DB(tmp_path / 'catalog.sqlite')
    try:
        db.upsert_catalog_channel('qa_jobs', domain='fintech', quality_score=5, posts_seen=30)
        db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies', "
                        "purpose_direction='engineering', liveness='active_30d'")
        db.conn.commit()
        db.set_catalog_samples({'qa_jobs': ['QA engineer']})
        rows = db.onboard_catalog_candidates(0.5)
        assert _pick(rows, ['engineering'], words={'engineering': ['qa']}) == (
            [('qa_jobs', 'push', 5)], {'engineering': 1, 'mixed': 0})
        assert word_match(rows[0], words_pattern(['qa'])) == (True, 1.0)
    finally:
        db.close()


def test_onboard_candidates_uses_labels_profile_words_and_quotas(tmp_path, monkeypatch):
    from core.diagnostics import _onboard_candidates

    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    db = DB(tmp_path / 'catalog.sqlite')
    cfg = Config()
    cfg.tg_monitor.channels = []
    cfg.onboard.starter_targeted = 1
    cfg.onboard.starter_general = 1
    profile = Profile(direction='engineering', target_roles=['QA Engineer'], filter_keywords=['qa'])
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg, profiles={'qa': profile}, profile=profile),
                          log=logging.getLogger('test-onboard'))
    try:
        for name, direction, score in [('dev_jobs', 'engineering', 9), ('qa_jobs', 'engineering', 1),
                                       ('all_jobs', 'mixed', 9), ('hr_jobs', 'hr', 99)]:
            db.upsert_catalog_channel(name, tier='drop', quality_score=score, posts_seen=30)
            db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies', "
                            "purpose_direction=?, liveness='active_30d' WHERE username=?",
                            (direction, name))
        db.conn.commit()
        assigned, breakdown, dropped = _onboard_candidates(ctx, with_breakdown=True)
        assert assigned == [('qa_jobs', 'push', 1), ('all_jobs', 'push', 9)]
        assert breakdown == {'engineering': 1, 'mixed': 1} and dropped == 0
        db.onboard_enqueue(assigned)
        assert _onboard_candidates(ctx) == [('dev_jobs', 'push', 9)]
    finally:
        db.close()


def test_starter_set_ranking_is_fast_enough():
    import time

    words = [f'word{i}' for i in range(70)]
    posts = json.dumps(['Lorem ipsum dolor sit amet, consectetur adipiscing elit ' * 8] * 20)
    rows = [_crow(f'chan_{i}', score=i, sample_posts=posts) for i in range(1000)]
    started = time.perf_counter()
    _pick(rows, words={'mixed': words})
    assert time.perf_counter() - started < 5


def test_mixed_target_direction_rejected():
    import pytest
    from pydantic import ValidationError

    from core.config import HashtagDiscoveryCfg
    with pytest.raises(ValidationError):
        HashtagDiscoveryCfg(target_direction='mixed')


def test_pacing_and_cleanup():
    assert may_process(29, 30, False)
    assert not may_process(30, 30, False)
    assert not may_process(0, 30, True)
    class Rng:
        def uniform(self, a, b):
            return a
    assert next_tick_seconds(40, 10, Rng()) == 1800
    rows = [dict(username=n, status=s, mode=m, was_member=w) for n, s, m, w in [
        ('a', 'active', 'push', 0), ('b', 'active', 'pull', 1),
        ('c', 'queued', 'push', 0), ('d', 'active', 'pull', 0), ('e', 'requested', 'pull', 0)]]
    assert cleanup_sets(rows, ['@A', 'B', 'c', 'old']) == ({'a', 'b', 'd', 'e'}, {'old'})
    assert progress_text({('push', 'active'): 2, ('pull', 'queued'): 1}, 3) == (
        'Подключено 2 из 3 (push 2 — подписка, pull 0 — чтение без подписки)'
        ' · ждут подключения 1 · ждут одобрения заявки 0 · ошибок 0')
    assert progress_text({('push', 'active'): 1, ('pull', 'left'): 2}, 3) == (
        'Подключено 1 из 1 (push 1 — подписка, pull 0 — чтение без подписки)'
        ' · ждут подключения 0 · ждут одобрения заявки 0 · ошибок 0')


def _runtime_context(tmp_path):
    db = DB(tmp_path / 'runtime.sqlite')
    cfg = Config()
    cfg.onboard.pull_delay_seconds = [0, 0]
    cfg.onboard.cleanup_delay_seconds = [0, 0]
    return SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg),
                           log=logging.getLogger('test-onboard'), tg_flood_until=0,
                           monitoring_active=True, background_status={}, tg_onboard_lock=asyncio.Lock(),
                           notifier=SimpleNamespace(send=_noop))


def test_completion_text():
    counts = {('push', 'active'): 3, ('pull', 'active'): 4,
              ('push', 'queued'): 2, ('pull', 'joining'): 1,
              ('push', 'requested'): 2, ('pull', 'failed'): 5,
              ('push', 'left'): 10}
    details = ('\nПодробно: push 3 — подписка, pull 4 — чтение без подписки'
               ' · ждут подключения 3 · ждут одобрения заявки 2')
    assert completion_text(7, counts, sum(counts.values())) == (
        'Онбординг каналов завершён: +7 новых · всего на чтении 7 · ошибок 5' + details)
    assert completion_text(0, counts, sum(counts.values())).startswith(
        'Онбординг каналов завершён: +0 новых · всего на чтении 7')
    assert completion_text(None, counts, sum(counts.values())).startswith(
        'Онбординг каналов завершён: всего на чтении 7')


def test_onboard_loop_reports_batch_delta(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as io

    ctx = _runtime_context(tmp_path)
    ctx.notifier.send = AsyncMock()
    ctx.db.onboard_enqueue([('old', 'pull', 3), ('new1', 'pull', 2), ('new2', 'pull', 1)])
    ctx.db.onboard_mark('old', status='active', done_at='2000-01-01T00:00:00+00:00')

    async def activate(ctx, client, row, join, index_dialogs):
        ctx.db.onboard_mark(row['username'], status='active', done_at=io.utcnow_iso())

    async def sleep(ctx, name, delay):
        if ctx.notifier.send.called:
            raise asyncio.CancelledError

    monkeypatch.setattr(io, 'process_one', activate)
    monkeypatch.setattr(io, 'background_sleep', sleep)
    monkeypatch.setattr(io, 'maybe_check_manual_unsubscribes', AsyncMock())
    try:
        try:
            asyncio.run(io.onboard_loop(ctx, None, None, None))
        except asyncio.CancelledError:
            pass
        text = ctx.notifier.send.call_args.args[0]
        assert '+2 новых' in text
        assert 'всего на чтении 3' in text
        assert ctx.db.get_meta('onboard_batch_started') is None
    finally:
        ctx.db.close()


def test_onboard_loop_clears_batch_start_when_send_fails(tmp_path, monkeypatch):
    import pytest

    import part_tg_monitor.channel_onboard_io as io

    ctx = _runtime_context(tmp_path)
    ctx.notifier.send = AsyncMock(side_effect=RuntimeError('send failed'))
    ctx.db.onboard_enqueue([('new', 'pull', 1)])

    async def activate(ctx, client, row, join, index_dialogs):
        ctx.db.onboard_mark(row['username'], status='active', done_at=io.utcnow_iso())

    monkeypatch.setattr(io, 'process_one', activate)
    monkeypatch.setattr(io, 'maybe_check_manual_unsubscribes', AsyncMock())
    try:
        with pytest.raises(RuntimeError, match='send failed'):
            asyncio.run(io.onboard_loop(ctx, None, None, None))
        assert ctx.db.get_meta('onboard_batch_started') is None
    finally:
        ctx.db.close()


def test_onboard_loop_preserves_batch_start_after_restart(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as io

    ctx = _runtime_context(tmp_path)
    ctx.notifier.send = AsyncMock()
    started = '2020-01-01T00:00:00+00:00'
    ctx.db.set_meta('onboard_batch_started', started)
    ctx.db.onboard_enqueue([('before', 'pull', 2), ('after', 'pull', 1)])
    ctx.db.onboard_mark('before', status='active', done_at='2021-01-01T00:00:00+00:00')

    async def activate(ctx, client, row, join, index_dialogs):
        assert ctx.db.get_meta('onboard_batch_started') == started
        ctx.db.onboard_mark(row['username'], status='active', done_at=io.utcnow_iso())

    async def sleep(ctx, name, delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(io, 'process_one', activate)
    monkeypatch.setattr(io, 'background_sleep', sleep)
    monkeypatch.setattr(io, 'maybe_check_manual_unsubscribes', AsyncMock())
    try:
        try:
            asyncio.run(io.onboard_loop(ctx, None, None, None))
        except asyncio.CancelledError:
            pass
        assert '+2 новых' in ctx.notifier.send.call_args.args[0]
        assert ctx.db.get_meta('onboard_batch_started') is None
    finally:
        ctx.db.close()


async def _noop(*args, **kwargs):
    pass


def test_join_mutes_archives_and_existing_member_is_untouched(tmp_path):

    class Client:
        def __init__(self, member=False, mute_error=False):
            self.entity = SimpleNamespace(username='testchannel')
            self.member = member
            self.mute_error = mute_error
            self.calls = []
        async def get_dialogs(self):
            return [SimpleNamespace(entity=self.entity)] if self.member else []
        async def get_entity(self, name):
            self.calls.append('resolve')
            return self.entity
        async def get_input_entity(self, entity):
            return InputPeerChannel(123, 456)
        async def __call__(self, request):
            name = type(request).__name__
            self.calls.append(name)
            if self.mute_error and name == 'UpdateNotifySettingsRequest':
                raise OSError('offline')

    ctx = _runtime_context(tmp_path)
    client = Client()
    result = asyncio.run(join_channel(ctx, client, 'testchannel', _index_dialogs_by_username, set()))
    assert result.outcome == JoinOutcome.JOINED
    assert result.settings_ok
    assert client.calls == ['resolve', 'JoinChannelRequest', 'UpdateNotifySettingsRequest',
                            'EditPeerFoldersRequest']
    client = Client(member=True)
    ctx.tg_dialogs_cache = None
    result = asyncio.run(join_channel(ctx, client, 'testchannel', _index_dialogs_by_username, set()))
    assert result.outcome == JoinOutcome.ALREADY_MEMBER
    assert client.calls == []
    client = Client(mute_error=True)
    ctx.tg_dialogs_cache = None
    result = asyncio.run(join_channel(ctx, client, 'testchannel', _index_dialogs_by_username, set()))
    assert result.outcome == JoinOutcome.JOINED
    assert not result.settings_ok
    assert 'EditPeerFoldersRequest' in client.calls
    ctx.db.close()


def test_flood_and_owned_membership_queue_results(tmp_path):

    class Client:
        async def get_dialogs(self):
            return []
        async def get_entity(self, name):
            return SimpleNamespace(username=name)
        async def __call__(self, request):
            raise FloodWaitError(request=None, capture=60)
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('a', 'push', 2), ('b', 'push', 1)])
    client = Client()
    async def join(name, **kwargs):
        return await join_channel(ctx, client, name, _index_dialogs_by_username, set())
    asyncio.run(process_one(ctx, client, ctx.db.onboard_next_queued(), join, _index_dialogs_by_username))
    row = next(row for row in ctx.db.onboard_list() if row['username'] == 'a')
    assert row['attempts'] == 1 and row['status'] == 'queued'
    assert ctx.db.onboard_next_queued()['username'] == 'b'
    ctx.db.onboard_mark('a', status='failed')
    async def owned(name, **kwargs):
        return JoinResult(JoinOutcome.ALREADY_MEMBER, object())
    asyncio.run(process_one(ctx, client, ctx.db.onboard_next_queued(), owned, _index_dialogs_by_username))
    assert ctx.db.onboard_list(status='active')[0]['was_member'] == 1
    ctx.db.close()


def test_pull_processes_chronologically_and_updates_cursor(tmp_path):

    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('pullchannel', 'pull', 1)])
    ctx.db.onboard_mark('pullchannel', status='active', peer_id=123, access_hash=456)
    messages = [SimpleNamespace(id=i, date=datetime.now(UTC), message=str(i)) for i in (3, 1, 2)]
    class Client:
        async def iter_messages(self, peer, **kwargs):
            for msg in messages:
                yield msg
    calls = []
    async def process(ctx, client, digest, monitored, source, msg, *, backfill):
        calls.append((source.username, msg.id, backfill))
    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        assert await pull_pass(ctx, Client(), None, set(), process) == {'pullchannel'}
    asyncio.run(run())
    assert calls == [('pullchannel', 1, True), ('pullchannel', 2, True), ('pullchannel', 3, True)]
    assert ctx.db.onboard_pull_active()[0]['last_msg_id'] == 3
    ctx.db.close()


def test_pull_pass_reports_only_processed_channels_before_flood(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as io

    ctx = _runtime_context(tmp_path)
    rows = [dict(username=name, peer_id=i, access_hash=100, last_msg_id=0)
            for i, name in enumerate(('ok', 'error', 'flood', 'unreached'), 1)]
    monkeypatch.setattr(ctx.db, 'onboard_pull_active', lambda: rows)
    monkeypatch.setattr(ctx.db, 'onboard_mark', lambda *args, **kwargs: None)
    monkeypatch.setattr(io.asyncio, 'sleep', AsyncMock())

    class Client:
        async def iter_messages(self, peer, **kwargs):
            yield SimpleNamespace(id=peer.channel_id, date=datetime.now(UTC), message='job')

    async def process(ctx, client, digest, monitored, source, message, *, backfill):
        if source.username == 'error':
            raise RuntimeError('transient')
        if source.username == 'flood':
            raise FloodWaitError(request=None, capture=60)

    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        assert await pull_pass(ctx, Client(), None, set(), process) == {'ok'}

    asyncio.run(run())
    ctx.db.close()


def test_pull_first_read_advances_cursor_past_old_posts(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('quiet', 'pull', 1)])
    ctx.db.onboard_mark('quiet', status='active', peer_id=123, access_hash=456)
    old = datetime.now(UTC) - timedelta(hours=ctx.app.cfg.onboard.pull_first_hours + 1)
    calls = []

    class Client:
        async def iter_messages(self, peer, **kwargs):
            calls.append(kwargs)
            if 'min_id' not in kwargs:
                for msg_id in (3, 2, 1):
                    yield SimpleNamespace(id=msg_id, date=old, message='old')

    async def process(*args, **kwargs):
        raise AssertionError('old messages must not be processed')

    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        await pull_pass(ctx, Client(), None, set(), process)
        assert ctx.db.onboard_pull_active()[0]['last_msg_id'] == 3
        await pull_pass(ctx, Client(), None, set(), process)

    asyncio.run(run())
    assert calls[0] == {'limit': ctx.app.cfg.onboard.pull_read_limit}
    assert calls[1] == {'limit': None, 'min_id': 3, 'reverse': True}
    ctx.db.close()


def test_cleanup_excludes_owned_and_does_not_resolve(tmp_path, monkeypatch):

    ctx = _runtime_context(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    config.EXTRA_CHANNELS_PATH.write_text('legacy\nowned\n', encoding='utf-8')
    ctx.db.onboard_enqueue([('owned', 'push', 3), ('bot', 'push', 2), ('pull', 'pull', 1)])
    for name in ('owned', 'bot', 'pull'):
        ctx.db.onboard_mark(name, status='active', was_member=int(name in ('owned', 'pull')))
    ctx.db.set_meta('onboard_push_paused', 'ChannelsTooMuchError')
    class Client:
        async def get_dialogs(self):
            return [SimpleNamespace(entity=SimpleNamespace(username=n)) for n in ('owned', 'bot', 'legacy')]
        async def get_entity(self, name):
            raise AssertionError('cleanup must not resolve')
    calls = []
    async def cleanup(name, leave, dialogs):
        calls.append((name, leave))
        config.add_removed_channel(name)
    ctx.tg_client = Client()
    ctx.tg_cleanup_channel = cleanup
    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        await _run_onboard_cleanup(ctx, 'queue', {'owned', 'bot', 'pull'})
        await _run_onboard_cleanup(ctx, 'legacy', {'owned', 'legacy'})
    asyncio.run(run())
    assert calls == [('bot', True), ('pull', False), ('legacy', True)]
    assert not ctx.db.get_meta('onboard_push_paused')
    assert ctx.db.onboard_list(status='active')[0]['username'] == 'owned'
    ctx.db.close()


def test_cleanup_requested_uses_dialogs_and_marks_left(tmp_path, monkeypatch):
    from telethon.tl.functions.channels import LeaveChannelRequest

    ctx = _runtime_context(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    ctx.db.onboard_enqueue([('missing', 'push', 1), ('approved', 'pull', 1)])
    for name in ('missing', 'approved'):
        ctx.db.onboard_mark(name, status='requested')
    entity = SimpleNamespace(username='approved')
    calls = []

    class Client:
        async def get_dialogs(self):
            return [SimpleNamespace(entity=entity)]

        async def __call__(self, request):
            calls.append(request)

    ctx.tg_client = Client()

    async def cleanup(name, leave, dialogs):
        if leave and name in dialogs:
            await ctx.tg_client(LeaveChannelRequest(dialogs[name]))
        config.add_removed_channel(name)
        return True

    ctx.tg_cleanup_channel = cleanup
    asyncio.run(_run_onboard_cleanup(ctx, 'queue', {'missing', 'approved'}))
    assert len(calls) == 1 and calls[0].channel is entity
    assert {row['status'] for row in ctx.db.onboard_list()} == {'left'}
    assert set(config.REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()) == {
        '@missing', '@approved'}
    ctx.db.close()


def test_join_already_participant_error_does_not_mute_or_archive(tmp_path):

    class UserAlreadyParticipantError(Exception):
        pass
    class Client:
        def __init__(self):
            self.calls = []
        async def get_dialogs(self):
            return []
        async def get_entity(self, name):
            return SimpleNamespace(username=name)
        async def __call__(self, request):
            self.calls.append(type(request).__name__)
            raise UserAlreadyParticipantError()
    ctx = _runtime_context(tmp_path)
    client = Client()
    result = asyncio.run(join_channel(ctx, client, 'owned', _index_dialogs_by_username, set()))
    assert result.outcome == JoinOutcome.ALREADY_MEMBER
    assert client.calls == ['JoinChannelRequest']
    ctx.db.close()


def test_transient_queue_error_remains_queued(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('unstable', 'push', 1)])
    async def join(name, **kwargs):
        return JoinResult(JoinOutcome.NOT_RESOLVED, error='ConnectionError')
    for attempt in range(1, 9):
        row = ctx.db.onboard_list()[0]
        asyncio.run(process_one(ctx, None, row, join, None))
        row = ctx.db.onboard_list()[0]
        assert row['attempts'] == attempt
        assert row['status'] == 'queued'
    ctx.db.close()


def test_interrupted_join_recovers_as_bot_owned(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboarding_io

    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('channel', 'push', 1)])
    monkeypatch.setattr(onboarding_io, 'append_extra_channel', lambda name: None)

    class Crash(BaseException):
        pass

    class Client:
        recovered = False
        requests = []

        async def get_dialogs(self):
            return [SimpleNamespace(entity=SimpleNamespace(username='channel'))] if self.recovered else []

        async def get_entity(self, name):
            return SimpleNamespace(username=name)

        async def get_input_entity(self, entity):
            return InputPeerChannel(123, 456)

        async def __call__(self, request):
            self.requests.append(type(request).__name__)
            if not self.recovered:
                raise Crash()

    client = Client()

    async def join(name, *, queue, recovering, **kwargs):
        assert queue
        return await join_channel(ctx, client, name, _index_dialogs_by_username, set(),
                                  recovering=recovering,
                                  before_join=lambda: ctx.db.onboard_mark(name, status='joining'))

    try:
        asyncio.run(process_one(ctx, client, ctx.db.onboard_next_queued(), join, None))
    except Crash:
        pass
    else:
        raise AssertionError('expected interruption')
    row = ctx.db.onboard_next_queued()
    assert row['status'] == 'joining'
    client.recovered = True
    ctx.tg_dialogs_cache = None
    asyncio.run(process_one(ctx, client, row, join, None))
    row = ctx.db.onboard_list()[0]
    assert (row['status'], row['was_member'], row['settings_ok']) == ('active', 0, 1)
    assert client.requests == ['JoinChannelRequest', 'UpdateNotifySettingsRequest',
                               'EditPeerFoldersRequest']
    ctx.db.close()


def test_joining_recovery_keeps_marker_until_a_join_request_fails(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('channel', 'push', 1)])
    ctx.db.onboard_mark('channel', status='joining')

    async def transient(name, **kwargs):
        return JoinResult(JoinOutcome.NOT_RESOLVED, error='ConnectionError')

    async def rejected(name, **kwargs):
        return JoinResult(JoinOutcome.FLOOD, error='FloodWaitError', join_attempt_failed=True)

    asyncio.run(process_one(ctx, None, ctx.db.onboard_next_queued(), transient, None))
    assert ctx.db.onboard_next_queued()['status'] == 'joining'
    asyncio.run(process_one(ctx, None, ctx.db.onboard_next_queued(), rejected, None))
    assert ctx.db.onboard_next_queued()['status'] == 'queued'
    ctx.db.close()


def test_settings_retry_uses_dialogs_and_never_changes_owned(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('bot', 'push', 2), ('owned', 'push', 1)])
    ctx.db.onboard_mark('bot', status='active', was_member=0)
    ctx.db.onboard_mark('owned', status='active', was_member=1)

    class Client:
        def __init__(self):
            self.calls = []

        async def get_dialogs(self):
            self.calls.append('dialogs')
            return [SimpleNamespace(entity=SimpleNamespace(username='bot'))]

        async def get_entity(self, name):
            raise AssertionError('settings retry must not resolve')

        async def get_input_entity(self, entity):
            return InputPeerChannel(1, 2)

        async def __call__(self, request):
            self.calls.append(type(request).__name__)

    client = Client()

    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        rows = {row['username']: row for row in ctx.db.onboard_list()}
        await retry_one_settings(ctx, client, _index_dialogs_by_username, rows['owned'])
        await retry_one_settings(ctx, client, _index_dialogs_by_username, rows['bot'])

    asyncio.run(run())
    assert client.calls == ['dialogs', 'UpdateNotifySettingsRequest', 'EditPeerFoldersRequest']
    rows = {row['username']: row for row in ctx.db.onboard_list()}
    assert rows['bot']['settings_ok'] == 1 and rows['owned']['settings_ok'] == 0
    ctx.db.close()


def test_pull_incremental_cap_preserves_oldest_gap(tmp_path, caplog):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('pull', 'pull', 1)])
    ctx.db.onboard_mark('pull', status='active', peer_id=1, access_hash=2, last_msg_id=10)
    seen = []

    class Client:
        async def iter_messages(self, peer, **kwargs):
            assert kwargs == {'min_id': 10, 'limit': None, 'reverse': True}
            for msg_id in range(11, 612):
                yield SimpleNamespace(id=msg_id, date=datetime.now(UTC), message=str(msg_id))

    async def process(ctx, client, digest, monitored, source, message, *, backfill):
        seen.append(message.id)

    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        await pull_pass(ctx, Client(), None, set(), process)

    asyncio.run(run())
    assert seen == list(range(11, 511))
    assert ctx.db.onboard_pull_active()[0]['last_msg_id'] == 510
    assert '500 message safety cap' in caplog.text
    ctx.db.close()


def test_pruning_preserves_owned_membership_and_records_left(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('owned', 'push', 2), ('bot', 'push', 1)])
    ctx.db.onboard_mark('owned', status='active', was_member=1)
    ctx.db.onboard_mark('bot', status='active', was_member=0)
    calls = []

    class Client:
        async def get_dialogs(self):
            calls.append(('dialogs',))
            return [SimpleNamespace(entity=SimpleNamespace(username='bot'))]

        async def get_entity(self, name):
            raise AssertionError('pruning must not resolve usernames')

        async def __call__(self, request):
            calls.append(('leave', type(request).__name__))

    asyncio.run(_prune_membership(ctx, Client(), 'owned'))
    assert not calls
    asyncio.run(_prune_membership(ctx, Client(), 'bot'))
    assert calls == [('dialogs',), ('leave', 'LeaveChannelRequest')]
    assert all(row['status'] == 'left' and row['left_at'] for row in ctx.db.onboard_list())
    ctx.db.close()


def test_cleanup_legacy_warning_is_explicit():
    assert _CLEANUP_LEGACY_WARNING == (
        'ВНИМАНИЕ: в этом блоке могут быть каналы, на которые ты подписался сам до бота — '
        'проверь список перед подтверждением.')


def test_settings_failure_is_retried_and_flood_pauses_retry(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('bot', 'push', 1)])
    ctx.db.onboard_mark('bot', status='active')

    class Client:
        fail = True
        calls = []

        async def get_dialogs(self):
            self.calls.append('dialogs')
            return [SimpleNamespace(entity=SimpleNamespace(username='bot'))]

        async def get_input_entity(self, entity):
            return InputPeerChannel(1, 2)

        async def __call__(self, request):
            self.calls.append(type(request).__name__)
            if self.fail and type(request).__name__ == 'EditPeerFoldersRequest':
                raise OSError('offline')

    client = Client()

    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        row = ctx.db.onboard_list()[0]
        await retry_one_settings(ctx, client, _index_dialogs_by_username, row)
        assert ctx.db.onboard_list()[0]['settings_ok'] == 0
        ctx.tg_flood_until = float('inf')
        before = len(client.calls)
        await retry_one_settings(ctx, client, _index_dialogs_by_username, row)
        assert len(client.calls) == before
        ctx.tg_flood_until = 0
        client.fail = False
        await retry_one_settings(ctx, client, _index_dialogs_by_username, row)

    asyncio.run(run())
    assert ctx.db.onboard_list()[0]['settings_ok'] == 1
    ctx.db.close()


def test_subscription_limit_pauses_push_but_not_pull_and_counts_attempt(tmp_path):
    ctx = _runtime_context(tmp_path)
    notifications = []
    async def notify(message):
        notifications.append(message)
    ctx.notifier.send = notify
    ctx.db.onboard_enqueue([('push', 'push', 2), ('pull', 'pull', 1)])
    async def join(name, **kwargs):
        return JoinResult(JoinOutcome.JOIN_FAILED, error='ChannelsTooMuchError',
                          join_attempt_failed=True)
    row = ctx.db.onboard_next_queued()
    asyncio.run(process_one(ctx, None, row, join, None))
    assert ctx.db.get_meta('onboard_push_paused')
    assert ctx.db.onboard_next_queued(skip_push=True)['username'] == 'pull'
    assert ctx.db.onboard_list(mode='push')[0]['attempts'] == 0
    assert ctx.db.onboard_attempts_since('2000') == 1
    asyncio.run(process_one(ctx, None, row, join, None))
    assert len(notifications) == 1
    assert ctx.db.onboard_attempts_since('2000') == 2
    ctx.db.close()


def test_empty_dialog_snapshot_is_not_cached(tmp_path):
    ctx = _runtime_context(tmp_path)
    class Client:
        calls = 0
        async def get_dialogs(self):
            self.calls += 1
            return []
    client = Client()
    async def run():
        await dialogs_index(ctx, client, _index_dialogs_by_username)
        await dialogs_index(ctx, client, _index_dialogs_by_username)
    asyncio.run(run())
    assert client.calls == 2
    assert getattr(ctx, 'tg_dialogs_cache', None) is None
    ctx.db.close()


def test_dialog_cache_and_invalidation(tmp_path):
    ctx = _runtime_context(tmp_path)
    class Client:
        calls = 0
        async def get_dialogs(self):
            self.calls += 1
            return [SimpleNamespace(entity=SimpleNamespace(id=1, username='chan'))]
    client = Client()
    async def run():
        await dialogs_index(ctx, client, _index_dialogs_by_username)
        await dialogs_index(ctx, client, _index_dialogs_by_username)
        assert client.calls == 1
        invalidate_dialogs(ctx)
        await dialogs_index(ctx, client, _index_dialogs_by_username)
    asyncio.run(run())
    assert client.calls == 2
    ctx.db.close()


def test_cached_peer_is_reused_after_join_failure(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('test', 'push', 1)])
    class Client:
        resolves = 0
        async def get_dialogs(self):
            return []
        async def get_entity(self, name):
            self.resolves += 1
            return SimpleNamespace(id=123, access_hash=456, username=name)
        async def __call__(self, request):
            raise ConnectionError('offline')
    client = Client()
    async def join(name, **kwargs):
        return await join_channel(ctx, client, name, _index_dialogs_by_username, set(),
                                  peer_id=kwargs['peer_id'], access_hash=kwargs['access_hash'])
    asyncio.run(process_one(ctx, client, ctx.db.onboard_next_queued(), join, None))
    row = ctx.db.onboard_next_queued()
    assert (row['peer_id'], row['access_hash']) == (123, 456)
    asyncio.run(process_one(ctx, client, row, join, None))
    assert client.resolves == 1
    ctx.db.close()


def test_requested_approval_waits_then_activates(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboarding_io
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('pending', 'push', 1)])
    async def join(name, **kwargs):
        return JoinResult(JoinOutcome.JOIN_FAILED, error='InviteRequestSentError')
    asyncio.run(process_one(ctx, None, ctx.db.onboard_next_queued(), join, None))
    row = ctx.db.onboard_list(status='requested')[0]
    assert row['requested_at'] is not None
    assert ctx.db.onboard_requested_due((datetime.now(UTC) - timedelta(hours=6)).isoformat()) is None
    assert 'ждут одобрения заявки 1' in progress_text(ctx.db.onboard_counts(), 1)
    ctx.db.onboard_mark('pending', last_attempt_at='2000-01-01T00:00:00+00:00')
    monkeypatch.setattr(onboarding_io, 'append_extra_channel', lambda name: None)
    listened = []
    ctx.tg_onboard_listen = lambda name, entity: listened.append(name)
    class Client:
        async def get_dialogs(self):
            return [SimpleNamespace(entity=SimpleNamespace(username='pending'))]
        async def get_input_entity(self, entity):
            return InputPeerChannel(1, 2)
        async def __call__(self, request):
            pass
    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        await check_requested(ctx, Client(), _index_dialogs_by_username, row)
    asyncio.run(run())
    assert listened == ['pending']
    assert ctx.db.onboard_list()[0]['status'] == 'active'
    assert ctx.db.onboard_list()[0]['was_member'] == 0
    ctx.db.close()


def test_pull_processing_does_not_hold_onboard_lock(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('pull', 'pull', 1)])
    ctx.db.onboard_mark('pull', status='active', peer_id=1, access_hash=2)
    class Client:
        async def iter_messages(self, peer, **kwargs):
            yield SimpleNamespace(id=1, date=datetime.now(UTC), message='text')
    async def process(*args, **kwargs):
        assert not ctx.tg_onboard_lock.locked()
        async with ctx.tg_onboard_lock:
            ctx.db.onboard_mark('pull', status='left')
    async def run():
        ctx.tg_onboard_lock = asyncio.Lock()
        await pull_pass(ctx, Client(), None, set(), process)
    asyncio.run(run())
    assert ctx.db.onboard_list()[0]['last_msg_id'] is None
    ctx.db.close()


def test_expired_request_rules():
    from part_tg_monitor.channel_onboard import expired_request_fields

    assert expired_request_fields({'peer_id': 1, 'access_hash': 2}) == {
        'status': 'active', 'mode': 'pull', 'join_state': None,
        'last_error': 'request_expired'}
    assert expired_request_fields({'peer_id': 1, 'access_hash': None}) == {
        'status': 'queued', 'mode': 'pull', 'join_state': None, 'last_error': 'request_expired'}


def test_requested_expiry_after_dialogs_check(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboarding_io

    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([(name, 'push', 1) for name in
                            ('cached', 'starter', 'uncached', 'new', 'approved', 'error', 'null')])
    for name in ('cached', 'starter', 'uncached', 'approved', 'error'):
        ctx.db.onboard_mark(name, status='requested', requested_at='2000-01-01T00:00:00+00:00')
    ctx.db.onboard_mark('cached', peer_id=1, access_hash=2)
    ctx.db.onboard_mark('starter', mode='pull', peer_id=3, access_hash=4, join_state='request_only')
    ctx.db.onboard_mark('new', status='requested', requested_at=datetime.now(UTC).isoformat())
    ctx.db.onboard_mark('null', status='requested', requested_at=None)
    entity = SimpleNamespace(id=5, access_hash=6)

    async def dialogs(ctx, client, index):
        if client == 'error':
            raise RuntimeError('dialogs unavailable')
        return {'approved': entity} if client == 'approved' else {'other': object()}

    async def settings(*args):
        return True

    monkeypatch.setattr(onboarding_io, 'dialogs_index', dialogs)
    monkeypatch.setattr(onboarding_io, 'apply_settings', settings)
    monkeypatch.setattr(onboarding_io, 'append_extra_channel', lambda name: None)
    listened = []
    ctx.tg_onboard_listen = lambda name, entity: listened.append(name)

    async def run():
        for row in ctx.db.onboard_list(status='requested'):
            await check_requested(ctx, row['username'], None, row)

    asyncio.run(run())
    rows = {row['username']: row for row in ctx.db.onboard_list()}
    assert (rows['cached']['status'], rows['cached']['mode']) == ('active', 'pull')
    assert rows['cached']['done_at'] is None  # Р1: не «новый» канал
    assert rows['starter']['join_state'] is None and rows['starter']['status'] == 'active'
    assert rows['uncached']['status'] == 'queued' and rows['uncached']['mode'] == 'pull'
    assert rows['new']['status'] == 'requested'
    assert rows['null']['status'] == 'requested'
    assert rows['error']['status'] == 'requested'
    assert (rows['approved']['status'], rows['approved']['mode']) == ('active', 'push')
    assert rows['approved']['bot_joined'] == 1  # Ц1: одобрение заявки бота
    assert listened == ['approved']
    actions = ctx.db.conn.execute("SELECT target, detail FROM action_log WHERE action='request_expired'").fetchall()
    assert {(r['target'], r['detail']) for r in actions} == {
        ('cached', 'pull'), ('starter', 'pull'), ('uncached', 'queued')}
    ctx.db.close()


def test_requested_empty_dialogs_does_not_expire_or_reset(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboarding_io

    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([(name, 'push', 1) for name in ('expired', 'new')])
    ctx.db.onboard_mark('expired', status='requested', requested_at='2000-01-01T00:00:00+00:00',
                        join_state='request_only')
    ctx.db.onboard_mark('new', status='requested', requested_at=datetime.now(UTC).isoformat(),
                        join_state='request_only')

    async def dialogs(ctx, client, index):
        return {}

    monkeypatch.setattr(onboarding_io, 'dialogs_index', dialogs)

    async def run():
        for row in ctx.db.onboard_list(status='requested'):
            await check_requested(ctx, None, None, row)

    asyncio.run(run())
    rows = {row['username']: row for row in ctx.db.onboard_list()}
    assert all(row['status'] == 'requested' and row['join_state'] == 'request_only'
               for row in rows.values())
    ctx.db.close()


def test_request_timestamp_migration_preserves_full_wait(tmp_path):
    import sqlite3

    path = tmp_path / 'legacy.sqlite'
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE channel_onboard (username TEXT PRIMARY KEY, mode TEXT, status TEXT,"
                 " was_member INTEGER DEFAULT 0)")
    conn.execute("INSERT INTO channel_onboard VALUES ('old', 'push', 'requested', 0)")
    conn.execute("INSERT INTO channel_onboard VALUES ('joined', 'push', 'active', 0)")
    conn.execute("INSERT INTO channel_onboard VALUES ('mine', 'push', 'active', 1)")
    conn.execute("INSERT INTO channel_onboard VALUES ('reader', 'pull', 'active', 0)")
    conn.commit()
    conn.close()
    before = datetime.now(UTC)
    db = DB(path)
    stamp = db.conn.execute("SELECT requested_at FROM channel_onboard WHERE username='old'").fetchone()[0]
    assert before <= datetime.fromisoformat(stamp) <= datetime.now(UTC)
    flags = {r[0]: r[1] for r in db.conn.execute('SELECT username, bot_joined FROM channel_onboard')}
    assert flags == {'old': 1, 'joined': 1, 'mine': 0, 'reader': 0}  # Ц1: консервативный бэкфилл
    db.close()


def test_private_pull_after_approval_uses_current_state(tmp_path):
    from telethon.errors import ChannelPrivateError

    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('pending', 'pull', 1)])
    ctx.db.onboard_mark('pending', status='requested', join_state='wanted', peer_id=1, access_hash=2)

    class Client:
        async def iter_messages(self, peer, **kwargs):
            yield SimpleNamespace(id=1, date=datetime.now(UTC), message='text')

    async def process(*args, **kwargs):
        async with ctx.tg_onboard_lock:
            ctx.db.onboard_mark('pending', status='active', mode='push', join_state='final_read')
        raise ChannelPrivateError(request=None)

    asyncio.run(pull_pass(ctx, Client(), None, set(), process))
    row = ctx.db.onboard_list()[0]
    assert (row['status'], row['mode'], row['join_state'], row['last_error']) == (
        'active', 'push', None, 'private')
    ctx.db.close()


def test_preview_storage_is_bounded():
    previews = {}
    for i in range(21):
        _remember_preview(previews, i, i)
    assert len(previews) == 20 and 0 not in previews and previews[20] == 20


def test_dialog_cache_flood_sets_backoff(tmp_path):
    ctx = _runtime_context(tmp_path)
    class FloodWaitError(Exception):
        seconds = 10
    class Client:
        async def get_dialogs(self):
            raise FloodWaitError()
    try:
        asyncio.run(dialogs_index(ctx, Client(), _index_dialogs_by_username))
    except FloodWaitError:
        pass
    else:
        raise AssertionError('FloodWait must propagate')
    assert ctx.tg_flood_until > 0
    ctx.db.close()


def test_prune_paces_and_stops_on_flood(tmp_path, monkeypatch):
    import part_tg_monitor.discovery as discovery
    ctx = _runtime_context(tmp_path)
    ctx.app.profile = Profile(filter_keywords=['recruiter'])
    ctx.app.cfg.tg_monitor.channels = ['one', 'two', 'three']
    ctx.app.cfg.discovery.auto_add_delay_seconds = [1, 1]
    ctx.db.tg_channel_activity = lambda source: ('2000', None)
    removed, sleeps = [], []
    async def remove(name):
        removed.append(name)
        if name == 'two':
            ctx.tg_flood_until = float('inf')
    async def sleep(seconds):
        sleeps.append(seconds)
    ctx.tg_remove_channel = remove
    monkeypatch.setattr(discovery.asyncio, 'sleep', sleep)
    result = asyncio.run(discovery.prune_stale_channels(ctx))
    assert removed == ['one', 'two']
    assert sleeps == [1]
    assert result['pruned'] == 2
    ctx.db.close()


def test_generic_liveness_and_both_pruners(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as io
    import part_tg_monitor.discovery as discovery
    from part_tg_monitor.channel_onboard import has_recent_generic_vacancy

    ctx = _runtime_context(tmp_path)
    filt = ctx.app.cfg.tg_monitor.filter
    filt.stop_words = []
    profiles = {'default': Profile(filter_keywords=['recruiter'], role_exclude=['mass hiring'])}
    ctx.app.profile = profiles['default']
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=14)
    vacancy = 'Vacancy: recruiter, mass hiring, onsite office'
    assert has_recent_generic_vacancy([(now.isoformat(), vacancy)], cutoff, filt, profiles)
    assert not has_recent_generic_vacancy([(now.isoformat(), 'recruiter says hello')], cutoff, filt, profiles)
    assert not has_recent_generic_vacancy([((cutoff - timedelta(days=1)).isoformat(), vacancy)], cutoff, filt,
                                          profiles)
    assert has_recent_generic_vacancy([(now.replace(tzinfo=None).isoformat(), vacancy)], cutoff, filt, profiles)
    assert has_recent_generic_vacancy([(now.isoformat(), vacancy)], cutoff.replace(tzinfo=None), filt, profiles)
    assert not has_recent_generic_vacancy([('invalid', vacancy), (None, vacancy)], cutoff, filt, profiles)
    assert not has_recent_generic_vacancy([(now.isoformat(), vacancy)], cutoff, filt, {'x': Profile()})

    ctx.app.cfg.tg_monitor.channels = ['alive', 'silent']
    ctx.db.tg_channel_activity = lambda _: ('2000', None)
    ctx.db.tg_recent_texts_by_source = lambda _: {'@Alive': [(now.isoformat(), vacancy)]}
    removed = []
    ctx.tg_remove_channel = AsyncMock(side_effect=lambda name: removed.append(name))
    asyncio.run(discovery.prune_stale_channels(ctx))
    assert removed == ['silent']

    rows = [dict(username=name, mode='pull', status='active', done_at='2000-01-01T00:00:00+00:00')
            for name in ('alive', 'silent')]
    ctx.db.get_meta = lambda _: None
    ctx.db.set_meta = lambda *_: None
    ctx.db.last_relevant_vacancies = lambda: {}
    ctx.db.onboard_list = lambda **_: rows
    marks = []
    ctx.db.onboard_mark = lambda name, **_: marks.append(name)
    monkeypatch.setattr(io, 'add_removed_channel', lambda _: None)
    ctx.notifier.send = AsyncMock()
    asyncio.run(io.prune_silent_pull(ctx, {'alive', 'silent'}))
    assert marks == ['silent']
    ctx.db.close()


def test_cleanup_confirmation_is_single_use(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    import core.diagnostics as diagnostics
    ctx = _runtime_context(tmp_path)
    monkeypatch.setattr(config, 'EXTRA_CHANNELS_PATH', tmp_path / 'extra.txt')
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    config.EXTRA_CHANNELS_PATH.write_text('legacy\n', encoding='utf-8')
    dp = MagicMock()
    ctx.notifier.dp = dp
    ctx.notifier.owner_id = 1
    ctx.tg_cleanup_task = None
    async def cleanup(*args):
        pass
    monkeypatch.setattr(diagnostics, '_run_onboard_cleanup', cleanup)
    asyncio.run(setup(ctx))
    handlers = {call.args[0].__name__: call.args[0] for call in dp.message.register.call_args_list}
    callback = next(call.args[0] for call in dp.callback_query.register.call_args_list
                    if call.args[0].__name__ == 'on_onboard_cb')
    message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(message_id=7)))
    cb = SimpleNamespace(data='onb:clean:legacy', message=SimpleNamespace(message_id=7),
                         answer=AsyncMock())
    async def run():
        await handlers['on_cleanup'](message)
        await callback(cb)
        await ctx.tg_cleanup_task
        await callback(cb)
    asyncio.run(run())
    assert cb.answer.await_args_list[-1].kwargs['show_alert'] is True
    ctx.db.close()


def test_channels_status_shows_push_pause(tmp_path):
    from unittest.mock import AsyncMock
    ctx = _runtime_context(tmp_path)
    ctx.db.set_meta('onboard_push_paused', 'ChannelsTooMuchError')
    ctx.notifier.dp = MagicMock()
    ctx.notifier.owner_id = 1
    asyncio.run(setup(ctx))
    handler = next(call.args[0] for call in ctx.notifier.dp.message.register.call_args_list
                   if call.args[0].__name__ == 'on_onboard_status')
    msg = SimpleNamespace(answer=AsyncMock())
    asyncio.run(handler(msg))
    assert 'Push-онбординг на паузе' in msg.answer.await_args.args[0]
    ctx.db.close()


def test_network_join_failure_keeps_joining_and_recovers_as_bot_owned(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboarding_io
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('test', 'push', 1)])
    monkeypatch.setattr(onboarding_io, 'append_extra_channel', lambda name: None)
    class Client:
        joined = False
        async def get_dialogs(self):
            return [SimpleNamespace(entity=SimpleNamespace(username='test', id=123, access_hash=456))] if self.joined else []
        async def get_entity(self, name):
            return SimpleNamespace(username=name, id=123, access_hash=456)
        async def get_input_entity(self, entity):
            return InputPeerChannel(123, 456)
        async def __call__(self, request):
            if type(request).__name__ == 'JoinChannelRequest':
                self.joined = True
                raise ConnectionError('response lost')
    client = Client()
    async def join(name, **kwargs):
        return await join_channel(ctx, client, name, _index_dialogs_by_username, set(),
                                  recovering=kwargs['recovering'],
                                  peer_id=kwargs['peer_id'], access_hash=kwargs['access_hash'],
                                  before_join=lambda: ctx.db.onboard_mark(name, status='joining'))
    async def run():
        await process_one(ctx, client, ctx.db.onboard_next_queued(), join, None)
        assert ctx.db.onboard_next_queued()['status'] == 'joining'
        invalidate_dialogs(ctx)
        await process_one(ctx, client, ctx.db.onboard_next_queued(), join, None)
    asyncio.run(run())
    row = ctx.db.onboard_list()[0]
    assert (row['status'], row['was_member']) == ('active', 0)
    ctx.db.close()


def test_join_row_update_holds_lock_until_committed(tmp_path, monkeypatch):
    import part_tg_monitor.channel_onboard_io as onboarding_io
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('test', 'push', 1)])
    monkeypatch.setattr(onboarding_io, 'append_extra_channel', lambda name: None)
    observed = []
    async def competitor():
        async with ctx.tg_onboard_lock:
            observed.append(ctx.db.onboard_list()[0]['status'])
    async def join(name, **kwargs):
        assert kwargs['locked'] and ctx.tg_onboard_lock.locked()
        task = asyncio.create_task(competitor())
        await asyncio.sleep(0)
        assert not task.done()
        return JoinResult(JoinOutcome.JOINED, SimpleNamespace(id=12, access_hash=34))
    async def run():
        await process_one(ctx, None, ctx.db.onboard_next_queued(), join, None)
        await asyncio.sleep(0)
    asyncio.run(run())
    assert observed == ['active']
    ctx.db.close()


def test_listener_matches_peer_id_without_username():
    entity = InputPeerChannel(123, 456)
    assert _entity_matches_channel(entity, 'channel', 123)
    assert not _entity_matches_channel(entity, 'channel', 124)
    assert not _entity_matches_channel(entity, 'channel', None)


def test_prune_leave_failure_retains_row_and_pull_never_leaves(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('push', 'push', 2), ('pull', 'pull', 1)])
    ctx.db.onboard_mark('push', status='active')
    ctx.db.onboard_mark('pull', status='active', was_member=0)
    calls = []
    class Client:
        async def get_dialogs(self):
            return [SimpleNamespace(entity=SimpleNamespace(username='push'))]
        async def __call__(self, request):
            calls.append(type(request).__name__)
            raise FloodWaitError(request=None, capture=30)
    async def run():
        await _prune_membership(ctx, Client(), 'pull')
        await _prune_membership(ctx, Client(), 'push')
    asyncio.run(run())
    rows = {row['username']: row for row in ctx.db.onboard_list()}
    assert rows['pull']['status'] == 'left'
    assert rows['push']['status'] == 'active'
    assert calls == ['LeaveChannelRequest'] and ctx.tg_flood_until > 0
    ctx.db.close()


def test_round_robin_covers_all_available_actions():
    available = {'activation', 'settings', 'requested'}
    index = 0
    actions = []
    for _ in range(6):
        action, index = next_onboard_action(index, available)
        actions.append(action)
    assert actions == ['activation', 'settings', 'requested'] * 2
    assert next_onboard_action(0, {'requested'}) == ('requested', 3)
    assert next_onboard_action(3, {'activation', 'join'}) == ('join', 0)
    assert next_onboard_action(0, {'join'}) == ('join', 0)


def test_settings_missing_dialog_stops_retries(tmp_path):
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('missing', 'push', 1)])
    ctx.db.onboard_mark('missing', status='active')
    class Client:
        calls = 0
        async def get_dialogs(self):
            self.calls += 1
            return []
    client = Client()
    async def run():
        row = ctx.db.onboard_list()[0]
        await retry_one_settings(ctx, client, _index_dialogs_by_username, row)
        await retry_one_settings(ctx, client, _index_dialogs_by_username, row)
    asyncio.run(run())
    assert ctx.db.onboard_list()[0]['settings_ok'] == 2
    assert client.calls == 1
    ctx.db.close()


def test_pruners_skip_without_profile_keywords(tmp_path, monkeypatch, caplog):
    """Без filter_keywords ни у одного профиля «нет вакансий» не вердикт: ничего не снимаем (класс B)."""
    import part_tg_monitor.discovery as discovery
    from part_tg_monitor.channel_onboard import silent_pull_rows

    ctx = _runtime_context(tmp_path)
    ctx.app.profile = Profile()
    ctx.app.cfg.tg_monitor.channels = ['silent']
    ctx.db.tg_channel_activity = lambda _: ('2000', None)
    ctx.db.tg_recent_texts_by_source = lambda _: {}
    ctx.tg_remove_channel = AsyncMock()
    assert asyncio.run(discovery.prune_stale_channels(ctx)) == {'pruned': 0}
    ctx.tg_remove_channel.assert_not_awaited()
    assert 'no profile filter_keywords' in caplog.text

    rows = [dict(username='silent', mode='pull', status='active', done_at='2000-01-01T00:00:00+00:00')]
    assert silent_pull_rows(rows, {}, datetime.now(UTC), recent_posts={}, profiles={'a': Profile()}) == []
    ctx.db.close()


# --- #153 второй заход: общие (mixed) каналы — только релевантные словам профиля ---

def test_general_with_samples_and_post_hit_taken():
    rows = [_crow('mix_hit', score=1, sample_posts=json.dumps(['Ищем QA', 'Designer']))]
    assert _pick3(rows, words={'mixed': ['qa']}) == ([('mix_hit', 'push', 1)],
                                                    {'hr': 0, 'mixed': 1}, 0)


def test_general_with_samples_no_hit_excluded():
    rows = [_crow('mix_miss', score=99, sample_posts=json.dumps(['Designer', 'Barista'])),
            _crow('mix_hit', score=1, sample_posts=json.dumps(['QA lead']))]
    assigned, breakdown, dropped = _pick3(rows, words={'mixed': ['qa']})
    assert [name for name, _, _ in assigned] == ['mix_hit']
    assert breakdown == {'hr': 0, 'mixed': 1} and dropped == 1


def test_general_without_samples_taken_by_quality():
    rows = [_crow('null_low', score=1), _crow('empty_hi', score=9, sample_posts='[]'),
            _crow('broken_mid', score=5, sample_posts='not json')]
    assigned, _, dropped = _pick3(rows, words={'mixed': ['qa']})
    assert [name for name, _, _ in assigned] == ['empty_hi', 'broken_mid', 'null_low']
    assert dropped == 0


def test_general_title_hit_without_post_hit_taken():
    rows = [_crow('mix_t', title='QA вакансии', sample_posts=json.dumps(['Designer'])),
            _crow('qa_jobs', sample_posts=json.dumps(['Barista']))]
    assigned, _, dropped = _pick3(rows, words={'mixed': ['qa']})
    assert {name for name, _, _ in assigned} == {'mix_t', 'qa_jobs'} and dropped == 0


def test_general_shortfall_allowed_no_fallback():
    rows = [_crow('hr_a', 'hr', 1)] + [
        _crow(f'mix_{i}', score=i, sample_posts=json.dumps(['Barista'])) for i in range(5)]
    assigned, breakdown, dropped = _pick3(rows, words={'mixed': ['qa']}, targeted=3, general=2)
    assert [name for name, _, _ in assigned] == ['hr_a']
    assert breakdown == {'hr': 1, 'mixed': 0} and dropped == 5


def test_general_empty_word_set_no_filtering():
    rows = [_crow('mix_a', score=2, sample_posts=json.dumps(['Barista'])),
            _crow('mix_b', score=1, sample_posts=json.dumps(['Designer']))]
    for words in (None, {'mixed': []}, {'mixed': ['  ']}, {'hr': ['qa']}):
        assigned, _, dropped = _pick3(rows, words=words)
        assert [name for name, _, _ in assigned] == ['mix_a', 'mix_b'] and dropped == 0


def test_targeted_bucket_not_filtered_by_words():
    rows = [_crow('hr_miss', 'hr', 1, sample_posts=json.dumps(['Barista']))]
    assigned, _, dropped = _pick3(rows, words={'hr': ['qa'], 'mixed': ['qa']})
    assert [name for name, _, _ in assigned] == ['hr_miss'] and dropped == 0


def test_onb_go_enqueues_previewed_rows_still_eligible(tmp_path, monkeypatch):
    import core.diagnostics as diagnostics

    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    db = DB(tmp_path / 'catalog.sqlite')
    cfg = Config()
    cfg.tg_monitor.channels = []
    dp = MagicMock()
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg),
                          notifier=SimpleNamespace(dp=dp, owner_id=1),
                          log=logging.getLogger('test-onboard'))
    try:
        for name in ('keep_a', 'queued_b', 'removed_c', 'rejected_d', 'new_e'):
            db.upsert_catalog_channel(name, quality_score=1, posts_seen=30)
            db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies', "
                            "purpose_direction='mixed', liveness='active_30d' WHERE username=?",
                            (name,))
        db.conn.commit()
        db.set_catalog_samples({'keep_a': ['Ищем QA']})
        preview = [(name, 'push', 1) for name in ('keep_a', 'queued_b', 'removed_c', 'rejected_d')]
        _remember_preview(diagnostics._previews, 4242, preview)
        # Meanwhile: queued elsewhere, removed by the owner, rejected by cleanup.
        db.onboard_enqueue([('queued_b', 'pull', 7)])
        config.REMOVED_CHANNELS_PATH.write_text('@removed_c\n', encoding='utf-8')
        db.upsert_catalog_channel('rejected_d', status='rejected')
        asyncio.run(setup(ctx))
        callback = next(call.args[0] for call in dp.callback_query.register.call_args_list
                        if call.args[0].__name__ == 'on_onboard_cb')
        cb = SimpleNamespace(data='onb:go', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=4242, edit_reply_markup=AsyncMock()))
        asyncio.run(callback(cb))
        rows = {row['username']: row['mode'] for row in db.onboard_list()}
        # keep_a enqueued from the preview; queued_b keeps its own earlier entry;
        # removed/rejected dropped; new_e was never shown, so it is not enqueued.
        assert rows == {'keep_a': 'push', 'queued_b': 'pull'}
    finally:
        db.close()


def test_expired_request_not_counted_and_not_batch_work(tmp_path):
    """#164 Р1: истёкшая заявка не в «+N новых» и не держит/не открывает пакет онбординга."""
    from part_tg_monitor.channel_onboard_io import onboard_has_work

    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('expired', 'pull', 1), ('fresh', 'pull', 1), ('approved', 'push', 1)])
    ctx.db.onboard_mark('expired', requested_at='2000-01-01T00:00:00+00:00', done_at='2030-01-01T00:00:00+00:00')
    ctx.db.onboard_mark('approved', requested_at='2000-01-01T00:00:00+00:00', status='active', mode='push',
                        done_at='2030-01-01T00:00:00+00:00')
    ctx.db.onboard_mark('fresh', done_at='2030-01-01T00:00:00+00:00')
    assert ctx.db.onboard_done_since('2029-01-01T00:00:00+00:00') == 2  # fresh + approved push
    ctx.db.onboard_mark('fresh', status='active')
    # в очереди осталась только истёкшая (pull, без peer): работа есть, но не для пакета
    assert ctx.db.onboard_next_queued()['username'] == 'expired'
    assert ctx.db.onboard_next_queued(batch_only=True) is None
    assert not onboard_has_work(ctx.db, 3)
    ctx.db.close()


def test_expired_request_approved_before_activation_is_bot_joined(tmp_path, monkeypatch):
    """#164 Ц1 (находка 1): одобрено до активации без peer — was_member остаётся 0, бот отпишется."""
    import part_tg_monitor.channel_onboard_io as io
    from part_tg_monitor.channel_onboard import row_may_leave

    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('late', 'pull', 1), ('own', 'pull', 1)])
    ctx.db.onboard_mark('late', requested_at='2000-01-01T00:00:00+00:00', bot_joined=1)
    entity = SimpleNamespace(id=5, access_hash=6)

    class Client:
        async def get_input_entity(self, entity):
            from telethon.tl.types import InputPeerChannel
            return InputPeerChannel(5, 6)

    async def dialogs(ctx, client, index):
        return {'late': entity, 'own': entity}

    monkeypatch.setattr(io, 'dialogs_index', dialogs)
    for name in ('late', 'own'):
        row = next(r for r in ctx.db.onboard_list() if r['username'] == name)
        asyncio.run(process_one(ctx, Client(), row, None, None))
    rows = {r['username']: r for r in ctx.db.onboard_list()}
    assert rows['late']['was_member'] == 0 and row_may_leave(rows['late'])
    assert rows['own']['was_member'] == 1 and not row_may_leave(rows['own'])
    ctx.db.close()


def test_onboard_loop_expired_request_alone_gives_no_completion(tmp_path, monkeypatch):
    """#164 №6/Р1: одна истёкшая заявка в очереди обрабатывается, но «завершён» не шлётся."""
    import part_tg_monitor.channel_onboard_io as io

    ctx = _runtime_context(tmp_path)
    ctx.notifier.send = AsyncMock()
    ctx.db.onboard_enqueue([('expired', 'pull', 1)])
    ctx.db.onboard_mark('expired', requested_at='2000-01-01T00:00:00+00:00', bot_joined=1)
    ticks = []

    async def activate(ctx, client, row, join, index_dialogs):
        ticks.append(row['username'])
        ctx.db.onboard_mark(row['username'], status='active', done_at=io.utcnow_iso())

    async def sleep(ctx, name, delay):
        if ticks:
            raise asyncio.CancelledError

    monkeypatch.setattr(io, 'process_one', activate)
    monkeypatch.setattr(io, 'background_sleep', sleep)
    monkeypatch.setattr(io, 'maybe_check_manual_unsubscribes', AsyncMock())
    try:
        asyncio.run(io.onboard_loop(ctx, None, None, None))
    except asyncio.CancelledError:
        pass
    assert ticks == ['expired']
    ctx.notifier.send.assert_not_called()
    assert ctx.db.get_meta('onboard_batch_started') is None
    ctx.db.close()


def test_bot_joined_set_by_process_one(tmp_path):
    """#164 Ц1: JOINED и отправленная заявка — подписка бота; ALREADY_MEMBER — владельца."""
    ctx = _runtime_context(tmp_path)
    ctx.db.onboard_enqueue([('joined', 'push', 3), ('asked', 'push', 2), ('own', 'push', 1)])
    results = {'joined': JoinResult(JoinOutcome.JOINED, object(), settings_ok=True),
               'asked': JoinResult(JoinOutcome.JOIN_FAILED, error='InviteRequestSentError'),
               'own': JoinResult(JoinOutcome.ALREADY_MEMBER, object())}

    async def join(name, **kwargs):
        return results[name]

    import part_tg_monitor.channel_onboard_io as io
    orig = io._persist_extra
    io._persist_extra = lambda ctx, name: None
    try:
        for _ in range(3):
            asyncio.run(process_one(ctx, None, ctx.db.onboard_next_queued(), join, None))
    finally:
        io._persist_extra = orig
    rows = {r['username']: r for r in ctx.db.onboard_list()}
    assert [rows[n]['bot_joined'] for n in ('joined', 'asked', 'own')] == [1, 1, 0]
    ctx.db.close()


def test_gate_denial_is_deferred_not_flood_and_leaves_queue_row_untouched(tmp_path):
    """Находка 7: отказ гейта по бюджету ≠ FLOOD: попытка не считается, строка очереди не меняется."""
    from core.resolve_gate import _day_key
    from part_tg_monitor.channel_onboard import counts_as_join_attempt

    class Client:
        async def get_dialogs(self):
            return []

        async def get_entity(self, name):
            raise AssertionError('сеть при исчерпанном бюджете запрещена')

    ctx = _runtime_context(tmp_path)
    ctx.db.set_meta(_day_key(ctx), str(ctx.app.cfg.tg_resolve.daily_cap))
    ctx.db.onboard_enqueue([('a', 'push', 2)])
    client = Client()

    async def join(name, **kwargs):
        return await join_channel(ctx, client, name, _index_dialogs_by_username, set())

    result = asyncio.run(join('a'))
    assert result.outcome == JoinOutcome.DEFERRED and not counts_as_join_attempt(result.outcome)
    asyncio.run(process_one(ctx, client, ctx.db.onboard_next_queued(), join, _index_dialogs_by_username))
    row = next(r for r in ctx.db.onboard_list() if r['username'] == 'a')
    assert row['attempts'] == 0 and row['status'] == 'queued' and row['last_error'] is None
    ctx.db.close()
