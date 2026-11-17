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


class MemDb:
    """Минимальный kv вместо БД: голос человека (`core.person_voice`) для генератора писем, на диск ничего не пишется."""

    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value

    def delete_meta(self, key):
        self.kv.pop(key, None)


def manner_voice() -> dict:
    """Голос с манерой из встроенных образцов (запись `core.person_voice`)."""
    from core.letter_manner import manner_to_dict, parse_answers, sample_stats
    manner = parse_answers({"capitals": "lower", "emoji": "none", "paren_smiley": "yes", "length": "short",
                            "address": "ty", "informality": "casual"})
    return {"manner": {**manner_to_dict(manner), "stats": dict(sample_stats(SAMPLES))}, "samples": list(SAMPLES)}


DOUBTS_PROMPT_HEAD = "Оцени первые 6 секунд"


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
    from core import person_voice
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
        for label, voice in (("без манеры", {}), ("с манерой", manner_voice())):
            prompts.clear()
            gen.db = MemDb()
            if voice:
                person_voice.save(gen.db, voice)
            try:
                value = getattr(gen, method)(vacancy, profile, cfg=install.cfg)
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
                row = conn.execute("SELECT value FROM kv WHERE key='person_voice'").fetchone()
            finally:
                conn.close()
            if row:
                import json
                data = json.loads(row[0]).get("samples")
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
    if rules is None:
        results.append(s.fail(section, "разбор ответа", "канонический ответ не разобран"))
        return results
    voice = manner_voice()
    voice = {**voice, "voice_rules": with_decisions({}, [(r, "confirmed") for r in rules], "smoke")}
    block = manner_block(voice, russian=True)
    plain = manner_block(manner_voice(), russian=True)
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


def _real_pairs(db) -> list:
    """Реальные правленые пары копии БД (у старых писем `letter_profile` пуст — подставляем профиль «smoke»)."""
    from core.voice_learning import edited_pairs
    return edited_pairs({**r, "profile_key": "smoke"} for r in db.edited_letter_rows(include_unprofiled=True))


def check_190_learning(install) -> list:
    """Ч3: миграция `letter_profile` на КОПИИ боевой БД (дважды, строки/integrity), `edited_letter_rows`; живая часть
    (`JOBBOT_SMOKE_LLM=1`) — правила от нейросети по реальным правленым парам копии. В боевую БД и профиль ничего не пишется."""
    import tempfile

    from scripts import smoke_live_checks as s
    section = "#190 Ч3"
    if install is None:
        return [s.skip(section, "смоук #190 Ч3", "конфиг установки не загрузился")]
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return [s.skip(section, "смоук #190 Ч3", "базы нет — бот ещё не запускался")]
    results = []
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke190_") as tmpname:
        ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            dest, reason = s.copy_db_with_retry(ro, Path(tmpname))
        finally:
            ro.close()
        if dest is None:
            return [s.skip(section, "копия БД", f"занята: {reason}")]
        raw = sqlite3.connect(dest)
        try:
            before = {t: raw.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("hh_applications", "tg_vacancies")}
        except sqlite3.Error as exc:
            return [s.skip(section, "копия БД", f"таблиц нет: {type(exc).__name__}")]
        finally:
            raw.close()
        from core.db import DB
        pairs = []
        for run in (1, 2):      # второй запуск — идемпотентность миграции
            db = DB(dest)
            try:
                missing = [t for t in before
                           if "letter_profile" not in {r[1] for r in db.conn.execute(f"PRAGMA table_info({t})")}]
                after = {t: db.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
                integrity = db.conn.execute("PRAGMA integrity_check").fetchone()[0]
                rows = db.edited_letter_rows()
                if run == 1:
                    pairs = _real_pairs(db)
            finally:
                db.close()
            problems = ([f"нет колонки letter_profile: {', '.join(missing)}"] if missing else [])
            if after != before:
                problems.append(f"число строк изменилось: {before} → {after}")
            if integrity != "ok":
                problems.append(f"integrity_check: {integrity}")
            what = f"миграция letter_profile на копии, запуск {run}"
            results.append(s.fail(section, what, "; ".join(problems)) if problems
                           else s.ok(section, what, f"строк {before}, integrity ok, писем с профилем: {len(rows)}"))
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    if len(pairs) < install.cfg.letters.voice_learn_every:
        results.append(s.skip(section, "живой разбор правок", f"правленых пар в копии: {len(pairs)} — мало"))
        return results
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        results.append(s.skip(section, "живой разбор правок", "нейросеть не настроена"))
        return results
    try:
        live = gen.learn_voice_from_edits(pairs, [], cfg=install.cfg)
    except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
        results.append(s.fail(section, "живой разбор правок", f"{type(exc).__name__}: {exc}"))
        return results
    if live is None:
        results.append(s.fail(section, "живой разбор правок", "нейросеть не дала пригодного ответа (см. WARN в логе)"))
    else:
        results.append(s.ok(section, f"живой разбор правок: пар {len(pairs)}, правил {len(live)}",
                            "\n".join(f"- {r}" for r in live) or "систематики нет"))
    return results


def check_192(install) -> list:
    """#192: з/п в письмах выключена по умолчанию. Профиль установки (флага нет) → в промптах `cover_letter` и
    `outreach_draft` нет строки ожиданий и самих ожиданий; живая часть (`JOBBOT_SMOKE_LLM=1`) — письма пишутся, текст для
    глаз. Только чтение: профиль — копия в памяти, БД `mode=ro`, отправок нет."""
    from scripts import smoke_live_checks as s
    section = "#192"
    if install is None:
        return [s.skip(section, "смоук #192", "конфиг установки не загрузился")]
    if not install.profiles:
        return [s.skip(section, "смоук #192", "нет профилей")]
    live = os.environ.get("JOBBOT_SMOKE_LLM") == "1"
    profile = next(iter(install.profiles.values()))
    # профиль без флага = как после обновления установки; ожидания подставляем, если их нет, чтобы проверка не была пустой
    probe = profile.model_copy(update={"letter_include_salary": False,
                                       "salary_expectation": profile.salary_expectation or "от 1500 USD/мес"})
    expectation = probe.salary_expectation.strip()
    vacancy, note = _vacancy_text(install)
    results = [s.skip(section, "вакансия для смоука", note)] if note else []
    gen, prompts = _recording_gen(install, live)
    for method in ("cover_letter", "outreach_draft"):
        prompts.clear()
        try:
            value = getattr(gen, method)(vacancy, probe, cfg=install.cfg)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте, не вердикт
            results.append(s.fail(section, method, f"{type(exc).__name__}: {exc}"))
            continue
        text = getattr(value, "text", value)
        # промпт сомнений (#253) и промпт письма проверяем раздельно; без нейросети сомнения не запрашиваются
        doubts_prompts = [p for p in prompts if p.startswith(DOUBTS_PROMPT_HEAD)]
        letter_prompts = [p for p in prompts if not p.startswith(DOUBTS_PROMPT_HEAD)]
        failed = []
        for label, group, need_rule in (("промпт сомнений", doubts_prompts, False), ("промпт письма", letter_prompts, True)):
            if not group:
                continue
            joined = "\n".join(group).replace(vacancy, "")   # текст вакансии сам может содержать подстроки ожиданий
            bad = [name for name, hit in (("строка ожиданий", "назови ожидания кандидата" in joined),
                                          ("Ожидания по зарплате", "Ожидания по зарплате" in joined),
                                          ("категория «зарплата»", "дата выхода, зарплата" in joined),
                                          ("ожидания в профиле", expectation in joined)) if hit]
            if need_rule and "Про зарплату и ожидания по зарплате не пиши" not in joined:
                bad.append("нет NO_SALARY_RULE")
            if bad:
                failed.append(f"{label}: " + ", ".join(bad))
        if not letter_prompts:
            failed.append("промпт письма не записан")
        if failed:
            results.append(s.fail(section, f"{method}: з/п в промпте", "; ".join(failed)))
            continue
        detail = "промпты без з/п" + (f" (сомнения: {len(doubts_prompts)}, письмо: {len(letter_prompts)})" if live else "")
        if live:
            detail += f"\n--- письмо ({len(text)} зн.):\n{text}"
        results.append(s.ok(section, f"{method}: з/п выкл по умолчанию" + (" + живое письмо" if live else " (офлайн)"), detail))
    return results
