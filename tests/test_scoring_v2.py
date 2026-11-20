"""Скоринг v2: чистый движок весов (core/scoring_v2.py)."""
import copy
import logging
from pathlib import Path

import pytest
import yaml

from core.config import Config, Profile
from core.scoring_v2 import (
    BONUSES,
    CRITERIA,
    CriterionScore,
    Preset,
    ScoringProfile,
    V2Result,
    effective_scoring,
    resolve_preset,
    score_v2,
    validate_scoring_v2,
)

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"

SCORING = {
    "preset": "hr",
    "grade": "lead",
    "location_region": "abroad",
    "location_country": "Serbia",
    "format_preference": "remote_only",
    "employment_preference": "full_time",
    "relocation_ready": ["Cyprus", "EU"],
    "salary_expectations": [
        {"amount": 1500, "currency": "USD", "period": "month"},
        {"amount": 120000, "currency": "RUB", "period": "month"},
    ],
    "adjacent_roles": [{"name": "HRBP / People Partner", "pct": 60}, {"name": "Talent Sourcer", "pct": 40}],
    "weight_overrides": {},
}


def _profile(**over) -> Profile:
    return Profile(scoring={**copy.deepcopy(SCORING), **over}, skills=["Python", "Executive Search"],
                   languages=["English"], citizenship=["Russia"], filter_keywords=["recruit"])


def test_unknown_language_counts_as_filled():
    from core.scoring_v2 import missing_scoring_fields

    profile = _profile()
    profile.languages = ["Klingon B2"]
    assert "languages" not in missing_scoring_fields(profile)


def _setup(cfg: Config | None = None, **over) -> tuple[ScoringProfile, Preset]:
    sp = effective_scoring(_profile(**over))
    preset = resolve_preset(cfg or Config(), sp)
    assert preset is not None
    return sp, preset


def _value(name: str, facts, cfg: Config | None = None, **over):
    sp, preset = _setup(cfg, **over)
    item = next(c for c in score_v2(facts, sp, preset).breakdown if c.name == name)
    return item.value


def _note(name: str, facts, **over) -> str:
    sp, preset = _setup(**over)
    return next(c for c in score_v2(facts, sp, preset).breakdown if c.name == name).note


# --------------------------- Публичный контракт ---------------------------
def test_public_names():
    assert CRITERIA == (
        "role_grade", "tasks", "format", "domain", "company_tier", "company_model",
        "employment", "currency", "stack",
    )
    assert BONUSES == ("relocation", "benefits")


def test_default_hr_weights():
    _, preset = _setup()
    assert preset.name == "hr"
    assert preset.weights == {
        "role_grade": 0.20, "tasks": 0.16, "format": 0.14, "domain": 0.10,
        "company_tier": 0.06, "company_model": 0.04, "employment": 0.04, "currency": 0.02, "stack": 0.02,
    }
    assert preset.bonuses == {"relocation": 0.07, "benefits": 0.02}


def test_result_shape_and_order():
    sp, preset = _setup()
    result = score_v2({"tasks_fit": 0.5}, sp, preset)
    assert isinstance(result, V2Result)
    assert [c.name for c in result.breakdown] == list(CRITERIA)
    assert all(isinstance(c, CriterionScore) for c in result.breakdown)


# --------------------------- Шкалы ---------------------------
@pytest.mark.parametrize("vacancy_grade,expected", [
    ("lead", 1.0), ("head", 0.7), ("senior", 0.6), ("c_level", 0.4), ("middle", 0.3), ("intern", 0.3),
    (None, 0.5), ("principal", 0.5), (5, 0.5),
])
def test_role_grade_target(vacancy_grade, expected):
    assert _value("role_grade", {"role_kind": "target", "vacancy_grade": vacancy_grade}) == expected


def test_role_grade_target_two_steps_above():
    assert _value("role_grade", {"role_kind": "target", "vacancy_grade": "lead"}, grade="middle") == 0.4
    assert _value("role_grade", {"role_kind": "target", "vacancy_grade": "head"}, grade="middle") == 0.4


def test_role_grade_unknown_grade_note():
    assert _note("role_grade", {"role_kind": "target"}) == "грейд не указан"
    assert _value("role_grade", {"role_kind": "target", "vacancy_grade": "lead"}, grade=None) == 0.5
    assert _note("role_grade", {"role_kind": "target", "vacancy_grade": "lead"}, grade=None) == "грейд не указан"


@pytest.mark.parametrize("adjacent_role,expected", [
    ("HRBP / People Partner", 0.6), ("  hrbp / people partner ", 0.6), ("Talent Sourcer", 0.4),
    ("HRBP", None), (None, None), ("", None), (["HRBP / People Partner"], None),
])
def test_role_grade_adjacent(adjacent_role, expected):
    assert _value("role_grade", {"role_kind": "adjacent", "adjacent_role": adjacent_role}) == expected


def test_role_grade_other_and_none():
    assert _value("role_grade", {"role_kind": "other", "vacancy_grade": "lead"}) == 0.0
    assert _value("role_grade", {}) is None
    assert _value("role_grade", {"role_kind": "weird"}) is None


@pytest.mark.parametrize("tasks_fit,expected", [
    (0.0, 0.0), (0.73, 0.73), (1, 1.0), (1.2, None), (-0.1, None), (True, None), ("0.5", None), (None, None),
    (float("nan"), None),
])
def test_tasks(tasks_fit, expected):
    assert _value("tasks", {"tasks_fit": tasks_fit}) == expected


@pytest.mark.parametrize("amount,expected", [(1800, 10), (1350, 10), (1200, 10), (1199, -10)])
def test_salary_ratio_bands(amount, expected):
    sp, preset = _setup()
    result = score_v2({"tasks_fit": 0.5, "salary_max": amount, "salary_currency": "USD", "salary_period": "month"}, sp, preset)
    assert result.salary_bonus == expected


@pytest.mark.parametrize("facts,expected,note", [
    ({}, 0, "зарплата не указана"),
    ({"salary_max": 1500, "salary_currency": "other"}, 0, "валюта зарплаты неизвестна"),
    ({"salary_max": 30000, "salary_currency": "USD"}, 0, "период з/п неясен"),
    ({"salary_max": 18000, "salary_currency": "USD", "salary_period": "year"}, 10, "зарплата соответствует ожиданиям или выше"),
    ({"salary_max": 5, "salary_currency": "USD", "salary_period": "hour"}, -10, "зарплата ниже ожиданий"),
    ({"salary_max": 1389, "salary_currency": "EUR"}, 10, "зарплата соответствует ожиданиям или выше"),
])
def test_salary_conversions_and_notes(facts, expected, note):
    sp, preset = _setup()
    result = score_v2({"tasks_fit": 0.5, **facts}, sp, preset)
    assert result.salary_bonus == expected and result.salary_note == note and note in result.reason


def test_salary_no_expectations_or_fx():
    sp, preset = _setup(salary_expectations=[])
    facts = {"tasks_fit": 0.5, "salary_max": 1500, "salary_currency": "USD"}
    assert score_v2(facts, sp, preset).salary_note == "ожидания по зарплате не заданы"
    cfg = Config()
    cfg.scoring_v2.fx_to_usd = {"USD": 1.0}
    sp, preset = _setup(cfg)
    assert score_v2({**facts, "salary_currency": "EUR"}, sp, preset).salary_note == "нет курса валюты"


def test_salary_max_preferred_and_min_only():
    sp, preset = _setup()
    facts = {"tasks_fit": 0.5, "salary_min": 1000, "salary_max": 1500, "salary_currency": "USD", "salary_period": "month"}
    assert score_v2(facts, sp, preset).salary_bonus == 10
    assert score_v2({k: v for k, v in facts.items() if k != "salary_max"}, sp, preset).salary_bonus == -10


@pytest.mark.parametrize("amount", [0, -1, True, "1500", float("nan")])
@pytest.mark.parametrize("field", ["salary_min", "salary_max"])
def test_salary_invalid_amount_is_missing(field, amount):
    sp, preset = _setup()
    result = score_v2({"tasks_fit": 0.5, field: amount, "salary_currency": "USD", "salary_period": "month"}, sp, preset)
    assert (result.salary_bonus, result.salary_note) == (0, "зарплата не указана")


def test_salary_usdt_matches_usd_plank():
    sp, preset = _setup(salary_expectations=[{"amount": 1500, "currency": "USD", "period": "month"}])
    result = score_v2({"tasks_fit": 0.5, "salary_max": 1200, "salary_currency": "USDT", "salary_period": "month"}, sp, preset)
    assert result.salary_bonus == 10


def test_salary_rub_plank_does_not_need_fx():
    cfg = Config()
    cfg.scoring_v2.fx_to_usd = {}
    sp, preset = _setup(cfg)
    result = score_v2({"tasks_fit": 0.5, "salary_max": 96000, "salary_currency": "RUB", "salary_period": "month"}, sp, preset)
    assert result.salary_bonus == 10


@pytest.mark.parametrize("amount,bonus", [(600, 10), (599, -10)])
def test_salary_eur_converts_against_usd_plank(amount, bonus):
    cfg = Config()
    cfg.scoring_v2.fx_to_usd = {"USD": 1.0, "EUR": 2.0}
    sp, preset = _setup(cfg, salary_expectations=[{"amount": 1500, "currency": "USD", "period": "month"}])
    result = score_v2({"tasks_fit": 0.5, "salary_max": amount, "salary_currency": "EUR", "salary_period": "month"}, sp, preset)
    assert result.salary_bonus == bonus


@pytest.mark.parametrize("plank", [
    {"amount": 18000, "currency": "USD", "period": "year"},
    {"amount": 10, "currency": "USD", "period": "hour"},
])
def test_salary_plank_period_normalisation(plank):
    sp, preset = _setup(salary_expectations=[plank])
    monthly = 1500 if plank["period"] == "year" else 1600
    for amount, bonus in [(monthly * 0.8, 10), (monthly * 0.8 - 1, -10)]:
        result = score_v2({"tasks_fit": 0.5, "salary_max": amount, "salary_currency": "USD", "salary_period": "month"}, sp, preset)
        assert result.salary_bonus == bonus


@pytest.mark.parametrize("period,amount,bonus", [
    ("year", 14400, 10), ("year", 14388, -10),
    ("hour", 7.5, 10), ("hour", 7.49, -10),
])
def test_salary_vacancy_period_conversion(period, amount, bonus):
    sp, preset = _setup()
    result = score_v2({"tasks_fit": 0.5, "salary_max": amount, "salary_currency": "USD", "salary_period": period}, sp, preset)
    assert result.salary_bonus == bonus


def test_salary_missing_vacancy_fx_warns(caplog):
    cfg = Config()
    cfg.scoring_v2.fx_to_usd = {"USD": 1.0}
    sp, preset = _setup(cfg, salary_expectations=[{"amount": 1500, "currency": "USD", "period": "month"}])
    with caplog.at_level(logging.WARNING):
        result = score_v2({"tasks_fit": 0.5, "salary_max": 1500, "salary_currency": "EUR", "salary_period": "month"}, sp, preset)
    assert (result.salary_bonus, result.salary_note) == (0, "нет курса валюты")
    assert any(record.levelno == logging.WARNING and "USD -> EUR" in record.message for record in caplog.records)


@pytest.mark.parametrize("amount,bonus,note", [
    (299, 0, "период з/п неясен"), (300, -10, "зарплата ниже ожиданий"),
    (7500, 10, "зарплата соответствует ожиданиям или выше"), (7501, 0, "период з/п неясен"),
])
def test_salary_period_guess_bounds(amount, bonus, note):
    sp, preset = _setup()
    result = score_v2({"tasks_fit": 0.5, "salary_max": amount, "salary_currency": "USD"}, sp, preset)
    assert (result.salary_bonus, result.salary_note) == (bonus, note)


def test_salary_period_guess_uses_preset_bounds():
    sp, preset = _setup()
    changed = copy.deepcopy(preset)
    changed.scales["salary"].update(period_guess_low=0.5, period_guess_high=2)
    for amount in (300, 7500):
        facts = {"tasks_fit": 0.5, "salary_max": amount, "salary_currency": "USD"}
        assert score_v2(facts, sp, preset).salary_note != "период з/п неясен"
        result = score_v2(facts, sp, changed)
        assert (result.salary_bonus, result.salary_note) == (0, "период з/п неясен")


def test_salary_low_ratio_and_bonus_values_use_preset():
    sp, preset = _setup()
    changed = copy.deepcopy(preset)
    changed.scales["salary"].update(low_ratio=0.9, bonus_match=7, bonus_below=-3)
    facts = {"tasks_fit": 0.5, "salary_max": 1200, "salary_currency": "USD", "salary_period": "month"}
    assert score_v2(facts, sp, preset).salary_bonus == 10
    assert score_v2({**facts, "salary_max": 1199}, sp, preset).salary_bonus == -10
    assert score_v2(facts, sp, changed).salary_bonus == -3
    assert score_v2({**facts, "salary_max": 1350}, sp, changed).salary_bonus == 7


@pytest.mark.parametrize("preference,expected", [
    ("remote_only", (1.0, 0.2, 0.1)), ("hybrid", (0.6, 1.0, 0.85)), ("office", (0.5, 0.9, 1.0)),
    ("any", (1.0, 1.0, 1.0)),
])
def test_format_matrix(preference, expected):
    got = tuple(_value("format", {"work_format": wf}, format_preference=preference)
                for wf in ("remote", "hybrid", "office"))
    assert got == expected


def test_format_none_cases():
    assert _value("format", {}) is None
    assert _value("format", {}, format_preference="hybrid") is None
    assert _value("format", {"work_format": "onsite"}) is None
    assert _value("format", {"work_format": "remote"}, format_preference=None) is None
    assert _note("format", {"work_format": "remote"}, format_preference=None) == ""


@pytest.mark.parametrize("preference", ["remote_only", "hybrid", "office", "any", None])
@pytest.mark.parametrize("facts", [{}, {"work_format": None}, {"work_format": "invalid"}])
def test_unknown_format(preference, facts):
    assert _value("format", facts, format_preference=preference) is None
    assert _note("format", facts, format_preference=preference) == "формат не указан"


@pytest.mark.parametrize("country,blocked", [
    ("Germany", False), ("germany ", False), ("Cyprus", False), ("georgia", True), ("Serbia", False),
    ("SERBIA", False), ("Russia", True), ("Turkey", True), ("United Kingdom", True),
])
def test_format_office_country(country, blocked):
    facts = {"work_format": "office", "office_country": country}
    value = _value("format", facts, format_preference="office")
    assert value == (0.0 if blocked else 1.0)
    assert bool(_note("format", facts, format_preference="office")) is blocked


def test_format_office_country_hybrid_and_remote():
    assert _value("format", {"work_format": "hybrid", "office_country": "Russia"}, format_preference="any") == 0.0
    # Удалёнка: страна офиса не важна.
    assert _value("format", {"work_format": "remote", "office_country": "Russia"}) == 1.0
    # Страна не указана / мусор — обычная матрица.
    assert _value("format", {"work_format": "office", "office_country": None}) == 0.1
    assert _value("format", {"work_format": "office", "office_country": ["Russia"]}) == 0.1


def test_format_country_groups_from_config():
    cfg = Config()
    cfg.scoring_v2.country_groups = {"eu": ["Germany"], "CIS": ["Kazakhstan"]}
    facts = {"work_format": "office", "office_country": "Kazakhstan"}
    assert _value("format", facts, cfg=cfg) == 0.0
    assert _value("format", facts, cfg=cfg, relocation_ready=["cis"]) == 0.1
    assert _value("format", {"work_format": "office", "office_country": "France"}, cfg=cfg) == 0.0


@pytest.mark.parametrize("domain,expected", [
    ("crypto", 1.0), ("fintech", 1.0), ("hft", 1.0), ("web3", 1.0), ("it", 0.6), ("igaming", 0.5),
    ("affiliate", 0.5), ("other", 0.3), (None, None), ("gamedev", None),
])
def test_domain(domain, expected):
    assert _value("domain", {"domain": domain}) == expected


def test_domain_tiers_profile_override():
    assert _value("domain", {"domain": "igaming"}, domain_tiers={"igaming": 0.9}) == 0.9
    assert _value("domain", {"domain": "it"}, domain_tiers={"igaming": 0.9}) == 0.6


@pytest.mark.parametrize("tier,expected", [
    ("faang", 1.0), ("mid", 0.8), ("corp_venture", 0.65), ("corporate", 0.55), ("startup", 0.4),
    ("government", 0.2), (None, None), ("unicorn", None),
])
def test_company_tier(tier, expected):
    assert _value("company_tier", {"company_tier": tier}) == expected


@pytest.mark.parametrize("domain,expected", [
    ("crypto", 0.25), ("web3", 0.25), ("igaming", 0.25), ("fintech", 0.4), (None, 0.4),
])
def test_company_tier_startup_risk(domain, expected):
    assert _value("company_tier", {"company_tier": "startup", "domain": domain}) == pytest.approx(expected)


def test_company_tier_risk_only_for_startup_and_clamped():
    assert _value("company_tier", {"company_tier": "mid", "domain": "crypto"}) == 0.8
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["scales"]["company_tier"]["startup"] = 0.1
    assert _value("company_tier", {"company_tier": "startup", "domain": "crypto"}, cfg=cfg) == 0.0


@pytest.mark.parametrize("model,expected", [
    ("product", 1.0), ("outsource", 0.3), ("outstaff", 0.3), ("agency", 0.5), (None, None), ("saas", None),
])
def test_company_model(model, expected):
    assert _value("company_model", {"company_model": model}) == expected


@pytest.mark.parametrize("facts,expected", [
    ({"employment": "full_time"}, 1.0),
    ({"employment": "contract", "contract_months": 3}, 0.8),
    ({"employment": "contract", "contract_months": 12}, 0.8),
    ({"employment": "contract", "contract_months": 2}, 0.4),
    ({"employment": "contract", "contract_months": 0}, 0.4),
    ({"employment": "project"}, 0.4),
    ({"employment": "part_time"}, 0.2),
    ({"employment": "contract"}, 0.0),
    ({"employment": "contract", "contract_months": None}, 0.0),
    ({"employment": "contract", "contract_months": True}, 0.0),
    ({"employment": "contract", "contract_months": "6"}, 0.0),
    ({"employment": "contract", "contract_months": -1}, 0.0),
    ({}, None),
    ({"employment": "freelance"}, None),
])
def test_employment(facts, expected):
    assert _value("employment", facts) == expected


def test_employment_unknown_months_note():
    assert _note("employment", {"employment": "contract"}) == "срок контракта не указан"
    assert _note("employment", {"employment": "contract", "contract_months": 6}) == ""


@pytest.mark.parametrize("region,kind,expected", [
    ("abroad", "fiat_foreign", 1.0), ("abroad", "crypto", 0.7), ("abroad", "rub", 0.3),
    ("ru", "rub", 1.0), ("ru", "fiat_foreign", 0.7), ("ru", "crypto", 0.4),
    ("abroad", None, None), ("abroad", "gold", None), (None, "rub", None),
])
def test_currency(region, kind, expected):
    assert _value("currency", {"pay_currency_kind": kind}, location_region=region) == expected


@pytest.mark.parametrize("stack,expected", [
    (["Python", "SQL"], 0.5), ([" python ", "EXECUTIVE SEARCH"], 1.0), (["Go"], 0.0),
    (["Python", "python", "Go"], 0.5), (["Python", "", None, 5], 1.0),
    ([], None), (["", "  "], None), (None, None), ("Python", None), ({"Python": 1}, None),
])
def test_stack(stack, expected):
    assert _value("stack", {"stack_vacancy": stack}) == expected


def test_stack_needs_profile_skills():
    sp = effective_scoring(Profile(scoring={**copy.deepcopy(SCORING), 'format_preference': 'any'}))
    preset = resolve_preset(Config(), sp)
    result = score_v2({"stack_vacancy": ["Python"]}, sp, preset)
    assert result.breakdown[-1].value is None
    assert result.score is None  # одна «зарплата не указана» данными не считается


# --------------------------- Математика ---------------------------
def test_normalization_keeps_missing_weights():
    sp, preset = _setup(format_preference='any')
    # Отсутствующие критерии сохраняют свой вес в нормировке.
    result = score_v2({"tasks_fit": 1.0, "domain": "it"}, sp, preset)
    expected = (0.16 * 1.0 + 0.10 * 0.6) / 0.78 * 100
    assert result.raw == pytest.approx(expected)
    assert result.score == round(expected)
    by_name = {c.name: c for c in result.breakdown}
    assert by_name["tasks"].contribution == pytest.approx(0.16 / 0.78 * 100)
    assert by_name["format"].value is None and by_name["format"].contribution == 0.0
    assert sum(c.contribution for c in result.breakdown) == pytest.approx(result.raw)


def test_single_criterion_uses_full_weight_sum():
    sp, preset = _setup(salary_expectations=[], format_preference='any')
    # Известны только задачи.
    result = score_v2({"tasks_fit": 0.4, "salary_max": 100, "salary_currency": "USD"}, sp, preset)
    assert result.raw == pytest.approx(0.16 * 0.4 / 0.78 * 100)
    assert result.score == 8
    only_tasks = score_v2({"tasks_fit": 1.0}, sp, preset)
    assert only_tasks.raw == pytest.approx(0.16 / 0.78 * 100)


def test_all_none_gives_none_score_not_zero():
    sp, preset = _setup(salary_expectations=[], format_preference='any')
    result = score_v2({"salary_max": 100, "salary_currency": "USD", "benefits": True, "detail_level": "empty"},
                      sp, preset)
    assert result.score is None and result.raw is None and result.cap is None
    assert result.bonuses == {}
    assert all(c.value is None and c.contribution == 0.0 for c in result.breakdown)
    assert "нет данных для оценки" in result.reason


def test_zero_weight_sum_gives_none():
    sp, preset = _setup(weight_overrides={"tasks": 0}, format_preference="any")
    result = score_v2({"tasks_fit": 1.0, "salary_max": 1, "salary_currency": "other"}, sp, preset)
    assert result.score is None and result.raw is None


FULL_FACTS = {
    "role_kind": "target", "vacancy_grade": "lead", "tasks_fit": 1.0, "company_tier": "faang",
    "company_model": "product", "domain": "crypto", "work_format": "remote", "salary_max": 3000,
    "salary_currency": "USD", "salary_period": "month", "pay_currency_kind": "fiat_foreign",
    "employment": "full_time", "stack_vacancy": ["Python"], "detail_level": "full",
}


def test_perfect_vacancy_is_100_and_clamped_with_bonuses():
    sp, preset = _setup()
    result = score_v2(FULL_FACTS, sp, preset)
    assert result.raw == pytest.approx(100.0) and result.score == 100 and result.cap is None
    result = score_v2({**FULL_FACTS, "relocation_offered": True, "benefits": True}, sp, preset)
    assert result.score == 100
    assert result.bonuses == pytest.approx({"relocation": 7.0, "benefits": 2.0})


def test_bonuses_added_on_top():
    sp, preset = _setup(salary_expectations=[], format_preference="any")
    base = {"tasks_fit": 0.5, "salary_max": 1, "salary_currency": "other"}
    assert score_v2(base, sp, preset).score == 10
    result = score_v2({**base, "relocation_offered": True}, sp, preset)
    assert result.score == 17 and result.raw == pytest.approx(0.08 / 0.78 * 100)
    assert result.bonuses == pytest.approx({"relocation": 7.0})
    result = score_v2({**base, "relocation_offered": True, "benefits": True}, sp, preset)
    assert result.score == 19
    # Только строгое True: 1 / "yes" / False бонуса не дают.
    for junk in (1, "yes", False, None):
        result = score_v2({**base, "relocation_offered": junk, "benefits": junk}, sp, preset)
        assert result.score == 10 and result.bonuses == {}


@pytest.mark.parametrize("detail,expected_score,expected_cap", [
    ("empty", 100, None), ("medium", 70, 70), ("full", 100, None), (None, 100, None), ("huge", 100, None),
])
def test_detail_cap_after_bonuses(detail, expected_score, expected_cap):
    sp, preset = _setup()
    result = score_v2({**FULL_FACTS, "detail_level": detail, "relocation_offered": True}, sp, preset)
    assert result.score == expected_score and result.cap == expected_cap


def test_cap_applies_after_bonuses_not_before():
    sp, preset = _setup(salary_expectations=[], format_preference="any")
    facts = {**FULL_FACTS, "tasks_fit": 0.28, "salary_max": 1, "salary_currency": "other", "relocation_offered": True,
             "detail_level": "empty", "company_tier": None, "company_model": None}
    result = score_v2(facts, sp, preset)
    assert result.raw > 30 and result.score == 30 and result.cap == 30
    assert "потолок 30: мало деталей" in result.reason


@pytest.mark.parametrize("identity", [
    {"role_title": " Recruiter "}, {"company_tier": "startup"}, {"company_model": "product"},
])
def test_empty_detail_with_role_or_company_has_no_cap(identity):
    sp, preset = _setup()
    facts = {**FULL_FACTS, "company_tier": None, "company_model": None, "detail_level": "empty", **identity}
    result = score_v2(facts, sp, preset)
    assert result.score > 30 and result.cap is None and "потолок" not in result.reason


def test_empty_detail_invalid_identity_still_capped():
    sp, preset = _setup()
    result = score_v2({**FULL_FACTS, "role_title": "   ", "company_tier": "bad",
                       "company_model": "bad", "detail_level": "empty"}, sp, preset)
    assert result.score == 30 and result.cap == 30
    assert "потолок 30: мало деталей" in result.reason


def test_medium_detail_with_role_and_company_still_capped():
    sp, preset = _setup()
    result = score_v2({**FULL_FACTS, "role_title": "Recruiter", "detail_level": "medium"}, sp, preset)
    assert result.score == 70 and result.cap == 70


def test_cap_not_biting_has_no_note():
    sp, preset = _setup(salary_expectations=[], format_preference="any")
    result = score_v2({"tasks_fit": 0.2, "salary_max": 1, "salary_currency": "other", "detail_level": "empty"},
                      sp, preset)
    assert result.score == 4 and result.cap == 30
    assert "потолок" not in result.reason


def test_reason_joins_notes():
    sp, preset = _setup()
    result = score_v2({**FULL_FACTS, "role_kind": "target", "vacancy_grade": None, "employment": "contract", "detail_level": "medium",
                       "tasks_fit": 1.0, "salary_max": 7000, "salary_currency": "USD"}, sp, preset)
    parts = result.reason.split("; ")
    assert "грейд не указан" in parts
    assert "срок контракта не указан" in parts
    assert "потолок 70: средняя детализация" in parts


def test_score_is_rounded_int():
    sp, preset = _setup(salary_expectations=[], format_preference="any")
    result = score_v2({"tasks_fit": 0.426, "salary_max": 1, "salary_currency": "other"}, sp, preset)
    assert result.score == 9 and type(result.score) is int


# --------------------------- Регрессы ревью ---------------------------
def test_empty_facts_give_none_not_50():
    sp, preset = _setup(format_preference='any')
    for facts in ({}, {"salary_currency": "USD"}, {"benefits": True, "detail_level": "empty"}):
        result = score_v2(facts, sp, preset)
        assert result.score is None and result.raw is None and result.cap is None and result.bonuses == {}
        assert all(c.value is None and c.contribution == 0.0 for c in result.breakdown)
        assert "нет данных для оценки" in result.reason
        assert result.salary_note == "зарплата не указана"
        assert "зарплата не указана" in result.reason


def test_salary_missing_drops_out_next_to_other_data():
    sp, preset = _setup(format_preference="any")
    result = score_v2({"domain": "crypto"}, sp, preset)
    assert result.breakdown[0].value is None
    assert result.raw == pytest.approx(0.10 / 0.78 * 100)
    # Другой критерий с нулевым значением — тоже данные.
    result = score_v2({"role_kind": "other"}, sp, preset)
    assert result.score == 0


def test_foreign_office_rule_needs_profile_geography():
    over = {"location_country": None, "relocation_ready": [], "format_preference": "office"}
    assert _value("format", {"work_format": "office", "office_country": "Russia"}, **over) == 1.0
    assert _value("format", {"work_format": "hybrid", "office_country": "Russia"}, **over) == 0.9
    assert _note("format", {"work_format": "office", "office_country": "Russia"}, **over) == ""
    # Задана хотя бы одна страна — правило снова работает.
    over["location_country"] = "Serbia"
    assert _value("format", {"work_format": "office", "office_country": "Russia"}, **over) == 0.0
    assert _value("format", {"work_format": "office", "office_country": "serbia"}, **over) == 1.0


HUGE = 10 ** 400


def test_huge_int_is_not_a_number_and_never_raises():
    sp, preset = _setup()
    assert _value("tasks", {"tasks_fit": HUGE}) is None
    assert _value("employment", {"employment": "contract", "contract_months": HUGE}) == 0.0
    assert score_v2({key: HUGE for key in FACT_KEYS}, sp, preset).score is None


def test_huge_int_in_preset_and_profile():
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["weights"]["salary"] = HUGE
    cfg.scoring_v2.presets["hr"]["scales"]["detail_caps"]["empty"] = HUGE
    cfg.scoring_v2.fx_to_usd["EUR"] = HUGE
    profile = _profile(adjacent_roles=[{"name": "HRBP", "pct": HUGE}], weight_overrides={"tasks": HUGE},
                       salary_expectations=[{"amount": HUGE, "currency": "USD", "period": "month"}])
    sp = effective_scoring(profile)
    assert sp.adjacent_roles == () and sp.weight_overrides == {} and sp.salary_expectations == ()
    preset = resolve_preset(cfg, sp)
    assert "salary" not in preset.weights
    result = score_v2({**FULL_FACTS, "detail_level": "empty"}, sp, preset)
    assert result.score == 100 and result.cap is None
    errors = validate_scoring_v2(cfg, {"main": profile})
    for fragment in ("неизвестное имя 'salary'", "detail_caps.empty", "fx_to_usd.EUR", "adjacent_roles[0]",
                     "weight_overrides.tasks", "salary_expectations[0]"):
        assert any(fragment in e for e in errors), fragment


# --------------------------- Раунд 2: роль через задачи ---------------------------
def _role(facts, cfg=None, **over):
    sp, preset = _setup(cfg, **over)
    item = next(c for c in score_v2(facts, sp, preset).breakdown if c.name == "role_grade")
    return item.value, item.note


@pytest.mark.parametrize("facts,value,note", [
    # target: название сильнее задач.
    ({"role_kind": "target", "vacancy_grade": "lead", "tasks_fit": 1.0}, 1.0, ""),
    ({"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": 0.3}, 0.3, "грейд вакансии ниже"),
    # target: задачи сильнее названия.
    ({"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": 1.0}, 0.8,
     "грейд вакансии ниже; роль оценена по задачам"),
    ({"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": 0.5}, 0.4,
     "грейд вакансии ниже; роль оценена по задачам"),
    # Неизвестный грейд: задачи могут поднять оценку выше значения названия.
    ({"role_kind": "target", "tasks_fit": 1.0}, 0.8, "грейд не указан; роль оценена по задачам"),
    ({"role_kind": "target", "tasks_fit": 0.5}, 0.5, "грейд не указан"),
    ({"role_kind": "target", "vacancy_grade": "head", "tasks_fit": 0.85}, 0.7, "грейд вакансии выше"),
    # target без задач / с мусором в задачах — только название.
    ({"role_kind": "target", "vacancy_grade": "middle"}, 0.3, "грейд вакансии ниже"),
    ({"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": True}, 0.3, "грейд вакансии ниже"),
    ({"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": 1.5}, 0.3, "грейд вакансии ниже"),
    ({"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": "1.0"}, 0.3, "грейд вакансии ниже"),
    # adjacent из списка.
    ({"role_kind": "adjacent", "adjacent_role": "Talent Sourcer", "tasks_fit": 1.0}, 0.8,
     "смежная роль: Talent Sourcer; роль оценена по задачам"),
    ({"role_kind": "adjacent", "adjacent_role": "HRBP / People Partner", "tasks_fit": 0.5}, 0.6,
     "смежная роль: HRBP / People Partner"),
    ({"role_kind": "adjacent", "adjacent_role": "Talent Sourcer"}, 0.4, "смежная роль: Talent Sourcer"),
    # adjacent не из списка / без названия: 0 по названию, растёт только через задачи.
    ({"role_kind": "adjacent", "adjacent_role": "Office Manager", "tasks_fit": 0.5}, 0.4,
     "смежная роль не найдена в профиле; роль оценена по задачам"),
    ({"role_kind": "adjacent", "adjacent_role": None, "tasks_fit": 1.0}, 0.8,
     "смежная роль не найдена в профиле; роль оценена по задачам"),
    ({"role_kind": "adjacent", "tasks_fit": 0.0}, 0.0, "смежная роль не найдена в профиле"),
    # ...а без задач — «нет данных», не 0.
    ({"role_kind": "adjacent", "adjacent_role": "Office Manager"}, None, "смежная роль не найдена в профиле"),
    ({"role_kind": "adjacent", "adjacent_role": None, "tasks_fit": None}, None,
     "смежная роль не найдена в профиле"),
    ({"role_kind": "adjacent", "tasks_fit": True}, None, "смежная роль не найдена в профиле"),
    # other: задачи НЕ поднимают.
    ({"role_kind": "other", "tasks_fit": 1.0}, 0.0, "нецелевая роль"),
    ({"role_kind": "other", "vacancy_grade": "lead", "tasks_fit": 1.0}, 0.0, "нецелевая роль"),
    # Вид роли неизвестен — нет данных даже с задачами.
    ({"tasks_fit": 1.0}, None, ""),
])
def test_role_max_of_title_and_tasks(facts, value, note):
    got_value, got_note = _role(facts)
    assert got_value == (pytest.approx(value) if value is not None else None)
    assert got_note == note


def test_role_tasks_cap_from_preset_and_tasks_criterion_unchanged():
    cfg = Config()
    assert cfg.scoring_v2.presets["hr"]["scales"]["role_tasks_cap"] == 0.8
    cfg.scoring_v2.presets["hr"]["scales"]["role_tasks_cap"] = 0.5
    facts = {"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": 1.0}
    assert _role(facts, cfg)[0] == 0.5
    # Отдельный критерий tasks остаётся как был (осознанный двойной учёт).
    assert _value("tasks", facts, cfg) == 1.0
    sp, preset = _setup(salary_expectations=[], format_preference="any")
    result = score_v2({**facts, "salary_max": 1, "salary_currency": "other"}, sp, preset)
    assert result.raw == pytest.approx((0.20 * 0.8 + 0.16 * 1.0) / 0.78 * 100)
    assert "роль оценена по задачам" in result.reason.split("; ")


def test_role_tasks_cap_broken_falls_back_to_title():
    cfg = Config()
    for broken in (None, True, "0.8", 1.5):
        cfg.scoring_v2.presets["hr"]["scales"]["role_tasks_cap"] = broken
        assert _role({"role_kind": "target", "vacancy_grade": "middle", "tasks_fit": 1.0}, cfg)[0] == 0.3
        assert _role({"role_kind": "adjacent", "tasks_fit": 1.0}, cfg)[0] is None


@pytest.mark.parametrize("value", [1.5, -0.1, True, "0.8", None])
def test_validate_role_tasks_cap(value):
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["scales"]["role_tasks_cap"] = value
    errors = _errors(cfg)
    assert len(errors) == 1 and "scales.role_tasks_cap" in errors[0]
    del cfg.scoring_v2.presets["hr"]["scales"]["role_tasks_cap"]
    assert any("scales.role_tasks_cap" in e for e in _errors(cfg))


@pytest.mark.parametrize("key", ["period_guess_low", "period_guess_high"])
@pytest.mark.parametrize("value", [0, -1, True, "5", None])
def test_validate_period_guess_bounds(key, value):
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["scales"]["salary"][key] = value
    errors = _errors(cfg)
    assert len(errors) == 1 and f"scales.salary.{key}" in errors[0]


# --------------------------- Раунд 2: страны ---------------------------
@pytest.mark.parametrize("country,value,note", [
    # Алиасы: обе стороны приводятся к каноническому названию.
    ("United Arab Emirates", 0.0, "офис в стране вне списка переезда: United Arab Emirates"), ("united arab emirates", 0.0, "офис в стране вне списка переезда: united arab emirates"), ("UAE", 0.0, "офис в стране вне списка переезда: UAE"), ("u.a.e.", 0.0, "офис в стране вне списка переезда: u.a.e."),
    ("Czech Republic", 1.0, ""), ("The Netherlands", 1.0, ""), ("Viet Nam", 0.0, "офис в стране вне списка переезда: Viet Nam"),
    ("Türkiye", 1.0, ""), ("Great Britain", 1.0, ""), ("uk", 1.0, ""),
    # Известная страна вне списка → 0.
    ("USA", 0.0, "офис в стране вне списка переезда: USA"),
    ("United States of America", 0.0, "офис в стране вне списка переезда: United States of America"),
    ("Russian Federation", 0.0, "офис в стране вне списка переезда: Russian Federation"),
    # Неизвестное название — не вердикт: обычная матрица + пометка.
    ("Atlantis", 1.0, "страна офиса не распознана"),
    ("Москва", 1.0, "страна офиса не распознана"),
    ("EMEA", 1.0, "страна офиса не распознана"),
    ("EU", 1.0, "страна офиса не распознана"),
    ("European Union", 1.0, "страна офиса не распознана"),
])
def test_office_country_aliases_and_known(country, value, note):
    facts = {"work_format": "office", "office_country": country}
    over = {"format_preference": "office", "relocation_ready": ["Turkey", "United Kingdom", "Czechia", "Netherlands"]}
    assert _value("format", facts, **over) == value
    assert _note("format", facts, **over) == note


def test_office_country_unknown_uses_matrix_value():
    assert _value("format", {"work_format": "office", "office_country": "Atlantis"}) == 0.1
    assert _value("format", {"work_format": "hybrid", "office_country": "Atlantis"}) == 0.2


def test_country_aliases_apply_to_profile_side():
    over = {"relocation_ready": ["United Arab Emirates", "Great Britain", "European Union"],
            "location_country": "USA", "format_preference": "office"}
    for country in ("UAE", "uk", "United Kingdom", "United States", "U.S.A.", "Germany", "Czech Republic"):
        assert _value("format", {"work_format": "office", "office_country": country}, **over) == 1.0, country
    assert _value("format", {"work_format": "office", "office_country": "Georgia"}, **over) == 0.0


def test_country_config_defaults():
    section = Config().scoring_v2
    known = {c.casefold() for c in section.known_countries}
    assert len(section.known_countries) >= 195 and len(known) == len(section.known_countries)
    assert all(c.casefold() in known for c in section.country_groups["EU"])
    assert all(c.casefold() in known for members in section.country_groups.values() for c in members)
    for alias, target in section.country_aliases.items():
        assert target in section.country_groups or target.casefold() in known, alias
        assert alias.casefold() not in known, alias
    assert section.country_aliases["United Arab Emirates"] == "UAE"
    assert section.country_aliases["USA"] == section.country_aliases["United States of America"] == "United States"
    assert section.country_aliases["UK"] == section.country_aliases["Great Britain"] == "United Kingdom"
    first, second = Config(), Config()
    first.scoring_v2.known_countries.append("Narnia")
    first.scoring_v2.country_aliases["X"] = "Y"
    assert "Narnia" not in second.scoring_v2.known_countries and "X" not in second.scoring_v2.country_aliases


def test_country_config_from_custom_values():
    cfg = Config()
    cfg.scoring_v2.known_countries = ["Narnia", "Serbia"]
    cfg.scoring_v2.country_aliases = {"The Wardrobe": "Narnia"}
    over = {"format_preference": "office"}
    assert _value("format", {"work_format": "office", "office_country": "the wardrobe"}, cfg, **over) == 0.0
    assert _value("format", {"work_format": "office", "office_country": "Russia"}, cfg, **over) == 1.0
    assert _value("format", {"work_format": "office", "office_country": "narnia"}, cfg,
                  relocation_ready=["The Wardrobe"], **over) == 1.0


@pytest.mark.parametrize("known,aliases", [
    ("Russia", {}), (None, None), ([5, None, ["Russia"]], [("USA", "United States")]), ({}, {5: 7, "USA": None}),
])
def test_broken_country_config_never_raises_and_skips_rule(known, aliases):
    cfg = Config.model_validate({"scoring_v2": {"known_countries": known, "country_aliases": aliases}})
    facts = {"work_format": "office", "office_country": "Russia"}
    assert _value("format", facts, cfg, format_preference="office") == 1.0
    assert _note("format", facts, format_preference="office") != ""


@pytest.mark.parametrize("field,value", [
    ("country_aliases", ["USA"]), ("country_aliases", {"USA": 5}), ("country_aliases", {"USA": ""}),
    ("country_aliases", {"": "United States"}), ("country_aliases", {5: "United States"}),
    ("known_countries", "Russia"), ("known_countries", ["Russia", 5]), ("known_countries", ["Russia", " "]),
    ("known_countries", {"Russia": 1}),
])
def test_validate_country_aliases_and_known(field, value):
    cfg = Config()
    setattr(cfg.scoring_v2, field, value)
    errors = _errors(cfg)
    assert len(errors) == 1 and f"scoring_v2.{field}" in errors[0]


# --------------------------- Раунд 2: округление ---------------------------
@pytest.mark.parametrize("tasks_fit,expected", [
    (0.725, 73), (0.625, 63), (0.125, 13), (0.005, 1), (0.375, 38), (0.724, 72), (0.004, 0), (0.995, 100),
])
def test_rounding_half_up(tasks_fit, expected):
    sp, preset = _setup(salary_expectations=[], weight_overrides={**{name: 0 for name in CRITERIA}, "tasks": 1}, format_preference="any")
    result = score_v2({"tasks_fit": tasks_fit, "salary_max": 1, "salary_currency": "other"}, sp, preset)
    assert result.score == expected and type(result.score) is int


def test_rounding_half_up_after_bonus():
    sp, preset = _setup(salary_expectations=[], weight_overrides={**{name: 0 for name in CRITERIA}, "tasks": 1, "relocation": 0.0625},
                        format_preference="any")
    result = score_v2({"tasks_fit": 0.5, "salary_max": 1, "salary_currency": "other", "relocation_offered": True},
                      sp, preset)
    assert result.raw == 50.0 and result.bonuses == {"relocation": 6.25} and result.score == 56
    sp, preset = _setup(salary_expectations=[], weight_overrides={**{name: 0 for name in CRITERIA}, "tasks": 1, "relocation": 0.125},
                        format_preference="any")
    result = score_v2({"tasks_fit": 0.5, "salary_max": 1, "salary_currency": "other", "relocation_offered": True},
                      sp, preset)
    assert result.score == 63  # 62.5 → 63, не 62


# --------------------------- Битые типы ---------------------------
JUNK = [True, False, "x", "", 5, -1, 1.5, float("nan"), float("inf"), [], ["a"], {}, {"a": 1}, (), object()]
FACT_KEYS = [
    "role_kind", "role_title", "adjacent_role", "vacancy_grade", "tasks_fit", "tasks_reason", "company_tier",
    "company_model", "domain", "work_format", "office_country", "relocation_offered", "benefits", "salary_min",
    "salary_max", "salary_currency", "salary_period", "salary_negotiable", "pay_currency_kind", "employment", "contract_months",
    "stack_vacancy", "detail_level", "reason",
]


@pytest.mark.parametrize("junk", JUNK, ids=repr)
def test_junk_everywhere_never_raises(junk):
    sp, preset = _setup()
    result = score_v2({key: junk for key in FACT_KEYS}, sp, preset)
    assert result.score is None or 0 <= result.score <= 100
    for key in FACT_KEYS:
        result = score_v2({**FULL_FACTS, key: junk}, sp, preset)
        assert result.score is None or 0 <= result.score <= 100


@pytest.mark.parametrize("key,criterion", [
    ("role_kind", "role_grade"), ("tasks_fit", "tasks"), ("work_format", "format"), ("domain", "domain"),
    ("company_tier", "company_tier"), ("company_model", "company_model"), ("employment", "employment"),
    ("pay_currency_kind", "currency"), ("stack_vacancy", "stack"),
])
@pytest.mark.parametrize("junk", [True, False, "zzz", [["remote"]], {"a": 1}, 7], ids=repr)
def test_junk_behaves_as_none(key, criterion, junk):
    assert _value(criterion, {**FULL_FACTS, key: junk}) is None


@pytest.mark.parametrize("facts", [None, [], "facts", 5])
def test_facts_not_a_dict(facts):
    sp, preset = _setup(format_preference='any')
    result = score_v2(facts, sp, preset)
    assert result.score is None and result.raw is None


def test_unknown_fact_keys_ignored():
    sp, preset = _setup()
    assert score_v2({**FULL_FACTS, "mystery": object()}, sp, preset).score == 100


def test_broken_preset_scales_never_raise():
    sp = effective_scoring(_profile())
    for scales in ({}, {"salary": "x", "format": [], "grade_ladder": 5, "detail_caps": {"empty": "low"}}):
        preset = Preset(name="broken", weights={name: 0.1 for name in CRITERIA}, bonuses={}, scales=scales)
        result = score_v2({**FULL_FACTS, "detail_level": "empty", "office_country": "Russia",
                           "work_format": "office"}, sp, preset)
        # Единственный критерий без шкалы — tasks/stack.
        assert result.score == 22 and result.cap is None


# --------------------------- resolve_preset ---------------------------
def test_resolve_preset_unknown_or_missing():
    cfg = Config()
    assert resolve_preset(cfg, ScoringProfile()) is None
    assert resolve_preset(cfg, ScoringProfile(preset="dev")) is None
    cfg.scoring_v2.presets = "broken"
    assert resolve_preset(cfg, ScoringProfile(preset="hr")) is None
    cfg.scoring_v2.presets = {"hr": ["not", "a", "dict"]}
    assert resolve_preset(cfg, ScoringProfile(preset="hr")) is None


def test_resolve_preset_applies_overrides():
    sp, preset = _setup(weight_overrides={"domain": 0.5, "stack": 0, "relocation": 0.1}, format_preference="any")
    assert preset.weights["domain"] == 0.5 and preset.weights["stack"] == 0.0
    assert preset.weights["tasks"] == 0.16
    assert preset.bonuses == {"relocation": 0.1, "benefits": 0.02}
    base = {"tasks_fit": 0.5, "salary_max": 1, "salary_currency": "other", "relocation_offered": True}
    assert score_v2(base, sp, preset).score == 17


def test_resolve_preset_does_not_mutate_config():
    cfg = Config()
    _setup(cfg, weight_overrides={"tasks": 0.9})
    assert cfg.scoring_v2.presets["hr"]["weights"]["tasks"] == 0.16


def test_resolve_preset_multiple_presets():
    cfg = Config()
    cfg.scoring_v2.presets["dev"] = {"weights": {"stack": 1.0}, "bonuses": {},
                                     "scales": cfg.scoring_v2.presets["hr"]["scales"]}
    sp, preset = _setup(cfg, preset="dev")
    assert preset.name == "dev" and preset.weights["stack"] == 1.0 and "salary" not in preset.weights
    assert score_v2({"stack_vacancy": ["Python", "Go"], "tasks_fit": 1.0}, sp, preset).score == 50


def test_resolve_preset_bad_weight_becomes_zero(caplog):
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["weights"]["salary"] = True
    cfg.scoring_v2.presets["hr"]["weights"]["tasks"] = 3
    with caplog.at_level(logging.WARNING):
        _, preset = _setup(cfg)
    assert "salary" not in preset.weights and preset.weights["tasks"] == 0.0
    assert "invalid" in caplog.text


# --------------------------- effective_scoring ---------------------------
def test_effective_scoring_parses_profile():
    sp = effective_scoring(_profile())
    assert sp.preset == "hr" and sp.grades == ("lead",) and sp.location_region == "abroad"
    assert sp.location_country == "Serbia" and sp.format_preferences == ("remote_only",)
    assert sp.relocation_ready == ("Cyprus", "EU")
    assert sp.salary_expectations == ((1500.0, "USD", "month"), (120000.0, "RUB", "month"))
    assert sp.adjacent_roles == (("HRBP / People Partner", 60.0), ("Talent Sourcer", 40.0))
    assert sp.weight_overrides == {} and sp.domain_tiers is None
    assert sp.skills == ("Python", "Executive Search")


def test_effective_scoring_empty_profile():
    assert effective_scoring(Profile()) == ScoringProfile()


def test_effective_scoring_does_not_inherit_from_base():
    base = _profile(employment_preference="full_time", weight_overrides={"domain": 0.3, "tasks": 0.2})
    child = Profile(scoring={"grade": "senior", "format_preference": None, "relocation_ready": [],
                             "weight_overrides": {"tasks": 0.5, "benefits": 0.05}})
    sp = effective_scoring(child)
    assert sp.employment_preferences != effective_scoring(base).employment_preferences
    assert sp.grades == ("senior",)                       # профиль побеждает
    assert sp.preset is None
    assert sp.format_preferences == ()
    assert sp.employment_preferences == ()
    assert effective_scoring(Profile(scoring={"employment_preference": "contract"})).employment_preferences == ("contract",)
    assert sp.relocation_ready == ()                  # пустой список — осознанное значение
    assert sp.salary_expectations == ()
    assert sp.weight_overrides == {"tasks": 0.5, "benefits": 0.05}
    assert sp.skills == ()


def test_effective_scoring_own_skills_win_and_same_base():
    base = _profile()
    child = Profile(scoring={}, skills=["Go"])
    assert effective_scoring(child).skills == ("Go",)
    assert effective_scoring(base).skills


def test_effective_scoring_drops_invalid_with_warn(caplog):
    profile = Profile(scoring={
        "preset": 5, "grade": "guru", "location_region": True, "location_country": ["Serbia"],
        "format_preference": "remote", "relocation_ready": "Georgia",
        "salary_expectations": [{"amount": True, "currency": "USD", "period": "month"},
                                {"amount": 1000, "currency": "GBP", "period": "month"},
                                {"amount": 1000, "currency": "USD"}, "2000 USD",
                                {"amount": 1500, "currency": "EUR", "period": "year"}],
        "adjacent_roles": [{"name": "", "pct": 50}, {"name": "A", "pct": 101}, {"name": "B", "pct": True},
                           {"name": "C", "pct": 0}],
        "weight_overrides": {"salary": 2, "tasks": True, "magic": 0.5, "domain": 0.4},
        "domain_tiers": {"it": 0.9, "space": 0.5, "crypto": "high"},
    }, skills=["ok"])
    with caplog.at_level(logging.WARNING):
        sp = effective_scoring(profile)
    assert sp.preset is None and sp.grades == () and sp.location_region is None
    assert sp.location_country is None and sp.format_preferences == () and sp.relocation_ready == ()
    assert sp.salary_expectations == ((1500.0, "EUR", "year"),)
    assert sp.adjacent_roles == (("C", 0.0),)
    assert sp.weight_overrides == {"domain": 0.4}
    assert sp.domain_tiers == {"it": 0.9}
    assert "scoring_v2" in caplog.text


@pytest.mark.parametrize("scoring", [None, "hr", 5, ["preset"], True])
def test_malformed_scoring_does_not_raise_on_model_validate(scoring):
    profile = Profile.model_validate({"name": "X", "scoring": scoring})
    assert profile.scoring == {}
    assert effective_scoring(profile) == ScoringProfile()


def test_malformed_scoring_values_do_not_raise_on_model_validate():
    profile = Profile.model_validate({"scoring": {"preset": ["hr"], 5: "x", "salary_expectations": "many"}})
    sp = effective_scoring(profile)
    assert sp.preset is None and sp.salary_expectations == ()
    errors = validate_scoring_v2(Config(), {"main": profile})
    assert any("неизвестное поле '5'" in e for e in errors)


# --------------------------- Config ---------------------------
@pytest.mark.parametrize("section", ["broken", 5, ["x"], None])
def test_config_scoring_v2_section_lenient(section):
    cfg = Config.model_validate({"scoring_v2": section})
    assert "hr" in cfg.scoring_v2.presets


def test_config_scoring_v2_broken_fields_do_not_crash_parsing():
    cfg = Config.model_validate({"scoring_v2": {"presets": "x", "fx_to_usd": [1], "country_groups": 7}})
    errors = validate_scoring_v2(cfg, {})
    assert any("scoring_v2.presets" in e for e in errors)
    assert any("scoring_v2.fx_to_usd" in e for e in errors)
    assert any("scoring_v2.country_groups" in e for e in errors)


def test_config_defaults_are_independent_copies():
    first, second = Config(), Config()
    first.scoring_v2.presets["hr"]["weights"]["tasks"] = 0.9
    first.scoring_v2.country_groups["EU"].append("Narnia")
    assert second.scoring_v2.presets["hr"]["weights"]["tasks"] == 0.16
    assert "Narnia" not in second.scoring_v2.country_groups["EU"]
    assert len(second.scoring_v2.country_groups["EU"]) == 27


# --------------------------- validate_scoring_v2 ---------------------------
def _errors(cfg: Config | None = None, **over) -> list[str]:
    return validate_scoring_v2(cfg or Config(), {"main": _profile(**over)})


def test_validate_clean():
    assert _errors() == []
    assert validate_scoring_v2(Config(), {}) == []


@pytest.mark.parametrize("section,name,value", [
    ("weights", "tasks", 1.5), ("weights", "tasks", -0.1), ("weights", "tasks", True),
    ("weights", "tasks", "0.2"), ("weights", "tasks", None), ("bonuses", "relocation", 2),
    ("bonuses", "benefits", False),
])
def test_validate_bad_preset_numbers(section, name, value):
    cfg = Config()
    cfg.scoring_v2.presets["hr"][section][name] = value
    errors = _errors(cfg)
    assert len(errors) == 1 and f"presets.hr.{section}.{name}" in errors[0]


def test_validate_unknown_criterion_and_bonus():
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["weights"]["vibes"] = 0.5
    cfg.scoring_v2.presets["hr"]["bonuses"]["pizza"] = 0.1
    errors = _errors(cfg)
    assert len(errors) == 2
    assert any("'vibes'" in e for e in errors) and any("'pizza'" in e for e in errors)


def test_validate_preset_structure():
    cfg = Config()
    cfg.scoring_v2.presets = {"hr": {"weights": [0.1], "bonuses": {}}}
    errors = _errors(cfg)
    assert any("presets.hr.weights" in e for e in errors)
    assert any("presets.hr.scales" in e for e in errors)
    cfg.scoring_v2.presets = {"hr": "weights"}
    assert any("presets.hr:" in e for e in _errors(cfg))
    cfg.scoring_v2.presets = {}
    assert any("scoring_v2.presets" in e for e in _errors(cfg))


def test_validate_scales():
    cfg = Config()
    scales = cfg.scoring_v2.presets["hr"]["scales"]
    scales["domain"]["crypto"] = 1.5
    del scales["format"]["office"]
    scales["salary"]["bonus_match"] = True
    scales["grade_ladder"] = ["junior", "wizard"]
    scales["detail_caps"]["empty"] = 130
    errors = _errors(cfg)
    assert len(errors) == 5
    for fragment in ("scales.domain.crypto", "scales.format.office", "scales.salary.bonus_match",
                     "scales.grade_ladder", "scales.detail_caps.empty"):
        assert any(fragment in e for e in errors), fragment


def test_validate_missing_and_unknown_preset():
    assert any("неполный профиль" in e for e in _errors(preset=None))
    assert any("неизвестный preset 'dev'" in e for e in _errors(preset="dev"))
    assert any("неизвестный preset" in e for e in _errors(preset=["hr"]))
    errors = validate_scoring_v2(Config(), {"main": Profile()})
    assert any("неполный профиль" in e for e in errors)


@pytest.mark.parametrize("overrides,fragment", [
    ({"salary": 1.1}, "неизвестное имя 'salary'"), ({"salary": True}, "неизвестное имя 'salary'"),
    ({"luck": 0.5}, "'luck'"), ("salary=1", "weight_overrides"),
])
def test_validate_weight_overrides(overrides, fragment):
    errors = _errors(weight_overrides=overrides)
    assert len(errors) == 1 and fragment in errors[0]


def test_validate_weight_overrides_ok_for_bonus_keys():
    assert _errors(weight_overrides={"relocation": 0.1, "domain": 0.0, "stack": 1}) == []


@pytest.mark.parametrize("plank", [
    {"amount": 0, "currency": "USD", "period": "month"},
    {"amount": -5, "currency": "USD", "period": "month"},
    {"amount": True, "currency": "USD", "period": "month"},
    {"amount": "2000", "currency": "USD", "period": "month"},
    {"amount": 2000, "currency": "GBP", "period": "month"},
    {"amount": 2000, "currency": "other", "period": "month"},
    {"amount": 2000, "currency": "USD", "period": "week"},
    {"amount": 2000, "currency": "USD"},
    {"currency": "USD", "period": "month"},
    "2000 USD",
])
def test_validate_bad_salary_planks(plank):
    good = {"amount": 2000, "currency": "USD", "period": "month"}
    errors = _errors(salary_expectations=[good, plank])
    assert len(errors) == 1 and "salary_expectations[1]" in errors[0]


def test_validate_salary_planks_not_a_list():
    errors = _errors(salary_expectations={"amount": 2000})
    assert any("salary_expectations" in e for e in errors)


@pytest.mark.parametrize("role", [
    {"name": "HRBP", "pct": 101}, {"name": "HRBP", "pct": -1}, {"name": "HRBP", "pct": True},
    {"name": "HRBP", "pct": "60"}, {"name": "", "pct": 50}, {"name": "   ", "pct": 50}, {"name": 5, "pct": 50},
    {"pct": 50}, {"name": "HRBP"}, "HRBP 60",
])
def test_validate_bad_adjacent_roles(role):
    errors = _errors(adjacent_roles=[role])
    assert any("adjacent_roles[0]" in error for error in errors)


@pytest.mark.parametrize("key,value", [
    ("grade", "guru"), ("grade", 5), ("location_region", "eu"), ("format_preference", "remote"),
    ("format_preference", True), ("location_country", ""), ("location_country", 7),
    ("relocation_ready", "Georgia"), ("relocation_ready", ["Georgia", 5]),
    ("domain_tiers", {"space": 0.5}), ("domain_tiers", {"it": 2}), ("mystery_field", 1),
])
def test_validate_profile_fields(key, value):
    errors = _errors(**{key: value})
    assert any(key in e for e in errors)


def test_validate_enum_fields_optional():
    assert any("неполный профиль" in e for e in _errors(grade=None, location_region=None, format_preference=None, location_country=None,
                   employment_preference=None))


@pytest.mark.parametrize("value", ["full_time", "part_time", "contract", "project", "any"])
def test_validate_employment_preference(value):
    assert _errors(employment_preference=value) == []
    expected = ("full_time", "part_time", "contract", "project") if value == "any" else (value,)
    assert effective_scoring(_profile(employment_preference=value)).employment_preferences == expected


@pytest.mark.parametrize("value", ["freelance", "", True, []])
def test_validate_invalid_employment_preference(value):
    errors = _errors(employment_preference=value)
    assert any(".employment_preference: ожидается значение" in e for e in errors)
    assert effective_scoring(_profile(employment_preference=value)).employment_preferences == ()


def test_validate_fx_table():
    cfg = Config()
    del cfg.scoring_v2.fx_to_usd["EUR"]
    cfg.scoring_v2.fx_to_usd["RUB"] = 0
    cfg.scoring_v2.fx_to_usd["USDT"] = True
    errors = _errors(cfg)
    assert len(errors) == 3
    assert {e.split(":")[0] for e in errors} == {
        "scoring_v2.fx_to_usd.EUR", "scoring_v2.fx_to_usd.RUB", "scoring_v2.fx_to_usd.USDT",
    }


def test_validate_country_groups():
    cfg = Config()
    cfg.scoring_v2.country_groups["CIS"] = "Kazakhstan"
    assert any("country_groups.CIS" in e for e in _errors(cfg))


def test_validate_profiles_independently():
    base = _profile()
    child = Profile(scoring={"grade": "senior"})
    assert len(validate_scoring_v2(Config(), {"main": base, "child": child})) == 1
    assert len(validate_scoring_v2(Config(), {"child": child})) == 1
    # Ошибки одного профиля не появляются у другого.
    bad_base = _profile(grade="guru")
    bad_child = Profile(scoring={"format_preference": "sofa"})
    errors = validate_scoring_v2(Config(), {"main": bad_base, "child": bad_child})
    assert sum("'main'" in e for e in errors) == 1
    assert sum("'child'" in e for e in errors) == 1


def test_validate_reports_what_effective_scoring_drops():
    profile = _profile(grade="guru", weight_overrides={"salary": 7})
    sp = effective_scoring(profile)
    assert sp.grades == () and sp.weight_overrides == {}
    assert len(validate_scoring_v2(Config(), {"main": profile})) == 3


# --------------------------- Реальные файлы ---------------------------
def _load(name: str) -> Profile:
    return Profile.model_validate(yaml.safe_load((CONFIG_DIR / name).read_text(encoding="utf-8")))


def test_real_profile_yaml_validates_clean():
    profile = _load("profile.example.yaml")
    assert validate_scoring_v2(Config(), {"main": profile}) == []
    sp = effective_scoring(profile)
    assert sp.preset == "hr" and sp.grades == ("lead",) and sp.location_region == "abroad"
    assert sp.location_country == "Serbia" and sp.format_preferences == ("remote_only",)
    assert sp.employment_preferences == ("full_time",)
    assert sp.relocation_ready == ("EU",)
    assert sp.salary_expectations == ((1000.0, "USD", "month"),)
    assert dict(sp.adjacent_roles) == {
        "Head of HR / HR Director": 50.0, "HRBP / People Partner": 60.0, "HR Generalist": 60.0,
        "Talent Sourcer": 40.0, "Recruitment / Sourcing Automation": 70.0, "HR Tech PM": 60.0,
    }
    assert sp.weight_overrides == {} and sp.skills
    assert resolve_preset(Config(), sp) is not None


def test_real_profiles_do_not_inherit_scoring_from_base():
    profiles = {"main": _load("profile.example.yaml")}
    profiles["other"] = Profile(headline="Recruiter")
    assert len(validate_scoring_v2(Config(), profiles)) == 1
    for name, profile in profiles.items():
        sp = effective_scoring(profile)
        assert sp.preset == ("hr" if name == "main" else None), name
        assert sp.employment_preferences == (("full_time",) if name == "main" else ())


def test_real_profile_end_to_end_score():
    sp = effective_scoring(_load("profile.example.yaml"))
    preset = resolve_preset(Config(), sp)
    result = score_v2({**FULL_FACTS, "stack_vacancy": None, "role_kind": "adjacent",
                       "adjacent_role": "hr tech pm"}, sp, preset)
    # Всё по максимуму, кроме роли: смежная 60% < задачи 1.0 × 0.8 → 0.8.
    assert result.raw == pytest.approx((0.78 - 0.02 - 0.20 * 0.2) / 0.78 * 100)
    assert result.score == 100
    assert "роль оценена по задачам" in result.reason


def test_negotiable_salary_warning_and_high_boost():
    sp, preset = _setup(salary_expectations=[{"amount": 2000, "currency": "USD", "period": "month"}])
    facts = {"salary_min": 800, "salary_max": 1000, "salary_currency": "USD", "salary_period": "month",
             "salary_negotiable": True, "tasks_fit": 0.5}
    result = score_v2(facts, sp, preset)
    assert result.salary_bonus == 0
    assert result.salary_note == "з/п ниже ожиданий, но обсуждается"
    assert result.warnings == ("⚠️ указано 800–1000 USD, но з/п обсуждается",)
    result = score_v2({**facts, "salary_max": 3000}, sp, preset)
    assert result.salary_bonus == 10 and result.warnings == ()


@pytest.mark.parametrize(("minimum", "maximum", "amount"), [
    (1000, 1000, "1000 USD"),
    (1000, 800, "800–1000 USD"),
])
def test_negotiable_salary_warning_normalizes_range(minimum, maximum, amount):
    sp, preset = _setup(salary_expectations=[{"amount": 2000, "currency": "USD", "period": "month"}])
    facts = {"salary_min": minimum, "salary_max": maximum, "salary_currency": "USD",
             "salary_period": "month", "salary_negotiable": True, "tasks_fit": 0.5}
    assert score_v2(facts, sp, preset).warnings == (f"⚠️ указано {amount}, но з/п обсуждается",)


def test_salary_scale_validation_and_legacy_keys():
    cfg = Config()
    scale = cfg.scoring_v2.presets["hr"]["scales"]["salary"]
    scale["high_ratio"] = True
    assert _errors(cfg) == []
    for key, value in [("bonus_match", 200), ("bonus_match", True), ("bonus_below", 5)]:
        broken = Config()
        broken.scoring_v2.presets["hr"]["scales"]["salary"][key] = value
        assert any(key in error for error in _errors(broken))
    cfg.scoring_v2.presets["hr"]["weights"]["salary"] = 0.2
    assert any("salary" in e and "bonus_match" in e for e in _errors(cfg))
    assert any("salary" in e and "bonus_match" in e for e in _errors(weight_overrides={"salary": 0.2}))


def test_salary_clamp_and_mixed_full_raw():
    sp, preset = _setup(format_preference="any")
    low = score_v2({"tasks_fit": 0.1, "salary_max": 500, "salary_currency": "USD", "salary_period": "month"}, sp, preset)
    assert low.salary_bonus == -10 and low.score == 0
    mixed = score_v2({**FULL_FACTS, "company_model": "agency"}, sp, preset)
    assert mixed.raw == pytest.approx((0.78 - 0.04 * 0.5) / 0.78 * 100)
    assert mixed.salary_bonus == 10 and mixed.score == 100


def test_empty_post_with_non_remote_only_profile():
    sp, preset = _setup(format_preference="any")
    all_none = {key: None for key in (
        "role_kind", "adjacent_role", "vacancy_grade", "tasks_fit", "salary_min", "salary_max",
        "salary_currency", "salary_period", "salary_negotiable", "work_format", "office_country",
        "domain", "company_tier", "company_model", "employment", "contract_months",
        "pay_currency_kind", "stack_vacancy", "relocation_offered", "benefits", "detail_level",
    )}
    for facts in ({}, all_none):
        result = score_v2(facts, sp, preset)
        assert result.score is None and result.raw is None


def test_empty_post_with_remote_only_profile():
    sp, preset = _setup()
    result = score_v2({}, sp, preset)
    assert result.score is None and result.raw is None


def test_salary_only_post_has_no_score():
    sp, preset = _setup()
    result = score_v2({"salary_max": 3000, "salary_currency": "USD", "salary_period": "month"}, sp, preset)
    assert result.score is None and result.raw is None
