"""Lifecycle helpers for long-running asyncio tasks."""
from __future__ import annotations

import asyncio
import inspect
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
                          retry_delay: float = 30.0) -> asyncio.Task | None:
    """Start and track a persistent loop, restarting it after uncaught errors."""
    if not getattr(ctx, "background_ready", True):
        if not hasattr(ctx, "background_deferred"):
            ctx.background_deferred = {}
        ctx.background_deferred[name] = ("loop", factory, retry_delay)
        ctx.background_status[name] = {"state": "ждёт профиль", "last_started": None,
                                       "last_error": None, "restarts": 0}
        ctx.log.info("[background] deferred %s", name)
        return None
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


_callback_tasks = set()


def _run_callback(ctx, name, callback):
    result = callback()
    if inspect.isawaitable(result):
        async def run():
            await result
        task = asyncio.create_task(run())
        _callback_tasks.add(task)

        def done(finished):
            _callback_tasks.discard(finished)
            try:
                finished.result()
            except asyncio.CancelledError:
                return
            except Exception:
                ctx.log.warning("[background] deferred callback %s failed", name, exc_info=True)
        task.add_done_callback(done)


def defer_until_ready(ctx, name: str, callback: Callable[[], object]) -> None:
    if getattr(ctx, "background_ready", True):
        _run_callback(ctx, name, callback)
    else:
        if not hasattr(ctx, "background_deferred"):
            ctx.background_deferred = {}
        ctx.background_deferred[name] = ("callback", callback)


def release_deferred(ctx) -> bool:
    if getattr(ctx, "background_ready", True):
        return False
    from core.onboard_gate import profiles_ready
    if not profiles_ready(ctx.app):
        return False
    ctx.background_ready = True
    entries = list(getattr(ctx, "background_deferred", {}).items())
    getattr(ctx, "background_deferred", {}).clear()
    ctx.log.info("[background] first complete profile — starting %d deferred tasks", len(entries))
    for name, entry in entries:
        try:
            if entry[0] == "loop":
                start_background_loop(ctx, name, entry[1], entry[2])
            else:
                _run_callback(ctx, name, entry[1])
        except Exception:
            ctx.log.warning("[background] deferred start %s failed", name, exc_info=True)
    return True


async def stop_background_loops(ctx) -> None:
    getattr(ctx, "background_deferred", {}).clear()
    tasks = list(ctx.background_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    ctx.background_tasks.clear()
