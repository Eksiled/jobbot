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
        COVER_PICK_RULE,
        OUTREACH_FACTS_RULE,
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
                        and COVER_PICK_RULE not in story and OUTREACH_FACTS_RULE not in story)
            numbers_ok = (_STYLE_METRICS_RULE in numbers and STORY_METRICS_RULE[russian] not in numbers)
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
