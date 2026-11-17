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


# ------------------------------------------ Ч3: фоновый разбор правок → экран правил → голос (на копии БД) ------------------------------------------

RULE_A = "Начинай письмо без приветствия, сразу с сути"
RULE_B = "Заканчивай письмо одной короткой фразой без благодарности"
_PAIRS = (("Здравствуйте! Меня зовут Тест, я рекрутёр. Буду рад обсудить вакансию. Спасибо за внимание!", "Рекрутёр, нанимаю в финтех. Давайте обсудим вакансию"),
          ("Добрый день! Я рекрутёр с опытом в крипто. Готов рассказать подробнее. С уважением, Тест", "Рекрутёр, крипто и найм. Расскажу подробнее"),
          ("Здравствуйте! Хочу откликнуться на вакансию рекрутёра. Буду благодарен за ответ!", "Откликаюсь на вакансию рекрутёра. Жду ответа"),
          ("Добрый день! Заинтересовала ваша вакансия. Спасибо за рассмотрение!", "Заинтересовала вакансия. Готов созвониться"))


def _insert_sent(db, profile_key: str, index: int, at: str) -> None:
    draft, final = _PAIRS[index % len(_PAIRS)]
    db.conn.execute(
        "INSERT INTO hh_applications (vacancy_id, title, company, url, cover_letter, status, sent_at, created_at, bot_draft, letter_profile, applied_by, letter_variant) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"smoke190ch3-{index}", "Recruiter", "Co", "https://example.invalid/v", final, "sent", at, at, draft, profile_key, "bot", "manner"))
    db.conn.commit()


def check_190_flow(install) -> list:
    """Ч3 НАСТОЯЩИМИ `voice_learning_flow` + `voice_rules_flow` на копии БД: 2 правленых письма профиля с манерой → фоновый разбор → экран
    «В последних письмах ты несколько раз правил(а)…» с ✅/⬜ → «💾» → голос в копии; отклонённое не предлагается снова; профиль без манеры — одно
    сообщение про манеру, потом тишина; в промпте письма — страховка VOICE_RULES_GUARD. Нейросеть — заглушка (`JOBBOT_SMOKE_LLM=1`: 1 живой вызов
    по тем же парам; пусто — правила заглушки). Боевая БД только `mode=ro`, Telegram — фейк."""
    import asyncio
    import tempfile
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from core import person_voice
    from core import voice_rules as vr
    from core.db import DB
    from core.text_gen import VOICE_RULES_GUARD, manner_block
    from part_onboard import voice_learning_flow as lf
    from part_onboard import voice_rules_flow as flow
    from scripts import smoke_live_checks as s
    section = "#190 Ч3 поток"
    if install is None:
        return [s.skip(section, "смоук #190 Ч3 (поток)", "конфиг установки не загрузился")]
    if not install.profiles:
        return [s.skip(section, "смоук #190 Ч3 (поток)", "нет профилей")]
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return [s.skip(section, "смоук #190 Ч3 (поток)", "базы нет — бот ещё не запускался")]
    profile_key = next(iter(install.profiles))
    results = []
    live_note = ""
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke190f_") as tmpname:
        ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            dest, reason = s.copy_db_with_retry(ro, Path(tmpname))
        finally:
            ro.close()
        if dest is None:
            return [s.skip(section, "копия БД", f"занята: {reason}")]
        db = DB(dest)
        try:
            voice = person_voice.load(db)
            if not isinstance(voice.get("manner"), dict):
                return [s.skip(section, "смоук #190 Ч3 (поток)", "в записи голоса установки нет манеры — проверка «профиль с манерой» неприменима")]
            now = datetime.now(UTC)
            db.set_meta(person_voice.CURSOR_KEY, now.isoformat())      # реальные прежние письма копии не считаются «новыми»
            db.delete_meta(flow.DRAFT_KEY)
            db.delete_meta(person_voice.TOLD_KEY)
            known_seen: list[list[str]] = []
            proposals = [[RULE_A, RULE_B]]

            def learn(pairs, known, *, cfg):
                known_seen.append(list(known))
                return proposals.pop(0) if proposals else []

            sent: list[tuple[str, object]] = []

            async def send(text, parse_mode=None, reply_markup=None):
                sent.append((text, reply_markup))

            ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=send, owner_id=1), textgen=SimpleNamespace(learn_voice_from_edits=learn),
                                  app=SimpleNamespace(cfg=install.cfg, profiles=install.profiles))
            every = install.cfg.letters.voice_learn_every
            for i in range(every):
                _insert_sent(db, profile_key, i, (now + timedelta(minutes=i + 1)).isoformat())
            if os.environ.get("JOBBOT_SMOKE_LLM") == "1":
                from core import config as c
                from core.text_gen import build_textgen
                from core.voice_learning import edited_pairs, new_pairs
                gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
                if gen is not None:
                    pairs = new_pairs(edited_pairs(db.edited_letter_rows(db.get_meta(person_voice.CURSOR_KEY))), db.get_meta(person_voice.CURSOR_KEY))
                    try:
                        live = gen.learn_voice_from_edits(pairs, [], cfg=install.cfg)
                    except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
                        results.append(s.fail(section, "живой разбор правок на синтетических парах", f"{type(exc).__name__}: {exc}"))
                        live = None
                    if live:
                        live_note = f"правила от живой нейросети: {live}"
                        proposals[0] = list(live)[:2] if len(live) >= 2 else [*live, RULE_B]
                    elif live is not None:
                        live_note = "нейросеть не нашла систематики на парах — взяты правила заглушки"
            asyncio.run(lf.learn(ctx, profile_key))
            shown = sent[-1] if sent else ("", None)
            labels = [b.text for row in shown[1].inline_keyboard for b in row] if shown[1] else []
            has_intro = "В последних письмах ты несколько раз правил" in shown[0]
            rules = flow.load_draft(db)["rules"] if flow.load_draft(db) else []
            toggles = [x for x in labels if x[:1] in "✅⬜" and x[1:2] == " " and x[2:].isdigit()]
            results.append((s.ok if has_intro and len(toggles) == len(rules) >= 1 and "💾 Сохранить выбранные" in labels else s.fail)(
                section, f"после {every} правленых писем профиля с манерой приходит «В последних письмах ты несколько раз правил(а)…»",
                f"{len(rules)} правил, переключатели {toggles}, «💾» есть" + (f"; {live_note}" if live_note else "")
                if has_intro else f"сообщений: {len(sent)}; текст: {shown[0][:120]!r}"))
            if not rules:
                return results
            draft = flow.load_draft(db)
            run = draft["run"]

            def press(data):
                cb = SimpleNamespace(data=data, message=SimpleNamespace(answer=_ans(sent), edit_reply_markup=_noop), alerts=[])

                async def answer(text=None, show_alert=False):
                    cb.alerts.append(text)
                cb.answer = answer
                asyncio.run(flow.on_callback(ctx, cb))
                return cb
            press(f"{flow.PREFIX}t:{run}:0")                              # ⬜ у первого
            after_toggle = flow.load_draft(db)
            toggled = 0 in after_toggle["off"]
            cb = press(f"{flow.PREFIX}save:{run}")
            saved = person_voice.load(db)
            confirmed, rejected = vr.confirmed_texts(saved), [t for t in vr.known_texts(saved) if t not in vr.confirmed_texts(saved)]
            ok_save = toggled and set(confirmed) == {*vr.confirmed_texts(voice), *rules[1:]} and rules[0] in rejected and saved.get("manner") == voice.get("manner") and not db.get_meta(flow.DRAFT_KEY)
            results.append((s.ok if ok_save else s.fail)(section, "переключатель ⬜ + «💾»: подтверждённое в голосе копии, отклонённое — в rejected, манера цела",
                                                         f"подтверждено {confirmed}, отклонено {rejected}" if ok_save else f"toggled={toggled}, confirmed={confirmed}, rejected={rejected}, alerts={cb.alerts}"))
            # подтверждённое видно в списке «🧬 Правила голоса» и в следующих письмах (страховка VOICE_RULES_GUARD)
            listing = flow.current_text(ctx)
            block = manner_block(person_voice.load(db), russian=True)
            gen2, prompts = _recording_gen(install, False)
            gen2.db = db
            profile = install.profiles[profile_key]
            vacancy, _ = _vacancy_text(install)
            no_check = install.cfg.model_copy(deep=True)
            no_check.letters.fact_check = False      # заглушка нейросети: без второго вызова проверки фактов
            gen2.cover_letter(vacancy, profile, cfg=no_check)
            joined = "\n".join(prompts).replace(vacancy, "")
            seen = bool(confirmed) and all(t in listing and t in block and t in joined for t in confirmed) and VOICE_RULES_GUARD in joined
            results.append((s.ok if seen else s.fail)(section, "подтверждённое видно в «🧬 Правила голоса» и в промпте следующего письма + страховка VOICE_RULES_GUARD",
                                                      "список, блок манеры и промпт содержат правило; страховка в промпте" if seen
                                                      else f"в списке={all(t in listing for t in confirmed)}, в промпте={all(t in joined for t in confirmed)}, страховка={VOICE_RULES_GUARD in joined}"))
            # отклонённое больше не предлагается: следующая порция правок → known содержит и принятое, и отклонённое
            for i in range(every):
                _insert_sent(db, profile_key, every + i, (now + timedelta(minutes=10 + i)).isoformat())
            asyncio.run(lf.learn(ctx, profile_key))
            both = known_seen and set(known_seen[-1]) >= {rules[0], *confirmed}
            results.append((s.ok if both else s.fail)(section, "отклонённое правило уходит в «known» следующего разбора (не предлагается снова)",
                                                      f"known: {known_seen[-1] if known_seen else None}"))
            # профиль без манеры: одно сообщение, потом тишина
            db.delete_meta(person_voice.TOLD_KEY)
            person_voice.save(db, {})
            db.set_meta(person_voice.CURSOR_KEY, (now + timedelta(minutes=5)).isoformat())
            sent.clear()
            asyncio.run(lf.learn(ctx, profile_key))
            first = list(sent)
            asyncio.run(lf.learn(ctx, profile_key))
            asyncio.run(lf.learn(ctx, profile_key))
            quiet = len(sent) == len(first) == 1 and "Манера письма" in first[0][0]
            results.append((s.ok if quiet else s.fail)(section, "профиль без манеры: одно сообщение про «✍️ Манера письма», дальше тишина",
                                                       f"после трёх запусков сообщений: {len(sent)}" + (f"; «{first[0][0][:70]}…»" if first else "")))
        finally:
            db.close()
    return results


def _ans(sink):
    async def answer(text, reply_markup=None, **_kw):
        sink.append((text, reply_markup))
    return answer


async def _noop(*_a, **_kw):
    return None
