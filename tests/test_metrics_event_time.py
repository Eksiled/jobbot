import pytest

from core.db import DB
from core.metrics import _fmt_funnel


@pytest.fixture
def db(tmp_path):
    database = DB(tmp_path / 'metrics.sqlite')
    yield database
    database.conn.close()


def test_sends_use_event_time_and_exclude_test_tg(db):
    db.add_hh('bot', 'job', '', '', status='sent')
    db.add_hh('manual', 'job', '', '', status='sent')
    db.conn.execute("UPDATE hh_applications SET created_at='2026-01-05', sent_at='2026-01-10T12:00', "
                    "applied_by=CASE vacancy_id WHEN 'bot' THEN 'bot' ELSE 'manual' END")
    for i in range(2):
        vid = db.add_tg_vacancy('@channel', i, 'job')
        db.conn.execute("UPDATE tg_vacancies SET created_at='2026-01-06', outreach_status='sent', "
                        "outreach_sent_at='2026-01-10T12:00', outreach_by='manual', is_test=? WHERE id=?", (i, vid))
    today = db.funnel('2026-01-10', '2026-01-11')
    assert today['hh']['sent'] == 2
    assert today['applied'] == 3
    assert (today['applied_by']['bot'], today['applied_by']['manual']) == (1, 1)
    assert (today['applied_by']['tg'], today['applied_by']['tg_manual']) == (1, 1)
    assert db.funnel('2026-01-05', '2026-01-06')['applied'] == 0
    assert db.funnel('2026-01-06', '2026-01-07')['applied'] == 0


def test_external_sources_count_discovery_and_application_separately(db):
    for source in ('habr', 'linkedin'):
        db.conn.execute(f"INSERT INTO {source}_vacancies ({source}_id, status, created_at, updated_at) "
                        "VALUES ('1', 'applied', '2026-01-07', '2026-01-10T12:00')")
    today = db.funnel('2026-01-10', '2026-01-11')
    old = db.funnel('2026-01-07', '2026-01-08')
    assert today['applied'] == 2
    for source in ('habr', 'linkedin'):
        assert today[source] == {'seen': 0, 'matched': 0, 'applied': 1}
        assert old[source] == {'seen': 1, 'matched': 1, 'applied': 0}
        assert old['shown'][source] == 1
    assert old['shown']['total'] == 2


def test_outcomes_and_invites_use_outcome_time(db):
    db.add_hh('1', 'job', '', '', status='sent')
    db.conn.execute("UPDATE hh_applications SET created_at='2026-01-01', sent_at='2026-01-01', "
                    "outcome='interview', outcome_at='2026-01-10T12:00' WHERE vacancy_id='1'")
    db.add_hh('2', 'job', '', '', status='sent')
    db.conn.execute("UPDATE hh_applications SET created_at='2026-01-01', outcome='invite_pending', "
                    "outcome_at='2026-01-10T12:00' WHERE vacancy_id='2'")
    vid = db.add_tg_vacancy('@channel', 1, 'job')
    db.conn.execute("UPDATE tg_vacancies SET created_at='2026-01-01', outcome='reply', "
                    "outcome_at='2026-01-10T12:00', is_test=1 WHERE id=?", (vid,))
    today = db.funnel('2026-01-10', '2026-01-11')
    old = db.funnel('2026-01-01', '2026-01-02')
    assert today['interviews'] == today['replied'] == 1
    assert today['invites']['pending'] == 1
    assert old['interviews'] == old['replied'] == old['invites']['pending'] == 0


def test_declined_external_matches_remain_shown(db):
    for source in ('habr', 'linkedin'):
        db.conn.execute(f"INSERT INTO {source}_vacancies ({source}_id, status, created_at, updated_at, best_key) "
                        "VALUES ('declined', 'declined', '2026-01-10', '2026-01-10', 'hr')")
    funnel = db.funnel('2026-01-10', '2026-01-11')
    summary = db.daily_summary_counts('2026-01-10', '2026-01-11')
    for source in ('habr', 'linkedin'):
        assert funnel[source]['matched'] == 1
        assert funnel['shown'][source] == 1
        assert summary[f'{source}_matched'] == 1
        assert summary[f'{source}_best_keys'] == ['hr']
    assert funnel['shown']['total'] == 2


def test_hh_matched_includes_owner_decisions_but_not_skipped(db):
    for status in ('matched', 'needs_manual', 'drafted', 'deferred', 'declined', 'sent', 'skipped'):
        db.add_hh(status, 'job', '', '', status=status)
        db.conn.execute("UPDATE hh_applications SET created_at='2026-01-10' WHERE vacancy_id=?", (status,))
    hh = db.funnel('2026-01-10', '2026-01-11')['hh']
    assert hh['matched'] == 6
    assert hh['deferred'] == hh['declined'] == 1


def test_count_uses_selected_timestamp_and_all_time_includes_null(db):
    for vid, sent_at in (('null', None), ('start', '2026-01-10'), ('end', '2026-01-11')):
        db.add_hh(vid, 'job', '', '', status='sent')
        db.conn.execute('UPDATE hh_applications SET sent_at=? WHERE vacancy_id=?', (sent_at, vid))
    assert db._count('hh_applications', "status='sent'", '2026-01-10', '2026-01-11', column='sent_at') == 1
    assert db._count('hh_applications', "status='sent'", '2026-01-10', '2026-01-11', column='sent_at', all_time=True) == 3


def test_all_time_counts_events_with_null_timestamps(db):
    db.add_hh('interview', 'job', '', '', status='matched')
    db.add_hh('sent', 'job', '', '', status='sent')
    db.conn.execute("UPDATE hh_applications SET outcome='interview', outcome_at=NULL "
                    "WHERE vacancy_id='interview'")
    db.conn.execute("UPDATE hh_applications SET sent_at=NULL, applied_by='bot' WHERE vacancy_id='sent'")
    total = db.funnel('0000', '9999', all_time=True)
    day = db.funnel('2026-01-10', '2026-01-11')
    assert total['outcomes']['interview'] == total['interviews'] == 1
    assert total['hh']['sent'] == total['applied_by']['bot'] == total['applied'] == 1
    assert day['outcomes']['interview'] == day['interviews'] == 0
    assert day['hh']['sent'] == day['applied_by']['bot'] == day['applied'] == 0


def test_legacy_sources_use_applied_by_counts(db):
    funnel = db.funnel('0000', '9999')
    del funnel['habr'], funnel['linkedin']
    funnel['applied_by'].update(habr=2, linkedin=1)
    line = next(line for line in _fmt_funnel(funnel).splitlines() if 'LinkedIn: увидено' in line)
    assert 'Хабр: увидено 0 → мэтч 0 → откликнулся 2' in line
    assert 'LinkedIn: увидено 0 → мэтч 0 → откликнулся 1' in line


def test_untimed_tg_declines_are_all_time_only_and_not_double_counted(db):
    for i in range(3):
        vid = db.add_tg_vacancy('@channel', i, 'job')
        db.conn.execute("UPDATE tg_vacancies SET outreach_status='declined', user_feedback=?, "
                        "feedback_at='2026-01-10T12:00', is_test=? WHERE id=?",
                        ('disliked' if i == 1 else None, i == 2, vid))
    assert db.funnel('2026-01-10', '2026-01-11')['tg']['declined'] == 1
    assert db.funnel('0000', '9999')['tg']['declined'] == 1
    assert db.funnel('0000', '9999', all_time=True)['tg']['declined'] == 2


def test_format_sources_and_legacy_snapshot(db):
    f = db.funnel('0000', '9999')
    f['tg'].update(seen=2, relevant=1)
    f['hh'].update(scanned=3, matched=2)
    f['habr'].update(seen=4, matched=3, applied=1)
    f['linkedin'].update(seen=5, matched=4, applied=2)
    f.update(applied=3, replied=1, interviews=1)
    text = _fmt_funnel(f)
    assert '🟦 Хабр: увидено 4 → мэтч 3 → откликнулся 1 · LinkedIn: увидено 5 → мэтч 4 → откликнулся 2' in text
    assert '🧮 Все источники: увидено 14 → мэтч 10 → откликнулся 3 → ответили 1 → собес 1' in text
    del f['habr'], f['linkedin']
    text = _fmt_funnel(f)
    assert 'Хабр: увидено 0 → мэтч 0 → откликнулся 0' in text
    assert 'Все источники: увидено 5 → мэтч 3' in text
