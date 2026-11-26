from datetime import UTC, datetime, timedelta

from core.db import DB


def test_board_schema_and_transitions(tmp_path):
    db = DB(tmp_path / 'test.sqlite')
    db._migrate()
    db._migrate()
    assert db.ats_insert({'source': 'jobicy', 'ext_id': '1', 'norm_key': 'key'}, 'pending')
    assert not db.ats_insert({'source': 'jobicy', 'ext_id': '1'}, 'pending')
    assert db.ats_insert({'source': 'himalayas', 'ext_id': '1', 'norm_key': 'key'}, 'pending')
    one, two = db.ats_pending(10)
    assert db.ats_seen_ids('jobicy', ['1', '2']) == {'1'}
    db.ats_save_score(one['id'], 'matched', '{}', 'a', 90)
    assert db.ats_set_status(one['id'], ('matched',), 'deferred')
    assert not db.ats_set_status(one['id'], ('matched',), 'declined')
    db.ats_save_score(one['id'], 'below', '{}', 'a', 1)
    assert db.ats_get(one['id'])['status'] == 'deferred'
    db.ats_save_score(two['id'], 'matched', '{}', 'a', 90)
    db.ats_mark_delivered(two['id'])
    now = datetime.now(UTC)
    assert len(db.ats_delivered_peers('key', one['id'], (now - timedelta(days=1)).isoformat())) == 1
    assert db.ats_insert({'source': 'jobicy', 'ext_id': '2', 'norm_key': 'key'}, 'matched')
    third = db.conn.execute("SELECT id FROM board_vacancies WHERE ext_id='2'").fetchone()
    db.ats_mark_delivered(third['id'])
    assert len(db.ats_delivered_peers('key', one['id'], (now - timedelta(days=1)).isoformat())) == 2
    assert not db.ats_delivered_peers('key', one['id'], (now + timedelta(days=1)).isoformat())
    assert db.ats_delivered_peers('', one['id'], (now - timedelta(days=1)).isoformat()) == []
    assert db.ats_set_status(one['id'], ('deferred',), 'filtered', reason='format')
    assert db.ats_set_status(one['id'], ('filtered',), 'declined')
    assert db.ats_get(one['id'])['reason'] == 'format'
    assert {row['name'] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")} >= {'ix_board_status', 'ix_board_norm_key'}
    db.close()
