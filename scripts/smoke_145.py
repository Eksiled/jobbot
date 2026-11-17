"""Смоук #145 (/responded для Хабра и LinkedIn): миграция `outcome`/`outcome_at` на КОПИИ боевой БД.

Только чтение боевой БД: копия через backup API из `mode=ro` во временный каталог, без сети и без записей в `data/`.
Проверяет: колонки появились после `DB()`; повторный `DB()` не ломает миграцию; число строк в `habr_vacancies` /
`linkedin_vacancies` не изменилось; `PRAGMA integrity_check` = ok; на копии `mark_outcome('habr:<id>'|'li:<id>')`
попадает в воронку, а голый id Хабр/LinkedIn не трогает.
Обработчики `/responded` и `/metrics` — НАСТОЯЩИЕ (`core.metrics.setup` с фейковым диспетчером) на копии БД с реальными id
Хабра/LinkedIn: ответ «✅ …», исход записан в копии, в тексте `/metrics` число собесов выросло ровно на отмеченные, строки TG/HH не изменились.
Подключение — `scripts/smoke_live_checks.py` (раздел «#145»).
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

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
        results += _handlers(install, dest, s)
    return results


class _Dp:
    """Фейковый диспетчер: запоминает обработчики сообщений по имени команды."""

    def __init__(self):
        self.handlers = {}
        self.message = SimpleNamespace(register=self._register)

    def _register(self, handler, flt):
        for command in getattr(flt, "commands", ()):
            self.handlers[str(command)] = handler


class _Msg:
    def __init__(self, text):
        self.text, self.answers = text, []

    async def answer(self, text, **_kw):
        self.answers.append(text)


def _interviews(text: str) -> int | None:
    import re
    m = re.search(r"Собесы: всего (\d+)", text)
    return int(m.group(1)) if m else None


def _handlers(install, dest: Path, s) -> list:
    """Настоящие `/responded` и `/metrics` на копии: реальные id Хабра/LinkedIn без исхода (берутся из БД, не из кода)."""
    from core import metrics
    from core.db import DB
    what = "обработчики /responded + /metrics на копии"
    db = DB(dest)
    try:
        picks = []
        for table, col, prefix, word in (("habr_vacancies", "habr_id", "habr:", "interview"),
                                         ("linkedin_vacancies", "linkedin_id", "li:", "reply")):
            row = db.conn.execute(f"SELECT {col} FROM {table} WHERE outcome IS NULL ORDER BY id DESC LIMIT 1").fetchone()
            if row is not None:
                picks.append((prefix + str(row[0]), word, table))
        if not picks:
            return [s.skip(SECTION, what, "в копии нет вакансий Хабра/LinkedIn без исхода")]
        dp = _Dp()
        ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=install.cfg), notifier=SimpleNamespace(dp=dp),
                              log=SimpleNamespace(info=lambda *a, **k: None, exception=lambda *a, **k: None))
        asyncio.run(metrics.setup(ctx))
        if not {"responded", "metrics"} <= set(dp.handlers):
            return [s.fail(SECTION, what, f"не зарегистрированы команды: {sorted(dp.handlers)}")]

        def run(command: str, text: str) -> _Msg:
            msg = _Msg(text)
            asyncio.run(dp.handlers[command](msg))
            return msg

        before = run("metrics", "/metrics").answers[0]
        problems, notes = [], []
        for vac_id, word, table in picks:
            reply = run("responded", f"/responded {vac_id} {word}").answers[0]
            col = "habr_id" if table == "habr_vacancies" else "linkedin_id"
            stored = db.conn.execute(f"SELECT outcome, outcome_at FROM {table} WHERE {col}=?", (vac_id.split(":", 1)[1],)).fetchone()
            if not reply.startswith("✅") or f"#{vac_id}" not in reply:
                problems.append(f"{vac_id}: ответ {reply!r}")
            if stored is None or stored[0] != word or not stored[1]:
                problems.append(f"{vac_id}: в копии исход {tuple(stored) if stored else None}")
            notes.append(f"{vac_id} {word} → «{reply}»")
        after = run("metrics", "/metrics").answers[0]
        changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines(), strict=False) if a != b]
        if len(before.splitlines()) != len(after.splitlines()):
            problems.append("число строк /metrics изменилось")
        # «по дням»: `TG ../.. · HH ..м/..откл · отв N` — «отв» (ответили) от исходов Хабра/LinkedIn меняться вправе, TG/HH — нет
        hh_tg = [a for a, b in changed if a.startswith(("📥 TG", "🟥 HH"))
                 or (": TG " in a and a.split(" · отв")[0] != b.split(" · отв")[0])]
        if hh_tg:
            problems.append(f"изменились строки TG/HH: {hh_tg}")
        want = sum(1 for _, w, _ in picks if w == "interview")
        got = (_interviews(after) or 0) - (_interviews(before) or 0)
        if got != want:
            problems.append(f"собесов в /metrics +{got}, ждали +{want}")
        outcome_line = next((b for _, b in changed if b.startswith("   отдельно") or "→ ответили" in b), "")
        if not changed:
            problems.append("текст /metrics не изменился вообще")
        detail = "; ".join(notes) + f"; строк /metrics изменилось {len(changed)} (только воронка исходов), собесов +{got}"
        extra = f"\n{outcome_line}" if outcome_line else ""
        return [s.fail(SECTION, what, "; ".join(problems)) if problems else s.ok(SECTION, what, detail + extra)]
    finally:
        db.close()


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
