import asyncio
from types import SimpleNamespace

from core.background import start_background_loop, stop_background_loops


def test_background_loop_restarts_after_uncaught_error():
    async def scenario():
        calls = 0
        recovered = asyncio.Event()

        async def notify(_):
            return None

        ctx = SimpleNamespace(
            background_tasks={},
            background_status={},
            notifier=SimpleNamespace(send=notify),
            log=SimpleNamespace(info=lambda *_: None,
                                warning=lambda *_: None,
                                exception=lambda *_: None),
        )

        async def loop():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient")
            recovered.set()
            await asyncio.Event().wait()

        task = start_background_loop(ctx, "test-loop", loop, retry_delay=0.01)
        await asyncio.wait_for(recovered.wait(), timeout=1)
        assert ctx.background_status["test-loop"]["state"] == "running"
        assert ctx.background_status["test-loop"]["restarts"] == 1
        assert calls == 2
        await stop_background_loops(ctx)
        assert task.cancelled()
        assert ctx.background_tasks == {}

    asyncio.run(scenario())
