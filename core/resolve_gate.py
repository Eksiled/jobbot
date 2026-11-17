"""Единый гейт резолвов Telegram (#7): один замок, случайная пауза, суточный бюджет, общий FloodWait.

Любой «сетевой» резолв юзернейма/id (`get_entity` по строке или числу — это `ResolveUsername`/`GetUsers`) идёт ТОЛЬКО
через `gate_of(ctx).session()` → `slot.get_entity(...)`/`slot.call(...)`. Так аккаунт видит один ровный поток резолвов,
а не пачки из разных модулей (discovery, онборд каналов, мониторинг, аутрич).

Что гарантирует гейт:
  * процесс-широкий замок: два резолва одновременно не бывают;
  * случайная пауза `tg_resolve.gap_seconds` между любыми двумя резолвами (во время паузы замок держится);
  * общий суточный бюджет `tg_resolve.daily_cap` (счётчик в `meta`, переживает рестарт; попытка считается ДО вызова,
    сбойная тоже). Фоновые источники упираются в `cap − interactive_reserve`; ручной аутрич (нажали «Написать») — в `cap`;
  * FloodWait любого резолва ставит общий бэкофф `ctx.tg_flood_until` — тормозит ВСЕ места; пока он активен, гейт
    отказывает не дёргая сеть.
Отказ гейта — `ResolveDeferred`, а НЕ «юзернейма нет»: вызывающий обязан отложить (класс B: сбой ≠ вердикт).

Чистое решение — `decide()` (без I/O, тесты); I/O — `ResolveGate`.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from core.flood import flood_seconds, set_flood_backoff

# Источники. Ручные (человек нажал кнопку и ждёт ответа) имеют резерв бюджета; остальные — фоновые.
SRC_OUTREACH = "outreach"
SRC_MONITOR_SENDER = "monitor_sender"
SRC_MONITOR_POOL = "monitor_pool"
SRC_DISCOVERY = "discovery"
SRC_SIMILAR = "similar"
SRC_ONBOARD = "onboard"
INTERACTIVE_SOURCES = frozenset({SRC_OUTREACH})

DENY_FLOOD = "flood"
DENY_BUDGET = "budget"
DENY_NO_CLIENT = "no_client"


_PERMANENT_CHANNEL_ERRORS = {
    "UsernameInvalidError", "UsernameNotOccupiedError", "ChannelPrivateError",
    "ChannelInvalidError",
}
# Telethon `get_entity(<строка>)` для «нет такой сущности» бросает ValueError, а не RPC-ошибку.
# Структурные признаки (telethon/client/users.py): (1) __cause__ = UsernameNotOccupiedError
# («No user has "x" as username»); (2) фиксированный префикс «Cannot find any entity corresponding
# to "x"» (юзернейм есть, но это не сущность/не найден). Остальные ValueError — transient
# («Request was unsuccessful N time(s)») или не про юзернейм → не вердикт.
_NOT_FOUND_PREFIX = 'Cannot find any entity corresponding to "'


def is_network_error(error: Exception) -> bool:
    """Потеря сети/таймаут/обрыв соединения (ConnectionError, TimeoutError ⊂ OSError) — не вердикт."""
    return isinstance(error, (OSError, asyncio.TimeoutError))


def is_permanent_resolve_error(error: Exception, username: str) -> bool:
    """Постоянный отказ резолва юзернейма (канала нет) -> `invalid`; иначе сбой ≠ вердикт."""
    if type(error).__name__ in _PERMANENT_CHANNEL_ERRORS:
        return True
    if not isinstance(error, ValueError):
        return False
    if type(error.__cause__).__name__ == "UsernameNotOccupiedError":
        return True
    return str(error) == f'{_NOT_FOUND_PREFIX}{username}"'


class ResolveDeferred(Exception):  # noqa: N818 — это не ошибка, а «отложить»
    """Гейт отказал: резолв надо отложить. НЕ вердикт о цели (юзернейм мог быть валидным).

    Намеренно нет атрибута `seconds` — `flood_seconds()` не должен принять отказ за FloodWait."""

    def __init__(self, reason: str, retry_after: float = 0.0):
        super().__init__(f"резолв отложен: {reason}")
        self.reason = reason
        self.retry_after = retry_after


@dataclass(frozen=True)
class Limits:
    gap_min: float
    gap_max: float
    daily_cap: int
    interactive_reserve: int
    call_timeout: float = 30.0


@dataclass(frozen=True)
class Decision:
    kind: str                # "go" | "deny"
    wait: float = 0.0        # сколько спать перед вызовом (kind == "go")
    reason: str | None = None
    retry_after: float = 0.0


def background_limit(daily_cap: int, interactive_reserve: int) -> int:
    """Потолок для фоновых источников: резерв остаётся ручному аутричу."""
    return max(0, daily_cap - max(0, interactive_reserve))


def decide(*, now: float, last_at: float | None, flood_until: float, used: int, interactive: bool,
           limits: Limits, gap: float) -> Decision:
    """Чистое решение: можно ли резолвить сейчас и сколько ждать. `gap` — уже выбранная случайная пауза."""
    if flood_until and now < flood_until:
        return Decision("deny", reason=DENY_FLOOD, retry_after=flood_until - now)
    ceiling = limits.daily_cap if interactive else background_limit(limits.daily_cap, limits.interactive_reserve)
    if used >= ceiling:
        return Decision("deny", reason=DENY_BUDGET)
    wait = 0.0 if last_at is None else max(0.0, gap - (now - last_at))
    return Decision("go", wait=wait)


def limits_of(ctx) -> Limits:
    cfg = getattr(getattr(getattr(ctx, "app", None), "cfg", None), "tg_resolve", None)
    if cfg is None:
        from core.config import TgResolveCfg
        cfg = TgResolveCfg()
    lo, hi = cfg.gap_seconds
    return Limits(float(lo), float(hi), int(cfg.daily_cap), int(cfg.interactive_reserve),
                  float(cfg.call_timeout_seconds))


def _day_key(ctx) -> str:
    from core.timeutils import local_day_start_utc
    return f"tg_resolves:{local_day_start_utc(ctx.app.cfg)}"


def used_today(ctx) -> int:
    try:
        return int(ctx.db.get_meta(_day_key(ctx)) or 0)
    except (TypeError, ValueError):
        return 0


class _Slot:
    """Выдаётся под замком: все проверки и вызов — внутри одной критической секции."""

    def __init__(self, gate: ResolveGate, ctx, source: str):
        self._gate, self._ctx, self._source = gate, ctx, source

    async def call(self, factory: Callable[[], Awaitable]):
        ctx, gate = self._ctx, self._gate
        limits = limits_of(ctx)
        interactive = self._source in INTERACTIVE_SOURCES
        key = _day_key(ctx)
        for attempt in range(2):
            # Первый проход — с паузой; после сна проверяем только бэкофф/бюджет заново (за паузу мог начаться FloodWait).
            gap = gate.rng(limits.gap_min, limits.gap_max) if attempt == 0 else 0.0
            decision = decide(now=time.monotonic(), last_at=gate.last_at,
                              flood_until=getattr(ctx, "tg_flood_until", 0.0), used=used_today(ctx),
                              interactive=interactive, limits=limits, gap=gap)
            if decision.kind == "deny":
                ctx.log.info("[resolve_gate] %s: отказ (%s)", self._source, decision.reason)
                raise ResolveDeferred(decision.reason or DENY_FLOOD, decision.retry_after)
            if decision.wait <= 0:
                break
            await gate.sleep(decision.wait)
        # Попытка считается ДО вызова (сбойная — тоже), чтобы падение посреди не давало бесплатных повторов.
        ctx.db.set_meta(key, str(used_today(ctx) + 1))
        gate.last_at = time.monotonic()
        try:
            # Таймаут под замком: зависший вызов не должен держать резолвы всех мест (TimeoutError — transient, не вердикт).
            return await asyncio.wait_for(factory(), limits.call_timeout)
        except Exception as exc:
            secs = flood_seconds(exc)
            if secs is not None:
                set_flood_backoff(ctx, secs)   # общий бэкофф: FloodWait одного места тормозит все
                ctx.log.warning("[resolve_gate] %s: FloodWait %ss — общий бэкофф", self._source, secs)
            raise
        finally:
            gate.last_at = time.monotonic()

    async def get_entity(self, client, target):
        return await self.call(lambda: client.get_entity(target))


class ResolveGate:
    def __init__(self, *, rng: Callable[[float, float], float] = random.uniform,
                 sleep: Callable[[float], Awaitable] = asyncio.sleep):
        self._lock = asyncio.Lock()
        self._interactive_waiting = 0   # ручные резолвы, ждущие замок: фон уступает им очередь
        self.last_at: float | None = None
        self.rng = rng
        self.sleep = sleep

    def locked(self) -> bool:
        return self._lock.locked()

    @asynccontextmanager
    async def session(self, ctx, source: str):
        """Взять замок на критическую секцию (проверка кэша → `slot.get_entity`). Внутри НЕ брать другие замки."""
        if source in INTERACTIVE_SOURCES:
            self._interactive_waiting += 1
            try:
                await self._lock.acquire()
            finally:
                self._interactive_waiting -= 1
        else:
            # Фон не встаёт в очередь за замок, пока ждёт ручной резолв («Написать» не стоит за пачкой фона).
            while self._interactive_waiting:
                await self.sleep(0.05)
            await self._lock.acquire()
        try:
            yield _Slot(self, ctx, source)
        finally:
            self._lock.release()


def gate_of(ctx) -> ResolveGate:
    """Один гейт на процесс: лежит на ctx (в боте ctx один)."""
    gate = getattr(ctx, "tg_resolve_gate", None)
    if gate is None:
        gate = ResolveGate()
        ctx.tg_resolve_gate = gate
    return gate


def can_resolve(ctx, source: str) -> bool:
    """Предпроверка без сети и без пауз: гейт сейчас не откажет (бэкофф/бюджет). Чтобы не резервировать под-бюджеты впустую."""
    limits = limits_of(ctx)
    d = decide(now=time.monotonic(), last_at=None, flood_until=getattr(ctx, "tg_flood_until", 0.0),
               used=used_today(ctx), interactive=source in INTERACTIVE_SOURCES, limits=limits, gap=0.0)
    return d.kind == "go"


async def resolve_entity(ctx, client, target, source: str):
    """Один резолв под гейтом (частый случай без собственной критической секции)."""
    async with gate_of(ctx).session(ctx, source) as slot:
        return await slot.get_entity(client, target)
