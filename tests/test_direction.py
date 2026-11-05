"""Чистая классификация направлений каталога."""
from unittest.mock import Mock

import pytest

from core.db import DB
from core.direction import classify_direction, direction_scores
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
    assert classify_direction(["HR recruiter", "Рекрутер", "Backend developer", "DevOps"])[0] == "other"
    assert classify_direction([]) == ("other", 0.0)
    assert classify_direction(["Ищем рекрутера"]) == ("other", 0.0)
    assert classify_direction(["crypto fintech", "crypto fintech"]) == ("other", 0.0)


def test_counts_posts_and_word_boundaries():
    scores = direction_scores(["recruiter recruiter recruiter", "recruiter", "through"])
    assert scores["hr"] == 2
    assert all(value == 0 for value in direction_scores([]).values())
    assert direction_scores(["through"])["hr"] == 0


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
