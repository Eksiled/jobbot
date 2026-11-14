"""Rule 4b (#150): a profile without an approved letter style still searches and scores,
but manual replies are warned and the live autopilot does not send."""
from __future__ import annotations

from core.text_gen import profile_tone

GO = "go"
STYLE = "style"
STYLE_LABEL = "✍️ Настроить стиль"
GO_LABEL = "Всё равно откликнуться"
WARNING_TEXT = ("⚠️ Стиль писем не настроен — письмо будет в нейтральном тоне, не похожем на твою манеру.\n"
                "Настроить стиль или откликнуться как есть?")
STYLE_RETRY_TEXT = "Настрой стиль и нажми «Откликнуться» / «Написать» снова — письмо уже будет в твоём тоне."


def style_missing(profile, cfg) -> bool:
    """True when the profile has no approved tone (`approved_tone` warns on a broken record)."""
    return profile_tone(profile, cfg) is None


class _NotifierReply:
    """Minimal `message.answer` adapter so the style menu can be opened outside a callback."""

    def __init__(self, notifier):
        self._notifier = notifier

    async def answer(self, text, reply_markup=None, **_):
        await self._notifier.send(text, reply_markup=reply_markup)


async def ask(ctx) -> str:
    """Warn before a manual reply with a neutral letter; returns `GO` or `STYLE`.

    `STYLE` means the style menu was opened and the caller must stop (the owner replies again after setup).
    Must run from a scheduler task / separate task, never from a message handler (`triage` awaits a button).
    """
    choice = await ctx.notifier.triage(
        WARNING_TEXT, [(STYLE, STYLE_LABEL), (GO, GO_LABEL)], header="Стиль писем")
    if choice != STYLE:
        return GO
    try:
        from part_onboard import style_flow
        await style_flow.menu(ctx, _NotifierReply(ctx.notifier))
        await ctx.notifier.send(STYLE_RETRY_TEXT)
    except Exception as exc:
        ctx.log.warning("[style_gate] could not open the style menu: %s", type(exc).__name__)
        await ctx.notifier.send("Не получилось открыть настройку стиля — открой её в меню профилей («✍️ Стиль писем»).")
    return STYLE
