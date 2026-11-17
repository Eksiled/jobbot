"""Режим письма «рассказ» (#256): страховка кодом — числа-метрики профиля в тексте письма. Чистые функции, без I/O.

В «рассказе» письмо не копирует цифры из CV. Нейросеть может проигнорировать правило промпта, поэтому готовое письмо
проверяется: число из профиля, которое стоит в письме, — сигнал проблемы стиля (одна перегенерация в `TextGen._draft`).
Не считаются: числа из текста вакансии, строки формата/локации/з/п, годы календаря и сроки («2 года», «5 лет», «3 years»).
"""
from __future__ import annotations

import re
from collections.abc import Iterable

# число: «12 000» / «12,000» (тысячи) | целое | десятичное («4,5», «4.5»); границы — не внутри слова («Web3», «B2B»)
_NBSP = chr(0xA0)     # неразрывный пробел: «12 000» в тексте профиля
# процент: «86%», «86 %», «86 процентов», «86 percent»
_PERCENT = r"\s*(?:%|процент\w*|per\s?cent\b)"
_NUMBER = re.compile(r"(?<![\w.,])(\d{1,3}(?:[ " + _NBSP + r",]\d{3})+|\d+(?:[.,]\d+)?)(" + _PERCENT + r")?(?![\w])", re.I)
# срок после числа: это рассказ о сроке («2 года»), не метрика
_DURATION_AFTER = re.compile(r"\s*(?:\+\s*)?(?:лет|года?|месяц\w*|мес\b\.?|years?|yrs?|months?)(?!\w)", re.I)
_YEAR = re.compile(r"(?:19|20)\d{2}")
_HINT_MAX = 3


def _norm(token: str, percent: str | None) -> str:
    digits = re.sub("[ " + _NBSP + "]", "", token)
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", digits):
        digits = digits.replace(",", "")
    return digits.replace(",", ".") + ("%" if percent else "")


def numbers_in(text: str, *, skip_durations: bool = True) -> list[str]:
    """Числа текста в нормализованном виде («12 000» -> «12000», «4,5» -> «4.5», «86%» -> «86%»), в порядке появления."""
    found = []
    for match in _NUMBER.finditer(text or ""):
        token = _norm(match.group(1), match.group(2))
        if skip_durations and not match.group(2):
            if _YEAR.fullmatch(token) or _DURATION_AFTER.match(text, match.end()):
                continue
        found.append(token)
    return found


def _bare(number: str) -> str:
    return number.rstrip("%")


def forbidden_numbers(profile_text: str, allowed_texts: Iterable[str] = ()) -> frozenset[str]:
    """Числа профиля (как его видит нейросеть), которых нет среди допустимых текстов (вакансия, строки формата/з/п).

    Сравнение идёт по самому числу без знака процента: «86%» в профиле совпадает с «86», «86 %» и «86 процентов» в письме."""
    allowed = {_bare(n) for text in allowed_texts for n in numbers_in(text, skip_durations=False)}
    return frozenset(_bare(n) for n in numbers_in(profile_text)) - allowed


def leaked_numbers(letter: str, forbidden: frozenset[str]) -> list[str]:
    """Запрещённые числа, попавшие в письмо (без повторов, в порядке появления)."""
    if not forbidden:
        return []
    return list(dict.fromkeys(_bare(n) for n in numbers_in(letter) if _bare(n) in forbidden))


def numbers_instruction(leaked: Iterable[str]) -> str:
    """Добавка к промпту перегенерации."""
    items = ", ".join(f"«{n}»" for n in list(leaked)[:_HINT_MAX])
    return ("В предыдущем варианте остались цифры из профиля (" + items + "): письмо в режиме «рассказ», цифры и метрики "
            "из CV в нём не нужны. Перепиши: специализацию или кейс — одной фразой своими словами под требование вакансии, "
            "без чисел из профиля. Сохрани язык письма и не добавляй новых фактов.")
