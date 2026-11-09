"""Owner controls for the read-only Habr vacancy source."""
import re

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.background import start_background_loop
from part_habr.runner import habr_loop


def parse_habr_callback(data):
    match = re.fullmatch(r'(habrdefer|habrskip):([0-9]{1,15})', data or '')
    return (match.group(1), match.group(2)) if match else None


async def setup(ctx):
    async def on_callback(cb):
        parsed = parse_habr_callback(cb.data)
        if not parsed:
            await cb.answer('Некорректный идентификатор')
            return
        action, ident = parsed
        defer = action == 'habrdefer'
        target = 'deferred' if defer else 'declined'
        allowed = ('matched',) if defer else ('matched', 'deferred')
        if ctx.db.habr_set_status(ident, allowed, target):
            row = ctx.db.habr_get(ident)
            ctx.db.log('habr', target, target=ident, result='ok')
            await cb.answer('📌 Отложено' if defer else '👎 Скрыто')
            if cb.message and row and row['url']:
                kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='🔗 Открыть', url=row['url'])]])
                await cb.message.edit_reply_markup(reply_markup=kb)
        else:
            row = ctx.db.habr_get(ident)
            await cb.answer('Уже в отложенных' if defer and row and row['status'] == 'deferred' else 'Статус уже изменился')
    dp = ctx.notifier.dp
    owner = ctx.notifier.owner_id
    dp.callback_query.register(on_callback, F.data.startswith('habrdefer:'), F.from_user.id == owner)
    dp.callback_query.register(on_callback, F.data.startswith('habrskip:'), F.from_user.id == owner)
    start_background_loop(ctx, 'habr', lambda: habr_loop(ctx))
