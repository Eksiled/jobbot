"""Pure model of the writer's manner for cover letters (#185, S3).

The manner comes from a short questionnaire plus statistics of the person's own samples. No phrases of the
user are ever copied into rules: only punctuation / spelling habits and sentence building.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.letter_flags import Flag, detect_flags

# --------------------------- Questionnaire (data: easy to edit) ---------------------------


@dataclass(frozen=True)
class Question:
    """One questionnaire step: `options` are (value, button label) pairs."""
    id: str
    text: str
    options: tuple[tuple[str, str], ...]


PAREN_ID = "paren_smiley"
# The «)» question is NOT in the questionnaire (`QUESTIONS`): it is asked after the samples, and only when they contain
# a trailing «)» (#252, `paren_question_text`); otherwise the answer is «no» without asking.
PAREN_QUESTION = Question(PAREN_ID, "Ставить «)» в конце фраз в письмах?", (("yes", "Да"), ("no", "Нет")))

ALL_QUESTIONS: tuple[Question, ...] = (
    Question("capitals", "Как ты начинаешь фразы в переписке?", (
        ("upper", "С заглавной"), ("lower", "С маленькой"), ("mixed", "По-разному"))),
    Question("emoji", "Смайлики и эмодзи в переписке?", (
        ("none", "Нет"), ("rare", "Редко"), ("often", "Часто"))),
    PAREN_QUESTION,
    Question("length", "Какие у тебя фразы?", (
        ("short", "Короткие"), ("medium", "Средние"), ("long", "Длинные"))),
    Question("address", "Как обращаешься к незнакомому коллеге?", (
        ("ty", "На «ты»"), ("vy", "На «вы»"), ("mixed", "По ситуации"))),
    Question("informality", "Насколько неформально пишешь в середине рабочего сообщения?", (
        ("formal", "Строго"), ("light", "Немного свободнее"), ("casual", "Как другу"))),
)
QUESTIONS: tuple[Question, ...] = tuple(q for q in ALL_QUESTIONS if q.id != PAREN_ID)   # asked before the samples

CHOICES: dict[str, tuple[str, ...]] = {q.id: tuple(v for v, _ in q.options) for q in ALL_QUESTIONS}
_FIELDS = tuple(q.id for q in ALL_QUESTIONS)
GENDERS = ("male", "female")


@dataclass(frozen=True)
class Manner:
    """Writer's manner. `gender` is None when unknown (neutral wording)."""
    capitals: str
    emoji: str
    paren_smiley: bool
    length: str
    address: str
    informality: str
    gender: str | None = None


def parse_answers(answers: Mapping[str, str]) -> Manner | None:
    """Questionnaire answers -> Manner. Any missing or unknown answer -> None (incomplete, not a verdict)."""
    if not isinstance(answers, Mapping):
        return None
    for field in _FIELDS:
        if answers.get(field) not in CHOICES[field]:
            return None
    return Manner(capitals=answers["capitals"], emoji=answers["emoji"], paren_smiley=answers["paren_smiley"] == "yes",
                  length=answers["length"], address=answers["address"], informality=answers["informality"])


def manner_to_dict(manner: Manner) -> dict[str, Any]:
    """JSON/YAML-compatible form of a Manner."""
    return {"capitals": manner.capitals, "emoji": manner.emoji, "paren_smiley": manner.paren_smiley,
            "length": manner.length, "address": manner.address, "informality": manner.informality,
            "gender": manner.gender}


def manner_from_dict(raw: Any) -> Manner | None:
    """Strict inverse of `manner_to_dict`; unknown keys are ignored, bad values -> None."""
    if not isinstance(raw, Mapping):
        return None
    for field in _FIELDS:
        value = raw.get(field)
        if field == "paren_smiley":
            if type(value) is not bool:
                return None
        elif value not in CHOICES[field]:
            return None
    gender = raw.get("gender")
    if gender is not None and gender not in GENDERS:
        return None
    return Manner(capitals=raw["capitals"], emoji=raw["emoji"], paren_smiley=raw["paren_smiley"],
                  length=raw["length"], address=raw["address"], informality=raw["informality"], gender=gender)


# --------------------------- Statistics of samples ---------------------------

_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿️]")
_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+|\n+")
_WORD_RE = re.compile(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*")
_CHTO_RE = re.compile(r"(,\s*)?(?<![\w-])(что|чтобы)(?![\w-])", re.IGNORECASE)


# Words after which a comma-less «что/чтобы» is a compound conjunction («потому что», «для того чтобы»): no evidence.
_COMPOUND_BEFORE_CHTO = frozenset({"потому", "того", "оттого", "так", "пока", "тем", "тому", "затем", "то", "ввиду"})


def _is_clause_conjunction(before: str) -> bool:
    """A comma-less «что» counts as evidence only mid-phrase and not inside a compound conjunction."""
    before = before.rstrip()
    if not before or before[-1] in ".!?…":
        return False                         # start of a phrase: no left neighbour
    last = re.search(r"([^\W\d_]+)$", before)
    return not (last and last.group(1).casefold().replace("ё", "е") in _COMPOUND_BEFORE_CHTO)


def _phrases(samples: Sequence[str]) -> list[str]:
    result = []
    for sample in samples:
        if not isinstance(sample, str):
            continue
        result.extend(p.strip() for p in _SPLIT_RE.split(sample) if p and p.strip())
    return result


def _first_letter(phrase: str) -> str:
    return next((c for c in phrase if c.isalpha()), "")


def sample_stats(samples: Sequence[str]) -> Mapping[str, float]:
    """Punctuation/spelling statistics of the person's own writing; shares are 0..1.

    Keys: phrases (count), words_avg, capital_start, paren_end, emoji, long_dash, hyphen_dash, ellipsis, exclaim,
    period_end, comma_chto (only when «что/чтобы» occur). Empty input -> {}.
    """
    phrases = _phrases(samples)
    if not phrases:
        return {}
    total = len(phrases)

    def share(count: int, base: int = total) -> float:
        return round(count / base, 3) if base else 0.0

    lettered = [p for p in phrases if _first_letter(p)]
    words = [len(_WORD_RE.findall(p)) for p in phrases]
    stats: dict[str, float] = {
        "phrases": float(total),
        "words_avg": round(sum(words) / total, 1),
        "capital_start": share(sum(_first_letter(p).isupper() for p in lettered), len(lettered)),
        "paren_end": share(sum(p.endswith(")") for p in phrases)),
        "emoji": share(sum(bool(_EMOJI_RE.search(p)) for p in phrases)),
        "long_dash": share(sum(bool(re.search(r"[—–]", p)) for p in phrases)),
        "hyphen_dash": share(sum(bool(re.search(r"\s-\s", p)) for p in phrases)),
        "ellipsis": share(sum(("..." in p or "…" in p) for p in phrases)),
        "exclaim": share(sum(p.endswith("!") for p in phrases)),
        "period_end": share(sum(p.endswith(".") and not p.endswith("...") for p in phrases)),
    }
    joined = "\n".join(s for s in samples if isinstance(s, str))
    hits = list(_CHTO_RE.finditer(joined))
    # «что» at the very start of a phrase has no left neighbour: not evidence either way.
    hits = [m for m in hits if m.group(1) or _is_clause_conjunction(joined[:m.start()])]
    if hits:
        stats["comma_chto"] = share(sum(bool(m.group(1)) for m in hits), len(hits))
    return stats


def paren_counts(samples: Sequence[str]) -> tuple[int, int]:
    """(phrases ending with «)», all phrases) of the samples — the evidence behind the «)» question (#252)."""
    phrases = _phrases(samples)
    return sum(p.endswith(")") for p in phrases), len(phrases)


def paren_question_text(samples: Sequence[str], language: str = "ru") -> str | None:
    """The «)» question with the numbers from the person's own samples; None when no phrase ends with «)» (no question)."""
    found, total = paren_counts(samples)
    if not found:
        return None
    if language == "en":
        return f"In your messages «)» ends {found} of {total} sentences — use it in the letters?"
    return f"В твоих сообщениях «)» в конце {found} из {total} фраз — ставить в письмах?"


# --------------------------- «Looks like a neural net» filter ---------------------------
# Thresholds and the bureaucratese list come from `cfg` (letters section): manner_perfect_min_chars,
# manner_perfect_min_words, manner_ai_min_flags, bureaucratese. A missing key switches that check off
# (min_flags: any single flag counts), never falls back to a hidden constant.


def _int_opt(cfg, name: str) -> int | None:
    value = getattr(cfg, name, None)
    return value if type(value) is int and value >= 0 else None


def _too_perfect(text: str, cfg) -> bool:
    min_chars, min_words = _int_opt(cfg, "manner_perfect_min_chars"), _int_opt(cfg, "manner_perfect_min_words")
    if min_chars is None or min_words is None:
        return False
    phrases = _phrases([text])
    # One sentence is trivially «perfect»: the check needs at least two.
    if len(phrases) < 2 or len(text) < min_chars or len(_WORD_RE.findall(text)) < min_words:
        return False
    if "  " in text or "..." in text or "…" in text or _EMOJI_RE.search(text) or re.search(r"[!?]{2}|\)\s*$|\)\s*\n", text):
        return False
    return all(_first_letter(p).isupper() and p[-1] in ".!?" for p in phrases)


def ai_like_flags(sample: str, cfg=None) -> list[Flag]:
    """All neural-net signs found in a sample (empty list = looks human); the verdict is `is_ai_like`."""
    if not isinstance(sample, str) or not sample.strip():
        return []
    flags = list(detect_flags(sample))
    low = sample.casefold().replace("ё", "е")
    for phrase in getattr(cfg, "bureaucratese", None) or ():
        if phrase and re.search(r"(?<!\w)" + re.escape(phrase.casefold().replace("ё", "е")) + r"(?!\w)", low):
            flags.append(Flag("bureaucratese", "канцелярит", phrase))
            break
    if _too_perfect(sample, cfg):
        flags.append(Flag("perfect_punct", "слишком идеальная пунктуация длинного текста", ""))
    return flags


def is_ai_like(flags: Sequence[Flag], cfg=None) -> bool:
    """Reject a sample only when at least `manner_ai_min_flags` DIFFERENT signs fired (live speech trips one often)."""
    minimum = max(1, _int_opt(cfg, "manner_ai_min_flags") or 1)
    return len({f.code for f in flags}) >= minimum


def ai_reject_text(flags: Sequence[Flag]) -> str:
    """User-facing explanation for a rejected sample (labels only, no quoting)."""
    labels = sorted({f.label for f in flags})
    return ("Этот текст похож на написанный нейросетью (" + "; ".join(labels) + "). Образцы нужны твои собственные, "
            "живые: пришли то, что ты писал(а) сам(а) в обычной рабочей переписке, без правок ИИ.")


# --------------------------- Gender from past-tense verbs ---------------------------

_ADVERBS = r"(?:(?:уже|тоже|не|еще|также|всегда|недавно|давно|раньше|потом|затем|сразу|вчера|сегодня|много|долго)\s+)?"
# Past-tense verb forms end in <vowel except о/э>+л / +ла (ё is folded to е); -ол/-эл are nouns («угол», «стол»).
_PAST_RE = re.compile(r"(?<![\w-])я\s+" + _ADVERBS + r"([а-я]*[аеиуыюя])(ла|л)(?![\w(])")
_NOUNS_LIKE_PAST = frozenset({"зал", "зала", "вокзал", "вокзала", "канал", "канала", "портал", "портала",
                              "журнал", "журнала", "терминал", "терминала", "материал", "материала"})


def infer_gender(samples: Sequence[str]) -> str | None:
    """«я сделал» -> male, «я сделала» -> female (verbs only); English, no evidence or conflict -> None."""
    male = female = 0
    for sample in samples:
        if not isinstance(sample, str):
            continue
        for m in _PAST_RE.finditer(sample.casefold().replace("ё", "е")):
            if m.group(1) + m.group(2) in _NOUNS_LIKE_PAST:
                continue
            if m.group(2) == "ла":
                female += 1
            else:
                male += 1
    if male and not female:
        return "male"
    if female and not male:
        return "female"
    return None


# --------------------------- Rules for the neural net ---------------------------

_EDGES = {
    "ru": "Приветствие и завершение письма — всегда формальные (их ставит код); манера применяется только к середине.",
    "en": "The greeting and the closing are always formal (added by code); apply the manner to the middle only.",
}
_LENGTH = {
    "ru": {"short": "Фразы короткие", "medium": "Фразы средней длины", "long": "Фразы развёрнутые"},
    "en": {"short": "Short sentences", "medium": "Medium-length sentences", "long": "Longer, fuller sentences"},
}
_INFORMALITY = {
    "ru": {"formal": "тон строгий, без разговорных слов",
           "light": "тон чуть свободнее делового, без панибратства",
           "casual": "тон живой, разговорный (в середине письма)"},
    "en": {"formal": "strict tone, no colloquialisms",
           "light": "slightly freer than business tone, not chummy",
           "casual": "lively conversational tone (middle of the letter only)"},
}
_ADDRESS = {
    "ru": {"ty": "к адресату на «ты»", "vy": "к адресату на «вы»", "mixed": "к незнакомому адресату на «вы», на «ты» — только если он сам так пишет"},
}
_GENDER = {
    "ru": {"male": "О себе в прошедшем времени — мужской род.", "female": "О себе в прошедшем времени — женский род.",
           None: "О себе без форм рода: безличные обороты, настоящее время."},
    "en": {},
}


def _format_rule(manner: Manner, stats: Mapping[str, float], language: str) -> str:
    ru = language != "en"
    capitals = manner.capitals
    if capitals == "mixed":
        share = stats.get("capital_start")
        capitals = "upper" if share is not None and share >= 0.8 else "lower" if share is not None and share <= 0.2 else "mixed"
    parts = []
    if ru:
        parts.append({"upper": "Каждая фраза с заглавной буквы", "lower": "Фразы в середине письма с маленькой буквы (имена — с заглавной)",
                      "mixed": "Заглавные не обязательны: допустимы фразы и с маленькой буквы"}[capitals])
        parts.append({"none": "без эмодзи и смайликов", "rare": "эмодзи — не больше одного на письмо",
                      "often": "эмодзи допустимы, но не больше двух"}[manner.emoji])
        parts.append("«)» в конце отдельных фраз допустима, но не в приветствии и не в финале" if manner.paren_smiley
                     else "«)» не ставь")
    else:
        parts.append({"upper": "Capitalize every sentence", "lower": "Sentences in the middle may start lowercase (names stay capitalized)",
                      "mixed": "Capitalization is relaxed: lowercase sentence starts are fine"}[capitals])
        parts.append({"none": "no emoji or smileys", "rare": "at most one emoji in the letter",
                      "often": "emoji are fine, at most two"}[manner.emoji])
        parts.append("a trailing «)» is fine on some sentences, never in the greeting or closing" if manner.paren_smiley
                     else "do not use «)»")
    return "; ".join(parts) + "."


def _length_rule(manner: Manner, stats: Mapping[str, float], language: str) -> str:
    base = _LENGTH["en" if language == "en" else "ru"][manner.length]
    avg = stats.get("words_avg")
    if avg and stats.get("phrases", 0) >= 3:
        base += f" (в среднем около {round(avg)} слов)." if language != "en" else f" (about {round(avg)} words on average)."
    else:
        base += "."
    return base


def _punctuation_rule(stats: Mapping[str, float], language: str) -> str | None:
    ru = language != "en"
    notes: list[str] = []
    if stats.get("phrases", 0) < 3:
        return None
    if stats.get("long_dash", 0) == 0:
        notes.append("длинное тире «—» не используй" if ru else "never use the long dash")
    if stats.get("hyphen_dash", 0) >= 0.2:
        notes.append("тире передавай дефисом с пробелами « - »" if ru else "write dashes as a spaced hyphen ' - '")
    if stats.get("ellipsis", 0) >= 0.15:
        notes.append("многоточие допустимо" if ru else "ellipses are fine")
    elif stats.get("ellipsis", 0) == 0:
        notes.append("без многоточий" if ru else "no ellipses")
    if stats.get("exclaim", 0) >= 0.2:
        notes.append("восклицательные знаки допустимы" if ru else "exclamation marks are fine")
    elif stats.get("exclaim", 0) == 0:
        notes.append("без восклицательных знаков" if ru else "no exclamation marks")
    if stats.get("period_end", 1) <= 0.3:
        notes.append("точку в конце фразы часто опускай" if ru else "often drop the final period")
    if ru and "comma_chto" in stats:
        notes.append("запятая перед «что/чтобы» обязательна" if stats["comma_chto"] >= 0.8
                     else "запятую перед «что/чтобы» не форсируй" if stats["comma_chto"] <= 0.3 else "")
    notes = [n for n in notes if n]
    if not notes:
        return None
    return ("Пунктуация: " if ru else "Punctuation: ") + "; ".join(notes) + "."


def manner_from_style(style: Any) -> tuple[Manner, dict[str, float]] | None:
    """`profile.style` -> (Manner, stats) of the saved `style.manner`; absent or invalid record -> None.

    Stats are the numeric shares written by `sample_stats`; anything else in `stats` is dropped.
    """
    raw = style.get("manner") if isinstance(style, Mapping) else None
    manner = manner_from_dict(raw)
    if manner is None:
        return None
    stats = raw.get("stats")
    clean = {k: float(v) for k, v in stats.items()
             if isinstance(k, str) and type(v) in (int, float)} if isinstance(stats, Mapping) else {}
    return manner, clean


def manner_rules(manner: Manner, stats: Mapping[str, float], language: str, *, edges: bool = True) -> str:
    """3-6 short rules for the neural net (one per line, no phrases of the user); greeting/closing stay formal.

    `edges=False` drops the first rule («greeting and closing are added by code»): the old letters module has no such
    code, its prompt states the greeting/closing itself (#190).
    """
    lang = "en" if language == "en" else "ru"
    rules = [_EDGES[lang]] if edges else []
    rules.append(_format_rule(manner, stats, lang))
    rules.append(_length_rule(manner, stats, lang))
    tone = _INFORMALITY[lang][manner.informality]
    if lang == "ru":
        rules.append(f"Обращение: {_ADDRESS['ru'][manner.address]}; {tone}.")
    else:
        rules.append(f"Tone: {tone}.")
    punct = _punctuation_rule(stats, lang)
    if punct:
        rules.append(punct)
    gender = _GENDER[lang].get(manner.gender)
    if gender:
        rules.append(gender)
    return "\n".join(f"- {r}" for r in rules[:6])
