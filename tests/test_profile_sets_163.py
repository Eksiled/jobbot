import logging

import pytest

from core.autopilot import _format_block, autopilot_checks
from core.config import Config, Profile
from core.onboard_form import field_by_key, sync_free_fields
from core.scoring_v2 import (
    EMPLOYMENTS,
    FORMAT_CHOICES,
    _score_format,
    _title_score,
    all_remote_only,
    effective_scoring,
    format_accepting_profiles,
    missing_scoring_fields,
    resolve_preset,
    validate_scoring_v2_split,
)
from core.text_gen import _candidate_grade, _format_location_active


def profile(**changes):
    scoring = {
        "preset": "hr", "grade": "lead", "format_preference": "remote_only",
        "location_region": "abroad", "employment_preference": "full_time",
        "salary_expectations": [{"amount": 1000, "currency": "USD", "period": "month"}],
        "relocation_ready": [], "adjacent_roles": [],
    }
    scoring.update(changes)
    return Profile(scoring=scoring, languages=["English"], citizenship=["France"], filter_keywords=["analyst"])


def test_selections_and_soft_errors(caplog):
    assert effective_scoring(profile()).grades == ("lead",)
    assert effective_scoring(profile()).format_preferences == ("remote_only",)
    assert effective_scoring(profile(format_preference="any")).format_preferences == FORMAT_CHOICES
    with caplog.at_level(logging.WARNING):
        sp = effective_scoring(profile(grade=["lead", "bad", "junior", "lead"],
                                       format_preference=["office", "bad", "hybrid"]))
    assert sp.grades == ("junior", "lead")
    assert sp.format_preferences == ("hybrid", "office")
    assert "invalid profile scoring.grade" in caplog.text
    assert "invalid profile scoring.format_preference" in caplog.text


def test_employment_sets_and_grade_synonyms(caplog):
    assert effective_scoring(profile(employment_preference="any")).employment_preferences == EMPLOYMENTS
    assert effective_scoring(profile(employment_preference=["contract", "full_time"])).employment_preferences == ("full_time", "contract")
    p = profile(grade=["Senior", "Lead", "mid", "тимлид"], employment_preference=["full_time", "contract"])
    assert effective_scoring(p).grades == ("middle", "senior", "lead")
    assert "p" not in validate_scoring_v2_split(Config(), {"p": p})[1]
    assert "employment_preference" not in missing_scoring_fields(p)
    p.scoring["grade"] = ["Senior", "invalid"]
    with caplog.at_level(logging.WARNING):
        assert effective_scoring(p).grades == ("senior",)
    assert "invalid profile scoring.grade" in caplog.text
    assert "grade" in missing_scoring_fields(p)
    assert validate_scoring_v2_split(Config(), {"p": p})[1]["p"].invalid


def test_employment_text_and_label():
    assert field_by_key("format_preference").render(["remote_only"]) == "Удалёнка"
    assert "полную занятость" in _format_location_active(profile(employment_preference=["full_time"]), "", russian=True)[0]
    assert "полную занятость" not in _format_location_active(profile(employment_preference=["full_time", "contract"]), "", russian=True)[0]


@pytest.mark.parametrize("key,value", [("grade", []), ("grade", ["lead", "unknown"]),
                                       ("format_preference", []), ("format_preference", ["office", 1])])
def test_invalid_lists_are_reported(key, value):
    p = profile(**{key: value})
    _, checks = validate_scoring_v2_split(Config(), {"p": p})
    assert any(key in error for error in checks["p"].invalid)
    assert key in missing_scoring_fields(p)


def test_grade_nearest_and_tie():
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["scales"]["role_grade"].update(above_1=0.3, below_1=0.8)
    sp = effective_scoring(profile(grade=["junior", "senior"]))
    preset = resolve_preset(cfg, sp)
    assert _title_score("target", {"vacancy_grade": "senior"}, sp, preset)[0] == 1
    assert _title_score("target", {"vacancy_grade": "middle"}, sp, preset) == (0.8, "грейд вакансии ниже")
    single = effective_scoring(profile(grade="senior"))
    assert _title_score("target", {"vacancy_grade": "middle"}, single, preset)[0] == 0.8
    assert _title_score("target", {"vacancy_grade": "lead"}, single, preset)[0] == 0.3


def test_format_max_and_filters():
    sp = effective_scoring(profile(format_preference=["remote_only", "office"]))
    preset = resolve_preset(Config(), sp)
    assert _score_format({"work_format": "hybrid"}, sp, preset)[0] == 0.9
    remote = profile()
    mixed = profile(format_preference=["remote_only", "hybrid"], location_country="France")
    office = profile(format_preference="any", location_country="France")
    assert list(format_accepting_profiles({"r": remote, "m": mixed, "o": office}, "onsite")) == ["o"]
    assert list(format_accepting_profiles({"r": remote, "m": mixed, "o": office}, "hybrid")) == ["m", "o"]
    assert all_remote_only({"r": remote})
    assert not all_remote_only({"r": remote, "m": mixed})
    assert "location_country" not in missing_scoring_fields(remote)
    assert "location_country" in missing_scoring_fields(profile(format_preference=["remote_only", "hybrid"]))


def test_form_and_text():
    p = profile(grade=["lead", "junior"], format_preference=["remote_only", "office"])
    assert _candidate_grade(p) == "junior, lead"
    assert sync_free_fields({"scoring": p.scoring}, {})["seniority"] == "Junior, Lead"
    assert "Рассматриваю удалённую" not in _format_location_active(p, "вакансия", russian=True)[0]
    field = field_by_key("format_preference")
    obj = {}
    field.store(obj, "any")
    assert field.read(obj) == list(FORMAT_CHOICES)
    assert obj["scoring"]["format_preference"] == list(FORMAT_CHOICES)


@pytest.mark.parametrize("grades,text,ok", [
    (["intern", "senior"], "Intern", True),
    (["junior", "senior"], "Intern", False),
    (["junior", "senior"], "Junior developer", True),
    (["middle", "senior"], "Junior developer", False),
    ("junior", "Intern", False),
])
def test_autopilot_grade(grades, text, ok):
    p = profile(grade=grades)
    checks = autopilot_checks(text, p, Config(), profiles={"p": p}, score=90)
    assert next(item for item in checks if item.name == "grade").ok is ok


def test_autopilot_format_sets():
    remote = profile(format_preference=["remote_only"])
    mixed = profile(format_preference=["remote_only", "office"])
    legacy = profile(format_preference="remote_only")
    text = "Work in office; clients in Serbia"
    assert _format_block(text, remote, Config()) == _format_block(text, legacy, Config())
    assert _format_block(text, mixed, Config()) == "страна офиса не распознана"


def test_extra_any_preset_row_is_ignored():
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["scales"]["format"]["any"] = {"bad": None}
    errors, _ = validate_scoring_v2_split(cfg, {"p": profile()})
    assert not errors
