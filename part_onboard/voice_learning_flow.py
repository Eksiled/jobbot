"""I/O for «learning from edits» (#190 Ч3): after a letter of a profile is sent, look at the profile's new edited letters;
once there are `letters.voice_learn_every` of them, ask the LLM what the person systematically changes and show the same
confirmation screen as Ч2 (`voice_rules_flow`). Pure logic — `core/voice_learning.py`.

Runs as a background task (`schedule`), never inside a message handler and without waiting for buttons (CLAUDE.md: no
`await confirm()` in handlers — here the screen is a plain message with callback buttons handled by `voice_rules_flow`).
Only profiles with a saved manner get proposals (confirmed rules do not reach letters without a manner); others are told
once to run «✍️ Манера письма» and their edited pairs keep accumulating. An LLM failure leaves the cursor, so the next
send retries the same pairs. No letter text is written to the log.
"""
from __future__ import annotations

import asyncio
import logging
import secrets

from core import voice_learning as vl
from core import voice_rules as vr
from core.letter_manner import manner_from_style
from part_onboard import voice_rules_flow as flow

_LOG = logging.getLogger(__name__)
_TASKS: set[asyncio.Task] = set()
TOLD_KEY = "voice_learn_nomanner_told:"
TEXT_NO_MANNER = ("Ты правишь мои черновики — по правкам я мог бы предложить правила твоего голоса. Но они работают "
                  "только вместе с манерой письма: пройди «✍️ Манера письма» в меню «Стиль писем», и я предложу правила.")


def schedule(ctx, profile_key: str) -> None:
    """Fire-and-forget `learn` (call right after a send; needs a running loop). Never raises."""
    try:
        task = asyncio.get_running_loop().create_task(learn(ctx, profile_key))
    except RuntimeError:
        return
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def learn(ctx, profile_key: str) -> None:
    """One check for `profile_key`. Never raises: a crash is a WARN, the pairs stay un-analysed."""
    if not profile_key or profile_key in flow.RUNNING:
        return
    flow.RUNNING.add(profile_key)
    try:
        await _learn(ctx, profile_key)
    except Exception as exc:  # noqa: BLE001 — сбой разбора не должен ломать отправку/аутрич
        _LOG.warning("Voice learning crashed for %s: %s", profile_key, type(exc).__name__)
    finally:
        flow.RUNNING.discard(profile_key)


async def _learn(ctx, key: str) -> None:
    letters = ctx.app.cfg.letters
    style = flow.style_of(ctx, key)
    if style is None or getattr(ctx, "textgen", None) is None:
        return
    cursor = ctx.db.get_meta(vl.cursor_key(key))
    rows = await asyncio.to_thread(ctx.db.edited_letter_rows, key, cursor)
    mine = vl.new_pairs(vl.edited_pairs(rows), {key: cursor}).get(key, [])
    if len(mine) < letters.voice_learn_every:
        return
    if manner_from_style(style) is None:
        if ctx.db.get_meta(TOLD_KEY + key) is None:
            await ctx.notifier.send(TEXT_NO_MANNER)
            ctx.db.set_meta(TOLD_KEY + key, "1")         # only after a successful send: a failed one is retried
        return
    if flow.pending_draft(ctx) is not None:              # another proposal is still on screen: retry on the next send
        return
    rules = await asyncio.to_thread(ctx.textgen.learn_voice_from_edits, mine, vr.known_texts(style), cfg=ctx.app.cfg)
    if rules is None:                                    # LLM failure ≠ «nothing systematic»: pairs stay un-analysed
        _LOG.warning("Voice learning: LLM unavailable for %s, will retry on the next send", key)
        return
    if not rules:
        ctx.db.set_meta(vl.cursor_key(key), vl.next_cursor(mine))
        return
    draft = vr.new_draft(secrets.token_hex(3), key, rules, vr.DRAFT_EDITS)
    flow.save_draft(ctx.db, draft)                       # the buttons need the draft: save first, undo if the screen fails
    try:
        await ctx.notifier.send(flow.draft_text(draft), reply_markup=flow.draft_markup(draft))
    except Exception:
        ctx.db.delete_meta(flow.DRAFT_KEY)
        raise                                            # learn() logs a WARN; the cursor stays, the pairs are retried
    ctx.db.set_meta(vl.cursor_key(key), vl.next_cursor(mine))
