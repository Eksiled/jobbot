"""Discovery: ручной скрининг не берёт больше пачки (N1 — корень FloodWait),
стоп на флуде, и единый предикат «годного» канала (_is_good)."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import part_tg_monitor.discovery as discovery
from part_tg_monitor.discovery import _is_good, screen_candidates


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


def test_is_good_predicate():
    dcfg = SimpleNamespace(min_relevance_rate=0.15, min_relevant_posts=2, min_subscribers=500)
    # проходит по доле релевантных
    assert _is_good({"relevance_rate": 0.2, "relevant_posts": 1, "subscribers": 1000}, dcfg)
    # проходит по абсолютному числу релевантных постов
    assert _is_good({"relevance_rate": 0.0, "relevant_posts": 3, "subscribers": 1000}, dcfg)
    # ниже порога и по доле, и по числу постов -> не годен
    assert not _is_good({"relevance_rate": 0.1, "relevant_posts": 1, "subscribers": 1000}, dcfg)
    # мало подписчиков -> не годен даже при хорошей релевантности
    assert not _is_good({"relevance_rate": 0.5, "relevant_posts": 5, "subscribers": 100}, dcfg)
    # subscribers неизвестны (None) -> по подписчикам не отсекаем
    assert _is_good({"relevance_rate": 0.5, "relevant_posts": 5, "subscribers": None}, dcfg)
