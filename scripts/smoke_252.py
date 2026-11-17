"""Смоук #252: правила голоса не дублируют и не противоречат параметрам манеры.

Только чтение: `person_voice` берётся из БД в режиме `mode=ro`, в БД ничего не пишется, отправок нет.
Офлайн (всегда): ответ нейросети с правилами «про измерения манеры» отсеивается до показа; в промпт извлечения попадают
параметры человека. Живая часть (только при `JOBBOT_SMOKE_LLM=1`, ~1–2 вызова нейросети установки): извлечение правил на
сохранённых образцах — ни одно правило не касается заглавных/обращения/пунктуации/эмодзи/длины/формальности/рода.
Справочно: сколько из уже подтверждённых правил человека касаются этих измерений (их сбросит мейн — «2а»).
Подключение — `scripts/smoke_live_checks.py` (раздел «#252»).
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#252"
CANNED_BAD = ["Пиши строчными буквами, без заглавных", "Обращайся на «ты», допускай сленг",
              "Используй скобки и многоточия в конце фраз"]
CANNED_GOOD = ["Начинай сообщение сразу с сути, без вступлений", "Избегай вводных слов вроде «кстати»",
               "Предпочитай глаголы действия отглагольным существительным"]


def _stored_voice(install) -> tuple[dict, str]:
    """Запись `person_voice` из БД (`mode=ro`); пустая запись + причина, если её нет или она не читается."""
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return {}, "базы нет"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM kv WHERE key='person_voice'").fetchone()
        finally:
            conn.close()
        voice = json.loads(row[0]) if row else None
    except (sqlite3.Error, ValueError) as exc:
        return {}, f"запись не прочитана ({type(exc).__name__})"
    return (voice, "") if isinstance(voice, dict) else ({}, "сохранённого голоса нет")


def check_252(install) -> list:
    from core.letter_manner import manner_from_style, manner_rules
    from core.voice_rules import (
        build_prompt,
        confirmed_texts,
        parse_rules,
        touches_manner_dimension,
    )
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "смоук #252", "конфиг установки не загрузился")]
    letters = install.cfg.letters
    results = []
    answer = json.dumps({"rules": CANNED_BAD + CANNED_GOOD}, ensure_ascii=False)
    kept = parse_rules(answer, [], [], letters)
    good = kept == CANNED_GOOD
    results.append((s.ok if good else s.fail)(SECTION, "правила про измерения отсеиваются до показа (офлайн)",
                                              "осталось только про лексику и построение" if good else f"осталось: {kept}"))
    voice, note = _stored_voice(install)
    saved = manner_from_style(voice)
    if saved is None:
        results.append(s.skip(SECTION, "параметры манеры человека", note or "манера не сохранена"))
        manner_lines = ""
    else:
        manner_lines = manner_rules(*saved, "ru", edges=False)
        prompt = build_prompt(["образец"], [], max_chars=letters.voice_rule_max_chars, manner_lines=manner_lines)
        in_prompt = all(line[2:] in prompt for line in manner_lines.splitlines())
        results.append((s.ok if in_prompt else s.fail)(SECTION, "параметры манеры в промпте извлечения (офлайн)",
                                                       "все строки параметров на месте" if in_prompt else "параметры не попали"))
    stored = confirmed_texts(voice)
    clashing = [t for t in stored if touches_manner_dimension(t, letters)]
    results.append(s.ok(SECTION, f"подтверждённые правила человека: {len(stored)}, из них про измерения манеры: {len(clashing)}",
                        "\n".join(f"- {t}" for t in clashing) or "нет"))
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    samples = voice.get("samples") if isinstance(voice.get("samples"), list) else []
    samples = [x for x in samples if isinstance(x, str)]
    if not samples:
        results.append(s.skip(SECTION, "живое извлечение", note or "образцов нет"))
        return results
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        results.append(s.skip(SECTION, "живое извлечение", "нейросеть не настроена"))
        return results
    try:
        live = gen.extract_voice_rules(samples, [], cfg=install.cfg, voice=voice)
    except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
        results.append(s.fail(SECTION, "живое извлечение", f"{type(exc).__name__}: {exc}"))
        return results
    if live is None:
        results.append(s.fail(SECTION, "живое извлечение", "нейросеть не дала пригодных правил (см. WARN в логе)"))
        return results
    bad = [r for r in live if touches_manner_dimension(r, letters)]
    detail = "\n".join(f"- {r}" for r in live)
    results.append((s.fail if bad else s.ok)(
        SECTION, f"живое извлечение: {len(live)} правил, про измерения манеры: {len(bad)}", detail))
    return results
