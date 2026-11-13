import asyncio
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.types import Channel

from core.db import DB
from part_tg_monitor import catalog_collector as pure
from scripts import catalog_collector as cli


def channel(name, **kwargs):
    return Channel(id=kwargs.pop('id', 1), title=name or 'private', photo=None,
                   date=datetime.now(UTC), username=name, broadcast=True, **kwargs)


def test_seeds_and_selection():
    assert pure.parse_seeds(' @Foo,bar,FOO ', '# ignored\n @BAZ # note\nbar\n') == ['foo', 'bar', 'baz']
    now = datetime.now(UTC)
    state = {'date': now.date().isoformat(), 'resolves': 19,
             'done': {'foo': (now - timedelta(days=6)).isoformat()}, 'flood_until': None}
    assert [x[1] for x in pure.select_similar_seeds(['foo', 'bar', 'baz'], state, now, 8, 20)] == ['done', 'run', 'cap']
    tomorrow = now + timedelta(days=1)
    rolled = pure.rollover_similar_state(state, tomorrow.date())
    assert rolled['resolves'] == 0 and state['resolves'] == 19
    assert pure.select_similar_seeds(['foo'], rolled, tomorrow, 8, 20)[0][1] == 'run'


def test_recommendation_filter():
    chats = [channel('Seed'), channel('Existing'), channel(None),
             channel('group', megagroup=True), channel('New', id=9)]
    assert pure.similar_candidates(chats, 'seed', {'existing'}) == [
        {'username': 'new', 'title': 'New', 'subscribers': None, 'channel_id': 9, 'seed': 'seed'}]


class FakeClient:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []

    async def get_entity(self, seed):
        self.calls.append(seed)
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result

    async def __call__(self, request):
        return SimpleNamespace(chats=[channel('New')])


def prepare(tmp_path):
    (tmp_path / 'data').mkdir()
    db = DB(tmp_path / 'data' / 'db.sqlite')
    db.close()
    args = SimpleNamespace(root=tmp_path, daily_cap=20, delay=(1, 1))
    state = pure.rollover_similar_state({'resolves': 0, 'done': {}, 'flood_until': None}, datetime.now(UTC).date())
    return args, state, tmp_path / 'state.json'


def test_flood_stops_and_persists(tmp_path):
    args, state, path = prepare(tmp_path)
    client = FakeClient([FloodWaitError(request=None, capture=60)])
    report = io.StringIO()
    asyncio.run(cli.run_similar(args, client, [('a', 'run', None), ('b', 'run', None)], state, path, report))
    assert client.calls == ['a']
    saved = json.loads(path.read_text())
    assert saved['resolves'] == 1 and saved['flood_until']
    assert [json.loads(line)['status'] for line in report.getvalue().splitlines()] == ['flood', 'skip']


def test_rpc_error_continues_and_inserts(tmp_path, monkeypatch, capsys):
    args, state, path = prepare(tmp_path)
    async def no_sleep(_):
        pass
    monkeypatch.setattr(cli.asyncio, 'sleep', no_sleep)
    client = FakeClient([RPCError(request=None, message='bad'), channel('seed')])
    report = io.StringIO()
    asyncio.run(cli.run_similar(args, client, [('a', 'run', None), ('b', 'run', None)], state, path, report))
    assert client.calls == ['a', 'b'] and 'WARN: @a:' in capsys.readouterr().out
    db = DB(tmp_path / 'data' / 'db.sqlite')
    row = next(row for row in db.get_catalog(limit=100) if row['username'] == 'new')
    assert row['source'] == 'tg_similar2' and row['direction'] is None
    db.close()


def test_cli_dry_run_and_flood_never_connect(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail('must not construct client or open catalog')
    monkeypatch.setattr(cli, 'main_async', forbidden)
    monkeypatch.setattr(cli, 'open_catalog', forbidden)
    base = ['collector', '--root', str(tmp_path), '--session', 'second.session', 'similar', '--seeds', 'A']
    monkeypatch.setattr(sys, 'argv', base + ['--dry-run'])
    cli.main()
    assert not (tmp_path / 'data').exists()
    out = tmp_path / 'data' / 'tg_hashtag_pool'
    out.mkdir(parents=True)
    (out / 'similar_state.json').write_text(json.dumps({'date': '', 'resolves': 0, 'done': {},
        'flood_until': (datetime.now(UTC) + timedelta(hours=1)).isoformat()}))
    monkeypatch.setattr(sys, 'argv', base)
    cli.main()
    assert 'STOP: FloodWait until' in capsys.readouterr().out


def test_similar_refuses_bot_session(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['collector', '--root', str(tmp_path), '--session', 'jobbot.session',
                                     'similar', '--seeds', 'a', '--dry-run'])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_existing_lock_stops_before_client_or_state_load(tmp_path, monkeypatch, capsys):
    out = tmp_path / 'data' / 'tg_hashtag_pool'
    out.mkdir(parents=True)
    lock = out / 'similar.lock'
    lock.write_text('existing')
    def forbidden(*args, **kwargs):
        pytest.fail('must not load state or construct client')
    monkeypatch.setattr(cli, 'main_async', forbidden)
    monkeypatch.setattr(cli, 'load_similar_state', forbidden)
    monkeypatch.setattr(sys, 'argv', ['collector', '--root', str(tmp_path), '--session', 'second.session',
                                     'similar', '--seeds', 'a'])
    cli.main()
    assert capsys.readouterr().out.strip() == f'STOP: another similar run holds {lock} (remove it if stale)'
    assert lock.read_text() == 'existing'


def test_delay_crossing_midnight_charges_new_day(tmp_path, monkeypatch):
    args, state, path = prepare(tmp_path)
    before = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)
    class Clock(datetime):
        current = before
        @classmethod
        def now(cls, tz=None):
            return cls.current
    async def sleep(_):
        Clock.current = before + timedelta(seconds=2)
    monkeypatch.setattr(cli, 'datetime', Clock)
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    state['date'] = before.date().isoformat()
    client = FakeClient([channel('first'), channel('second')])
    asyncio.run(cli.run_similar(args, client, [('a', 'run', None), ('b', 'run', None)], state, path, io.StringIO()))
    saved = json.loads(path.read_text())
    assert client.calls == ['a', 'b']
    assert saved['date'] == '2026-01-02' and saved['resolves'] == 1


def test_report_write_failure_does_not_mark_done(tmp_path):
    args, state, path = prepare(tmp_path)
    class BrokenReport(io.StringIO):
        def write(self, value):
            raise RuntimeError('report failed')
    with pytest.raises(RuntimeError, match='report failed'):
        asyncio.run(cli.run_similar(args, FakeClient([channel('seed')]), [('a', 'run', None)],
                                    state, path, BrokenReport()))
    assert 'a' not in json.loads(path.read_text())['done']


def test_recommendations_flood_stops_and_reservation_is_saved(tmp_path):
    args, state, path = prepare(tmp_path)
    class FloodClient(FakeClient):
        async def __call__(self, request):
            raise FloodWaitError(request=request, capture=60)
    client = FloodClient([channel('seed')])
    report = io.StringIO()
    asyncio.run(cli.run_similar(args, client, [('a', 'run', None), ('b', 'run', None)], state, path, report))
    saved = json.loads(path.read_text())
    assert client.calls == ['a'] and saved['resolves'] == 1 and saved['flood_until']
    assert 'a' not in saved['done']
    assert [json.loads(line)['status'] for line in report.getvalue().splitlines()] == ['flood', 'skip']


def test_database_lock_retries_exhausted_stops(tmp_path, monkeypatch):
    import sqlite3
    args, state, path = prepare(tmp_path)
    class LockedDB:
        conn = SimpleNamespace(rollback=lambda: None, close=lambda: None)
        attempts = 0
        def insert_hashtag_catalog_channel(self, *args, **kwargs):
            self.attempts += 1
            raise sqlite3.OperationalError('database is locked')
    db = LockedDB()
    async def no_sleep(_):
        pass
    monkeypatch.setattr(cli, 'open_catalog', lambda _: db)
    monkeypatch.setattr(cli.asyncio, 'sleep', no_sleep)
    client = FakeClient([channel('seed'), channel('second')])
    asyncio.run(cli.run_similar(args, client, [('a', 'run', None), ('b', 'run', None)], state, path, io.StringIO()))
    saved = json.loads(path.read_text())
    assert db.attempts == 4 and client.calls == ['a']
    assert saved['resolves'] == 1 and 'a' not in saved['done']


def test_connection_error_stops_and_reservation_is_saved(tmp_path):
    args, state, path = prepare(tmp_path)
    client = FakeClient([ConnectionError('offline'), channel('second')])
    report = io.StringIO()
    asyncio.run(cli.run_similar(args, client, [('a', 'run', None), ('b', 'run', None)], state, path, report))
    saved = json.loads(path.read_text())
    assert client.calls == ['a'] and saved['resolves'] == 1 and 'a' not in saved['done']
    assert [json.loads(line)['status'] for line in report.getvalue().splitlines()] == ['error', 'skip']


def test_report_is_flushed_before_seed_output(tmp_path, monkeypatch):
    import builtins
    args, state, path = prepare(tmp_path)
    class ObservedReport(io.StringIO):
        flushed = False
        def flush(self):
            self.flushed = True
            super().flush()
    report = ObservedReport()
    observed = []
    original_print = builtins.print
    def check_print(*values, **kwargs):
        if values and str(values[0]).startswith('@a:'):
            assert report.flushed and json.loads(report.getvalue())['seed'] == 'a'
            observed.append(True)
        original_print(*values, **kwargs)
    monkeypatch.setattr(builtins, 'print', check_print)
    asyncio.run(cli.run_similar(args, FakeClient([channel('seed')]), [('a', 'run', None)], state, path, report))
    assert observed
