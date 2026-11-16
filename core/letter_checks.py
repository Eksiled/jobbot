"""Проверки готового письма кодом (#185): чистые правила без I/O и без LLM.

Блокирующая находка = письмо не уходит (автопилот не шлёт, один повтор LLM-2 с причиной). Не блокирующие — предупреждения.
Содержательные проверки (числа, штампы, пробел, род, запрещённое, тире…) идут по кускам `llm`: куски кода (приветствие,
завершение, контакт, кодовые фразы из вакансии) пишет код/конфиг/вакансия, их не «ловим». Длина и язык — по всему письму.
Сбой проверки ≠ вердикт: битая регулярка из конфига пропускается с WARN, язык не определился — не «неверный язык».
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from core.config import LettersCfg
from core.letter_flags import detect_flags
from core.letter_lang import language_of, text_language, wrong_language
from core.letter_pieces import Letter, PieceKind, letter_length, render

log = logging.getLogger(__name__)

# Поля профиля, из которых письмо вправе брать числа. Зарплата, примеры вакансий и стиль — НЕ источники фактов о кандидате.
FACT_FIELDS = ("headline", "summary", "skills", "metrics", "experience", "education", "languages", "domains", "seniority")
# Штампы core.letter_flags, блокирующие письмо (длинное тире — не блокирует).
BLOCKING_FLAGS = frozenset({"contrast", "metaphor", "company_pitch", "template_open", "template_close", "motivation",
                            "markdown", "mirror"})

_NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?")
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class Issue:
    code: str
    label: str
    snippet: str
    blocking: bool
    piece: PieceKind | None


def _fold(text: str) -> str:
    """Нормализация для сравнения: ё→е, регистр, единые тире/кавычки, пробелы схлопнуты."""
    text = (text or "").replace("ё", "е").replace("Ё", "Е")
    text = re.sub(r"[—–−]", "-", text)
    text = re.sub(r"[«»“”„]", '"', text).replace("’", "'")
    return " ".join(text.casefold().split())


def _numbers(text: str) -> list[str]:
    """Числа текста в нормальной форме: «86%», «86 %», «6 лет» → «86», «6»; «1,5» → «1.5»."""
    return [m.group().replace(",", ".") for m in _NUMBER.finditer(text or "")]


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _strings(item)


def profile_numbers(profile: Any) -> set[str]:
    """Числа, которые письмо вправе упоминать: из фактических полей профиля (`FACT_FIELDS`), в нормальной форме."""
    result: set[str] = set()
    for field in FACT_FIELDS:
        value = profile.get(field) if isinstance(profile, dict) else getattr(profile, field, None)
        for text in _strings(value):
            result.update(_numbers(text))
    return result


def _phrase_pattern(phrase: str) -> re.Pattern[str] | None:
    parts = _fold(phrase).split()
    if not parts:
        return None
    return re.compile(r"(?<!\w)" + r"\s+".join(re.escape(p) for p in parts) + r"(?!\w)")


def _first_phrase(text_folded: str, phrases: Iterable[str]) -> str | None:
    for phrase in phrases:
        pattern = _phrase_pattern(phrase)
        if pattern and pattern.search(text_folded):
            return phrase.strip()
    return None


# --- род (перенос идеи gendered_forms из #183): формы с родом о самом кандидате в русском тексте ---
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_PAST = re.compile(r"^\w+?(?:ал|ил|ел|ёл|ял|ул|ыл)а?$", re.I)
_NOT_VERBS = frozenset({
    "персонал", "капитал", "портал", "канал", "терминал", "материал", "потенциал", "журнал", "сигнал", "оригинал",
    "финал", "отдел", "предел", "скала", "дел", "цел", "зал", "вал", "мал", "бал", "хал", "вокзал", "минерал", "ритуал",
    "арсенал", "идеал", "актуал", "криминал", "стимул", "стол", "ствол", "посол", "узел"})
_SHORT_FORMS = re.compile(
    r"(?<!\w)(?:готов(?:а)?|рад(?:а)?|уверен(?:а)?|способен|способна|заинтересован(?:а)?|мотивирован(?:а)?"
    r"|привык(?:ла)?|должен|должна)(?!\w)", re.I)


def gendered_forms(text: str) -> list[str]:
    """Глагол прошедшего времени в начале фразы или после «я» («вёл», «я работала») и краткие прилагательные («готов», «рада»)."""
    found: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(text or ""):
        words = _WORD.findall(sentence)[:4]
        candidates = words[:1] + (words[1:3] if words[:1] and words[0].lower() == "я" else [])
        found += [w for w in candidates if _PAST.match(w) and w.lower() not in _NOT_VERBS]
    found += [m.group(0) for m in _SHORT_FORMS.finditer(text or "")]
    return found


def _piece_of(letter: Letter, snippet: str) -> PieceKind | None:
    needle = " ".join(snippet.split())[:30]
    if not needle:
        return None
    for piece in letter.pieces:
        if piece.author == "llm" and needle in " ".join(piece.text.split()):
            return piece.kind
    return None


def _run_signature(words: Sequence[str], size: int) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + size]) for i in range(len(words) - size + 1)}


def check_letter(letter: Letter, *, vacancy_text: str, profile_numbers: set[str], prior_same_company: Sequence[str],
                 gender: str | None, extra_ban: Sequence[str], cfg: LettersCfg) -> list[Issue]:
    """Все проверки письма; пустой список — чисто. Порядок: блокирующие, затем предупреждения."""
    blocking: list[Issue] = []
    warnings: list[Issue] = []
    full_text = render(letter)

    def add(is_blocking: bool, code: str, label: str, snippet: str, piece: PieceKind | None) -> None:
        (blocking if is_blocking else warnings).append(
            Issue(code, label, " ".join(snippet.split())[:60], is_blocking, piece))

    # --- по всему письму ---
    length = letter_length(full_text)
    if length > cfg.max_chars:
        add(True, "too_long", f"длина {length} знаков при лимите {cfg.max_chars}", "", None)
    # Язык вакансии не определился (мало букв) — берём язык письма: сбой определения ≠ вердикт (класс B).
    vacancy_language = text_language(vacancy_text or "", min_letters=2) or letter.language
    russian_vacancy = vacancy_language == "ru"
    if wrong_language(full_text, russian_vacancy):
        add(True, "wrong_language",
            f"письмо не на языке вакансии ({language_of(russian_vacancy)})", full_text[:60], None)

    # --- по кускам нейросети ---
    llm_pieces = [p for p in letter.pieces if p.author == "llm" and p.text.strip()]
    llm_text = "\n\n".join(p.text.strip() for p in llm_pieces)
    folded = _fold(llm_text)
    allowed: set[str] = set()
    for item in profile_numbers:
        allowed.update(_numbers(item) or [item])
    seen: set[str] = set()
    for piece in llm_pieces:
        for number in _numbers(piece.text):
            if number not in allowed and number not in seen:
                seen.add(number)
                add(True, "number_not_in_profile", f"число «{number}» не из профиля", number, piece.kind)

    banned = _first_phrase(folded, [*cfg.banned_phrases, *extra_ban])
    if banned:
        add(True, "banned_phrase", f"запрещённая фраза «{banned}»", banned, _piece_of(letter, banned))

    for raw in cfg.gap_patterns:
        try:
            match = re.search(raw, llm_text, re.IGNORECASE)
        except re.error:
            log.warning("letters.gap_patterns: invalid regex %r skipped", raw)
            continue
        if match:
            add(True, "gap_admission", "признание пробела в опыте", match.group(), _piece_of(letter, match.group()))
            break

    if letter.language == "ru" and gender in (None, "neutral"):
        forms = gendered_forms(llm_text)
        if forms:
            add(True, "gender", f"форма с родом при нейтральном обращении («{forms[0]}»)", forms[0],
                _piece_of(letter, forms[0]))

    allowed_phrases = [p.text for p in letter.pieces if p.author == "code"]
    for flag in detect_flags(llm_text, vacancy_text, allowed_phrases):
        if flag.code in BLOCKING_FLAGS:
            add(True, f"flag_{flag.code}", f"нейро: {flag.label}", flag.snippet, _piece_of(letter, flag.snippet))
        elif flag.code == "dash":
            add(False, "dash", "длинное тире", flag.snippet, _piece_of(letter, flag.snippet))

    # --- предупреждения ---
    bureau = _first_phrase(folded, cfg.bureaucratese)
    if bureau:
        add(False, "bureaucratese", f"канцелярит «{bureau}»", bureau, _piece_of(letter, bureau))
    number_words = _first_phrase(folded, cfg.numbers_as_words)
    if number_words:
        add(False, "number_word", f"число словами «{number_words}»", number_words, _piece_of(letter, number_words))
    letter_words = [w.casefold().replace("ё", "е") for w in _WORD.findall(llm_text)]
    size = cfg.repeat_min_words
    mine = _run_signature(letter_words, size)
    for prior in prior_same_company:
        prior_words = [w.casefold().replace("ё", "е") for w in _WORD.findall(prior or "")]
        if mine & _run_signature(prior_words, size):
            add(False, "repeat_same_company", "повтор с письмом той же компании", "", None)
            break
    return blocking + warnings
