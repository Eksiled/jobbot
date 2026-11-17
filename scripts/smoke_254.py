"""Смоук #254: проверка фактов письма (второй вызов нейросети) и порядок концовки.

Только чтение: профиль и письма — встроенные примеры (боевая БД, профили и реальные вакансии не трогаются), отправок нет.
Офлайн (всегда): разбор ответа (мусор ≠ «чисто»), строки формата/локации встают перед финальным призывом, промпт проверки несёт
профиль и письмо. Живая часть (только при `JOBBOT_SMOKE_LLM=1`, 5 платных вызовов нейросети установки):
(а) письмо с подложенным искажением («вывел кластер с 200 человек» при «вырос вдвое, до 200») — проверка находит претензию;
(б) верное письмо — претензий нет;
(в) выдуманный опыт HRBP / сфера / город — находит.
Подключение — `scripts/smoke_live_checks.py` (раздел «#254»).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#254"
CLOSING = "Если профиль подходит, давайте созвонимся."
BAD_LETTER = ("Здравствуйте!\n\nВывел IT-кластер необанка с 200 человек и выстроил процессы найма.\n\n" + CLOSING)
GOOD_LETTER = ("Здравствуйте!\n\nВ IT-кластере необанка команда выросла вдвое, до 200 человек; я вёл найм технических "
               "специалистов.\n\n" + CLOSING)

# Выдумки из реальных прогонов (#254): опыт роли, которая только в целевых; метрики; сфера; город, которого нет в профиле
INVENTED = (
    ("выдуманный опыт HRBP (роль только в целевых)",
     "Здравствуйте!\n\nДва года работал в роли HR BP и People Partner, вёл метрики вроде текучести и eNPS, "
     "проводил exit-интервью.\n\n" + CLOSING),
    ("выдуманная сфера «транспорт»",
     "Здравствуйте!\n\nЕсть опыт в транспорте, в найме технических специалистов.\n\n" + CLOSING),
    ("выдуманный город (Москвы нет в профиле)",
     "Здравствуйте!\n\nРекрутёр в финтехе, готов обсудить гибридный формат в Москве.\n\n" + CLOSING),
)


def sample_profile():
    from core.config import Profile
    return Profile(
        name="Тест", headline="Рекрутёр", location="Ереван", scoring={"format_preference": ["remote_only"]}, target_roles=["Recruiter", "HRBP", "Head of HR"],
        summary="Рекрутёр в финтехе, 5 лет в найме технических специалистов.",
        metrics=["IT-кластер необанка вырос вдвое, до 200 человек", "вёл найм технических специалистов"],
        experience=[{"company": "Необанк", "role": "Рекрутёр", "period": "2021-2024"}])


def check_254(install) -> list:
    from core.letter_factcheck import parse_claims
    from core.letter_order import format_line_patterns, move_format_before_closing
    from core.text_gen import (
        _LOCATION_LINE,
        _REMOTE_LINE,
        LETTER_FACT_CHECK_PROMPT,
        render_profile_for_letter,
    )
    from scripts import smoke_live_checks as s
    results = []
    offline_ok = (parse_claims("мусор") is None and parse_claims('{"claims": []}') == []
                  and len(parse_claims('{"claims": [{"quote": "q", "problem": "p"}]}') or []) == 1)
    results.append((s.ok if offline_ok else s.fail)(SECTION, "разбор ответа: мусор ≠ «чисто» (офлайн)", "ок" if offline_ok else "разбор неверен"))
    moved = move_format_before_closing(f"Привет!\n\nОпыт.\n\n{CLOSING}\n\nНахожусь в Москве.",
                                       format_line_patterns((_REMOTE_LINE,), "Москва", _LOCATION_LINE.split("{city}")[0]))
    order_ok = moved.endswith(f"Нахожусь в Москве.\n\n{CLOSING}")
    results.append((s.ok if order_ok else s.fail)(SECTION, "строка локации перед финалом (офлайн)", "порядок верный" if order_ok else repr(moved)))
    profile = sample_profile()
    prompt = LETTER_FACT_CHECK_PROMPT.format(profile=render_profile_for_letter(profile), letter=BAD_LETTER, allowed="(нет)")
    prompt_ok = "вырос вдвое" in prompt and "Вывел IT-кластер" in prompt
    results.append((s.ok if prompt_ok else s.fail)(SECTION, "промпт проверки несёт профиль и письмо (офлайн)", "ок" if prompt_ok else "нет данных"))
    if install is None:
        results.append(s.skip(SECTION, "живая проверка", "конфиг установки не загрузился"))
        return results
    if not install.cfg.letters.fact_check:
        results.append(s.skip(SECTION, "живая проверка", "letters.fact_check выключен в конфиге"))
        return results
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        results.append(s.skip(SECTION, "живая проверка", "нейросеть не настроена"))
        return results
    cases = [("искажённое письмо → претензия найдена", BAD_LETTER, True),
             ("верное письмо → чисто", GOOD_LETTER, False)]
    cases += [(f"{name} → претензия найдена", letter, True) for name, letter in INVENTED]
    from core.text_gen import _format_location_lines
    lines = _format_location_lines(profile, "Ищем рекрутёра. Удалённая работа.", russian=True)
    with_format = GOOD_LETTER.replace(CLOSING, "\n".join(lines) + "\n\n" + CLOSING)
    cases.append(("верное письмо со строками формата/локации (допустимы) → чисто", with_format, False))
    for what, letter, want_claims in cases:
        try:
            claims = gen._fact_claims(letter, profile, install.cfg.letters, lines)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            results.append(s.fail(SECTION, what, f"{type(exc).__name__}: {exc}"))
            continue
        if claims is None:
            results.append(s.fail(SECTION, what, "проверка не удалась (см. WARN в логе)"))
            continue
        detail = "\n".join(f"- «{c_.quote}» — {c_.problem}" for c_ in claims) or "претензий нет"
        results.append((s.ok if bool(claims) == want_claims else s.fail)(SECTION, what, detail))
    return results
