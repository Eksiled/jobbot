"""Чистая классификация направлений каталога."""
from unittest.mock import Mock

import pytest

from core.db import DB
from core.direction import classify_direction, classify_domain, direction_scores, domain_scores
from core.text_gen import TextGen
from scripts.catalog_label_directions import classify_with_llm


@pytest.mark.parametrize(("posts", "expected"), [
    (["Ищем рекрутера", "Talent acquisition specialist"], "hr"),
    (["Backend developer", "Ищем разработчика"], "engineering"),
    (["SMM specialist", "Ищем маркетолога"], "marketing"),
    (["Crypto trader", "Финансовый аналитик в крипто"], "finance"),
])
def test_clear_direction(posts, expected):
    assert classify_direction(posts)[0] == expected


def test_mixed_and_weak_channels():
    assert classify_direction(["HR recruiter", "Рекрутер", "Backend developer", "DevOps"])[0] == "mixed"
    assert classify_direction(["recruiter", "developer"]) == ("mixed", 0.0)
    assert classify_direction([]) == ("other", 0.0)
    assert classify_direction(["Ищем рекрутера"]) == ("other", 0.0)
    assert classify_direction(["crypto fintech", "crypto fintech"]) == ("other", 0.0)


def test_domain_boundaries_and_thresholds():
    scores = domain_scores(["inquiring occasion shift definition скрипт"])
    assert all(value == 0 for value in scores.values())
    assert classify_domain(["acquiring casino HFT крипто DeFi protocol"] * 2) == "hft"
    assert classify_domain(["DeFi protocol"] * 2) == "crypto"
    assert classify_domain(["casino"] * 2 + ["unrelated"] * 9) == "none"
    assert classify_domain(["casino"] * 2 + ["unrelated"] * 8) == "igaming"
    assert classify_domain([], " Криптовалюты ") == "crypto"
    assert classify_domain(["nothing"], "Букмекерство") == "igaming"
    assert classify_domain([], "криптовалюты") == "none"


def test_counts_posts_and_word_boundaries():
    scores = direction_scores(["recruiter recruiter recruiter", "recruiter", "through"])
    assert scores["hr"] == 2
    assert all(value == 0 for value in direction_scores([]).values())
    assert direction_scores(["through"])["hr"] == 0


@pytest.mark.parametrize(("text", "domain"), [
    ("acquiring new clients", "fintech"),
    ("quantitative research skills", "hft"),
    ("dapper", "web3"),
    ("payments twice a month", "fintech"),
])
def test_domain_markers_avoid_broad_prefix_matches(text, domain):
    assert domain_scores([text])[domain] == 0
    assert classify_domain([text, text]) != domain


def test_payment_documents_are_not_fintech_but_payment_system_is():
    assert domain_scores(['работа с платёжными документами'])['fintech'] == 0
    assert domain_scores(['платёжная система для мерчантов'])['fintech'] > 0


@pytest.mark.parametrize(("text", "domain"), [
    ("quantitative trading", "hft"), ("quantitative trader", "hft"),
    ("merchant acquiring", "fintech"), ("payment provider", "fintech"),
    ("payment processing", "fintech"), ("payment gateway", "fintech"),
    ("payments company", "fintech"), ("crypto", "crypto"), ("крипто", "crypto"),
])
def test_specific_domain_markers_remain_recognized(text, domain):
    assert classify_domain([text, text]) == domain


def test_designation_is_not_a_design_role():
    posts = ["The designated person handles operations", "State your designation"]
    assert direction_scores(posts)["design"] == 0
    assert classify_direction(posts)[0] != "design"


def test_confidence_reflects_ambiguity():
    clear = classify_direction(["recruiter", "recruiter", "recruiter"])[1]
    borderline = classify_direction(["recruiter", "recruiter", "backend developer"])[1]
    assert 0 <= borderline < clear <= 1


def test_direction_llm_uses_persistent_cache(tmp_path):
    db_path = tmp_path / "cache.sqlite"
    db = DB(db_path)
    llm = TextGen.__new__(TextGen)
    llm.relevance_model = "model"
    llm.db = db
    llm._call = Mock(return_value="HR")
    try:
        assert classify_with_llm(llm, "prompt") == "hr"
        db.close()
        db = DB(db_path)
        llm.db = db
        assert classify_with_llm(llm, "prompt") == "hr"
        llm._call.assert_called_once()
    finally:
        db.close()
