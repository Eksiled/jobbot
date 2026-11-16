"""Смоук #194 (экран «Манера письма»: смена параметра + з/п по профилю) — только на КОПИЯХ.

(1) Манера: синтетическая запись голоса в памяти → `manner_edit.with_param` меняет параметр → промпт `cover_letter` содержит
блок «МАНЕРА КАНДИДАТА» и другое правило (stats/образцы целы). (2) З/п: YAML профилей установки копируются во временный
корень, `manner_flow.set_salary` переключает `letter_include_salary` через настоящий `part_onboard.update_profile_yaml` +
перезагрузку профилей → ожидания по з/п появляются в промпте письма и исчезают обратно; боевые `config/`/`data/` не меняются,
LLM — заглушка. Подключение — `scripts/smoke_live_checks.py` (раздел «#194»).
"""
from __future__ import annotations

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
            text = _prompt(gen, prompts, SAMPLE_VACANCY, profile, install.cfg)
            has = expectation in text
            on_disk = yaml.safe_load((tmp / resumes[0].profile).read_text(encoding="utf-8")).get("letter_include_salary")
            ok = profile.letter_include_salary is want and on_disk is want and has is want
            results.append((s.ok if ok else s.fail)(
                SECTION, f"з/п {'вкл' if want else 'выкл'}: запись YAML + перезагрузка + промпт",
                "ок" if ok else f"флаг {profile.letter_include_salary}, в YAML {on_disk}, ожидания в промпте {has}"))
        return results


def check_194(install) -> list:
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "смоук #194", "конфиг установки не загрузился")]
    if not install.profiles:
        return [s.skip(SECTION, "смоук #194", "нет профилей")]
    results = []
    for part in (_manner_part, _salary_part):
        try:
            results += part(install, s)
        except Exception as exc:  # noqa: BLE001 — сбой проверки = строка в отчёте
            results.append(s.fail(SECTION, part.__name__, f"{type(exc).__name__}: {exc}"))
    return results


if __name__ == "__main__":
    from scripts import smoke_live_checks as s
    for r in check_194(s.load_install(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent)):
        print(r)
