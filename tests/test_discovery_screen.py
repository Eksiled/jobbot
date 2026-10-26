"""Discovery: ручной скрининг не берёт больше пачки (N1 — корень FloodWait),
стоп на флуде. Тиринг «годного» канала — в test_channel_value (v2)."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import part_tg_monitor.discovery as discovery
from part_tg_monitor.discovery import screen_candidates, select_similar_seeds


def test_seed_keeps_only_hr_productive():
    # крипто-каналы в пуле (без HR-постов) не должны быть seed для similar
    channels = ["@job_in_hr", "@hamster_kombat", "@HR_remote", "@tapswapai"]
    productive = {"job_in_hr", "hr_remote"}
    assert select_similar_seeds(channels, productive) == ["@job_in_hr", "@HR_remote"]


def test_seed_fallback_when_none_productive():
    # свежая БД / нет продуктивных — не глохнем, берём все
    assert select_similar_seeds(["@a", "@b"], set()) == ["@a", "@b"]


def test_seed_case_insensitive():
    assert select_similar_seeds(["@JobInHR"], {"jobinhr"}) == ["@JobInHR"]


def _ctx(pool_n: int, monitoring: bool = True, flood_until: float = 0.0):
    db = SimpleNamespace(asked_limit=None)

    def get_candidates(status=None, limit=200):
        db.asked_limit = limit
        return [{"username": f"c{i}"} for i in range(min(pool_n, limit))]

    db.get_candidates = get_candidates
    dcfg = SimpleNamespace(max_candidates=150, screen_delay_seconds=[0, 0])
    app = SimpleNamespace(cfg=SimpleNamespace(discovery=dcfg))
    return SimpleNamespace(app=app, db=db, monitoring_active=monitoring,
                           tg_flood_until=flood_until)


def test_manual_screen_respects_limit(monkeypatch):
    """limit=10 при пуле 50 -> резолвим ровно 10 (раньше None -> max_candidates=150)."""
    calls = []

    async def fake_screen(ctx, username):
        calls.append(username)
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=50)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert ctx.db.asked_limit == 10
    assert len(calls) == 10
    assert len(res) == 10


def test_screen_stops_on_flood(monkeypatch):
    """Как только резолв упёрся в FloodWait — батч останавливается, не хаммерим дальше."""
    calls = []

    async def fake_screen(ctx, username):
        calls.append(username)
        if len(calls) == 3:
            return {"username": username, "status": "candidate", "flood": True}
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=50)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert len(calls) == 3        # остановились на флуде
    assert len(res) == 2          # flood-результат в выдачу не попадает


def test_screen_skipped_during_active_backoff():
    """Пока активен FloodWait-бэкофф — резолв не делаем вовсе."""
    ctx = _ctx(pool_n=50, flood_until=time.monotonic() + 1000)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert res == []
