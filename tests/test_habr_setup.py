import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import part_habr
from core.config import HabrCfg


def test_missing_default_divisions_normalizes_and_preserves_defaults():
    assert part_habr.missing_default_divisions(
        ['  IT—РЕКРУТЕР ', 'менеджер'], ['IT-рекрутер', 'Менеджер', 'Продукт']
    ) == ['Продукт']


def test_setup_warns_once_for_missing_defaults(monkeypatch, caplog):
    cfg = HabrCfg(enabled=True, divisions=['Рекрутер'])
    send = AsyncMock()
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(habr=cfg)),
                          notifier=SimpleNamespace(send=send, owner_id=1,
                              dp=SimpleNamespace(callback_query=SimpleNamespace(register=Mock()))),
                          log=logging.getLogger('test.habr.setup'))
    start = Mock()
    monkeypatch.setattr(part_habr, 'start_background_loop', start)
    with caplog.at_level(logging.WARNING):
        asyncio.run(part_habr.setup(ctx))
    missing = part_habr.missing_default_divisions(cfg.divisions, HabrCfg().divisions)
    send.assert_awaited_once()
    message = send.await_args.args[0]
    assert all(name in message for name in missing)
    assert 'не отслеживаются' in message and 'заменяет' in message
    assert message in caplog.text
    start.assert_called_once()


def test_setup_silent_when_complete_or_disabled(monkeypatch):
    monkeypatch.setattr(part_habr, 'start_background_loop', Mock())
    for cfg in (HabrCfg(enabled=True), HabrCfg(enabled=False, divisions=[])):
        send = AsyncMock()
        ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(habr=cfg)),
                              notifier=SimpleNamespace(send=send, owner_id=1,
                                  dp=SimpleNamespace(callback_query=SimpleNamespace(register=Mock()))),
                              log=logging.getLogger('test.habr.setup'))
        asyncio.run(part_habr.setup(ctx))
        send.assert_not_awaited()


def test_setup_continues_when_notice_fails(monkeypatch, caplog):
    start = Mock()
    monkeypatch.setattr(part_habr, 'start_background_loop', start)
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(habr=HabrCfg(enabled=True, divisions=[]))),
                          notifier=SimpleNamespace(send=AsyncMock(side_effect=RuntimeError('offline')), owner_id=1,
                              dp=SimpleNamespace(callback_query=SimpleNamespace(register=Mock()))),
                          log=logging.getLogger('test.habr.setup'))
    with caplog.at_level(logging.WARNING):
        asyncio.run(part_habr.setup(ctx))
    assert 'division notice failed: RuntimeError' in caplog.text
    start.assert_called_once()
