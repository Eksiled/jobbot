"""Смоук #145 (/responded для Хабра и LinkedIn): миграция `outcome`/`outcome_at` на КОПИИ боевой БД.

Только чтение боевой БД: копия через backup API из `mode=ro` во временный каталог, без сети и без записей в `data/`.
Проверяет: колонки появились после `DB()`; повторный `DB()` не ломает миграцию; число строк в `habr_vacancies` /
`linkedin_vacancies` не изменилось; `PRAGMA integrity_check` = ok; на копии `mark_outcome('habr:<id>'|'li:<id>')`
попадает в воронку, а голый id Хабр/LinkedIn не трогает.
Подключение — `scripts/smoke_live_checks.py` (раздел «#145»).
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#145"
_TABLES = (("habr_vacancies", "habr_id", "habr:"), ("linkedin_vacancies", "linkedin_id", "li:"))


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t, _, _ in _TABLES}


def check_145(install) -> list:
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "смоук #145", "конфиг установки не загрузился")]
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return [s.skip(SECTION, "смоук #145", "базы нет — бот ещё не запускался")]
    results = []
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke145_") as tmpname:
        ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            dest, reason = s.copy_db_with_retry(ro, Path(tmpname))
        finally:
            ro.close()
        if dest is None:
            return [s.skip(SECTION, "копия БД", f"занята: {reason}")]
        raw = sqlite3.connect(dest)
        try:
            before = _counts(raw)
        except sqlite3.Error as exc:
            return [s.skip(SECTION, "копия БД", f"таблиц Хабра/LinkedIn нет: {type(exc).__name__}")]
        finally:
            raw.close()
        from core.db import DB
        for run in (1, 2):   # второй запуск — идемпотентность
            db = DB(dest)
            try:
                missing = [f"{t}.{c}" for t, _, _ in _TABLES for c in ("outcome", "outcome_at")
                           if c not in {r[1] for r in db.conn.execute(f"PRAGMA table_info({t})")}]
                after = _counts(db.conn)
                integrity = db.conn.execute("PRAGMA integrity_check").fetchone()[0]
                if run == 1:
                    probe = _probe_outcomes(db)
            finally:
                db.close()
            what = f"миграция на копии, запуск {run}"
            problems = ([f"нет колонок: {', '.join(missing)}"] if missing else [])
            if after != before:
                problems.append(f"число строк изменилось: {before} → {after}")
            if integrity != "ok":
                problems.append(f"integrity_check: {integrity}")
            results.append(s.fail(SECTION, what, "; ".join(problems)) if problems
                           else s.ok(SECTION, what, f"колонки есть, строк {before}, integrity ok"))
        results.append(s.fail(SECTION, "mark_outcome на копии", probe[1]) if probe[1]
                       else s.ok(SECTION, "mark_outcome на копии", probe[0]))
    return results


def _probe_outcomes(db) -> tuple[str, str]:
    """-> (описание, проблема). Берёт по одной реальной строке каждой таблицы (если есть), ставит исход на копии."""
    notes, problems = [], []
    for table, col, prefix in _TABLES:
        row = db.conn.execute(f"SELECT {col} FROM {table} LIMIT 1").fetchone()
        if row is None:
            notes.append(f"{table}: пусто, пропущено")
            continue
        vid = str(row[0])
        hh_clash = db.conn.execute("SELECT 1 FROM hh_applications WHERE vacancy_id=?", (vid,)).fetchone()
        tg_clash = vid.isdigit() and db.conn.execute("SELECT 1 FROM tg_vacancies WHERE id=?", (int(vid),)).fetchone()
        if not hh_clash and not tg_clash:
            if db.mark_outcome(vid, "reply") != "":
                problems.append(f"голый id {vid} попал не в пустоту")
        got = db.mark_outcome(prefix + vid, "interview")
        want = "habr" if table == "habr_vacancies" else "linkedin"
        if got != want:
            problems.append(f"{prefix}{vid}: ответ {got!r}, ждали {want!r}")
        if db.mark_outcome(prefix + "no-such-id", "reply") != "":
            problems.append(f"{prefix}no-such-id не должен находиться")
        notes.append(f"{table}: {prefix}{vid} → {got}")
    f = db.funnel("0000", "9999")
    if f["outcomes"]["interview"] < sum(1 for n in notes if "→" in n):
        problems.append(f"воронка не видит исходы: {f['outcomes']}")
    return "; ".join(notes), "; ".join(problems)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    from scripts import smoke_live_checks as s
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    res = check_145(s.load_install(root))
    print(s.format_report(res))
    raise SystemExit(s.exit_code(res))
