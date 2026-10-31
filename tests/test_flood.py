"""Единый детект/обработка FloodWait (core/flood.py) — самая дорогая зона проекта."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff


class FloodWaitError(Exception):
    """Имитация telethon FloodWaitError: имя класса + .seconds."""
    def __init__(self, seconds):
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


class Wrapped(Exception):
    def __init__(self):
        self.seconds = 42


@pytest.mark.parametrize("error, expected", [
    pytest.param(FloodWaitError(78802), 78802, id="flood-with-seconds"),
    pytest.param(type("FloodWaitError", (Exception,), {})(), 0, id="flood-without-seconds"),
    pytest.param(Wrapped(), 42, id="wrapped-seconds"),
    pytest.param(ValueError("нет сети"), None, id="network-error"),
    pytest.param(RuntimeError("что-то"), None, id="plain-error"),
])
def test_flood_seconds(error, expected):
    assert flood_seconds(error) == expected


def test_set_and_in_flood_backoff():
    ctx = SimpleNamespace(tg_flood_until=0.0)
    assert not in_flood_backoff(ctx)
    set_flood_backoff(ctx, 100)
    assert ctx.tg_flood_until > time.monotonic()
    assert in_flood_backoff(ctx)


def test_set_flood_backoff_default_when_none():
    # None/0 -> ставим паузу по умолчанию, НЕ оставляем аккаунт без бэкоффа (класс B)
    ctx = SimpleNamespace(tg_flood_until=0.0)
    set_flood_backoff(ctx, None)
    assert in_flood_backoff(ctx)


def test_shorter_wait_does_not_shorten_existing_cooldown():
    ctx = SimpleNamespace(tg_flood_until=0.0)
    set_flood_backoff(ctx, 1000)
    deadline = ctx.tg_flood_until
    set_flood_backoff(ctx, 1)
    assert ctx.tg_flood_until == deadline


def test_flood_survives_restart(tmp_path):
    from core.db import DB
    from core.flood import restore_flood_backoff
    db = DB(tmp_path / "flood.sqlite")
    try:
        ctx = SimpleNamespace(db=db, tg_flood_until=0.0)
        set_flood_backoff(ctx, 1000)
        restarted = SimpleNamespace(db=db, tg_flood_until=0.0)
        restore_flood_backoff(restarted)
        assert in_flood_backoff(restarted)
        assert restarted.tg_flood_until > time.monotonic() + 900
        db.set_meta("tg_flood_until_utc", "2000-01-01T00:00:00+00:00")
        expired = SimpleNamespace(db=db, tg_flood_until=0.0)
        restore_flood_backoff(expired)
        assert not in_flood_backoff(expired)
    finally:
        db.close()
