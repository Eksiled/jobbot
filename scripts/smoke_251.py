"""Смоук #7 + #251 (анти-бан Telegram): единый гейт резолвов и ЛС только по опубликованному контакту.

Только офлайн: фейковый Telegram-клиент и фейковая пауза, БД боя — только `mode=ro`. Никаких вызовов Telegram и отправок.
Запуск: `python scripts/smoke_live_checks.py` (раздел «#7/#251») или `python scripts/smoke_251.py [корень установки]`.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#7/#251"


class _Meta:
    def __init__(self):
        self.meta = {}

    def get_meta(self, k):
        return self.meta.get(k)

    def set_meta(self, k, v):
        self.meta[k] = v

    def log(self, *a, **k):
        pass


def _ctx(cfg_resolve):
    cfg = NS(general=NS(timezone="UTC"), tg_resolve=cfg_resolve)
    return NS(db=_Meta(), app=NS(cfg=cfg), log=logging.getLogger("smoke251"), tg_flood_until=0.0)


async def _fake_sleep(_s):
    return None


def _gate_scenarios(cfg_resolve) -> list[str]:
    """Возвращает список нарушений (пусто = всё ок)."""
    from core.flood import in_flood_backoff
    from core.resolve_gate import (
        SRC_DISCOVERY,
        SRC_MONITOR_SENDER,
        SRC_OUTREACH,
        ResolveDeferred,
        ResolveGate,
        resolve_entity,
    )
    problems: list[str] = []

    # 1. сериализация + пауза из конфига между любыми источниками
    ctx = _ctx(cfg_resolve)
    sleeps: list[float] = []

    async def fake_sleep(s):
        sleeps.append(s)

    ctx.tg_resolve_gate = ResolveGate(rng=lambda lo, hi: hi, sleep=fake_sleep)
    state = {"active": 0, "peak": 0}

    async def get_entity(_t):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0)
        state["active"] -= 1
        return object()

    client = NS(get_entity=get_entity)

    async def many():
        await asyncio.gather(*(resolve_entity(ctx, client, f"u{i}", s) for i, s in
                               enumerate((SRC_OUTREACH, SRC_DISCOVERY, SRC_MONITOR_SENDER))))

    asyncio.run(many())
    if state["peak"] != 1:
        problems.append(f"резолвы шли параллельно (пик {state['peak']})")
    if len(sleeps) != 2 or any(s > cfg_resolve.gap_seconds[1] for s in sleeps):
        problems.append(f"пауза между резолвами не выдержана: {sleeps}")

    # 2. бюджет: фон упирается раньше, аутрич — в резерв; отказ без сети
    ctx = _ctx(cfg_resolve)
    ctx.tg_resolve_gate = ResolveGate(rng=lambda lo, hi: 0, sleep=_fake_sleep)
    client = NS(get_entity=AsyncMock(return_value=object()))
    cap, reserve = cfg_resolve.daily_cap, cfg_resolve.interactive_reserve

    async def budget():
        for i in range(cap - reserve):
            await resolve_entity(ctx, client, f"b{i}", SRC_DISCOVERY)
        try:
            await resolve_entity(ctx, client, "bx", SRC_DISCOVERY)
            problems.append("фон превысил свой потолок бюджета")
        except ResolveDeferred:
            pass
        for i in range(reserve):
            await resolve_entity(ctx, client, f"o{i}", SRC_OUTREACH)
        try:
            await resolve_entity(ctx, client, "ox", SRC_OUTREACH)
            problems.append("общий суточный бюджет превышен")
        except ResolveDeferred:
            pass

    asyncio.run(budget())
    if client.get_entity.await_count != cap:
        problems.append(f"сетевых вызовов {client.get_entity.await_count}, ожидалось {cap}")

    # 3. FloodWait одного места тормозит все (без сети)
    ctx = _ctx(cfg_resolve)
    ctx.tg_resolve_gate = ResolveGate(rng=lambda lo, hi: 0, sleep=_fake_sleep)

    class FloodWaitError(Exception):
        seconds = 60

    bad = NS(get_entity=AsyncMock(side_effect=FloodWaitError()))
    good = NS(get_entity=AsyncMock(return_value=object()))

    async def flood():
        try:
            await resolve_entity(ctx, bad, "a", SRC_DISCOVERY)
        except FloodWaitError:
            pass
        for src in (SRC_OUTREACH, SRC_MONITOR_SENDER, SRC_DISCOVERY):
            try:
                await resolve_entity(ctx, good, "b", src)
                problems.append(f"{src}: резолв прошёл во время FloodWait")
            except ResolveDeferred:
                pass

    asyncio.run(flood())
    if not in_flood_backoff(ctx) or good.get_entity.await_count:
        problems.append("общий бэкофф не поставлен или была сеть")
    return problems


def _outreach_no_contact() -> list[str]:
    """Вакансия без опубликованного контакта и без автора -> `no_contact`, ничего не резолвится и не отправляется."""
    import part_tg_outreach as outreach
    problems: list[str] = []
    updates: dict = {}
    db = NS(get_meta=lambda k: None, set_meta=lambda *a: None,
            get_tg_vacancy=lambda _id: {"outreach_status": None},
            update_tg_vacancy=lambda _id, **f: updates.update(f))
    client = NS(get_entity=AsyncMock(), send_message=AsyncMock(), send_file=AsyncMock())
    cfg = NS(general=NS(timezone="UTC"), tg_outreach=NS(daily_limit=15), tg_resolve=None)
    ctx = NS(db=db, app=NS(cfg=cfg), log=logging.getLogger("smoke251"), notifier=NS(send=AsyncMock()),
             tg_client=client, tg_flood_until=0.0)
    vacancy = {"id": 1, "apply_method": "telegram", "origin_kind": "user", "outreach_status": None,
               "recruiter_contact": "mail: hr@example.com", "sender_username": None, "apply_url": None}
    asyncio.run(outreach._prepare(ctx, vacancy))
    if updates.get("outreach_status") != "no_contact":
        problems.append(f"статус {updates.get('outreach_status')!r}, ожидался no_contact")
    if client.get_entity.await_count or client.send_message.await_count or client.send_file.await_count:
        problems.append("была сеть/отправка без опубликованного контакта")
    return problems


def _author_fallback_count(db_path: Path) -> tuple[int, int, int]:
    """(всего TG-вакансий, адресат только из автора поста, из них отправлено) — БД `mode=ro`."""
    from part_tg_outreach.routing import target_username
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT recruiter_contact, sender_username, outreach_status FROM tg_vacancies "
                            "WHERE apply_method='telegram'").fetchall()
    finally:
        conn.close()
    only_author = [r for r in rows if not target_username(r[0], None) and target_username(r[0], r[1])]
    return len(rows), len(only_author), sum(1 for r in only_author if r[2] == "sent")


def check_251(install) -> list:
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "смоук гейта резолвов и аутрича", "конфиг установки не загрузился")]
    cfg = getattr(install.cfg, "tg_resolve", None)
    if cfg is None:
        return [s.fail(SECTION, "tg_resolve в конфиге", "секции нет в модели конфига")]
    results = []
    bad = _gate_scenarios(cfg)
    results.append(s.fail(SECTION, "гейт: замок/пауза/бюджет/FloodWait", "; ".join(bad)) if bad else s.ok(
        SECTION, "гейт: замок/пауза/бюджет/FloodWait",
        f"3 сценария офлайн (пауза {cfg.gap_seconds}, бюджет {cfg.daily_cap}, резерв аутрича {cfg.interactive_reserve})"))
    bad = _outreach_no_contact()
    results.append(s.fail(SECTION, "аутрич: нет контакта -> no_contact, без сети", "; ".join(bad)) if bad else s.ok(
        SECTION, "аутрич: нет контакта -> no_contact, без сети", "резолв и отправка не вызваны"))
    db_path = Path(install.root) / "data" / "db.sqlite"
    if db_path.is_file():
        try:
            total, fallback, sent = _author_fallback_count(db_path)
            results.append(s.ok(SECTION, "#251(1): адресат только из автора поста — автопилот их не пишет (БД mode=ro)",
                                f"{fallback} из {total} TG-вакансий; из них отправлено {sent}"))
        except sqlite3.Error as exc:
            results.append(s.skip(SECTION, "#251(1): адресат из автора поста", f"БД не прочитана: {type(exc).__name__}"))
    else:
        results.append(s.skip(SECTION, "#251(1): адресат из автора поста", "базы нет"))
    return results


if __name__ == "__main__":
    from scripts import smoke_live_checks as live
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    for res in check_251(live.load_install(root)):
        print(res.line())
