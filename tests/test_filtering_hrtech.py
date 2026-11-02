from pathlib import Path

import pytest
import yaml

from part_tg_monitor.filtering import keyword_match


@pytest.fixture
def tg_filter():
    config_path = Path(__file__).resolve().parents[1] / "config.yaml"
    with config_path.open(encoding="utf-8") as config_file:
        return yaml.safe_load(config_file)["tg_monitor"]["filter"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Recruitment Automation Specialist", "pass"),
        ("Менеджер по найму", "pass"),
        ("Специалист по найму персонала", "pass"),
        ("Sourcing Specialist", "pass"),
        ("HR Tech Project Manager", "pass"),
        ("автоматизация подбора", "pass"),
        ("Backend Developer", "reject"),
        ("Руководитель проектов строительства жилых домов", "reject"),
        ("Project Manager, логистика", "reject"),
        ("Специалист по кадровому учёту", "reject"),
        ("Recruitment Lead", "pass"),
        ("Руководитель проектов: автоматизация подбора", "pass"),
    ],
)
def test_hrtech_keyword_match(tg_filter, text, expected):
    decision, _, _ = keyword_match(text, tg_filter["keywords"], tg_filter["stop_words"])
    assert decision == expected


def test_people_ops_keywords_removed(tg_filter):
    assert "people ops" not in tg_filter["keywords"]
    assert "people program" not in tg_filter["keywords"]


def test_people_operations_manager_rejected(tg_filter):
    decision, _, _ = keyword_match(
        "People Operations Manager", tg_filter["keywords"], tg_filter["stop_words"]
    )
    assert decision == "reject"


def test_keyword_phrase_matches_newline(tg_filter):
    decision, matched, _ = keyword_match(
        "Talent Acquisition\nOperations Lead", tg_filter["keywords"], tg_filter["stop_words"]
    )
    assert decision == "pass"
    assert "talent acquisition operations" in matched


@pytest.mark.parametrize("keyword", [
    "recruitment automation", "recruiting automation", "sourcing automation",
    "hr automation", "hr tech", "hrtech", "hr-tech", "ta operations",
    "talent acquisition operations", "recruiting operations", "recruitment operations",
    "автоматизация подбора", "автоматизация рекрут", "hr-технологии",
])
def test_new_keyword_matches(tg_filter, keyword):
    assert keyword in tg_filter["keywords"]
    decision, matched, _ = keyword_match(keyword, tg_filter["keywords"], tg_filter["stop_words"])
    assert decision == "pass"
    assert keyword in matched
