import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest

import scripts.catalog_labels as catalog_script
from core.catalog_labels import (
    KINDS,
    PURPOSES,
    build_prompt,
    liveness,
    parse_labels,
    resolve_kind,
    select_samples,
    summarize,
)
from core.db import DB
from core.direction import DIRECTIONS
from scripts.catalog_labels import main


def test_liveness_boundaries_and_missing_data():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    ts = lambda days: int((now - timedelta(days=days)).timestamp())  # noqa: E731
    assert liveness([ts(30)], None, now=now) == 'active_30d'
    assert liveness([ts(90)], None, now=now) == 'active_90d'
    assert liveness([ts(91)], None, now=now) == 'dead'
    assert liveness([ts(-1)], None, now=now) == 'active_30d'
    assert liveness([], None, now=now) == 'no_data'
    assert liveness([], 'invalid', now=now) == 'no_data'
    assert liveness([ts(1)], '2020-01-01 00:00:00', now=now) == 'active_30d'


def test_parse_resolve_and_summary():
    assert parse_labels('text {"kind":" CHANNEL ","purpose":"vacancies",'
                        '"direction":" HR "}') == {
                            'kind': 'channel', 'purpose': 'vacancies', 'direction': 'hr'}
    assert parse_labels('garbage') is None
    assert parse_labels('{"kind":"unavailable","purpose":"other"}') is None
    assert parse_labels('{"kind":"unknown","purpose":"other"}') is None
    assert parse_labels('{"kind":"chat","purpose":"unknown"}') is None
    assert parse_labels('{"kind":"chat","purpose":"news_content",'
                        '"direction":"invalid"}')['direction'] is None
    assert resolve_kind('channel', 'chat', 'examplebot') == 'chat'
    assert resolve_kind('channel', None, 'jobsrobot') == 'channel'
    assert resolve_kind('personal', 'channel', 'example') == 'personal'
    rows = [{'kind': 'personal', 'purpose': 'vacancies', 'purpose_direction': 'hr',
             'liveness': 'dead'},
            {'kind': 'channel', 'purpose': 'vacancies', 'purpose_direction': 'hr',
             'liveness': 'active_30d'}]
    assert summarize(rows)['purpose_direction'] == {'hr': 2}
    rows.append({'kind': None, 'purpose': None, 'liveness': 'dead'})
    rows.append({'kind': 'personal', 'purpose': 'ads_spam', 'liveness': 'no_data'})
    rows.extend({'kind': 'channel', 'purpose': purpose, 'liveness': 'active_30d'}
                for purpose in ('news_content', 'other'))
    summary = summarize(rows)
    assert summary['junk_criteria'] == {'ads_spam': 1, 'news_content': 1, 'other': 1,
                                        'personal': 2, 'dead': 2, 'no_data': 1,
                                        'unclassified': 1}
    assert all(value == 0 for value in summarize([])['junk_criteria'].values())
    assert not {'junk', 'junk_share', 'junk_share_classified'} & summary.keys()


def test_make_llm_disables_sdk_retries(monkeypatch):
    class Client:
        def with_options(self, **kwargs):
            assert kwargs == {'max_retries': 0}
            return 'configured client'

    class LLM:
        def __init__(self, **kwargs):
            self.client = Client()

        def set_private_values(self, values):
            pass

    monkeypatch.setattr(catalog_script, 'Settings', lambda: type('Settings', (), {'deepseek_api_key': 'key'})())
    monkeypatch.setattr(catalog_script, 'load_app', lambda: type('App', (), {'profile': None, 'profiles': {}})())
    monkeypatch.setattr(catalog_script, 'private_values', lambda profiles: [])
    monkeypatch.setattr(catalog_script, 'TextGen', LLM)
    assert catalog_script.make_llm().client == 'configured client'


def test_prompt_limits_posts():
    posts = [f'unique{i} ' + 'x' * 600 for i in range(8)]
    prompt = build_prompt('example', 'title', None, posts)
    assert 'unique5' in prompt and 'unique6' not in prompt
    assert 'x' * 600 in prompt
    assert 'Peer type: unknown' in prompt


def test_prompt_separates_field_vocabularies():
    prompt = build_prompt('example', None, None, [])
    assert f'"kind" must be exactly one of: {", ".join(KINDS[:-1])}.' in prompt
    assert f'"purpose" must be exactly one of: {", ".join(PURPOSES)}.' in prompt
    assert f'"direction" must be exactly one of: {", ".join(DIRECTIONS)}, or null.' in prompt
    assert 'unavailable' not in prompt
    direction_only = [d for d in DIRECTIONS if d not in PURPOSES]
    assert 'other' not in direction_only
    assert (f'These values are valid ONLY for "direction", never for "purpose": '
            f'{", ".join(direction_only)}.') in prompt
    if 'mixed' in DIRECTIONS:
        assert 'purpose=vacancies (or aggregator) and direction=mixed' in prompt


def test_parse_rejects_direction_value_as_purpose():
    assert parse_labels('{"kind": "channel", "purpose": "mixed", "direction": "mixed"}') is None
    assert parse_labels('{"kind":"chat","purpose":"vacancies","direction":"mixed"}') == {
        'kind': 'chat', 'purpose': 'vacancies', 'direction': 'mixed'}


def test_select_samples_freshest_distinct_and_hosts():
    posts = [{'text': f'post {i}', 'date': i} for i in range(8)]
    posts += [{'text': ' POST   7 ', 'date': 9,
               'links': [{'url': 'https://example.com/job'},
                         {'url': 'https://example.com/other'},
                         {'url': 'https://t.me/contact/42'}, {'url': '/relative'}],
               'buttons': [{'url': 'https://jobs.example.org/1'}]},
              {'text': 'undated', 'date': None}]
    samples = select_samples({'posts': posts, 'texts': ['old fallback']})
    assert samples == [' POST   7 \nLinks: example.com, t.me/contact, jobs.example.org',
                       'post 6', 'post 5', 'post 4', 'post 3', 'post 2']


def test_select_samples_fallback_and_long_text_links():
    assert select_samples({'posts': [{'text': ' ', 'date': 1}],
                           'texts': ['First', ' first ', 'Second']}) == ['First', 'Second']
    assert select_samples({}) == []
    sample = select_samples({'posts': [{'text': 'x' * 700, 'date': 1,
                                        'buttons': [{'url': 'https://t.me/@recruiter'}]}]})
    prompt = build_prompt('example', None, None, sample)
    assert 'x' * 501 not in prompt
    assert 'x' * 500 + '\nLinks: t.me/@recruiter' in prompt


def test_select_samples_odd_shapes_and_fill_up():
    pool = {'posts': [None, {'text': None}, {'text': 42},
                      {'text': 'Preview', 'date': 2, 'links': None, 'buttons': None},
                      {'text': 'Another', 'date': 1,
                       'links': [None, 'bad', {'url': None}, {'url': 42},
                                 {'url': 'https://example.com/job'}]}],
            'texts': [None, 42, ' preview ', 'Fallback', ' fallback ', 'Last']}
    assert select_samples(pool, limit=4) == [
        'Preview', 'Another\nLinks: example.com', 'Fallback', 'Last']
    assert select_samples({'texts': [None, 1, 'x' * 600]}) == ['x' * 500]


def test_select_samples_stable_order_and_prompt():
    posts = [{'id': 'b', 'date': 10, 'text': 'Beta'},
             {'id': 'a', 'date': 10, 'text': 'Zeta'},
             {'id': 'a', 'date': 10, 'text': 'Alpha'},
             {'id': 'c', 'date': None, 'text': 'Undated'},
             {'id': 'd', 'date': 11, 'text': 'Fresh'}]
    samples = select_samples({'posts': posts})
    assert samples == ['Fresh', 'Alpha', 'Zeta', 'Beta', 'Undated']
    reverse_samples = select_samples({'posts': list(reversed(posts))})
    assert reverse_samples == samples
    assert build_prompt('x', None, None, reverse_samples) == build_prompt('x', None, None, samples)


def test_prompt_hard_bound_even_with_links_marker_in_text():
    post = 'start\nLinks: ' + 'x' * 1000
    samples = build_prompt('x', None, None, [post]).split('Posts:\n', 1)[1]
    assert samples == post[:800]


def test_script_with_texts_only_pool(tmp_path, monkeypatch, capsys):
    path, pool = make_data(tmp_path)
    monkeypatch.setattr(catalog_script, 'collect_from_pools',
                        lambda pattern: {'first': {'texts': ['A job opening']}})
    llm = FakeLLM()
    assert main(['--db', str(path), '--pools', str(pool), '--usernames', 'first'],
                llm_factory=lambda: llm) == 0
    totals = json.loads(capsys.readouterr().out)['totals']
    assert totals['no_posts'] == 0
    assert llm.calls == 1


class FakeLLM:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def _call(self, model, prompt, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError('failure')
        return '{"kind":"channel","purpose":"vacancies","direction":"hr"}'


def make_data(tmp_path):
    path = tmp_path / 'db.sqlite'
    db = DB(path)
    for name, status in [('first', 'candidate'), ('second', 'candidate'), ('reject', 'rejected')]:
        db.upsert_catalog_channel(name, title=name, status=status, tier='keep', direction='other')
    db.close()
    pool = tmp_path / 'pool.jsonl'
    pool.write_text('\n'.join(json.dumps({'id': name, 'link': f't.me/{name}/1',
                                         'text': 'A job opening',
                                         'date': int(datetime.now(UTC).timestamp())})
                              for name in ('first', 'second', 'reject')), encoding='utf-8')
    return path, pool


def test_script_dry_run_apply_backup_and_cache(tmp_path):
    path, pool = make_data(tmp_path)
    llm = FakeLLM()
    args = ['--db', str(path), '--pools', str(pool), '--workers', '1']
    with pytest.raises(SystemExit):
        main(args, llm_factory=lambda: llm)
    assert llm.calls == 0
    assert main(args + ['--limit', '1'], llm_factory=lambda: llm) == 0
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT count(*) FROM channel_catalog WHERE labeled_at IS NOT NULL').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM llm_cache').fetchone()[0] == 1
    cached_dry = FakeLLM()
    assert main(args + ['--limit', '1'], llm_factory=lambda: cached_dry) == 0
    assert cached_dry.calls == 0
    assert main(args + ['--apply'], llm_factory=lambda: llm) == 0
    assert list((tmp_path / 'backups').glob('*.pre_catalog_labels'))
    with sqlite3.connect(path) as conn:
        rows = conn.execute('SELECT username, status, tier, direction, kind, purpose FROM channel_catalog').fetchall()
    assert all(row[1:4] == (('rejected' if row[0] == 'reject' else 'candidate'), 'keep', 'other') for row in rows)
    assert all(row[4:] == ((None, None) if row[0] == 'reject' else ('channel', 'vacancies')) for row in rows)
    # A fresh backup name is needed for a second apply in the same second.
    for backup in (tmp_path / 'backups').iterdir():
        backup.unlink()
    cached = FakeLLM()
    assert main(args + ['--apply', '--llm-cap', '0'], llm_factory=lambda: cached) == 0
    assert cached.calls == 0


def test_partial_batch_is_flushed_after_failure(tmp_path, monkeypatch):
    path, pool = make_data(tmp_path)
    calls = iter([('ok', {'kind': 'channel', 'purpose': 'vacancies', 'direction': 'hr'}),
                  RuntimeError('unexpected failure')])

    def run(self, username, prompt):
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(catalog_script._Calls, 'run', run)
    monkeypatch.setattr(catalog_script, 'as_completed', lambda futures: iter(futures))
    args = ['--db', str(path), '--pools', str(pool), '--workers', '1', '--apply']
    with pytest.raises(RuntimeError, match='unexpected failure'):
        main(args, llm_factory=FakeLLM)
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT kind, purpose FROM channel_catalog WHERE username='first'").fetchone()
    assert row == ('channel', 'vacancies')


def test_flush_failure_preserves_original_exception(tmp_path, monkeypatch, caplog):
    path, pool = make_data(tmp_path)
    monkeypatch.setattr(catalog_script, 'as_completed', lambda futures: iter(futures))
    results = iter([('ok', {'kind': 'channel', 'purpose': 'vacancies', 'direction': 'hr'}),
                    RuntimeError('original failure')])

    def run(self, username, prompt):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    def fail_flush(self, labels):
        raise sqlite3.OperationalError('flush failure')

    monkeypatch.setattr(catalog_script._Calls, 'run', run)
    monkeypatch.setattr(DB, 'set_catalog_labels', fail_flush)
    args = ['--db', str(path), '--pools', str(pool), '--workers', '1', '--apply']
    with pytest.raises(RuntimeError, match='original failure'):
        main(args, llm_factory=FakeLLM)
    assert 'Cannot flush catalog labels' in caplog.text


def test_script_failure_and_cap(tmp_path, monkeypatch):
    path, pool = make_data(tmp_path)
    args = ['--db', str(path), '--pools', str(pool), '--workers', '1', '--apply']
    fake = FakeLLM(fail=True)
    assert main(args + ['--usernames', 'first'], llm_factory=lambda: fake) == 0
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT kind, purpose, liveness FROM channel_catalog WHERE username='first'").fetchone()
    assert row == (None, None, 'active_30d')
    for backup in (tmp_path / 'backups').iterdir():
        backup.unlink()
    fake = FakeLLM()
    assert main(args + ['--llm-cap', '1'], llm_factory=lambda: fake) == 0
    assert fake.calls == 1


def test_set_catalog_labels_without_verdict_preserves_existing_labels(tmp_path):
    path, _ = make_data(tmp_path)
    db = DB(path)
    db.set_catalog_labels([dict(username='first', kind='channel', purpose='vacancies',
                                purpose_direction='hr', liveness='dead')])
    assert db.set_catalog_labels([dict(username='first', kind=None, purpose=None,
                                       purpose_direction=None, liveness='active_30d')]) == 1
    row = db.conn.execute(
        "SELECT kind, purpose, purpose_direction, liveness, labeled_at "
        "FROM channel_catalog WHERE username='first'"
    ).fetchone()
    assert tuple(row[:4]) == ('channel', 'vacancies', 'hr', 'active_30d')
    assert row['labeled_at'] is not None
    db.close()


def test_failed_llm_preserves_existing_labels(tmp_path, monkeypatch):
    path, pool = make_data(tmp_path)
    db = DB(path)
    db.set_catalog_labels([dict(username='first', kind='channel', purpose='vacancies',
                                purpose_direction='hr', liveness='dead')])
    db.close()
    fake = FakeLLM(fail=True)
    args = ['--db', str(path), '--pools', str(pool), '--workers', '1', '--apply',
            '--usernames', 'first']
    assert main(args, llm_factory=lambda: fake) == 0
    assert fake.calls == 3
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT kind, purpose, purpose_direction, liveness "
                           "FROM channel_catalog WHERE username='first'").fetchone()
    assert row == ('channel', 'vacancies', 'hr', 'active_30d')


def test_cap_skips_are_counted_and_preserve_labels(tmp_path, capsys):
    path, pool = make_data(tmp_path)
    db = DB(path)
    db.set_catalog_labels([dict(username=name, kind='channel', purpose='vacancies',
                                purpose_direction='hr', liveness='dead')
                           for name in ('first', 'second')])
    db.close()
    fake = FakeLLM()
    args = ['--db', str(path), '--pools', str(pool), '--workers', '1', '--apply',
            '--llm-cap', '0']
    assert main(args, llm_factory=lambda: fake) == 0
    totals = json.loads(capsys.readouterr().out)['totals']
    assert totals['llm_skipped_cap'] == 2
    assert totals['cap_reached'] is True
    assert fake.calls == 0
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT kind, purpose, purpose_direction, liveness "
                            "FROM channel_catalog WHERE status='candidate'").fetchall()
    assert rows == [('channel', 'vacancies', 'hr', 'active_30d')] * 2


def test_migration_adds_columns_to_old_catalog(tmp_path):
    path = tmp_path / 'old.sqlite'
    db = DB(path)
    db.close()
    with sqlite3.connect(path) as conn:
        for column in ('kind', 'purpose', 'purpose_direction', 'liveness', 'labeled_at'):
            conn.execute(f'ALTER TABLE channel_catalog DROP COLUMN {column}')
    db = DB(path)
    columns = {row['name'] for row in db.conn.execute('PRAGMA table_info(channel_catalog)')}
    assert {'kind', 'purpose', 'purpose_direction', 'liveness', 'labeled_at'} <= columns
    db.close()


@pytest.mark.parametrize('kind', [None, 'channel'])
def test_no_data_preserves_known_liveness(tmp_path, kind):
    path, _ = make_data(tmp_path)
    db = DB(path)
    db.set_catalog_labels([dict(username='first', kind='channel', purpose='vacancies',
                                purpose_direction='hr', liveness='dead')])
    db.set_catalog_labels([dict(username=name, kind=kind, purpose='vacancies',
                                purpose_direction='hr', liveness='no_data')
                           for name in ('first', 'second')])
    rows = db.conn.execute("SELECT username, liveness FROM channel_catalog "
                           "WHERE username IN ('first', 'second') ORDER BY username").fetchall()
    assert [tuple(row) for row in rows] == [('first', 'dead'), ('second', 'no_data')]
    db.close()


def test_write_failure_stops_queued_calls_and_retries(tmp_path, monkeypatch):
    path, pool = make_data(tmp_path)
    db = DB(path)
    for i in range(60):
        db.upsert_catalog_channel(f'z{i:03}', status='candidate')
    db.close()
    started = threading.Event()
    real_calls = catalog_script._Calls
    state = {}

    class Calls(real_calls):
        def __init__(self, *args):
            super().__init__(*args)
            state['calls'] = self

    class BlockingLLM(FakeLLM):
        def _call(self, *args, **kwargs):
            self.calls += 1
            started.set()
            assert state['calls'].stop.wait(5)
            raise RuntimeError('request failed')

    def fail_write(self, labels):
        assert started.wait(5)
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(catalog_script, '_Calls', Calls)
    monkeypatch.setattr(DB, 'set_catalog_labels', fail_write)
    fake = BlockingLLM()
    args = ['--db', str(path), '--pools', str(pool), '--workers', '1', '--apply']
    with pytest.raises(sqlite3.OperationalError, match='database is locked'):
        main(args, llm_factory=lambda: fake)
    assert fake.calls == 1
