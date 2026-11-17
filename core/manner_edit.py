"""Pure helpers for the «манера письма» screen (#194): show the saved manner in words, change one parameter.

No I/O: Telegram lives in `part_onboard/manner_flow.py`, the record in `core/person_voice.py`. Stats and samples of the
voice record are never touched by a single-parameter change.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.letter_manner import ALL_QUESTIONS, CHOICES, GENDERS, PAREN_ID, manner_from_dict
from core.voice_rules import confirmed_texts

GENDER_ID = "gender"
GENDER_TITLE = "Род"
GENDER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("male", "Мужской"), ("female", "Женский"), ("none", "Не указывать (пишем нейтрально)"))
GENDER_QUESTION = "Как тебя называть в письмах — в каком роде писать о тебе?"

# short titles for the screen (the questionnaire texts are full questions)
TITLES: dict[str, str] = {
    "capitals": "Заглавные", "emoji": "Эмодзи", "paren_smiley": "«)» в конце фраз", "length": "Фразы",
    "address": "Обращение", "informality": "Неформальность", GENDER_ID: GENDER_TITLE,
}
PARAM_IDS: tuple[str, ...] = tuple(q.id for q in ALL_QUESTIONS) + (GENDER_ID,)


def options(param: str) -> tuple[tuple[str, str], ...] | None:
    """(value, label) pairs for a parameter; unknown parameter -> None."""
    if param == GENDER_ID:
        return GENDER_OPTIONS
    question = next((q for q in ALL_QUESTIONS if q.id == param), None)
    return question.options if question else None


def question_text(param: str) -> str | None:
    if param == GENDER_ID:
        return GENDER_QUESTION
    question = next((q for q in ALL_QUESTIONS if q.id == param), None)
    return question.text if question else None


def current_value(manner: Mapping[str, Any], param: str) -> str | None:
    """Stored value as an option id ('yes'/'no' for the bool, 'none' for unknown gender); None for a broken record."""
    if param == GENDER_ID:
        gender = manner.get("gender")
        return gender if gender in GENDERS else "none"
    value = manner.get(param)
    if param == "paren_smiley":
        return "yes" if value is True else "no" if value is False else None
    return value if value in CHOICES.get(param, ()) else None


def value_label(manner: Mapping[str, Any], param: str) -> str:
    value = current_value(manner, param)
    label = next((lab for val, lab in (options(param) or ()) if val == value), None)
    return label or "—"


def describe(manner: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """[(param id, title, value in words)] for the screen, in questionnaire order, gender last.

    The «)» row is shown only when the person's samples had a trailing «)» (stats `paren_end` > 0) or the stored value is
    «yes» — otherwise nobody was asked and there is nothing to change (#252).
    """
    stats = manner.get("stats")
    has_parens = isinstance(stats, Mapping) and type(stats.get("paren_end")) in (int, float) and stats["paren_end"] > 0
    return [(p, TITLES[p], value_label(manner, p)) for p in PARAM_IDS
            if p != PAREN_ID or has_parens or manner.get(PAREN_ID) is True]


def is_valid(param: str, value: str) -> bool:
    return any(val == value for val, _ in (options(param) or ()))


def with_param(voice: Mapping[str, Any], param: str, value: str, at: str) -> dict | None:
    """Voice with one manner parameter changed (stats, samples, voice rules stay; `updated_at` refreshed).

    None when there is no valid saved manner or the value is not allowed — a verdict of «cannot», never a silent write.
    """
    manner = voice.get("manner") if isinstance(voice, Mapping) else None
    if not isinstance(manner, Mapping) or manner_from_dict(manner) is None or not is_valid(param, value):
        return None
    if param == GENDER_ID:
        new_value: Any = None if value == "none" else value
    elif param == "paren_smiley":
        new_value = value == "yes"
    else:
        new_value = value
    return {**voice, "manner": {**manner, param: new_value, "updated_at": at}}


def is_valid_record(manner: Any) -> bool:
    """True for a complete, valid saved manner (the screen is shown only for it)."""
    return isinstance(manner, Mapping) and manner_from_dict(manner) is not None


RULES_TITLE = "🧬 Правила голоса (идут в письма вместе с параметрами):"
RULES_NONE = "🧬 Правил голоса пока нет — их можно выделить из образцов в меню «🧬 Правила голоса»."


def rules_text(voice: Mapping[str, Any]) -> str:
    """The confirmed voice rules for the manner screen (#252): numbered, or a hint when there are none."""
    texts = confirmed_texts(voice) if isinstance(voice, Mapping) else []
    if not texts:
        return RULES_NONE
    return RULES_TITLE + "\n" + "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))


# «📊 Цифры в письмах» (#256): режим писем — рассказ / цифры; значение хранится в голосе (`person_voice.numbers_mode`)
NUMBERS_TITLE = "📊 Цифры в письмах"
NUMBERS_LABELS = {"story": "рассказ", "numbers": "цифры"}
NUMBERS_NOTE = ("«Рассказ» — письмо без цифр из резюме: специализация или кейс одной фразой, детали в резюме. "
                "«Цифры» — конкретные достижения и метрики.")


def numbers_button_text(mode: str) -> str:
    return f"{NUMBERS_TITLE}: {NUMBERS_LABELS.get(mode, NUMBERS_LABELS['story'])}"


def other_numbers_mode(mode: str) -> str:
    """The mode a press on the button switches to."""
    return "numbers" if mode == "story" else "story"
