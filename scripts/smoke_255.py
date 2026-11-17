"""Смоук #255: формат/город не повторяются в теле письма; письмо не начинается со слабости.

Только чтение: профиль и вакансии — встроенные примеры (боевая БД, профили и реальные вакансии не трогаются), отправок нет.
Офлайн (всегда): промпты HH-сопроводительного и TG-сообщения несут правило «не начинай с того, чего нет» и запрет повтора
формата/города; страховка находит повтор в теле и не считает отдельные строки формата/локации.
Живая часть (только при `JOBBOT_SMOKE_LLM=1`, платные вызовы нейросети установки): 2 RU-вакансии с удалёнкой (HH + TG) →
в теле нет повтора формата/города, начало не с оговорки о нехватке; письма печатаются в отчёте целиком (для глаз).
Подключение — `scripts/smoke_live_checks.py` (раздел «#255»).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#255"
VACANCY_HH = ("Ищем рекрутёра в финтех-компанию. Удалённая работа.\n\nОбязанности:\n- Закрывать технические вакансии под ключ\n"
              "- Выстраивать процесс найма вместе с нанимающими менеджерами\n\nТребования:\n- Опыт технического рекрутинга от 2 лет\n"
              "- Высшее техническое образование (желательно)")
VACANCY_TG = ("#вакансия #удалённо\nКрипто-биржа ищет Talent Acquisition Partner (удалённая работа).\nНужно: полный цикл найма "
              "инженеров и продакт-менеджеров, знание рынка IT-специалистов. Техническое образование — плюс.\nПисать в личные сообщения.")
# оговорка о нехватке в начале: «…у меня не …, но…», «у меня нет …»
WEAK_START = re.compile(r"\bу\s+меня\s+нет\b|\bне\s+\w+(?:ое|ая|ий|ый|ые)\b[^.!?\n]{0,60},\s*но\b", re.IGNORECASE)


def sample_profile():
    from core.config import Profile
    return Profile(
        name="Тест", headline="Рекрутёр", location="Ереван", scoring={"format_preference": ["remote_only"]},
        target_roles=["Recruiter", "Talent Acquisition"],
        summary="Рекрутёр в финтехе и крипто, 5 лет в найме технических специалистов и руководителей.",
        metrics=["Закрыл 14 из 15 мандатов на C-level за два года", "Средний срок закрытия технической вакансии сократил до 31 дня"],
        languages=["Русский - родной", "English - B2"],
        experience=[{"company": "Необанк", "role": "Рекрутёр", "period": "2021-2024",
                     "achievements": ["Нанял 38 инженеров в команду из 9 человек"]}])


def _prompt(method, vacancy, profile):
    from core.config import Config
    from core.text_gen import TextGen
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "model"
    gen.fallback = None
    gen._call = Mock(return_value="Hello")
    gen._voice = lambda: {}
    cfg = Config()
    cfg.letters.fact_check = False
    if method == "outreach":
        gen.outreach_draft(vacancy, profile, doubts=[], cfg=cfg)
    else:
        gen.cover_letter(vacancy, profile, cfg=cfg)
    return gen._call.call_args.args[1]


def _first_sentence(letter: str) -> str:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", letter) if p.strip()]
    body = paragraphs[1] if len(paragraphs) > 1 else (paragraphs[0] if paragraphs else "")
    return re.split(r"(?<=[.!?])\s", body, maxsplit=1)[0]


def check_255(install) -> list:
    from core.letter_order import format_repeats
    from core.text_gen import STRONG_START_RULE, _format_spec
    from scripts import smoke_live_checks as s
    profile = sample_profile()
    results = []
    for method, name, vacancy in (("cover_letter", "HH-сопроводительное", VACANCY_HH), ("outreach", "TG-сообщение", VACANCY_TG)):
        prompt = _prompt(method, vacancy, profile)
        ok = STRONG_START_RULE[True] in prompt and "не упоминай формат работы и город кандидата" in prompt
        results.append((s.ok if ok else s.fail)(SECTION, f"промпт {name}: правило старта и запрет повтора формата/города (офлайн)",
                                                "ок" if ok else "правил нет"))
    from core.config import Config
    spec = _format_spec(profile, VACANCY_HH, Config(), russian=True)
    letter = ("Здравствуйте!\n\nНанимал инженеров для финтеха.\n\nРассматриваю удалённую работу.\nНахожусь в Ереване.\n\nАктуально?")
    guard_ok = (format_repeats(letter, spec) == []
                and format_repeats(letter.replace("Нанимал инженеров", "Готов работать удалённо из Еревана, нанимал инженеров"), spec) != [])
    results.append((s.ok if guard_ok else s.fail)(SECTION, "страховка: повтор в теле находит, отдельные строки формата нет (офлайн)",
                                                  "ок" if guard_ok else "страховка неверна"))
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
    spec = _format_spec(profile, VACANCY_HH, install.cfg, russian=True)
    for name, vacancy, call in (
            ("HH-сопроводительное", VACANCY_HH, lambda v: gen.cover_letter(v, profile, cfg=install.cfg)),
            ("TG-сообщение", VACANCY_TG, lambda v: gen.outreach_draft(v, profile, doubts=[], cfg=install.cfg).text)):
        try:
            letter = call(vacancy)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            results.append(s.fail(SECTION, name, f"{type(exc).__name__}: {exc}"))
            continue
        repeats = format_repeats(letter, spec)
        weak = WEAK_START.search(_first_sentence(letter))
        problems = ([f"повтор формата/города в теле: {repeats}"] if repeats else []) + (["начало с оговорки о нехватке"] if weak else [])
        results.append((s.fail if problems else s.ok)(SECTION, name, ("; ".join(problems) or "повтора нет, начало не со слабости") + f"\n{letter}"))
    return results
