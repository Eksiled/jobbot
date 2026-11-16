"""Смоук #193 (голос — один на человека): перенос манеры/правил профилей в общую запись и промпт письма для каждого профиля.

Только на КОПИЯХ: профили установки читаются в памяти (YAML не пишется), БД — копия во временной папке (боевая открывается
`mode=ro`), боевые `data/` и `config/` не меняются. Сценарии: (1) синтетические три профиля — одинаковые манеры (кроме
`stats`/`updated_at`) → одна запись, повторный перенос ничего не меняет; разные → конфликт, ничего не выбрано молча;
(2) профили установки (если у них есть `style.manner`) → перенос в копию БД → `cover_letter`/`outreach_draft` каждого профиля
с блоком «МАНЕРА КАНДИДАТА» в промпте (LLM — заглушка). Подключение — `scripts/smoke_live_checks.py` (раздел «#193»).
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#193"
MARK = "МАНЕРА КАНДИДАТА"
BASE = {"capitals": "lower", "emoji": "none", "paren_smiley": True, "length": "short", "address": "ty",
        "informality": "casual", "gender": None}


def _synthetic(s) -> list:
    from core import person_voice
    from scripts.smoke_190 import MemDb
    results = []
    same = {k: {"manner": {**BASE, "stats": {"x": i / 10}, "updated_at": f"2026-11-1{i}T00:00:00+00:00"},
                "voice_rules": [{"text": "Пиши короткими фразами", "status": "confirmed", "at": "t"}]}
            for i, k in enumerate(("p1", "p2", "p3"))}
    db = MemDb()
    status, _ = person_voice.migrate(db, same)
    first = db.kv.get(person_voice.KEY)
    again, _ = person_voice.migrate(db, same)
    voice = person_voice.load(db)
    good = (status == "done" and again == "exists" and db.kv.get(person_voice.KEY) == first
            and voice["manner"]["updated_at"].startswith("2026-11-12") and len(voice["voice_rules"]) == 1)
    results.append((s.ok if good else s.fail)(SECTION, "перенос трёх одинаковых манер (синтетика)",
                                              f"{status}/{again}" if good else f"{status}/{again}: {voice}"))
    diff = {**same, "p2": {"manner": {**BASE, "capitals": "upper", "stats": {}, "updated_at": "2026-11-17T00:00:00+00:00"}}}
    db2 = MemDb()
    status2, plan = person_voice.migrate(db2, diff)
    good2 = status2 == "conflict" and not person_voice.exists(db2) and len(plan.candidates) == 2
    results.append((s.ok if good2 else s.fail)(SECTION, "разные манеры — ничего не выбрано молча (синтетика)", status2))
    return results


def _install_profiles(install, s) -> list:
    """Профили установки → копия БД → промпт письма каждого профиля содержит манеру. На диск не пишется."""
    from core import person_voice
    from core.db import DB
    from scripts.smoke_190 import _recording_gen, _vacancy_text
    styles = {k: dict(p.style or {}) for k, p in install.profiles.items()}
    if not any(st.get("manner") for st in styles.values()):
        return [s.skip(SECTION, "перенос профилей установки", "ни у одного профиля нет style.manner — переносить нечего")]
    db_path = Path(install.root) / "data" / "db.sqlite"
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke193_") as tmpname:
        if db_path.is_file():
            ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                dest, reason = s.copy_db_with_retry(ro, Path(tmpname))
            finally:
                ro.close()
            if dest is None:
                return [s.skip(SECTION, "копия БД", f"занята: {reason}")]
        else:
            dest = Path(tmpname) / "db.sqlite"
        db = DB(dest)
        try:
            db.delete_meta(person_voice.KEY)          # в копии: как до первого старта с новым кодом
            status, plan = person_voice.migrate(db, styles)
            if status == "conflict":
                return [s.ok(SECTION, "перенос профилей установки", f"разные манеры ({len(plan.candidates)}): бот спросит владельца кнопкой")]
            if status != "done":
                return [s.fail(SECTION, "перенос профилей установки", f"статус {status}")]
            results = [s.ok(SECTION, "перенос профилей установки",
                            f"{len(styles)} профилей → одна запись, правил {len(plan.rules)}")]
            vacancy, _note = _vacancy_text(install)
            gen, prompts = _recording_gen(install, False)
            gen.db = db
            for key, profile in install.profiles.items():
                for method in ("cover_letter", "outreach_draft"):
                    prompts.clear()
                    try:
                        getattr(gen, method)(vacancy, profile, cfg=install.cfg)
                    except Exception as exc:  # noqa: BLE001 — сбой = строка в отчёте
                        results.append(s.fail(SECTION, f"{key}: {method}", f"{type(exc).__name__}: {exc}"))
                        continue
                    has = any(MARK in p for p in prompts)
                    results.append((s.ok if has else s.fail)(SECTION, f"{key}: {method} — манера в промпте",
                                                             "есть" if has else "блока манеры нет"))
            return results
        finally:
            db.close()


def check_193(install) -> list:
    from scripts import smoke_live_checks as s
    results = _synthetic(s)
    if install is None:
        return results + [s.skip(SECTION, "профили установки", "конфиг установки не загрузился")]
    if not install.profiles:
        return results + [s.skip(SECTION, "профили установки", "нет профилей")]
    return results + _install_profiles(install, s)
