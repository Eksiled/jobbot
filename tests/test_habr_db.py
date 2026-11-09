from core.db import DB, utcnow_iso
from core.vacancy_key import norm_key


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
