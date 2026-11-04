"""DeepSeek balance retrieval and durable low-balance notification."""
from decimal import Decimal, InvalidOperation

import aiohttp
from aiogram.filters import Command


def parse_balance(payload):
    balances = {}
    for item in payload['balance_infos']:
        currency = item['currency']
        amount = Decimal(item['total_balance'])
        if not isinstance(currency, str) or not currency.isalpha() or not amount.is_finite() or amount < 0:
            raise ValueError('invalid balance')
        balances[currency] = amount
    if not balances:
        raise ValueError('empty balance')
    return balances


async def fetch_balance(key, log):
    if not key:
        log.warning('[balance] DeepSeek key is not configured')
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get('https://api.deepseek.com/user/balance',
                                   headers={'Authorization': f'Bearer {key}'}) as response:
                response.raise_for_status()
                return parse_balance(await response.json())
    except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, InvalidOperation):
        # Never log exception text: an HTTP client may include request credentials.
        log.warning('[balance] DeepSeek balance request failed; retry later')
        return None


def format_balance(balances):
    return 'DeepSeek: ' + ', '.join(f'{currency} {amount}' for currency, amount in balances.items())


async def check_balance(ctx):
    balances = await fetch_balance(ctx.app.settings.deepseek_api_key, ctx.log)
    if balances is None or 'USD' not in balances:
        return
    if balances['USD'] < Decimal(str(ctx.app.cfg.models.deepseek_low_balance_usd)):
        if ctx.db.get_meta('deepseek_low_balance_alerted') != '1':
            await ctx.notifier.send('⚠️ Низкий баланс ' + format_balance(balances))
            ctx.db.set_meta('deepseek_low_balance_alerted', '1')
    else:
        ctx.db.set_meta('deepseek_low_balance_alerted', '0')


def setup(ctx):
    async def on_balance(msg):
        balances = await fetch_balance(ctx.app.settings.deepseek_api_key, ctx.log)
        await msg.answer(format_balance(balances) if balances is not None else
                         'Не удалось получить баланс DeepSeek. Попробуйте позже.')
    ctx.notifier.dp.message.register(on_balance, Command('balance'))
    ctx.scheduler.add_job(check_balance, 'interval', hours=24, args=[ctx], id='deepseek_balance')
