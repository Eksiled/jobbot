import logging
from types import SimpleNamespace

import pytest

import core.config as config
from core.config import Config, Profile
from core.letter_guard import from_profile
from core.relocation import RELOC_ABROAD, RELOC_OK, RELOC_UNKNOWN, relocation_verdict
from core.scoring_v2 import profile_country
from core.text_gen import _code_lines, _matching_fields, render_profile, render_profile_for_letter
from part_onboard.form_flow import build_refs
from part_onboard.form_state import final_profile_over


def test_legacy_profile_keys_are_discarded_and_warn_once(monkeypatch, caplog):
    monkeypatch.setattr(config, "_warned_obsolete_profile_keys", set())
    legacy = {"location": "Belgrade", "salary_expectation": "old", "seniority": "Lead"}
    with caplog.at_level(logging.WARNING, logger="core.config"):
        profiles = [Profile.model_validate(legacy) for _ in range(2)]
    for profile in profiles:
        assert not set(legacy) & (profile.model_extra or {}).keys()
        assert all(not hasattr(profile, key) for key in legacy)
    assert len(caplog.records) == 3
    assert all(sum(repr(key) in record.message for record in caplog.records) == 1 for key in legacy)
    assert legacy["location"] == "Belgrade"


@pytest.mark.parametrize(("value", "expected"), [(" Serbia ", "Serbia"), (None, ""), ([], ""), ("  ", "")])
def test_profile_country(value, expected):
    assert profile_country(Profile(scoring={"location_country": value})) == expected
    assert profile_country(SimpleNamespace()) == ""


def test_questionnaire_country_drives_relocation():
    country = profile_country(Profile(scoring={"location_country": "Serbia"}))
    assert relocation_verdict("Работа в офисе в Белграде", country) == RELOC_OK
    assert relocation_verdict("Работа в офисе в Берлине", country) == RELOC_ABROAD
    assert relocation_verdict("Работа в офисе в Берлине", profile_country(Profile())) == RELOC_UNKNOWN


def test_render_structured_profile_and_grade():
    profile = Profile(scoring={"location_country": "Serbia", "grade": ["junior", "lead"],
        "salary_expectations": [{"amount": 2000, "currency": "USD", "period": "month"},
                                {"amount": 150000, "currency": "RUB", "period": "year"},
                                {"amount": -1, "currency": "USD", "period": "month"}]})
    rendered = render_profile(profile)
    assert "Страна проживания: Serbia" in rendered
    assert "от 2000 USD/мес; от 150000 RUB/год" in rendered
    assert "Ожидания по зарплате" not in render_profile(profile, include_salary=False)
    assert "Страна проживания" not in render_profile_for_letter(profile)
    assert _matching_fields(profile)["seniority"] == "Junior, Lead"
    assert _matching_fields(Profile())["seniority"] == "учитывай профиль кандидата"


def test_salary_numbers_are_not_letter_facts():
    profile = Profile(summary="Led 12 projects", scoring={"salary_expectations": [
        {"amount": 1500000, "currency": "USD", "period": "year"}]})
    guard = from_profile(profile)
    assert not guard.check("Led 12 projects")
    assert any("1500000" in violation for violation in guard.check("Expected 1500000"))


def test_render_salary_without_exponent():
    profile = Profile(scoring={"salary_expectations": [
        {"amount": 1500000, "currency": "USD", "period": "year"},
        {"amount": 0.0000015, "currency": "USD", "period": "hour"}]})
    rendered = render_profile(profile)
    assert "1500000 USD/год" in rendered
    assert "0.0000015 USD/час" in rendered


@pytest.mark.parametrize("redo", [True, False])
def test_questionnaire_save_removes_legacy_keys(redo):
    base = {"location": "old", "salary_expectation": "old", "seniority": "old", "summary": "keep"}
    draft = {"answers": {"location_country": "Armenia"}, "redo": redo, "kept_current": []}
    saved = final_profile_over(base, draft, build_refs(Config()))
    assert not {"location", "salary_expectation", "seniority"} & saved.keys()
    assert saved["summary"] == "keep"
    assert saved["scoring"]["location_country"] == "Armenia"
    assert base["location"] == "old"


def test_underfilled_warning_names_questionnaire_grade(monkeypatch, caplog):
    import core.text_gen as text_gen

    monkeypatch.setattr(text_gen, "_warned_underfilled", set())
    profile = Profile(target_sphere="Engineering", relevant_examples=["Engineer"], reject_examples=["Sales"])
    with caplog.at_level(logging.WARNING, logger="jobbot"):
        _matching_fields(profile)
    assert "scoring.grade" in caplog.text


def test_letter_location_requires_phrase_and_keeps_remote():
    profile = Profile(scoring={"location_country": "Serbia", "format_preference": "remote_only"})
    remote = _code_lines(profile, "Удалённая работа", russian=True, cfg=Config())
    assert remote and "Рассматриваю удалённую" in remote[0] and "Нахожусь" not in remote[0]
    profile.location_phrase_ru = "в Белграде"
    assert "Нахожусь в Белграде" in _code_lines(profile, "Удалённая работа", russian=True, cfg=Config())[0]
    assert "релокацией" in _code_lines(profile, "Работа в офисе в Берлине", russian=True, cfg=Config())[0]
    profile.location_phrase_ru = ""
    assert _code_lines(profile, "Работа в офисе в Берлине", russian=True, cfg=Config()) == []
