"""Lifecycle helpers for long-running asyncio tasks."""
from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable


async def call_with_timeout(awaitable, timeout: float):
    """Bound the caller even if the operation refuses cancellation."""
    task = asyncio.ensure_future(awaitable)

    def consume(finished):
        if not finished.cancelled():
            finished.exception()

    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        task.cancel()
        task.add_done_callback(consume)
        raise
    if done:
        if task.cancelled() and not asyncio.current_task().cancelling():
            raise ConnectionError("operation cancelled")
        return task.result()
    task.cancel()
    task.add_done_callback(consume)
    raise TimeoutError


async def collect_async(iterator):
    return [item async for item in iterator]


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


RETRY_BASE_DELAY = 30.0
RETRY_MAX_DELAY = 900.0
RETRY_ATTEMPTS = 5


def _schedule_retry(ctx, name, callback, attempt=1, pending=None):
    started = False
    async def run():
        nonlocal pending, started
        started = True
        for number in range(attempt, RETRY_ATTEMPTS + 1):
            try:
                if pending is not None:
                    result, pending = pending, None
                else:
                    await asyncio.sleep(min(RETRY_BASE_DELAY * 2 ** (number - 2), RETRY_MAX_DELAY))
                    result = callback()
                if inspect.isawaitable(result):
                    await result
                return
            except Exception:
                ctx.log.warning("[background] deferred start %s failed (attempt %d)",
                                name, number, exc_info=True)
        try:
            await ctx.notifier.send(f"⚠️ Не удалось запустить фоновую задачу {name} после повторных попыток.")
        except Exception:
            ctx.log.warning("[background] failed to alert about %s", name, exc_info=True)

    if not hasattr(ctx, "background_retry_tasks"):
        ctx.background_retry_tasks = set()
    task = asyncio.create_task(run(), name=f"jobbot:deferred:{name}")
    ctx.background_retry_tasks.add(task)
    def done(finished):
        ctx.background_retry_tasks.discard(finished)
        if not started and inspect.iscoroutine(pending):
            pending.close()
    task.add_done_callback(done)


def _run_callback(ctx, name, callback):
    try:
        result = callback()
    except Exception:
        ctx.log.warning("[background] deferred start %s failed (attempt 1)", name, exc_info=True)
        _schedule_retry(ctx, name, callback, attempt=2)
        return
    if inspect.isawaitable(result):
        _schedule_retry(ctx, name, callback, pending=result)


def refresh_profiles_ready(ctx) -> bool:
    from core.onboard_gate import profiles_ready
    ctx.profiles_ready_cached = profiles_ready(ctx.app)
    return ctx.profiles_ready_cached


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
    if getattr(ctx, "profiles_ready_cached", None) is None:
        refresh_profiles_ready(ctx)
    if not ctx.profiles_ready_cached:
        return False
    ctx.background_ready = True
    entries = list(getattr(ctx, "background_deferred", {}).items())
    getattr(ctx, "background_deferred", {}).clear()
    ctx.log.info("[background] first complete profile — starting %d deferred tasks", len(entries))
    for name, entry in entries:
        if entry[0] == "loop":
            def start(n=name, e=entry):
                start_background_loop(ctx, n, e[1], e[2])
            _run_callback(ctx, name, start)
        else:
            _run_callback(ctx, name, entry[1])
    return True


async def stop_background_loops(ctx) -> None:
    getattr(ctx, "background_deferred", {}).clear()
    tasks = list(ctx.background_tasks.values()) + list(getattr(ctx, "background_retry_tasks", ()))
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    ctx.background_tasks.clear()
    getattr(ctx, "background_retry_tasks", set()).clear()
