"""Проверка стажа в представлении письма: БД только для чтения, LLM лишь при JOBBOT_SMOKE_LLM=1 (~10 вызовов)."""
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from core import letter_build
from scripts.smoke_live_checks import Result, fail, ok, skip


def check_296(install) -> list[Result]:
    from scripts import smoke_262

    section = "#296"
    fixtures = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "letters"
    today = date(2026, 11, 23)
    en = letter_build.specialty_years((fixtures / "cv_296_en.txt").read_text(encoding="utf-8"), "Recruitment Lead", today)
    ru = letter_build.specialty_years((fixtures / "cv_296_ru.txt").read_text(encoding="utf-8"), "Рекрутер", today)
    results = [(ok if en == ru == 6 else fail)(section, "стаж по фикстурам", f"EN: {en}, RU: {ru}")]
    what = "представление в живом письме"
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1" or install is None:
        return results + [skip(section, what, "нужны установка и JOBBOT_SMOKE_LLM=1")]
    try:
        from core import config as c
        from core.text_gen import build_textgen

        root = Path(install.root)
        path = root / "data" / "db.sqlite"
        if not path.is_file():
            return results + [skip(section, what, "БД не найдена")]
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT text FROM tg_vacancies WHERE id=?", (93890,)).fetchone()
        if row is None:
            return results + [skip(section, what, "вакансия 93890 не найдена")]
        item = {"n": 93890, "kind": "TG", "lang": "EN", "title": "Senior Recruiter", "profile": "lead", "text": row[0]}
        if item["profile"] not in install.profiles:
            item = smoke_262.assign_fixture_profile({**item, "profile": ""}, install.profiles, root)
        if not item["profile"]:
            return results + [skip(section, what, "нет профиля с CV")]
        gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(root / ".env")), db=None, profiles=None)
        if gen is None:
            return results + [fail(section, what, "нейросеть не настроена")]
        voice = smoke_262._ro_voice(install)
        call = smoke_262.Counter(gen, install.cfg.models.generation)
        original = gen._call

        def counted(model, prompt, max_tokens, temperature=0.4):
            call.calls += 1
            return original(model, prompt, max_tokens, temperature=temperature)

        gen._call = counted
        result = smoke_262.run_one(item, install, gen, voice, call)
        report, letter = result["report"], result["letter"]
        years = report["years"]
        paragraphs = letter.split("\n\n")
        intro = report.get("intro") or (paragraphs[1] if len(paragraphs) > 1 else "")
        detail = f"стаж {years}, представление: «{intro}», вызовов {call.calls}"
        valid = isinstance(years, int) and letter_build.years_phrase(years, result["russian"]) in letter
        results.append((ok if valid else fail)(section, what, detail))
    except Exception as exc:  # noqa: BLE001 — ошибка живой проверки должна попасть в отчёт
        results.append(fail(section, what, f"{type(exc).__name__}: {exc}"))
    return results
