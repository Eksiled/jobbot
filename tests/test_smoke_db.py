from core.db import DB, content_hash


def test_recent_texts_use_publication_time_with_created_fallback(tmp_path):
    db = DB(tmp_path / 'publication.sqlite')
    try:
        old = db.add_tg_vacancy('old', 1, 'old post')
        recent = db.add_tg_vacancy('recent', 2, 'recent post')
        fallback = db.add_tg_vacancy('fallback', 3, 'undated post')
        db.conn.execute("UPDATE tg_vacancies SET published_at=?, created_at=? WHERE id=?",
                        ('2020-01-01', '2026-01-03', old))
        db.conn.execute("UPDATE tg_vacancies SET published_at=?, created_at=? WHERE id=?",
                        ('2026-01-02', '2020-01-01', recent))
        db.conn.execute("UPDATE tg_vacancies SET published_at=NULL, created_at=? WHERE id=?",
                        ('2026-01-03', fallback))
        db.conn.commit()
        assert db.tg_recent_texts_by_source('2026-01-01') == {
            'recent': [('2026-01-02', 'recent post')],
            'fallback': [('2026-01-03', 'undated post')],
        }
    finally:
        db.close()


def test_test_rows_are_excluded_and_cleaned_up(tmp_path):
    db = DB(tmp_path / 'smoke.sqlite')
    test_id = db.add_tg_vacancy('test', 1, 'test vacancy', relevance='relevant',
                                recruiter_contact='@test', apply_method='telegram',
                                status='digested', is_test=True)
    real_id = db.add_tg_vacancy('real', 2, 'real vacancy', relevance='relevant',
                                recruiter_contact='@real', apply_method='telegram',
                                status='digested')
    db.update_tg_vacancy(test_id, match_score=90)
    db.update_tg_vacancy(real_id, match_score=90)
    assert not db.tg_content_digested(content_hash('test vacancy'))
    assert db.tg_content_digested(content_hash('real vacancy'))
    assert [r['id'] for r in db.tg_reply_candidates()] == [real_id]
    assert [r['id'] for r in db.tg_pending_outreach()] == [real_id]
    assert [r['id'] for r in db.tg_outreach_autopilot_candidates(0)] == [real_id]
    assert db.tg_status_counts() == (1, 1)
    assert set(db.last_relevant_vacancies()) == {'real'}
    assert set(db.tg_recent_texts_by_source('2000')) == {'real'}
    assert db.tg_recent_texts_by_source('9999') == {}
    assert db.funnel('2000', '9999')['tg']['seen'] == 1
    db.tg_thread_upsert(10, 'test', test_id)
    assert db.delete_test_tg_vacancies() == 1
    assert db.get_tg_vacancy(test_id) is None
    assert db.get_tg_vacancy(real_id) is not None
    assert db.conn.execute('SELECT COUNT(*) FROM tg_threads').fetchone()[0] == 0
    db.close()


def test_test_column_and_index_are_migrated(tmp_path):
    path = tmp_path / 'old.sqlite'
    db = DB(path)
    db.conn.execute('DROP INDEX ix_tg_is_test')
    db.conn.execute('ALTER TABLE tg_vacancies DROP COLUMN is_test')
    db.conn.commit()
    db.close()
    db = DB(path)
    assert 'is_test' in {r['name'] for r in db.conn.execute('PRAGMA table_info(tg_vacancies)')}
    assert 'ix_tg_is_test' in {r['name'] for r in db.conn.execute('PRAGMA index_list(tg_vacancies)')}
    db.close()


def test_all_candidate_and_aggregate_queries_exclude_test_rows(tmp_path):
    db = DB(tmp_path / 'queries.sqlite')
    def insert(source, is_test):
        row = db.add_tg_vacancy(source, 1, 'recruiter ' + source, relevance='relevant',
                                recruiter_contact='@recruiter', apply_method='telegram',
                                status='digested', is_test=is_test)
        db.update_tg_vacancy(row, match_score=90, match_scores='{"p":{"score":90}}')
        return row
    real_id = insert('real', False)
    def snapshot():
        def rows(items):
            return [dict(item) for item in items]
        return [rows(db.tg_retry_candidates()), rows(db.tg_deferred()), rows(db.tg_reply_candidates()),
                rows(db.tg_pending_outreach()), rows(db.tg_without_contact()), rows(db.tg_no_contact_list()),
                rows(db.tg_outreach_autopilot_candidates(0, 10)), db.tg_status_counts(),
                db.letter_variant_stats(), db.funnel('0000', '9999'), db.no_reaction('9999'),
                db.no_reaction_items('9999'), db.daily_summary_counts('0000', '9999'),
                db.interviews_since('0000', '9999'), db.last_relevant_vacancies(), db.tg_channel_activity('test')]
    before = snapshot()
    test_id = insert('test', True)
    assert snapshot() == before
    for status in ('deferred', 'no_contact', 'pending'):
        db.update_tg_vacancy(real_id, outreach_status=status)
        before = snapshot()
        db.update_tg_vacancy(test_id, outreach_status=status, recruiter_contact=None)
        assert snapshot() == before
    db.update_tg_vacancy(test_id, status='new', relevance='error')
    assert all(row['id'] != test_id for row in db.tg_retry_candidates())
    db.close()


def test_test_posts_do_not_deduplicate_real_posts(tmp_path):
    db = DB(tmp_path / 'dedup.sqlite')
    text = 'Recruiter remote vacancy details ' * 30
    db.add_tg_vacancy('@source', 1, text, recruiter_contact='@recruiter',
                      status='digested', is_test=True)
    assert not db.tg_content_digested(content_hash(text))
    assert not db.tg_similar_digested('@source', '@recruiter', text)
    db.add_tg_vacancy('@source', 2, text, recruiter_contact='@recruiter', status='digested')
    assert db.tg_content_digested(content_hash(text))
    assert db.tg_similar_digested('@source', '@recruiter', text)
    db.close()
