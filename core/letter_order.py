"""Строки формата/локации в письме (#254, #255): порядок концовки и повтор в теле.

Чистый домен: без I/O и нейросети. Строки «Рассматриваю удалённую работу.» / «Нахожусь в <город>» требует правило промпта
(`core/text_gen._format_location_rule`). Здесь: (1) код ставит эти строки (и строку з/п) перед финальным призывом, если
нейросеть поставила их после; (2) код находит в ТЕЛЕ письма повтор того же формата/города («готов работать удалённо из
Еревана») — это проблема стиля. Строки формата узнаются по форме, которую передаёт вызывающий (из констант правила), литералов здесь нет.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NamedTuple

_ENDINGS = r"(?:а|я|у|ю|е|ы|и|ой|ей|ом|ём|ою|ею|ов|ам|ах|ами)?"


class FormatSpec(NamedTuple):
    """Что требует правило строки формата/локации: формы целых строк, маркеры удалённого формата, город (пусто — не проверяется)."""
    line_patterns: tuple[str, ...] = ()
    remote_markers: tuple[str, ...] = ()
    city: str = ""


def _norm(line: str) -> str:
    return " ".join(line.casefold().replace("ё", "е").split())


def city_pattern(city: str) -> str:
    """Regex названия города по границе слова с падежными окончаниями (Ереван → Ереване, Москва → Москве, Рига → Риге).

    Кириллическое название: основа без последней гласной/«ь»/«й» (если осталось ≥3 букв) + падежные окончания; латиница —
    слово целиком. Пустой город → пустая строка (ничего не матчится)."""
    name = _norm((city or "").split(",", 1)[0].strip())
    if not name:
        return ""
    cyrillic = bool(re.search(r"[а-я]$", name))
    last = ""
    if cyrillic and name[-1] in "аяеоуыиьюй" and len(name) > 3:
        name, last = name[:-1], name[-1]       # основа; сама буква — для именительного («Тверь», «Токио»)
    body = r"\s+".join(re.escape(word) for word in name.split()).replace("е", "[её]")
    tail = (_ENDINGS[:-2] + "|" + last + ")?") if cyrillic and last else (_ENDINGS if cyrillic else "")
    return r"(?<!\w)" + body + tail + r"(?!\w)"


def format_line_patterns(remote_lines: Sequence[str], city: str, location_prefix: str) -> tuple[str, ...]:
    """Формы целых строк формата/локации (по нормализованной строке; точка/«!» в конце необязательны).

    `remote_lines` — строки «Рассматриваю удалённую…» из правила (пусто, если формат не требуется); `location_prefix` —
    начало строки локации («Нахожусь в»), `city` — город профиля (падеж любой, после — до двух слов через запятую:
    «Нахожусь в Ереване, Армения»). «Нахожусь в поиске…» этим формам не равна."""
    patterns = [re.escape(_norm(line).rstrip(".!")) + r"[.!]?" for line in remote_lines if line.strip()]
    pattern = city_pattern(city)
    if pattern and location_prefix.strip():
        patterns.append(re.escape(_norm(location_prefix)) + r"\s+" + pattern + r"(?:,\s*[^\W\d_]+(?:\s+[^\W\d_]+)?)?[.!]?")
    return tuple(patterns)


def _fold(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def _is_format_line(line: str, line_patterns: Sequence[str]) -> bool:
    """Строка целиком (до точки/«!») совпала с одной из форм строк формата/локации."""
    value = _norm(line)
    return any(re.fullmatch(p, value) for p in line_patterns)


def _digits(text: str) -> str:
    return re.sub(r"(?<=\d)[\s.,]+(?=\d)", "", text)


def _is_salary_line(line: str, markers: Sequence[re.Pattern[str]], amount: str) -> bool:
    """Строка з/п — по её форме из правила: маркер з/п И сумма ожиданий из профиля (строка без неё — не строка з/п,
    например финал «Если вас устроит з/п, созвонимся»). Без суммы в ожиданиях строка з/п не узнаётся."""
    numbers = re.findall(r"\d+", _digits(amount))
    if not numbers or not any(r.search(line) for r in markers):
        return False
    squeezed = _digits(line)
    return all(number in squeezed for number in numbers)


def move_format_before_closing(text: str, line_patterns: Sequence[str], salary_patterns: Sequence[str] = (),
                               salary_amount: str = "") -> str:
    """Хвостовые строки формата/локации (и зарплаты) переносит перед закрытием. Порядок блока: з/п, затем формат/локация.

    `line_patterns` — regex целой строки формата/локации (по нормализованной строке: без регистра, «ё»→«е»; конечная точка
    — часть regex); «Нахожусь в поиске…» им не равна. `salary_patterns` + `salary_amount` — строка з/п (только при
    включённом флаге з/п): маркер И сумма ожиданий. Закрытие = последняя строка перед хвостом. Хвоста нет, закрытия нет
    (хвост — всё письмо или единственная строка до него) — текст возвращается как есть."""
    patterns = [p for p in line_patterns if p]
    if not text or not patterns:
        return text
    markers = [_fold(p) for p in salary_patterns]
    lines = text.rstrip().split("\n")
    end = len(lines)
    format_lines: list[str] = []
    salary_lines: list[str] = []
    while end > 0:
        line = lines[end - 1].strip()
        if not line:
            end -= 1
        elif _is_format_line(line, patterns):
            format_lines.insert(0, line)
            end -= 1
        elif _is_salary_line(line, markers, salary_amount):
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


def format_repeats(text: str, spec: FormatSpec) -> list[str]:
    """Повтор формата/города в ТЕЛЕ письма (вне отдельных строк формата): найденные фрагменты, пусто = чисто.

    `spec.remote_markers` — regex маркеров удалённого формата (из конфига; пусто — формат не проверяется), `spec.city` —
    город из профиля (падежи — `city_pattern`). Отдельные строки формата/локации (`spec.line_patterns`) не считаются.
    Вопрос о релокации/офисе сюда не попадает: проверку включает вызывающий только при активной строке формата."""
    patterns = [p for p in spec.line_patterns if p]
    body = "\n".join(line for line in text.split("\n") if not _is_format_line(line, patterns))
    checks = [_fold(m) for m in spec.remote_markers if m]
    pattern = city_pattern(spec.city)
    if pattern:
        checks.append(_fold(pattern))
    found: list[str] = []
    for check in checks:
        for match in check.finditer(body):
            if match.group().strip() and match.group() not in found:
                found.append(match.group())
    return found


def repeats_instruction(found: Sequence[str]) -> str:
    """Подсказка для повтора: формат работы/город уже стоят отдельной строкой — из тела убрать."""
    return ("В теле письма упомянуты формат работы или город кандидата (" + ", ".join(f"«{f}»" for f in found)
            + "): они уже стоят отдельной строкой, повторять их нельзя — убери эти упоминания из остального текста.")
