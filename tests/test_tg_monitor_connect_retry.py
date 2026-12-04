"""Тесты ретрая подключения Telethon на старте (part_tg_monitor._connect_with_retry).

Баг: после ребута ПК сеть/DNS не готовы -> голый client.connect() сдаётся за
~5 сек и роняет регистрацию части -> TG-мониторинг молча не поднимается на всю
сессию. Фикс — ретрай с бэкоффом; транзиентный сетевой сбой переживаем, FloodWait
НЕ ретраим, исчерпав попытки — пробрасываем наружу.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.config import Config
from part_tg_monitor import _connect_with_retry


class _Ctx:
    """Минимальный ctx с логом и таймаутом Telethon."""

    app = SimpleNamespace(cfg=Config())

    class _Log:
        def warning(self, *a, **k):
            pass

    log = _Log()


class _Client:
    """Фейковый Telethon-клиент: connect() падает fail_times раз, потом успех
    (или падает всегда, если fail_times=None). exc — класс исключения."""

    def __init__(self, fail_times, exc=ConnectionError):
        self.fail_times = fail_times
        self.exc = exc
        self.calls = 0

    async def connect(self):
        self.calls += 1
        if self.fail_times is None or self.calls <= self.fail_times:
            raise self.exc("boom")
        return None


def _run(coro):
    return asyncio.run(coro)


def test_recovers_after_transient_failures():
    """connect падает 3 раза, затем успешно -> хелпер возвращается, connect вызван 4 раза."""
    sleeps: list[int] = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    client = _Client(fail_times=3)
    _run(_connect_with_retry(client, _Ctx(), backoff=(5, 10, 20, 30, 30), sleep=fake_sleep))

    assert client.calls == 4            # 3 падения + 1 успех
    assert sleeps == [5, 10, 20]        # паузы ровно перед каждым ретраем


def test_raises_after_exhausting_attempts():
    """connect падает всегда -> после len(backoff)+1 попыток пробрасывает ConnectionError."""
    async def fake_sleep(sec):
        pass

    client = _Client(fail_times=None)   # всегда падает
    with pytest.raises(ConnectionError):
        _run(_connect_with_retry(client, _Ctx(), backoff=(1, 1), sleep=fake_sleep))

    assert client.calls == 3            # len(backoff)+1 = 3 попытки


def test_floodwait_not_retried():
    """Сетевая ошибка с .seconds (FloodWait) НЕ ретраится — connect вызван 1 раз, проброшено."""
    class FloodErr(OSError):
        seconds = 42                    # flood_seconds() вернёт секунды -> не ретраим

    slept = False

    async def fake_sleep(sec):
        nonlocal slept
        slept = True

    client = _Client(fail_times=None, exc=FloodErr)
    with pytest.raises(FloodErr):
        _run(_connect_with_retry(client, _Ctx(), backoff=(5, 10), sleep=fake_sleep))

    assert client.calls == 1            # ни одного ретрая
    assert slept is False               # и ни одной паузы
