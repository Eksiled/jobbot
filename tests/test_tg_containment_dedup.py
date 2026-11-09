import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.db import CONTAINMENT_MIN_LEN, DB, contained_same_vacancy, content_hash
from part_tg_monitor import _deliver_row

POST = """Director, Talent Acquisition — Hinge
Hinge is looking for an experienced recruiting leader to build an inclusive global team.
This remote role partners with leadership to define hiring strategy and improve the candidate experience.
You will lead a team of recruiters, coach hiring managers, and develop equitable interview practices.
We value thoughtful collaboration, clear communication, and evidence based decision making.
Candidates should bring 8 years of experience in talent acquisition and 3 years leading teams.
The annual salary range is 150000 to 200000 USD, with benefits and flexible working hours.
В команде ценят уважение к кандидатам, прозрачность процессов и внимание к деталям.
You will report on hiring outcomes and work across departments to support sustainable growth.
"""
TAIL = "\n\nБольше вакансий для ТОПов: @forchiefs"


@pytest.fixture
def db(tmp_path):
    database = DB(tmp_path / "db.sqlite")
    yield database
    database.close()


@pytest.mark.parametrize("stored,incoming", [(POST, POST + TAIL), (POST + TAIL, POST)])
def test_hinge_cross_channel_both_directions(db, stored, incoming):
    assert contained_same_vacancy(stored, incoming)
    db.add_tg_vacancy("forchiefs", 3977, stored, status="digested")
    assert db.tg_contained_digested(incoming)


def test_header_and_numbers():
    assert contained_same_vacancy(POST, "Вакансии для руководителей @forhr\n" + POST)
    assert not contained_same_vacancy(POST, POST.replace("150000", "160000") + TAIL)
    assert contained_same_vacancy(POST + " https://example.com/123", POST + " https://example.com/456" + TAIL)
    assert not contained_same_vacancy(POST, POST + TAIL + " 2026")


def test_accepted_limitation_material_non_numeric_prefix_is_duplicate():
    assert contained_same_vacancy(POST, "Senior Recruiter, Company B\n" + POST)


def test_conservative_false_negative_promo_tail_with_digits():
    assert not contained_same_vacancy(POST, POST + "\nБольше вакансий: @hr_top24")


def test_db_length_prefilter_allows_tracking_urls_and_emoji(db):
    urls = " ".join(f"https://example.com/tracking/{i}/" + "x" * 100 for i in range(3))
    stored = POST + "\n🚀 ✨ " + urls + TAIL
    db.add_tg_vacancy("forchiefs", 1, stored, status="digested")
    assert db.tg_contained_digested(POST)


def test_extra_fraction_boundary():
    base = "a" * 200
    assert contained_same_vacancy(base, base + "b" * 50)
    assert not contained_same_vacancy(base, base + "b" * 51)
    assert not contained_same_vacancy(base, base + "b" * 100)


def test_short_posts_do_not_query(db):
    short = "a" * (CONTAINMENT_MIN_LEN - 1)
    assert not contained_same_vacancy(short, short + "b")
    db.conn.set_trace_callback(lambda statement: pytest.fail(f"Unexpected query: {statement}"))
    try:
        assert not db.tg_contained_digested(short)
    finally:
        db.conn.set_trace_callback(None)


def test_apply_url_must_match(db):
    db.add_tg_vacancy("forchiefs", 1, POST, status="digested", apply_url="https://example.com/apply")
    assert db.tg_contained_digested(POST + TAIL, "https://example.com/apply")
    assert not db.tg_contained_digested(POST + TAIL, "https://example.com/other")
    assert not db.tg_contained_digested(POST + TAIL)


@pytest.mark.parametrize("status,is_test,old", [
    ("digested", False, True),
    ("digested", True, False),
    ("rejected", False, False),
])
def test_ineligible_candidates(db, status, is_test, old):
    vacancy_id = db.add_tg_vacancy("forchiefs", 1, POST, status=status, is_test=is_test)
    if old:
        created_at = (datetime.now(UTC) - timedelta(hours=49)).isoformat()
        db.conn.execute("UPDATE tg_vacancies SET created_at=? WHERE id=?", (created_at, vacancy_id))
        db.conn.commit()
    assert not db.tg_contained_digested(POST + TAIL)


def test_content_hash_old_normalization_regression():
    text = "Ёж, Recruiter 2026! HTTPS://example.com/123 https://example.com/456"
    old = text.lower().replace("ё", "е")
    old = re.sub(r"https?://\S+", "", old)
    old = re.sub(r"[^0-9a-zа-яё]+", "", old)
    assert content_hash(text) == hashlib.sha256(old.encode("utf-8")).hexdigest()


def test_deliver_row_marks_cross_channel_duplicate(db):
    db.add_tg_vacancy("forchiefs", 3977, POST, status="digested")
    incoming = POST + TAIL
    vacancy_id = db.add_tg_vacancy("forhr", 5695, incoming)
    ctx = SimpleNamespace(db=db, log=Mock())
    result = asyncio.run(_deliver_row(
        ctx, vacancy_id, text=incoming, apply_text=incoming, source="forhr", mid=5695,
        matched="", reason="", contact=None, apply_method="none", apply_url=None,
        sender_id=None, sender_username=None, origin_kind="channel", origin_label="forhr",
        published_dt=None,
    ))
    assert result == "terminal"
    assert db.get_tg_vacancy(vacancy_id)["status"] == "duplicate"
