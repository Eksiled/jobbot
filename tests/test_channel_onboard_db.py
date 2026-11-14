from core.db import DB


def test_onboard_db(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    db.onboard_enqueue([('@Foo', 'push', 10), ('bar', 'pull', 5)])
    db.onboard_mark('foo', status='active', done_at='2026-01-01T12:00:00+00:00')
    db.onboard_enqueue([('FOO', 'pull', 1)])
    assert db.onboard_list(status='active')[0]['mode'] == 'push'
    assert db.onboard_next_queued()['username'] == 'bar'
    assert db.onboard_counts() == {('push', 'active'): 1, ('pull', 'queued'): 1}
    assert db.onboard_done_since('2026-01-01') == 1
    db.close()
    db = DB(tmp_path / 'db.sqlite')
    assert len(db.onboard_list()) == 2
    db.close()


def _label(db, username, kind='channel', purpose='vacancies', direction='hr',
           liveness='active_30d'):
    db.conn.execute('UPDATE channel_catalog SET kind=?, purpose=?, purpose_direction=?, liveness=? '
                    'WHERE username=?', (kind, purpose, direction, liveness, username))
    db.conn.commit()


def test_onboard_candidates_by_labels_not_tier(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        # Live HR chat with good labels but tier drop must be eligible (#153).
        db.upsert_catalog_channel('live_drop', tier='drop', quality_score=1)
        _label(db, 'live_drop', kind='chat', liveness='active_90d')
        db.upsert_catalog_channel('good', tier='keep', quality_score=2, spam_share=0.1)
        _label(db, 'good', direction='mixed')
        db.upsert_catalog_channel('no_tier', quality_score=0)
        _label(db, 'no_tier', direction='other')
        for name, fields in {'news': dict(purpose='news_content'), 'dead': dict(liveness='dead'),
                             'nodata': dict(liveness='no_data'), 'personal': dict(kind='personal'),
                             'bot': dict(kind='bot'), 'aggregator': dict(purpose='aggregator')}.items():
            db.upsert_catalog_channel(name, tier='shortlist', quality_score=9)
            _label(db, name, **fields)
        db.upsert_catalog_channel('unlabeled', tier='shortlist', quality_score=9)
        db.upsert_catalog_channel('spam', tier='shortlist', quality_score=9, spam_share=0.5)
        _label(db, 'spam')
        db.upsert_catalog_channel('rejected', tier='shortlist', quality_score=9, status='rejected')
        _label(db, 'rejected')
        assert [r['username'] for r in db.onboard_catalog_candidates(0.5)] == [
            'good', 'live_drop', 'no_tier']
    finally:
        db.close()


def test_sample_posts_migration_and_roundtrip(tmp_path):
    import json
    import sqlite3

    path = tmp_path / 'old.sqlite'
    db = DB(path)
    db.close()
    conn = sqlite3.connect(path)
    conn.execute('ALTER TABLE channel_catalog DROP COLUMN sample_posts')
    conn.commit()
    assert 'sample_posts' not in {r[1] for r in conn.execute('PRAGMA table_info(channel_catalog)')}
    conn.close()
    db = DB(path)
    try:
        assert 'sample_posts' in {r[1] for r in db.conn.execute('PRAGMA table_info(channel_catalog)')}
        db.upsert_catalog_channel('chan')
        assert db.set_catalog_samples({'@Chan': ['Ищем рекрутера', 'QA'], 'missing': ['x']}) == 1
        raw = db.conn.execute("SELECT sample_posts FROM channel_catalog").fetchone()[0]
        assert 'Ищем' in raw and json.loads(raw) == ['Ищем рекрутера', 'QA']
    finally:
        db.close()


def test_fresh_and_migrated_catalog_columns_match(tmp_path):
    import sqlite3

    fresh = DB(tmp_path / 'fresh.sqlite')
    fresh_cols = {r[1] for r in fresh.conn.execute('PRAGMA table_info(channel_catalog)')}
    fresh.close()
    assert 'sample_posts' in fresh_cols
    path = tmp_path / 'old.sqlite'
    DB(path).close()
    conn = sqlite3.connect(path)
    for column in ('sample_posts', 'kind', 'purpose', 'purpose_direction', 'liveness', 'labeled_at'):
        conn.execute(f'ALTER TABLE channel_catalog DROP COLUMN {column}')
    conn.commit()
    conn.close()
    old = DB(path)
    try:
        assert {r[1] for r in old.conn.execute('PRAGMA table_info(channel_catalog)')} == fresh_cols
    finally:
        old.close()


def test_onboard_migration_existing_database(tmp_path):
    path = tmp_path / 'old.sqlite'
    db = DB(path)
    db.conn.execute('DROP TABLE channel_onboard')
    db.conn.commit()
    db.close()
    db = DB(path)
    db.onboard_enqueue([('new', 'pull', 1)])
    assert db.onboard_next_queued()['username'] == 'new'
    assert db.conn.execute("SELECT name FROM sqlite_master WHERE name='ix_onboard_status_mode'").fetchone()
    db.close()


def test_existing_onboard_table_receives_settings_column(tmp_path):
    import sqlite3

    path = tmp_path / 'old.sqlite'
    conn = sqlite3.connect(path)
    conn.execute('''CREATE TABLE channel_onboard (
        username TEXT PRIMARY KEY, mode TEXT NOT NULL, status TEXT NOT NULL,
        was_member INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, last_error TEXT,
        peer_id INTEGER, access_hash INTEGER, last_msg_id INTEGER, quality_score REAL,
        queued_at TEXT, done_at TEXT, left_at TEXT)''')
    conn.execute("INSERT INTO channel_onboard(username, mode, status) VALUES ('a', 'push', 'active')")
    conn.commit()
    conn.close()
    db = DB(path)
    assert db.onboard_list()[0]['settings_ok'] == 0
    db.close()


def test_queued_order_prefers_joining_then_fewer_attempts(tmp_path):
    db = DB(tmp_path / 'order.sqlite')
    db.onboard_enqueue([('high', 'push', 100), ('low', 'push', 1), ('recover', 'push', 0)])
    db.onboard_mark('high', attempts=1)
    db.onboard_mark('recover', status='joining', attempts=50)
    assert db.onboard_next_queued()['username'] == 'recover'
    db.onboard_mark('recover', status='active')
    assert db.onboard_next_queued()['username'] == 'low'
    db.close()


def test_queued_order_prefers_push_at_equal_attempts(tmp_path):
    db = DB(tmp_path / 'order.sqlite')
    db.onboard_enqueue([('pull', 'pull', 100), ('push', 'push', 1)])
    assert db.onboard_next_queued()['username'] == 'push'
    assert db.onboard_next_queued(skip_push=True)['username'] == 'pull'
    db.close()


def test_original_first_schema_entry_is_tg_vacancies():
    from core.db import SCHEMA

    assert 'CREATE TABLE IF NOT EXISTS tg_vacancies' in SCHEMA[0]


# --- #153 второй заход: sample_posts грузим только для ранжирования предпросмотра ---

def test_catalog_columns_constant_matches_table_without_samples(tmp_path):
    from core.db import CATALOG_COLUMNS_NO_SAMPLES

    db = DB(tmp_path / 'db.sqlite')
    try:
        real = [r[1] for r in db.conn.execute('PRAGMA table_info(channel_catalog)')]
    finally:
        db.close()
    assert set(CATALOG_COLUMNS_NO_SAMPLES) == set(real) - {'sample_posts'}
    assert len(CATALOG_COLUMNS_NO_SAMPLES) == len(set(CATALOG_COLUMNS_NO_SAMPLES))


def test_catalog_readers_skip_sample_posts(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.upsert_catalog_channel('chan', quality_score=3)
        _label(db, 'chan')
        db.set_catalog_samples({'chan': ['Ищем рекрутера']})
        rows = db.get_catalog()
        assert rows and 'sample_posts' not in rows[0].keys() and rows[0]['username'] == 'chan'
        seen = []

        def select(rows):
            seen.extend(rows)
            return {}

        db.reject_catalog_channels(select)
        assert seen and 'sample_posts' not in seen[0]
        light = db.onboard_catalog_candidates(0.5, with_samples=False)
        assert [r['username'] for r in light] == ['chan'] and 'sample_posts' not in light[0].keys()
        full = db.onboard_catalog_candidates(0.5)
        assert full[0]['sample_posts'] == '["Ищем рекрутера"]'
        assert db.onboard_catalog_candidates(0.5, with_samples=True)[0]['sample_posts']
    finally:
        db.close()


def test_catalog_labeled_count(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        assert db.catalog_labeled_count() == 0
        for name in ('plain', 'labeled', 'gone'):
            db.upsert_catalog_channel(name)
        assert db.catalog_labeled_count() == 0
        _label(db, 'labeled')
        _label(db, 'gone')
        db.upsert_catalog_channel('gone', status='rejected')
        assert db.catalog_labeled_count() == 1
    finally:
        db.close()
