import asyncio
import logging
from types import SimpleNamespace

import pytest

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


def test_foreign_cancelled_error_restarts_and_alerts(caplog):
    async def scenario():
        calls = 0
        recovered = asyncio.Event()
        alerts = []

        async def notify(message):
            alerts.append(message)

        ctx = SimpleNamespace(background_tasks={}, background_status={},
                              notifier=SimpleNamespace(send=notify),
                              log=logging.getLogger("test.background"))

        async def loop():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise asyncio.CancelledError()
            recovered.set()
            await asyncio.Event().wait()

        task = start_background_loop(ctx, "discovery", loop, retry_delay=0)
        try:
            await asyncio.wait_for(recovered.wait(), timeout=1)
            status = ctx.background_status["discovery"]
            assert calls == 2
            assert status["state"] == "running"
            assert status["last_error"] == "CancelledError"
            assert status["restarts"] == 1
            assert len(alerts) == 1 and "CancelledError" in alerts[0]
            assert any(record.levelno == logging.WARNING and record.exc_info
                       for record in caplog.records)
        finally:
            await stop_background_loops(ctx)
        assert task.cancelled()
        assert status["state"] == "stopped"

    asyncio.run(scenario())


def test_foreign_notifier_cancellation_restarts_factory(caplog):
    async def scenario():
        calls = 0
        recovered = asyncio.Event()

        async def notify(_):
            raise asyncio.CancelledError()

        ctx = SimpleNamespace(background_tasks={}, background_status={},
                              notifier=SimpleNamespace(send=notify),
                              log=logging.getLogger("test.background"))

        async def loop():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient")
            recovered.set()
            await asyncio.Event().wait()

        start_background_loop(ctx, "test-loop", loop, retry_delay=0)
        try:
            await asyncio.wait_for(recovered.wait(), timeout=1)
            assert calls == 2
            assert ctx.background_status["test-loop"]["state"] == "running"
            assert ctx.background_status["test-loop"]["restarts"] == 1
            assert any(record.levelno == logging.WARNING and record.exc_info
                       and "failed to alert" in record.getMessage()
                       for record in caplog.records)
        finally:
            await stop_background_loops(ctx)

    asyncio.run(scenario())


def test_real_cancellation_during_notifier_stops_supervisor():
    async def scenario():
        entered = asyncio.Event()

        async def notify(_):
            entered.set()
            await asyncio.Event().wait()

        ctx = SimpleNamespace(background_tasks={}, background_status={},
                              notifier=SimpleNamespace(send=notify),
                              log=logging.getLogger("test.background"))

        async def loop():
            raise RuntimeError("transient")

        task = start_background_loop(ctx, "test-loop", loop, retry_delay=0)
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled()
            assert ctx.background_status["test-loop"]["state"] == "stopped"
        finally:
            await stop_background_loops(ctx)

    asyncio.run(scenario())


@pytest.mark.parametrize("during_retry", [False, True])
def test_real_cancellation_stops_supervisor(during_retry):
    async def scenario():
        entered = asyncio.Event()
        alerts = []

        async def notify(message):
            alerts.append(message)
            entered.set()

        ctx = SimpleNamespace(background_tasks={}, background_status={},
                              notifier=SimpleNamespace(send=notify),
                              log=logging.getLogger("test.background"))

        async def loop():
            if during_retry:
                raise RuntimeError("retry")
            entered.set()
            await asyncio.Event().wait()

        task = start_background_loop(ctx, "test-loop", loop, retry_delay=60)
        await asyncio.wait_for(entered.wait(), timeout=1)
        # Let the notifier return and the supervisor enter its retry sleep.
        if during_retry:
            await asyncio.sleep(0)
            assert ctx.background_status["test-loop"]["state"] == "retrying"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()
        assert ctx.background_status["test-loop"]["state"] == "stopped"
        assert len(alerts) == int(during_retry)

    asyncio.run(scenario())
