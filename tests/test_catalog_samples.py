import json
import sqlite3
from contextlib import closing
from pathlib import Path

import scripts.catalog_samples as samples_script
from core.catalog_labels import sample_posts, select_samples
from core.db import DB


def test_sample_posts_newest_distinct_without_links():
    posts = [{'id': 1, 'date': 10, 'text': 'Old post', 'links': [{'url': 'https://jobs.example'}]},
             {'id': 2, 'date': 30, 'text': 'New  post'},
             {'id': 3, 'date': 20, 'text': 'new post'},
             {'id': 4, 'date': 25, 'text': 'x' * 700},
             {'id': 5, 'date': 40, 'text': '  '}]
    pool = {'posts': posts, 'texts': ['Old post', 'fallback text']}
    result = sample_posts(pool)
    assert result == ['New  post', 'x' * 500, 'Old post', 'fallback text']
    assert all('Links:' not in text for text in result)
    assert sample_posts(pool, limit=2) == ['New  post', 'x' * 500]
    assert sample_posts(pool, max_chars=3)[1] == 'xxx'
    assert sample_posts(pool, limit=0) == [] and sample_posts({}) == []
    assert sample_posts({'posts': list(reversed(posts)), 'texts': pool['texts']}) == result
    # The shared helper keeps select_samples behaviour (links line, fallback texts).
    assert select_samples(pool)[2] == 'Old post\nLinks: jobs.example'
    assert select_samples(pool)[3] == 'fallback text'


def _pool_line(username, post_id, text, date):
    return json.dumps({'id': post_id, 'link': f't.me/{username}/{post_id}', 'text': text,
                       'date': date, 'links': []}, ensure_ascii=False)


def _setup(tmp_path):
    db_path = tmp_path / 'data' / 'db.sqlite'
    db = DB(db_path)
    for name in ('alpha_jobs', 'beta_jobs', 'silent_one', 'gone_one'):
        db.upsert_catalog_channel(name)
    db.upsert_catalog_channel('gone_one', status='rejected')
    db.close()
    first = tmp_path / 'pool_a.jsonl'
    first.write_text('\n'.join([_pool_line('alpha_jobs', 1, 'Ищем QA', 100),
                                _pool_line('gone_one', 2, 'spam', 100)]), encoding='utf-8')
    second = tmp_path / 'pool_b.jsonl'
    second.write_text(_pool_line('beta_jobs', 3, 'Recruiter wanted', 200), encoding='utf-8')
    return db_path, [str(first), str(second)]


def test_script_dry_run_writes_nothing(tmp_path, capsys):
    db_path, pools = _setup(tmp_path)
    before = db_path.read_bytes()
    assert samples_script.main(['--db', str(db_path), '--pools', pools[0], '--pools', pools[1]]) == 0
    assert db_path.read_bytes() == before
    assert 'Dry run: catalog rows: 3; with samples: 2; without samples: 1' in capsys.readouterr().out
    assert not (db_path.parent / 'backups').exists()


def test_script_apply_backs_up_and_stores(tmp_path, capsys):
    db_path, pools = _setup(tmp_path)
    assert samples_script.main(['--db', str(db_path), '--pools', pools[0], '--pools', pools[1],
                                '--apply']) == 0
    assert 'updated: 2' in capsys.readouterr().out
    backups = list((db_path.parent / 'backups').glob('db.sqlite.*.pre_catalog_samples'))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as conn:
        assert conn.execute('SELECT COUNT(*) FROM channel_catalog '
                            'WHERE sample_posts IS NOT NULL').fetchone()[0] == 0
    db = DB(db_path)
    try:
        rows = {r['username']: r['sample_posts'] for r in
                db.conn.execute('SELECT username, sample_posts FROM channel_catalog')}
    finally:
        db.close()
    assert json.loads(rows['alpha_jobs']) == ['Ищем QA']
    assert json.loads(rows['beta_jobs']) == ['Recruiter wanted']
    assert rows['silent_one'] is None and rows['gone_one'] is None


def test_script_backup_failure_writes_nothing(tmp_path, monkeypatch):
    db_path, pools = _setup(tmp_path)

    def fail(path):
        raise OSError('disk full')

    monkeypatch.setattr(samples_script, '_backup', fail)
    assert samples_script.main(['--db', str(db_path), '--pools', pools[0], '--apply']) == 2
    db = DB(db_path)
    try:
        assert db.conn.execute('SELECT COUNT(*) FROM channel_catalog '
                               'WHERE sample_posts IS NOT NULL').fetchone()[0] == 0
    finally:
        db.close()


def test_default_pools_cover_all_post_folders():
    from scripts.catalog_build import ALL_POOL_GLOBS, POOL_GLOB

    assert ALL_POOL_GLOBS[0] == POOL_GLOB
    folders = {Path(pattern).parent.name for pattern in ALL_POOL_GLOBS}
    assert folders == {'tgstat_pool', 'tg_hashtag_pool', 'hr_chats_probe'}
    assert all(pattern.endswith('*.jsonl') for pattern in ALL_POOL_GLOBS)


def test_script_default_reads_three_pool_folders(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / 'data' / 'db.sqlite'
    db = DB(db_path)
    for name in ('tgstat_one', 'hashtag_one', 'hrchat_one', 'silent_one'):
        db.upsert_catalog_channel(name)
    db.close()
    tgstat, hashtag, hrchats = (tmp_path / 'tgstat_pool', tmp_path / 'tg_hashtag_pool',
                                tmp_path / 'hr_chats_probe')
    tgstat.mkdir()
    hashtag.mkdir()
    (tgstat / 'q.jsonl').write_text(_pool_line('tgstat_one', 1, 'TGStat post', 100), encoding='utf-8')
    (hashtag / 'qa_pages_1.jsonl').write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in [
        {'channel_id': 1, 'username': 'hashtag_one', 'title': 'T', 'msg_id': 7,
         'date': '2026-11-08T05:16:10+00:00', 'views': 5, 'text': 'Hashtag post'},
        {'channel_id': 2, 'username': 'tgstat_one', 'msg_id': 1,
         'date': '2026-11-09T05:16:10+00:00', 'text': 'Same id, other channel'},
        {'seed': 'x', 'status': 'ok', 'channels': []}]), encoding='utf-8')
    # hr_chats_probe has no folder at all: simply no files, no error.
    monkeypatch.setattr(samples_script, 'ALL_POOL_GLOBS',
                        tuple(str(folder / '*.jsonl') for folder in (tgstat, hashtag, hrchats)))
    # Two applies within one second would collide on the timestamped backup name.
    monkeypatch.setattr(samples_script, '_backup', lambda path: Path(path))
    assert samples_script.main(['--db', str(db_path), '--apply']) == 0
    assert 'updated: 2' in capsys.readouterr().out
    hrchats.mkdir()
    (hrchats / 'messages_x.jsonl').write_text(json.dumps(
        {'chat': 'HRChat_One', 'id': 5, 'date': '2026-11-10T09:00:00+00:00', 'text': 'Chat post',
         'sender_id': 1, 'sender_username': 'u', 'hidden_urls': ['https://jobs.example']},
        ensure_ascii=False), encoding='utf-8')
    assert samples_script.main(['--db', str(db_path), '--apply']) == 0
    assert 'updated: 3' in capsys.readouterr().out
    db = DB(db_path)
    try:
        rows = {r['username']: r['sample_posts'] for r in
                db.conn.execute('SELECT username, sample_posts FROM channel_catalog')}
    finally:
        db.close()
    # Telegram message ids are per channel: the same id in another channel is a different post.
    assert json.loads(rows['tgstat_one']) == ['Same id, other channel', 'TGStat post']
    assert json.loads(rows['hashtag_one']) == ['Hashtag post']
    assert json.loads(rows['hrchat_one']) == ['Chat post']
    assert rows['silent_one'] is None


def test_collect_from_pools_bad_telegram_date_skipped(tmp_path, caplog):
    from scripts.catalog_build import collect_from_pools

    pool = tmp_path / 'p.jsonl'
    pool.write_text('\n'.join(json.dumps(row) for row in [
        {'username': 'chan_one', 'msg_id': 1, 'date': 'not a date', 'text': 'bad'},
        {'chat': 'chan_one', 'id': 2, 'date': None, 'text': 'no date'}]), encoding='utf-8')
    with caplog.at_level('WARNING'):
        result = collect_from_pools(str(pool))
    assert [post['text'] for post in result['chan_one']['posts']] == ['no date']
    assert 'p.jsonl:1' in caplog.text
