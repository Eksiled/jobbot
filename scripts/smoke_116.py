"""Смоук #116: авто-пинг молчащему рекрутёру — только чтение, отправок нет.

Офлайн (всегда): отбор по чистому правилу (3 дня тишины, один пинг, ответ/исход блокируют), проверка фразы кодом
(длина, язык, цифры/ссылки/имена), классификатор «ссылка» → собес (кроме «ссылку на резюме/CV/портфолио/LinkedIn»).
На КОПИИ боевой БД (backup API из `mode=ro`, миграция `ping_*` на копии): тень авто-пинга `autoping_tick` с фейковым
уведомлением и БЕЗ Telegram-клиента (`tg_client=None` — любая попытка отправки упала бы); пороги в копии конфига ослаблены
(тишина ~0, возраст 10 лет), чтобы тень показала фразы на реальных аутричах; проверяется: ничего не отправлено, `ping_count`
не изменился, фразы проходят кодовую проверку и на языке аутрича.
Живая часть (только при `JOBBOT_SMOKE_LLM=1`, платные вызовы нейросети установки, ≤ 10): фразы пишет нейросеть
(`classify_short`) в манере человека (голос из копии БД). Без переменной — запасные фразы (0 вызовов).
Фразы (по одной на реальный аутрич) печатаются в деталях; в файл — только если задан `JOBBOT_SMOKE_116_REPORT`.
Подключение — `scripts/smoke_live_checks.py` (раздел «#116»).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#116"
MAX_LLM_CALLS = 10
SAMPLES = 8


def _offline(s) -> list:
    from part_tg_outreach.autoping import PingRow, eligible_pings, phrase_problem
    from part_tg_outreach.replies import has_link_word
    now = datetime.now(UTC)

    def iso(days):
        return (now - timedelta(days=days)).isoformat()

    def pick(rows, **kw):
        return eligible_pings(rows, set(kw.pop("replied", ())), now, silence_days=3, max_pings=1, max_age_days=14)

    probes = (
        ("тишина 4 дня → пинг", len(pick([PingRow(1, "a", iso(4))])) == 1),
        ("тишина 2 дня → нет", not pick([PingRow(1, "a", iso(2))])),
        ("уже пинговали → нет", not pick([PingRow(1, "a", iso(9), 1, iso(6))])),
        ("любой ответ (reply) → нет", not pick([PingRow(1, "a", iso(5), outcome="reply")])),
        ("ответ по данным сканера → нет", not pick([PingRow(1, "a", iso(5))], replied={"a"})),
        ("интервью/оффер/отказ → нет", all(not pick([PingRow(1, "a", iso(5), outcome=o)]) for o in ("interview", "offer", "reject"))),
        ("фраза «Актуально?» годна", phrase_problem("Добрый день! Актуально?", True, "Здравствуйте, рекрутёр", 80) is None),
        ("фраза с ссылкой отклонена", phrase_problem("Актуально? https://x.io", True, "Здравствуйте", 80) is not None),
        ("фраза не на языке аутрича отклонена", phrase_problem("Is it relevant?", True, "Здравствуйте", 80) is not None),
        ("«ссылка» = собес", has_link_word("Вот ссылка на встречу")),
        ("«ссылку на резюме» ≠ собес", not has_link_word("Пришлите ссылку на ваше резюме")),
    )
    bad = [what for what, good in probes if not good]
    return [s.fail(SECTION, "правила авто-пинга (офлайн)", "; ".join(bad)) if bad
            else s.ok(SECTION, "правила авто-пинга (офлайн)", f"{len(probes)} сценариев")]


def check_116(install) -> list:
    from scripts import smoke_live_checks as s
    from scripts.smoke_180 import copy_db
    results = _offline(s)
    if install is None:
        return results + [s.skip(SECTION, "тень на копии БД", "конфиг установки не загрузился")]
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return results + [s.skip(SECTION, "тень на копии БД", "базы нет — бот ещё не запускался")]
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke116_", ignore_cleanup_errors=True) as tmpname:
        dest = Path(tmpname) / "copy.sqlite"
        try:
            copy_db(db_path, dest)
        except sqlite3.Error as exc:
            return results + [s.skip(SECTION, "тень на копии БД", f"занята/не читается: {type(exc).__name__}")]
        return results + _shadow(install, s, dest)


def _build_textgen(install, calls):
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        return None
    gen.fallback = None
    real = gen.classify_short

    def counted(prompt, max_tokens=20):
        if calls["n"] >= MAX_LLM_CALLS:
            raise RuntimeError("смоук: лимит вызовов нейросети исчерпан")
        calls["n"] += 1
        return real(prompt, max_tokens)
    gen.classify_short = counted
    return gen


def _shadow(install, s, dest: Path) -> list:
    from core.db import DB
    db = DB(dest)
    try:
        return _shadow_on(install, s, db)
    finally:
        db.conn.close()


def _shadow_on(install, s, db) -> list:
    from core.letter_lang import is_russian
    from part_tg_outreach.autoping import phrase_problem
    from part_tg_outreach.autoping_io import autoping_tick
    before = {r["id"]: r["ping_count"] for r in db.conn.execute("SELECT id, ping_count FROM tg_vacancies")}
    sent_rows = db.tg_autoping_rows()
    if not sent_rows:
        return [s.skip(SECTION, "тень на копии БД", "в БД нет отправленных ботом ЛС-аутричей с опубликованным контактом")]
    cfg = install.cfg.model_copy(deep=True)
    cfg.general.autopilot.tg_autoping_mode = "shadow"
    cfg.tg_outreach.autopilot_quiet_start = cfg.tg_outreach.autopilot_quiet_end = 0
    cfg.tg_outreach.autoping.silence_days = 0.001
    cfg.tg_outreach.autoping.max_age_days = 3650
    cfg.tg_outreach.autoping.daily_limit = SAMPLES
    calls = {"n": 0}
    live = os.environ.get("JOBBOT_SMOKE_LLM") == "1"
    gen = _build_textgen(install, calls) if live else None
    app = SimpleNamespace(cfg=cfg, profile=next(iter(install.profiles.values()), None), profiles=install.profiles)
    app.profile_for = lambda key: install.profiles.get(key) or app.profile
    sent = []
    notifier = SimpleNamespace(send=AsyncMock(side_effect=lambda text, **kw: sent.append(text)))
    ctx = SimpleNamespace(db=db, app=app, log=logging.getLogger("smoke116"), textgen=gen, tg_client=None,
                          notifier=notifier, tg_flood_until=0.0)
    try:
        asyncio.run(autoping_tick(ctx))
    except Exception as exc:  # noqa: BLE001 — сбой = строка в отчёте
        return [s.fail(SECTION, "тень на копии БД", f"{type(exc).__name__}: {exc}")]
    after = {r["id"]: r["ping_count"] for r in db.conn.execute("SELECT id, ping_count FROM tg_vacancies")}
    lines = [ln for text in sent for ln in text.splitlines() if ln.startswith("• ")]
    if not lines:
        return [s.skip(SECTION, "тень на копии БД", "кандидатов нет (все ответили / контакты не опубликованы) или нет фраз")]
    problems = []
    if before != after:
        problems.append("ping_count изменился в тени")
    by_user = {}
    for row in sent_rows:
        by_user.setdefault((row["recruiter_contact"] or "").lower(), row)
    for ln in lines:
        phrase = ln.split("«")[-1].split("»")[0] if "«" in ln else ""
        user = ln[2:].split(" ")[0].lower()
        row = next((r for k, r in by_user.items() if user in k), None)
        outreach = (row["outreach_text"] if row else "") or ""
        issue = phrase_problem(phrase, is_russian(outreach), outreach, cfg.tg_outreach.autoping.max_chars)
        if issue:
            problems.append(f"{user}: {issue}")
    detail = f"фраз {len(lines)}, вызовов нейросети {calls['n']}, режим {'нейросеть' if live else 'запасные фразы'}\n" + "\n".join(lines)
    path = os.environ.get("JOBBOT_SMOKE_116_REPORT")
    if path:
        try:
            Path(path).write_text("# #116: тень авто-пинга на копии БД\n\n" + detail + "\n", encoding="utf-8")
            detail += f"\nотчёт: {path}"
        except OSError as exc:
            detail += f"\nотчёт не записан ({type(exc).__name__})"
    return [(s.fail if problems else s.ok)(SECTION, "тень авто-пинга на копии БД: ничего не отправлено, фразы проходят проверку кодом",
                                           detail + (("\n" + "\n".join(problems)) if problems else ""))]
