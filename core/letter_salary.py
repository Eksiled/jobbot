r"""B101 (#260): строку «ожидания по з/п» в письме ставит КОД, а не нейросеть.

Чистые функции без I/O. Сумма — только из профиля (`text_gen._salary_expectation` → `_salary_line_amount`); модель про зарплату
не пишет, а найденное в её тексте убирается. «З/п с суммой» = СЛОВО про оплату из `letters.salary_markers` (з/п, зарплат*, оклад,
salary… — по границе слова) И число; маркеры-суммы (в regex есть `\d`: «$100», «50 000 руб») в расчёт не берутся — голая валюта с числом
(«Сэкономил 200 000 ₽ на агентствах») не з/п. Короткая строка з/п вырезается целиком; з/п внутри длинной фразы при проверке
(`embedded`) → перегенерация, а если она осталась и после повтора — вырезается ПРЕДЛОЖЕНИЕ с зарплатой (`cut_sentences=True`), чтобы вместе
с кодовой строкой в письме не оказалось двух сумм. Строки закрытия без числа («Если вас устроит з/п, созвонимся») не трогаются.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

from core.letter_order import _is_format_line

# Строка, целиком состоящая из суммы («From 2000 USD/month net.», «от 150 000 ₽/мес»): без слов про оплату, но это явно з/п-строка
_BARE_AMOUNT_LINE = re.compile(
    r"(?=.*(?:usd|eur|rub|gbp|usdt|руб|долл|евро|[$€£₽]))"
    r"(?:(?:от|до|около|from|up\s+to|about|~)\s*)?[$€£₽]?\s*\d[\d\s.,]*\s*(?:k|к|тыс\w*)?\s*"
    r"(?:usd|eur|rub|gbp|usdt|руб\w*|долл\w*|евро|[$€£₽])?\s*(?:/\s*\w+|в\s+месяц|per\s+month)?\s*(?:net|gross|на\s+руки)?\s*[.!]?",
    re.IGNORECASE)
MAX_SALARY_LINE_WORDS = 14       # длиннее — это фраза с содержанием, а не строка з/п
_SALARY_LINE = {True: "По з/п - рассматриваю {amount}.", False: "Salary expectations: {amount}."}


def salary_line(amount: str, russian: bool) -> str:
    """Строка ожиданий на языке итогового письма; `amount` — готовая сумма из профиля («от 150 000 ₽/мес»)."""
    return _SALARY_LINE[russian].format(amount=amount.strip().rstrip("."))


def _word_markers(markers: Sequence[str]) -> list[re.Pattern[str]]:
    """Маркеры-слова про оплату; regex с цифрами (маркеры сумм с валютой) отбрасываются: деньги не про з/п — не з/п."""
    return [re.compile(m, re.IGNORECASE) for m in markers if m and r"\d" not in m]


def _salary_mention(text: str, markers: Sequence[re.Pattern[str]]) -> bool:
    return bool(re.search(r"\d", text)) and any(m.search(text) for m in markers)


def strip_salary_lines(text: str, markers: Sequence[str], max_words: int = MAX_SALARY_LINE_WORDS, *,
                       cut_sentences: bool = False) -> tuple[str, bool]:
    """(текст без з/п от модели, `embedded`: з/п с суммой была внутри длинной строки).

    Короткая (≤ `max_words` слов) строка со словом про оплату И числом вырезается; строка-голая-сумма («From 2000 USD/month net.») — тоже, но только если в строке ничего кроме суммы. Длинная: `cut_sentences=False` — остаётся,
    `embedded=True`; `True` — вырезаются только предложения этой строки со словом про оплату и числом (остальные остаются)."""
    compiled = _word_markers(markers)
    if not text or not compiled:
        return text, False
    kept: list[str] = []
    embedded = False
    for line in text.split("\n"):
        if _BARE_AMOUNT_LINE.fullmatch(line.strip()):
            continue
        if _salary_mention(line, compiled):
            if len(line.split()) <= max_words:
                continue
            embedded = True
            if cut_sentences:
                line = " ".join(p for p in re.split(r"(?<=[.!?…])\s+", line) if not _salary_mention(p, compiled))
                if not line.strip():
                    continue
        kept.append(line)
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")
    return cleaned, embedded


def insert_salary_line(text: str, line: str, format_patterns: Sequence[str], *, before_closing: bool) -> str:
    """Ставит строку з/п перед хвостом строк формата/локации (порядок: з/п → формат → город → финал).

    `before_closing=True` (HH): последняя строка — закрытие, хвост формата стоит перед ним; `False` (TG): закрытия нет — строка идёт прямо перед первой строкой
    формата/локации (где бы она ни стояла), нет таких строк — в конец. Хвоста формата нет — перед закрытием (HH)."""
    if not text.strip():
        return text
    lines = text.rstrip().split("\n")
    if not before_closing:
        # TG: закрытия нет, фраза про CV может стоять и ПОСЛЕ строк формата/города — з/п ставится прямо перед первой из них
        patterns = [p for p in format_patterns if p]
        first = next((i for i, ln in enumerate(lines) if _is_format_line(ln.strip(), patterns)), None)
        if first is not None:
            head = "\n".join(lines[:first]).rstrip("\n")
            return (head + "\n\n" if head else "") + line + "\n" + "\n".join(lines[first:])
    end = len(lines)
    if before_closing:
        while end > 0 and not lines[end - 1].strip():
            end -= 1
        last = lines[end - 1].strip() if end else ""
        # закрытие — последняя строка, если это не строка формата/локации (нет закрытия — з/п всё равно перед хвостом формата);
        # в письме из одной строки закрытия нет — строка з/п идёт в конец
        end = end - 1 if end > 1 and not _is_format_line(last, [p for p in format_patterns if p]) else len(lines)
    pos = end
    patterns = [p for p in format_patterns if p]
    while pos > 0 and (not lines[pos - 1].strip() or _is_format_line(lines[pos - 1].strip(), patterns)):
        pos -= 1
    head = "\n".join(lines[:pos]).rstrip("\n")
    block = [line] + [ln.strip() for ln in lines[pos:end] if ln.strip()]
    rest = "\n".join(lines[end:]).strip("\n")
    out = (head + "\n\n" if head else "") + "\n".join(block)
    return out + ("\n\n" + rest if rest else "")
