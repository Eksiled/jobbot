"""Owner controls for the read-only Habr vacancy source."""
import re

from aiogram import F
from aiogram.types import InlineKeyboardButton

from core.background import start_background_loop
from core.config import HabrCfg
from part_habr.card_state import final_card_markup, forget_card
from part_habr.logic import normalize_division
from part_habr.runner import habr_loop

HABR_DEFERRED_OPTIONS = [
    ('applied', '✅ Откликнулся вручную'),
    ('defer', '📌 Отложить'),
    ('decline', '👎 Не интересно'),
]


def habr_mark(ctx, ident, action, allowed_from):
    target, metric = {
        'habrapplied': ('applied', 'applied_manual'),
        'habrdefer': ('deferred', 'deferred'),
        'habrskip': ('declined', 'declined'),
    }[action]
    if not ctx.db.habr_set_status(ident, allowed_from, target):
        return False
    try:
        ctx.db.log('habr', metric, target=ident, result='ok')
    except Exception:
        ctx.log.warning('[habr] не удалось записать метрику', exc_info=True)
    return True


def parse_habr_callback(data):
    match = re.fullmatch(r'(habrdefer|habrskip|habrapplied):([0-9]{1,15})', data or '')
    return (match.group(1), match.group(2)) if match else None


def missing_default_divisions(configured, defaults):
    configured_names = {normalize_division(value) for value in configured}
    return [value for value in defaults if normalize_division(value) not in configured_names]


async def setup(ctx):
    cfg = ctx.app.cfg.habr
    if cfg.enabled:
        defaults = HabrCfg.model_fields['divisions'].default_factory()
        missing = missing_default_divisions(cfg.divisions, defaults)
        if missing:
            message = ('⚠️ Хабр: не отслеживаются специализации из списка по умолчанию: '
                       + ', '.join(missing)
                       + '. Список habr.divisions в overrides заменяет список по умолчанию целиком.')
            ctx.log.warning('[habr] %s', message)
            try:
                await ctx.notifier.send(message)
            except Exception as exc:
                ctx.log.warning('[habr] division notice failed: %s', type(exc).__name__)

    async def on_callback(cb):
        parsed = parse_habr_callback(cb.data)
        if not parsed:
            await cb.answer('Некорректный идентификатор')
            return
        action, ident = parsed
        defer = action == 'habrdefer'
        applied = action == 'habrapplied'
        allowed = ('matched',) if defer else ('matched', 'deferred')
        if habr_mark(ctx, ident, action, allowed):
            if not defer:
                forget_card(ctx, ident)
            row = ctx.db.habr_get(ident)
            await cb.answer('✅ Отметил как отклик' if applied else '📌 Отложено' if defer else '👎 Скрыто')
            if cb.message and row and (row['url'] or not defer):
                kb = final_card_markup(row['url'])
                if defer and kb:
                    buttons = kb.inline_keyboard[0]
                    buttons.append(InlineKeyboardButton(text='✅ Откликнулся вручную', callback_data=f'habrapplied:{ident}'))
                try:
                    await cb.message.edit_reply_markup(reply_markup=kb)
                except Exception:
                    ctx.log.warning('[habr] не удалось обновить кнопки', exc_info=True)
        else:
            row = ctx.db.habr_get(ident)
            await cb.answer('Уже отмечено как отклик' if applied and row and row['status'] == 'applied'
                            else 'Уже в отложенных' if defer and row and row['status'] == 'deferred' else 'Статус уже изменился')
    dp = ctx.notifier.dp
    owner = ctx.notifier.owner_id
    dp.callback_query.register(on_callback, F.data.startswith('habrdefer:'), F.from_user.id == owner)
    dp.callback_query.register(on_callback, F.data.startswith('habrskip:'), F.from_user.id == owner)
    dp.callback_query.register(on_callback, F.data.startswith('habrapplied:'), F.from_user.id == owner)
    start_background_loop(ctx, 'habr', lambda: habr_loop(ctx))
