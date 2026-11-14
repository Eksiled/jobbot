"""Pure validation and planning for writing samples and tones."""

import json
import logging
import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from core.contacts import EMAIL_RE
from core.language_req import LANGUAGES
from core.letter_guard import PHONE_RE, URL_RE
from core.onboard_form import LANGUAGE_LEVELS
from core.privacy import mask_all_contacts

WORK_FORMAL = "work_formal"
WORK_INFORMAL = "work_informal"
FRIENDS = "friends"
ENGLISH = "english"
SLOT_ORDER = (WORK_FORMAL, WORK_INFORMAL, FRIENDS, ENGLISH)
SLOT_TITLES = {
    WORK_FORMAL: "рабочая переписка с коллегами, официальная",
    WORK_INFORMAL: "рабочая переписка, неофициальная",
    FRIENDS: "разговорная переписка с друзьями",
    ENGLISH: "сообщение на английском",
}
_TRAILING_PUNCTUATION = """.,;:!?)»"'"""


_PHONE_RUN_RE = re.compile(r"(?<!\d)\+?\d(?:[ ()/.-]*\d)*")


@dataclass(frozen=True)
class Reject:
    """Describe a rejected sample."""
    code: str
    reason: str


@dataclass(frozen=True)
class SampleInput:
    """Describe an incoming sample."""
    text: str | None
    kind: str = "text"
    forwarded: bool = False


@dataclass(frozen=True)
class SampleLimits:
    """Hold caller-supplied sample limits."""
    max_chars: int
    min_letter_share: float
    duplicate_ratio: float
    min_chars: int
    min_words: int


@dataclass(frozen=True)
class Accepted:
    """Hold a sanitized sample."""
    text: str
    truncated: bool
    masked: int


def sample_plan(slot_counts: Mapping[str, int], *, with_english: bool) -> tuple[str, ...]:
    """Build the ordered sample plan."""
    for key, count in slot_counts.items():
        if key not in SLOT_ORDER or type(count) is not int or count < 0:
            raise ValueError("Invalid slot count")
    return tuple(slot for slot in SLOT_ORDER if slot != ENGLISH or with_english
                 for _ in range(slot_counts.get(slot, 0)))


def _normalize(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


def needs_english_sample(languages: Iterable[str], *, min_level: str) -> bool:
    """Check whether the profile requires an English sample."""
    levels = tuple(_normalize(level) for level in LANGUAGE_LEVELS)
    if not isinstance(min_level, str) or _normalize(min_level) not in levels:
        raise ValueError("Unknown language level")
    minimum = levels.index(_normalize(min_level))
    aliases = LANGUAGES["en"]
    pattern = re.compile(r"\b(?:" + "|".join(
        re.escape(alias) + (r"\w*" if not alias.isascii() else "") for alias in aliases
    ) + r")\b", re.I)
    for entry in languages:
        if not isinstance(entry, str):
            continue
        name, sep, level = entry.strip().rpartition(" ")
        if sep and pattern.search(name) and _normalize(level) in levels and levels.index(_normalize(level)) >= minimum:
            return True
    return False


def slot_label(plan: Sequence[str], index: int) -> str:
    """Describe the current sample slot."""
    if index < 0 or index >= len(plan):
        raise IndexError("Sample index out of range")
    return f"пример {index + 1} из {len(plan)}: {SLOT_TITLES[plan[index]]}"


def next_slot(plan: Sequence[str], accepted_count: int) -> str | None:
    """Return the next slot, if any."""
    if accepted_count < 0:
        raise ValueError("Negative accepted count")
    return plan[accepted_count] if accepted_count < len(plan) else None


def is_complete(plan: Sequence[str], accepted_count: int) -> bool:
    """Check whether all planned samples were accepted."""
    return next_slot(plan, accepted_count) is None


def _validate_limits(limits: SampleLimits) -> None:
    if type(limits.max_chars) is not int or limits.max_chars <= 0:
        raise ValueError("Invalid maximum length")
    if (type(limits.min_chars) is not int or not 0 <= limits.min_chars <= limits.max_chars
            or type(limits.min_words) is not int or limits.min_words < 0):
        raise ValueError("Invalid minimum length")
    for value in (limits.min_letter_share, limits.duplicate_ratio):
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise ValueError("Invalid sample ratio")


def _mask(text: str) -> tuple[str, int]:
    # Protect existing tokens so they cannot be mistaken for newly masked spans.
    tokens = ("[EMAIL]", "[PHONE]", "[TELEGRAM]", "[LINK]")
    marker = "\ue000"
    while marker in text:
        marker += "\ue000"
    protected = text
    for index, token in enumerate(tokens):
        protected = protected.replace(token, marker + chr(0xE001 + index) + marker)
    masked, _ = mask_all_contacts(protected)
    count = sum(masked.count(token) for token in tokens)

    def mask_phone(match: re.Match[str]) -> str:
        nonlocal count
        if _is_phone_run(match.group()):
            count += 1
            return "[PHONE]"
        return match.group()

    masked = _PHONE_RUN_RE.sub(mask_phone, masked)
    for index, token in enumerate(tokens):
        masked = masked.replace(marker + chr(0xE001 + index) + marker, token)
    return masked, count


def mask_text(text: str) -> str:
    """Mask contacts and phone numbers without truncating the text."""
    return _mask(text)[0]


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    text = text[:max_chars]
    spaces = [i for i, char in enumerate(text) if char.isspace()]
    if spaces and spaces[-1] >= max_chars / 2:
        text = text[:spaces[-1]]
    return text.rstrip(), True


def check_sample(sample: SampleInput, accepted: Sequence[str], limits: SampleLimits) -> Accepted | Reject:
    """Validate and sanitize one writing sample."""
    _validate_limits(limits)
    if sample.kind != "text":
        return Reject("not_text", "Пришли пример текстом, без голосовых сообщений и вложений.")
    if sample.forwarded:
        return Reject("forwarded", "Напечатай или вставь свой текст вместо пересланного сообщения.")
    if not isinstance(sample.text, str) or not sample.text.strip():
        return Reject("empty", "Напиши свой текст: пример не должен быть пустым.")
    emails = [match.span() for match in EMAIL_RE.finditer(sample.text)]
    for match in URL_RE.finditer(sample.text):
        if any(start <= match.start() < end and not sample.text[end:match.end()].strip(_TRAILING_PUNCTUATION)
               for start, end in emails):
            continue
        fragment = match.group().rstrip(_TRAILING_PUNCTUATION)[:60]
        return Reject("has_link", f"В примере есть ссылка: «{fragment}». Пришли текст без ссылок.")
    original = sample.text.strip()
    visible, _ = _truncate(original, limits.max_chars)
    text, masked = _mask(original)
    text, truncated = _truncate(text, limits.max_chars)
    words = sum(any(char.isalpha() for char in token) for token in re.findall(r"\w+", visible))
    if len(visible) < limits.min_chars or words < limits.min_words:
        return Reject("too_short", f"Нужно минимум {limits.min_chars} символов и {limits.min_words} слов; "
                      f"сейчас {len(visible)} символов и {words} слов. Пришли пример длиннее.")
    nonspace = [char for char in visible if not char.isspace()]
    if not nonspace or sum(char.isalpha() for char in nonspace) / len(nonspace) < limits.min_letter_share:
        return Reject("few_letters", "Слишком много цифр, символов или кода. Пришли пример живой переписки.")
    normalized = _normalize(text)
    for previous in accepted:
        if not isinstance(previous, str):
            return Reject("invalid_accepted", "Не удалось проверить повторы. Пришли пример ещё раз.")
        other = _normalize(previous)
        if (normalized == other
                or SequenceMatcher(None, normalized, other, autojunk=False).ratio() >= limits.duplicate_ratio):
            return Reject("duplicate", "Этот пример похож на предыдущий. Пришли другой текст.")
    return Accepted(text, truncated, masked)


def _remove_format_chars(text: str) -> str:
    return "".join(char for char in text if unicodedata.category(char) != "Cf")


def _instruction_skeleton(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    return folded.translate(str.maketrans("авекмнорстухіјѕ", "abekmhopctyxijs"))


def _is_phone_run(run: str) -> bool:
    if not run.startswith("+") and (re.fullmatch(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", run)
                                    or re.fullmatch(r"\d{1,3}(?: \d{3})+", run)):
        return False
    return bool(PHONE_RE.search(run) or ("/" not in run and sum(c.isdigit() for c in run) >= 7))


def tone_text_violations(text: str, instruction_words: Collection[str]) -> list[str]:
    """Find unsafe content in a tone description."""
    if not isinstance(text, str):
        return ["Пришли описание текстом."]
    text = _remove_format_chars(text)
    violations = []
    if URL_RE.search(text):
        violations.append("Убери ссылку из описания.")
    if "@" in text:
        violations.append("Убери адрес или упоминание с @.")
    if any(_is_phone_run(match.group()) for match in _PHONE_RUN_RE.finditer(text)):
        violations.append("Убери номер телефона.")
    normalized = _instruction_skeleton(text)
    for word in instruction_words:
        if not isinstance(word, str) or not word.strip():
            violations.append("Не удалось проверить список инструкций.")
            break
        if re.search(r"\b" + re.escape(_instruction_skeleton(word).strip()) + r"\w*", normalized):
            violations.append("Убери инструкцию из описания.")
            break
    return violations


FORMALITY = ("formal", "neutral", "casual")
SENTENCE_LENGTH = ("short", "medium", "long")
EMOJI = ("none", "rare", "often")
ADDRESS = ("ty", "vy", "mixed")
GENDER = ("male", "female", "neutral")
TONE_ENUM_FIELDS = {
    "formality": FORMALITY, "sentence_length": SENTENCE_LENGTH, "emoji": EMOJI,
    "address": ADDRESS, "gender": GENDER,
}
TONE_LIST_FIELDS = ("phrases", "openings", "closings")
TONE_LABELS = {
    "formality": ("Формальность", dict(zip(FORMALITY, ("официально", "нейтрально", "неформально"), strict=True))),
    "sentence_length": ("Длина фраз", dict(zip(SENTENCE_LENGTH, ("короткие", "средние", "длинные"), strict=True))),
    "emoji": ("Эмодзи", dict(zip(EMOJI, ("нет", "редко", "часто"), strict=True))),
    "address": ("Обращение", dict(zip(ADDRESS, ("на „ты“", "на „вы“", "смешанное"), strict=True))),
    "gender": ("Род", dict(zip(GENDER, ("мужской", "женский", "нейтральный"), strict=True))),
}
TONE_LIST_LABELS = {"phrases": "Обороты", "openings": "Начала", "closings": "Концовки"}


@dataclass(frozen=True)
class Tone:
    """Hold a validated tone description."""
    formality: str
    sentence_length: str
    emoji: str
    address: str
    gender: str
    phrases: tuple[str, ...]
    openings: tuple[str, ...]
    closings: tuple[str, ...]


@dataclass(frozen=True)
class ToneLimits:
    """Hold caller-supplied tone limits."""
    max_items: int
    max_item_chars: int
    instruction_words: Collection[str]


@dataclass(frozen=True)
class ToneReject:
    """Describe a rejected tone."""
    errors: tuple[str, ...]


def parse_tone(raw: Any, limits: ToneLimits) -> Tone | ToneReject:
    """Validate and normalize an untrusted tone object."""
    if (type(limits.max_items) is not int or limits.max_items < 1
            or type(limits.max_item_chars) is not int or limits.max_item_chars < 1):
        raise ValueError("Invalid tone limits")
    if not isinstance(raw, Mapping):
        return ToneReject(("Тон: нужен объект. Пришли объект с полями тона.",))
    errors = []
    values = {}
    fields = (*TONE_ENUM_FIELDS, *TONE_LIST_FIELDS)
    for key in raw:
        if key not in fields:
            errors.append(f"Поле {key!r} неизвестно. Пришли только поля тона.")
    for name in fields:
        if name not in raw:
            errors.append(f"Поле {name} отсутствует. Пришли его вместе с остальными полями.")
            continue
        value = raw[name]
        if name in TONE_ENUM_FIELDS:
            if not isinstance(value, str) or value.strip().lower() not in TONE_ENUM_FIELDS[name]:
                errors.append(f"Поле {name}: неверное значение. Пришли одно из: {', '.join(TONE_ENUM_FIELDS[name])}.")
            else:
                values[name] = value.strip().lower()
            continue
        if not isinstance(value, (list, tuple)):
            errors.append(f"Поле {name}: нужен список. Пришли список строк.")
            continue
        if len(value) > limits.max_items:
            errors.append(f"Поле {name}: слишком много записей. Пришли не больше {limits.max_items}.")
        items = []
        seen = set()
        for item in value:
            if not isinstance(item, str):
                errors.append(f"Поле {name}: запись не текст. Пришли строку.")
                continue
            if len(item.splitlines()) > 1 or any(c in item for c in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
                errors.append(f"Поле {name}: есть перенос строки. Пришли запись в одну строку.")
            cleaned = " ".join(_remove_format_chars(item).split())
            if not cleaned:
                errors.append(f"Поле {name}: пустая запись. Пришли непустую строку или убери её.")
            if len(cleaned) > limits.max_item_chars:
                errors.append(f"Поле {name}: запись слишком длинная. Пришли до {limits.max_item_chars} символов.")
            for violation in tone_text_violations(cleaned, limits.instruction_words):
                errors.append(f"Поле {name}: {violation} Пришли безопасную формулировку.")
            if cleaned and cleaned.casefold() not in seen:
                seen.add(cleaned.casefold())
                items.append(cleaned)
        values[name] = tuple(items)
    return ToneReject(tuple(errors)) if errors else Tone(**values)


def tone_to_dict(tone: Tone) -> dict[str, Any]:
    """Convert a tone to a JSON-compatible object."""
    return {**{name: getattr(tone, name) for name in TONE_ENUM_FIELDS},
            **{name: list(getattr(tone, name)) for name in TONE_LIST_FIELDS}}


def describe_tone(tone: Tone) -> list[str]:
    """Describe a tone in Russian for the user."""
    lines = [f"{TONE_LABELS[name][0]}: {TONE_LABELS[name][1][getattr(tone, name)]}"
             for name in TONE_ENUM_FIELDS]
    lines.extend(f"{TONE_LIST_LABELS[name]}: {', '.join(getattr(tone, name))}"
                 for name in TONE_LIST_FIELDS if getattr(tone, name))
    return lines


def style_record(tone: Tone, approved_at: str) -> dict[str, Any]:
    """Build the approved part of a profile style record."""
    return {"tone": tone_to_dict(tone), "approved_at": approved_at}


def approved_tone(style: Mapping | None, limits: ToneLimits) -> Tone | None:
    """Return a strictly validated, explicitly approved tone."""
    if not isinstance(style, Mapping):
        return None
    raw = style.get("tone")
    approved_at = style.get("approved_at")
    if not isinstance(raw, dict) or not isinstance(approved_at, str) or not approved_at.strip():
        return None
    result = parse_tone(raw, limits)
    if isinstance(result, ToneReject):
        # Unknown keys can themselves contain private text; log only known field names.
        fields = [name for name in (*TONE_ENUM_FIELDS, *TONE_LIST_FIELDS) if name in raw]
        logging.getLogger(__name__).warning("Invalid approved tone; present fields: %s", ", ".join(fields))
        return None
    return result


@dataclass(frozen=True)
class SampleOk:
    """LLM verdict: the sample is the person's own live writing."""


@dataclass(frozen=True)
class SampleBad:
    """LLM verdict: the sample is rejected; `reason` is shown to the user."""
    reason: str


@dataclass(frozen=True)
class StyleDataError:
    """Invalid data encountered while preparing or processing the style step."""
    code: str


@dataclass(frozen=True)
class StyleUnavailable:
    """The LLM could not give a usable answer; neither approval nor rejection."""
    code: str


SAMPLE_BAD_GENERIC = "Пример не прошёл проверку. Пришли другой пример своей живой переписки."
SAMPLE_REASON_MAX_CHARS = 200


def strip_json_fences(raw: str) -> str:
    """Remove a surrounding ``` / ```json fence from an LLM answer."""
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s*```$", "", text)


def _cut_reason(text: str, max_chars: int) -> str:
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    space = cut.rfind(" ")
    if space >= max_chars // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def parse_sample_verdict(raw: Any, instruction_words: Collection[str]) -> SampleOk | SampleBad:
    """Parse the strict JSON verdict of the sample check; anything invalid counts as not passed."""
    try:
        data = json.loads(strip_json_fences(raw)) if isinstance(raw, str) else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or type(data.get("ok")) is not bool or not isinstance(data.get("reason"), str):
        logging.getLogger(__name__).warning("Invalid style sample verdict from LLM; treated as not passed")
        return SampleBad(SAMPLE_BAD_GENERIC)
    if data["ok"]:
        return SampleOk()
    reason = _cut_reason(data["reason"].strip(), SAMPLE_REASON_MAX_CHARS)
    if not reason or tone_text_violations(reason, instruction_words):
        return SampleBad(SAMPLE_BAD_GENERIC)
    return SampleBad(reason)
