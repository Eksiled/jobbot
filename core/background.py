"""Lifecycle helpers for long-running asyncio tasks."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


def mark_progress(ctx, name: str, phase: str, *, delay: float | None = None,
                  error: str | None = None) -> None:
    """Record real work/checkpoints, not a timer pretending a stuck task is healthy."""
    status = ctx.background_status.setdefault(name, {})
    status.update(phase=phase, last_progress=time.monotonic(),
                  next_run=time.monotonic() + delay if delay is not None else None)
    if error:
        status["last_error"] = error


async def background_sleep(ctx, name: str, seconds: float, phase: str = "ожидание") -> None:
    mark_progress(ctx, name, phase, delay=seconds)
    await asyncio.sleep(seconds)


async def _run_supervised(ctx, name: str, factory: Callable[[], Awaitable[None]],
                          retry_delay: float) -> None:
    status = ctx.background_status[name]
    try:
        while True:
            status["state"] = "running"
            status["last_started"] = asyncio.get_running_loop().time()
            try:
                await factory()
                status["state"] = "retrying"
                status["restarts"] += 1
                ctx.log.warning("[background] %s exited unexpectedly; restarting", name)
            except (Exception, asyncio.CancelledError) as e:
                if isinstance(e, asyncio.CancelledError) and asyncio.current_task().cancelling():
                    raise
                status["state"] = "retrying"
                status["last_error"] = type(e).__name__
                status["restarts"] += 1
                if isinstance(e, asyncio.CancelledError):
                    ctx.log.warning("[background] %s crashed; retrying in %.0fs", name,
                                    retry_delay, exc_info=True)
                else:
                    ctx.log.exception("[background] %s crashed; retrying in %.0fs", name,
                                      retry_delay)
                try:
                    await ctx.notifier.send(
                        f"⚠️ Фоновая задача {name} упала ({type(e).__name__}); "
                        f"перезапущу через {retry_delay:g} сек.")
                except (Exception, asyncio.CancelledError) as alert_error:
                    if (isinstance(alert_error, asyncio.CancelledError)
                            and asyncio.current_task().cancelling()):
                        raise
                    ctx.log.warning("[background] failed to alert about %s", name,
                                    exc_info=True)
            await asyncio.sleep(retry_delay)
    except asyncio.CancelledError:
        status["state"] = "stopped"
        raise


def start_background_loop(ctx, name: str,
                          factory: Callable[[], Awaitable[None]],
                          retry_delay: float = 30.0) -> asyncio.Task:
    """Start and track a persistent loop, restarting it after uncaught errors."""
    existing = ctx.background_tasks.get(name)
    if existing is not None and not existing.done():
        return existing
    ctx.background_status[name] = {
        "state": "starting", "last_started": None, "last_error": None,
        "restarts": 0,
    }
    task = asyncio.create_task(_run_supervised(ctx, name, factory, retry_delay),
                               name=f"jobbot:{name}")
    ctx.background_tasks[name] = task
    ctx.log.info("[background] started %s", name)
    return task


async def stop_background_loops(ctx) -> None:
    tasks = list(ctx.background_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    ctx.background_tasks.clear()
