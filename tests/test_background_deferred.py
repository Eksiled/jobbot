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
