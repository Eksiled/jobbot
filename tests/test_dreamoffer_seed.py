import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageEntityTextUrl

from core.db import DB
from scripts import dreamoffer_seed as seed


def test_message_urls_and_record():
    url = 'https://t.me/sourcechan/1'
    msg = SimpleNamespace(id=7, date=datetime(2026, 1, 1, tzinfo=UTC),
                          message=f'Hello {url}, t.me/anotherchan/2',
                          entities=[MessageEntityTextUrl(offset=0, length=5, url=url)],
                          reply_markup=SimpleNamespace(rows=[SimpleNamespace(buttons=[
                              SimpleNamespace(url='https://telegram.me/buttonchan/3'),
                              SimpleNamespace(), SimpleNamespace(url=url)])]))
    assert seed.message_urls(msg) == [url, 't.me/anotherchan/2',
                                      'https://telegram.me/buttonchan/3']
    assert seed.post_record(msg) == {'id': 7, 'date': '2026-01-01T00:00:00+00:00',
                                     'text': msg.message, 'urls': seed.message_urls(msg)}
    assert seed.post_record(SimpleNamespace(message='', reply_markup=None)) is None
    msg.message = ''
    msg.reply_markup = None
    assert seed.message_urls(msg) == [url]


@pytest.mark.parametrize(('text', 'expected'), [
    ('xhttps://t.me/sourcechan/12', []),
    ('(https://t.me/sourcechan/12)', ['https://t.me/sourcechan/12']),
    ('see https://t.me/sourcechan/12.', ['https://t.me/sourcechan/12']),
])
def test_message_urls_left_boundary(text, expected):
    assert seed.message_urls(SimpleNamespace(message=text)) == expected


def test_aggregate_handles_invalid_field_types():
    records = [{'text': None, 'urls': None},
               {'text': 123, 'urls': ['t.me/sourcechan/12']},
               {'text': '#qa', 'urls': 't.me/sourcechan/13'}]
    report = seed.aggregate(records, 'aggregator', None)
    assert report['totals']['posts'] == 3
    assert report['totals']['links_total'] == 1
    assert report['channels'][0]['categories'] == {}


def test_extract_skips_malformed_records(tmp_path, capsys):
    path = tmp_path / 'posts.jsonl'
    path.write_text(
        'bad json\nnull\n{"urls": null}\n'
        '{"text": null, "urls": ["https://t.me/sourcechan/12"]}\n',
        encoding='utf-8',
    )
    seed.main(['--root', str(tmp_path), 'extract', str(path)])
    assert 'WARN: skipped 2 malformed JSONL records' in capsys.readouterr().out
    reports = list((tmp_path / 'data' / 'dreamoffer_seed').glob('report_*.json'))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text(encoding='utf-8'))
    assert report['totals']['posts'] == 2
    assert report['totals']['links_total'] == 1
    assert report['channels'][0]['username'] == 'sourcechan'
    assert report['channels'][0]['categories'] == {}


@pytest.mark.parametrize('url', [
    't.me/QaJobOffer/2248', 'https://t.me/QaJobOffer/2248',
    'http://www.telegram.me/QaJobOffer/2248?single=1', 'telegram.me/s/QaJobOffer/2248',
    'https://www.t.me/s/QaJobOffer/2248',
])
def test_parse_valid(url):
    assert seed.parse_channel(url, 'jobs_in_it_remoute') == 'qajoboffer'


@pytest.mark.parametrize('url', [
    't.me/jobs_in_it_remoute/123', 't.me/JOBS_IN_IT_REMOUTE/123',
    't.me/joinchat/123', 't.me/+invite/123', 't.me/c/123/45',
    't.me/s/123', 't.me/SomeBot/123', 't.me/share/123', 't.me/addstickers/123',
    't.me/proxy/123', 't.me/iv/123', 't.me/addlist/123', 't.me/boost/123',
    't.me/qajoboffer', 't.me/qajoboffer/abc', 'https://getmatch.ru/qajoboffer/123',
    'https://hireway.ru/qajoboffer/123', 'https://t.me.evil.com/qajoboffer/123',
    't.me/short/extra/123', 't.me/abc/123', 't.me/1invalid/123',
    't.me/invalid_/123', 't.me/invalid-name/123', 't.me/' + 'a' * 33 + '/123',
])
def test_parse_exclusions(url):
    assert seed.parse_channel(url, 'jobs_in_it_remoute') is None


def test_aggregate_categories_and_unknown_catalog():
    records = [{'text': '#QA #Python', 'urls': [f't.me/channelone/{n}', 'https://getmatch.ru/x']}
               for n in range(1, 5)]
    records.append({'text': '#python', 'urls': ['telegram.me/channeltwo/7']})
    assert seed.post_category('No tags') is None
    assert seed.post_category('#QA #Python') == 'qa'
    report = seed.aggregate(records, 'aggregator', {'CHANNELONE'})
    assert report['totals'] == {'posts': 5, 'links_total': 9, 'tg_source_links': 5,
                                'unique_channels': 2, 'new_channels': 1}
    first, second = report['channels']
    assert first['username'] == 'channelone' and first['hits'] == 4
    assert len(first['examples']) == 3 and first['categories'] == {'qa': 4}
    assert first['in_catalog'] is True and second['in_catalog'] is False
    unknown = seed.aggregate(records, 'aggregator', None)
    assert unknown['totals']['new_channels'] is None
    assert all(row['in_catalog'] is None for row in unknown['channels'])


def test_parse_args_limits():
    assert seed.parse_args(['read']).limit == 500
    assert seed.parse_args(['read', '--limit', '2000']).limit == 2000
    for value in ('0', '2001'):
        with pytest.raises(SystemExit):
            seed.parse_args(['read', '--limit', value])
    with pytest.raises(SystemExit):
        seed.parse_args(['read', '--channel', '@username'])


def test_insert_dry_run_and_yes(tmp_path):
    path = tmp_path / 'db.sqlite'
    db = DB(path)
    db.insert_hashtag_catalog_channel('existingchan', source='original')
    db.conn.close()
    report = {'channels': [
        {'username': 'existingchan', 'hits': 5, 'in_catalog': False, 'categories': {}},
        {'username': 'newchannel', 'hits': 3, 'in_catalog': False, 'categories': {'qa': 3}},
        {'username': 'lowchannel', 'hits': 1, 'in_catalog': False, 'categories': {}},
        {'username': 'unknownchan', 'hits': 9, 'in_catalog': None, 'categories': {}},
        {'username': 'knownchannel', 'hits': 9, 'in_catalog': True, 'categories': {}},
    ]}
    report_path = tmp_path / 'report.json'
    report_path.write_text(json.dumps(report), encoding='utf-8')
    args = ['--root', str(tmp_path), 'insert', str(report_path), '--db', str(path),
            '--min-hits', '2']
    seed.main(args)
    assert seed.catalog_names(path) == {'existingchan'}
    seed.main([*args, '--yes'])
    db = seed.open_catalog(path)
    try:
        rows = db.conn.execute('SELECT username, source, category FROM channel_catalog').fetchall()
    finally:
        db.conn.close()
    assert sorted(rows) == [('existingchan', 'original', None), ('newchannel', 'dreamoffer', 'qa')]


def test_insert_unavailable_catalog_aborts(tmp_path):
    report = tmp_path / 'report.json'
    report.write_text(json.dumps({'channels': [{'username': 'newchannel', 'hits': 5,
                                               'in_catalog': False}]}), encoding='utf-8')
    missing = tmp_path / 'missing.sqlite'
    with pytest.raises(SystemExit):
        seed.main(['--root', str(tmp_path), 'insert', str(report), '--min-hits', '1',
                   '--db', str(missing), '--yes'])
    assert not missing.exists()


def test_read_flood_saves_partial_and_disconnects(tmp_path, monkeypatch):
    import asyncio

    from telethon.errors import FloodWaitError

    class Client:
        disconnected = False

        async def _call(self, *args, **kwargs):
            return None

        async def get_entity(self, channel):
            assert channel == 'jobs_in_it_remoute'
            return channel

        async def iter_messages(self, entity, limit):
            assert limit == 500
            yield SimpleNamespace(id=1, date=None, message='t.me/sourcechan/12')
            raise FloodWaitError(request=None, capture=37)

        async def disconnect(self):
            self.disconnected = True

    client = Client()

    async def client_factory(session):
        return client

    async def no_sleep(delay):
        pass

    monkeypatch.setattr(seed, '_client', client_factory)
    monkeypatch.setattr(seed.asyncio, 'sleep', no_sleep)
    args = seed.parse_args(['--root', str(tmp_path), 'read'])
    asyncio.run(seed.read_posts(args))
    out = tmp_path / 'data' / 'dreamoffer_seed'
    posts = list(out.glob('posts_*.jsonl'))
    summary = list(out.glob('summary_*.json'))
    assert len(posts) == len(summary) == 1
    assert json.loads(posts[0].read_text(encoding='utf-8'))['id'] == 1
    assert json.loads(summary[0].read_text(encoding='utf-8'))['flood_wait_seconds'] == 37
    assert client.disconnected


def test_locked_insert_retries_then_stops(monkeypatch):
    import sqlite3

    class LockedDB:
        def __init__(self):
            self.conn = self
            self.calls = 0
            self.rollbacks = 0

        def insert_hashtag_catalog_channel(self, username, **fields):
            self.calls += 1
            raise sqlite3.OperationalError('database is locked')

        def rollback(self):
            self.rollbacks += 1

    waits = []
    monkeypatch.setattr(seed.time, 'sleep', waits.append)
    db = LockedDB()
    assert seed.insert_candidate(db, {'username': 'sourcechan'}) == 'locked'
    assert db.calls == db.rollbacks == 4
    assert len(waits) == 3 and all(2 <= delay <= 5 for delay in waits)
