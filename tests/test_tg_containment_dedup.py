import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.config import NegationCfg
from core.db import (
    CONTAINMENT_MIN_LEN,
    DB,
    _contained_apply_urls_compatible,
    _containment_parts,
    contained_same_vacancy,
    content_hash,
)
from part_tg_monitor import _deliver_row
from part_tg_monitor.filtering import classify_apply, extract_contact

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
LEVER_URL = "https://jobs.lever.co/matchgroup/f9cd42d8-0000-0000-0000-000000000000"
POST_A = POST + "\nApply: " + LEVER_URL
POST_B = POST_A + TAIL


def real_apply_urls():
    results = tuple(classify_apply(text, extract_contact(text), body_text=text) for text in (POST_A, POST_B))
    assert results == (("site", LEVER_URL), ("site", LEVER_URL))
    return tuple(url for _, url in results)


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
    assert contained_same_vacancy(POST, POST + TAIL + " 2026")
    assert contained_same_vacancy(POST, "Вакансия #123 @forhr\n" + POST)


def test_number_separator_must_match_in_common_text():
    shorter = POST.replace("150000", "12")
    longer = shorter.replace("12", "1.2", 1) + TAIL + " 12"
    assert not contained_same_vacancy(shorter, longer)


def test_partial_numbers_at_containment_boundaries_are_not_duplicates():
    assert not contained_same_vacancy(POST + " salary 100", POST + " salary 1000")
    assert not contained_same_vacancy("100 " + POST, "5100 " + POST)


def test_accepted_limitation_material_non_numeric_prefix_is_duplicate():
    assert contained_same_vacancy(POST, "Senior Recruiter, Company B\n" + POST)


def test_promo_tail_with_digits_is_duplicate():
    assert contained_same_vacancy(POST, POST + "\nБольше вакансий: @hr_top24")
    assert contained_same_vacancy(POST, POST + "\n@hr_top24")
    assert contained_same_vacancy(POST, POST + "\n1200 вакансий")


def test_digit_header_before_letter_is_duplicate():
    assert contained_same_vacancy(POST, "1200 вакансий\n" + POST)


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


@pytest.mark.parametrize("reverse", [False, True])
def test_real_apply_urls_cross_channel_both_directions(db, reverse):
    url_a, url_b = real_apply_urls()
    stored, incoming = ((POST_B, url_b), (POST_A, url_a)) if reverse else (
        (POST_A, url_a), (POST_B, url_b)
    )
    assert contained_same_vacancy(stored[0], incoming[0])
    db.add_tg_vacancy("forchiefs", 1, stored[0], status="digested", apply_url=stored[1])
    assert db.tg_contained_digested(incoming[0], incoming[1])


@pytest.mark.parametrize("reverse", [False, True])
def test_legacy_promo_apply_url_cross_channel_both_directions(db, reverse):
    stored, incoming = ((POST_B, "@forchiefs"), (POST_A, LEVER_URL)) if reverse else (
        (POST_A, LEVER_URL), (POST_B, "@forchiefs")
    )
    db.add_tg_vacancy("forchiefs", 1, stored[0], status="digested", apply_url=stored[1])
    assert db.tg_contained_digested(incoming[0], incoming[1])


def test_different_longer_apply_url_in_shorter_text_is_not_duplicate(db):
    other_url = "https://example.com/other"
    shorter = POST_A + "\nAlternative: " + other_url
    longer = shorter + TAIL + " https://example.com/tail"
    assert contained_same_vacancy(shorter, longer)
    db.add_tg_vacancy("forchiefs", 1, shorter, status="digested", apply_url=LEVER_URL)
    assert not db.tg_contained_digested(longer, other_url)


def test_shorter_apply_url_absent_from_longer_text_is_not_duplicate(db):
    other_url = "https://example.com/other"
    longer = POST_A.replace(LEVER_URL, other_url) + TAIL
    assert contained_same_vacancy(POST_A, longer)
    db.add_tg_vacancy("forchiefs", 1, POST_A, status="digested", apply_url=LEVER_URL)
    assert not db.tg_contained_digested(longer, other_url)


def test_apply_url_with_query_is_not_prefix_match(db):
    url = "https://example.com/job"
    query_url = url + "?position=2"
    shorter = POST + "\nApply: " + url
    longer = POST + "\nApply: " + query_url + TAIL
    assert contained_same_vacancy(shorter, longer)
    db.add_tg_vacancy("channel", 1, shorter, status="digested", apply_url=url)
    assert not db.tg_contained_digested(longer, query_url)


@pytest.mark.parametrize("reverse", [False, True])
def test_apply_username_prefix_is_not_a_match(db, reverse):
    shorter = POST + "\nContact: @alice"
    longer = POST + "\nContact: @alicejobs\nMore: @bob"
    first, second = ((longer, "@bob"), (shorter, "@alice")) if reverse else (
        (shorter, "@alice"), (longer, "@bob")
    )
    assert contained_same_vacancy(shorter, longer)
    assert not _contained_apply_urls_compatible(
        first[0], first[1], _containment_parts(first[0]),
        second[0], second[1], _containment_parts(second[0]),
    )
    db.add_tg_vacancy("channel", 1, first[0], status="digested", apply_url=first[1])
    assert not db.tg_contained_digested(second[0], second[1])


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
    ctx = SimpleNamespace(db=db, log=Mock(), app=SimpleNamespace(
        profile=SimpleNamespace(filter_keywords=['talent']),
        cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=SimpleNamespace(
            negation=NegationCfg(), stop_words=[], use_llm=False, llm_on_keyword_match_only=True)))))
    result = asyncio.run(_deliver_row(
        ctx, vacancy_id, text=incoming, apply_text=incoming, source="forhr", mid=5695,
        matched="", reason="", contact=None, apply_method="none", apply_url=None,
        sender_id=None, sender_username=None, origin_kind="channel", origin_label="forhr",
        published_dt=None,
    ))
    assert result == "terminal"
    assert db.get_tg_vacancy(vacancy_id)["status"] == "duplicate"


def test_deliver_row_marks_real_apply_url_pair_duplicate(db):
    url_a, url_b = real_apply_urls()
    db.add_tg_vacancy("forchiefs", 3977, POST_A, status="digested", apply_url=url_a)
    vacancy_id = db.add_tg_vacancy("forhr", 5695, POST_B, apply_url=url_b)
    ctx = SimpleNamespace(db=db, log=Mock(), app=SimpleNamespace(
        profile=SimpleNamespace(filter_keywords=['talent']),
        cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=SimpleNamespace(
            negation=NegationCfg(), stop_words=[], use_llm=False, llm_on_keyword_match_only=True)))))
    result = asyncio.run(_deliver_row(
        ctx, vacancy_id, text=POST_B, apply_text=POST_B, source="forhr", mid=5695,
        matched="", reason="", contact=extract_contact(POST_B), apply_method="site", apply_url=url_b,
        sender_id=None, sender_username=None, origin_kind="channel", origin_label="forhr",
        published_dt=None,
    ))
    assert result == "terminal"
    assert db.get_tg_vacancy(vacancy_id)["status"] == "duplicate"
