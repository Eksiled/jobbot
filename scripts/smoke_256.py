"""Смоук #256: режим писем «рассказ» / «цифры».

Только чтение: профиль и вакансии — встроенные примеры (боевая БД, профили и реальные вакансии не трогаются), отправок нет.
Офлайн (всегда): промпт «рассказа» без правила про метрики и с правилом рассказа, промпт «цифр» — как раньше (оба письма:
HH-сопроводительное и TG-сообщение); страховка кода находит число профиля в письме и не считает числа вакансии.
Живая часть (только при `JOBBOT_SMOKE_LLM=1`, платные вызовы нейросети установки): 2 вакансии × 2 режима → в «рассказе» в письме
нет чисел-метрик профиля; письма печатаются в отчёте целиком (в «цифрах» — как есть, для сравнения).
Подключение — `scripts/smoke_live_checks.py` (раздел «#256»).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#256"
VACANCIES = (
    ("RU: рекрутёр в финтех", "Ищем рекрутёра в финтех-компанию. Удалённая работа.\n\nОбязанности:\n- Закрывать технические вакансии "
     "под ключ, вести поиск и интервью\n- Выстраивать процесс найма вместе с нанимающими менеджерами\n\nТребования:\n"
     "- Опыт технического рекрутинга от 2 лет\n- Умение работать с большим потоком вакансий\n\nМы финтех-стартап, команда 40 человек."),
    ("EN: talent acquisition partner", "We are hiring a Talent Acquisition Partner for a crypto exchange. Fully remote.\n\n"
     "You will:\n- Own full-cycle hiring for engineering and product roles\n- Build sourcing channels for senior candidates\n\n"
     "You have:\n- 3+ years of full-cycle recruiting\n- Experience hiring for fast-growing tech teams"),
)


def sample_profile():
    from core.config import Profile
    return Profile(
        name="Тест", headline="Рекрутёр", location="Ереван", target_roles=["Recruiter", "Talent Acquisition"],
        summary="Рекрутёр в финтехе и крипто, 5 лет в найме технических специалистов и руководителей.",
        metrics=["Закрыл 14 из 15 мандатов на C-level за два года", "Средний срок закрытия технической вакансии сократил до 31 дня",
                 "Выстроил воронку: 120 интервью в квартал, 86% принятых офферов"],
        languages=["Русский - родной", "English - B2"],
        experience=[{"company": "Необанк", "role": "Рекрутёр", "period": "2021-2024",
                     "achievements": ["Нанял 38 инженеров в команду из 9 человек", "Ввёл скоринг резюме, отсев вырос на 27%"]}])


def _prompt(method, vacancy, voice, profile):
    from core.config import Config
    from core.text_gen import TextGen
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "model"
    gen.fallback = None
    gen._call = Mock(return_value="Hello")
    gen._voice = lambda: voice
    cfg = Config()
    cfg.letters.fact_check = False                 # офлайн-промпт: без второго вызова проверки фактов и без шумных WARN
    if method == "outreach":
        gen.outreach_draft(vacancy, profile, doubts=[], cfg=cfg)      # doubts заданы — recruiter_doubts не зовётся
    else:
        gen.cover_letter(vacancy, profile, cfg=cfg)
    return gen._call.call_args.args[1]


def check_256(install) -> list:
    from core.letter_numbers import leaked_numbers
    from core.text_gen import (
        _STYLE_METRICS_RULE,
        AXES_NUMBERS_NOTE,
        STORY_METRICS_RULE,
        TextGen,
        render_profile_for_letter,
    )
    from scripts import smoke_live_checks as s
    profile = sample_profile()
    results = []
    for method, name in (("cover_letter", "HH-сопроводительное"), ("outreach", "TG-сообщение")):
        for label, vacancy in VACANCIES:
            russian = vacancy.startswith("Ищем")
            story = _prompt(method, vacancy, {}, profile)
            numbers = _prompt(method, vacancy, {"numbers_mode": "numbers"}, profile)
            story_ok = (_STYLE_METRICS_RULE not in story and STORY_METRICS_RULE[russian] in story
                        and AXES_NUMBERS_NOTE[(russian, True)] in story and AXES_NUMBERS_NOTE[(russian, False)] not in story)
            numbers_ok = (_STYLE_METRICS_RULE in numbers and STORY_METRICS_RULE[russian] not in numbers
                          and AXES_NUMBERS_NOTE[(russian, False)] in numbers)
            results.append((s.ok if story_ok and numbers_ok else s.fail)(
                SECTION, f"промпт {name}, {label}: «рассказ» без правила про метрики, «цифры» как раньше (офлайн)",
                "ок" if story_ok and numbers_ok else f"рассказ={story_ok} цифры={numbers_ok}"))
    profile_text = render_profile_for_letter(profile)
    forbidden = TextGen._forbidden_numbers("story", profile, profile_text, VACANCIES[0][1], "", [])
    guard_ok = (leaked_numbers("Закрыл 14 из 15 мандатов.", forbidden) == ["14", "15"]
                and leaked_numbers("Приняли 86 %, то есть 86 процентов офферов.", forbidden) == ["86"]
                and leaked_numbers("Работаю с потоком вакансий, команда 40 человек, опыт 5 лет.", forbidden) == []
                and TextGen._forbidden_numbers("numbers", profile, profile_text, "", "", []) == frozenset())
    results.append((s.ok if guard_ok else s.fail)(SECTION, "страховка: число профиля находит, числа вакансии и сроки нет (офлайн)",
                                                  "ок" if guard_ok else f"набор: {sorted(forbidden)}"))
    if install is None:
        results.append(s.skip(SECTION, "живая проверка", "конфиг установки не загрузился"))
        return results
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        results.append(s.skip(SECTION, "живая проверка", "нейросеть не настроена"))
        return results
    for label, vacancy in VACANCIES:
        for mode in ("story", "numbers"):
            gen._voice = lambda mode=mode: {"numbers_mode": mode}
            what = f"{label}, режим «{'рассказ' if mode == 'story' else 'цифры'}»"
            try:
                letter = gen.cover_letter(vacancy, profile, cfg=install.cfg)
            except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
                results.append(s.fail(SECTION, what, f"{type(exc).__name__}: {exc}"))
                continue
            leaked = leaked_numbers(letter, TextGen._forbidden_numbers("story", profile, render_profile_for_letter(profile), vacancy, "", []))
            if mode == "story":
                verdict = s.ok if not leaked else s.fail
                results.append(verdict(SECTION, what, f"{'чисел-метрик профиля нет' if not leaked else f'в письме числа профиля {leaked}'}\n{letter}"))
            else:
                results.append(s.ok(SECTION, what, f"для сравнения (числа профиля в письме: {leaked or 'нет'})\n{letter}"))
    return results


# ------------------------------------------ реальный профиль, черновики и журнал (чтение) ------------------------------------------

ASKS_YEARS = ("Ищем рекрутёра на удалёнку. Обязанности: закрывать технические вакансии под ключ.\n"
              "Для отклика обязательно напишите, сколько лет вы работаете в рекрутинге: этот срок для нас ключевой.")
_WORDS = {"1": "один", "2": "два", "3": "три", "4": "четыре", "5": "пять", "6": "шесть", "7": "семь", "8": "восемь",
          "9": "девять", "10": "десять", "11": "одиннадцать", "12": "двенадцать"}
_YEARS_IN_PROFILE = re.compile(r"(\d{1,2})\+?\s*(?:лет|года|год|years?)\b", re.IGNORECASE)


class _KvDb:
    """Только чтение `kv` боевой БД (`mode=ro`): `person_voice.load` берёт запись голоса через `get_meta`."""

    def __init__(self, conn):
        self.conn = conn

    def get_meta(self, key):
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None


def _ro_voice(install) -> dict:
    """Запись голоса установки из БД (`mode=ro`); нет БД/записи — пусто."""
    import sqlite3

    from core import person_voice
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            return person_voice.load(_KvDb(conn))
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def _real_voice_and_drafts(install, since: str) -> tuple[dict, list[dict], str]:
    """(голос из БД, черновики после `since` с профилем письма, пометка — почему пусто). БД `mode=ro`."""
    import sqlite3

    from core import person_voice
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return {}, [], "базы нет — бот ещё не запускался"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            voice = person_voice.load(_KvDb(conn))
            rows = []
            for table, kind in (("hh_applications", "HH"), ("tg_vacancies", "TG")):
                rows += [{**dict(r), "kind": kind} for r in conn.execute(
                    f"SELECT id, created_at, letter_profile, bot_draft FROM {table} WHERE bot_draft<>'' AND created_at>? "
                    "AND letter_profile IS NOT NULL AND letter_profile<>'' ORDER BY created_at", (since,))]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {}, [], f"БД не прочитана ({type(exc).__name__})"
    return voice, rows, ""


def check_256_real(install) -> list:
    """Реальные профиль/черновики/журнал установки (только чтение). Офлайн: страховка кода на РЕАЛЬНОМ профиле (числа CV находит,
    чужие числа нет); черновики после рестарта в «рассказе» — без чисел профиля; журнал — частота «числа профиля» в сутки.
    Живая часть (`JOBBOT_SMOKE_LLM=1`, 1–2 вызова): вакансия прямо спрашивает срок опыта → в «рассказе» письмо отвечает числом."""
    from core import person_voice
    from core.letter_numbers import leaked_numbers
    from core.text_gen import TextGen, _format_location_lines, render_profile_for_letter
    from scripts import smoke_live_checks as s
    from scripts.smoke_254 import log_counts, restart_info, split_contacts
    if install is None:
        return [s.skip(SECTION, "реальный профиль", "конфиг установки не загрузился")]
    if not install.profiles:
        return [s.skip(SECTION, "реальный профиль", "нет профилей")]
    results = []
    for key, profile in install.profiles.items():
        text = render_profile_for_letter(profile)
        forbidden = TextGen._forbidden_numbers("story", profile, text, "", "", [])
        if not forbidden:
            results.append(s.skip(SECTION, f"страховка на реальном профиле «{key}»", "в профиле нет чисел-метрик"))
            continue
        probe = max(forbidden, key=lambda n: (len(n), n))
        found = leaked_numbers(f"Закрыл вакансии, результат {probe} за период. Работаю с потоком вакансий.", forbidden)
        clean = leaked_numbers("Работаю с потоком вакансий и руководителями, подбираю людей под задачу.", forbidden)
        good = found == [probe] and clean == []
        results.append((s.ok if good else s.fail)(SECTION, f"страховка на реальном профиле «{key}» (офлайн)",
                                                  f"чисел-метрик {len(forbidden)}; находит «{probe}», чистое письмо не трогает" if good
                                                  else f"найдено {found}, на чистом {clean}"))
    log_path = Path(install.root) / "data" / "jobbot.log"
    since = ""
    if log_path.is_file():
        text_log = log_path.read_text(encoding="utf-8", errors="replace")
        lines, since = restart_info(text_log)
        if lines:
            counts = log_counts(lines)
            hours = _hours(lines)
            per_day = f"{counts['numbers'] * 24 / hours:.1f}" if hours >= 1 else "—"
            detail = (f"с {lines[0][:19]} ({hours:.1f} ч): «проблемы стиля … числа профиля» {counts['numbers']} "
                      f"(всех «проблемы стиля» {counts['style']}); в пересчёте на сутки {per_day}")
            if hours < 6:
                results.append(s.skip(SECTION, "журнал: «числа профиля» в сутки", detail + " — наблюдений мало, перепрогон через сутки"))
            else:
                results.append(s.ok(SECTION, "журнал: «числа профиля» в сутки", detail))
        else:
            results.append(s.skip(SECTION, "журнал: «числа профиля» в сутки", "в логе нет строки старта процесса «LLM: …»"))
    else:
        results.append(s.skip(SECTION, "журнал: «числа профиля» в сутки", "лога нет"))
    voice, rows, note = _real_voice_and_drafts(install, since) if since else ({}, [], "нет момента рестарта")
    if not rows:
        results.append(s.skip(SECTION, "черновики после рестарта: без чисел профиля в «рассказе»", note or "после рестарта писем ещё нет — перепрогон после первых писем"))
    elif person_voice.numbers_mode(voice) != person_voice.MODE_STORY:
        results.append(s.skip(SECTION, "черновики после рестарта: без чисел профиля в «рассказе»", "в записи голоса стоит «цифры»"))
    else:
        bad = []
        for r in rows:
            profile = install.profiles.get(r["letter_profile"])
            if profile is None:
                continue
            letter = split_contacts(r["bot_draft"])
            forbidden = TextGen._forbidden_numbers("story", profile, render_profile_for_letter(profile), "", "", _format_location_lines(profile, letter))
            leaked = leaked_numbers(letter, forbidden)
            if leaked:
                bad.append(f"{r['kind']} #{r['id']}: {leaked}")
        results.append(s.fail(SECTION, "черновики после рестарта: без чисел профиля в «рассказе»",
                              "числа профиля (возможно, числа вакансии — её текст в БД HH не хранится): " + "; ".join(bad)) if bad
                       else s.ok(SECTION, "черновики после рестарта: без чисел профиля в «рассказе»", f"писем {len(rows)}, чисел профиля в них нет"))
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        return results + [s.skip(SECTION, "вакансия спрашивает срок опыта", "нейросеть не настроена")]
    profile = next((p for p in install.profiles.values() if _YEARS_IN_PROFILE.search(render_profile_for_letter(p))), None)
    if profile is None:
        return results + [s.skip(SECTION, "вакансия спрашивает срок опыта", "в профилях установки нет срока опыта числом («N лет»)")]
    years = {m.group(1) for m in _YEARS_IN_PROFILE.finditer(render_profile_for_letter(profile))}
    cfg = install.cfg.model_copy(deep=True)      # конфиг ЭТОЙ установки
    cfg.letters.fact_check = False      # смоук про число в ответе: второй вызов проверки фактов не нужен
    real_voice = _ro_voice(install)      # реальный голос владельца (манера + подтверждённые правила): ответ на вопрос не должен пропасть (#190 «1в»)
    gen._voice = lambda: {**real_voice, "numbers_mode": "story"}
    try:
        letter = gen.cover_letter(ASKS_YEARS, profile, cfg=cfg)
    except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
        return results + [s.fail(SECTION, "вакансия спрашивает срок опыта", f"{type(exc).__name__}: {exc}")]
    answered = any(re.search(rf"(?<!\w){y}\+?\s*(?:лет|года|год)\b|(?<!\w)(?:{_WORDS.get(y, '(?!)')})\s+(?:лет|года|год)\b", letter, re.IGNORECASE)
                   for y in years)      # ответ числом: цифрами или словом («6 лет» / «шесть лет»)
    results.append((s.ok if answered else s.fail)(SECTION, "вакансия спрашивает срок опыта: в «рассказе» письмо отвечает числом (живая)",
                                                  f"сроки в профиле {sorted(years)}; голос: {'манера' if real_voice.get('manner') else 'без манеры'} + правил {len(real_voice.get('voice_rules') or [])}; "
                                                  + ("ответ числом есть" if answered else "ответа числом нет") + f"\n{letter}"))
    return results


def _hours(lines: list[str]) -> float:
    """Часов от строки старта до последней датированной строки журнала."""
    from datetime import datetime

    def stamp(line: str):
        try:
            return datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    first = stamp(lines[0])
    last = next((m for m in map(stamp, reversed(lines)) if m is not None), None)
    return (last - first).total_seconds() / 3600 if first and last else 0.0
