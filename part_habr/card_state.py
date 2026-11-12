"""Best-effort tracking and updating of delivered Habr cards."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def final_card_markup(url):
    if not url:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='🔗 Открыть', url=url),
    ]])


def forget_card(ctx, habr_id):
    try:
        ctx.db.delete_meta(f'habr_card:{habr_id}')
    except Exception:
        ctx.log.warning('[habr] не удалось удалить ссылку на карточку', exc_info=True)


def remember_card(ctx, habr_id, message_id):
    try:
        ctx.db.set_meta(f'habr_card:{habr_id}', str(message_id))
        row = ctx.db.habr_get(habr_id)
        if row is not None and row['status'] not in ('matched', 'deferred'):
            forget_card(ctx, habr_id)
    except Exception:
        ctx.log.warning('[habr] не удалось сохранить ссылку на карточку', exc_info=True)


async def refresh_card(ctx, habr_id, url):
    try:
        value = ctx.db.get_meta(f'habr_card:{habr_id}')
    except Exception:
        ctx.log.warning('[habr] не удалось прочитать ссылку на карточку', exc_info=True)
        return
    if value is None:
        return
    try:
        message_id = int(value)
        if message_id <= 0:
            forget_card(ctx, habr_id)
            return
    except (TypeError, ValueError):
        forget_card(ctx, habr_id)
        return
    try:
        await ctx.notifier.bot.edit_message_reply_markup(
            chat_id=ctx.notifier.owner_id, message_id=message_id,
            reply_markup=final_card_markup(url))
    except Exception:
        ctx.log.warning('[habr] не удалось обновить кнопки карточки', exc_info=True)
    finally:
        forget_card(ctx, habr_id)
