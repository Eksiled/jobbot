"""Скоринг v2 — чистый движок весов (без I/O, LLM и БД).

LLM достаёт из вакансии структурные факты (`facts`), этот модуль считает итоговый балл 0..100
по взвешенным критериям. Все числа шкал и веса лежат в `Config.scoring_v2` (пресеты), личные
настройки кандидата — в `Profile.scoring`.

Инварианты:
- «нет данных» (None) — не отрицательный вердикт, но даёт 0 баллов при полной сумме весов;
  если данных нет ни по одному взвешенному критерию — `score=None`, а не 0;
- `bool` никогда не число; значения вне перечислений и чужие типы трактуются как None;
- ничего не бросает на кривых входных данных: проблемы конфигурации сообщает
  `validate_scoring_v2`, движок деградирует до None по затронутому критерию и пишет WARN.
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from core.config import Config, Profile

log = logging.getLogger(__name__)

CRITERIA: tuple[str, ...] = (
    "role_grade", "tasks", "format", "domain", "company_tier", "company_model",
    "employment", "currency", "stack",
)
BONUSES: tuple[str, ...] = ("relocation", "benefits")

# Перечисления контракта фактов и профиля (не числа шкал — те в конфиге).
ROLE_KINDS = ("target", "adjacent", "other")
GRADES = ("intern", "junior", "middle", "senior", "lead", "head", "c_level")
COMPANY_TIERS = ("faang", "mid", "corp_venture", "corporate", "startup", "government")
COMPANY_MODELS = ("product", "outsource", "outstaff", "agency")
DOMAINS = ("crypto", "fintech", "banking", "hft", "web3", "it", "igaming", "affiliate", "other")
WORK_FORMATS = ("remote", "hybrid", "office")
VACANCY_CURRENCIES = ("USD", "EUR", "RUB", "USDT", "other")
PLANK_CURRENCIES = ("USD", "EUR", "RUB", "USDT")
PERIODS = ("month", "year", "hour")
PAY_CURRENCY_KINDS = ("fiat_foreign", "crypto", "rub")
EMPLOYMENTS = ("full_time", "part_time", "contract", "project")
EMPLOYMENT_PREFERENCES = EMPLOYMENTS + ("any",)
DETAIL_LEVELS = ("empty", "medium", "full")
LOCATION_REGIONS = ("abroad", "ru")
FORMAT_CHOICES = ("remote_only", "hybrid", "office")
FORMAT_PREFERENCES = FORMAT_CHOICES + ("any",)

# The single place to change required fields and their conditional requirements.
REQUIRED_SCORING_FIELDS = ("preset", "grade", "format_preference", "location_region", "location_country",
                           "employment_preference", "salary_expectations", "relocation_ready", "adjacent_roles",
                           "languages", "citizenship", "filter_keywords")
CONDITIONAL_SCORING_FIELDS = {"location_country": ("format_preference", ("remote_only",))}
# Own presets for other directions come later (#148 п.7).
DIRECTION_PRESETS = {"hr": "hr"}
FALLBACK_PRESET = "neutral"

_MONTHS_PER_YEAR = 12
_BONUS_FACTS = {"relocation": "relocation_offered", "benefits": "benefits"}
_SCORING_KEYS = (
    "preset", "grade", "location_region", "location_country", "format_preference", "employment_preference",
    "relocation_ready",
    "salary_expectations", "adjacent_roles", "weight_overrides", "domain_tiers",
)


# --------------------------- Типы ---------------------------
@dataclass(frozen=True)
class CriterionScore:
    name: str
    weight: float
    value: float | None
    contribution: float
    note: str = ""


@dataclass(frozen=True)
class V2Result:
    score: int | None
    raw: float | None
    cap: int | None
    bonuses: dict[str, float]
    breakdown: list[CriterionScore]
    reason: str
    warnings: tuple[str, ...] = ()
    salary_bonus: float = 0.0
    salary_note: str = ""


@dataclass(frozen=True)
class ScoringProfile:
    preset: str | None = None
    grades: tuple[str, ...] = ()
    location_region: str | None = None
    location_country: str | None = None
    format_preferences: tuple[str, ...] = ()
    employment_preferences: tuple[str, ...] = ()
    relocation_ready: tuple[str, ...] = ()
    salary_expectations: tuple[tuple[float, str, str], ...] = ()
    adjacent_roles: tuple[tuple[str, float], ...] = ()
    weight_overrides: dict[str, float] = field(default_factory=dict)
    domain_tiers: dict[str, float] | None = None
    skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class Preset:
    name: str
    weights: dict[str, float]
    bonuses: dict[str, float]
    scales: dict[str, Any]
    fx_to_usd: dict[str, Any] = field(default_factory=dict)
    country_groups: dict[str, Any] = field(default_factory=dict)
    country_aliases: dict[str, Any] = field(default_factory=dict)
    known_countries: tuple[str, ...] = ()


# --------------------------- Строгие проверки типов ---------------------------
def _is_num(value: Any) -> bool:
    """Число (int/float), конечное. bool числом НЕ считается.

    Целое, не влезающее во float (например 10**400), числом не считается — без исключения.
    """
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _unit(value: Any) -> float | None:
    """Число в [0, 1] → float, иначе None."""
    return float(value) if _is_num(value) and 0 <= value <= 1 else None


def _pos(value: Any) -> float | None:
    """Число > 0 → float, иначе None."""
    return float(value) if _is_num(value) and value > 0 else None


def _enum(value: Any, allowed: tuple[str, ...]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _text(value: Any) -> str | None:
    """Непустая строка (обрезанная), иначе None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def has_role_or_company(facts: dict) -> bool:
    """Роль или компания указаны в фактах (решение 25в)."""
    return bool(_text(facts.get("role_title"))
                or _enum(facts.get("company_tier"), COMPANY_TIERS)
                or _enum(facts.get("company_model"), COMPANY_MODELS))


def _norm(value: str) -> str:
    return value.strip().casefold()


def _canon_currency(currency: str) -> str:
    """USDT приравнен к USD — и для подбора планки, и для конвертации."""
    return "USD" if currency == "USDT" else currency


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


# --------------------------- Профиль ---------------------------
def _raw_scoring(profile: Profile | None) -> dict:
    return _as_dict(getattr(profile, "scoring", None)) if profile is not None else {}


def profile_country(profile: Profile | None) -> str:
    """Country of residence from the questionnaire, or an empty string."""
    return _text(_raw_scoring(profile).get("location_country")) or ""


_GRADE_PATTERNS = {
    "intern": r"\b(?:intern|internship|trainee|стаж[её]р|стажировка)\b",
    "junior": r"\b(?:junior|jr|джун|джуниор|младший|младшая)\b",
    "middle": r"\b(?:middle|mid|мидл|миддл)\b",
    "senior": r"\b(?:senior|sr|сеньор|синьор|старший|старшая)\b",
    "lead": r"\b(?:lead|team\s+lead|teamlead|tech\s+lead|тимлид|лид|ведущий|ведущая)\b",
    "head": r"\b(?:head|director|руководитель|хед|директор)\b",
    "c_level": r"\b(?:c[-_ ]level|chief|cto|ceo|cpo|coo|cfo|chro|cmo|vp|vice\s+president)\b",
}
DOMAIN_PATTERNS = {
    "crypto": r"\b(?:crypto|крипт\w*|blockchain|блокчейн\w*)\b",
    "fintech": r"\b(?:fintech|финтех\w*)\b",
    "banking": r"\b(?:banking|banks?|банк(?:и|ов|а|у|е|ом|ах|ами)?|банковск\w*|финсектор\w*|финансов\w*\s+сектор\w*)\b",
    "hft": r"\b(?:hft|high-frequency|высокочастот\w*|prop\s+trading)\b",
    "web3": r"\b(?:web3|web\s+3|defi|nft)\b",
    "it": r"\b(?:it|айти|software|saas)\b",
    "igaming": r"\b(?:igaming|гемблинг\w*|gambling|casino|казино|беттинг\w*|betting)\b",
    "affiliate": r"\b(?:affiliate|арбитраж\w*|партнерк\w*|партнёрк\w*)\b",
}


def _parse_grade(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    pattern = "|".join(f"(?P<{grade}>{_GRADE_PATTERNS[grade]})" for grade in reversed(GRADES))
    matches = list(re.finditer(pattern, value, re.IGNORECASE))
    if not matches:
        return None
    separator = r"(?:\s|[/,;|+\-]|\b(?:or|или)\b)*"
    position = 0
    for match in matches:
        if not re.fullmatch(separator, value[position:match.start()], re.IGNORECASE):
            return None
        position = match.end()
    if not re.fullmatch(separator, value[position:], re.IGNORECASE):
        return None
    return next(grade for grade in reversed(GRADES) if any(m.lastgroup == grade for m in matches))


def derived_scoring_raw(profile: Profile) -> dict:
    """Combine this profile's explicit scoring values with derivable defaults."""
    raw = dict(_raw_scoring(profile))
    if raw.get("preset") is None:
        direction = _text(getattr(profile, "direction", None))
        if direction:
            raw["preset"] = DIRECTION_PRESETS.get(direction.lower(), FALLBACK_PRESET)
    if isinstance(raw.get("grade"), str):
        raw["grade"] = _parse_grade(raw["grade"]) or raw["grade"]
    if raw.get("domain_tiers") is None and raw.get("preset") == FALLBACK_PRESET:
        domains = getattr(profile, "target_domains", None)
        text = " ".join(item for item in domains if isinstance(item, str)) if isinstance(domains, list) else ""
        tiers = {name: 1.0 for name, pattern in DOMAIN_PATTERNS.items()
                 if re.search(pattern, text, re.IGNORECASE)}
        if tiers:
            raw["domain_tiers"] = tiers
    return raw


def _valid_plank(item: Any) -> tuple[float, str, str] | None:
    if not isinstance(item, dict):
        return None
    amount = _pos(item.get("amount"))
    currency = _enum(item.get("currency"), PLANK_CURRENCIES)
    period = _enum(item.get("period"), PERIODS)
    if amount is None or currency is None or period is None:
        return None
    return amount, currency, period


def missing_scoring_fields(profile: Profile) -> list[str]:
    """Fields needed by v2, used by the onboarding questionnaire (#150)."""
    return _missing_from_raw(profile, derived_scoring_raw(profile))


def read_selection(value: Any, choices: tuple[str, ...], *, grade: bool = False, drop=None) -> tuple[str, ...]:
    """Normalize a legacy or list selection into ordered concrete choices."""
    if value is None:
        return ()
    items = value if isinstance(value, list) else [value]
    found = set()
    for item in items:
        parsed = _parse_grade(item) if grade else (
            item if isinstance(item, str) and item in choices else None)
        if parsed is None:
            if drop is not None:
                drop(item)
        elif parsed == "any" and choices in (FORMAT_PREFERENCES, EMPLOYMENT_PREFERENCES):
            found.update(choices[:-1])
        else:
            found.add(parsed)
    return tuple(item for item in choices if item in found)


def _valid_selection(value: Any, choices: tuple[str, ...], *, grade: bool = False) -> bool:
    if isinstance(value, str):
        return bool(_parse_grade(value) if grade else _enum(value, choices))
    return isinstance(value, list) and bool(value) and all(
        bool(_parse_grade(item)) if grade else isinstance(item, str) and item in choices for item in value)


def all_remote_only(profiles: dict) -> bool:
    """Whether every complete profile requires remote work."""
    complete = [p for p in profiles.values() if p is not None and not missing_scoring_fields(p)]
    return bool(complete) and all(effective_scoring(p).format_preferences == ('remote_only',) for p in complete)


def _missing_from_raw(profile: Profile, raw: dict) -> list[str]:
    languages = getattr(profile, "languages", None)
    valid = {
        "preset": _text(raw.get("preset")),
        "grade": _valid_selection(raw.get("grade"), GRADES, grade=True),
        "format_preference": (read_selection(raw.get("format_preference"), FORMAT_PREFERENCES)
                              if _valid_selection(raw.get("format_preference"), FORMAT_PREFERENCES) else ()),
        "location_region": _enum(raw.get("location_region"), LOCATION_REGIONS),
        "employment_preference": _valid_selection(raw.get("employment_preference"), EMPLOYMENT_PREFERENCES),
        "salary_expectations": isinstance(raw.get("salary_expectations"), list) and any(_valid_plank(x) for x in raw["salary_expectations"]),
        "location_country": _text(raw.get("location_country")),
        "relocation_ready": raw.get("relocation_ready") is False or (
            isinstance(raw.get("relocation_ready"), list) and all(_text(x) for x in raw["relocation_ready"])),
        "adjacent_roles": isinstance(raw.get("adjacent_roles"), list) and all(
            _valid_adjacent(x) for x in raw["adjacent_roles"]),
        "languages": isinstance(languages, list) and any(_text(item) for item in languages),
        "citizenship": any(_text(item) for item in (getattr(profile, "citizenship", None) or [])),
        # top-level Profile field (like citizenship): the only source of keyword-gate keys;
        # role_exclude is optional (an empty list is a valid answer).
        "filter_keywords": any(_text(item) for item in (getattr(profile, "filter_keywords", None) or [])),
    }
    return [key for key in REQUIRED_SCORING_FIELDS if not valid[key] and not (
        key in CONDITIONAL_SCORING_FIELDS and
        valid[CONDITIONAL_SCORING_FIELDS[key][0]] == CONDITIONAL_SCORING_FIELDS[key][1])]


def _valid_adjacent(item: Any) -> tuple[str, float] | None:
    if not isinstance(item, dict):
        return None
    name = _text(item.get("name"))
    pct = item.get("pct")
    if name is None or not _is_num(pct) or not 0 <= pct <= 100:
        return None
    return name, float(pct)


def _skills_of(profile: Profile | None) -> tuple[str, ...]:
    skills = getattr(profile, "skills", None) if profile is not None else None
    if not isinstance(skills, list):
        return ()
    return tuple(s for s in (_text(item) for item in skills) if s is not None)


def format_accepting_profiles(profiles: dict, cut_format: str | None) -> dict:
    if cut_format is None:
        return dict(profiles)
    accepted = {'hybrid': {'hybrid', 'office'}, 'onsite': {'office'}}
    return {key: profile for key, profile in profiles.items()
            if profile is not None and set(effective_scoring(profile).format_preferences) & accepted.get(cut_format, set())}


def effective_scoring(profile: Profile) -> ScoringProfile:
    """Эффективные настройки скоринга профиля.

    Мягко: некорректные значения отбрасываются (→ None/пусто) с WARN, исключений нет.
    Те же ошибки в явном виде перечисляет `validate_scoring_v2`.
    """
    raw = derived_scoring_raw(profile)

    def drop(key: str, value: Any) -> None:
        log.warning("scoring_v2: invalid profile scoring.%s %r; ignored", key, value)

    def enum_field(key: str, allowed: tuple[str, ...]) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        result = _enum(value, allowed)
        if result is None:
            drop(key, value)
        return result

    def text_field(key: str) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        result = _text(value)
        if result is None:
            drop(key, value)
        return result

    def list_field(key: str, parse) -> tuple:
        value = raw.get(key)
        if key == "relocation_ready" and value is False:
            return ()
        if value is None:
            return ()
        if not isinstance(value, list):
            drop(key, value)
            return ()
        out = []
        for item in value:
            parsed = parse(item)
            if parsed is None:
                drop(key, item)
            else:
                out.append(parsed)
        return tuple(out)

    def unit_map(key: str, allowed: tuple[str, ...]) -> dict[str, float] | None:
        value = raw.get(key)
        if value is None:
            return None
        if not isinstance(value, dict):
            drop(key, value)
            return None
        out: dict[str, float] = {}
        for name, number in value.items():
            parsed = _unit(number)
            if name not in allowed or parsed is None:
                drop(f"{key}.{name}", number)
            else:
                out[name] = parsed
        return out

    own_skills = _skills_of(profile)
    return ScoringProfile(
        preset=text_field("preset"),
        grades=read_selection(raw.get("grade"), GRADES, grade=True, drop=lambda v: drop("grade", v)),
        location_region=enum_field("location_region", LOCATION_REGIONS),
        location_country=text_field("location_country"),
        format_preferences=read_selection(raw.get("format_preference"), FORMAT_PREFERENCES,
                                      drop=lambda v: drop("format_preference", v)),
        employment_preferences=read_selection(raw.get("employment_preference"), EMPLOYMENT_PREFERENCES,
                                              drop=lambda v: drop("employment_preference", v)),
        relocation_ready=list_field("relocation_ready", _text),
        salary_expectations=list_field("salary_expectations", _valid_plank),
        adjacent_roles=list_field("adjacent_roles", _valid_adjacent),
        weight_overrides=unit_map("weight_overrides", CRITERIA + BONUSES) or {},
        domain_tiers=unit_map("domain_tiers", DOMAINS),
        skills=own_skills,
    )


# --------------------------- Пресет ---------------------------
def resolve_preset(cfg: Config, sp: ScoringProfile) -> Preset | None:
    """Пресет профиля из `cfg.scoring_v2.presets` + `weight_overrides` профиля поверх.

    Неизвестный/незаданный/битый пресет → None. Некорректный вес → 0 с WARN (в бою до этого
    не доходит: `validate_scoring_v2` держит v2 выключенным).
    """
    presets = _as_dict(cfg.scoring_v2.presets)
    raw = presets.get(sp.preset) if sp.preset is not None else None
    if not isinstance(raw, dict):
        return None

    def table(section: str, names: tuple[str, ...]) -> dict[str, float]:
        source = _as_dict(raw.get(section))
        out: dict[str, float] = {}
        for name in names:
            value = source.get(name)
            parsed = _unit(value)
            if parsed is None and value is not None:
                log.warning("scoring_v2: preset %s %s.%s invalid %r; using 0", sp.preset, section, name, value)
            out[name] = parsed if parsed is not None else 0.0
        return out

    weights = table("weights", CRITERIA)
    bonuses = table("bonuses", BONUSES)
    for name, value in sp.weight_overrides.items():
        parsed = _unit(value)
        if parsed is None:
            log.warning("scoring_v2: weight override %s invalid %r; ignored", name, value)
        elif name in weights:
            weights[name] = parsed
        elif name in bonuses:
            bonuses[name] = parsed
        else:
            log.warning("scoring_v2: weight override for unknown name %r; ignored", name)
    known = cfg.scoring_v2.known_countries
    return Preset(
        name=sp.preset,
        weights=weights,
        bonuses=bonuses,
        scales=_as_dict(raw.get("scales")),
        fx_to_usd=_as_dict(cfg.scoring_v2.fx_to_usd),
        country_groups=_as_dict(cfg.scoring_v2.country_groups),
        country_aliases=_as_dict(cfg.scoring_v2.country_aliases),
        known_countries=tuple(c for c in known if isinstance(c, str)) if isinstance(known, list) else (),
    )


# --------------------------- Критерии ---------------------------
# Каждый критерий → (значение 0..1 или None = «нет данных», пометка для reason).
_Scored = tuple[float | None, str]


def _scale(preset: Preset, name: str) -> dict:
    section = preset.scales.get(name)
    if not isinstance(section, dict):
        log.warning("scoring_v2: preset %s has no scale %r", preset.name, name)
        return {}
    return section


def _scale_value(preset: Preset, scale: dict, scale_name: str, key: str) -> float | None:
    value = _unit(scale.get(key))
    if value is None:
        log.warning("scoring_v2: preset %s scale %s.%s missing or invalid", preset.name, scale_name, key)
    return value


def _score_role_grade(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    """Роль: для target/adjacent — max(оценка по названию, tasks_fit × role_tasks_cap).

    other — всегда значение шкалы `other`, задачи его не поднимают.
    """
    kind = _enum(facts.get("role_kind"), ROLE_KINDS)
    if kind is None:
        return None, ""
    if kind == "other":
        return _scale_value(preset, _scale(preset, "role_grade"), "role_grade", "other"), "нецелевая роль"
    title, note = _title_score(kind, facts, sp, preset)
    tasks = _unit(facts.get("tasks_fit"))
    by_tasks = None
    if tasks is not None:
        cap = _unit(preset.scales.get("role_tasks_cap"))
        if cap is None:
            log.warning("scoring_v2: preset %s scale role_tasks_cap missing or invalid", preset.name)
        else:
            by_tasks = tasks * cap
    if by_tasks is None:
        return title, note
    # Названия нет (смежная роль не из списка) → 0: подняться можно только через задачи.
    if by_tasks > (title or 0.0):
        return by_tasks, "; ".join(n for n in (note, "роль оценена по задачам") if n)
    return title or 0.0, note


def _title_score(kind: str, facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    """Оценка роли по названию/грейду. None = смежная роль не найдена в профиле."""
    scale = _scale(preset, "role_grade")
    if kind == "adjacent":
        wanted = _text(facts.get("adjacent_role"))
        if wanted is not None:
            for name, pct in sp.adjacent_roles:
                if _norm(name) == _norm(wanted):
                    return pct / 100, f"смежная роль: {name}"
        return None, "смежная роль не найдена в профиле"
    ladder = preset.scales.get("grade_ladder")
    ladder = [g for g in ladder if isinstance(g, str)] if isinstance(ladder, list) else []
    vacancy_grade = _enum(facts.get("vacancy_grade"), GRADES)
    selected = [g for g in sp.grades if g in ladder]
    if vacancy_grade not in ladder or not selected:
        return _scale_value(preset, scale, "role_grade", "grade_unknown"), "грейд не указан"
    diffs = [ladder.index(vacancy_grade) - ladder.index(g) for g in selected]
    distance = min(abs(diff) for diff in diffs)
    candidates = []
    for diff in diffs:
        if abs(diff) != distance:
            continue
        key = ("same" if diff == 0 else
               ("above_1" if diff == 1 else "above_2plus") if diff > 0 else
               ("below_1" if diff == -1 else "below_2plus"))
        note = "" if diff == 0 else "грейд вакансии выше" if diff > 0 else "грейд вакансии ниже"
        value = _scale_value(preset, scale, "role_grade", key)
        candidates.append((value, note))
    return max(candidates, key=lambda item: item[0] if item[0] is not None else -1)


def _score_tasks(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    return _unit(facts.get("tasks_fit")), ""


def _to_month(amount: float, period: Any, hours_per_month: float | None) -> float | None:
    if period == "year":
        return amount / _MONTHS_PER_YEAR
    if period == "hour":
        return amount * hours_per_month if hours_per_month is not None else None
    return amount


_SALARY_MISSING_NOTE = "зарплата не указана"
_SALARY_PERIOD_NOTE = "период з/п неясен"
_SALARY_NEGOTIABLE_NOTE = "з/п ниже ожиданий, но обсуждается"


def _salary_bonus(facts: dict, sp: ScoringProfile, preset: Preset) -> tuple[float, str]:
    scale = _scale(preset, "salary")
    amount = _pos(facts.get("salary_max")) or _pos(facts.get("salary_min"))
    if amount is None:
        return 0.0, _SALARY_MISSING_NOTE
    currency = _enum(facts.get("salary_currency"), VACANCY_CURRENCIES)
    if currency is None or currency == "other":
        return 0.0, "валюта зарплаты неизвестна"
    if not sp.salary_expectations:
        return 0.0, "ожидания по зарплате не заданы"
    hours = _pos(scale.get("hours_per_month"))
    period = _enum(facts.get("salary_period"), PERIODS)
    vacancy = _to_month(amount, period, hours)
    currency = _canon_currency(currency)
    plank = next((p for p in sp.salary_expectations if _canon_currency(p[1]) == currency), None)
    if plank is not None:
        expected = _to_month(plank[0], plank[2], hours)
    else:
        first_amount, first_currency, first_period = sp.salary_expectations[0]
        rate_from = _pos(preset.fx_to_usd.get(_canon_currency(first_currency)))
        rate_to = _pos(preset.fx_to_usd.get(currency))
        if rate_from is None or rate_to is None:
            log.warning("scoring_v2: no fx rate for %s -> %s", first_currency, currency)
            return 0.0, "нет курса валюты"
        expected = _to_month(first_amount, first_period, hours)
        if expected is not None:
            expected = expected * rate_from / rate_to
    if vacancy is None or expected is None or expected <= 0:
        log.warning("scoring_v2: preset %s scale salary.hours_per_month missing or invalid", preset.name)
        return 0.0, ""
    if period is None:
        # Период не указан: сумма правдоподобна как месячная → месяц, иначе з/п «не указана».
        guess_low, guess_high = _pos(scale.get("period_guess_low")), _pos(scale.get("period_guess_high"))
        if guess_low is None or guess_high is None:
            log.warning("scoring_v2: preset %s scale salary.period_guess_* missing or invalid", preset.name)
            return 0.0, ""
        if not guess_low <= amount / expected <= guess_high:
            return 0.0, _SALARY_PERIOD_NOTE
    low = _pos(scale.get("low_ratio"))
    match, below = scale.get("bonus_match"), scale.get("bonus_below")
    if (low is None or not _is_num(match) or not 0 <= match <= 100
            or not _is_num(below) or not -100 <= below <= 0):
        log.warning("scoring_v2: preset %s scale salary thresholds missing or invalid", preset.name)
        return 0.0, ""
    ratio = vacancy / expected
    if ratio >= low:
        return float(match), "зарплата соответствует ожиданиям или выше"
    if facts.get("salary_negotiable") is True:
        return 0.0, _SALARY_NEGOTIABLE_NOTE
    return float(below), "зарплата ниже ожиданий"


def country_key(name: str, preset: Preset) -> str:
    """Каноническое название страны для сравнения: без регистра, через `country_aliases`."""
    key = _norm(name)
    for alias, target in preset.country_aliases.items():
        if isinstance(alias, str) and isinstance(target, str) and _norm(alias) == key:
            return _norm(target)
    return key


_country_key = country_key


def allowed_scoring_countries(sp: ScoringProfile, preset: Preset) -> set[str]:
    groups: dict[str, list[str]] = {}
    for name, members in preset.country_groups.items():
        if isinstance(name, str) and isinstance(members, list):
            groups[_country_key(name, preset)] = [_country_key(m, preset) for m in members if isinstance(m, str)]
    allowed: set[str] = set()
    for country in (*sp.relocation_ready, sp.location_country):
        if country is None:
            continue
        key = _country_key(country, preset)
        allowed.add(key)
        allowed.update(groups.get(key, ()))
    return allowed


def _score_format(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    work_format = _enum(facts.get("work_format"), WORK_FORMATS)
    if work_format is None:
        return None, "формат не указан"
    if not sp.format_preferences:
        return None, ""
    office_country = _text(facts.get("office_country"))
    # Правило «чужой офис» работает только если в профиле вообще задана география:
    # пустой список стран = «нет данных», а не «никуда не готов».
    allowed = allowed_scoring_countries(sp, preset) if work_format != "remote" and office_country is not None else set()
    note = ""
    if allowed:
        country = _country_key(office_country, preset)
        if country not in {_country_key(known, preset) for known in preset.known_countries}:
            # Неизвестная страна — не вердикт: считаем по обычной матрице.
            note = "страна офиса не распознана"
        elif country not in allowed:
            value = _unit(preset.scales.get("format_foreign_office"))
            if value is None:
                log.warning("scoring_v2: preset %s scale format_foreign_office missing or invalid", preset.name)
            return value, f"офис в стране вне списка переезда: {office_country}"
    values = []
    for preference in sp.format_preferences:
        row = _scale(preset, "format").get(preference)
        if not isinstance(row, dict):
            log.warning("scoring_v2: preset %s scale format.%s missing", preset.name, preference)
            continue
        value = _scale_value(preset, row, f"format.{preference}", work_format)
        if value is not None:
            values.append(value)
    return (max(values) if values else None), note


def _score_domain(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    domain = _enum(facts.get("domain"), DOMAINS)
    if domain is None:
        return None, ""
    if sp.domain_tiers is not None and domain in sp.domain_tiers:
        return _unit(sp.domain_tiers[domain]), ""
    return _scale_value(preset, _scale(preset, "domain"), "domain", domain), ""


def _score_company_tier(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    tier = _enum(facts.get("company_tier"), COMPANY_TIERS)
    if tier is None:
        return None, ""
    value = _scale_value(preset, _scale(preset, "company_tier"), "company_tier", tier)
    risky = preset.scales.get("startup_risk_domains")
    if value is None or tier != "startup" or not isinstance(risky, list):
        return value, ""
    if _enum(facts.get("domain"), DOMAINS) not in risky:
        return value, ""
    penalty = _unit(preset.scales.get("startup_risk_penalty"))
    if penalty is None:
        log.warning("scoring_v2: preset %s scale startup_risk_penalty missing or invalid", preset.name)
        return value, ""
    return max(0.0, value - penalty), "стартап в рискованном домене"


def _score_company_model(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    model = _enum(facts.get("company_model"), COMPANY_MODELS)
    if model is None:
        return None, ""
    return _scale_value(preset, _scale(preset, "company_model"), "company_model", model), ""


def _score_employment(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    employment = _enum(facts.get("employment"), EMPLOYMENTS)
    if employment is None:
        return None, ""
    scale = _scale(preset, "employment")
    if employment != "contract":
        return _scale_value(preset, scale, "employment", employment), ""
    months = facts.get("contract_months")
    long_from = scale.get("contract_long_months")
    if not _is_num(months) or months < 0:
        return _scale_value(preset, scale, "employment", "contract_unknown"), "срок контракта не указан"
    if not _is_num(long_from):
        log.warning("scoring_v2: preset %s scale employment.contract_long_months invalid", preset.name)
        return None, ""
    key = "contract_long" if months >= long_from else "contract_short"
    return _scale_value(preset, scale, "employment", key), ""


def _score_currency(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    kind = _enum(facts.get("pay_currency_kind"), PAY_CURRENCY_KINDS)
    if kind is None or sp.location_region is None:
        return None, ""
    row = _scale(preset, "currency").get(sp.location_region)
    if not isinstance(row, dict):
        log.warning("scoring_v2: preset %s scale currency.%s missing", preset.name, sp.location_region)
        return None, ""
    return _scale_value(preset, row, f"currency.{sp.location_region}", kind), ""


def _score_stack(facts: dict, sp: ScoringProfile, preset: Preset) -> _Scored:
    stack = facts.get("stack_vacancy")
    if not isinstance(stack, list) or not sp.skills:
        return None, ""
    items = {_norm(item) for item in stack if _text(item) is not None}
    if not items:
        return None, ""
    skills = {_norm(skill) for skill in sp.skills}
    return len(items & skills) / len(items), ""


_SCORERS = {
    "role_grade": _score_role_grade,
    "tasks": _score_tasks,
    "format": _score_format,
    "domain": _score_domain,
    "company_tier": _score_company_tier,
    "company_model": _score_company_model,
    "employment": _score_employment,
    "currency": _score_currency,
    "stack": _score_stack,
}

_CAP_NOTES = {"empty": "мало деталей", "medium": "средняя детализация"}


def _salary_warning(facts: dict) -> str:
    amounts = sorted({_pos(facts.get(key)) for key in ("salary_min", "salary_max")} - {None})
    amount = "–".join(str(int(value)) if value.is_integer() else str(value) for value in amounts)
    currency = facts.get("salary_currency")
    suffix = {"year": "/год", "hour": "/час"}.get(_enum(facts.get("salary_period"), PERIODS), "")
    return f"⚠️ указано {amount} {currency}{suffix}, но з/п обсуждается"


# --------------------------- Итог ---------------------------
def score_v2(facts: dict, profile_scoring: ScoringProfile, preset: Preset) -> V2Result:
    """Итоговый балл: raw = Σ(w·v)/Σ(w всех критериев)·100 → бонусы → 0..100 → потолок."""
    if not isinstance(facts, dict):
        log.warning("scoring_v2: facts is %s, not dict; treated as empty", type(facts).__name__)
        facts = {}

    scored: list[tuple[str, float, float | None, str]] = []
    for name in CRITERIA:
        value, note = _SCORERS[name](facts, profile_scoring, preset)
        weight = _unit(preset.weights.get(name)) or 0.0
        scored.append((name, weight, value, note))

    warnings: tuple[str, ...] = ()
    salary_bonus, salary_note = _salary_bonus(facts, profile_scoring, preset)
    if salary_note == _SALARY_NEGOTIABLE_NOTE:
        warnings = (_salary_warning(facts),)

    weight_sum = sum(weight for _, weight, _, _ in scored)
    has_data = weight_sum > 0 and any(weight > 0 and value is not None for _, weight, value, _ in scored)
    breakdown = [
        CriterionScore(
            name=name,
            weight=weight,
            value=value,
            contribution=weight * value / weight_sum * 100 if has_data and value is not None else 0.0,
            note=note,
        )
        for name, weight, value, note in scored
    ]
    notes = [note for _, _, _, note in scored if note]
    if salary_note:
        notes.append(salary_note)
    if not has_data:
        notes.append("нет данных для оценки")
        return V2Result(
            score=None, raw=None, cap=None, bonuses={}, breakdown=breakdown,
            reason="; ".join(notes), warnings=warnings, salary_note=salary_note,
        )

    raw = sum(item.contribution for item in breakdown)
    bonuses: dict[str, float] = {}
    for name in BONUSES:
        points = (_unit(preset.bonuses.get(name)) or 0.0) * 100
        if facts.get(_BONUS_FACTS[name]) is True and points > 0:
            bonuses[name] = points
    final = max(0.0, min(raw + sum(bonuses.values()) + salary_bonus, 100.0))

    cap: int | None = None
    detail = _enum(facts.get("detail_level"), DETAIL_LEVELS)
    if detail in _CAP_NOTES:
        limit = _scale(preset, "detail_caps").get(detail)
        if _is_num(limit) and 0 <= limit <= 100:
            if detail == "empty" and has_role_or_company(facts):
                limit = None
        else:
            log.warning("scoring_v2: preset %s scale detail_caps.%s missing or invalid", preset.name, detail)
            limit = None
        if limit is not None:
            cap = int(limit)
            if final > cap:
                final = float(cap)
                notes.append(f"потолок {cap}: {_CAP_NOTES[detail]}")

    return V2Result(
        score=math.floor(final + 0.5), raw=raw, cap=cap, bonuses=bonuses, breakdown=breakdown, reason="; ".join(notes), warnings=warnings,
        salary_bonus=salary_bonus, salary_note=salary_note,
    )


# --------------------------- Валидация ---------------------------
def _check_unit_table(errors: list[str], where: str, table: Any, allowed: tuple[str, ...] | None) -> None:
    if not isinstance(table, dict):
        errors.append(f"{where}: ожидается словарь, получено {table!r}")
        return
    for name, value in table.items():
        if allowed is not None and name not in allowed:
            hint = "; зарплата теперь бонус: scales.salary.bonus_match/bonus_below" if name == "salary" and where.endswith((".weights", ".weight_overrides")) else ""
            errors.append(f"{where}: неизвестное имя {name!r}{hint}")
        elif _unit(value) is None:
            errors.append(f"{where}.{name}: ожидается число 0..1, получено {value!r}")


def _check_scales(errors: list[str], where: str, scales: Any) -> None:
    if not isinstance(scales, dict):
        errors.append(f"{where}: ожидается словарь, получено {scales!r}")
        return

    def require(section: str, keys: tuple[str, ...], ok, expected: str, source: Any = None) -> None:
        table = scales.get(section) if source is None else source
        if not isinstance(table, dict):
            errors.append(f"{where}.{section}: ожидается словарь")
            return
        for key in keys:
            if not ok(table.get(key)):
                errors.append(f"{where}.{section}.{key}: ожидается {expected}, получено {table.get(key)!r}")

    def unit_ok(value: Any) -> bool:
        return _unit(value) is not None

    def pos_ok(value: Any) -> bool:
        return _pos(value) is not None

    ladder = scales.get("grade_ladder")
    if not isinstance(ladder, list) or not ladder or any(g not in GRADES for g in ladder):
        errors.append(f"{where}.grade_ladder: ожидается список грейдов из {list(GRADES)}")
    require(
        "role_grade", ("same", "above_1", "below_1", "above_2plus", "below_2plus", "grade_unknown", "other"),
        unit_ok, "число 0..1",
    )
    if not unit_ok(scales.get("role_tasks_cap")):
        errors.append(f"{where}.role_tasks_cap: ожидается число 0..1, получено {scales.get('role_tasks_cap')!r}")
    require("salary", ("bonus_match",), lambda v: _is_num(v) and 0 <= v <= 100, "число 0..100")
    require("salary", ("bonus_below",), lambda v: _is_num(v) and -100 <= v <= 0, "число -100..0")
    require(
        "salary",
        ("hours_per_month", "low_ratio", "period_guess_low",
         "period_guess_high"),
        pos_ok, "число > 0",
    )
    formats = _as_dict(scales.get("format"))
    for preference in FORMAT_CHOICES:
        require(f"format.{preference}", WORK_FORMATS, unit_ok, "число 0..1", source=formats.get(preference))
    if not unit_ok(scales.get("format_foreign_office")):
        errors.append(f"{where}.format_foreign_office: ожидается число 0..1")
    require("domain", DOMAINS, unit_ok, "число 0..1")
    require("company_tier", COMPANY_TIERS, unit_ok, "число 0..1")
    risky = scales.get("startup_risk_domains")
    if not isinstance(risky, list) or any(d not in DOMAINS for d in risky):
        errors.append(f"{where}.startup_risk_domains: ожидается список доменов из {list(DOMAINS)}")
    if not unit_ok(scales.get("startup_risk_penalty")):
        errors.append(f"{where}.startup_risk_penalty: ожидается число 0..1")
    require("company_model", COMPANY_MODELS, unit_ok, "число 0..1")
    require(
        "employment", ("full_time", "contract_long", "contract_short", "contract_unknown", "project", "part_time"),
        unit_ok, "число 0..1",
    )
    require("employment", ("contract_long_months",), lambda v: _is_num(v) and v >= 0, "число >= 0")
    currencies = _as_dict(scales.get("currency"))
    for region in LOCATION_REGIONS:
        require(f"currency.{region}", PAY_CURRENCY_KINDS, unit_ok, "число 0..1", source=currencies.get(region))
    require("detail_caps", ("empty", "medium"), lambda v: _is_num(v) and 0 <= v <= 100, "число 0..100")


def _check_profile(errors: list[str], where: str, raw: dict, presets: dict) -> None:
    for key in raw:
        if key not in _SCORING_KEYS:
            errors.append(f"{where}: неизвестное поле {key!r}")

    preset = raw.get("preset")
    if preset is not None and (not isinstance(preset, str) or not isinstance(presets.get(preset), dict)):
        errors.append(f"{where}: неизвестный preset {preset!r}")

    for key, allowed in (("grade", GRADES), ("format_preference", FORMAT_PREFERENCES),
                         ("employment_preference", EMPLOYMENT_PREFERENCES)):
        value = raw.get(key)
        if value is not None and not _valid_selection(value, allowed, grade=key == "grade"):
            errors.append(f"{where}.{key}: ожидается значение или непустой список значений из {list(allowed)}, получено {value!r}")

    for key, allowed in (
        ("location_region", LOCATION_REGIONS),
    ):
        value = raw.get(key)
        if value is not None and _enum(value, allowed) is None:
            errors.append(f"{where}.{key}: ожидается одно из {list(allowed)}, получено {value!r}")

    country = raw.get("location_country")
    if country is not None and _text(country) is None:
        errors.append(f"{where}.location_country: ожидается непустая строка, получено {country!r}")

    def check_list(key: str, parse, expected: str) -> None:
        value = raw.get(key)
        if key == "relocation_ready" and value is False:
            return
        if value is None:
            return
        if not isinstance(value, list):
            errors.append(f"{where}.{key}: ожидается список, получено {value!r}")
            return
        for index, item in enumerate(value):
            if parse(item) is None:
                errors.append(f"{where}.{key}[{index}]: ожидается {expected}, получено {item!r}")

    check_list("relocation_ready", _text, "непустая строка")
    check_list(
        "salary_expectations", _valid_plank,
        f"{{amount > 0, currency из {list(PLANK_CURRENCIES)}, period из {list(PERIODS)}}}",
    )
    check_list("adjacent_roles", _valid_adjacent, "{name: непустая строка, pct: число 0..100}")

    if raw.get("weight_overrides") is not None:
        _check_unit_table(errors, f"{where}.weight_overrides", raw["weight_overrides"], CRITERIA + BONUSES)
    if raw.get("domain_tiers") is not None:
        _check_unit_table(errors, f"{where}.domain_tiers", raw["domain_tiers"], DOMAINS)


@dataclass(frozen=True)
class ProfileCheck:
    missing: tuple[str, ...] = ()
    invalid: tuple[str, ...] = ()


def validate_scoring_v2_split(
    cfg: Config, profiles: Mapping[str, Profile],
) -> tuple[list[str], dict[str, ProfileCheck]]:
    """Return global errors and profile checks keyed by profile.

    Each ProfileCheck contains missing fields and invalid values; valid profiles are omitted.
    Raw dictionaries are checked, including values discarded by `effective_scoring`.
    """
    errors: list[str] = []
    section = cfg.scoring_v2

    presets = section.presets
    if not isinstance(presets, dict) or not presets:
        errors.append(f"scoring_v2.presets: ожидается непустой словарь пресетов, получено {presets!r}")
        presets = {}
    for name, preset in presets.items():
        where = f"scoring_v2.presets.{name}"
        if not isinstance(preset, dict):
            errors.append(f"{where}: ожидается словарь, получено {preset!r}")
            continue
        _check_unit_table(errors, f"{where}.weights", preset.get("weights"), CRITERIA)
        _check_unit_table(errors, f"{where}.bonuses", preset.get("bonuses"), BONUSES)
        _check_scales(errors, f"{where}.scales", preset.get("scales"))

    fx = section.fx_to_usd
    if not isinstance(fx, dict):
        errors.append(f"scoring_v2.fx_to_usd: ожидается словарь, получено {fx!r}")
    else:
        for currency in PLANK_CURRENCIES:
            if _pos(fx.get(currency)) is None:
                errors.append(f"scoring_v2.fx_to_usd.{currency}: ожидается курс > 0, получено {fx.get(currency)!r}")

    groups = section.country_groups
    if not isinstance(groups, dict):
        errors.append(f"scoring_v2.country_groups: ожидается словарь, получено {groups!r}")
    else:
        for name, members in groups.items():
            if not isinstance(members, list) or any(_text(m) is None for m in members):
                errors.append(f"scoring_v2.country_groups.{name}: ожидается список названий стран")

    aliases = section.country_aliases
    if not isinstance(aliases, dict):
        errors.append(f"scoring_v2.country_aliases: ожидается словарь, получено {aliases!r}")
    else:
        for alias, target in aliases.items():
            if _text(alias) is None or _text(target) is None:
                errors.append(
                    f"scoring_v2.country_aliases.{alias}: ожидается пара непустых строк, получено {target!r}"
                )

    known = section.known_countries
    if not isinstance(known, list) or any(_text(c) is None for c in known):
        errors.append("scoring_v2.known_countries: ожидается список непустых названий стран")

    profile_errors = {}
    for key, profile in profiles.items():
        try:
            raw = derived_scoring_raw(profile)
            found = []
            _check_profile(found, f"profile {key!r} scoring", raw, presets)
            missing = _missing_from_raw(profile, raw)
            check = ProfileCheck(tuple(missing), tuple(found))
        except Exception as exc:
            check = ProfileCheck(invalid=(f"profile {key!r}: проверка упала: {type(exc).__name__}: {exc}",))
        if check.missing or check.invalid:
            profile_errors[key] = check
    return errors, profile_errors


def validate_scoring_v2(cfg: Config, profiles: Mapping[str, Profile]) -> list[str]:
    """Return global and per-profile validation errors in one list."""
    global_errors, profile_errors = validate_scoring_v2_split(cfg, profiles)
    result = list(global_errors)
    for check in profile_errors.values():
        result.extend(check.invalid)
        if check.missing:
            result.append("неполный профиль, не заполнено: " + ", ".join(check.missing))
    return result
