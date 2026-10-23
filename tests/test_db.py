"""Тесты БД: дедуп по содержимому, воронка, учёт откликов/исходов (на temp-БД)."""
import pytest

from core.db import DB, content_hash


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "t.sqlite")
    yield d
    d.close()


def test_tg_content_dedup(db):
    db.add_tg_vacancy("@c1", 1, "рекрутер в фирму", relevance="relevant")
    # до пересылки (status new) — ещё не дубль
    assert db.tg_content_digested(content_hash("рекрутер в фирму")) is False
    db.update_tg_vacancy(1, status="digested")
    # тот же текст из другого канала/с эмодзи -> дубль
    assert db.tg_content_digested(content_hash("📢 Рекрутер в фирму!")) is True
    assert db.tg_content_digested(content_hash("другой текст")) is False
    assert db.tg_content_digested("") is False


def test_funnel_counts(db):
    db.add_tg_vacancy("@c", 1, "a", relevance="relevant")
    db.update_tg_vacancy(1, status="digested")
    db.add_tg_vacancy("@c", 2, "b", relevance="rejected")
    db.add_hh("111", "T", "Co", "u", status="sent")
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


def test_hh_declined_metric(db):
    db.add_hh("111", "T", "Co", "u", status="matched")
    db.update_hh("111", status="declined", skip_reason="не интересно (владелец)")
    assert db.funnel("0000", "9999")["hh"]["declined"] == 1


def test_mark_applied_tg(db):
    vid = db.add_tg_vacancy("@c", 5, "вакансия", relevance="relevant")
    assert db.mark_applied(str(vid)) == "tg"
    assert db.funnel("0000", "9999")["applied"] == 1


def test_migration_adds_outcome_columns(db):
    cols_hh = {r["name"] for r in db.conn.execute("PRAGMA table_info(hh_applications)")}
    cols_tg = {r["name"] for r in db.conn.execute("PRAGMA table_info(tg_vacancies)")}
    assert {"outcome", "outcome_at"} <= cols_hh
    assert {"outcome", "outcome_at", "content_hash"} <= cols_tg
    assert db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='metrics_daily'"
    ).fetchone() is not None
