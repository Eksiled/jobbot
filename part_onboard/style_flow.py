"""Меню «✍️ Стиль писем» (#195: тон убран — остались манера и правила голоса) и предложение настроить манеру."""
from __future__ import annotations

import logging

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import style_gate
from part_onboard import form_flow, manner_flow, voice_rules_flow

_LOG = logging.getLogger(__name__)
PREFIX = "ostyle:"
TEXT_OFFER = "Хочешь настроить манеру письма — как ты обычно пишешь рекрутёрам?"
TEXT_MANNER_SET = "Манера письма настроена — письма пишутся в твоей манере."
TEXT_MANNER_UNSET = "Манера не настроена — письма нейтральные."
TEXT_LATER = "Хорошо. Настроить манеру можно в меню профилей («✍️ Стиль писем»)."


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows])


async def offer(ctx, message):
    """After the first profile: offer the manner step (unless the person already has a manner)."""
    if style_gate.has_manner(ctx):
        return
    await message.answer(TEXT_OFFER, reply_markup=_kb([
        [("Пройти сейчас", manner_flow.PREFIX + "menu"), ("Позже", PREFIX + "later")]]))


async def menu(ctx, message):
    text = TEXT_MANNER_SET if style_gate.has_manner(ctx) else TEXT_MANNER_UNSET
    await message.answer(text, reply_markup=_kb([
        [manner_flow.menu_button()],
        [voice_rules_flow.menu_button()],
        [("⬅ Назад", "set:prof")],
    ]))


async def on_callback(ctx, cb):
    action = cb.data[len(PREFIX):].partition(":")[0]
    if action == "menu":
        if form_flow.is_busy(ctx):
            await cb.answer("Сначала закончи анкету.", show_alert=True)
            return
        await cb.answer()
        await menu(ctx, cb.message)
    elif action == "later":
        await cb.answer()
        await cb.message.answer(TEXT_LATER)
    else:
        await cb.answer("Кнопка устарела.", show_alert=True)


def register(ctx):
    owner = ctx.notifier.owner_id

    async def callback_handler(cb):
        await on_callback(ctx, cb)

    ctx.notifier.dp.callback_query.register(callback_handler, F.data.startswith(PREFIX), F.from_user.id == owner)
