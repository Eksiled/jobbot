"""Порядок концовки письма (#254): строка зарплаты и строки формата/локации идут ПЕРЕД финальным призывом, а не после него.

Чистый домен: без I/O и нейросети. Нейросеть иногда ставит строку «Рассматриваю удалённую работу.» / «Нахожусь в …» после
закрытия («Если профиль подходит, давайте созвонимся»); код возвращает её на место детерминированно. Начала строк формата
передаёт вызывающий — из тех же констант, что и правило промпта (`core/text_gen._format_location_rule`), здесь литералов нет.
"""
from __future__ import annotations

import re
from collections.abc import Sequence


def _norm(line: str) -> str:
    return " ".join(line.casefold().replace("ё", "е").split())


def move_format_before_closing(text: str, prefixes: Sequence[str], salary_patterns: Sequence[str] = ()) -> str:
    """Хвостовые строки формата/локации (и зарплаты) переносит перед закрытием. Порядок блока: з/п, затем формат/локация.

    `prefixes` — начала строк формата (без учёта регистра и «ё»); `salary_patterns` — regex строки зарплаты (только при
    включённом флаге з/п). Закрытие = последняя строка перед этим хвостом. Хвоста нет, закрытия нет (хвост — всё письмо
    или единственная строка до него) — текст возвращается как есть."""
    wanted = [_norm(p) for p in prefixes if p and p.strip()]
    if not text or not wanted:
        return text
    salary = [re.compile(p, re.IGNORECASE) for p in salary_patterns]
    lines = text.rstrip().split("\n")
    end = len(lines)
    format_lines: list[str] = []
    salary_lines: list[str] = []
    while end > 0:
        line = lines[end - 1].strip()
        if not line:
            end -= 1
        elif any(_norm(line).startswith(p) for p in wanted):
            format_lines.insert(0, line)
            end -= 1
        elif any(r.search(line) for r in salary):
            salary_lines.insert(0, line)
            end -= 1
        else:
            break
    if not format_lines or end <= 1:
        return text
    closing = lines[end - 1].strip()
    head = "\n".join(lines[:end - 1]).rstrip("\n")
    tail = "\n".join(salary_lines + format_lines)
    return head + "\n\n" + tail + "\n\n" + closing
