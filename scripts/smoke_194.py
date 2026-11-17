"""Смоук #194 (экран «Манера письма»: смена параметра + з/п по профилю) — только на КОПИЯХ.

(1) Манера: синтетическая запись голоса в памяти → `manner_edit.with_param` меняет параметр → промпт `cover_letter` содержит
блок «МАНЕРА КАНДИДАТА» и другое правило (stats/образцы целы). (2) З/п: YAML профилей установки копируются во временный
корень, `manner_flow.set_salary` переключает `letter_include_salary` через настоящий `part_onboard.update_profile_yaml` +
перезагрузку профилей → ожидания по з/п появляются в промпте письма и исчезают обратно; боевые `config/`/`data/` не меняются,
LLM — заглушка. Подключение — `scripts/smoke_live_checks.py` (раздел «#194»).
"""
from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#194"
MARK = "МАНЕРА КАНДИДАТА"
BASE = {"capitals": "lower", "emoji": "none", "paren_smiley": True, "length": "short", "address": "ty",
        "informality": "casual", "gender": None, "stats": {}, "updated_at": "2026-11-01T00:00:00+00:00"}
EXPECTATION = "от 7777 USD/мес"


def _prompt(gen, prompts, vacancy, profile, cfg) -> str:
    prompts.clear()
    gen.cover_letter(vacancy, profile, cfg=cfg)
    return "\n".join(prompts).replace(vacancy, "")


def _letter_and_prompt(gen, prompts, vacancy, profile, cfg) -> tuple[str, str]:
    """(письмо, промпт без текста вакансии): с B101 (#260) строку з/п ставит код в ИТОГОВОЕ письмо, а в промпте суммы нет."""
    prompts.clear()
    letter = gen.cover_letter(vacancy, profile, cfg=cfg)
    return letter, "\n".join(prompts).replace(vacancy, "")


def _manner_part(install, s) -> list:
    from core import manner_edit, person_voice
    from scripts.smoke_190 import SAMPLE_VACANCY, MemDb, _recording_gen
    profile = next(iter(install.profiles.values()))
    db = MemDb()
    person_voice.save(db, {"manner": dict(BASE), "samples": ["образец"], "voice_rules": []})
    gen, prompts = _recording_gen(install, False)
    gen.db = db
    before = _prompt(gen, prompts, SAMPLE_VACANCY, profile, install.cfg)
    updated = manner_edit.with_param(person_voice.load(db), "capitals", "upper", "2026-11-17T00:00:00+00:00")
    if updated is None:
        return [s.fail(SECTION, "смена параметра манеры", "with_param вернул None")]
    person_voice.save(db, updated)
    after = _prompt(gen, prompts, SAMPLE_VACANCY, profile, install.cfg)
    saved = person_voice.load(db)
    kept = saved["samples"] == ["образец"] and saved["manner"]["stats"] == {} and saved["manner"]["address"] == "ty"
    ok = MARK in before and MARK in after and before != after and kept
    return [(s.ok if ok else s.fail)(SECTION, "смена параметра → промпт письма другой",
                                     "манера в обоих промптах, правило изменилось, образцы целы" if ok
                                     else f"блок до/после: {MARK in before}/{MARK in after}, различаются: {before != after}, целы: {kept}")]


def _salary_part(install, s) -> list:
    import yaml

    from core import config as c
    from core.text_gen import _salary_line_amount
    from part_onboard import manner_flow
    from scripts.smoke_190 import SAMPLE_VACANCY, _recording_gen
    resumes = list(install.cfg.resumes)
    if not resumes:
        return [s.skip(SECTION, "переключатель з/п по профилю", "single-режим/нет профилей: запись profile.local.yaml покрыта тестами")]
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke194_") as tmpname:
        tmp = Path(tmpname)
        for binding in resumes:
            src = Path(install.root) / binding.profile
            dst = tmp / binding.profile
            dst.parent.mkdir(parents=True, exist_ok=True)
            data = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
            data["salary_expectation"] = data.get("salary_expectation") or EXPECTATION
            data.pop("letter_include_salary", None)
            dst.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        profiles = c.load_profiles(tmp, resumes)
        app = SimpleNamespace(root=tmp, cfg=SimpleNamespace(resumes=resumes), profiles=profiles,
                              profile=profiles[resumes[0].key])
        ctx = SimpleNamespace(app=app, textgen=None)
        gen, prompts = _recording_gen(install, False)
        key = resumes[0].key
        expectation = app.profiles[key].salary_expectation.strip()
        results = []
        for want in (True, False):
            if not manner_flow.set_salary(ctx, key, want):
                return results + [s.fail(SECTION, "set_salary", "профиль не найден")]
            profile = ctx.app.profiles[key]
            letter, prompt = _letter_and_prompt(gen, prompts, SAMPLE_VACANCY, profile, install.cfg)
            amount = _salary_line_amount(profile, SAMPLE_VACANCY, "", True)       # код может перевести ожидание в валюту письма
            digits = re.sub(r"\D", "", amount)
            in_letter = bool(digits) and digits in re.sub(r"\D", "", letter)
            has = in_letter and expectation not in prompt      # сумма — в письме (ставит код), модель её в промпте не видит
            on_disk = yaml.safe_load((tmp / resumes[0].profile).read_text(encoding="utf-8")).get("letter_include_salary")
            ok = profile.letter_include_salary is want and on_disk is want and has is want
            results.append((s.ok if ok else s.fail)(
                SECTION, f"з/п {'вкл' if want else 'выкл'}: запись YAML + перезагрузка + строка з/п в письме (кодом)",
                "ок" if ok else f"флаг {profile.letter_include_salary}, в YAML {on_disk}, сумма в письме и не в промпте {has}"))
        return results


def check_194(install) -> list:
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "смоук #194", "конфиг установки не загрузился")]
    if not install.profiles:
        return [s.skip(SECTION, "смоук #194", "нет профилей")]
    results = []
    for part in (_manner_part, _salary_part, check_194_screen):
        try:
            results += part(install) if part is check_194_screen else part(install, s)
        except Exception as exc:  # noqa: BLE001 — сбой проверки = строка в отчёте
            results.append(s.fail(SECTION, part.__name__, f"{type(exc).__name__}: {exc}"))
    return results


if __name__ == "__main__":
    from scripts import smoke_live_checks as s
    for r in check_194(s.load_install(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent)):
        print(r)


# ------------------------------------------ экран «✍️ Манера письма» на копии БД (#194, #252, #256) ------------------------------------------

class _Msg:
    """Фейковое сообщение Telegram: ответы и правки; как настоящее, не даёт править текст в тот же самый (дубль экрана)."""

    def __init__(self):
        self.sent: list[tuple[str, object]] = []
        self.edits: list[tuple[str, object]] = []
        self._last = None

    async def answer(self, text, reply_markup=None, **_kw):
        self.sent.append((text, reply_markup))

    async def edit_text(self, text, reply_markup=None, **_kw):
        from aiogram.exceptions import TelegramBadRequest
        shape = (text, reply_markup.model_dump_json() if reply_markup is not None else None)
        if shape == self._last:
            raise TelegramBadRequest(method=None, message="Bad Request: message is not modified")
        self._last = shape
        self.edits.append((text, reply_markup))

    async def edit_reply_markup(self, reply_markup=None, **_kw):
        self.edits.append(("", reply_markup))


class _Cb:
    def __init__(self, data, message=None):
        self.data, self.message, self.alerts = data, message or _Msg(), []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)


class _Notifier:
    owner_id = 1

    def __init__(self):
        self.sent = []

    async def send(self, text, reply_markup=None, **_kw):
        self.sent.append((text, reply_markup))


def _labels(markup) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


def _datas(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def check_194_screen(install) -> list:
    """Экран «✍️ Манера письма» НАСТОЯЩИМИ функциями `part_onboard/manner_flow` на КОПИИ боевой БД с записью голоса владельца
    (фейковые Telegram-сообщения, боевые БД/конфиги не меняются; кнопка «💰» не нажимается — она пишет YAML профиля)."""
    import asyncio
    import sqlite3

    from core import manner_edit, person_voice
    from core import voice_rules as vr
    from core.db import DB
    from part_onboard import form_flow, manner_flow, voice_rules_flow
    from scripts import smoke_live_checks as s
    section = "#194 экран"
    if install is None:
        return [s.skip(section, "экран манеры", "конфиг установки не загрузился")]
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return [s.skip(section, "экран манеры", "базы нет — бот ещё не запускался")]
    results = []
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke194s_") as tmpname:
        ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            dest, reason = s.copy_db_with_retry(ro, Path(tmpname))
        finally:
            ro.close()
        if dest is None:
            return [s.skip(section, "копия БД", f"занята: {reason}")]
        db = DB(dest)
        try:
            app = SimpleNamespace(root=Path(install.root), cfg=install.cfg, profiles=install.profiles,
                                  profile=next(iter(install.profiles.values()), None))
            ctx = SimpleNamespace(app=app, db=db, notifier=_Notifier(), textgen=None)
            if person_voice.load(db).get("manner") is None or not manner_edit.is_valid_record(person_voice.load(db).get("manner")):
                return [s.skip(section, "экран манеры", "в записи голоса установки нет манеры — экран стартует шаг (на чужой установке нечего показывать)")]
            if form_flow.is_busy(ctx):
                return [s.skip(section, "экран манеры", "в копии БД открыта анкета — экран отвечает «сначала закончи анкету»")]

            def run(coro):
                return asyncio.run(coro)

            def click(data, message=None):
                cb = _Cb(data, message)
                handler = voice_rules_flow.on_callback if data.startswith(voice_rules_flow.PREFIX) else manner_flow.on_callback
                run(handler(ctx, cb))
                return cb

            # --- экран, параметры, цифры, з/п, правила текстом
            msg = _Msg()
            run(manner_flow.show_screen(ctx, msg))
            text, markup = msg.edits[-1] if msg.edits else (msg.sent[-1] if msg.sent else ("", None))
            labels = _labels(markup) if markup else []
            manner = person_voice.load(db)["manner"]
            describe = manner_edit.describe(manner)
            want_params = [f"{title}: {value}" for _, title, value in describe]
            gender_word = next((v for p, _, v in describe if p == "gender"), "")
            problems = [f"нет кнопки «{x}»" for x in want_params if x not in labels]
            if len(describe) < 6 or not gender_word or gender_word == "—":
                problems.append(f"параметров {len(describe)}, род «{gender_word}»")
            results.append(s.fail(section, "6 параметров + род словами на кнопках", "; ".join(problems)) if problems
                           else s.ok(section, "6 параметров + род словами на кнопках", "; ".join(want_params)))
            mode = person_voice.numbers_mode(person_voice.load(db))
            want_num = manner_edit.numbers_button_text(mode)
            results.append((s.ok if want_num in labels and mode == person_voice.MODE_STORY else s.fail)(
                section, "«📊 Цифры в письмах: рассказ» по умолчанию", f"кнопка «{want_num}»" if want_num in labels
                else f"нет кнопки «{want_num}» (режим {mode})"))
            sal = manner_flow.salary_profiles(ctx)
            sal_labels = [x for x in labels if x.startswith("💰")]
            sal_ok = len(sal_labels) == len(sal) and all(any(x.startswith(f"💰 {title}: з/п в письмах — ") for x in sal_labels) for _, title, _ in sal)
            results.append((s.ok if sal and sal_ok else s.fail if sal else s.skip)(
                section, "«💰 <профиль>: з/п в письмах» на каждый профиль", f"{len(sal_labels)} из {len(sal)}: " + "; ".join(sal_labels)))
            confirmed = vr.confirmed_texts(person_voice.load(db))
            rules_ok = (all(t in text for t in confirmed) and (not confirmed or manner_edit.RULES_TITLE in text)
                        and manner_edit.NUMBERS_NOTE in text)
            results.append((s.ok if rules_ok and confirmed else s.skip if not confirmed else s.fail)(
                section, "подтверждённые правила текстом на экране (#252)", f"правил {len(confirmed)}, все в тексте" if rules_ok
                else "правила или пояснение «рассказ/цифры» не попали в текст экрана"))
            nav = _datas(markup)
            results.append((s.ok if voice_rules_flow.PREFIX + "menu" in nav and manner_flow.PREFIX + "redo" in nav and "ostyle:menu" in nav else s.fail)(
                section, "кнопки «🧬 Правила голоса», «🔁 Пройти заново», «⬅ Назад»", ", ".join(x for x in labels if not x.startswith(("💰", "📊")) and ":" not in x)))

            # --- «📊»: меняется только режим; повторное нажатие не шлёт дубль экрана
            before = person_voice.load(db)
            keep = lambda v: {k: x for k, x in v.items() if k != "numbers_mode"}   # noqa: E731
            msg = _Msg()
            run(manner_flow.show_screen(ctx, msg))
            other = manner_edit.other_numbers_mode(person_voice.numbers_mode(before))
            cb = click(f"{manner_flow.PREFIX}num:{other}", msg)
            after = person_voice.load(db)
            only_mode = person_voice.numbers_mode(after) == other and keep(after) == keep(before)
            shown = _labels(msg.edits[-1][1]) if msg.edits else []
            results.append((s.ok if only_mode and manner_edit.numbers_button_text(other) in shown else s.fail)(
                section, "«📊» переключает только режим, параметры/образцы/правила целы",
                f"{person_voice.numbers_mode(before)} → {other}; на кнопке «{manner_edit.numbers_button_text(other)}»" if only_mode
                else f"изменилось лишнее или кнопка не обновилась (alerts: {cb.alerts})"))
            sent_before = len(msg.sent)
            click(f"{manner_flow.PREFIX}num:{other}", msg)
            results.append((s.ok if len(msg.sent) == sent_before else s.fail)(
                section, "повторное нажатие той же кнопки не шлёт дубль экрана", "правка «message is not modified» проглочена, нового сообщения нет"
                if len(msg.sent) == sent_before else f"новых сообщений: {len(msg.sent) - sent_before}"))
            click(f"{manner_flow.PREFIX}num:{manner_edit.other_numbers_mode(other)}", msg)     # вернуть режим в копии

            # --- «🧬 Правила голоса» → список с 🗑 → «⬅ К манере письма»
            msg = _Msg()
            click(f"{voice_rules_flow.PREFIX}menu", msg)
            list_text, list_markup = msg.sent[-1]
            list_labels, list_data = _labels(list_markup), _datas(list_markup)
            trash = [x for x in list_labels if x.startswith("🗑 ")]
            back = "omanner:sc" in list_data and "⬅ К манере письма" in list_labels
            ok_list = len(trash) == len(confirmed) and all(t in list_text for t in confirmed) and back
            results.append((s.ok if ok_list else s.fail)(section, "«🧬 Правила голоса» → список с «🗑 N» и «⬅ К манере письма»",
                                                          f"правил {len(confirmed)}, кнопок 🗑 {len(trash)}" if ok_list else f"кнопки: {list_labels}"))
            msg2 = _Msg()
            click("omanner:sc", msg2)
            results.append((s.ok if msg2.edits and manner_edit.NUMBERS_NOTE in msg2.edits[-1][0] else s.fail)(
                section, "«⬅ К манере письма» возвращает на экран манеры", "экран манеры показан" if msg2.edits else "экран не показан"))
            if confirmed:
                click(next(d for d in list_data if d.startswith(voice_rules_flow.PREFIX + "rm:")), _Msg())
                left = vr.confirmed_texts(person_voice.load(db))
                results.append((s.ok if len(left) == len(confirmed) - 1 and keep(person_voice.load(db))["manner"] == keep(before)["manner"] else s.fail)(
                    section, "«🗑 1» убирает одно правило (в копии), манера цела", f"правил {len(confirmed)} → {len(left)}"))

            # --- «🔁 Пройти заново»
            ctx.notifier.sent.clear()
            click(f"{manner_flow.PREFIX}redo", _Msg())
            started = bool(ctx.notifier.sent) and "1/" in ctx.notifier.sent[0][0]
            results.append((s.ok if started and db.get_meta(manner_flow.DRAFT_KEY) else s.fail)(
                section, "«🔁 Пройти заново» запускает шаг (вопрос 1 + черновик шага в копии)",
                ctx.notifier.sent[0][0].splitlines()[-1][:80] if started else "шаг не стартовал"))
        finally:
            db.close()
    return results
