"""Owner controls for open job board feeds."""
import re

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.background import start_background_loop
from part_ats.runner import ats_loop

ATS_DEFERRED_OPTIONS = [
    ('applied', '✅ Откликнулся вручную'),
    ('defer', '📌 Отложить'),
    ('decline', '👎 Не интересно'),
]


def ats_mark(ctx, ident, action, allowed_from):
    target, metric = {'atsapplied': ('applied', 'applied_manual'),
                      'atsdefer': ('deferred', 'deferred'),
                      'atsskip': ('declined', 'declined')}[action]
    if not ctx.db.ats_set_status(ident, allowed_from, target):
        return False
    try:
        ctx.db.log('ats', metric, target=str(ident), result='ok')
    except Exception:
        ctx.log.warning('[ats] не удалось записать метрику', exc_info=True)
    return True


def parse_ats_callback(data):
    match = re.fullmatch(r'(atsdefer|atsskip|atsapplied):([0-9]{1,20})', data or '')
    return (match.group(1), match.group(2)) if match else None


async def setup(ctx):
    async def on_callback(cb):
        parsed = parse_ats_callback(cb.data)
        if not parsed:
            await cb.answer('Некорректный идентификатор')
            return
        action, ident = parsed
        defer, applied = action == 'atsdefer', action == 'atsapplied'
        if ats_mark(ctx, ident, action, ('matched',) if defer else ('matched', 'deferred')):
            row = ctx.db.ats_get(ident)
            await cb.answer('✅ Отметил как отклик' if applied else '📌 Отложено' if defer else '👎 Скрыто')
            if cb.message and row and row['url']:
                buttons = [InlineKeyboardButton(text='🔗 Открыть', url=row['url'])]
                if defer:
                    buttons.append(InlineKeyboardButton(text='✅ Откликнулся вручную', callback_data=f'atsapplied:{ident}'))
                try:
                    await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]))
                except Exception:
                    ctx.log.warning('[ats] не удалось обновить кнопки', exc_info=True)
        else:
            row = ctx.db.ats_get(ident)
            await cb.answer('Уже отмечено как отклик' if applied and row and row['status'] == 'applied'
                            else 'Уже в отложенных' if defer and row and row['status'] == 'deferred' else 'Статус уже изменился')
    dp, owner = ctx.notifier.dp, ctx.notifier.owner_id
    for prefix in ('atsdefer:', 'atsskip:', 'atsapplied:'):
        dp.callback_query.register(on_callback, F.data.startswith(prefix), F.from_user.id == owner)
    start_background_loop(ctx, 'ats', lambda: ats_loop(ctx))
