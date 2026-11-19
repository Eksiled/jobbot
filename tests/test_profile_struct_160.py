import logging
from types import SimpleNamespace

import pytest

import core.config as config
import core.text_gen as text_gen
from core.config import Config, Profile
from core.letter_guard import from_profile
from core.relocation import RELOC_ABROAD, RELOC_OK, RELOC_UNKNOWN, relocation_verdict
from core.scoring_v2 import profile_country
from core.text_gen import (
    _code_lines,
    _matching_fields,
    build_textgen,
    render_profile,
    render_profile_for_letter,
)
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


def test_render_country_names_and_relocation():
    names = {"Serbia": "Сербия", "Georgia": "Грузия", "EU": "Евросоюз"}
    profile = Profile(scoring={"location_country": "Serbia",
                               "relocation_ready": ["Georgia", "EU", "Unknown", " ", None]})
    rendered = render_profile(profile, country_names=names)
    assert "Страна проживания: Сербия" in rendered
    assert "Готов к переезду: Грузия, Евросоюз, Unknown" in rendered
    assert "Страна проживания: Serbia" in render_profile(profile)
    assert "Страна проживания: Serbia" in render_profile(profile, country_names={"EU": "Евросоюз"})
    assert "Готов к переезду: Georgia, EU, Unknown" in render_profile(profile)


def test_render_custom_country_groups_and_deduplicate():
    profile = Profile(scoring={"relocation_ready": ["bAlKaNs", "EU", "Unknown", "Serbia", "Balkans", "Bad"]})
    names = {"Serbia": "Сербия", "EU": "Евросоюз"}
    groups = {"Balkans": ["Serbia", "Montenegro"], "EU": ["Serbia"], "Bad": "Serbia"}
    rendered = render_profile(profile, country_names=names, country_groups=groups)
    assert "Готов к переезду: Сербия, Montenegro, Евросоюз, Unknown, Bad" in rendered


def test_render_country_names_case_insensitive_with_exact_key_precedence():
    profile = Profile(scoring={"location_country": "sErBiA",
                               "relocation_ready": ["eu", "bAlKaNs", "SERBIA"]})
    names = {"Serbia": "Сербия", "EU": "Евросоюз"}
    groups = {"EU": ["France"], "Balkans": ["sErBiA", "Montenegro"]}
    rendered = render_profile(profile, country_names=names, country_groups=groups)
    assert "Страна проживания: Сербия" in rendered
    assert "Готов к переезду: Евросоюз, Сербия, Montenegro" in rendered
    assert "France" not in rendered

    exact = render_profile(Profile(scoring={"location_country": "EU", "relocation_ready": ["EU"]}),
                           country_names={"EU": "first", "eu": "second"})
    assert "Страна проживания: first" in exact
    assert "Готов к переезду: first" in exact


@pytest.mark.parametrize("scoring", [{}, {"relocation_ready": []}, {"relocation_ready": False},
                                     {"relocation_ready": "Georgia"}, {"relocation_ready": [None, "  "]}])
def test_render_omits_invalid_or_empty_relocation(scoring):
    assert "Готов к переезду:" not in render_profile(Profile(scoring=scoring))


def test_factory_country_names_reach_match_prompt(monkeypatch):
    generator = build_textgen(config.ModelsCfg(provider="anthropic"),
                              SimpleNamespace(anthropic_api_key="test"),
                              country_names_ru={"Serbia": "Сербия", "EU": "Евросоюз"},
                              country_groups={"Balkans": ["Serbia", "Montenegro"]})
    assert generator is not None
    prompts = []

    def fake_call(model, prompt, **kwargs):
        prompts.append(prompt)
        return "80\nПодходит"

    monkeypatch.setattr(generator, "_call", fake_call)
    generator.match_score("Vacancy", Profile(scoring={"location_country": "Serbia", "relocation_ready": ["Balkans", "EU"]}))
    assert "Страна проживания: Сербия" in prompts[0]
    assert "Готов к переезду: Сербия, Montenegro, Евросоюз" in prompts[0]


@pytest.mark.parametrize("method", ["analyze_vacancy", "extract_match_facts", "recruiter_doubts"])
def test_factory_country_names_reach_other_prompts(monkeypatch, method):
    generator = build_textgen(config.ModelsCfg(provider="anthropic"),
                              SimpleNamespace(anthropic_api_key="test"),
                              country_names_ru={"Serbia": "Сербия", "EU": "Евросоюз"})
    assert generator is not None
    prompts = []

    def fake_call(model, prompt, **kwargs):
        prompts.append(prompt)
        return '{"score": 80, "reason": "Подходит"}' if method == "analyze_vacancy" else "[]"

    monkeypatch.setattr(generator, "_call", fake_call)
    profile = Profile(scoring={"location_country": "Serbia", "relocation_ready": ["EU"]})
    getattr(generator, method)("Vacancy", profile)
    assert len(prompts) == 1
    assert "Страна проживания: Сербия" in prompts[0]
    assert "Готов к переезду: Евросоюз" in prompts[0]


def test_factory_passes_country_names_to_fallback(monkeypatch):
    def fake_provider(**kwargs):
        return SimpleNamespace(fallback=kwargs.get("fallback"))

    monkeypatch.setattr(text_gen, "TextGen", fake_provider)
    names = {"Serbia": "Сербия", "EU": "Евросоюз"}
    groups = {"Balkans": ["Serbia", "Montenegro"]}
    generator = build_textgen(config.ModelsCfg(provider="deepseek"),
                              SimpleNamespace(deepseek_api_key="test"), country_names_ru=names,
                              country_groups=groups)
    assert generator is not None
    assert generator.fallback is not None
    assert generator.country_names_ru == names
    assert generator.fallback.country_names_ru == names
    assert generator.country_groups == groups
    assert generator.fallback.country_groups == groups


@pytest.mark.parametrize("invalid", [None, [1, 2], "invalid", 42])
def test_factory_normalizes_non_mapping_country_config(monkeypatch, invalid):
    monkeypatch.setattr(text_gen, "TextGen", lambda **kwargs: SimpleNamespace(fallback=kwargs.get("fallback")))
    generator = build_textgen(config.ModelsCfg(provider="deepseek"),
                              SimpleNamespace(deepseek_api_key="test"),
                              country_names_ru=invalid, country_groups=invalid)
    assert generator.country_names_ru == {}
    assert generator.country_groups == {}
    assert generator.fallback.country_names_ru == {}
    assert generator.fallback.country_groups == {}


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
    saved = final_profile_over(base, draft)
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
