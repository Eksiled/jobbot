"""Единый гейт резолвов Telegram (#7): чистое решение, сериализация, пауза, бюджет, общий FloodWait, отказ ≠ вердикт."""
import asyncio
import logging
import re
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from core.config import Config, TgResolveCfg
from core.flood import flood_seconds, in_flood_backoff
from core.resolve_gate import (
    DENY_BUDGET,
    DENY_FLOOD,
    SRC_DISCOVERY,
    SRC_MONITOR_SENDER,
    SRC_OUTREACH,
    Limits,
    ResolveDeferred,
    ResolveGate,
    background_limit,
    can_resolve,
    decide,
    gate_of,
    is_permanent_resolve_error,
    resolve_entity,
    used_today,
)

LIMITS = Limits(gap_min=2.0, gap_max=4.0, daily_cap=10, interactive_reserve=3)


def _decide(**kw):
    base = dict(now=100.0, last_at=None, flood_until=0.0, used=0, interactive=False, limits=LIMITS, gap=3.0)
    base.update(kw)
    return decide(**base)


# ---- чистое решение ----
def test_first_resolve_goes_without_wait():
    d = _decide()
    assert (d.kind, d.wait) == ("go", 0.0)


def test_gap_is_waited_only_for_remainder():
    assert _decide(last_at=99.0, gap=3.0).wait == pytest.approx(2.0)
    assert _decide(last_at=90.0, gap=3.0).wait == 0.0


def test_flood_denies_everyone_including_interactive():
    for interactive in (False, True):
        d = _decide(flood_until=160.0, interactive=interactive)
        assert (d.kind, d.reason) == ("deny", DENY_FLOOD)
        assert d.retry_after == pytest.approx(60.0)
    assert _decide(flood_until=100.0).kind == "go"   # дедлайн наступил — можно


def test_background_stops_before_cap_interactive_uses_reserve():
    assert background_limit(10, 3) == 7
    assert _decide(used=7).reason == DENY_BUDGET
    assert _decide(used=6).kind == "go"
    assert _decide(used=7, interactive=True).kind == "go"      # резерв — ручному аутричу
    assert _decide(used=10, interactive=True).reason == DENY_BUDGET


def test_reserve_never_makes_negative_limit():
    assert background_limit(2, 5) == 0


def test_config_reserve_must_be_below_cap():
    with pytest.raises(ValueError):
        TgResolveCfg(daily_cap=5, interactive_reserve=5)
    assert Config().tg_resolve.gap_seconds == [2.0, 4.0]
    with pytest.raises(ValueError):
        TgResolveCfg(gap_seconds=[5, 1])


# ---- I/O ----
class _DB:
    def __init__(self):
        self.meta = {}
        self.events = []

    def get_meta(self, k):
        return self.meta.get(k)

    def set_meta(self, k, v):
        self.meta[k] = v

    def log(self, *a, **k):
        self.events.append((a, k))


def make_ctx(**cap):
    cfg = NS(general=NS(timezone="UTC"), tg_resolve=TgResolveCfg(**cap))
    return NS(db=_DB(), app=NS(cfg=cfg), log=logging.getLogger("test.gate"), tg_flood_until=0.0)


def instant_gate(ctx, sleeps):
    async def sleep(s):
        sleeps.append(s)
    ctx.tg_resolve_gate = ResolveGate(rng=lambda lo, hi: hi, sleep=sleep)
    return ctx.tg_resolve_gate


def test_resolves_are_serialized_across_sources():
    ctx = make_ctx()
    instant_gate(ctx, [])
    active = peak = 0

    async def get_entity(_t):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return object()

    client = NS(get_entity=get_entity)

    async def go():
        await asyncio.gather(*(resolve_entity(ctx, client, f"u{i}", src)
                               for i, src in enumerate([SRC_OUTREACH, SRC_DISCOVERY, SRC_MONITOR_SENDER, SRC_DISCOVERY])))

    asyncio.run(go())
    assert peak == 1
    assert used_today(ctx) == 4


def test_gap_between_consecutive_resolves_is_slept():
    ctx = make_ctx()
    sleeps = []
    instant_gate(ctx, sleeps)
    client = NS(get_entity=AsyncMock(return_value=object()))

    async def go():
        await resolve_entity(ctx, client, "a", SRC_OUTREACH)
        await resolve_entity(ctx, client, "b", SRC_OUTREACH)

    asyncio.run(go())
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 4.0   # перед первым паузы нет, перед вторым — остаток gap=4


def test_budget_exhaustion_defers_without_network_and_persists():
    ctx = make_ctx(daily_cap=3, interactive_reserve=1)
    instant_gate(ctx, [])
    client = NS(get_entity=AsyncMock(return_value=object()))

    async def go():
        await resolve_entity(ctx, client, "a", SRC_DISCOVERY)
        await resolve_entity(ctx, client, "b", SRC_DISCOVERY)
        with pytest.raises(ResolveDeferred) as bg:
            await resolve_entity(ctx, client, "c", SRC_DISCOVERY)
        assert bg.value.reason == DENY_BUDGET
        await resolve_entity(ctx, client, "c", SRC_OUTREACH)   # резерв аутрича
        with pytest.raises(ResolveDeferred):
            await resolve_entity(ctx, client, "d", SRC_OUTREACH)

    asyncio.run(go())
    assert client.get_entity.await_count == 3
    assert not can_resolve(ctx, SRC_OUTREACH)
    # счётчик в meta (переживает рестарт): новый гейт на том же db видит израсходованное
    ctx.tg_resolve_gate = None
    assert used_today(ctx) == 3
    assert gate_of(ctx) is not None


def test_flood_in_one_place_stops_all_places_without_network():
    ctx = make_ctx()
    instant_gate(ctx, [])

    class FloodWaitError(Exception):
        seconds = 120

    client = NS(get_entity=AsyncMock(side_effect=FloodWaitError()))
    other = NS(get_entity=AsyncMock(return_value=object()))

    async def go():
        with pytest.raises(FloodWaitError):          # вызывающий видит исходный FloodWait
            await resolve_entity(ctx, client, "a", SRC_DISCOVERY)
        assert in_flood_backoff(ctx)                  # общий бэкофф поставил гейт
        for src in (SRC_OUTREACH, SRC_MONITOR_SENDER, SRC_DISCOVERY):
            with pytest.raises(ResolveDeferred) as exc:
                await resolve_entity(ctx, other, "b", src)
            assert exc.value.reason == DENY_FLOOD

    asyncio.run(go())
    other.get_entity.assert_not_awaited()


def test_deferred_is_not_taken_for_flood_wait_or_verdict():
    exc = ResolveDeferred(DENY_BUDGET)
    assert flood_seconds(exc) is None                 # не должен ставить бэкофф как FloodWait
    assert not is_permanent_resolve_error(exc, "@x")  # и не «юзернейма нет»


def test_transient_error_propagates_and_is_counted():
    ctx = make_ctx()
    instant_gate(ctx, [])
    client = NS(get_entity=AsyncMock(side_effect=ValueError("Request was unsuccessful 5 time(s)")))
    with pytest.raises(ValueError):
        asyncio.run(resolve_entity(ctx, client, "@x", SRC_OUTREACH))
    assert used_today(ctx) == 1                       # попытка считается ДО вызова
    assert not in_flood_backoff(ctx)


def test_flood_during_pause_is_rechecked_before_network():
    ctx = make_ctx()
    sleeps = []
    gate = instant_gate(ctx, sleeps)
    client = NS(get_entity=AsyncMock(return_value=object()))

    async def sleep(s):
        sleeps.append(s)
        ctx.tg_flood_until = 10 ** 12                 # пока спали, где-то поймали FloodWait

    gate.sleep = sleep

    async def go():
        await resolve_entity(ctx, client, "a", SRC_OUTREACH)
        with pytest.raises(ResolveDeferred):
            await resolve_entity(ctx, client, "b", SRC_OUTREACH)

    asyncio.run(go())
    assert client.get_entity.await_count == 1


def test_permanent_errors_classifier():
    assert is_permanent_resolve_error(type("UsernameNotOccupiedError", (Exception,), {})(), "@x")
    assert is_permanent_resolve_error(ValueError('Cannot find any entity corresponding to "@x"'), "@x")
    assert not is_permanent_resolve_error(ValueError("Request was unsuccessful 5 time(s)"), "@x")
    assert not is_permanent_resolve_error(ConnectionError("down"), "@x")


# ---- охранный тест: в коде бота нет «обходных» резолвов мимо гейта ----
def test_no_direct_get_entity_outside_gate():
    root = Path(__file__).resolve().parent.parent
    pattern = re.compile(r"\b(?:tg_client|client|_client)\.get_entity\(")
    offenders = []
    for folder in ("core", "part_tg_monitor", "part_tg_outreach", "part_onboard", "part_hh", "part_habr", "part_linkedin"):
        for path in (root / folder).rglob("*.py"):
            if path.name == "resolve_gate.py":
                continue   # сам гейт — единственное место прямого вызова
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if pattern.search(code):
                    offenders.append(f"{path.relative_to(root)}:{n}")
    assert offenders == [], "резолв мимо core/resolve_gate: " + ", ".join(offenders)


# ---- второй заход (находки ревью 1, 10) ----
def test_hung_resolve_times_out_as_transient_and_releases_lock():
    ctx = make_ctx(call_timeout_seconds=0.05)
    instant_gate(ctx, [])

    async def hang(_t):
        await asyncio.sleep(10)

    client = NS(get_entity=hang)
    good = NS(get_entity=AsyncMock(return_value=object()))

    async def go():
        with pytest.raises(TimeoutError) as exc:
            await resolve_entity(ctx, client, "a", SRC_OUTREACH)
        assert not is_permanent_resolve_error(exc.value, "a")       # не вердикт
        assert not gate_of(ctx).locked()                            # замок свободен
        await resolve_entity(ctx, good, "b", SRC_DISCOVERY)         # другие места работают

    asyncio.run(go())
    assert good.get_entity.await_count == 1


def test_interactive_resolve_goes_before_late_background():
    ctx = make_ctx()
    gate = instant_gate(ctx, [])

    async def real_sleep(_s):
        await asyncio.sleep(0.01)

    gate.sleep = real_sleep
    order = []

    async def get_entity(t):
        await asyncio.sleep(0.01)
        order.append(t)
        return object()

    client = NS(get_entity=get_entity)

    async def go():
        holder = asyncio.create_task(resolve_entity(ctx, client, "holder", SRC_DISCOVERY))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        interactive = asyncio.create_task(resolve_entity(ctx, client, "user_click", SRC_OUTREACH))
        await asyncio.sleep(0)
        background = asyncio.create_task(resolve_entity(ctx, client, "bg_late", SRC_DISCOVERY))
        await asyncio.gather(holder, interactive, background)

    asyncio.run(go())
    assert order == ["holder", "user_click", "bg_late"]


def test_new_config_fields_validated():
    cfg = Config().tg_resolve
    assert cfg.call_timeout_seconds == 30.0 and cfg.vacancy_retry_limit == 3
    with pytest.raises(ValueError):
        TgResolveCfg(call_timeout_seconds=0)
