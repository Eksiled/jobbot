"""Тесты БД: дедуп по содержимому, воронка, учёт откликов/исходов (на temp-БД)."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.db import DB, content_hash


def test_near_duplicate_requires_same_source_contact_and_long_similar_text(tmp_path):
    db = DB(tmp_path / "near.sqlite")
    original = "Executive Search recruiter remote " + "experience hiring candidates details. " * 22
    changed = original.replace("Executive Search", "Executive search") + " #vacancy"
    db.add_tg_vacancy("@cyprusithr", 1, original, recruiter_contact="@recruiter", status="digested")
    assert db.tg_similar_digested("@cyprusithr", "@recruiter", changed)
    assert not db.tg_similar_digested("@other", "@recruiter", changed)
    assert not db.tg_similar_digested("@cyprusithr", "@other", changed)
    assert not db.tg_similar_digested("@cyprusithr", None, changed)
    assert not db.tg_similar_digested("@cyprusithr", "@recruiter", "short post")
    assert not db.tg_similar_digested("@cyprusithr", "@recruiter", "Different vacancy " * 45)
    assert not db.tg_similar_digested("@cyprusithr", "@recruiter", changed, "https://hh.ru/vacancy/123")


def test_near_duplicate_preserves_changed_salary_and_links():
    from core.db import nearly_same_vacancy
    base = "Remote recruiter responsibilities " * 30 + " Salary: 1000 USD https://example.org/job/123"
    assert nearly_same_vacancy(base, base.replace("responsibilities", "Responsibilities", 1))
    assert not nearly_same_vacancy(base, base.replace("1000", "2000"))
    assert not nearly_same_vacancy(base, base.replace("example.org", "example.net"))


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "t.sqlite")
    yield d
    d.close()


def test_tg_thread_last_in_ids_filters_peer_and_defaults_null(db):
    db.tg_thread_upsert(10, 'one', 1, last_in_msg_id=42)
    db.tg_thread_upsert(10, 'one', 2)
    db.tg_thread_upsert(20, 'two', 3, last_in_msg_id=99)

    assert db.tg_thread_last_in_ids(10) == {1: 42, 2: 0}
    assert db.tg_thread_last_in_ids(20) == {3: 99}
    assert db.tg_thread_last_in_ids(30) == {}


def test_hh_reply_migration_runs_once(tmp_path):
    path = tmp_path / 'migration.sqlite'
    db = DB(path)
    db.add_hh('a', 'A', '', '', status='sent')
    db.add_tg_vacancy('@c', 1, 'job', status='digested')
    db.conn.execute("UPDATE hh_applications SET outcome='reply'")
    db.conn.execute("UPDATE tg_vacancies SET outcome='reply'")
    db.conn.execute("DELETE FROM kv WHERE key='migr_hh_reply_to_viewed_v1'")
    db.conn.commit()
    db.close()
    db = DB(path)
    assert db.hh_get('a')['outcome'] == 'viewed'
    assert db.conn.execute('SELECT outcome FROM tg_vacancies').fetchone()[0] == 'reply'
    db.mark_outcome('a', 'reply')
    db.close()
    db = DB(path)
    assert db.hh_get('a')['outcome'] == 'reply'
    db.close()


def test_interview_funnel_and_no_reaction(db):
    for i, (status, origin, outcome) in enumerate([
        ('sent', 'bot', 'offer'), ('sent', 'manual', 'interview'),
        ('sent', 'manual', 'reject'), ('sent', 'manual', 'viewed'),
        ('matched', None, None), ('deferred', None, None), ('declined', None, None),
    ]):
        db.add_hh(str(i), 'title', '', '', status=status)
        db.conn.execute("UPDATE hh_applications SET applied_by=?, outcome=?, outcome_at='2020', created_at='2020', sent_at='2020' WHERE vacancy_id=?", (origin, outcome, str(i)))
    for i, (outreach, outcome, feedback, method, created) in enumerate([
        (None, None, None, 'none', '2020'), ('no_contact', None, None, 'email', '2020'),
        ('sent', 'viewed', None, 'telegram', '2020'), ('skipped', None, None, 'none', '2020'),
        ('pending', None, 'disliked', 'none', '2020'), ('deferred', None, None, 'none', '2020'),
        ('declined', None, None, 'none', '2020'), (None, None, None, 'none', '2030'),
    ]):
        db.add_tg_vacancy('@c', i, str(i), status='digested')
        db.conn.execute("UPDATE tg_vacancies SET outreach_status=?, outcome=?, outcome_at='2020', user_feedback=?, apply_method=?, created_at=?, outreach_sent_at='2020' WHERE message_id=?", (outreach, outcome, feedback, method, created, i))
    db.conn.commit()
    f = db.funnel('2019', '2025')
    assert f['applied_by'] == {'bot': 1, 'manual': 3, 'tg': 1, 'tg_manual': 0, 'habr': 0, 'linkedin': 0}
    assert f['applied'] == 5 and f['replied'] == 2
    assert f['interviews'] == 2 and f['rejects'] == 1 and f['viewed'] == 2
    assert f['shown'] == {'tg': 7, 'hh': 7, 'habr': 0, 'linkedin': 0, 'total': 14}
    assert db.no_reaction('2025') == {'tg': 2, 'tg_no_contact': 2, 'hh': 1, 'silence': 2, 'total': 3}


def test_no_reaction_since_only_filters_tg_basket(db):
    for i, created in enumerate(("2026-10-31T00:00:00+00:00", "2026-11-01T00:00:00+00:00")):
        db.add_tg_vacancy('@c', i, str(i), status='digested')
        db.conn.execute("UPDATE tg_vacancies SET created_at=?, apply_method='none' WHERE message_id=?", (created, i))
    db.add_tg_vacancy('@c', 2, 'sent', status='digested')
    db.conn.execute("UPDATE tg_vacancies SET created_at='2020', outreach_status='sent', outreach_sent_at='2020' WHERE message_id=2")
    db.add_hh('matched', 'title', '', '', status='matched')
    db.add_hh('sent', 'title', '', '', status='sent')
    db.conn.execute("UPDATE hh_applications SET created_at='2020', sent_at='2020'")
    cutoff = "2026-11-05T00:00:00+00:00"
    assert db.no_reaction(cutoff, "2026-11-01T00:00:00+00:00") == {
        'tg': 1, 'tg_no_contact': 1, 'hh': 1, 'silence': 2, 'total': 2,
    }
    assert db.no_reaction(cutoff, "") == {
        'tg': 2, 'tg_no_contact': 2, 'hh': 1, 'silence': 2, 'total': 3,
    }


def test_no_reaction_counts_phone_as_no_contact(db):
    db.add_tg_vacancy('@c', 1, 'phone', status='digested',
                      apply_method='phone', recruiter_contact='+79990000000')
    db.conn.execute("UPDATE tg_vacancies SET created_at='2020'")
    result = db.no_reaction('2025')
    assert result['tg'] == 1
    assert result['tg_no_contact'] == 1


def test_no_reaction_empty_and_query_count(db):
    statements = []
    db.conn.set_trace_callback(statements.append)
    try:
        assert db.no_reaction('2025') == {'tg': 0, 'tg_no_contact': 0, 'hh': 0, 'silence': 0, 'total': 0}
    finally:
        db.conn.set_trace_callback(None)
    assert len(statements) == 3


def test_interviews_since_uses_outcome_time_and_half_open_window(db):
    rows = [("interview", "2026-11-01"), ("offer", "2026-11-02"),
            ("interview", "2026-11-03"), ("offer", "2026-10-31"),
            ("reject", "2026-11-02"), ("offer", None)]
    for i, (outcome, outcome_at) in enumerate(rows):
        db.add_hh(str(i), 'title', '', '')
        db.conn.execute("UPDATE hh_applications SET outcome=?, outcome_at=?, created_at='2020' WHERE vacancy_id=?",
                        (outcome, outcome_at, str(i)))
        vid = db.add_tg_vacancy('@c', i, str(i))
        db.conn.execute("UPDATE tg_vacancies SET outcome=?, outcome_at=?, created_at='2020' WHERE id=?",
                        (outcome, outcome_at, vid))
    assert db.interviews_since('2026-11-01', '2026-11-03') == {'interviews': 4, 'offers': 2}
    assert db.interviews_since('2027', '2028') == {'interviews': 0, 'offers': 0}


def test_tg_no_contact_list_filters_and_limits(db):
    missing = db.add_tg_vacancy('@source', 1, 'missing', relevance='relevant')
    marked = db.add_tg_vacancy('@source', 2, 'hidden', relevance='relevant', recruiter_contact='hidden')
    db.update_tg_vacancy(marked, outreach_status='no_contact')
    sent = db.add_tg_vacancy('@source', 3, 'sent', relevance='relevant')
    db.update_tg_vacancy(sent, outreach_status='sent')
    skipped = db.add_tg_vacancy('@source', 4, 'skipped', relevance='relevant')
    db.update_tg_vacancy(skipped, outreach_status='skipped')
    db.add_tg_vacancy('@source', 5, 'irrelevant', relevance='rejected')
    db.add_tg_vacancy('@source', 6, 'contact', relevance='relevant', recruiter_contact='@recruiter')
    assert [row['id'] for row in db.tg_no_contact_list()] == [marked, missing]
    assert [row['id'] for row in db.tg_no_contact_list(limit=1)] == [marked]


def test_tg_content_dedup(db):
    db.add_tg_vacancy("@c1", 1, "рекрутер в фирму", relevance="relevant")
    # до пересылки (status new) — ещё не дубль
    assert db.tg_content_digested(content_hash("рекрутер в фирму")) is False
    db.update_tg_vacancy(1, status="digested")
    # тот же текст из другого канала/с эмодзи -> дубль
    assert db.tg_content_digested(content_hash("📢 Рекрутер в фирму!")) is True
    assert db.tg_content_digested(content_hash("другой текст")) is False
    assert db.tg_content_digested("") is False


def test_exact_dedup_does_not_hide_different_hidden_apply_links(db):
    body = "Recruiter remote opening"
    db.add_tg_vacancy("@c1", 1, body, apply_url="https://hh.ru/vacancy/123", status="digested")
    assert db.tg_content_digested(content_hash(body), "https://hh.ru/vacancy/123")
    assert not db.tg_content_digested(content_hash(body), "https://hh.ru/vacancy/456")


def test_shared_connection_serializes_worker_thread_access(db):
    def write_batch(worker):
        for index in range(20):
            db.cache_set(f"{worker}-{index}", "test", "cached")
            db.add_tg_vacancy(f"@worker{worker}", index, "job", relevance="relevant")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write_batch, range(4)))

    assert db.conn.execute("SELECT count(*) FROM tg_vacancies").fetchone()[0] == 80


def test_discovery_screen_resolve_budget_persists_in_action_log(db):
    since = "2000-01-01T00:00:00+00:00"
    assert db.discovery_screen_resolves_since(since) == 0
    assert db.reserve_discovery_screen_resolve(since, 2, "channel_a") == (True, 1)
    assert db.reserve_discovery_screen_resolve(since, 2, "channel_b") == (True, 2)
    assert db.reserve_discovery_screen_resolve(since, 2, "channel_c") == (False, 2)
    assert db.discovery_screen_resolves_since(since) == 2


def test_funnel_counts(db):
    db.add_tg_vacancy("@c", 1, "a", relevance="relevant")
    db.update_tg_vacancy(1, status="digested")
    db.add_tg_vacancy("@c", 2, "b", relevance="rejected")
    db.add_hh("111", "T", "Co", "u", status="sent")
    db.update_hh("111", sent_at="2026-01-01")
    db.add_hh("222", "T2", "Co", "u", status="skipped")
    db.update_hh("222", skip_reason="match 10% < 25%")
    f = db.funnel("0000", "9999")
    assert f["tg"]["seen"] == 2
    assert f["tg"]["relevant"] == 1
    assert f["tg"]["rejected"] == 1
    assert f["hh"]["sent"] == 1
    assert f["hh"]["below"] == 1          # ловится по '<' в skip_reason
    assert f["applied"] == 1


def test_mark_applied_and_outcome(db):
    db.add_hh("111", "T", "Co", "u", status="matched")
    assert db.mark_applied("111") == "hh"
    assert db.funnel("0000", "9999")["applied"] == 1
    assert db.mark_outcome("111", "interview") == "hh"
    f = db.funnel("0000", "9999")
    assert f["outcomes"]["interview"] == 1
    assert f["replied"] == 1              # interview входит в replied
    # несуществующая вакансия
    assert db.mark_applied("no-such") == ""
    assert db.mark_outcome("no-such", "reply") == ""


def test_mark_outcome_habr_and_linkedin(db):
    db.habr_insert({'habr_id': '10001', 'title': 'T', 'company': 'Co'}, 'applied')
    db.linkedin_insert({'linkedin_id': '20002', 'title': 'T', 'company': 'Co'}, 'applied')
    assert db.mark_outcome('habr:10001', 'interview') == 'habr'
    assert db.mark_outcome('li:20002', 'offer') == 'linkedin'
    f = db.funnel('0000', '9999')
    assert f['outcomes']['interview'] == 1
    assert f['outcomes']['offer'] == 1
    assert f['replied'] == 2
    assert f['interviews'] == 2
    # голый id не трогает Хабр/LinkedIn: числовые id источников пересекаются
    assert db.mark_outcome('10001', 'reject') == ''
    assert db.mark_outcome('20002', 'reject') == ''
    # префикс строго адресует свой источник
    assert db.mark_outcome('habr:no-such', 'reply') == ''
    assert db.mark_outcome('li:no-such', 'reply') == ''
    # голый id по-прежнему находит HH с тем же числом
    db.add_hh('10001', 'T', 'Co', 'u', status='sent')
    assert db.mark_outcome('10001', 'reject') == 'hh'


def test_habr_linkedin_outcomes_in_summary_and_interviews(db):
    db.habr_insert({'habr_id': '10001'}, 'applied')
    db.linkedin_insert({'linkedin_id': '20002'}, 'applied')
    db.mark_outcome('habr:10001', 'interview')
    db.mark_outcome('li:20002', 'offer')
    counts = db.daily_summary_counts('0000', '9999')
    assert counts['outcomes']['interview'] == 1
    assert counts['outcomes']['offer'] == 1
    assert db.interviews_since('0000', '9999') == {'interviews': 2, 'offers': 1}


def test_clear_hh_outcome_when_status_returns_to_pending(db):
    db.add_hh("111", "T", "Co", "u", status="matched")
    db.mark_outcome("111", "interview")
    assert db.clear_hh_outcome("111") is True
    assert db.hh_get("111")["outcome"] is None
    assert db.clear_hh_outcome("missing") is False


def test_hh_declined_metric(db):
    db.add_hh("111", "T", "Co", "u", status="matched")
    db.update_hh("111", status="declined", skip_reason="не интересно (владелец)")
    assert db.funnel("0000", "9999")["hh"]["declined"] == 1


def test_tg_feedback_metric_uses_feedback_time(db):
    vid = db.add_tg_vacancy("@c", 1, "job")
    db.update_tg_vacancy(vid, user_feedback="disliked", feedback_at="2026-01-02")
    assert db.get_tg_vacancy(vid)["feedback_at"] == "2026-01-02"
    assert db.funnel("2026-01-02", "2026-01-03")["tg"]["declined"] == 1
    assert db.funnel("2026-01-03", "2026-01-04")["tg"]["declined"] == 0


def test_mark_applied_tg(db):
    vid = db.add_tg_vacancy("@c", 5, "вакансия", relevance="relevant")
    assert db.mark_applied(str(vid)) == "tg"
    assert db.funnel("0000", "9999")["applied"] == 1


def test_hh_daily_quota_counts_bot_only(db):
    """Дневная квота HH считает только отклики бота; ручные — отдельно, не в квоту."""
    since = "2000-01-01T00:00:00+00:00"   # заведомо в прошлом: ручной sent_at=now попадёт в окно
    # отклик бота (applied_by='bot')
    db.add_hh("b1", "T", "Co", "u", status="found")
    db.update_hh("b1", status="sent", sent_at="2026-10-26T10:00:00+00:00", applied_by="bot")
    # ручной отклик (детект няни -> applied_by='manual', sent_at=now >= since)
    db.add_hh("m1", "T", "Co", "u", status="found")
    db.mark_applied("m1")
    assert db.hh_sent_since(since) == 1      # только бот идёт в квоту
    assert db.hh_manual_since(since) == 1    # ручной учтён отдельно


def test_mark_applied_does_not_clobber_bot(db):
    """Повторный проход няни не затирает реальные sent_at/applied_by бота (был баг)."""
    db.add_hh("b1", "T", "Co", "u", status="found")
    db.update_hh("b1", status="sent", sent_at="2026-10-26T09:00:00+00:00", applied_by="bot")
    db.mark_applied("b1")   # няня пробегает повторно (source='manual' по умолчанию)
    row = db.hh_get("b1")
    assert row["applied_by"] == "bot"
    assert row["sent_at"] == "2026-10-26T09:00:00+00:00"


def test_mark_applied_clears_stale_skip_reason(db):
    """Ручной отклик по ранее срезанной вакансии не тащит метку среза в 'sent'
    (иначе 'sent' со skip_reason='нет HR-ключа' — ложный след в воронке)."""
    db.add_hh("x1", "Recruiter", "Co", "u", status="found")
    db.hh_update_pre_send("x1", status="skipped", skip_reason="не HR-роль (нет ключа)")
    db.mark_applied("x1")            # няня детектит ручной отклик
    row = db.hh_get("x1")
    assert row["status"] == "sent"
    assert row["skip_reason"] is None


def test_migrate_backfills_applied_by(tmp_path):
    """Старые HH-строки классифицируются: есть сопроводительное -> 'bot', иначе 'manual'."""
    p = tmp_path / "t.sqlite"
    d = DB(p)
    d.add_hh("b1", "T", "Co", "u", status="sent")
    d.update_hh("b1", cover_letter="сопроводительное письмо")
    d.add_hh("m1", "T", "Co", "u", status="sent")   # без письма
    d.conn.execute("UPDATE hh_applications SET applied_by=NULL")   # как в старой БД
    d.conn.commit()
    d.close()
    d2 = DB(p)   # _migrate бэкофиллит applied_by
    assert d2.hh_get("b1")["applied_by"] == "bot"
    assert d2.hh_get("m1")["applied_by"] == "manual"
    d2.close()


def test_hh_quota_counts_unknown_origin_as_bot(db):
    """Fail-safe: sent-строка с неизвестным origin (applied_by=NULL) идёт в квоту бота,
    а НЕ в ручные — анти-бан-лимит не обходится молча (класс B)."""
    since = "2000-01-01T00:00:00+00:00"
    db.add_hh("x1", "T", "Co", "u", status="found")
    db.update_hh("x1", status="sent", sent_at="2026-10-26T10:00:00+00:00")  # applied_by остаётся NULL
    assert db.hh_sent_since(since) == 1      # NULL -> в cap бота
    assert db.hh_manual_since(since) == 0    # не в ручные


def test_migrate_does_not_clobber_existing_applied_by(tmp_path):
    """Бэкофилл помечает только NULL-строки и не перезатирает уже проставленный applied_by."""
    p = tmp_path / "t.sqlite"
    d = DB(p)
    # ручной отклик с (нетипичным) письмом, уже помеченный manual — эвристика сказала бы 'bot'
    d.add_hh("m1", "T", "Co", "u", status="sent")
    d.update_hh("m1", cover_letter="письмо", applied_by="manual")
    d.close()
    d2 = DB(p)   # _migrate не трогает строки с уже заданным applied_by
    assert d2.hh_get("m1")["applied_by"] == "manual"
    d2.close()


def test_migration_adds_outcome_columns(db):
    cols_hh = {r["name"] for r in db.conn.execute("PRAGMA table_info(hh_applications)")}
    cols_tg = {r["name"] for r in db.conn.execute("PRAGMA table_info(tg_vacancies)")}
    assert {"outcome", "outcome_at"} <= cols_hh
    assert {"outcome", "outcome_at", "content_hash"} <= cols_tg
    assert db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='metrics_daily'"
    ).fetchone() is not None
def test_tg_reply_storage_and_migration(tmp_path):
    from core.db import DB
    db = DB(tmp_path / 'reply.sqlite')
    db.conn.execute("INSERT INTO tg_vacancies(source_channel,message_id,created_at,status,apply_method,outreach_status,outreach_text) VALUES ('a',1,'2026-01-01T00:00:00+00:00','digested','telegram','sent','text')")
    db.conn.execute("INSERT INTO tg_vacancies(source_channel,message_id,created_at,status,apply_method,outreach_status) VALUES ('a',2,'2026-01-01T00:00:00+00:00','digested','telegram','deferred')")
    db.conn.execute("DELETE FROM kv WHERE key='migr_tg_outreach_by_v1'")
    db.conn.commit()
    db.init()
    assert db.get_tg_vacancy(1)['outreach_by'] == 'bot'
    assert db.tg_mark_applied_manual(2, '2026-01-02T00:00:00+00:00')
    assert not db.tg_mark_applied_manual(2, 'later')
    assert db.mark_applied('2') == 'tg'
    assert db.get_tg_vacancy(2)['outreach_sent_at'] == '2026-01-02T00:00:00+00:00'
    assert db.tg_set_outcome_if(2, 'reply', None)
    assert not db.tg_set_outcome_if(2, 'reject', None)
    db.tg_thread_upsert(10, 'recruiter', 2, first_out_msg_id=5, first_out_at='first')
    db.tg_thread_upsert(10, 'recruiter', 2, first_out_msg_id=8, first_out_at='later')
    assert db.conn.execute('SELECT * FROM tg_threads WHERE peer_id=?', (10,)).fetchone()['first_out_at'] == 'first'
    db.conn.execute("UPDATE tg_vacancies SET outreach_by=NULL WHERE id=1")
    db.conn.commit()
    db.init()
    assert db.get_tg_vacancy(1)['outreach_by'] is None
