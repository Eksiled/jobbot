import sqlite3

import pytest

from core.db import DB
from core.scoring_v2_shadow import parse_v2_callback
from core.vacancy_key import norm_key
from part_linkedin import parse_linkedin_callback


def test_migration_and_transitions(tmp_path):
    path = tmp_path / 'old.sqlite'
    sqlite3.connect(path).close()
    db = DB(path)
    assert db.conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='ix_linkedin_status'").fetchone()
    assert db.linkedin_insert({'linkedin_id': '123', 'title': 'Role', 'company': 'Acme'}, 'matched')
    assert db.linkedin_set_status('123', ('matched',), 'deferred')
    assert not db.linkedin_set_status('123', ('matched',), 'declined')
    assert db.linkedin_set_status('123', ('deferred',), 'applied')
    assert db.funnel('0000', '9999')['applied_by']['linkedin'] == 1
    key = norm_key('Acme', 'Role')
    db.habr_insert({'habr_id': '1', 'norm_key': key}, 'deferred')
    assert db.habr_status_by_key(key) == 'deferred'
    db.close()


def test_callbacks():
    assert parse_linkedin_callback('lidefer:123') == ('lidefer', '123')
    assert parse_linkedin_callback('lidefer:123x') is None
    assert parse_linkedin_callback('lidefer:' + '1' * 21) is None
    assert parse_v2_callback('v2b:linkedin:123') == ('linkedin', '123')


def test_mark_stale_chunks_and_ignores_non_pending(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    for ident in range(501):
        db.linkedin_insert({'linkedin_id': str(ident)}, 'pending')
    db.linkedin_insert({'linkedin_id': 'other'}, 'matched')
    assert db.linkedin_mark_stale([*(str(i) for i in range(501)), 'other', 'missing']) == 501
    assert db.linkedin_get('other')['status'] == 'matched'
    assert db.linkedin_mark_stale(['0']) == 0
    db.close()


def test_mark_stale_rolls_back_if_second_chunk_fails(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    for ident in range(501):
        db.linkedin_insert({'linkedin_id': str(ident)}, 'pending')

    class FailingConnection:
        def __init__(self, conn):
            self.conn = conn
            self.updates = 0

        def execute(self, sql, *args):
            if sql.startswith('UPDATE linkedin_vacancies'):
                self.updates += 1
                if self.updates == 2:
                    raise sqlite3.OperationalError('second chunk failed')
            return self.conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr(db, 'conn', FailingConnection(db.conn))
    with pytest.raises(sqlite3.OperationalError, match='second chunk failed'):
        db.linkedin_mark_stale(str(i) for i in range(501))
    assert db.linkedin_count('stale') == 0
    assert db.linkedin_count('pending') == 501
    db.close()


def test_stale_excluded_from_matched_metrics_and_pending_order(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    for ident in ('1', '2', '3'):
        db.linkedin_insert({'linkedin_id': ident}, 'pending')
    db.conn.execute("UPDATE linkedin_vacancies SET created_at='2026-01-01T00:00:00+00:00'")
    db.conn.commit()
    assert [row['linkedin_id'] for row in db.linkedin_pending(3)] == ['3', '2', '1']
    assert db.linkedin_set_status('3', ('pending',), 'stale')
    assert db.funnel('0000', '9999')['linkedin']['matched'] == 0
    db.close()


def test_detail_salary_migrates_existing_linkedin_table(tmp_path):
    path = tmp_path / 'old.sqlite'
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE linkedin_vacancies (id INTEGER PRIMARY KEY, status TEXT)')
    conn.commit()
    conn.close()
    db = DB(path)
    columns = {row[1] for row in db.conn.execute('PRAGMA table_info(linkedin_vacancies)')}
    assert 'detail_salary' in columns
    db.close()
