"""Pure validation of writing samples (shared by the manner step) and contact masking."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from core.contacts import EMAIL_RE
from core.letter_guard import PHONE_RE, URL_RE
from core.privacy import mask_all_contacts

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


def _normalize(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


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


def _is_phone_run(run: str) -> bool:
    if not run.startswith("+") and (re.fullmatch(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", run)
                                    or re.fullmatch(r"\d{1,3}(?: \d{3})+", run)):
        return False
    return bool(PHONE_RE.search(run) or ("/" not in run and sum(c.isdigit() for c in run) >= 7))


def strip_json_fences(raw: str) -> str:
    """Remove a surrounding ``` / ```json fence from an LLM answer."""
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s*```$", "", text)
