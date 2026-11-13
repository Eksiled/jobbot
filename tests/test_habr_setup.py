import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import part_habr
from core.config import HabrCfg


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
