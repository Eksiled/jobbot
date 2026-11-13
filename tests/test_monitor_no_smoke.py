import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import part_tg_monitor as monitor
import part_tg_monitor.hashtag_discovery_io as hashtag_io
import part_tg_monitor.post_search_io as post_search_io


def test_setup_registers_no_smoke_command(monkeypatch):
    handlers = []
    monkeypatch.setattr(hashtag_io, 'register_hashtag_handlers', lambda ctx: handlers.append('hashtag'))
    monkeypatch.setattr(post_search_io, 'register_post_search_handlers', lambda ctx: handlers.append('post_search'))
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(),
                                                onboard=SimpleNamespace(enabled=False)),
                            settings=SimpleNamespace(tg_api_id=None, tg_api_hash=None)),
        log=Mock(),
        notifier=SimpleNamespace(dp=SimpleNamespace(message=SimpleNamespace(register=Mock()))),
    )
    asyncio.run(monitor.setup(ctx))
    assert handlers == ['hashtag', 'post_search']
    ctx.notifier.dp.message.register.assert_not_called()
