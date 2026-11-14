import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from test_onboard_gate import complete_profile

import part_onboard
from core.background import (
    defer_until_ready,
    release_deferred,
    start_background_loop,
    stop_background_loops,
)
from core.config import Profile


def test_release_and_reload(monkeypatch, caplog):
    async def scenario():
        ctx = NS(app=NS(profile=Profile(), profiles={}), background_ready=False,
                 background_tasks={}, background_status={}, background_deferred={},
                 log=logging.getLogger("test.deferred"), notifier=NS(send=AsyncMock()))
        started, calls = asyncio.Event(), []

        async def loop():
            started.set()
            await asyncio.Event().wait()

        async def async_callback():
            calls.append("async")

        def fail():
            calls.append("failed")
            raise RuntimeError("test")

        assert start_background_loop(ctx, "loop", loop) is None
        assert ctx.background_status["loop"]["state"] == "ждёт профиль"
        defer_until_ready(ctx, "first", lambda: calls.append("first"))
        defer_until_ready(ctx, "failure", fail)
        defer_until_ready(ctx, "last", lambda: calls.append("last"))
        defer_until_ready(ctx, "async", async_callback)
        assert not release_deferred(ctx) and not ctx.background_tasks
        def reload(app, _):
            app.profiles = {"new": complete_profile()}
            return True
        monkeypatch.setattr(part_onboard, "reload_profiles", reload)
        monkeypatch.setattr(part_onboard, "revalidate_scoring_v2", lambda _: None)
        assert part_onboard._reload_profiles(ctx)
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.sleep(0)
        assert calls == ["first", "failed", "last", "async"]
        assert not ctx.background_deferred and not release_deferred(ctx)
        await stop_background_loops(ctx)
    asyncio.run(scenario())
    assert any(record.exc_info for record in caplog.records)


def test_ready_and_shutdown():
    async def scenario():
        ctx = NS(background_tasks={}, background_status={}, log=logging.getLogger("test.deferred"))
        started = asyncio.Event()
        async def loop():
            started.set()
            await asyncio.Event().wait()
        assert start_background_loop(ctx, "immediate", loop) is not None
        await asyncio.wait_for(started.wait(), 1)
        await stop_background_loops(ctx)
        ctx.background_ready = False
        defer_until_ready(ctx, "later", lambda: None)
        await stop_background_loops(ctx)
        assert not ctx.background_deferred
    asyncio.run(scenario())


def test_deferred_retries_and_shutdown(monkeypatch):
    import core.background as background
    monkeypatch.setattr(background, "RETRY_BASE_DELAY", 0.001)

    async def scenario():
        ctx = NS(app=NS(profile=complete_profile(), profiles={}), background_ready=False,
                 background_tasks={}, background_status={}, background_deferred={},
                 log=logging.getLogger("test.retries"), notifier=NS(send=AsyncMock()))
        calls = {"sync": 0, "async": 0, "success": 0}
        def sync():
            calls["sync"] += 1
            if calls["sync"] == 1:
                raise ValueError("sync")
        async def asynchronous():
            calls["async"] += 1
            if calls["async"] == 1:
                raise ValueError("async")
        def success():
            calls["success"] += 1
        for name, callback in (("sync", sync), ("async", asynchronous), ("success", success)):
            defer_until_ready(ctx, name, callback)
        release_deferred(ctx)
        await asyncio.gather(*list(ctx.background_retry_tasks))
        assert calls == {"sync": 2, "async": 2, "success": 1}
        monkeypatch.setattr(background, "RETRY_BASE_DELAY", 60)
        def fail():
            raise ValueError("stop")
        defer_until_ready(ctx, "stop", fail)
        tasks = list(ctx.background_retry_tasks)
        await stop_background_loops(ctx)
        assert all(task.cancelled() for task in tasks)
    asyncio.run(scenario())
