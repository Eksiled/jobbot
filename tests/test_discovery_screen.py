"""Discovery: ручной скрининг не берёт больше пачки (N1 — корень FloodWait),
стоп на флуде. Тиринг «годного» канала — в test_channel_value (v2)."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import part_tg_monitor.discovery as discovery
from part_tg_monitor.discovery import screen_candidates


def _ctx(pool_n: int, monitoring: bool = True, flood_until: float = 0.0,
         daily_budget: int = 20):
    db = SimpleNamespace(asked_limit=None, resolves_used=0)

    def get_candidates(status=None, limit=200):
        db.asked_limit = limit
        return [{"username": f"c{i}"} for i in range(min(pool_n, limit))]

    db.get_candidates = get_candidates
    def reserve_resolve(_since, daily_cap, _username):
        if db.resolves_used >= min(daily_cap, daily_budget):
            return False, db.resolves_used
        db.resolves_used += 1
        return True, db.resolves_used

    db.reserve_discovery_screen_resolve = reserve_resolve
    dcfg = SimpleNamespace(max_candidates=150, screen_delay_seconds=[0, 0],
                           screen_resolve_daily_cap=daily_budget)
    app = SimpleNamespace(cfg=SimpleNamespace(discovery=dcfg,
                                              general=SimpleNamespace(timezone="UTC")))
    return SimpleNamespace(app=app, db=db, monitoring_active=monitoring,
                           tg_flood_until=flood_until,
                           log=SimpleNamespace(info=lambda *args: None))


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


def test_screen_candidates_share_daily_resolve_budget(monkeypatch):
    calls = []

    async def fake_screen(ctx, username):
        calls.append(username)
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=50, daily_budget=3)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert len(calls) == 3
    assert len(res) == 3
    assert ctx.db.resolves_used == 3


def test_screen_skipped_during_active_backoff():
    """Пока активен FloodWait-бэкофф — резолв не делаем вовсе."""
    ctx = _ctx(pool_n=50, flood_until=time.monotonic() + 1000)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert res == []


class _MetaDB:
    """In-memory заглушка meta-таблицы (similar-троттл персистит сюда)."""
    def __init__(self):
        self._m = {}

    def get_meta(self, key):
        return self._m.get(key)

    def set_meta(self, key, value):
        self._m[key] = value


def _similar_ctx(client, channels, flood_until=0.0):
    dcfg = SimpleNamespace(similar_source_cap=10, similar_every_hours=6)
    app = SimpleNamespace(cfg=SimpleNamespace(
        discovery=dcfg, tg_monitor=SimpleNamespace(channels=channels)))
    return SimpleNamespace(tg_client=client, db=_MetaDB(), app=app,
                           monitoring_active=True, tg_flood_until=flood_until,
                           log=SimpleNamespace(warning=lambda *a: None, info=lambda *a: None))


def test_similar_halts_and_sets_backoff_on_flood(monkeypatch):
    class FloodWaitError(Exception):
        seconds = 120

    class Client:
        calls = 0

        async def get_entity(self, channel):
            self.calls += 1
            raise FloodWaitError()

    async def no_sleep(_):
        return None
    monkeypatch.setattr(discovery.asyncio, "sleep", no_sleep)
    client = Client()
    ctx = _similar_ctx(client, ["@one", "@two", "@three"])

    result = asyncio.run(discovery.harvest_similar(ctx))

    assert result == {"checked": 0, "added": 0, "flood": True}
    assert client.calls == 1
    assert ctx.tg_flood_until > time.monotonic()


def test_similar_makes_no_requests_during_existing_flood():
    class Client:
        async def get_entity(self, _channel):
            raise AssertionError("must not resolve during FloodWait")

    ctx = _similar_ctx(Client(), ["@one"], flood_until=time.monotonic() + 1000)
    assert asyncio.run(discovery.harvest_similar(ctx)) == {
        "checked": 0, "added": 0, "skipped": True}


def test_similar_stops_if_backoff_starts_during_resolve():
    class Client:
        async def get_entity(self, _channel):
            ctx.tg_flood_until = time.monotonic() + 1000
            return object()
        async def __call__(self, _request):
            raise AssertionError("must not request recommendations during FloodWait")

    ctx = _similar_ctx(Client(), ["@one"])
    assert asyncio.run(discovery.harvest_similar(ctx)) == {
        "checked": 0, "added": 0, "skipped": True}


def test_llm_error_leaves_candidate_for_retry(monkeypatch):
    class FakeChannel:
        broadcast = True
        title = "Test"
        participants_count = 1000

    class Client:
        async def get_entity(self, _):
            return FakeChannel()

        async def get_messages(self, *_args, **_kwargs):
            return [SimpleNamespace(message="HR remote recruiter"),
                    SimpleNamespace(message="Recruiter remote")]

    class BrokenLLM:
        calls = 0

        def relevance(self, *_args):
            self.calls += 1
            raise TimeoutError("LLM unavailable")

    saved = {}
    monkeypatch.setattr(discovery, "Channel", FakeChannel)
    monkeypatch.setattr(discovery, "keyword_match", lambda *_: ("pass", ["hr"], []))
    monkeypatch.setattr(discovery, "work_format", lambda _: "remote")
    monkeypatch.setattr(discovery, "has_relocation", lambda _: False)
    monkeypatch.setattr(discovery.channel_value, "count_domain_posts", lambda *_: 0)
    monkeypatch.setattr(discovery.channel_value, "value_score",
                        lambda **kw: float(kw["relevant_posts"]))
    monkeypatch.setattr(discovery.channel_value, "classify_tier", lambda *_: "skip")
    dcfg = SimpleNamespace(screen_posts=10, value_domain_keywords=[])
    filt = SimpleNamespace(keywords=[], stop_words=[], role_exclude=[], require_remote=True)
    db = SimpleNamespace(update_candidate=lambda _u, **kw: saved.update(kw))
    llm = BrokenLLM()
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(filter=filt), discovery=dcfg), profile={}),
        tg_client=Client(), textgen=llm, db=db,
        log=SimpleNamespace(warning=lambda *args: None),
    )

    result = asyncio.run(discovery.screen_channel(ctx, "test_channel"))

    assert result == {"username": "test_channel", "status": "candidate", "retry": True}
    assert saved == {}
    assert llm.calls == 1


def test_message_flood_wait_keeps_candidate_validity_unknown(monkeypatch):
    class FloodWaitError(Exception):
        seconds = 300

    class FakeChannel:
        broadcast = True
        title = "Test"
        participants_count = 1000

    class Client:
        async def get_entity(self, _):
            return FakeChannel()

        async def get_messages(self, *_args, **_kwargs):
            raise FloodWaitError()

    updates = []
    monkeypatch.setattr(discovery, "Channel", FakeChannel)
    dcfg = SimpleNamespace(screen_posts=10)
    filt = SimpleNamespace()
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(filter=filt), discovery=dcfg)),
        tg_client=Client(), tg_flood_until=0.0,
        db=SimpleNamespace(update_candidate=lambda u, **kw: updates.append((u, kw))),
        log=SimpleNamespace(warning=lambda *args: None),
    )

    result = asyncio.run(discovery.screen_channel(ctx, "test_channel"))

    assert result == {"username": "test_channel", "status": "candidate", "flood": True}
    assert updates == []
    assert ctx.tg_flood_until > time.monotonic()


def test_transient_resolve_error_keeps_candidate(monkeypatch):
    class Client:
        async def get_entity(self, _):
            raise TimeoutError("temporary network issue")

    updates = []
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(filter=SimpleNamespace(
                keywords=[], stop_words=[], role_exclude=[])),
            discovery=SimpleNamespace(screen_posts=10))),
        tg_client=Client(),
        db=SimpleNamespace(update_candidate=lambda u, **kw: updates.append((u, kw))),
        log=SimpleNamespace(warning=lambda *args: None),
    )

    result = asyncio.run(discovery.screen_channel(ctx, "test_channel"))

    assert result == {"username": "test_channel", "status": "candidate", "retry": True}
    assert updates == []
