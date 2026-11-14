from dataclasses import replace
from types import SimpleNamespace

import pytest

from core import onboard_form as form
from core.config import Profile
from core.direction import MARKERS
from core.language_req import candidate_languages
from core.scoring_v2 import (
    EMPLOYMENT_PREFERENCES,
    FORMAT_PREFERENCES,
    GRADES,
    LOCATION_REGIONS,
    PLANK_CURRENCIES,
    REQUIRED_SCORING_FIELDS,
    missing_scoring_fields,
)


def refs():
    return form.Refs(
        known_countries=("Russia", "France", "Germany"),
        country_aliases={"Россия": "Russia", "Франция": "France", "Орёл": "Germany"},
        country_groups=("EU",), city_hints={"Paris": "France"},
        generic_keywords=frozenset({"менеджер"}),
        fx_to_usd={"USD": 1, "RUB": 0.01, "EUR": 1.1},
    )


def answers():
    return {
        "direction": form.DIRECTION_OTHER, "target_roles": ["Analyst"],
        "grade": "middle", "adjacent_roles": [], "filter_keywords": ["analytics"],
        "format_preference": "remote_only", "location_country": "France",
        "relocation_ready": False, "citizenship": ["France"],
        "employment_preference": "contract",
        "salary_expectations": {"amount": 2000, "currency": "USD", "period": "month"},
        "languages": ["английский B2"],
    }


def test_fields_and_coverage():
    keys = [
        "direction", "target_roles", "grade", "adjacent_roles", "filter_keywords", "format_preference",
        "location_country", "relocation_ready", "citizenship", "employment_preference", "salary_expectations",
        "languages",
    ]
    assert [f.key for f in form.FIELDS] == keys
    assert len(set(keys)) == len(keys)
    assert all(f.title and f.question and f.max_attempts == 3 for f in form.FIELDS)
    assert {f.key for f in form.FIELDS if f.llm_check} == {"target_roles", "adjacent_roles"}
    assert {key for f in form.FIELDS for key in f.covers} == set(REQUIRED_SCORING_FIELDS)
    assert [f.key for f in form.active_fields({})] == keys
    with pytest.raises(KeyError):
        form.field_by_key("unknown")


def test_button_options_and_validation(monkeypatch):
    grade = form.field_by_key("grade")
    assert set(form.GRADE_LABELS) <= set(GRADES)
    assert [o.value for o in grade.options()] == list(GRADES)
    assert grade.options()[-1].value == "c_level"
    monkeypatch.delitem(form.GRADE_LABELS, "c_level")
    assert "c_level" not in [o.value for o in grade.options()]
    monkeypatch.setitem(form.GRADE_LABELS, "invalid", "Invalid")
    with pytest.raises(ValueError):
        grade.options()
    assert set(form.FORMAT_LABELS) == set(FORMAT_PREFERENCES)
    assert set(form.EMPLOYMENT_LABELS) == set(EMPLOYMENT_PREFERENCES)
    assert "Контракт" in [o.label for o in form.field_by_key("employment_preference").options()]
    assert isinstance(form.field_by_key("format_preference").validate("bad", refs()), form.Reject)
    assert form.field_by_key("format_preference").validate("hybrid", refs()) == "hybrid"


def test_direction_round_trip():
    item = form.field_by_key("direction")
    options = item.options()
    assert options[-1] == form.Option(form.DIRECTION_OTHER, "Другое")
    assert all(o.value in MARKERS for o in options[:-1])
    assert "mixed" not in [o.value for o in options]
    profile = {}
    item.store(profile, form.DIRECTION_OTHER)
    assert item.read(profile) == form.DIRECTION_OTHER
    assert profile["direction"] == "" and profile["scoring"]["preset"] == "neutral"
    assert "preset" not in missing_scoring_fields(Profile.model_validate(profile))
    direction = options[0].value
    item.store(profile, direction)
    assert item.read(profile) == direction and "preset" not in profile["scoring"]
    Profile.model_validate(profile)


def test_direction_change_invalidates_preset():
    item = form.field_by_key("direction")
    other = next(direction for direction in MARKERS if direction != "hr")
    profile = {"direction": "hr", "scoring": {"preset": "hr"}}
    item.store(profile, "hr")
    assert profile["scoring"]["preset"] == "hr"
    item.store(profile, other)
    assert "preset" not in profile["scoring"]
    profile["scoring"]["preset"] = form.FALLBACK_PRESET
    item.store(profile, other)
    assert "preset" not in profile["scoring"]


@pytest.mark.parametrize("malformed", [None, "bad", [], 42])
@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("direction", "hr", {}),
        ("grade", "middle", {"grade": "middle"}),
        ("location_country", "France", {"location_country": "France", "location_region": form.region_for("France")}),
        ("salary_expectations", {"amount": 2000}, {"salary_expectations": [{"amount": 2000}]}),
    ],
)
def test_stores_replace_malformed_scoring(malformed, key, value, expected):
    original = {"scoring": malformed}
    result = form.apply_answers(original, {key: value})
    assert result["scoring"] == expected
    assert original["scoring"] == malformed


def test_salary_read_rejects_unknown_period():
    salary = form.field_by_key("salary_expectations")
    plank = {"amount": 2000, "currency": "USD", "period": "week"}
    assert salary.read({"scoring": {"salary_expectations": [plank]}}) is None
    plank["period"] = "hour"
    assert salary.read({"scoring": {"salary_expectations": [plank]}}) == plank


@pytest.mark.parametrize("text", ["English B2 C1", "английский B2 родной"])
def test_languages_reject_multiple_levels(text):
    assert isinstance(form.parse_languages(text), form.Reject)


@pytest.mark.parametrize("text", ["0.500 USD", "0,5 USD"])
def test_salary_zero_integer_part_is_decimal(text):
    follow = form.parse_salary(text, refs())
    assert isinstance(follow, form.FollowUp)
    assert follow.step == form.FOLLOWUP_CONFIRM_AMOUNT
    assert follow.value == {"amount": 0.5, "currency": "USD", "period": "month"}
    assert form.parse_salary("1.500 USD", refs())["amount"] == 1500


def test_parse_list():
    assert form.parse_list(" Alpha,beta; ALPHA\n  two   words ", limit=3) == ["Alpha", "beta", "two words"]
    for text in ("", ",;", "a", "toolong", "http://x", "https://x", "www.x", "t.me/a", "example.com/path", "@name"):
        assert isinstance(form.parse_list(text, limit=3, max_len=6), form.Reject)
    assert isinstance(form.parse_list("aa,bb", limit=1), form.Reject)
    assert isinstance(form.parse_list(None, limit=1), form.Reject)
    assert "ab" in form.parse_list("ab", limit=1, min_len=3).reason
    assert "1" in form.parse_list("aa,bb", limit=1).reason


def test_keywords_and_limit():
    assert isinstance(form.validate_keywords(["hr"], ()), form.Reject)
    accepted = ["HR", "QA", "C++", "1C", "ИТ", "word", "менеджер по подбору"]
    assert form.validate_keywords(accepted, {"менеджер"}) == accepted
    rejected = form.validate_keywords(["hr", "менеджер"], {"МЕНЕДЖЕР"})
    assert "hr" in rejected.reason and "менеджер" in rejected.reason
    assert form.validate_keywords(["менеджер"], ()) == ["менеджер"]
    parse = form.field_by_key("filter_keywords").parse
    assert isinstance(parse(",".join(f"keyword{i}" for i in range(61)), refs()), form.Reject)


def test_countries():
    r = refs()
    assert form.resolve_country(" france ", r) == "France"
    assert form.resolve_country("РОССИЯ", r) == "Russia"
    assert form.resolve_country("орел", r) == "Germany"
    assert "France" in form.resolve_country("Frnce", r).suggestions
    assert form.resolve_country("Paris", r).suggestions == ("France",)
    assert isinstance(form.resolve_country("EU", r), form.Reject)
    assert form.resolve_country("EU", r, allow_groups=True) == "EU"
    assert form.resolve_countries("France, Франция, EU", r, allow_groups=True) == ["France", "EU"]
    assert "unknown" in form.resolve_countries("France, unknown", r).reason
    assert form.region_for("Russia") == "ru"
    assert form.region_for("France") == "abroad"
    assert {form.region_for("Russia"), form.region_for("France")} <= set(LOCATION_REGIONS)


@pytest.mark.parametrize("text,amount,currency", [
    ("2000 USD", 2000, "USD"), ("2 000 usd", 2000, "USD"),
    ("150000 руб", 150000, "RUB"), ("$3000", 3000, "USD"),
    ("2,000.50 USD", 2000.5, "USD"), ("2\u2009000 EUR", 2000, "EUR"),
])
def test_salary_valid(text, amount, currency):
    assert form.parse_salary(text, refs()) == {"amount": amount, "currency": currency, "period": "month"}


def test_salary_verdicts():
    r = refs()
    follow = form.parse_salary("2000", r)
    assert follow == form.FollowUp(form.FOLLOWUP_CURRENCY, 2000, PLANK_CURRENCIES)
    for text in ("2000 GBP", "2000 тенге", "2000-3000 USD", "0 USD", "-20 USD", "USD"):
        assert isinstance(form.parse_salary(text, r), form.Reject)
    for text in ("99 USD", "100001 USD", "9000 руб"):
        follow = form.parse_salary(text, r)
        assert follow.step == form.FOLLOWUP_CONFIRM_AMOUNT and follow.options == ("yes", "no")
        assert form.parse_salary(text, r, confirmed=True) == follow.value
    assert isinstance(form.parse_salary("1 USDT", r), dict)
    assert isinstance(form.salary_with_currency(1, "USD", r), form.FollowUp)
    assert isinstance(form.salary_with_currency(1, "GBP", r), form.Reject)
    assert isinstance(form.salary_with_currency(-1, "USD", r), form.Reject)


def test_languages():
    assert form.parse_languages("русский родной, английский В2") == ["русский родной", "английский B2"]
    assert form.parse_languages("Klingon C1") == ["Klingon C1"]
    follow = form.parse_languages("English, русский родная")
    assert follow.step == form.FOLLOWUP_LANGUAGE_LEVEL
    assert follow.value == [("английский", None), ("русский", "родной")]
    assert follow.options == form.LANGUAGE_LEVELS
    assert isinstance(form.parse_languages("B2"), form.Reject)
    assert form.format_languages([("английский", "B2")]) == ["английский B2"]
    assert isinstance(form.format_languages([("английский", "B3")]), form.Reject)
    assert "en" in candidate_languages(SimpleNamespace(languages=form.parse_languages("English B2")))


def test_adjacent_and_roles():
    assert form.adjacent_with_pct([]) == []
    assert form.adjacent_with_pct([("Analyst", 60)]) == [{"name": "Analyst", "pct": 60}]
    assert isinstance(form.adjacent_with_pct([("Analyst", 30)]), form.Reject)
    assert form.merge_roles(["Analyst"], ["analyst", "Аналитик"]) == ["Analyst", "Аналитик"]


def test_profile_round_trip_and_summary():
    assert form.missing_fields({}) == [f.key for f in form.FIELDS]
    original = {"scoring": {"unrelated": [1]}}
    profile = form.apply_answers(original, answers())
    assert original == {"scoring": {"unrelated": [1]}}
    assert form.missing_fields(profile) == []
    parsed = Profile.model_validate(profile)
    assert form.missing_fields(parsed) == []
    assert missing_scoring_fields(parsed) == []
    values = form.profile_values(parsed)
    lines = form.summary_lines(values)
    assert len(lines) == len(form.FIELDS)
    assert all(line.startswith(field.title + ": ") for line, field in zip(lines, form.FIELDS, strict=True))
    assert "Переезд: Нет" in lines and "Соседние должности: Нет таких" in lines
    assert all(form.NOT_FILLED in line for line in form.summary_lines({}))
    assert form.field_by_key("salary_expectations").render({"amount": 2000.0, "currency": "USD"}) == "2000 USD"
    assert form.field_by_key("adjacent_roles").read({"scoring": {"adjacent_roles": []}}) == []
    assert form.field_by_key("adjacent_roles").read({"scoring": {"adjacent_roles": ["bad"]}}) is None
    assert form.field_by_key("relocation_ready").read({"scoring": {"relocation_ready": []}}) is None
    invalid_salary = {"scoring": {"salary_expectations": [{"amount": True, "currency": "USD", "period": "month"}]}}
    assert form.field_by_key("salary_expectations").read(invalid_salary) is None
    assert form.missing_fields({"scoring": "bad"})


def test_question_prefill():
    item = form.field_by_key("target_roles")
    assert "Analyst" in form.question_text(item, {"target_roles": ["Analyst"]})
    assert form.question_text(item, {}) == item.question_no_prefill
    assert all("{prefill}" not in form.question_text(field, {}) for field in form.FIELDS)


def test_required_readiness(monkeypatch):
    keys = [field.key for field in form.FIELDS]
    assert form.unfilled_required({}) == keys
    assert not form.can_finish({})
    values = answers()
    assert form.unfilled_required(values) == []
    assert form.can_finish(values)
    values["grade"] = None
    assert form.unfilled_required(values) == ["grade"]
    assert not form.can_finish(values)
    monkeypatch.setattr(form, "FIELDS", tuple(
        replace(field, required=False) if field.key == "grade" else field for field in form.FIELDS
    ))
    assert form.can_finish(values)


def test_inactive_field_is_ignored(monkeypatch):
    monkeypatch.setattr(form, "FIELDS", tuple(
        replace(field, condition=lambda draft: False) if field.key == "grade" else field
        for field in form.FIELDS
    ))
    assert not any(line.startswith("Уровень:") for line in form.summary_lines({}))
    assert "grade" not in form.unfilled_required({})
    assert "grade" not in form.missing_fields({})


def test_country_examples_and_storage():
    for r, example in ((refs(), "Russia"), (form.Refs(), "название страны")):
        assert form.resolve_country("unknown", r).example == example
        assert form.resolve_country(None, r).example == example
        assert form.resolve_countries("", r).example == example
        assert form.resolve_countries("unknown", r).example == example
    country = form.field_by_key("location_country")
    for value, region in (("Russia", "ru"), ("France", "abroad")):
        profile = {}
        country.store(profile, value)
        assert profile["scoring"] == {"location_country": value, "location_region": region}


def test_salary_punctuation_and_currency_rejections():
    for text, amount, currency in (
        ("150000 руб.", 150000, "RUB"),
        ("2000 USD.", 2000, "USD"),
        ("2000$", 2000, "USD"),
        ("2000 USD,", 2000, "USD"),
    ):
        assert form.parse_salary(text, refs()) == {"amount": amount, "currency": currency, "period": "month"}
    assert "Поддерживаются валюты" in form.parse_salary("2000 USD/мес", refs()).reason
    assert "одну валюту" in form.parse_salary("2000 USD EUR", refs()).reason
    assert form.parse_salary("1 USDT", form.Refs()) == {"amount": 1, "currency": "USDT", "period": "month"}


def test_adjacent_prefill_and_invalid_percentages():
    item = form.field_by_key("adjacent_roles")
    assert form.question_text(item, {"scoring": {"adjacent_roles": []}}) == item.question_no_prefill
    for pct in (150, True):
        assert item.read({"scoring": {"adjacent_roles": [{"name": "Analyst", "pct": pct}]}}) is None


def test_language_dedup_and_salary_round_trip():
    assert form.parse_languages("English B2, английский C1") == ["английский B2"]
    salary = form.field_by_key("salary_expectations")
    plank = {"amount": 2000, "currency": "USD", "period": "month"}
    profile = {}
    salary.store(profile, plank)
    assert profile["scoring"]["salary_expectations"] == [plank]
    assert salary.read(profile) == plank


def test_apply_answers_skips_none():
    profile = {"scoring": {"grade": "senior"}}
    assert form.apply_answers(profile, {"grade": None}) == profile
