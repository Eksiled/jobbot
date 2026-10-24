"""Глобальный owner-гейт (core.notify._OwnerOnlyMiddleware): команды/кнопки бота
обрабатываются только для владельца, чужие апдейты тихо роняются (security-фикс)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from core.notify import _OwnerOnlyMiddleware, _event_user_id

OWNER = 42


def _run(mw, event, data):
    calls = []

    async def handler(ev, d):
        calls.append((ev, d))
        return "handled"

    result = asyncio.run(mw(handler, event, data))
    return result, calls


def test_owner_passes_through():
    mw = _OwnerOnlyMiddleware(OWNER)
    data = {"event_from_user": SimpleNamespace(id=OWNER)}
    result, calls = _run(mw, "evt", data)
    assert result == "handled" and len(calls) == 1


def test_stranger_dropped():
    mw = _OwnerOnlyMiddleware(OWNER)
    data = {"event_from_user": SimpleNamespace(id=99999)}
    result, calls = _run(mw, "evt", data)
    assert result is None and calls == []   # чужой — хендлер не вызван


def test_fallback_parses_update_when_no_context_user():
    # event_from_user не проставлен -> берём отправителя прямо из Update
    mw = _OwnerOnlyMiddleware(OWNER)
    update = SimpleNamespace(message=SimpleNamespace(from_user=SimpleNamespace(id=OWNER)))
    result, calls = _run(mw, update, {})
    assert result == "handled" and len(calls) == 1


def test_fallback_stranger_in_callback_dropped():
    mw = _OwnerOnlyMiddleware(OWNER)
    update = SimpleNamespace(
        message=None,
        callback_query=SimpleNamespace(from_user=SimpleNamespace(id=7)),
    )
    result, calls = _run(mw, update, {})
    assert result is None and calls == []


def test_update_without_user_dropped():
    mw = _OwnerOnlyMiddleware(OWNER)
    update = SimpleNamespace(message=None, callback_query=None)
    assert _event_user_id(update) is None
    result, calls = _run(mw, update, {})
    assert result is None and calls == []
