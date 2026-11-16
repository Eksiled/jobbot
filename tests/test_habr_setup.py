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


def test_habr_enabled_by_default_and_user_off_is_respected(tmp_path, monkeypatch):
    """#186: дефолт — вкл; явное `habr.enabled: false` в overrides перекрывает дефолт."""
    from core import config as app_config

    assert app_config.HabrCfg().enabled is True
    assert app_config.Config().habr.enabled is True
    raw = {}   # как load_config: база (config.yaml без ключа habr) + overrides
    app_config._deep_merge(raw, {'habr': {'enabled': False}})
    assert app_config.Config(**raw).habr.enabled is False


def test_habr_loop_deferred_until_profile_ready():
    """#186: включённый по умолчанию Хабр до первого полного профиля не стартует."""
    from unittest.mock import Mock

    from core.background import start_background_loop

    ctx = SimpleNamespace(background_ready=False, background_status={}, log=Mock())
    assert start_background_loop(ctx, 'habr', lambda: None) is None
    assert ctx.background_status['habr']['state'] == 'ждёт профиль' and 'habr' in ctx.background_deferred
