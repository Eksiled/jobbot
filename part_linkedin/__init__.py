"""Owner controls for the read-only LinkedIn vacancy source."""
import re

from aiogram import F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.background import start_background_loop
from part_linkedin.runner import linkedin_loop, start_manual_pass

LINKEDIN_DEFERRED_OPTIONS = [
    ('applied', '✅ Откликнулся вручную'),
    ('defer', '📌 Отложить'),
    ('decline', '👎 Не интересно'),
]


def linkedin_mark(ctx, ident, action, allowed_from):
    target, metric = {
        'liapplied': ('applied', 'applied_manual'),
        'lidefer': ('deferred', 'deferred'),
        'liskip': ('declined', 'declined'),
    }[action]
    if not ctx.db.linkedin_set_status(ident, allowed_from, target):
        return False
    try:
        ctx.db.log('linkedin', metric, target=ident, result='ok')
    except Exception:
        ctx.log.warning('[linkedin] не удалось записать метрику', exc_info=True)
    return True


def parse_linkedin_callback(data):
    match = re.fullmatch(r'(lidefer|liskip|liapplied):([0-9]{1,20})', data or '')
    return (match.group(1), match.group(2)) if match else None


async def setup(ctx):
    async def on_linkedin(msg):
        await msg.answer(await start_manual_pass(ctx))

    async def on_callback(cb):
        parsed = parse_linkedin_callback(cb.data)
        if not parsed:
            await cb.answer('Некорректный идентификатор')
            return
        action, ident = parsed
        defer = action == 'lidefer'
        applied = action == 'liapplied'
        allowed = ('matched',) if defer else ('matched', 'deferred')
        if linkedin_mark(ctx, ident, action, allowed):
            row = ctx.db.linkedin_get(ident)
            await cb.answer('✅ Отметил как отклик' if applied else '📌 Отложено' if defer else '👎 Скрыто')
            if cb.message and row and row['url']:
                buttons = [InlineKeyboardButton(text='🔗 Открыть', url=row['url'])]
                if defer:
                    buttons.append(InlineKeyboardButton(text='✅ Откликнулся вручную', callback_data=f'liapplied:{ident}'))
                kb = InlineKeyboardMarkup(inline_keyboard=[buttons])
                try:
                    await cb.message.edit_reply_markup(reply_markup=kb)
                except Exception:
                    ctx.log.warning('[linkedin] не удалось обновить кнопки', exc_info=True)
        else:
            row = ctx.db.linkedin_get(ident)
            await cb.answer('Уже отмечено как отклик' if applied and row and row['status'] == 'applied'
                            else 'Уже в отложенных' if defer and row and row['status'] == 'deferred' else 'Статус уже изменился')
    dp = ctx.notifier.dp
    owner = ctx.notifier.owner_id
    dp.message.register(on_linkedin, Command('linkedin'), F.from_user.id == owner)
    dp.callback_query.register(on_callback, F.data.startswith('lidefer:'), F.from_user.id == owner)
    dp.callback_query.register(on_callback, F.data.startswith('liskip:'), F.from_user.id == owner)
    dp.callback_query.register(on_callback, F.data.startswith('liapplied:'), F.from_user.id == owner)
    start_background_loop(ctx, 'linkedin', lambda: linkedin_loop(ctx))
