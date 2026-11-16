"""Язык письма (B98, #182): чистые правила без I/O — определение языка текста, требование в промпт.

Язык вакансии — бинарный (мера `is_russian`): русский или «английский» (всё нерусское). Письмо обязано быть
на языке вакансии.
Сбой определения (мало букв) — `None`, а не вердикт «не тот язык» (класс B).
"""
from __future__ import annotations

import re

# Меньше стольких букв — язык письма не определяем (короткие заглушки, пустой ответ): `None`.
MIN_LETTERS = 40
_NOISE = re.compile(r"(?:https?://|www\.)\S+|@\w+", re.I)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_CYRILLIC = re.compile(r"[а-яё]", re.I)
_LATIN = re.compile(r"[a-z]", re.I)


def is_russian(text: str, threshold: float = 0.5) -> bool:
    """ЕДИНАЯ мера «русский текст»: доля слов с кириллицей среди слов из букв не меньше `threshold`.

    Ссылки и @-упоминания не считаются. Латинские термины (ATS, GitHub) не мешают, пока слов с кириллицей хватает.
    Одну меру зовут вакансия (`threshold=0.5`), готовое письмо и сомнения рекрутёра (`DOUBT_RUSSIAN_SHARE`).
    """
    words = _WORD.findall(_NOISE.sub(" ", text or ""))
    return bool(words) and sum(bool(_CYRILLIC.search(word)) for word in words) >= threshold * len(words)


# Сомнения рекрутёра — короткие фразы с названиями продуктов: достаточно трети русских слов.
DOUBT_RUSSIAN_SHARE = 1 / 3


def text_language(text: str, *, min_letters: int = MIN_LETTERS) -> str | None:
    """«ru» / «en» по `is_russian`; `None` — кириллицы и латиницы вместе меньше `min_letters` (мало данных, не вердикт)."""
    text = _NOISE.sub(" ", text or "")
    letters = len(_CYRILLIC.findall(text)) + len(_LATIN.findall(text))
    if letters == 0 or letters < min_letters:
        return None
    return "ru" if is_russian(text) else "en"


def language_of(russian: bool) -> str:
    return "ru" if russian else "en"


def wrong_language(text: str, russian: bool) -> bool:
    """Письмо ясно написано не на языке вакансии. Язык не определился — не «неверно» (`False`)."""
    detected = text_language(text)
    return detected is not None and detected != language_of(russian)


def final_is_russian(text: str, russian: bool) -> bool:
    """Язык ИТОГОВОГО письма; не определился — язык вакансии."""
    return (text_language(text) or language_of(russian)) == "ru"


def language_rule(russian: bool) -> str:
    """Явное требование языка для промпта письма."""
    if russian:
        return ("- ЯЗЫК ПИСЬМА: русский, потому что вакансия на русском. Всё письмо целиком, включая приветствие, "
                "закрытие и фразу про резюме, пиши по-русски; английские слова допустимы только в названиях "
                "компаний, должностей и технологий.\n")
    return ("- LETTER LANGUAGE: the language of the vacancy below (English for an English vacancy), never Russian. "
            "Write the whole letter in that language, including the greeting, the closing and the CV mention; "
            "no Russian words except company names.\n")
