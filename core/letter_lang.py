"""Язык письма (B98, #182): чистые правила без I/O — определение языка текста, фильтр оборотов тона, требование в промпт.

Язык вакансии — бинарный (как `text_gen._russian_vacancy`): русский или «английский» (всё нерусское). Письмо обязано быть
на языке вакансии; обороты тона (`phrases`/`openings`/`closings`) не на этом языке в промпт не подаются.
Сбой определения (мало букв) — `None`, а не вердикт «не тот язык» (класс B).
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from core.voice import TONE_LIST_FIELDS, Tone

# Меньше стольких букв — язык письма не определяем (короткие заглушки, пустой ответ): `None`.
MIN_LETTERS = 40
_NOISE = re.compile(r"(?:https?://|www\.)\S+|@\w+", re.I)
_CYRILLIC = re.compile(r"[а-яё]", re.I)
_LATIN = re.compile(r"[a-z]", re.I)


def text_language(text: str, *, min_letters: int = MIN_LETTERS) -> str | None:
    """«ru» — кириллицы не меньше половины букв, «en» — иначе; `None` — букв меньше `min_letters`.

    Ссылки и @-упоминания не считаются; считаются только кириллица и латиница (цифры, пунктуация, иные письменности — нет).
    """
    text = _NOISE.sub(" ", text or "")
    cyrillic = len(_CYRILLIC.findall(text))
    letters = cyrillic + len(_LATIN.findall(text))
    if letters == 0 or letters < min_letters:
        return None
    return "ru" if cyrillic * 2 >= letters else "en"


def language_of(russian: bool) -> str:
    return "ru" if russian else "en"


def wrong_language(text: str, russian: bool) -> bool:
    """Письмо ясно написано не на языке вакансии. Язык не определился — не «неверно» (`False`)."""
    detected = text_language(text)
    return detected is not None and detected != language_of(russian)


def final_is_russian(text: str, russian: bool) -> bool:
    """Язык ИТОГОВОГО письма; не определился — язык вакансии."""
    return (text_language(text) or language_of(russian)) == "ru"


def tone_items_for_language(items: Sequence[str], russian: bool) -> tuple[str, ...]:
    """Оставить обороты тона на языке письма; меньше двух букв (смайлы, «:D») — оставить, язык не определить."""
    want = language_of(russian)
    return tuple(item for item in items if text_language(item, min_letters=2) in (None, want))


def tone_for_language(tone: Tone | None, russian: bool) -> Tone | None:
    """Копия тона, в которой списки оборотов содержат только обороты на языке письма."""
    if tone is None:
        return None
    return replace(tone, **{name: tone_items_for_language(getattr(tone, name), russian) for name in TONE_LIST_FIELDS})


def language_rule(russian: bool) -> str:
    """Явное требование языка для промпта письма."""
    if russian:
        return ("- ЯЗЫК ПИСЬМА: русский, потому что вакансия на русском. Всё письмо целиком, включая приветствие, "
                "закрытие и фразу про резюме, пиши по-русски; английские слова допустимы только в названиях "
                "компаний, должностей и технологий.\n")
    return ("- LETTER LANGUAGE: the language of the vacancy below (English for an English vacancy), never Russian. "
            "Write the whole letter in that language, including the greeting, the closing and the CV mention; "
            "no Russian words except company names.\n")
