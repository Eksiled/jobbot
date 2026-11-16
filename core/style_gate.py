"""Rule 4b (#150, #195): a person without a saved letter manner still searches and scores, but manual replies are
warned and the live autopilot does not send.

The manner is shared by all of a person's profiles (`core.person_voice`); without it letters are neutral.
The old per-profile tone is gone (#195) — only the manner counts.
"""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import person_voice
from core.letter_manner import manner_from_style

GO = "go"
LATER = "later"
FAILED = "failed"   # the manner step could not be opened (profile not found / error); the caller stops like on LATER
MANNER = "manner"   # the manner step was opened; the caller stops and leaves the vacancy as it was
MANNER_LABEL = "✍️ Настроить манеру"
GO_LABEL = "Всё равно откликнуться"
LATER_LABEL = "⏭ Не сейчас"
MANNER_MENU_CALLBACK = "omanner:menu"  # handled by part_onboard.manner_flow (starts the step or shows its screen)
WARNING_TEXT = "⚠️ Манера письма не настроена — письмо будет нейтральным, без твоего стиля. Настроить манеру?"
MANNER_RETRY_TEXT = "Пройди шаг манеры и нажми «Откликнуться» / «Написать» снова — письмо уже будет в твоей манере."
AUTOPILOT_NOTICE_TEXT = "Автопилот не отправляет: манера письма не настроена."

_manner_opener = None


def set_manner_opener(opener) -> None:
    """Register `async opener(ctx) -> bool` that starts the manner step (done by part_onboard.manner_flow)."""
    global _manner_opener
    _manner_opener = opener


def manner_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=MANNER_LABEL, callback_data=MANNER_MENU_CALLBACK)]])


def voice_of(ctx) -> dict:
    """The person's saved voice (manner + voice rules, shared by all profiles, #193); `{}` when there is none."""
    return person_voice.load(ctx.db)


def has_manner(ctx) -> bool:
    """The person has a valid saved manner."""
    return manner_from_style(voice_of(ctx)) is not None


def style_missing(ctx) -> bool:
    """No saved manner: the gate asks before a neutral letter."""
    return not has_manner(ctx)


async def ask(ctx) -> str:
    """Warn before a manual reply with a neutral letter; returns `GO`, `MANNER`, `LATER` or `FAILED`.

    `MANNER` — the manner step was opened; `LATER` — the owner declined for now; `FAILED` — the manner step could not
    be opened (the owner was told). On all but `GO` the caller must stop and leave the vacancy as it was. Must run from a
    scheduler task / separate task, never from a message handler (`triage` awaits a button).
    """
    choice = await ctx.notifier.triage(WARNING_TEXT, [(MANNER, MANNER_LABEL), (GO, GO_LABEL), (LATER, LATER_LABEL)],
                                       header="Манера письма")
    if choice == GO:
        return GO
    if choice != MANNER:
        return LATER
    try:
        if _manner_opener is None:
            await ctx.notifier.send("Открой настройку манеры:", reply_markup=manner_keyboard())
            return MANNER
        if not await _manner_opener(ctx):
            return LATER                      # start() already told the owner why
        await ctx.notifier.send(MANNER_RETRY_TEXT)
    except Exception as exc:
        ctx.log.warning("[style_gate] could not open the manner step: %s", type(exc).__name__)
        await ctx.notifier.send("Не получилось открыть настройку манеры — открой её в меню «✍️ Стиль писем».")
        return FAILED
    return MANNER
