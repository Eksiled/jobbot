"""Смоук #116: авто-пинг молчащему рекрутёру — только чтение, отправок нет.

Офлайн (всегда): отбор по чистому правилу (3 дня тишины, один пинг, ответ/исход блокируют), проверка фразы кодом
(длина, язык, цифры/ссылки/имена), классификатор «ссылка» → собес (кроме «ссылку на резюме/CV/портфолио/LinkedIn»).
На КОПИИ боевой БД (backup API из `mode=ro`, миграция `ping_*` на копии): отбор кандидатов `_targets` и фразы `make_phrase`
БЕЗ Telegram-клиента (`tg_client=None`); тишина в копии конфига ослаблена, граница «после запуска» отодвинута, чтобы показать фразы на
реальных аутричах; проверяется: `ping_count` не изменился, фразы проходят кодовую проверку и на языке аутрича.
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#116"
MAX_LLM_CALLS = 10
SAMPLES = 8
NL = chr(10)


def _offline(s) -> list:
    from part_tg_outreach.autoping import PingRow, eligible_pings, phrase_problem
    from part_tg_outreach.replies import has_link_word
    now = datetime.now(UTC)

    def iso(days):
        return (now - timedelta(days=days)).isoformat()

    def pick(rows, **kw):
        return eligible_pings(rows, set(kw.pop("replied", ())), now, silence_days=3, max_pings=1, not_before=iso(30))

    probes = (
        ("тишина 4 дня → пинг", len(pick([PingRow(1, "a", iso(4))])) == 1),
        ("тишина 2 дня → нет", not pick([PingRow(1, "a", iso(2))])),
        ("уже пинговали → нет", not pick([PingRow(1, "a", iso(9), 1, iso(6))])),
        ("любой ответ (reply) → нет", not pick([PingRow(1, "a", iso(5), outcome="reply")])),
        ("ответ по данным сканера → нет", not pick([PingRow(1, "a", iso(5))], replied={"a"})),
        ("интервью/оффер/отказ → нет", all(not pick([PingRow(1, "a", iso(5), outcome=o)]) for o in ("interview", "offer", "reject"))),
        ("фраза «Актуально?» годна", phrase_problem("Добрый день! Актуально?", True, "Здравствуйте, рекрутёр", 80) is None),
        ("фраза с тире отклонена", phrase_problem("Актуально? — жду", True, "Здравствуйте", 80) is not None),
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
        return results + [s.skip(SECTION, "отбор и фразы на копии БД", "конфиг установки не загрузился")]
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return results + [s.skip(SECTION, "отбор и фразы на копии БД", "базы нет — бот ещё не запускался")]
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke116_", ignore_cleanup_errors=True) as tmpname:
        dest = Path(tmpname) / "copy.sqlite"
        try:
            copy_db(db_path, dest)
        except sqlite3.Error as exc:
            return results + [s.skip(SECTION, "отбор и фразы на копии БД", f"занята/не читается: {type(exc).__name__}")]
        return results + _on_copy(install, s, dest)


def _build_textgen(install, calls):
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None,
                        country_names_ru=install.cfg.onboard_form.country_names_ru,
                        country_groups=install.cfg.scoring_v2.country_groups)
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


def _on_copy(install, s, dest: Path) -> list:
    from core.db import DB
    db = DB(dest)
    try:
        return _check_copy(install, s, db)
    finally:
        db.conn.close()


def _check_copy(install, s, db) -> list:
    from datetime import UTC, datetime

    from core.letter_lang import is_russian
    from part_tg_outreach.autoping import phrase_problem
    from part_tg_outreach.autoping_io import STARTED_KEY, _profile_of, _targets, make_phrase
    before = {r["id"]: r["ping_count"] for r in db.conn.execute("SELECT id, ping_count FROM tg_vacancies")}
    if not db.tg_autoping_rows():
        return [s.skip(SECTION, "отбор и фразы на копии БД", "в БД нет отправленных ботом ЛС-аутричей с опубликованным контактом")]
    cfg = install.cfg.model_copy(deep=True)
    cfg.tg_outreach.autoping.silence_days = 0.001        # ослаблено, чтобы показать фразы на реальных аутричах
    calls = {"n": 0}
    live = os.environ.get("JOBBOT_SMOKE_LLM") == "1"
    gen = _build_textgen(install, calls) if live else None
    app = SimpleNamespace(cfg=cfg, profile=next(iter(install.profiles.values()), None), profiles=install.profiles)
    app.profile_for = lambda key: install.profiles.get(key) or app.profile
    ctx = SimpleNamespace(db=db, app=app, log=logging.getLogger("smoke116"), textgen=gen, tg_client=None,
                          notifier=None, tg_flood_until=0.0)
    db.set_meta(STARTED_KEY, "2000-01-01T00:00:00+00:00")  # граница «после запуска» на копии отодвинута
    try:
        targets = _targets(ctx, datetime.now(UTC), "2000-01-01T00:00:00+00:00")[:SAMPLES]
        lines, problems = [], []
        for target, row, username in targets:
            outreach = row["outreach_text"] or ""
            phrase, source = asyncio.run(make_phrase(ctx, _profile_of(ctx, row), outreach))
            issue = phrase_problem(phrase, is_russian(outreach), outreach, cfg.tg_outreach.autoping.max_chars) if phrase else "нет фразы"
            if issue:
                problems.append(f"{username}: {issue}")
            lines.append(f"• {username}, тишина {target.silent_days:.0f} дн.: «{phrase}» ({source})")
    except Exception as exc:  # noqa: BLE001 — сбой = строка в отчёте
        return [s.fail(SECTION, "отбор и фразы на копии БД", f"{type(exc).__name__}: {exc}")]
    after = {r["id"]: r["ping_count"] for r in db.conn.execute("SELECT id, ping_count FROM tg_vacancies")}
    if before != after:
        problems.append("ping_count изменился")
    if not lines:
        return [s.skip(SECTION, "отбор и фразы на копии БД", "кандидатов нет (все ответили / контакты не опубликованы)")]
    detail = (f"фраз {len(lines)}, вызовов нейросети {calls['n']}, режим {'нейросеть' if live else 'запасные фразы'}"
              + NL + NL.join(lines))
    path = os.environ.get("JOBBOT_SMOKE_116_REPORT")
    if path:
        try:
            Path(path).write_text("# #116: фразы авто-пинга на копии БД" + NL + NL + detail + NL, encoding="utf-8")
            detail += NL + f"отчёт: {path}"
        except OSError as exc:
            detail += NL + f"отчёт не записан ({type(exc).__name__})"
    ok = not problems
    return [(s.ok if ok else s.fail)(SECTION, "отбор и фразы на копии БД: telegram не вызывался, ping_count не менялся, фразы проходят проверку кодом",
                                     detail + ("" if ok else NL + NL.join(problems)))]
