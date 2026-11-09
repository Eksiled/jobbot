import sqlite3

from core.db import DB, utcnow_iso
from core.vacancy_key import norm_key


def test_habr_migrates_llm_errors_on_existing_table(tmp_path):
    path = tmp_path / 'old.sqlite'
    with sqlite3.connect(path) as conn:
        conn.execute('''CREATE TABLE habr_vacancies (
            id INTEGER PRIMARY KEY AUTOINCREMENT, habr_id TEXT NOT NULL UNIQUE,
            title TEXT, company TEXT, url TEXT, divisions TEXT, grade TEXT, salary TEXT,
            predicted_salary TEXT, skills TEXT, locations TEXT, remote INTEGER,
            published_at TEXT, norm_key TEXT, status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, match_scores TEXT, best_key TEXT,
            best_score INTEGER, analysis_info TEXT, delivered_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
        conn.execute("INSERT INTO habr_vacancies (habr_id, status, created_at, updated_at) "
                     "VALUES ('1', 'pending', '2026-01-01', '2026-01-01')")

    db = DB(path)
    columns = {row['name'] for row in db.conn.execute('PRAGMA table_info(habr_vacancies)')}
    assert 'llm_errors' in columns
    pending = db.habr_pending(10)
    assert len(pending) == 1
    assert pending[0]['habr_id'] == '1'
    assert pending[0]['llm_errors'] == 0
    db.close()


def test_habr_llm_error_cap_and_pending_order(tmp_path):
    db = DB(tmp_path / 'test.sqlite')
    for ident in ('1', '2', '3'):
        assert db.habr_insert({'habr_id': ident}, 'pending')
    assert db.habr_bump_llm_error('1', 2) == 'pending'
    assert [row['habr_id'] for row in db.habr_pending(10)] == ['2', '3', '1']
    assert db.habr_bump_llm_error('1', 2) == 'error'
    assert db.habr_bump_llm_error('1', 2) == 'error'
    assert db.habr_get('1')['llm_errors'] == 2
    assert db.habr_get('1')['attempts'] == 0
    assert [row['habr_id'] for row in db.habr_pending(10)] == ['2', '3']
    db.close()


def test_habr_db(tmp_path):
    db = DB(tmp_path / 'test.sqlite')
    fields = {'habr_id': '123', 'title': 'Role', 'company': 'Ёлка', 'url': 'https://x'}
    assert db.habr_insert(fields, 'pending')
    assert db.habr_count('pending') == 1
    assert db.habr_count('failed') == 0
    assert not db.habr_insert(fields, 'pending')
    assert db.habr_seen_ids(['123', '456']) == {'123'}
    assert db.habr_bump_attempt('123', 2) == 'pending'
    assert db.habr_bump_attempt('123', 2) == 'failed'
    assert not db.habr_set_status('123', ('pending',), 'matched')
    assert db.habr_set_status('123', ('failed',), 'matched')
    assert len(db.habr_undelivered(10)) == 1
    db.habr_mark_delivered('123')
    assert not db.habr_undelivered(10)
    db.conn.execute('INSERT INTO hh_applications(vacancy_id,title,company,status,created_at) VALUES (?,?,?,?,?)', ('1', 'Role', 'елка', 'sent', utcnow_iso()))
    db.conn.commit()
    assert db.hh_status_by_key(norm_key('Ёлка', 'role')) == 'sent'
    db.conn.execute('INSERT INTO hh_applications(vacancy_id,title,company,status,created_at) VALUES (?,?,?,?,?)', ('2', 'Role', 'елка', 'deferred', utcnow_iso()))
    db.conn.commit()
    assert db.hh_status_by_key(norm_key('Ёлка', 'role')) == 'deferred'
    assert db.hh_status_by_key('') is None
    assert db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='ix_habr_status'").fetchone()
    db.close()
