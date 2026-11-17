"""B101 (#260): строку «ожидания по з/п» в письме ставит КОД, а не нейросеть.

Чистые функции без I/O. Сумма — только из профиля (`text_gen._salary_expectation` → `_salary_line_amount`); модель про зарплату
не пишет, а найденное в её тексте убирается: целая короткая строка з/п (маркер + число) вырезается, з/п внутри длинной фразы
(«…опыт 6 лет, ожидания по з/п от 200 000…») вырезать нельзя без потери смысла — это проблема, письмо перегенерируется
(`embedded` из `strip_salary_lines`). Строки закрытия без суммы («Если вас устроит з/п, созвонимся») не трогаются (в них нет числа).
"""
from __future__ import annotations

import re
from collections.abc import Sequence

from core.letter_order import _is_format_line

MAX_SALARY_LINE_WORDS = 14       # длиннее — это фраза с содержанием, а не строка з/п
_SALARY_LINE = {True: "По з/п - рассматриваю {amount}.", False: "Salary expectations: {amount}."}


def salary_line(amount: str, russian: bool) -> str:
    """Строка ожиданий на языке итогового письма; `amount` — готовая сумма из профиля («от 150 000 ₽/мес»)."""
    return _SALARY_LINE[russian].format(amount=amount.strip().rstrip("."))


def _salary_mention(line: str, markers: Sequence[re.Pattern[str]]) -> bool:
    return bool(re.search(r"\d", line)) and any(m.search(line) for m in markers)


def strip_salary_lines(text: str, markers: Sequence[str], max_words: int = MAX_SALARY_LINE_WORDS) -> tuple[str, bool]:
    """(текст без коротких строк з/п с суммой, `embedded`: з/п с суммой осталась внутри длинной строки).

    Строка з/п = маркер из конфига (`letters.salary_markers`) И число; не больше `max_words` слов."""
    compiled = [re.compile(m, re.IGNORECASE) for m in markers if m]
    if not text or not compiled:
        return text, False
    kept: list[str] = []
    embedded = False
    for line in text.split("\n"):
        if _salary_mention(line, compiled):
            if len(line.split()) <= max_words:
                continue
            embedded = True
        kept.append(line)
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")
    return cleaned, embedded


def insert_salary_line(text: str, line: str, format_patterns: Sequence[str], *, before_closing: bool) -> str:
    """Ставит строку з/п перед хвостом строк формата/локации (порядок: з/п → формат → город → финал).

    `before_closing=True` (HH): последняя строка — закрытие, хвост формата стоит перед ним; `False` (TG): закрытия нет, хвост — конец
    текста. Хвоста формата нет — строка ставится перед закрытием (HH) или в конец (TG)."""
    if not text.strip():
        return text
    lines = text.rstrip().split("\n")
    end = len(lines)
    if before_closing:
        while end > 0 and not lines[end - 1].strip():
            end -= 1
        end = end - 1 if end > 1 else len(lines)     # закрытие; в письме из одной строки закрытия нет — строка з/п идёт в конец
    pos = end
    patterns = [p for p in format_patterns if p]
    while pos > 0 and (not lines[pos - 1].strip() or _is_format_line(lines[pos - 1].strip(), patterns)):
        pos -= 1
    head = "\n".join(lines[:pos]).rstrip("\n")
    block = [line] + [ln.strip() for ln in lines[pos:end] if ln.strip()]
    rest = "\n".join(lines[end:]).strip("\n")
    out = (head + "\n\n" if head else "") + "\n".join(block)
    return out + ("\n\n" + rest if rest else "")
