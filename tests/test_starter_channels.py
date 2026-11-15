"""#150 К6 — стартовые каналы после анкеты: подбор 10+20, добор, второй профиль без
дублей, вступление фоном и «читается один раз»."""
import asyncio
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError

import core.config as config
import part_tg_monitor.channel_onboard_io as io
from core.config import Config, Profile
from core.db import DB
from core.diagnostics import start_starter_channels
from part_tg_monitor.channel_onboard import (
    STARTER_META_KEY,
    JoinOutcome,
    JoinResult,
    join_step,
    parse_starter_state,
    split_starter,
    starter_quota,
    starter_report_text,
    starter_state_after,
)
from part_tg_monitor.channel_onboard_io import join_one, onboard_has_work, pull_pass


async def _noop(*args, **kwargs):
    return None


def _ctx(tmp_path, monkeypatch, profiles, *, targeted=10, general=20):
    monkeypatch.setattr(config, 'REMOVED_CHANNELS_PATH', tmp_path / 'removed.txt')
    db = DB(tmp_path / 'starter.sqlite')
    cfg = Config()
    cfg.tg_monitor.channels = []
    cfg.onboard.starter_targeted = targeted
    cfg.onboard.starter_general = general
    cfg.onboard.pull_delay_seconds = [0, 0]
    first = next(iter(profiles.values()))
    return SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg, profiles=profiles, profile=first),
                           log=logging.getLogger('test-starter'), tg_flood_until=0,
                           monitoring_active=True, background_status={},
                           tg_onboard_lock=asyncio.Lock(), notifier=SimpleNamespace(send=_noop))


def _catalog(db, rows):
    for name, direction, score in rows:
        db.upsert_catalog_channel(name, tier='keep', quality_score=score, posts_seen=30)
        db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies', "
                        "purpose_direction=?, liveness='active_30d' WHERE username=?",
                        (direction, name))
    db.conn.commit()


def _hr():
    return Profile(direction='hr', target_roles=['Recruiter'], filter_keywords=['рекрутер'])


def _eng():
    return Profile(direction='engineering', target_roles=['QA Engineer'], filter_keywords=['qa'])


def _queued(db):
    return {row['username']: row for row in db.onboard_list()}


# ---------------- чистые правила ----------------

def test_starter_quota_general_once_and_direction_once():
    empty = parse_starter_state(None)
    assert starter_quota(empty, 'hr', targeted=10, general=20) == (10, 20)
    after = starter_state_after(empty, 'hr', 'p1', targeted_given=True, general_given=True)
    assert after == {'directions': ['hr'], 'general': True, 'profiles': {'p1': 'hr'}}
    assert starter_quota(after, 'engineering', targeted=10, general=20) == (10, 0)
    assert starter_quota(after, 'hr', targeted=10, general=20) is None


def test_starter_state_after_marks_only_what_was_queued():
    empty = parse_starter_state(None)
    assert starter_state_after(empty, 'hr', 'p', targeted_given=False,
                               general_given=False) == empty
    assert starter_state_after(empty, 'hr', 'p', targeted_given=False, general_given=True) == {
        'directions': [], 'general': True, 'profiles': {}}


def test_parse_starter_state_broken_is_not_nothing_given():
    # Класс B: битое состояние ≠ «ничего не выдано» — общие повторно не даём.
    assert parse_starter_state('{oops') == {'directions': [], 'general': True, 'profiles': {}}
    assert parse_starter_state('[1]') == {'directions': [], 'general': True, 'profiles': {}}
    assert parse_starter_state(json.dumps({'directions': ['hr', 3], 'general': False})) == {
        'directions': ['hr'], 'general': False, 'profiles': {}}


def test_split_starter_and_report_lists():
    assigned = [('t1', 'push', 1), ('t2', 'push', 1), ('g1', 'push', 1)]
    targeted, general = split_starter(assigned, {'hr': 2, 'mixed': 1}, 'hr')
    assert (targeted, general) == (['t1', 't2'], ['g1'])
    text = starter_report_text(targeted, general, 'HR / рекрутинг', tick_minutes=40, daily_cap=30)
    assert '• @t1\n• @t2' in text and '• @g1' in text
    assert 'Подключаю стартовые каналы: 3' in text and '/channels' in text
    assert 'не больше 30 в день' in text and 'не чаще раза в 40 мин' in text
    assert 'Сначала все поставлю на чтение' in text
    assert '/channels' in starter_report_text([], [], 'HR', tick_minutes=40, daily_cap=30)


def test_join_step_mapping():
    permanent = {'ChannelPrivateError'}
    assert join_step(JoinOutcome.JOINED, None, permanent) == 'push'
    assert join_step(JoinOutcome.ALREADY_MEMBER, None, permanent) == 'push'
    assert join_step(JoinOutcome.JOIN_FAILED, 'ChannelsTooMuchError', permanent) == 'paused'
    assert join_step(JoinOutcome.REMOVED, None, permanent) == 'stop'
    assert join_step(JoinOutcome.JOIN_FAILED, 'InviteRequestSentError', permanent) == 'requested'
    assert join_step(JoinOutcome.JOIN_FAILED, 'ChannelPrivateError', permanent) == 'stop'
    assert join_step(JoinOutcome.FLOOD, 'FloodWaitError', permanent) == 'retry'
    assert join_step(JoinOutcome.JOIN_FAILED, 'TimeoutError', permanent) == 'retry'


# ---------------- подбор и очередь ----------------

def test_first_profile_gets_targeted_plus_general_as_pull(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()}, targeted=2, general=3)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('hr_b', 'hr', 8), ('hr_c', 'hr', 7),
                          ('all_a', 'mixed', 9), ('all_b', 'mixed', 8), ('all_c', 'mixed', 7),
                          ('all_d', 'mixed', 6), ('dev_a', 'engineering', 99)])
        text = start_starter_channels(ctx, 'hr')
        rows = _queued(ctx.db)
        assert set(rows) == {'hr_a', 'hr_b', 'all_a', 'all_b', 'all_c'}
        assert all(row['mode'] == 'pull' and row['status'] == 'queued'
                   and row['join_state'] == 'wanted' for row in rows.values())
        assert '• @hr_a\n• @hr_b' in text and '• @all_c' in text and 'dev_a' not in text
        assert json.loads(ctx.db.get_meta(STARTER_META_KEY)) == {'directions': ['hr'],
                                                                 'general': True,
                                                                 'profiles': {'hr': 'hr'}}
    finally:
        ctx.db.close()


def test_targeted_shortage_filled_from_general(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()}, targeted=3, general=1)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('all_a', 'mixed', 9), ('all_b', 'mixed', 8),
                          ('all_c', 'mixed', 7), ('all_d', 'mixed', 6)])
        start_starter_channels(ctx, 'hr')
        assert set(_queued(ctx.db)) == {'hr_a', 'all_a', 'all_b', 'all_c'}
    finally:
        ctx.db.close()


def test_second_profile_other_direction_targeted_only_no_duplicates(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr(), 'qa': _eng()}, targeted=2, general=2)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('hr_b', 'hr', 8),
                          ('dev_a', 'engineering', 9), ('dev_b', 'engineering', 8),
                          ('dev_c', 'engineering', 7),
                          ('all_a', 'mixed', 9), ('all_b', 'mixed', 8), ('all_c', 'mixed', 7)])
        start_starter_channels(ctx, 'hr')
        first = set(_queued(ctx.db))
        assert first == {'hr_a', 'hr_b', 'all_a', 'all_b'}
        text = start_starter_channels(ctx, 'qa')
        added = set(_queued(ctx.db)) - first
        assert added == {'dev_a', 'dev_b'}
        assert 'Общие' not in text and '• @dev_a' in text
        assert json.loads(ctx.db.get_meta(STARTER_META_KEY))['directions'] == ['hr', 'engineering']
    finally:
        ctx.db.close()


def test_same_direction_again_adds_nothing(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr(), 'hr2': _hr()}, targeted=1, general=1)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('hr_b', 'hr', 8), ('all_a', 'mixed', 9),
                          ('all_b', 'mixed', 8)])
        start_starter_channels(ctx, 'hr')
        before = set(_queued(ctx.db))
        text = start_starter_channels(ctx, 'hr2')
        assert set(_queued(ctx.db)) == before
        assert 'уже подключены для другого твоего профиля' in text and 'новых не добавляю' in text
        # 2б: повтор того же профиля (и теперь уже hr2) — «под этот профиль».
        assert 'под этот профиль уже подключены' in start_starter_channels(ctx, 'hr')
        assert 'под этот профиль уже подключены' in start_starter_channels(ctx, 'hr2')
        assert set(_queued(ctx.db)) == before
    finally:
        ctx.db.close()


def test_repeat_with_changed_direction_gets_new_targeted_only(tmp_path, monkeypatch):
    # Жа: повторная анкета с другим направлением — набор под новое, общие не дублируем.
    profiles = {'me': _hr()}
    ctx = _ctx(tmp_path, monkeypatch, profiles, targeted=1, general=1)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('dev_a', 'engineering', 9),
                          ('dev_b', 'engineering', 8), ('all_a', 'mixed', 9), ('all_b', 'mixed', 8)])
        start_starter_channels(ctx, 'me')
        assert set(_queued(ctx.db)) == {'hr_a', 'all_a'}
        profiles['me'] = _eng()
        text = start_starter_channels(ctx, 'me')
        assert set(_queued(ctx.db)) == {'hr_a', 'all_a', 'dev_a'} and '• @dev_a' in text
        assert json.loads(ctx.db.get_meta(STARTER_META_KEY))['profiles'] == {'me': 'engineering'}
        assert 'под этот профиль уже подключены' in start_starter_channels(ctx, 'me')
    finally:
        ctx.db.close()


def test_deleted_or_renamed_profiles_pruned_from_state(tmp_path, monkeypatch):
    # Находка 5: удалённый / переименованный профиль не числится в состоянии.
    from part_tg_monitor.channel_onboard import prune_starter_profiles
    state = {'directions': ['hr'], 'general': True, 'profiles': {'old': 'hr', 'me': 'hr'}}
    assert prune_starter_profiles(state, {'me'})['profiles'] == {'me': 'hr'}
    profiles = {'old': _hr()}
    ctx = _ctx(tmp_path, monkeypatch, profiles, targeted=1, general=1)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('all_a', 'mixed', 9)])
        start_starter_channels(ctx, 'old')
        profiles['new'] = profiles.pop('old')   # переименовали
        text = start_starter_channels(ctx, 'new')
        assert 'для другого твоего профиля' in text
        assert json.loads(ctx.db.get_meta(STARTER_META_KEY))['profiles'] == {'new': 'hr'}
    finally:
        ctx.db.close()


def test_already_listened_or_queued_channels_are_skipped(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()}, targeted=1, general=1)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('hr_b', 'hr', 8), ('all_a', 'mixed', 9)])
        ctx.app.cfg.tg_monitor.channels = ['@hr_a']
        ctx.db.onboard_enqueue([('all_a', 'push', 9)])
        start_starter_channels(ctx, 'hr')
        rows = _queued(ctx.db)
        assert rows['hr_b']['join_state'] == 'wanted'
        assert rows['all_a']['mode'] == 'push' and rows['all_a']['join_state'] is None
    finally:
        ctx.db.close()


def test_profile_without_direction_or_empty_catalog(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'x': Profile(direction='', target_roles=['Повар'])})
    try:
        assert 'не указано направление' in start_starter_channels(ctx, 'x')
        assert start_starter_channels(ctx, 'x').queued == 0
        assert 'не указано направление' in start_starter_channels(ctx, 'missing')
        ctx.app.profiles['hr'] = _hr()
        assert 'каталог каналов пуст' in start_starter_channels(ctx, 'hr')
        assert start_starter_channels(ctx, 'hr').queued == 0
        assert ctx.db.onboard_list() == []
    finally:
        ctx.db.close()


# ---------------- вступление фоном и «читается один раз» ----------------

def _starter_rows(db, rows):
    return db.onboard_enqueue_starter(rows, meta_key=STARTER_META_KEY,
                                      expected_meta=db.get_meta(STARTER_META_KEY),
                                      meta_value=lambda inserted: '{}')


def _active_pull(db, name, *, was_member=0):
    _starter_rows(db, [(name, 5)])
    db.onboard_mark(name, status='active', peer_id=11, access_hash=22, was_member=was_member,
                    last_msg_id=5)


def test_next_join_needs_cached_peer(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _starter_rows(ctx.db, [('queued', 5), ('ready', 5)])
        assert ctx.db.onboard_next_join(3) is None   # ещё не прочитан pull — резолва не делаем
        ctx.db.onboard_mark('ready', status='active', peer_id=11, access_hash=22)
        ctx.db.onboard_enqueue([('plain', 'pull', 9)])
        ctx.db.onboard_mark('plain', status='active', peer_id=1, access_hash=2)
        # 1в: пока хоть один стартовый канал набора не на чтении — не вступаем ни в один.
        assert ctx.db.onboard_next_join(3) is None
        ctx.db.onboard_mark('queued', status='joining')
        assert ctx.db.onboard_next_join(3) is None
        ctx.db.onboard_mark('queued', status='failed')
        assert ctx.db.onboard_next_join(3)['username'] == 'ready'
    finally:
        ctx.db.close()


def test_stuck_read_row_stops_blocking_after_wait_attempts(tmp_path, monkeypatch):
    # 1а: канал, который не подключается на чтение, ждём не дольше N попыток.
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _starter_rows(ctx.db, [('stuck', 5), ('ready', 4)])
        ctx.db.onboard_mark('ready', status='active', peer_id=1, access_hash=2)
        ctx.db.onboard_mark('stuck', read_failures=2, attempts=9)
        assert ctx.db.onboard_next_join(3) is None
        ctx.db.onboard_mark('stuck', read_failures=3)
        assert ctx.db.onboard_next_join(3)['username'] == 'ready'
    finally:
        ctx.db.close()


def test_floodwait_does_not_count_as_read_failure(tmp_path, monkeypatch):
    # Находка 4: ожидание FloodWait — не неудача подключения на чтение.
    from part_tg_monitor.channel_onboard_io import _record_error
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _starter_rows(ctx.db, [('stuck', 5)])
        for _ in range(3):
            _record_error(ctx, _queued(ctx.db)['stuck'], 'FloodWaitError', flood=True)
        row = _queued(ctx.db)['stuck']
        assert (row['attempts'], row['read_failures']) == (3, 0)
        _record_error(ctx, row, 'TimeoutError')
        assert _queued(ctx.db)['stuck']['read_failures'] == 1
        ctx.db.onboard_enqueue([('plain', 'pull', 1)])
        _record_error(ctx, _queued(ctx.db)['plain'], 'TimeoutError')
        assert _queued(ctx.db)['plain']['read_failures'] == 0   # не стартовый — не трогаем
    finally:
        ctx.db.close()


def test_second_profile_set_does_not_block_first_set_joins(tmp_path, monkeypatch):
    # 1а, вторая половина: новый набор другого профиля не тормозит вступления в первый.
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _starter_rows(ctx.db, [('first', 5)])
        ctx.db.onboard_mark('first', status='active', peer_id=1, access_hash=2)
        _starter_rows(ctx.db, [('second', 5)])   # другой набор, ещё не на чтении
        rows = _queued(ctx.db)
        assert rows['first']['starter_set'] and rows['first']['starter_set'] != rows['second']['starter_set']
        assert ctx.db.onboard_next_join(3)['username'] == 'first'
    finally:
        ctx.db.close()


def test_completion_lists_channels_not_joined_after_ceiling(tmp_path, monkeypatch):
    # 3а: каналы после потолка — одной строкой в «онбординг завершён».
    from part_tg_monitor.channel_onboard import completion_text
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    ctx.app.cfg.onboard.starter_join_max_attempts = 1
    try:
        _active_pull(ctx.db, 'xchan')

        async def join(name, **kwargs):
            return JoinResult(JoinOutcome.JOIN_FAILED, None, 'TimeoutError')

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        gave_up = ctx.db.onboard_join_gave_up_since('2000-01-01')
        assert gave_up == [('xchan', 'attempts')]
        text = completion_text(0, {('pull', 'active'): 1}, 1, gave_up)
        assert text.endswith('\nНе удалось подписаться: @xchan — читаю без подписки')
        assert 'Не удалось' not in completion_text(0, {('pull', 'active'): 1}, 1)
    finally:
        ctx.db.close()


def test_permanent_join_refusals_listed_with_reason(tmp_path, monkeypatch):
    # Зб: закрытый канал / заявка — тоже в строке, с понятной пометкой; removed — нет.
    from part_tg_monitor.channel_onboard import gave_up_line
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _starter_rows(ctx.db, [('closed', 5), ('asked', 4), ('gone', 3)])
        for i, name in enumerate(('closed', 'asked', 'gone'), 1):
            ctx.db.onboard_mark(name, status='active', peer_id=i, access_hash=i)
        results = {'closed': JoinResult(JoinOutcome.JOIN_FAILED, None, 'ChannelPrivateError'),
                   'asked': JoinResult(JoinOutcome.JOIN_FAILED, None, 'InviteRequestSentError'),
                   'gone': JoinResult(JoinOutcome.REMOVED)}

        async def join(name, **kwargs):
            return results[name]

        for name in ('closed', 'asked', 'gone'):
            asyncio.run(join_one(ctx, _queued(ctx.db)[name], join))
        gave_up = ctx.db.onboard_join_gave_up_since('2000-01-01')
        # Ла: заявка — не отказ, а «ждёт одобрения заявки».
        assert gave_up == [('closed', 'ChannelPrivateError')]
        assert _queued(ctx.db)['asked']['status'] == 'requested'
        assert gave_up_line(gave_up + [('slow', 'attempts')]) == (
            'Не удалось подписаться: @closed — канал закрыт; @slow — читаю без подписки')
    finally:
        ctx.db.close()


def test_loop_completion_notice_lists_not_joined(tmp_path, monkeypatch):
    # Находка 6: сквозной путь цикл → «онбординг завершён» со строкой «Не удалось подписаться».
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    ctx.app.cfg.onboard.starter_join_max_attempts = 1
    sent = []

    async def send(text):
        sent.append(text)

    class Stop(Exception):
        pass

    async def stop_sleep(*args, **kwargs):
        raise Stop

    async def no_check(*args, **kwargs):
        return False

    ctx.notifier = SimpleNamespace(send=send)
    monkeypatch.setattr(io, 'background_sleep', stop_sleep)
    monkeypatch.setattr(io, 'maybe_check_manual_unsubscribes', no_check)
    try:
        _active_pull(ctx.db, 'xchan')

        async def join(name, **kwargs):
            return JoinResult(JoinOutcome.JOIN_FAILED, None, 'TimeoutError')

        with pytest.raises(Stop):
            asyncio.run(io.onboard_loop(ctx, None, join, None))
        assert len(sent) == 1 and sent[0].startswith('Онбординг каналов завершён')
        assert sent[0].endswith('Не удалось подписаться: @xchan — читаю без подписки')
    finally:
        ctx.db.close()


def test_join_then_single_catch_up_read_then_live_only(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    extras = []
    monkeypatch.setattr(io, 'append_extra_channel', extras.append)
    try:
        _active_pull(ctx.db, 'chan')
        calls = []

        async def join(name, **kwargs):
            calls.append((name, kwargs))
            return JoinResult(JoinOutcome.JOINED, object(), settings_ok=True)

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        assert calls == [('chan', {'peer_id': 11, 'access_hash': 22, 'locked': True})]
        row = _queued(ctx.db)['chan']
        assert (row['mode'], row['status'], row['join_state'], row['settings_ok']) == (
            'push', 'active', 'final_read', 1)
        assert extras == ['chan']
        assert ctx.db.onboard_attempts_since('2000-01-01') == 1

        reads = []

        class Client:
            async def iter_messages(self, peer, **kwargs):
                reads.append(kwargs)
                yield SimpleNamespace(id=6, date=datetime.now(UTC), message='вакансия')

        processed = []

        async def process(ctx, client, digest, monitored, source, msg, *, backfill):
            processed.append(msg.id)

        async def run():
            await pull_pass(ctx, Client(), None, set(), process)
            await pull_pass(ctx, Client(), None, set(), process)

        asyncio.run(run())
        assert reads == [{'limit': None, 'min_id': 5, 'reverse': True}]   # один догон
        assert processed == [6]
        row = _queued(ctx.db)['chan']
        assert row['join_state'] is None and row['last_msg_id'] == 6
        assert ctx.db.onboard_pull_active() == []
        assert ctx.db.onboard_next_join(3) is None
    finally:
        ctx.db.close()


def test_join_of_own_subscription_does_not_touch_extra_channels(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    extras = []
    monkeypatch.setattr(io, 'append_extra_channel', extras.append)
    try:
        _active_pull(ctx.db, 'mine', was_member=1)

        async def join(name, **kwargs):
            return JoinResult(JoinOutcome.ALREADY_MEMBER, object())

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        row = _queued(ctx.db)['mine']
        assert row['mode'] == 'push' and row['was_member'] == 1 and extras == []
        # Находка 6: своя подписка — запрос в Telegram не уходил, лимит не тратится.
        assert ctx.db.onboard_attempts_since('2000-01-01') == 0
    finally:
        ctx.db.close()


@pytest.mark.parametrize('error, outcome, expected', [
    ('TimeoutError', JoinOutcome.JOIN_FAILED, ('pull', 'wanted', 1)),
    ('ChannelPrivateError', JoinOutcome.JOIN_FAILED, ('pull', None, 0)),
    ('ChannelsTooMuchError', JoinOutcome.JOIN_FAILED, ('pull', 'wanted', 0)),
])
def test_join_failures_keep_pull_reading(tmp_path, monkeypatch, error, outcome, expected):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    sent = []

    async def send(text):
        sent.append(text)

    ctx.notifier = SimpleNamespace(send=send)
    try:
        _active_pull(ctx.db, 'chan')

        async def join(name, **kwargs):
            return JoinResult(outcome, None, error)

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        row = _queued(ctx.db)['chan']
        assert (row['mode'], row['join_state'], row['join_attempts']) == expected
        assert row['status'] == 'active'   # чтение без подписки продолжается
        if error == 'ChannelsTooMuchError':
            assert ctx.db.get_meta('onboard_push_paused') == error and len(sent) == 1
    finally:
        ctx.db.close()


def test_join_skipped_in_flood_and_for_cleaned_row(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _active_pull(ctx.db, 'chan')
        row = ctx.db.onboard_next_join(3)

        async def join(name, **kwargs):
            raise AssertionError('must not join')

        ctx.db.onboard_mark('chan', status='left')
        asyncio.run(join_one(ctx, row, join))
        ctx.db.onboard_mark('chan', status='active')
        ctx.tg_flood_until = 10 ** 12
        asyncio.run(join_one(ctx, row, join))
        assert ctx.db.onboard_attempts_since('2000-01-01') == 0
    finally:
        ctx.db.close()


def test_join_flood_from_telegram_is_retry(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _active_pull(ctx.db, 'chan')

        async def join(name, **kwargs):
            return JoinResult(JoinOutcome.FLOOD, None, type(FloodWaitError(None, 60)).__name__)

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        row = _queued(ctx.db)['chan']
        assert row['join_state'] == 'wanted' and row['join_attempts'] == 1
    finally:
        ctx.db.close()


def test_join_request_waits_then_approval_goes_live_once(tmp_path, monkeypatch):
    # Баг 1 / Ла: заявка → «ждёт одобрения заявки», проверка как у очереди; после одобрения —
    # push + живое чтение + один догон; /cleanup видит подписку бота.
    from part_tg_monitor.channel_onboard import classify_unlisten, cleanup_sets
    from part_tg_monitor.channel_onboard_io import check_requested
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    monkeypatch.setattr(io, 'append_extra_channel', lambda name: None)
    listened = []
    ctx.tg_onboard_listen = lambda name, entity: listened.append(name)
    try:
        _active_pull(ctx.db, 'chan')

        async def join(name, **kwargs):
            return JoinResult(JoinOutcome.JOIN_FAILED, None, 'InviteRequestSentError')

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        row = _queued(ctx.db)['chan']
        assert (row['status'], row['mode'], row['join_state']) == ('requested', 'pull', 'wanted')
        assert ctx.db.onboard_requested_due('2999-01-01')['username'] == 'chan'
        assert ctx.db.onboard_next_join(3) is None and not onboard_has_work(ctx.db, 3)

        # Баг 1 (5-е ревью): пока заявка ждёт — канал читается без подписки, как раньше.
        reads = []

        class Client:
            async def iter_messages(self, peer, **kwargs):
                reads.append(kwargs['min_id'])
                yield SimpleNamespace(id=reads[-1] + 1, date=datetime.now(UTC), message='вакансия')

        async def read():
            await pull_pass(ctx, Client(), None, set(), _noop)

        asyncio.run(read())
        assert reads == [5] and _queued(ctx.db)['chan']['last_msg_id'] == 6

        entity = SimpleNamespace(id=11, access_hash=22, username='chan')

        async def index(ctx_, client, index_dialogs):
            return {'chan': entity}

        async def settings(*args):
            return True

        monkeypatch.setattr(io, 'dialogs_index', index)
        monkeypatch.setattr(io, 'apply_settings', settings)
        asyncio.run(check_requested(ctx, None, None, row))
        row = _queued(ctx.db)['chan']
        assert (row['status'], row['mode'], row['join_state'], row['was_member']) == (
            'active', 'push', 'final_read', 0)
        assert listened == ['chan']
        assert 'chan' in cleanup_sets(ctx.db.onboard_list(), [])[0]
        assert classify_unlisten('chan', ctx.db.onboard_list(), set(), []) == 'leave'
        assert [r['username'] for r in ctx.db.onboard_pull_active()] == ['chan']   # один догон
        asyncio.run(read())
        asyncio.run(read())
        assert reads == [5, 6]   # после одобрения — ровно один догон, дальше только живое
        assert _queued(ctx.db)['chan']['join_state'] is None
    finally:
        ctx.db.close()


def test_requested_private_channel_stops_pull_keeps_request(tmp_path, monkeypatch):
    # Закрытый канал с заявкой: чтение без подписки прекращаем, заявку не теряем.
    from telethon.errors import ChannelPrivateError

    from part_tg_monitor.channel_onboard_io import check_requested
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    monkeypatch.setattr(io, 'append_extra_channel', lambda name: None)
    ctx.tg_onboard_listen = lambda name, entity: None
    try:
        _active_pull(ctx.db, 'chan')
        ctx.db.onboard_mark('chan', status='requested')

        class Client:
            async def iter_messages(self, peer, **kwargs):
                raise ChannelPrivateError(request=None)
                yield

        asyncio.run(pull_pass(ctx, Client(), None, set(), _noop))
        row = _queued(ctx.db)['chan']
        assert (row['status'], row['join_state']) == ('requested', 'request_only')
        assert ctx.db.onboard_pull_active() == []

        async def index(ctx_, client, index_dialogs):
            return {'chan': SimpleNamespace(id=11, access_hash=22, username='chan')}

        async def settings(*args):
            return True

        monkeypatch.setattr(io, 'dialogs_index', index)
        monkeypatch.setattr(io, 'apply_settings', settings)
        asyncio.run(check_requested(ctx, None, None, row))
        row = _queued(ctx.db)['chan']
        assert (row['status'], row['mode'], row['join_state']) == ('active', 'push', 'final_read')
    finally:
        ctx.db.close()


def test_request_timestamp_and_private_retry(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    _active_pull(ctx.db, 'chan')

    async def join(name, **kwargs):
        return JoinResult(JoinOutcome.JOIN_FAILED, error='InviteRequestSentError')

    asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
    row = _queued(ctx.db)['chan']
    assert row['status'] == 'requested' and row['requested_at'] is not None
    ctx.db.onboard_mark('chan', join_state='request_only')

    async def no_dialog(*args):
        return {'other': object()}

    monkeypatch.setattr(io, 'dialogs_index', no_dialog)
    asyncio.run(io.check_requested(ctx, None, None, _queued(ctx.db)['chan']))
    assert _queued(ctx.db)['chan']['join_state'] == 'wanted'
    assert [row['username'] for row in ctx.db.onboard_pull_active()] == ['chan']
    ctx.db.close()


def test_regular_requested_row_unchanged_by_approval(tmp_path, monkeypatch):
    # Обычная очередь /channels: одобренная заявка — push без догона, как раньше.
    from part_tg_monitor.channel_onboard_io import check_requested
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    monkeypatch.setattr(io, 'append_extra_channel', lambda name: None)
    ctx.tg_onboard_listen = lambda name, entity: None
    try:
        ctx.db.onboard_enqueue([('plain', 'push', 1)])
        ctx.db.onboard_mark('plain', status='requested')

        async def index(ctx_, client, index_dialogs):
            return {'plain': SimpleNamespace(id=1, access_hash=2, username='plain')}

        async def settings(*args):
            return True

        monkeypatch.setattr(io, 'dialogs_index', index)
        monkeypatch.setattr(io, 'apply_settings', settings)
        asyncio.run(check_requested(ctx, None, None, _queued(ctx.db)['plain']))
        row = _queued(ctx.db)['plain']
        assert (row['status'], row['mode'], row['join_state']) == ('active', 'push', None)
    finally:
        ctx.db.close()


def test_single_profile_install_uses_app_profile(tmp_path, monkeypatch):
    # Баг 2: установка с одним профилем (без списка profiles) — направление из app.profile.
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()}, targeted=1, general=1)
    ctx.app.profiles = {}
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('all_a', 'mixed', 9)])
        text = start_starter_channels(ctx, 'default')
        assert set(_queued(ctx.db)) == {'hr_a', 'all_a'} and '• @hr_a' in text
        assert 'под этот профиль уже подключены' in start_starter_channels(ctx, 'default')
    finally:
        ctx.db.close()


def test_join_attempts_ceiling_from_config_leaves_pull(tmp_path, monkeypatch):
    # 3а / находка 2: после потолка из конфига — только чтение, работа «завершена».
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    ctx.app.cfg.onboard.starter_join_max_attempts = 2
    try:
        _active_pull(ctx.db, 'chan')

        async def join(name, **kwargs):
            return JoinResult(JoinOutcome.JOIN_FAILED, None, 'TimeoutError')

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        assert onboard_has_work(ctx.db, 3)
        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        row = _queued(ctx.db)['chan']
        assert (row['mode'], row['status'], row['join_state'], row['join_attempts']) == (
            'pull', 'active', None, 2)
        assert ctx.db.onboard_next_join(3) is None and not onboard_has_work(ctx.db, 3)
    finally:
        ctx.db.close()


def test_join_attempts_separate_from_pull_activation_attempts(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    ctx.app.cfg.onboard.starter_join_max_attempts = 2
    try:
        _active_pull(ctx.db, 'chan')
        ctx.db.onboard_mark('chan', attempts=5)   # сбои резолва при подключении на чтение

        async def join(name, **kwargs):
            return JoinResult(JoinOutcome.JOIN_FAILED, None, 'TimeoutError')

        asyncio.run(join_one(ctx, ctx.db.onboard_next_join(3), join))
        assert _queued(ctx.db)['chan']['join_state'] == 'wanted'
    finally:
        ctx.db.close()


def test_has_work_ignores_joins_while_subscription_paused(tmp_path, monkeypatch):
    # Находка 4: пауза подписок не держит уведомление «онбординг завершён».
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _active_pull(ctx.db, 'chan')
        assert onboard_has_work(ctx.db, 3)
        ctx.db.set_meta('onboard_push_paused', 'ChannelsTooMuchError')
        assert not onboard_has_work(ctx.db, 3)
    finally:
        ctx.db.close()


def test_final_read_private_keeps_bot_subscription_visible(tmp_path, monkeypatch):
    # Находка 1: закрытый канал на догоне не становится failed — /cleanup его видит.
    from telethon.errors import ChannelPrivateError

    from part_tg_monitor.channel_onboard import cleanup_sets
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        _active_pull(ctx.db, 'chan')
        ctx.db.onboard_mark('chan', mode='push', join_state='final_read')

        class Client:
            async def iter_messages(self, peer, **kwargs):
                raise ChannelPrivateError(request=None)
                yield

        async def run():
            await pull_pass(ctx, Client(), None, set(), _noop)

        asyncio.run(run())
        row = _queued(ctx.db)['chan']
        assert (row['mode'], row['status'], row['join_state']) == ('push', 'active', None)
        assert 'chan' in cleanup_sets(ctx.db.onboard_list(), [])[0]
        assert ctx.db.onboard_pull_active() == []
    finally:
        ctx.db.close()


def test_nothing_queued_does_not_mark_quota_given(tmp_path, monkeypatch):
    # Находка 5: ничего не встало в очередь — направление и общие не помечаются выданными.
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()}, targeted=1, general=1)
    try:
        _catalog(ctx.db, [('hr_a', 'hr', 9), ('all_a', 'mixed', 9)])
        ctx.app.cfg.tg_monitor.channels = ['@hr_a', '@all_a']
        start_starter_channels(ctx, 'hr')
        assert json.loads(ctx.db.get_meta(STARTER_META_KEY)) == {'directions': [],
                                                                 'general': False,
                                                                 'profiles': {}}
        ctx.app.cfg.tg_monitor.channels = []
        start_starter_channels(ctx, 'hr')
        assert set(_queued(ctx.db)) == {'hr_a', 'all_a'}
    finally:
        ctx.db.close()


def test_enqueue_starter_compare_and_set(tmp_path, monkeypatch):
    # Находка 7: устаревшее состояние — ничего не пишем.
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    try:
        ctx.db.set_meta(STARTER_META_KEY, '{"directions": [], "general": true}')
        assert ctx.db.onboard_enqueue_starter(
            [('x', 1)], meta_key=STARTER_META_KEY, expected_meta=None,
            meta_value=lambda inserted: 'never') is None
        assert ctx.db.onboard_list() == []
        assert ctx.db.get_meta(STARTER_META_KEY) == '{"directions": [], "general": true}'
    finally:
        ctx.db.close()


def test_concurrent_run_does_not_duplicate_general(tmp_path, monkeypatch):
    # Находка 7: параллельный прогон другого профиля уже выдал общие — пересчитываем.
    ctx = _ctx(tmp_path, monkeypatch, {'qa': _eng()}, targeted=1, general=1)
    try:
        _catalog(ctx.db, [('dev_a', 'engineering', 9), ('all_a', 'mixed', 9),
                          ('all_b', 'mixed', 8)])
        real_get = ctx.db.get_meta
        calls = []

        def racy_get(key):
            if key == STARTER_META_KEY and not calls:
                calls.append(key)
                ctx.db.set_meta(STARTER_META_KEY, json.dumps({'directions': ['hr'],
                                                              'general': True}))
                return None   # прочитали до того, как другой прогон записал
            return real_get(key)

        monkeypatch.setattr(ctx.db, 'get_meta', racy_get)
        start_starter_channels(ctx, 'qa')
        assert set(_queued(ctx.db)) == {'dev_a'}
        assert json.loads(real_get(STARTER_META_KEY)) == {'directions': ['hr', 'engineering'],
                                                          'general': True, 'profiles': {'qa': 'engineering'}}
    finally:
        ctx.db.close()


def test_pause_push_alerts_once(tmp_path, monkeypatch):
    # Находка 8: общий хелпер process_one/join_one — одна пауза и один алерт.
    from part_tg_monitor.channel_onboard_io import _pause_push
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    sent = []

    async def send(text):
        sent.append(text)

    ctx.notifier = SimpleNamespace(send=send)
    try:
        asyncio.run(_pause_push(ctx, 'ChannelsTooMuchError'))
        asyncio.run(_pause_push(ctx, 'ChannelsTooMuchError'))
        assert len(sent) == 1 and ctx.db.get_meta('onboard_push_paused') == 'ChannelsTooMuchError'
        # Находка 3 (2-е ревью): алерт не обещает чтение — для очереди /channels это неправда.
        assert 'читаю' not in sent[0] and '/cleanup' in sent[0]
    finally:
        ctx.db.close()


def test_join_one_sets_bot_joined_only_for_own_join_or_request(tmp_path, monkeypatch):
    # #164 Ц1: JOINED и заявка — подписка бота; ALREADY_MEMBER не помечается.
    ctx = _ctx(tmp_path, monkeypatch, {'hr': _hr()})
    monkeypatch.setattr(io, 'append_extra_channel', lambda name: None)
    try:
        _starter_rows(ctx.db, [('joined', 5), ('asked', 4), ('own', 3)])
        for i, name in enumerate(('joined', 'asked', 'own'), 1):
            ctx.db.onboard_mark(name, status='active', peer_id=i, access_hash=i)
        results = {'joined': JoinResult(JoinOutcome.JOINED, object(), settings_ok=True),
                   'asked': JoinResult(JoinOutcome.JOIN_FAILED, None, 'InviteRequestSentError'),
                   'own': JoinResult(JoinOutcome.ALREADY_MEMBER, object())}

        async def join(name, **kwargs):
            return results[name]

        for name in ('joined', 'asked', 'own'):
            asyncio.run(join_one(ctx, _queued(ctx.db)[name], join))
        rows = _queued(ctx.db)
        assert [rows[n]['bot_joined'] for n in ('joined', 'asked', 'own')] == [1, 1, 0]
    finally:
        ctx.db.close()
