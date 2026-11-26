from types import SimpleNamespace
from unittest.mock import Mock

from core.db import DB
from part_tg_monitor.discovery import _similar_begin, _similar_flood


def test_similar_interval_and_persisted_flood(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    ctx = SimpleNamespace(db=db, log=Mock(), tg_flood_until=0,
                          app=SimpleNamespace(cfg=SimpleNamespace(discovery=SimpleNamespace(similar_every_hours=6))))
    monkeypatch.setattr('part_tg_monitor.discovery.time.time', lambda: 100000)
    assert _similar_begin(ctx)
    assert not _similar_begin(ctx)
    _similar_flood(ctx, 10)
    assert db.get_meta('similar_flood_count') == '1'
    assert db.get_meta('tg_flood_until_utc')
    _similar_flood(ctx, 10)
    assert db.get_meta('similar_flood_count') == '2'
    db.close()

def test_harvest_cap_interval_and_flood(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from part_tg_monitor.discovery import harvest_similar
    class Client:
        def __init__(self):
            self.get_entity = AsyncMock(side_effect=lambda channel: channel)
        async def __call__(self, request):
            return SimpleNamespace(chats=[])
    db = DB(tmp_path / 'db.sqlite')
    client = Client()
    cfg = SimpleNamespace(discovery=SimpleNamespace(similar_every_hours=6, similar_source_cap=5),
                          tg_monitor=SimpleNamespace(call_timeout_seconds=30, channels=[f'channel{i}' for i in range(8)]))
    ctx = SimpleNamespace(db=db, log=Mock(), tg_flood_until=0, monitoring_active=True,
                          app=SimpleNamespace(cfg=cfg), tg_client=client)
    monkeypatch.setattr('part_tg_monitor.discovery.asyncio.sleep', AsyncMock())
    async def run():
        result = await harvest_similar(ctx)
        assert result['checked'] == 5
        assert (await harvest_similar(ctx))['skipped']
        db.set_meta('similar_last_started', '0')
        class FloodWaitError(Exception):
            seconds = 10
        client.get_entity.side_effect = FloodWaitError()
        assert (await harvest_similar(ctx))['flood']
        assert db.get_meta('tg_flood_until_utc')
    asyncio.run(run())
    assert client.get_entity.await_count == 6
    db.close()

def test_triggered_similar_ignores_bulk_interval_and_persists_flood(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from part_tg_monitor.discovery import harvest_similar_from

    class Client:
        def __init__(self):
            self.get_entity = AsyncMock(side_effect=lambda channel: channel)
            self.requests = []

        async def __call__(self, request):
            self.requests.append(request)
            return SimpleNamespace(chats=[SimpleNamespace(username=f'recommendation{len(self.requests)}')])

    db = DB(tmp_path / 'db.sqlite')
    client = Client()
    cfg = SimpleNamespace(discovery=SimpleNamespace(similar_every_hours=6),
                          tg_monitor=SimpleNamespace(call_timeout_seconds=30, channels=[]))
    ctx = SimpleNamespace(db=db, log=Mock(), tg_flood_until=0,
                          app=SimpleNamespace(cfg=cfg), tg_client=client)
    monkeypatch.setattr('part_tg_monitor.discovery.asyncio.sleep', AsyncMock())
    monkeypatch.setattr('part_tg_monitor.discovery.time.time', lambda: 100001)
    db.set_meta('similar_last_started', '100000')

    async def run():
        assert await harvest_similar_from(ctx, 'first') == 1
        assert await harvest_similar_from(ctx, 'second') == 1
        assert db.candidate_exists('recommendation1')
        assert db.candidate_exists('recommendation2')
        assert db.get_meta('similar_last_started') == '100000'
        class FloodWaitError(Exception):
            seconds = 10
        client.get_entity.side_effect = FloodWaitError()
        assert await harvest_similar_from(ctx, 'third') is None
        assert db.get_meta('similar_flood_count') == '1'
        assert db.get_meta('tg_flood_until_utc')
        assert await harvest_similar_from(ctx, 'fourth') is None
        assert client.get_entity.await_count == 3
        assert len(client.requests) == 2
        assert db.get_meta('similar_last_started') == '100000'
    asyncio.run(run())
    db.close()

def test_bulk_similar_paused_does_not_consume_interval(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from part_tg_monitor.discovery import harvest_similar

    class Client:
        get_entity = AsyncMock(side_effect=lambda channel: channel)
        async def __call__(self, request):
            return SimpleNamespace(chats=[])

    db = DB(tmp_path / 'db.sqlite')
    cfg = SimpleNamespace(discovery=SimpleNamespace(similar_every_hours=6, similar_source_cap=1),
                          tg_monitor=SimpleNamespace(call_timeout_seconds=30, channels=['source']))
    ctx = SimpleNamespace(db=db, log=Mock(), tg_flood_until=0, monitoring_active=False,
                          app=SimpleNamespace(cfg=cfg), tg_client=Client())
    monkeypatch.setattr('part_tg_monitor.discovery.asyncio.sleep', AsyncMock())

    async def run():
        assert (await harvest_similar(ctx))['skipped']
        assert db.get_meta('similar_last_started') is None
        ctx.monitoring_active = True
        assert (await harvest_similar(ctx))['checked'] == 1
        assert db.get_meta('similar_last_started')
    asyncio.run(run())
    db.close()
