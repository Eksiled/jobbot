"""Rule 4b (#150): a person without an approved letter style still searches and scores,
but manual replies are warned and the live autopilot does not send.

The tone is shared by all of a person's profiles: the style counts as approved when at least one profile
has an approved tone, and letters for a profile without its own tone use that one (`effective_tone`).
"""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.letter_manner import manner_from_style
from core.onboard_gate import app_profiles
from core.text_gen import profile_tone

GO = "go"
STYLE = "style"
LATER = "later"
FAILED = "failed"   # the manner step could not be opened (profile not found / error); the caller stops like on LATER
MANNER = "manner"
STYLE_LABEL = "✍️ Настроить стиль"
MANNER_LABEL = "✍️ Настроить манеру"
GO_LABEL = "Всё равно откликнуться"
LATER_LABEL = "⏭ Не сейчас"
STYLE_MENU_CALLBACK = "ostyle:menu"  # handled by part_onboard.style_flow
WARNING_TEXT = "⚠️ Стиль/манера письма не настроены — письмо будет в нейтральном тоне. Настроить?"
STYLE_RETRY_TEXT = "Настрой стиль и нажми «Откликнуться» / «Написать» снова — письмо уже будет в твоём тоне."
MANNER_RETRY_TEXT = "Пройди шаг манеры и нажми «Откликнуться» / «Написать» снова — письмо уже будет в твоей манере."
AUTOPILOT_NOTICE_TEXT = "Автопилот не отправляет: стиль писем не одобрен."

_menu_opener = None
_manner_opener = None


def set_menu_opener(opener) -> None:
    """Register `async opener(ctx, message)` that opens the style step (done by part_onboard.style_flow)."""
    global _menu_opener
    _menu_opener = opener


def set_manner_opener(opener) -> None:
    """Register `async opener(ctx, profile_key) -> bool` that starts the manner step (done by part_onboard.manner_flow)."""
    global _manner_opener
    _manner_opener = opener


def style_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=STYLE_LABEL, callback_data=STYLE_MENU_CALLBACK)]])


_tone_cache: dict = {}
_CACHE_LIMIT = 64


def _cached_tone(profile, cfg):
    """`profile_tone` memoised per style record object: a broken record is WARNed once, until profiles are reloaded.

    `approved_tone` logs a WARN for a broken record, so a read failure is never a silent «not approved».
    """
    style = getattr(profile, "style", None)
    if not isinstance(style, dict):
        return profile_tone(profile, cfg)
    hit = _tone_cache.get((id(style), id(cfg)))
    if hit is not None and hit[0] is style and hit[1] is cfg:
        return hit[2]
    tone = profile_tone(profile, cfg)
    if len(_tone_cache) >= _CACHE_LIMIT:
        _tone_cache.clear()
    _tone_cache[(id(style), id(cfg))] = (style, cfg, tone)
    return tone


def effective_tone(ctx, profile):
    """Own approved tone of the profile, else the approved tone of any other profile of the person, else None."""
    cfg = getattr(ctx.app, "cfg", None)
    tone = _cached_tone(profile, cfg)
    if tone is not None:
        return tone
    for other in app_profiles(ctx.app):
        if other is profile:
            continue
        tone = _cached_tone(other, cfg)
        if tone is not None:
            return tone
    return None


def has_manner(profile) -> bool:
    """The profile has a valid saved `style.manner` (#190); the manner is per profile, not shared like the tone."""
    return manner_from_style(getattr(profile, "style", None)) is not None


def style_missing(ctx, profile) -> bool:
    """No approved tone (own or shared) and no manner of this profile: the gate asks before a neutral letter."""
    return effective_tone(ctx, profile) is None and not has_manner(profile)


def person_style_missing(ctx) -> bool:
    """True when none of the person's profiles has an approved tone or a saved manner (#190: the manner is enough)."""
    cfg = getattr(ctx.app, "cfg", None)
    return all(_cached_tone(p, cfg) is None and not has_manner(p) for p in app_profiles(ctx.app))


class _NotifierReply:
    """Minimal `message.answer` adapter so the style menu can be opened outside a callback."""

    def __init__(self, notifier):
        self._notifier = notifier

    async def answer(self, text, reply_markup=None, **_):
        await self._notifier.send(text, reply_markup=reply_markup)


def _profile_key(ctx, profile):
    profiles = getattr(ctx.app, "profiles", None) or {}
    return next((key for key, value in profiles.items() if value is profile), None)


async def ask(ctx, profile=None) -> str:
    """Warn before a manual reply with a neutral letter; returns `GO`, `STYLE`, `LATER` or `FAILED`.

    `STYLE` — the style menu or the manner step was opened; `LATER` — the owner declined for now; `FAILED` — the manner step could not be opened (the owner was told). On both the caller
    must stop and leave the vacancy as it was. Must run from a scheduler task / separate task, never from a message
    handler (`triage` awaits a button). `profile` — the one the letter is written for (the manner step is per profile).
    """
    options = [(STYLE, STYLE_LABEL)]
    if profile is not None and _manner_opener is not None:
        options.append((MANNER, MANNER_LABEL))
    choice = await ctx.notifier.triage(WARNING_TEXT, [*options, (GO, GO_LABEL), (LATER, LATER_LABEL)],
                                       header="Стиль писем")
    if choice == GO:
        return GO
    if choice == MANNER:
        try:
            key = _profile_key(ctx, profile)
            if key is None:
                raise LookupError("profile is not in app.profiles")
            if not await _manner_opener(ctx, key):
                return LATER                      # start() already told the owner why
            await ctx.notifier.send(MANNER_RETRY_TEXT)
        except Exception as exc:
            ctx.log.warning("[style_gate] could not open the manner step: %s", type(exc).__name__)
            await ctx.notifier.send("Не получилось открыть настройку манеры — открой её в меню «✍️ Стиль писем».")
            return FAILED
        return STYLE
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
