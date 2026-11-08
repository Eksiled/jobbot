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
    db.upsert_catalog_channel('a', tier='keep', quality_score=2, spam_share=None)
    db.upsert_catalog_channel('b', tier='shortlist', quality_score=3, spam_share=0.5)
    db.upsert_catalog_channel('c', tier='drop', quality_score=4)
    assert [r['username'] for r in db.onboard_catalog_candidates(0.5)] == ['a']
    db.close()
    db = DB(tmp_path / 'db.sqlite')
    assert len(db.onboard_list()) == 2
    db.close()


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
