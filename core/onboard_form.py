"""Pure questionnaire definitions and answer parsing.

Add a field by adding one Field record to FIELDS, with its callbacks and text.
"""

import copy
import logging
import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
from typing import Any

from core.direction import DIRECTION_LABELS, DOMAIN_LABELS, MARKERS, map_target_domains
from core.language_req import LANGUAGE_NAMES, LANGUAGES
from core.scoring_v2 import (
    DIRECTION_PRESETS,
    EMPLOYMENT_PREFERENCES,
    FALLBACK_PRESET,
    FORMAT_CHOICES,
    FORMAT_PREFERENCES,
    GRADES,
    PERIODS,
    PLANK_CURRENCIES,
    read_selection,
)


@dataclass(frozen=True)
class Reject:
    """Describe an invalid answer.

    For a list answer rejected because of one item, `items` holds the parsed items and `index` the bad one,
    so a suggestion can replace just that item.
    """
    reason: str
    example: str
    suggestions: tuple[str, ...] = ()
    items: tuple[str, ...] = ()
    index: int | None = None


@dataclass(frozen=True)
class ToggleAdd:
    """A typed answer to a multi-choice step: option values to switch on, plus text for the user.

    `notice` says what was added and, in plain words, which typed items were not recognised (never silently
    dropped and never stored).
    """
    values: tuple[str, ...]
    notice: str


@dataclass(frozen=True)
class FollowUp:
    """Describe a required follow-up question."""
    step: str
    value: Any
    options: tuple[str, ...] = ()


def _default_level_words() -> dict[str, str]:
    from core.config import OnboardFormCfg

    return OnboardFormCfg().language_level_words


@dataclass(frozen=True)
class Refs:
    """Hold reference data used to parse answers."""
    known_countries: tuple[str, ...] = ()
    country_aliases: Mapping[str, str] = field(default_factory=dict)
    country_groups: tuple[str, ...] = ()
    city_hints: Mapping[str, str] = field(default_factory=dict)
    generic_keywords: frozenset[str] = frozenset()
    fx_to_usd: Mapping[str, float] = field(default_factory=dict)
    salary_min_usd: float = 100.0
    salary_max_usd: float = 100_000.0
    country_names_ru: Mapping[str, str] = field(default_factory=dict)
    # Country (in the user's language) shown in "Например: …" of a country rejection; set per draft from the
    # profile's own country of residence. Empty → a suggestion, else a neutral word.
    country_example: str = ""
    language_level_words: Mapping[str, str] = field(default_factory=_default_level_words)


FOLLOWUP_CURRENCY = "currency"
FOLLOWUP_CONFIRM_AMOUNT = "confirm_amount"
FOLLOWUP_LANGUAGE_LEVEL = "language_level"
FOLLOWUP_ADJACENT_PCT = "adjacent_pct"
FOLLOWUP_RELOCATION_COUNTRIES = "relocation_countries"
FOLLOWUP_TRANSLATION = "translation"
TEXT_TYPE_HINT = "Напиши ответ сообщением"
KIND_BUTTONS = "buttons"
KIND_TEXT = "text"
KIND_LIST = "list"
KIND_ROLES = "roles"
KIND_ADJACENT = "adjacent"
KIND_RELOCATION = "relocation"
KIND_SALARY = "salary"
KIND_LANGUAGES = "languages"
KIND_CONTACTS = "contacts"
BUTTON_CONFIRM = "confirm"
BUTTON_NONE = "none"
BUTTON_SKIP = "skip"
FORMAT_ANY = "any"
DIRECTION_OTHER = "other"
NOT_FILLED = "не заполнено"
REGION_BY_COUNTRY = {"Russia": "ru"}
GRADE_LABELS = {
    "intern": "Intern", "junior": "Junior", "middle": "Middle", "senior": "Senior",
    "lead": "Lead", "head": "Head", "c_level": "C-level",
}
FORMAT_LABELS = {"remote_only": "Удалёнка", "hybrid": "Гибрид", "office": "Офис", FORMAT_ANY: "Любой"}
EMPLOYMENT_LABELS = {
    "full_time": "Полная", "part_time": "Частичная", "contract": "Контракт", "project": "Проект", FORMAT_ANY: "Любая",
}
LANGUAGE_LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2", "родной")
LEVEL_NATIVE = "родной"
ADJACENT_PCT_OPTIONS = (10, 20, 40, 60, 80)
CURRENCY_ALIASES = {
    "$": "USD", "доллар": "USD", "usd": "USD", "€": "EUR", "евро": "EUR", "eur": "EUR",
    "₽": "RUB", "руб": "RUB", "р": "RUB", "rub": "RUB", "rur": "RUB", "usdt": "USDT", "tether": "USDT",
}
# Aliases matched as word prefixes.
CURRENCY_STEMS = ("доллар", "руб")
SALARY_MONTH_MARKERS = (r"в\s+месяц\w*", r"в\s+мес\.?", r"/\s*месяц\w*", r"/\s*мес\.?",
                        r"мес\.?", r"per\s+month", r"a\s+month", r"/\s*month", r"/\s*mo", r"monthly")
SALARY_OTHER_PERIOD_MARKERS = (
    r"год\w*", r"year\w*", r"annual\w*", r"час\w*", r"hour\w*", r"недел\w*", r"week\w*",
    r"день", r"дн(?:я|ю|ей|ем|е)\w*", r"day\w*", r"daily",
)
SALARY_THOUSAND_MARKERS = (r"тысяч\w*", r"тыс\.?", r"k", r"к")
WEB_TLDS = frozenset({"com", "org", "net", "ru", "рф", "io", "co", "uk", "de", "dev", "info", "me"})
# TLDs that are also common technology suffixes (`asp.net/c#`, `socket.io/...`): never a link without scheme/www.
LINK_TECH_SUFFIXES = frozenset({"net", "io", "js", "ai", "dev", "app"})
logger = logging.getLogger(__name__)


def _norm(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


LIST_EXAMPLE = "пункт один, пункт два"


def list_limit_reject(limit: int, example: str = LIST_EXAMPLE) -> Reject:
    """The rejection for a list longer than `limit` (typed or confirmed from the CV)."""
    return Reject(f"Можно указать не больше {limit} пунктов.", example)


def parse_list(
    text: str, *, limit: int | None, min_len: int = 2, max_len: int = 60, example: str = LIST_EXAMPLE
) -> list[str] | Reject:
    """Parse and validate a list of answers."""
    if not isinstance(text, str):
        return Reject("Напиши список текстом.", example)
    result = []
    seen = set()
    for piece in re.split(r"[,;\n]", text):
        item = " ".join(piece.split())
        if not item:
            continue
        if _looks_like_link(item):
            return Reject(f"Убери ссылку или упоминание из «{item}».", example)
        if not min_len <= len(item) <= max_len:
            return Reject(f"Пункт «{item}» должен содержать от {min_len} до {max_len} символов.", example)
        if item.casefold() not in seen:
            result.append(item)
            seen.add(item.casefold())
    if not result:
        return Reject("Напиши хотя бы один пункт.", example)
    if limit is not None and len(result) > limit:
        return list_limit_reject(limit, example)
    return result


def _looks_like_link(item: str) -> bool:
    """A scheme, `www.`, `t.me/`, `@` or `domain.tld/path` with a lower-case web TLD.

    A bare `label.tld` is NOT a link: in a role or keyword list it is harmless text, while treating it as a
    link would reject real answers such as `asp.net`, `socket.io`, `next.js`. So `site.ru` passes as text.
    """
    if re.search(r"://|\bwww\.|t\.me/", item, re.I) or "@" in item:
        return True
    match = re.fullmatch(r"([\w-]+(?:\.[\w-]+)+)/\S*", item)
    if not match or match.group(1) != match.group(1).lower():
        return False
    tld = match.group(1).rsplit(".", 1)[-1]
    return tld in WEB_TLDS and tld not in LINK_TECH_SUFFIXES


def validate_keywords(items: list[str], generic: Collection[str]) -> list[str] | Reject:
    """Reject overly broad or short keywords."""
    generic_set = {_norm(x) for x in generic}
    short, broad = [], []
    for item in items:
        word = item.strip()
        special = any(c.isdigit() or (not c.isalnum() and not c.isspace()) for c in word)
        capitals = any(c.isalpha() for c in word) and word.upper() == word
        if len(word) < 4 and not (special or capitals):
            short.append(item)
        if _norm(word) in generic_set:
            broad.append(item)
    if short or broad:
        details = []
        if short:
            details.append("слишком короткие: " + ", ".join(short))
        if broad:
            details.append("слишком общие: " + ", ".join(broad))
        return Reject(
            "; ".join(details) + " — такие слова находят слишком много неподходящих вакансий.",
            "специалист по подбору, HR",
        )
    return items


COUNTRY_EXAMPLE_FALLBACK = "название страны"


def country_display(refs: Refs, name: str) -> str:
    """A canonical country or group name in the user's language (`country_names_ru`), else as is."""
    names = refs.country_names_ru if isinstance(refs.country_names_ru, Mapping) else {}
    value = names.get(name)
    return value if isinstance(value, str) and value else name


def country_example(refs: Refs, suggestions: tuple[str, ...] = ()) -> str:
    """Example for a country rejection: the profile's own country, else the first suggestion, else a neutral word."""
    if isinstance(refs.country_example, str) and refs.country_example.strip():
        return refs.country_example.strip()
    if suggestions:
        return country_display(refs, suggestions[0])
    return COUNTRY_EXAMPLE_FALLBACK


def resolve_country(text: str, refs: Refs, *, allow_groups: bool = False) -> str | Reject:
    """Resolve a country using the supplied references."""
    if not isinstance(text, str):
        return Reject("Укажи страну текстом.", country_example(refs))
    key = _norm(text)
    choices = {_norm(x): x for x in refs.known_countries if isinstance(x, str)}
    if allow_groups:
        choices.update({_norm(x): x for x in refs.country_groups if isinstance(x, str)})
    targets = dict(choices)
    choices.update({
        _norm(k): targets[_norm(v)] for k, v in refs.country_aliases.items()
        if isinstance(k, str) and isinstance(v, str) and _norm(v) in targets
    })
    if key in choices:
        return choices[key]
    cities = {_norm(k): v for k, v in refs.city_hints.items()}
    if key in cities:
        hint = (cities[key],)
        return Reject(f"Для «{text}» укажи страну, а не город.", country_example(refs, hint), hint)
    suggestions = tuple(dict.fromkeys(choices[x] for x in get_close_matches(key, choices, n=5)))
    return Reject(f"Не удалось узнать страну «{text}».", country_example(refs, suggestions), suggestions)


def resolve_countries(
    text: str, refs: Refs, *, limit: int | None = None, allow_groups: bool = False
) -> list[str] | Reject:
    """Resolve a list of countries using the supplied references."""
    items = parse_list(text, limit=limit, example=country_example(refs))
    if isinstance(items, Reject):
        return items
    result = []
    seen = set()
    for index, item in enumerate(items):
        country = resolve_country(item, refs, allow_groups=allow_groups)
        if isinstance(country, Reject):
            return replace(country, items=tuple(items), index=index)
        if _norm(country) not in seen:
            result.append(country)
            seen.add(_norm(country))
    return result


def region_for(country: str) -> str:
    """Return the scoring region for a country."""
    return REGION_BY_COUNTRY.get(country, "abroad")


def salary_with_currency(
    amount: Any, currency: str, refs: Refs, *, confirmed: bool = False
) -> dict | Reject | FollowUp:
    """Validate a salary amount and currency."""
    example = "2000 USD"
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount < float("inf"):
        return Reject("Укажи положительную сумму.", example)
    if not isinstance(currency, str) or currency not in PLANK_CURRENCIES:
        return Reject("Поддерживаются валюты: " + ", ".join(PLANK_CURRENCIES), example)
    amount = int(amount) if amount == int(amount) else amount
    plank = {"amount": amount, "currency": currency, "period": "month"}
    rate = refs.fx_to_usd.get(currency)
    valid_config = (_finite_number(rate) and rate > 0 and _finite_number(refs.salary_min_usd)
                    and _finite_number(refs.salary_max_usd)
                    and 0 < refs.salary_min_usd < refs.salary_max_usd)
    if not valid_config:
        logger.warning("Invalid salary conversion rate or bounds for %s", currency)
    if not confirmed and valid_config and not refs.salary_min_usd <= amount * rate <= refs.salary_max_usd:
        return FollowUp(FOLLOWUP_CONFIRM_AMOUNT, plank, ("yes", "no"))
    return plank


def _finite_number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _salary_periods(text: str) -> str | Reject:
    if re.search(r"(?<!\w)(?:" + "|".join(SALARY_OTHER_PERIOD_MARKERS) + r")(?!\w)", text, re.I):
        return Reject("Укажи сумму за месяц.", "2000 USD")
    pattern = r"(?:(?<!\w)|(?=/))(?:" + "|".join(SALARY_MONTH_MARKERS) + r")(?!\w)"
    return re.sub(pattern, " ", text, flags=re.I)


def _salary_multiplier(text: str, end: int) -> tuple[int, str]:
    pattern = r"\s*(?:" + "|".join(SALARY_THOUSAND_MARKERS) + r")(?!\w)"
    match = re.match(pattern, text[end:], re.I)
    if match:
        return 1000, text[:end] + " " + text[end + match.end():]
    return 1, text


def parse_salary(text: str, refs: Refs, *, confirmed: bool = False) -> dict | Reject | FollowUp:
    """Parse a salary answer."""
    example = "2000 USD"
    if not isinstance(text, str):
        return Reject("Напиши одну сумму и валюту.", example)
    text = _salary_periods(text)
    if isinstance(text, Reject):
        return text
    text = re.sub(r"^\s*(?:от|from)(?!\w)\s*", "", text, flags=re.I)
    # Grouped digits may use spaces, apostrophes or punctuation; a final short group is decimal.
    pattern = r"\d{1,3}(?:[ \u00a0\u2009']\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)*"
    numbers = list(re.finditer(pattern, text))
    if len(numbers) != 1 or re.search(r"-\s*\d", text):
        return Reject("Укажи одно положительное число — минимальную сумму.", example)
    match = numbers[0]
    multiplier, text = _salary_multiplier(text, match.end())
    raw = re.sub(r"[ \u00a0\u2009']", "", match.group())
    if not re.fullmatch(r"\d+(?:[.,]\d+)*", raw):
        return Reject("Не удалось прочитать сумму.", example)
    parts = re.split(r"[.,]", raw)
    if len(parts) > 1:
        if len(parts) == 2 and parts[0] == "0":
            raw = ".".join(parts)
        elif all(len(p) == 3 for p in parts[1:]):
            raw = "".join(parts)
        elif all(len(p) == 3 for p in parts[1:-1]) and len(parts[-1]) != 3:
            raw = "".join(parts[:-1]) + "." + parts[-1]
        else:
            return Reject("Не удалось прочитать сумму.", example)
    try:
        amount = float(raw) * multiplier
    except (ValueError, OverflowError):
        return Reject("Не удалось прочитать сумму.", example)
    if not 0 < amount < float("inf"):
        return Reject("Укажи положительную сумму.", example)
    amount = int(amount) if amount.is_integer() else amount
    rest = text[:match.start()] + " " + text[match.end():]
    found = []
    aliases = dict(CURRENCY_ALIASES)
    aliases.update({code.casefold(): code for code in PLANK_CURRENCIES})
    for alias in sorted(aliases, key=len, reverse=True):
        code = aliases[alias]
        if code not in PLANK_CURRENCIES:
            continue
        suffix = r"\w*" if alias in CURRENCY_STEMS else ""
        token = re.escape(alias) + suffix
        if alias.isalpha():
            token = r"(?<!\w)" + token + r"(?!\w)"
        rest, count = re.subn(token, " ", rest, flags=re.I)
        found.extend([code] * count)
    if len(set(found)) > 1:
        return Reject("Укажи только одну валюту.", example)
    if rest.strip(" .,;\t\r\n") or len(found) > 1:
        return Reject("Поддерживаются валюты: " + ", ".join(PLANK_CURRENCIES), example)
    if not found:
        return FollowUp(FOLLOWUP_CURRENCY, amount, PLANK_CURRENCIES)
    return salary_with_currency(amount, found[0], refs, confirmed=confirmed)


def _language_codes(name: str) -> list[str]:
    result = []
    for code, aliases in LANGUAGES.items():
        for alias in aliases:
            suffix = r"\w*" if re.search(r"[а-яё]", alias, re.I) else ""
            if re.search(r"(?<!\w)" + re.escape(alias) + suffix + r"(?!\w)", name, re.I):
                result.append(code)
                break
    return result


def format_languages(pairs: Iterable[tuple[str, str]]) -> list[str] | Reject:
    """Format language and proficiency pairs."""
    result, seen = [], set()
    for name, level in pairs:
        if not isinstance(name, str) or not name.strip() or level not in LANGUAGE_LEVELS:
            return Reject("Укажи язык и уровень из списка.", "английский B2")
        if _norm(name) not in seen:
            result.append(f"{name.strip()} {level}")
            seen.add(_norm(name))
    return result


def parse_languages(text: str, *, limit: int | None = None,
                    level_words: Mapping[str, str] | None = None) -> list[str] | Reject | FollowUp:
    """Parse languages and proficiency levels."""
    items = parse_list(text, limit=limit, example="русский родной, английский B2")
    if isinstance(items, Reject):
        return items
    pairs, seen = [], set()
    if level_words is None:
        level_words = _default_level_words()
    for item in items:
        normalized = item.lower().replace("ё", "е")
        matches = [(m.start(), m.end(), m.group().upper().translate(str.maketrans("АВС", "ABC")))
                   for m in re.finditer(r"(?<!\w)[abcавс][12](?!\w)", normalized)]
        for word, level in sorted((level_words or {}).items(), key=lambda pair: len(pair[0]), reverse=True):
            parts = re.split(r"[-\s]+", word.lower().replace("ё", "е"))
            pattern = r"(?<!\w)" + r"[-\s]+".join(map(re.escape, parts)) + r"(?!\w)"
            for match in re.finditer(pattern, normalized):
                if not any(match.start() < end and match.end() > start for start, end, _ in matches):
                    matches.append((match.start(), match.end(), level))
        if len({level for _, _, level in matches}) > 1:
            return Reject("Укажи один уровень для каждого языка.", "английский B2")
        level = None
        name = item
        if matches:
            level = matches[0][2]
            for start, end, _ in sorted(matches, reverse=True):
                name = name[:start] + " " + name[end:]
            name = re.sub(r"\(\s*\)", " ", name).strip(" -—:()[]\t")
        if not name:
            return Reject("Укажи язык вместе с уровнем.", "английский B2")
        codes = _language_codes(name)
        if len(codes) > 1:
            return Reject("Укажи один язык в пункте, разделяя языки запятыми.", "английский B2, немецкий B1")
        name = LANGUAGE_NAMES[codes[0]] if codes else name
        if _norm(name) not in seen:
            pairs.append((name, level))
            seen.add(_norm(name))
    if any(level is None for _, level in pairs):
        return FollowUp(FOLLOWUP_LANGUAGE_LEVEL, pairs, LANGUAGE_LEVELS)
    return format_languages(pairs)


def adjacent_with_pct(pairs: Iterable[tuple[str, int]]) -> list[dict] | Reject:
    """Build adjacent roles with selected percentages."""
    result = []
    for name, pct in pairs:
        if not isinstance(name, str) or not name.strip() or type(pct) is not int or pct not in ADJACENT_PCT_OPTIONS:
            return Reject("Укажи должность и процент из списка.", "специалист, 60 %")
        result.append({"name": name.strip(), "pct": pct})
    return result


def merge_roles(roles: list[str], translations: list[str]) -> list[str]:
    """Merge roles and translations without duplicates."""
    result, seen = [], set()
    for role in roles + translations:
        if role.casefold() not in seen:
            result.append(role)
            seen.add(role.casefold())
    return result


@dataclass(frozen=True)
class Option:
    """Represent a button option."""
    value: Any
    label: str


@dataclass(frozen=True)
class FollowUpSpec:
    """Define a follow-up question."""
    step: str
    question: str
    options: Callable[[], tuple[Option, ...]] | None = None
    typed: bool = False  # The step asks for a typed answer (shows `TEXT_TYPE_HINT`).


@dataclass(frozen=True)
class Field:
    """Define one questionnaire field."""
    key: str
    title: str
    question: str
    kind: str
    covers: tuple[str, ...]
    read: Callable[[Any], Any]
    store: Callable[[dict, Any], None]
    render: Callable[[Any], str]
    question_no_prefill: str = ""
    question_redo: str = ""
    options: Callable[[], tuple[Option, ...]] | None = None
    multi: bool = False
    extra_buttons: tuple[Option, ...] = ()
    prefill: Callable[[Any], Any] | None = None
    parse: Callable[[str, Refs, int | None], Any] | None = None
    validate: Callable[[Any, Refs], Any] | None = None
    followups: tuple[FollowUpSpec, ...] = ()
    list_limit: int | None = None
    llm_check: bool = False
    required: bool = True
    condition: Callable[[Any], bool] | None = None
    ask_if: Callable[[Any], bool] | None = None
    max_attempts: int = 3


def asks_text(item: Field) -> bool:
    """The field's main question takes a typed answer (structural: a parser and not a button kind)."""
    return item.parse is not None and item.kind not in (KIND_BUTTONS, KIND_RELOCATION)


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)


def _scoring(obj: Any) -> Mapping:
    value = _get(obj, "scoring")
    return value if isinstance(value, Mapping) else {}


def _scoring_for_write(obj: dict) -> dict:
    value = obj.get("scoring")
    if not isinstance(value, dict):
        value = {}
        obj["scoring"] = value
    return value


def _read_list(obj: Any, key: str, *, scoring: bool = False, empty: bool = False) -> Any:
    value = _scoring(obj).get(key) if scoring else _get(obj, key)
    if not isinstance(value, list) or (not value and not empty):
        return None
    if key == "adjacent_roles":
        if any(
            not isinstance(x, dict) or not isinstance(x.get("name"), str) or not x["name"].strip()
            or type(x.get("pct")) not in (int, float) or not 0 <= x["pct"] <= 100
            for x in value
        ):
            return None
    elif any(not isinstance(x, str) or not x.strip() for x in value):
        return None
    return value


def _read_direction(obj: Any) -> Any:
    value = _get(obj, "direction")
    if isinstance(value, str) and value in MARKERS:
        return value
    preset = _scoring(obj).get("preset")
    if preset == FALLBACK_PRESET:
        return DIRECTION_OTHER
    matches = [direction for direction, mapped in DIRECTION_PRESETS.items() if mapped == preset]
    return matches[0] if len(matches) == 1 and matches[0] in MARKERS else None


def _store_direction(obj: dict, value: Any) -> None:
    scoring = _scoring_for_write(obj)
    if value == DIRECTION_OTHER:
        obj["direction"] = ""
        scoring["preset"] = FALLBACK_PRESET
    else:
        if obj.get("direction") != value or scoring.get("preset") == FALLBACK_PRESET:
            scoring.pop("preset", None)
        obj["direction"] = value


def _read_enum(obj: Any, key: str, choices: tuple) -> Any:
    value = _scoring(obj).get(key)
    return value if isinstance(value, str) and value in choices else None


def _read_selection(obj: Any, key: str, choices: tuple) -> list:
    return list(read_selection(_scoring(obj).get(key), choices, grade=key == "grade"))


def _store_selection(key: str, choices: tuple) -> Callable:
    def store(obj: dict, value: Any) -> None:
        _scoring_for_write(obj)[key] = list(read_selection(value, choices, grade=key == "grade"))
    return store


def _read_country(obj: Any) -> Any:
    value = _scoring(obj).get("location_country")
    return value if isinstance(value, str) and value.strip() else None


def _read_relocation(obj: Any) -> Any:
    value = _scoring(obj).get("relocation_ready")
    if value is False:
        return False
    return value if isinstance(value, list) and value and all(isinstance(x, str) and x.strip() for x in value) else None


def _read_salary(obj: Any) -> Any:
    values = _scoring(obj).get("salary_expectations")
    if not isinstance(values, list):
        return None
    for value in values:
        if not isinstance(value, dict):
            continue
        amount, currency, period = value.get("amount"), value.get("currency"), value.get("period")
        if (
            type(amount) in (int, float) and 0 < amount < float("inf")
            and isinstance(currency, str) and currency in PLANK_CURRENCIES
            and isinstance(period, str) and period in PERIODS
        ):
            return value
    return None


def _store_top(key: str) -> Callable:
    def store(obj: dict, value: Any) -> None:
        obj[key] = value
    return store


def _store_scoring(key: str) -> Callable:
    def store(obj: dict, value: Any) -> None:
        _scoring_for_write(obj)[key] = value
    return store


def _store_country(obj: dict, value: str) -> None:
    _scoring_for_write(obj).update(location_country=value, location_region=region_for(value))


def _store_salary(obj: dict, value: dict) -> None:
    _scoring_for_write(obj)["salary_expectations"] = [value]


def _store_relocation(obj: dict, value: Any) -> None:
    if value is False or (isinstance(value, list) and value
                          and all(isinstance(x, str) and x.strip() for x in value)):
        _scoring_for_write(obj)["relocation_ready"] = value


def _validate_relocation(value: Any, refs: Refs) -> Any:
    if value is True:
        return FollowUp(FOLLOWUP_RELOCATION_COUNTRIES, None)
    if value is False:
        return False
    return Reject("Выбери вариант из списка.", "Выбери кнопку")


def _options(reference: tuple, labels: dict) -> tuple[Option, ...]:
    if set(labels) - set(reference):
        raise ValueError("Labels contain unknown reference values")
    return tuple(Option(key, labels[key]) for key in reference if key in labels)


def _direction_options() -> tuple[Option, ...]:
    return tuple(Option(k, v) for k, v in DIRECTION_LABELS.items() if k in MARKERS) + (
        Option(DIRECTION_OTHER, "Другое"),
    )


def _grade_options() -> tuple[Option, ...]:
    return _options(GRADES, GRADE_LABELS)


def _format_options() -> tuple[Option, ...]:
    return _options(FORMAT_CHOICES + (FORMAT_ANY,), FORMAT_LABELS)


def _validate_multi(options: Callable, empty: str = "Выбери хотя бы один вариант.") -> Callable:
    def validate(value: Any, refs: Refs) -> Any:
        choices = [option.value for option in options() if option.value != FORMAT_ANY]
        if (isinstance(value, list) and value and all(isinstance(x, str) and x in choices for x in value)
                and len(value) == len(set(value))):
            return value
        return Reject(empty, "")
    return validate


def _employment_options() -> tuple[Option, ...]:
    return _options(EMPLOYMENT_PREFERENCES, EMPLOYMENT_LABELS)


def _domain_options() -> tuple[Option, ...]:
    return tuple(Option(code, label) for code, label in DOMAIN_LABELS.items())


def _stored_domains(obj: Any) -> tuple[list[str], list[str]]:
    """Stored sphere phrases as (domain codes, unrecognised phrases); both empty when none is stored."""
    value = _read_list(obj, "target_domains")
    return map_target_domains(value) if value else ([], [])


def _read_domains(obj: Any) -> Any:
    """Stored spheres as domain codes (what the buttons store); `None` when none is recognised."""
    return _stored_domains(obj)[0] or None


def _domains_all_recognised(obj: Any) -> bool:
    codes, unknown = _stored_domains(obj)
    return bool(codes) and not unknown


def unrecognised_domains(obj: Any) -> list[str]:
    """Phrases of the profile's stored spheres that match no sphere code (they do not count in scoring)."""
    return _stored_domains(obj)[1]


def _parse_domains(text: str, refs: Refs, limit: int | None) -> Any:
    """Typed «Другое»: recognised spheres are switched on; the rest is reported, not kept."""
    items = parse_list(text, limit=limit)
    if isinstance(items, Reject):
        return items
    codes, unknown = map_target_domains(items)
    parts = []
    if codes:
        parts.append("Добавил: " + ", ".join(DOMAIN_LABELS[code] for code in codes) + ".")
    parts += [f"«{item}» не распознал — в оценке не учитывается. Выбери подходящую сферу кнопкой."
              for item in unknown]
    return ToggleAdd(tuple(codes), "\n".join(parts))


def _render_domains(value: Any) -> str:
    return ", ".join(DOMAIN_LABELS.get(code, code) for code in value)


def _relocation_options() -> tuple[Option, ...]:
    return (Option(False, "Нет"), Option(True, "Да"))


def _validate_options(options: Callable) -> Callable:
    def validate(value: Any, refs: Refs) -> Any:
        if any(type(value) is type(o.value) and value == o.value for o in options()):
            return value
        return Reject("Выбери вариант из списка.", "Выбери кнопку")
    return validate


def _parse_keywords(text: str, refs: Refs, limit: int | None) -> Any:
    result = parse_list(text, limit=limit)
    return result if isinstance(result, Reject) else validate_keywords(result, refs.generic_keywords)


def _render_salary(value: dict) -> str:
    amount = value["amount"]
    return f"{int(amount) if amount == int(amount) else amount} {value['currency']}"


def _render_list(value: list) -> str:
    return ", ".join(value)


LETTER_SAMPLE_MIN_CHARS = 60
LETTER_SAMPLE_EXAMPLE = "Первое письмо целиком\n---\nВторое письмо целиком"


def parse_letter_samples(text: str, refs: Refs, limit: int | None) -> list[str] | Reject:
    """2-3 полных письма из одного сообщения; разделитель — отдельная строка `---`."""
    if not isinstance(text, str):
        return Reject("Пришли образцы одним текстовым сообщением.", LETTER_SAMPLE_EXAMPLE)
    raw_samples = re.split(r"(?m)^\s*---\s*$", text)
    samples = ["\n".join(line.rstrip() for line in sample.strip().splitlines()) for sample in raw_samples]
    if any(not sample for sample in samples):
        return Reject("Между разделителями --- не должно быть пустых образцов.", LETTER_SAMPLE_EXAMPLE)
    if not 2 <= len(samples) <= 3:
        return Reject("Нужно 2 или 3 письма, разделённых строкой ---.", LETTER_SAMPLE_EXAMPLE)
    short = [str(index) for index, sample in enumerate(samples, 1)
             if len(sample) < LETTER_SAMPLE_MIN_CHARS]
    if short:
        return Reject(
            f"Образец {', '.join(short)} короче {LETTER_SAMPLE_MIN_CHARS} знаков. Пришли письмо целиком.",
            LETTER_SAMPLE_EXAMPLE,
        )
    if len({_norm(sample) for sample in samples}) != len(samples):
        return Reject("Образцы должны быть разными письмами.", LETTER_SAMPLE_EXAMPLE)
    return samples


def _read_letter_samples(obj: Any) -> list[str] | None:
    value = _read_list(obj, "letter_samples")
    if (value is None or not 2 <= len(value) <= 3
            or any(len(sample.strip()) < LETTER_SAMPLE_MIN_CHARS for sample in value)
            or len({_norm(sample) for sample in value}) != len(value)):
        return None
    return [sample.strip() for sample in value]


def _render_letter_samples(value: list[str]) -> str:
    return f"{len(value)} сохранено; тексты скрыты"


def _render_adjacent(value: list) -> str:
    return ", ".join(f"{x['name']} ({x['pct']} %)" for x in value) if value else "Нет таких"


def parse_contacts(text: str) -> dict | Reject:
    """Parse Telegram and email contacts."""
    example = "@username, name@example.com"
    result = {}
    if not isinstance(text, str) or not text.strip():
        return Reject("Укажи контакт.", example)
    for token in re.split(r"[,;\s]+", text.strip()):
        if not token:
            continue
        handle = re.fullmatch(r"(?:@|(?:https://)?t\.me/)([a-z][a-z0-9_]{4,31})", token, re.I)
        email = re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}",
                             token, re.I)
        if handle:
            key, value = "telegram", "@" + handle.group(1)
        elif email and len(token) <= 254 and not token.split("@")[0].startswith(".") \
                and not token.split("@")[0].endswith(".") and ".." not in token \
                and all(not label.startswith("-") and not label.endswith("-")
                        for label in token.split("@")[1].split(".")):
            key, value = "email", token
        else:
            return Reject(f"Не удалось распознать контакт «{token}».", example)
        if key in result:
            return Reject("Укажи не больше одного контакта каждого вида.", example)
        result[key] = value
    return result or Reject("Укажи контакт.", example)


def _read_contacts(obj: Any) -> dict | None:
    contacts = _get(obj, "contacts")
    if not isinstance(contacts, dict):
        return None
    result = {key: contacts[key] for key in ("telegram", "email")
              if isinstance(contacts.get(key), str) and contacts[key].strip()}
    return result or None


def _store_contacts(obj: dict, value: dict) -> None:
    contacts = obj.get("contacts")
    if not isinstance(contacts, dict):
        contacts = {}
        obj["contacts"] = contacts
    contacts.update(value)


def _render_contacts(value: dict) -> str:
    return ", ".join(value[key] for key in ("telegram", "email") if value.get(key))


def _pct_options() -> tuple[Option, ...]:
    return tuple(Option(x, f"{x} %") for x in ADJACENT_PCT_OPTIONS)


def _currency_options() -> tuple[Option, ...]:
    return tuple(Option(x, x) for x in PLANK_CURRENCIES)


def _level_options() -> tuple[Option, ...]:
    return tuple(Option(x, x) for x in LANGUAGE_LEVELS)


def _yes_no_options() -> tuple[Option, ...]:
    return (Option("yes", "Да"), Option("no", "Нет"))


TARGET_ROLES_LIMIT = 10
TARGET_ROLES_TOTAL_LIMIT = 2 * TARGET_ROLES_LIMIT  # Entered roles and their translations.

def _read_phrase(key: str) -> Callable:
    def read(obj: Any) -> Any:
        value = _get(obj, key)
        return value.strip() if isinstance(value, str) and value.strip() else None
    return read


def _parse_phrase(text: str, refs: Refs, limit: int | None) -> Any:
    value = " ".join((text or "").split())
    if not 2 <= len(value) <= 60 or any(ch in value for ch in "\n:;"):
        return Reject("Нужна короткая фраза без двоеточий.", "в Ереване")
    return value


def _phrase_field(key: str, question: str, title: str) -> "Field":
    return Field(
        key=key, title=title, question=question, kind=KIND_TEXT, covers=(), read=_read_phrase(key), store=_store_top(key), render=str,
        extra_buttons=(Option(BUTTON_SKIP, "Пропустить"),), parse=_parse_phrase, required=False,
    )


FIELDS = (
    Field(
        key="direction",
        title="Сфера",
        question="В какой сфере ищешь работу?",
        kind=KIND_BUTTONS,
        covers=("preset",),
        read=_read_direction,
        store=_store_direction,
        render=lambda v: DIRECTION_LABELS.get(v, "Другое"),
        options=_direction_options,
        validate=_validate_options(_direction_options),
    ),
    Field(
        key="target_roles",
        title="Целевые должности",
        question=(
            "На какие должности откликаемся? Из резюме я понял: {prefill}. "
            "Перечисли через запятую или нажми „Всё верно“"
        ),
        kind=KIND_ROLES,
        covers=(),
        read=lambda p: _read_list(p, "target_roles"),
        store=_store_top("target_roles"),
        render=_render_list,
        question_no_prefill="На какие должности откликаемся? Перечисли через запятую",
        question_redo=("На какие должности откликаемся? Сейчас: {prefill}. "
                       "Перечисли через запятую или нажми „Оставить как есть“"),
        extra_buttons=(Option(BUTTON_CONFIRM, "Всё верно"),),
        parse=lambda t, r, limit: parse_list(t, limit=limit),
        followups=(FollowUpSpec(FOLLOWUP_TRANSLATION, "Добавил перевод на английский/русский: {value}. Верно?",
                                typed=True),),
        list_limit=TARGET_ROLES_LIMIT,
        llm_check=True,
    ),
    Field(
        key="grade",
        title="Уровень",
        question="Твой уровень?",
        kind=KIND_BUTTONS,
        covers=("grade",),
        read=lambda p: _read_selection(p, "grade", GRADES),
        store=_store_selection("grade", GRADES),
        render=lambda v: ", ".join(GRADE_LABELS.get(x, x) for x in read_selection(v, GRADES, grade=True)),
        options=_grade_options,
        multi=True,
        validate=_validate_multi(_grade_options),
    ),
    Field(
        key="adjacent_roles",
        title="Соседние должности",
        question=(
            "Какие соседние должности тоже рассматриваешь? Предлагаю: {prefill}. "
            "Убери лишнее, добавь своё — через запятую"
        ),
        kind=KIND_ADJACENT,
        covers=("adjacent_roles",),
        read=lambda p: _read_list(p, "adjacent_roles", scoring=True, empty=True),
        store=_store_scoring("adjacent_roles"),
        render=_render_adjacent,
        question_no_prefill="Какие соседние должности тоже рассматриваешь? Перечисли через запятую",
        extra_buttons=(Option(BUTTON_NONE, "Нет таких"), Option(BUTTON_CONFIRM, "Всё верно")),
        parse=lambda t, r, limit: parse_list(t, limit=limit),
        followups=(FollowUpSpec(FOLLOWUP_ADJACENT_PCT, "Насколько подходит „{value}“?", _pct_options),),
        list_limit=10,
        llm_check=True,
    ),
    Field(
        key="filter_keywords",
        title="Ключевые слова",
        question=(
            "По этим словам я буду узнавать твои вакансии: {prefill}. "
            "Убери лишнее или добавь своё — через запятую"
        ),
        kind=KIND_LIST,
        covers=("filter_keywords",),
        read=lambda p: _read_list(p, "filter_keywords"),
        store=_store_top("filter_keywords"),
        render=_render_list,
        question_no_prefill="По каким словам узнавать твои вакансии? Перечисли через запятую",
        extra_buttons=(Option(BUTTON_CONFIRM, "Всё верно"),),
        parse=_parse_keywords,
        list_limit=60,
    ),
    Field(
        key="format_preference",
        title="Формат работы",
        question="Какой формат работы подходит?",
        kind=KIND_BUTTONS,
        covers=("format_preference",),
        read=lambda p: _read_selection(p, "format_preference", FORMAT_PREFERENCES),
        store=_store_selection("format_preference", FORMAT_PREFERENCES),
        render=lambda v: ", ".join(FORMAT_LABELS.get(x, x) for x in read_selection(v, FORMAT_PREFERENCES)),
        options=_format_options,
        multi=True,
        validate=_validate_multi(_format_options),
    ),
    Field(
        key="location_country",
        title="Страна",
        question="В какой стране ты живёшь?",
        kind=KIND_TEXT,
        covers=("location_country", "location_region"),
        read=_read_country,
        store=_store_country,
        render=str,
        parse=lambda t, r, limit: resolve_country(t, r),
    ),
    _phrase_field("location_phrase_ru", "Как сказать в письме, где ты находишься, по-русски? Готовой фразой, например «в Ереване». Или нажми „Пропустить“", "Где нахожусь (ru)"),
    _phrase_field("location_phrase_en", "То же по-английски, например «in Yerevan». Или нажми „Пропустить“", "Где нахожусь (en)"),
    Field(
        key="relocation_ready",
        title="Переезд",
        question="Готов переехать ради работы?",
        kind=KIND_RELOCATION,
        covers=("relocation_ready",),
        read=_read_relocation,
        store=_store_relocation,
        render=lambda v: "Нет" if v is False else ", ".join(v),
        options=_relocation_options,
        validate=_validate_relocation,
        parse=lambda t, r, limit: resolve_countries(t, r, limit=limit, allow_groups=True),
        followups=(FollowUpSpec(FOLLOWUP_RELOCATION_COUNTRIES, "В какие страны? Через запятую", typed=True),),
        list_limit=10,
    ),
    Field(
        key="citizenship",
        title="Гражданство",
        question="Какое у тебя гражданство? Если несколько — через запятую",
        kind=KIND_LIST,
        covers=("citizenship",),
        read=lambda p: _read_list(p, "citizenship"),
        store=_store_top("citizenship"),
        render=_render_list,
        parse=lambda t, r, limit: resolve_countries(t, r, limit=limit),
        list_limit=10,
    ),
    Field(
        key="employment_preference",
        title="Занятость",
        question="Какая занятость подходит?",
        kind=KIND_BUTTONS,
        covers=("employment_preference",),
        read=lambda p: _read_selection(p, "employment_preference", EMPLOYMENT_PREFERENCES),
        store=_store_selection("employment_preference", EMPLOYMENT_PREFERENCES),
        render=lambda v: ", ".join(EMPLOYMENT_LABELS.get(x, x) for x in read_selection(v, EMPLOYMENT_PREFERENCES)),
        options=_employment_options,
        multi=True,
        validate=_validate_multi(_employment_options),
    ),
    Field(
        key="salary_expectations",
        title="Зарплата",
        question="От какой суммы в месяц готов рассматривать? Напиши число и валюту, например: 2000 USD",
        kind=KIND_SALARY,
        covers=("salary_expectations",),
        read=_read_salary,
        store=_store_salary,
        render=_render_salary,
        parse=lambda t, r, limit: parse_salary(t, r),
        followups=(
            FollowUpSpec(FOLLOWUP_CURRENCY, "В какой валюте?", _currency_options),
            FollowUpSpec(FOLLOWUP_CONFIRM_AMOUNT, "{value} в месяц — точно?", _yes_no_options),
        ),
    ),
    Field(
        key="languages",
        title="Языки",
        question="Какими языками владеешь и на каком уровне? Через запятую, например: русский родной, английский B2",
        kind=KIND_LANGUAGES,
        covers=("languages",),
        read=lambda p: _read_list(p, "languages"),
        store=_store_top("languages"),
        render=_render_list,
        parse=lambda t, r, limit: parse_languages(t, limit=limit, level_words=r.language_level_words),
        followups=(FollowUpSpec(FOLLOWUP_LANGUAGE_LEVEL, "Какой уровень — {value}?", _level_options),),
        list_limit=10,
    ),
    Field(
        key="letter_samples",
        title="Образцы писем",
        question=(
            "Пришли 2 или 3 своих сопроводительных письма одним сообщением. "
            "Между письмами поставь отдельную строку ---. По ним бот сохранит твой стиль; "
            "факты для новых писем будет брать только из резюме"
        ),
        kind=KIND_TEXT,
        covers=(),
        read=_read_letter_samples,
        store=_store_top("letter_samples"),
        render=_render_letter_samples,
        parse=parse_letter_samples,
    ),
    Field(
        key="target_domains",
        title="Целевые сферы",
        question=("В какой сфере бизнеса работодателя хочешь работать (финтех, e-commerce, банки…)? "
                  "Это не технологии. Отметь кнопками — можно несколько, потом «Далее»"),
        kind=KIND_LIST,
        covers=(),
        read=_read_domains,
        store=_store_top("target_domains"),
        render=_render_domains,
        options=_domain_options,
        multi=True,
        extra_buttons=(Option(BUTTON_SKIP, "Пропустить"),),
        parse=_parse_domains,
        validate=_validate_multi(_domain_options, "Отметь хотя бы одну сферу или нажми «Пропустить»."),
        list_limit=10,
        required=False,
        ask_if=lambda p: not _domains_all_recognised(p),
    ),
    Field(
        key="contacts",
        title="Контакты",
        question="Какой контакт указать в подписи к письмам? Напиши Telegram (@имя) или почту, или нажми „Пропустить“",
        kind=KIND_CONTACTS,
        covers=(),
        read=_read_contacts,
        store=_store_contacts,
        render=_render_contacts,
        extra_buttons=(Option(BUTTON_SKIP, "Пропустить"),),
        parse=lambda t, r, limit: parse_contacts(t),
        required=False,
        ask_if=lambda p: _read_contacts(p) is None,
    ),
)


def field_by_key(key: str) -> Field:
    """Return the field with the given key."""
    for item in FIELDS:
        if item.key == key:
            return item
    raise KeyError(key)


def active_fields(draft: Any) -> list[Field]:
    """Return fields active for the draft."""
    return [item for item in FIELDS if item.condition is None or item.condition(draft)]


def question_fields(draft: Any) -> list[Field]:
    """Return active fields whose questions are needed for the draft."""
    return [item for item in active_fields(draft) if item.ask_if is None or item.ask_if(draft)]


def parse_answer(field: Field, text: str, refs: Refs) -> Any:
    """Parse text using the field's configured list limit."""
    if field.parse is None:
        return Reject("Выбери кнопку.", "Выбери кнопку")
    return field.parse(text, refs, field.list_limit)


_FROM_DRAFT = object()


def prefill_text(field: Field, draft: Any, value: Any = _FROM_DRAFT) -> str | None:
    """Render a prefill as text: `value` when given (a suggestion or the current answer), else the draft's.

    A list of strings is shown comma-separated (suggestions are plain names even where the stored value is
    richer); `None`, an empty list or an unrenderable value give `None`.
    """
    if value is _FROM_DRAFT:
        value = (field.prefill or field.read)(draft)
    if value is None or value == []:
        return None
    if field.multi:
        return _rendered(field, value)
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return ", ".join(value)
    return _rendered(field, value)


def question_text(field: Field, draft: Any, value: Any = _FROM_DRAFT, *, redo: bool = False) -> str:
    """Render a question with the prefill substituted; no prefill → `question_no_prefill`."""
    text = prefill_text(field, draft, value)
    if text is not None:
        return (field.question_redo if redo and field.question_redo else field.question).replace("{prefill}", text)
    return (field.question_no_prefill or field.question).replace("{prefill}", "")


def _rendered(field: Field, value: Any) -> str | None:
    if value is None:
        return None
    try:
        return field.render(value)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None


def is_filled(field: Field, value: Any, refs: Refs | None = None) -> bool:
    """Check that a value survives the field's storage and reading rules."""
    if value is None:
        return False
    try:
        obj = {}
        field.store(obj, copy.deepcopy(value))
        read = field.read(obj)
        if read is None or (field.multi and not read) or _rendered(field, read) is None:
            return False
        if refs is not None and field.key == "location_country":
            return not isinstance(resolve_country(read, refs), Reject)
        if refs is not None and field.key in {"citizenship", "relocation_ready"} and read is not False:
            return all(not isinstance(resolve_country(x, refs, allow_groups=field.key == "relocation_ready"), Reject)
                       for x in read)
        return True
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return False


def unfilled_required(values: Mapping[str, Any], draft: Any = None, refs: Refs | None = None) -> list[str]:
    """Return active required field keys with no answer."""
    return [
        item.key for item in active_fields(draft)
        if item.required and not is_filled(item, values.get(item.key), refs)
    ]


def can_finish(values: Mapping[str, Any], draft: Any = None, refs: Refs | None = None) -> bool:
    """Return whether every active required field has an answer."""
    return not unfilled_required(values, draft, refs)


def missing_fields(profile: Any, *, require_letter_samples: bool = True) -> list[str]:
    """Return required fields missing from a profile; runtime may allow legacy profiles without samples."""
    missing = unfilled_required(profile_values(profile), profile)
    if not require_letter_samples:
        return [key for key in missing if key != "letter_samples"]
    return missing


def profile_values(profile: Any) -> dict[str, Any]:
    """Read field values from a profile."""
    return {item.key: item.read(profile) for item in FIELDS}


def summary_lines(values: Mapping[str, Any], draft: Any = None, refs: Refs | None = None) -> list[str]:
    """Render summary lines for active fields."""
    lines = []
    for item in active_fields(draft):
        value = _rendered(item, values.get(item.key)) if is_filled(item, values.get(item.key), refs) else None
        lines.append(f"{item.title}: {value if value is not None else NOT_FILLED}")
    return lines


def apply_answers(profile_dict: dict, values: Mapping[str, Any]) -> dict:
    """Return a profile copy with answered fields applied."""
    result = copy.deepcopy(profile_dict)
    for item in FIELDS:
        value = values.get(item.key)
        if is_filled(item, value):
            item.store(result, copy.deepcopy(value))
    return result
