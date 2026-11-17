"""Смоук #260 (B101): строку з/п в письме ставит код — сумма из профиля, язык итогового письма, второй з/п от модели нет.

Только чтение: боевая БД — `mode=ro` (голос), отправок нет.
Офлайн (всегда): строка з/п RU/EN; строка з/п модели с чужой суммой вырезается; сумма внутри длинной фразы помечается;
закрытие «Если вас устроит з/п» не трогается; порядок вставки (з/п → формат → закрытие) — на синтетике.
Живая часть (только при `JOBBOT_SMOKE_LLM=1`, платные вызовы нейросети установки, ≤ 20 — счётчик на `_call`): 12 вакансий из кэша
`docs/letters-eval-17nov-legacy-applied.md` (`scripts/legacy_letters_eval.parse_cache`; HH → `cover_letter`, TG → `outreach_draft`), профиль и
голос (`person_voice`) установки, флаг з/п включён на копии профиля. В каждом письме: сумма з/п = ожидание профиля (`_salary_line_amount`
на языке итогового письма), язык строки = язык письма, строка з/п одна, порядок концовки (з/п до строк формата/города), строки модели целы (код вырезал только з/п). Письма и «з/п: ожидание профиля X / в письме Y» — в
`docs/letters-eval-17nov-b101-run.md` (локальный файл, вне git; путь — `JOBBOT_SMOKE_B101_REPORT`, по умолчанию в `docs/` установки).
Подключение — `scripts/smoke_live_checks.py` (раздел «#260»).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#260"
CACHE = Path("docs") / "letters-eval-17nov-legacy-applied.md"
REPORT = Path("docs") / "letters-eval-17nov-b101-run.md"
MAX_LLM_CALLS = 20
_CYR = re.compile(r"[а-яё]", re.IGNORECASE)


def salary_lines(letter: str, markers) -> list[str]:
    """Строки з/п в письме — те, что код считает з/п (`strip_salary_lines`: слово про оплату + число или строка-голая-сумма) или з/п внутри длинной строки."""
    from core.letter_salary import strip_salary_lines
    found = []
    for line in letter.splitlines():
        cleaned, embedded = strip_salary_lines(line, markers)
        if line.strip() and (embedded or not cleaned.strip()):
            found.append(line.strip())
    return found


def _fold(text: str) -> str:
    """Для сравнения строк до/после обработки: без регистра, «ё»→«е», только буквы и цифры (типографика и пробелы не важны)."""
    return re.sub(r"[\W_]+", "", text.casefold().replace("ё", "е"))


def lost_lines(raw: str, final: str, markers) -> list[str]:
    """Строки ответа модели (кроме з/п и контактов), которых нет в итоговом письме: код вырезал лишнее."""
    from core.letter_salary import strip_salary_lines
    folded = _fold(final)
    lost = []
    for line in raw.splitlines():
        if not line.strip() or re.search(r"@|telegram|email", line, re.IGNORECASE) or not strip_salary_lines(line, markers)[0].strip():
            continue
        if _fold(line) not in folded:
            lost.append(line.strip())
    return lost


def order_issues(letter: str, salary: str, patterns) -> list[str]:
    """Порядок концовки: строка з/п стоит ДО строк формата/города (з/п → формат → город → финал); контакты-подпись не считаются."""
    from core.letter_order import _is_format_line
    body = [ln.strip() for ln in letter.splitlines() if ln.strip() and not re.match(r"(?i)\s*(telegram|email)\s*:", ln)]
    fmt = [i for i, ln in enumerate(body) if _is_format_line(ln, patterns)]
    at = next((i for i, ln in enumerate(body) if ln == salary), None)
    if at is None:
        return ["строки з/п нет в теле письма"]
    return [f"строка формата/города «{body[i]}» стоит выше строки з/п" for i in fmt if i < at]


def digits_of(text: str) -> str:
    """Число без разделителей: «150 000» → «150000»."""
    return "".join(re.findall(r"\d+", re.sub(r"(?<=\d)[\s.,](?=\d{3}\b)", "", text)))


def check_260(install) -> list:
    from core.config import LettersCfg
    from core.letter_order import format_line_patterns
    from core.letter_salary import insert_salary_line, salary_line, strip_salary_lines
    from scripts import smoke_live_checks as s
    markers = LettersCfg().salary_markers
    results = []
    ok_lines = (salary_line("от 150 000 ₽/мес", True) == "По з/п - рассматриваю от 150 000 ₽/мес."
                and salary_line("from 2000 USD/month", False) == "Salary expectations: from 2000 USD/month.")
    wrong = "Здравствуйте!\n\nРаботал шесть лет.\n\nПо з/п - рассматриваю от 200 000 ₽/мес.\n\nЕсли вас устроит з/п, созвонимся."
    cleaned, embedded = strip_salary_lines(wrong, markers)
    long = ("Работаю шесть лет в рекрутменте, веду полный цикл найма, и мои ожидания по з/п составляют от 200 000 рублей в месяц на руки.")
    _, emb_long = strip_salary_lines(f"Здравствуйте!\n\n{long}\n\nДавайте созвонимся.", markers)
    patterns = format_line_patterns(("Рассматриваю удалённую работу.",), "Ереван", "Нахожусь в ")
    placed = insert_salary_line("Здравствуйте!\n\nРаботал.\n\nРассматриваю удалённую работу.\nНахожусь в Ереване\n\nДавайте созвонимся.",
                                "Z.", patterns, before_closing=True)
    ok_strip = ("200 000" not in cleaned and "Если вас устроит з/п, созвонимся." in cleaned and not embedded and emb_long
                and placed.split("\n\n")[2].startswith("Z.\nРассматриваю удалённую") and placed.endswith("Давайте созвонимся."))
    results.append((s.ok if ok_lines and ok_strip else s.fail)(SECTION, "строка з/п кодом: язык, вырезание чужой суммы, порядок (офлайн)",
                                                               "ок" if ok_lines and ok_strip else f"строка={ok_lines} вырезание/порядок={ok_strip}"))
    if install is None:
        return results + [s.skip(SECTION, "живая проверка", "конфиг установки не загрузился")]
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    return results + _live(install, s, markers)


def _live(install, s, markers) -> list:
    from core import config as c
    from core.text_gen import _format_spec, _salary_line_amount, build_textgen, final_is_russian
    from scripts.legacy_letters_eval import parse_cache
    from scripts.smoke_256 import _ro_voice
    cache = Path(install.root) / CACHE
    if not cache.is_file():
        return [s.skip(SECTION, "живая проверка", f"нет кэша вакансий {CACHE.as_posix()}")]
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        return [s.skip(SECTION, "живая проверка", "нейросеть не настроена")]
    gen.fallback = None
    voice = _ro_voice(install)
    gen._voice = lambda: voice
    calls = {"n": 0}
    raw = {"last": ""}             # последний ответ модели (fact_check выключен — это и есть черновик, из которого сделано письмо)
    real_call = gen._call

    def counted(*a, **k):
        if calls["n"] >= MAX_LLM_CALLS:
            raise RuntimeError("смоук: лимит вызовов нейросети исчерпан")
        calls["n"] += 1
        raw["last"] = real_call(*a, **k)
        return raw["last"]
    gen._call = counted
    cfg = install.cfg.model_copy(deep=True)
    cfg.letters.fact_check = False
    out, report, problems = [], [], []
    done = 0
    for n, item in enumerate(parse_cache(cache)[:12], 1):
        base = install.profiles.get(item["profile"]) or next(iter(install.profiles.values()), None)
        if base is None:
            continue
        profile = base.model_copy(update={"letter_include_salary": True})     # смоук про з/п: флаг включён на копии
        try:
            if item["kind"] == "tg":
                letter = gen.outreach_draft(item["text"], profile, title=item["title"], doubts=[], cfg=cfg).text
            else:
                letter = gen.cover_letter(item["text"], profile, title=item["title"], cfg=cfg)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            out.append(s.fail(SECTION, f"{item['kind'].upper()} «{item['title']}»", f"{type(exc).__name__}: {exc}"))
            continue
        russian = final_is_russian(letter, True)
        expected = _salary_line_amount(profile, item["text"], "", russian)
        found = salary_lines(letter, markers)
        issues = []
        if not expected:
            if found:
                issues.append(f"вакансия называет з/п или ожидания нет, а строка з/п есть: {found}")
        else:
            if len(found) != 1:
                issues.append(f"строк з/п {len(found)}: {found}")
            elif digits_of(expected) not in digits_of(found[0]):
                issues.append(f"сумма в письме ≠ ожидание профиля («{found[0]}»)")
            elif (_CYR.search(found[0]) is not None) is not russian:
                issues.append("язык строки з/п ≠ языку письма")
            else:
                issues += order_issues(letter, found[0], _format_spec(profile, item["text"], cfg, russian=russian).line_patterns)
        issues += [f"из письма пропала строка модели «{ln}»" for ln in lost_lines(raw["last"], letter, markers)]
        done += 1
        problems += [f"{item['kind'].upper()} «{item['title']}»: {i}" for i in issues]
        out.append((s.fail if issues else s.ok)(SECTION, f"{item['kind'].upper()} «{item['title']}»",
                                                "; ".join(issues) or ("строка з/п = ожидание профиля" if expected else "строки з/п нет (вакансия называет её или ожидания нет)")))
        report += [f"## {n}. {item['kind'].upper()} · {item['title']}", "", f"*профиль: {item['profile']} · язык письма: {'ru' if russian else 'en'}*", "",
                   "```", letter, "```", "", f"**з/п: ожидание профиля «{expected or '— (строки нет)'}» / в письме «{'; '.join(found) or '—'}»**"
                   + ("" if not issues else " — ❌ " + "; ".join(issues)), ""]
    if not report:
        return out + [s.skip(SECTION, "живая проверка", "ни одного письма не получилось")]
    path = Path(os.environ.get("JOBBOT_SMOKE_B101_REPORT") or Path(install.root) / REPORT)
    try:
        path.write_text("# B101 (#260): строка з/п кодом — прогон 12 писем из кэша\n\nТолько чтение; флаг «з/п в письмах» включён на копии профиля; "
                        f"вызовов нейросети {calls['n']}.\n\n" + "\n".join(report), encoding="utf-8")
        where = f"отчёт: {path}"
    except OSError as exc:
        where = f"отчёт не записан ({type(exc).__name__})"
    out.append((s.fail if problems else s.ok)(SECTION, "12 писем из кэша: сумма з/п = ожидание профиля, язык строки = язык письма, второй з/п нет (живая)",
                                              f"писем {done}, вызовов {calls['n']}; {where}" + (("\n" + "\n".join(problems)) if problems else "")))
    return out
