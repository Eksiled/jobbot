"""Rule 4b (#150): a person without an approved letter style still searches and scores,
but manual replies are warned and the live autopilot does not send.

The tone is shared by all of a person's profiles: the style counts as approved when at least one profile
has an approved tone, and letters for a profile without its own tone use that one (`effective_tone`).
"""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.onboard_gate import app_profiles
from core.text_gen import profile_tone

GO = "go"
STYLE = "style"
LATER = "later"
STYLE_LABEL = "✍️ Настроить стиль"
GO_LABEL = "Всё равно откликнуться"
LATER_LABEL = "⏭ Не сейчас"
STYLE_MENU_CALLBACK = "ostyle:menu"  # handled by part_onboard.style_flow
WARNING_TEXT = ("⚠️ Стиль писем не настроен — письмо будет в нейтральном тоне, не похожем на твою манеру.\n"
                "Настроить стиль или откликнуться как есть?")
STYLE_RETRY_TEXT = "Настрой стиль и нажми «Откликнуться» / «Написать» снова — письмо уже будет в твоём тоне."
AUTOPILOT_NOTICE_TEXT = "Автопилот не отправляет: стиль писем не одобрен."

_menu_opener = None


def set_menu_opener(opener) -> None:
    """Register `async opener(ctx, message)` that opens the style step (done by part_onboard.style_flow)."""
    global _menu_opener
    _menu_opener = opener


def style_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=STYLE_LABEL, callback_data=STYLE_MENU_CALLBACK)]])


def effective_tone(ctx, profile):
    """Own approved tone of the profile, else the approved tone of any other profile of the person, else None.

    `approved_tone` logs a WARN for a broken record, so a read failure is never a silent «not approved».
    """
    cfg = getattr(ctx.app, "cfg", None)
    tone = profile_tone(profile, cfg)
    if tone is not None:
        return tone
    for other in app_profiles(ctx.app):
        if other is profile:
            continue
        tone = profile_tone(other, cfg)
        if tone is not None:
            return tone
    return None


def style_missing(ctx, profile) -> bool:
    return effective_tone(ctx, profile) is None


class _NotifierReply:
    """Minimal `message.answer` adapter so the style menu can be opened outside a callback."""

    def __init__(self, notifier):
        self._notifier = notifier

    async def answer(self, text, reply_markup=None, **_):
        await self._notifier.send(text, reply_markup=reply_markup)


async def ask(ctx) -> str:
    """Warn before a manual reply with a neutral letter; returns `GO`, `STYLE` or `LATER`.

    `STYLE` — the style menu was opened; `LATER` — the owner declined for now. On both the caller must stop
    and leave the vacancy as it was. Must run from a scheduler task / separate task, never from a message handler
    (`triage` awaits a button).
    """
    choice = await ctx.notifier.triage(
        WARNING_TEXT, [(STYLE, STYLE_LABEL), (GO, GO_LABEL), (LATER, LATER_LABEL)], header="Стиль писем")
    if choice == GO:
        return GO
    if choice != STYLE:
        return LATER
    try:
        if _menu_opener is not None:
            await _menu_opener(ctx, _NotifierReply(ctx.notifier))
        else:
            await ctx.notifier.send("Открой настройку стиля:", reply_markup=style_menu_keyboard())
        await ctx.notifier.send(STYLE_RETRY_TEXT)
    except Exception as exc:
        ctx.log.warning("[style_gate] could not open the style menu: %s", type(exc).__name__)
        await ctx.notifier.send("Не получилось открыть настройку стиля — открой её в меню профилей («✍️ Стиль писем»).")
    return STYLE
