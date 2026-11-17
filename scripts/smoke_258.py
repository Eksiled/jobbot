"""Смоук #258 (B100): имя кандидата не стоит в приветствии / первой фразе письма.

Только чтение: боевая БД — `mode=ro` (голос), отправок нет.
Офлайн (всегда): проверка кодом (`core/letter_name`) на синтетике — находит «Здравствуйте, <ФИО>, …», не трогает чистое начало,
слово целиком, не подстроку; блок профиля для письма без строки «Имя:», полный профиль её сохраняет.
Живая часть (только при `JOBBOT_SMOKE_LLM=1`, платные вызовы нейросети установки, ≤ 10): TG-сообщения (`outreach_draft`) на
вакансиях из кэша `docs/letters-eval-17nov-legacy-applied.md` (разбор — `scripts/legacy_letters_eval.parse_cache`), профиль и
голос (`person_voice`) установки → ни в одном сообщении имя кандидата не стоит в первых двух фразах. Кэша нет — ⏭.
Подключение — `scripts/smoke_live_checks.py` (раздел «#258»).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#258"
CACHE = Path("docs") / "letters-eval-17nov-legacy-applied.md"
MAX_LLM_CALLS = 10


def check_258(install) -> list:
    from core.config import Profile
    from core.letter_name import name_in_opening
    from core.text_gen import render_profile, render_profile_for_letter
    from scripts import smoke_live_checks as s
    results = []
    name = "Виктор Сафонов"
    bad = f"Здравствуйте, {name}, Recruitment Lead с шестью годами опыта.\n\nРаботал с крипто.\n\nРезюме во вложении."
    good = "Здравствуйте!\n\nRecruitment Lead с шестью годами опыта.\n\nРезюме во вложении."
    ok_code = (name_in_opening(bad, name) == ["виктор", "сафонов"] and name_in_opening(good, name) == []
               and name_in_opening("Здравствуйте! Рекомендация от Викторины.", name) == []
               and name_in_opening("Hello, Victor Safonov here.", "Victor Safonov") == ["victor", "safonov"]
               and name_in_opening(bad, "") == [])
    results.append((s.ok if ok_code else s.fail)(SECTION, "проверка кодом: имя в приветствии находит, чистое начало и подстроку нет (офлайн)",
                                                 "ок" if ok_code else "расхождение"))
    profile = Profile(name=name, headline="Recruitment Lead")
    ok_prompt = name not in render_profile_for_letter(profile) and name in render_profile(profile)
    results.append((s.ok if ok_prompt else s.fail)(SECTION, "блок профиля для письма без имени кандидата (офлайн)", "ок" if ok_prompt else "имя в блоке"))
    if install is None:
        return results + [s.skip(SECTION, "живая проверка", "конфиг установки не загрузился")]
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    from core import config as c
    from core.text_gen import build_textgen
    from scripts.legacy_letters_eval import parse_cache
    from scripts.smoke_256 import _ro_voice
    cache = Path(install.root) / CACHE
    if not cache.is_file():
        return results + [s.skip(SECTION, "живая проверка", f"нет кэша вакансий {CACHE.as_posix()}")]
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        return results + [s.skip(SECTION, "живая проверка", "нейросеть не настроена")]
    gen.fallback = None
    real_voice = _ro_voice(install)        # реальный голос установки (БД `mode=ro`)
    gen._voice = lambda: real_voice
    cfg = install.cfg.model_copy(deep=True)
    cfg.letters.fact_check = False           # смоук про имя: второй вызов проверки фактов не нужен (бюджет вызовов)
    items = [i for i in parse_cache(cache) if i["kind"] == "tg"][:MAX_LLM_CALLS - 3]     # запас на повторы по имени/языку
    if not items:
        return results + [s.skip(SECTION, "живая проверка", "в кэше нет TG-вакансий")]
    bad_rows, done, skipped = [], 0, 0
    for item in items:
        profile = install.profiles.get(item["profile"]) or next(iter(install.profiles.values()), None)
        if profile is None or not (getattr(profile, "name", "") or "").strip():
            skipped += 1
            continue
        try:
            draft = gen.outreach_draft(item["text"], profile, title=item["title"], doubts=[], cfg=cfg)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            results.append(s.fail(SECTION, f"TG «{item['title']}»", f"{type(exc).__name__}: {exc}"))
            continue
        done += 1
        found = name_in_opening(draft.text, profile.name)
        if found:
            bad_rows.append(f"«{item['title']}»: {found}\n{draft.text}")
    if not done:
        return results + [s.skip(SECTION, "живая проверка", "ни одного письма не получилось (нет имени в профиле или сбой нейросети)")]
    results.append(s.fail(SECTION, f"TG-сообщения из кэша ({done}): имя кандидата не в приветствии (живая)", "\n".join(bad_rows)) if bad_rows
                   else s.ok(SECTION, f"TG-сообщения из кэша ({done}): имя кандидата не в приветствии (живая)",
                             "имени в первых двух фразах нет" + (f"; без имени в профиле пропущено {skipped}" if skipped else "")))
    return results
