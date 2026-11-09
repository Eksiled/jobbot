import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from part_tg_monitor import catalog_collector as pure
from scripts import catalog_collector as cli


def test_tags_validation_and_rotation():
    with pytest.warns(UserWarning):
        tags = pure.load_tag_map({'directions': {'hr': ['#HR', 'bad-tag', 'hr'], 'data': ['sql']}})
    assert tags == {'hr': ['hr'], 'data': ['sql']}
    with pytest.raises(ValueError):
        pure.load_tag_map({'directions': {'unknown': ['x']}})
    with pytest.raises(ValueError):
        pure.load_tag_map({'directions': {'hr': ['#X'], 'data': ['x']}})
    with pytest.raises(ValueError):
        pure.tag_plan(tags, ['unknown'])
    plan = pure.tag_plan(tags)
    assert pure.rotate(plan, 1, 3) == ([plan[1], plan[0], plan[1]], 0)
    assert pure.tag_plan(tags, ['data']) == [plan[1]]


def row(cid, text, views=100):
    return dict(channel_id=cid, username=f'channel{cid}', title='Jobs', access_hash=42,
                is_broadcast=True, text=text, views=views, date='2026-01-01')


def test_results_verdict_and_fields():
    rows = [row(1, 'Вакансия recruiter HR зарплата удаленно'),
            row(2, 'Вакансия python developer зарплата удаленно'),
            *[row(i, 'identical spam', 0) for i in range(3, 6)]]
    result = pure.tag_result(rows, 'hr', set())
    assert result['posts'] == 5
    assert result['real_posts'] == 1
    assert result['new_usernames'] == ['channel1']
    assert pure.verdict(result) == 'keep'
    fields = pure.catalog_fields(result['candidates'][0], 'hr')
    assert fields['source'] == 'tg_hashtag2' and fields['direction'] == 'hr'
    assert 'access_hash' not in fields
    spam = pure.tag_result([row(1, 'spam', 0)], 'hr', set())
    assert pure.verdict(spam) == 'spam'
    assert pure.verdict(pure.tag_result([], 'hr', set())) == 'dead'
    assert pure.verdict(pure.tag_result([], 'hr', None)) == 'unknown'


def test_state_helpers():
    now = datetime.now(UTC)
    state = {'date': now.date().isoformat(), 'calls': 3, 'flood_until': (now + timedelta(seconds=5)).isoformat()}
    assert pure.daily_calls_left(state, now.date(), 5) == 2
    assert pure.daily_calls_left(state, now.date() + timedelta(days=1), 5) == 5
    assert pure.flood_blocked(state, now)
    assert not pure.flood_blocked(state, now + timedelta(seconds=6))


def test_session_guard(tmp_path):
    for path in ('data/jobbot', 'data/JOBBOT.SESSION', str(tmp_path / 'data' / 'jobbot.session')):
        with pytest.raises(ValueError):
            cli.session_path(path, tmp_path)
    assert cli.session_path('data/second.session', tmp_path).endswith('second.session')


def args(root, cmd='collect', **kwargs):
    return SimpleNamespace(root=root, cmd=cmd, pages=2, max_calls=2, daily_cap=10,
                           dry_run=kwargs.get('dry_run', False), min_new=1)


def make_db(root):
    (root / 'data').mkdir(exist_ok=True)
    with sqlite3.connect(root / 'data' / 'db.sqlite') as conn:
        conn.execute('CREATE TABLE channel_catalog (username TEXT)')


class FakeClient:
    def __init__(self, searches, remains):
        self.searches = iter(searches)
        self.remains = iter(remains)
        self.search_count = 0

    async def __call__(self, request):
        from telethon.tl.functions.channels import CheckSearchPostsFloodRequest
        if isinstance(request, CheckSearchPostsFloodRequest):
            result = next(self.remains)
            if isinstance(result, Exception):
                raise result
            return SimpleNamespace(remains=result)
        self.search_count += 1
        result = next(self.searches)
        if isinstance(result, Exception):
            raise result
        return result


def empty_page():
    return SimpleNamespace(messages=[], chats=[], next_rate=None)


def test_collect_visits_single_tag_once(tmp_path, monkeypatch):
    make_db(tmp_path)
    async def sleep(_):
        pass
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli, 'post_rows', lambda *_: [])
    message = SimpleNamespace(id=1, peer_id=SimpleNamespace(channel_id=42))
    page = SimpleNamespace(messages=[message], chats=[SimpleNamespace(id=42, access_hash=99)], next_rate=1)
    client = FakeClient([page, empty_page()], [10, 10, 10])
    options = args(tmp_path, dry_run=True)
    options.max_calls = 5
    asyncio.run(cli.run(options, client, [('hr', 'a')]))
    state = cli.load_state(tmp_path / 'data/tg_hashtag_pool/collector_state.json')
    assert client.search_count == 2 and state['calls'] == 2


def test_validate_readonly_and_pause(tmp_path, monkeypatch):
    make_db(tmp_path)
    sleeps = []
    async def sleep(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli, 'open_catalog', lambda *_: pytest.fail('write opened'))
    client = FakeClient([empty_page(), empty_page()], [10, 10, 10])
    asyncio.run(cli.run(args(tmp_path, 'validate'), client, [('hr', 'a'), ('data', 'b')]))
    assert client.search_count == 2 and len(sleeps) == 1 and 20 <= sleeps[0] <= 40
    assert list((tmp_path / 'data' / 'tg_hashtag_pool').glob('collector_validate_*.json'))


def test_flood_and_quota_stop(tmp_path):
    from telethon.errors import FloodWaitError
    make_db(tmp_path)
    flood = FloodWaitError(request=None, capture=60)
    client = FakeClient([flood], [10])
    asyncio.run(cli.run(args(tmp_path), client, [('hr', 'a'), ('data', 'b')]))
    state = json.loads((tmp_path / 'data/tg_hashtag_pool/collector_state.json').read_text())
    assert state['calls'] == 1 and state['flood_until'] and client.search_count == 1
    state['flood_until'] = None
    state.pop('last_call_at')
    (tmp_path / 'data/tg_hashtag_pool/collector_state.json').write_text(json.dumps(state))
    client = FakeClient([empty_page()], [10, 9])
    asyncio.run(cli.run(args(tmp_path), client, [('hr', 'a'), ('data', 'b')]))
    assert client.search_count == 1


def test_dry_run_persists_each_call(tmp_path, monkeypatch):
    make_db(tmp_path)
    saved = []
    original = cli.save_state
    def save(path, state):
        saved.append(state.copy())
        original(path, state)
    async def sleep(_):
        pass
    monkeypatch.setattr(cli, 'save_state', save)
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli, 'open_catalog', lambda *_: pytest.fail('write opened'))
    client = FakeClient([empty_page(), empty_page()], [10, 10, 10])
    asyncio.run(cli.run(args(tmp_path, dry_run=True), client, [('hr', 'a'), ('data', 'b')]))
    assert [s['calls'] for s in saved] == [1, 1, 2, 2]
    assert [s['next_index'] for s in saved] == [0, 1, 1, 0]


def test_quota_rise_then_drop_stops_on_current_tag(tmp_path, monkeypatch):
    make_db(tmp_path)
    async def sleep(_):
        pass
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    client = FakeClient([empty_page(), empty_page(), empty_page()], [10, 12, 11, 11])
    plan = [('hr', 'a'), ('data', 'b'), ('hr', 'c')]
    asyncio.run(cli.run(args(tmp_path, dry_run=True), client, plan))
    state = cli.load_state(tmp_path / 'data/tg_hashtag_pool/collector_state.json')
    assert client.search_count == 2
    assert state['next_index'] == 1 and state['calls'] == 2


def test_mid_tag_quota_stop_keeps_index(tmp_path, monkeypatch):
    make_db(tmp_path)
    async def sleep(_):
        pass
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli, 'post_rows', lambda *_: [])
    message = SimpleNamespace(id=1, peer_id=SimpleNamespace(channel_id=42))
    page = SimpleNamespace(messages=[message], chats=[SimpleNamespace(id=42, access_hash=99)], next_rate=1)
    client = FakeClient([page, empty_page()], [10, 10, 9])
    asyncio.run(cli.run(args(tmp_path, dry_run=True), client, [('hr', 'a'), ('data', 'b')]))
    state = cli.load_state(tmp_path / 'data/tg_hashtag_pool/collector_state.json')
    assert client.search_count == 2 and state['calls'] == 2
    assert state['next_index'] == 0


@pytest.mark.parametrize('where', ['initial_quota', 'search', 'post_quota'])
def test_validate_shares_flood_state_without_rotation_changes(tmp_path, where):
    from telethon.errors import FloodWaitError
    make_db(tmp_path)
    path = tmp_path / 'data/tg_hashtag_pool/collector_state.json'
    original = {'date': '2026-01-01', 'calls': 7, 'next_index': 3, 'flood_until': None}
    cli.save_state(path, original.copy())
    flood = FloodWaitError(request=None, capture=60)
    searches = [flood] if where == 'search' else [empty_page()]
    remains = [flood] if where == 'initial_quota' else [10, flood]
    client = FakeClient(searches, remains)
    asyncio.run(cli.run(args(tmp_path, 'validate'), client, [('hr', 'a')]))
    state = cli.load_state(path)
    assert state['flood_until'] and state['calls'] == 7 and state['next_index'] == 3
    assert state['date'] == original['date']
    assert ('last_call_at' in state) == (where != 'initial_quota')
    blocked_client = FakeClient([], [])
    asyncio.run(cli.run(args(tmp_path, 'validate'), blocked_client, [('hr', 'a')]))
    assert blocked_client.search_count == 0
    assert cli.load_state(path) == state


@pytest.mark.parametrize('cmd', ['collect', 'validate'])
def test_inter_run_pause_uses_remaining_time(tmp_path, monkeypatch, cmd):
    make_db(tmp_path)
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    path = tmp_path / 'data/tg_hashtag_pool/collector_state.json'
    cli.save_state(path, {'date': '', 'calls': 0, 'next_index': 0, 'flood_until': None,
                          'last_call_at': (now - timedelta(seconds=12)).isoformat()})
    sleeps = []
    async def sleep(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(cli, 'datetime', Clock)
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli.random, 'uniform', lambda *_: 30)
    client = FakeClient([empty_page()], [10, 10])
    asyncio.run(cli.run(args(tmp_path, cmd, dry_run=True), client, [('hr', 'a')]))
    assert sleeps == [18]
    assert cli.load_state(path)['last_call_at'] == now.isoformat()


def test_next_index_waits_for_candidate_insertion(tmp_path, monkeypatch):
    make_db(tmp_path)
    path = tmp_path / 'data/tg_hashtag_pool/collector_state.json'
    candidate = {'username': 'candidate'}
    monkeypatch.setattr(cli, 'tag_result', lambda *_: {
        'candidates': [candidate], 'new_channels': 1, 'zero_view_share': 0, 'real_posts': 1,
    })
    monkeypatch.setattr(cli, 'open_catalog', lambda *_: SimpleNamespace(conn=SimpleNamespace(close=lambda: None)))
    async def insert(db, item, direction):
        assert cli.load_state(path)['next_index'] == 0
        return 'inserted'
    monkeypatch.setattr(cli, 'insert_candidate', insert)
    options = args(tmp_path)
    options.max_calls = 1
    asyncio.run(cli.run(options, FakeClient([empty_page()], [10, 10]), [('hr', 'a'), ('data', 'b')]))
    assert cli.load_state(path)['next_index'] == 1


def test_locked_retries_then_skip(monkeypatch):
    sleeps = []
    class DB:
        conn = SimpleNamespace(rollback=lambda: None)
        def insert_hashtag_catalog_channel(self, *args, **kwargs):
            raise sqlite3.OperationalError('database is locked')
    async def sleep(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    candidate = dict(username='x', title='x', channel_id=1, posts_seen=1, job_posts=1,
                     avg_views=100, spam_share=0)
    assert asyncio.run(cli.insert_candidate(DB(), candidate, 'hr')) == 'locked'
    assert len(sleeps) == 3 and all(2 <= s <= 5 for s in sleeps)


def test_preview_source_since_and_default(tmp_path, monkeypatch):
    from scripts import fetch_channel_preview as preview
    db = tmp_path / 'preview.sqlite'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE channel_catalog (username TEXT, source TEXT, tier TEXT, spam_share REAL, first_seen TEXT)')
        conn.executemany('INSERT INTO channel_catalog VALUES (?, ?, ?, ?, ?)', [
            ('default_good', 'discovery', 'keep', None, '2026-01-01'),
            ('default_spam', 'discovery', 'keep', 0.5, '2026-01-01'),
            ('default_other', 'discovery', 'other', None, '2026-01-01'),
            ('new_old', 'tg_hashtag2', 'other', 0.5, '2026-01-01'),
            ('new_recent', 'tg_hashtag2', 'other', 0.5, '2026-11-01')])
    seen = []
    monkeypatch.setattr(preview, 'fetch_preview', lambda username: seen.append(username))
    monkeypatch.setattr(preview.time, 'sleep', lambda _: None)
    def invoke(*extra):
        monkeypatch.setattr('sys.argv', ['preview', '--db', str(db), '--out', str(tmp_path / 'out.jsonl'), *extra])
        preview.main()
    invoke()
    assert seen == ['default_good']
    seen.clear()
    invoke('--source', 'tg_hashtag2', '--since', '2026-10-01')
    assert seen == ['new_recent']
    seen.clear()
    invoke('--source', 'tg_hashtag2')
    assert seen == ['new_old', 'new_recent']
    seen.clear()
    invoke('--source', 'tg_hashtag2', '--usernames', 'manual')
    assert seen == ['manual']


def test_collect_rpc_error_advances_and_continues(tmp_path, monkeypatch, capsys):
    from telethon.errors import RPCError

    make_db(tmp_path)

    async def sleep(_):
        pass

    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    client = FakeClient([RPCError(None, 'failure'), empty_page()], [10, 10, 10])
    plan = [('hr', 'a'), ('data', 'b'), ('hr', 'c')]
    asyncio.run(cli.run(args(tmp_path, dry_run=True), client, plan))
    state = cli.load_state(tmp_path / 'data/tg_hashtag_pool/collector_state.json')
    assert client.search_count == 2
    assert state['next_index'] == 2
    assert 'WARN: @a:' in capsys.readouterr().out


@pytest.mark.parametrize(('inserted', 'expected'), [(True, 'inserted'), (False, 'exists')])
def test_insert_candidate_outcomes(inserted, expected):
    class DB:
        def insert_hashtag_catalog_channel(self, *args, **kwargs):
            return inserted

    candidate = dict(username='x', title='x', channel_id=1, posts_seen=1, job_posts=1,
                     avg_views=100, spam_share=0)
    assert asyncio.run(cli.insert_candidate(DB(), candidate, 'hr')) == expected


@pytest.mark.parametrize(('outcome', 'expected_calls', 'expected_index'), [
    ('exists', 2, 2), ('locked', 1, 0),
])
def test_collect_insert_outcomes(tmp_path, monkeypatch, capsys, outcome, expected_calls, expected_index):
    make_db(tmp_path)

    async def sleep(_):
        pass

    async def insert(db, candidate, direction):
        return outcome

    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli, 'tag_result', lambda *_: {
        'candidates': [{'username': 'candidate'}], 'new_channels': 1,
        'zero_view_share': 0, 'real_posts': 1,
    })
    monkeypatch.setattr(cli, 'open_catalog', lambda *_: SimpleNamespace(conn=SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(cli, 'insert_candidate', insert)
    client = FakeClient([empty_page(), empty_page()], [10, 10, 10])
    asyncio.run(cli.run(args(tmp_path), client, [('hr', 'a'), ('data', 'b'), ('hr', 'c')]))
    state = cli.load_state(tmp_path / 'data/tg_hashtag_pool/collector_state.json')
    assert client.search_count == expected_calls
    assert state['next_index'] == expected_index
    assert 'inserted: {}' in capsys.readouterr().out


def test_collect_unavailable_catalog_stops_before_search(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'catalog_names', lambda *_: None)
    client = FakeClient([], [10])
    asyncio.run(cli.run(args(tmp_path), client, [('hr', 'a')]))
    assert client.search_count == 0
    assert 'STOP: catalog unavailable' in capsys.readouterr().out


def test_validate_unavailable_catalog_reports_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, 'catalog_names', lambda *_: None)
    client = FakeClient([empty_page()], [10, 10])
    asyncio.run(cli.run(args(tmp_path, 'validate'), client, [('hr', 'a')]))
    path = next((tmp_path / 'data/tg_hashtag_pool').glob('collector_validate_*.json'))
    result = json.loads(path.read_text(encoding='utf-8'))[0]
    assert client.search_count == 1
    assert result['new_channels'] is None and result['verdict'] == 'unknown'


@pytest.mark.parametrize('cmd', ['validate', 'collect'])
def test_run_deduplicates_new_channels_across_tags(tmp_path, monkeypatch, capsys, cmd):
    make_db(tmp_path)

    async def sleep(_):
        pass

    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    monkeypatch.setattr(cli, 'post_rows', lambda *_: [row(1, 'Вакансия recruiter HR зарплата удаленно')])
    page = SimpleNamespace(messages=[SimpleNamespace()], chats=[], next_rate=None)
    client = FakeClient([page, page], [10, 10, 10])
    asyncio.run(cli.run(args(tmp_path, cmd, dry_run=True), client, [('hr', 'a'), ('hr', 'b')]))
    output = capsys.readouterr().out
    assert "'new_channels': 1" in output
    assert "'new_channels': 0" in output


def test_preview_since_requires_source(monkeypatch, capsys):
    from scripts import fetch_channel_preview as preview

    monkeypatch.setattr('sys.argv', ['preview', '--since', '2026-01-01'])
    with pytest.raises(SystemExit) as exc:
        preview.main()
    assert exc.value.code == 2
    assert '--since requires --source' in capsys.readouterr().err
