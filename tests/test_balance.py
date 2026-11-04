import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from core.balance import check_balance, fetch_balance, parse_balance
from core.db import DB


def test_parse_balance():
    assert parse_balance({'balance_infos': [{'currency': 'USD', 'total_balance': '1.25'}]}) == {'USD': Decimal('1.25')}

def test_alert_once_reset_and_failure(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    ctx = SimpleNamespace(db=db, log=Mock(), notifier=SimpleNamespace(send=AsyncMock()),
        app=SimpleNamespace(settings=SimpleNamespace(deepseek_api_key='secret'),
                            cfg=SimpleNamespace(models=SimpleNamespace(deepseek_low_balance_usd=2))))
    fetch = AsyncMock(side_effect=[{'USD': Decimal('1')}, {'USD': Decimal('1')}, None,
                                   {'USD': Decimal('2')}, {'USD': Decimal('0')}])
    monkeypatch.setattr('core.balance.fetch_balance', fetch)
    async def run():
        for _ in range(5):
            await check_balance(ctx)
    asyncio.run(run())
    assert ctx.notifier.send.await_count == 2
    assert 'secret' not in str(ctx.notifier.send.await_args_list)
    db.close()

def test_request_error_does_not_log_key(monkeypatch):
    import aiohttp
    log = Mock()
    monkeypatch.setattr(aiohttp, 'ClientSession', Mock(side_effect=aiohttp.ClientError('secret')))
    assert asyncio.run(fetch_balance('secret', log)) is None
    assert 'secret' not in str(log.warning.call_args)

def test_fetch_balance_http(monkeypatch):
    class Response:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def raise_for_status(self): pass
        async def json(self): return {'balance_infos': [{'currency': 'USD', 'total_balance': '3.50'}]}
    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, url, headers):
            assert url == 'https://api.deepseek.com/user/balance'
            assert headers['Authorization'] == 'Bearer test-key'
            return Response()
    monkeypatch.setattr('core.balance.aiohttp.ClientSession', lambda **kwargs: Session())
    assert asyncio.run(fetch_balance('test-key', Mock())) == {'USD': Decimal('3.50')}
