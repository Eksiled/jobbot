"""Смоук #190 Ч1 (манера в старом модуле писем): `cover_letter` и `outreach_draft` с манерой и без.

Только чтение: профиль — копия в памяти с подставленной манерой (на диск не пишется), БД — `mode=ro` (берётся текст одной
свежей вакансии), отправок нет. Офлайн-часть (всегда): промпт с манерой содержит блок «МАНЕРА КАНДИДАТА», без неё — нет, а
нейтральный блок тона остался. Живая часть (только при `JOBBOT_SMOKE_LLM=1`, тратит ~4 вызова нейросети установки): письма
пишутся, в отчёт кладётся текст для глаз. Часть Ч2 (правила голоса) — `check_190_voice`. Подключение — `scripts/smoke_live_checks.py` (раздел «#190»).
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#190"
MARK = "МАНЕРА КАНДИДАТА"
SAMPLE_VACANCY = ("Recruiter / Talent Acquisition (remote)\n\nМы — финтех-компания, ищем рекрутера на удалёнку. "
                  "Закрывать технические вакансии, вести поиск и интервью, работать с нанимающими менеджерами. "
                  "Опыт в найме от 2 лет, английский от B2.")
SAMPLES = ["привет) глянул твоё резюме, выглядит интересно\nпо опыту совпадаем, давай созвонимся)",
           "добрый день) вакансию видел, откликнулся\nсейчас в поиске, готов на удалёнку)"]


def _vacancy_text(install) -> tuple[str, str]:
    """(текст вакансии, пометка): пометка непуста, когда взята встроенная вакансия — причина попадает в отчёт."""
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return SAMPLE_VACANCY, "базы нет — встроенная вакансия"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT text FROM tg_vacancies WHERE length(text) > 300 "
                               "ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return SAMPLE_VACANCY, f"БД не прочитана ({type(exc).__name__}) — встроенная вакансия"
    if row and row[0]:
        return row[0], ""
    return SAMPLE_VACANCY, "в БД нет подходящей вакансии — встроенная вакансия"


def _with_manner(profile):
    from core.letter_manner import manner_to_dict, parse_answers, sample_stats
    manner = parse_answers({"capitals": "lower", "emoji": "none", "paren_smiley": "yes", "length": "short",
                            "address": "ty", "informality": "casual"})
    style = {**(profile.style or {}), "manner": {**manner_to_dict(manner), "stats": dict(sample_stats(SAMPLES))}}
    return profile.model_copy(update={"style": style})


def _plain(profile):
    style = {k: v for k, v in (profile.style or {}).items() if k != "manner"}
    return profile.model_copy(update={"style": style})


def _recording_gen(install, live: bool):
    """TextGen, пишущий промпты; без `live` — заглушка вместо нейросети."""
    from core import config as c
    from core.text_gen import TextGen, build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")),
                        db=None, profiles=None) if live else None
    if gen is None:
        gen = TextGen.__new__(TextGen)
        gen.generation_model = "model"
        gen._call = lambda *a, **k: "Здравствуйте. Работал рекрутером."
    gen.fallback = None
    prompts: list[str] = []
    real = gen._call

    def call(model, prompt, *a, **k):
        prompts.append(prompt)
        return real(model, prompt, *a, **k)

    gen._call = call
    return gen, prompts


def check_190(install) -> list:
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "смоук #190", "конфиг установки не загрузился")]
    if not install.profiles:
        return [s.skip(SECTION, "смоук #190", "нет профилей")]
    live = os.environ.get("JOBBOT_SMOKE_LLM") == "1"
    profile = next(iter(install.profiles.values()))
    vacancy, note = _vacancy_text(install)
    results = [s.skip(SECTION, "вакансия для смоука", note)] if note else []
    gen, prompts = _recording_gen(install, live)
    for method in ("cover_letter", "outreach_draft"):
        out = {}
        for label, prof in (("без манеры", _plain(profile)), ("с манерой", _with_manner(profile))):
            prompts.clear()
            try:
                value = getattr(gen, method)(vacancy, prof, cfg=install.cfg)
            except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте, не вердикт
                results.append(s.fail(SECTION, f"{method} {label}", f"{type(exc).__name__}: {exc}"))
                continue
            text = getattr(value, "text", value)
            has_mark = any(MARK in p for p in prompts)
            out[label] = (text, has_mark)
        if len(out) < 2:
            continue
        (plain, plain_mark), (manner, manner_mark) = out["без манеры"], out["с манерой"]
        if plain_mark or not manner_mark:
            results.append(s.fail(SECTION, f"{method}: блок манеры в промпте",
                                  f"без манеры={plain_mark}, с манерой={manner_mark}"))
            continue
        detail = "промпты верны"
        if live:
            detail += f"\n--- без манеры ({len(plain)} зн.):\n{plain}\n--- с манерой ({len(manner)} зн.):\n{manner}"
        results.append(s.ok(SECTION, f"{method}: манера → промпт" + (" + живое письмо" if live else " (офлайн)"), detail))
    return results


def _stored_samples(install) -> tuple[list[str], str]:
    """Замаскированные образцы шага манеры из БД (`mode=ro`); нет — встроенные, причина в пометке."""
    db_path = Path(install.root) / "data" / "db.sqlite"
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT value FROM kv WHERE key LIKE 'manner_samples:%' LIMIT 1").fetchone()
            finally:
                conn.close()
            if row:
                import json
                data = json.loads(row[0])
                if isinstance(data, list) and data and all(isinstance(x, str) for x in data):
                    return data, ""
        except (sqlite3.Error, ValueError) as exc:
            return SAMPLES, f"образцы не прочитаны ({type(exc).__name__}) — встроенные"
    return SAMPLES, "сохранённых образцов нет — встроенные"


def check_190_voice(install) -> list:
    """Ч2: офлайн — разбор ответа и блок в промпте; живая (`JOBBOT_SMOKE_LLM=1`) — правила от нейросети по образцам."""
    from core.text_gen import build_textgen, manner_block
    from core.voice_rules import parse_rules, with_decisions
    from scripts import smoke_live_checks as s
    section = "#190 Ч2"
    if install is None:
        return [s.skip(section, "смоук #190 Ч2", "конфиг установки не загрузился")]
    letters = install.cfg.letters
    results = []
    canned = ('{"rules": ["Заканчивай фразу скобкой вместо точки", "Пиши короткими фразами без вводных слов", '
              '"Обращайся на «ты», без официальных оборотов"]}')
    rules = parse_rules(canned, SAMPLES, [], letters)
    if not install.profiles:
        return [s.skip(section, "смоук #190 Ч2", "нет профилей")]
    profile = _with_manner(next(iter(install.profiles.values())))
    if rules is None:
        results.append(s.fail(section, "разбор ответа", "канонический ответ не разобран"))
        return results
    style = {**profile.style, "voice_rules": with_decisions({}, [(r, "confirmed") for r in rules], "smoke")}
    block = manner_block(profile.model_copy(update={"style": style}), russian=True)
    plain = manner_block(profile, russian=True)
    ok = all(r in block for r in rules) and not any(r in plain for r in rules)
    results.append((s.ok if ok else s.fail)(section, "правила → manner_block (офлайн)", "промпты верны" if ok else "правила не там"))
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    samples, note = _stored_samples(install)
    if note:
        results.append(s.skip(section, "образцы для смоука", note))
    from core import config as c
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        results.append(s.skip(section, "живое извлечение", "нейросеть не настроена"))
        return results
    try:
        live = gen.extract_voice_rules(samples, [], cfg=install.cfg)
    except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
        results.append(s.fail(section, "живое извлечение", f"{type(exc).__name__}: {exc}"))
        return results
    if live is None:
        results.append(s.fail(section, "живое извлечение", "нейросеть не дала пригодных правил (см. WARN в логе)"))
    else:
        results.append(s.ok(section, f"живое извлечение: {len(live)} правил", "\n".join(f"- {r}" for r in live)))
    return results
