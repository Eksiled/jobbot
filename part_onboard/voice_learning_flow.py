"""I/O for «learning from edits» (#190 Ч3): after a letter is sent, look at the new edited letters of ALL profiles together (#193: one voice per person);
once there are `letters.voice_learn_every` of them, ask the LLM what the person systematically changes and show the same
confirmation screen as Ч2 (`voice_rules_flow`). Pure logic — `core/voice_learning.py`.

Runs as a background task (`schedule`), never inside a message handler and without waiting for buttons (CLAUDE.md: no
`await confirm()` in handlers — here the screen is a plain message with callback buttons handled by `voice_rules_flow`).
Proposals need a saved manner (confirmed rules do not reach letters without it); otherwise the person is told once to
run «✍️ Манера письма» and the edited pairs keep accumulating. An LLM failure leaves the cursor, so the next
send retries the same pairs. No letter text is written to the log.
"""
from __future__ import annotations

import asyncio
import logging
import secrets

from core import person_voice
from core import voice_learning as vl
from core import voice_rules as vr
from core.letter_manner import manner_from_style
from part_onboard import voice_rules_flow as flow

_LOG = logging.getLogger(__name__)
_TASKS: set[asyncio.Task] = set()
TEXT_NO_MANNER = ("Ты правишь мои черновики — по правкам я мог бы предложить правила твоего голоса. Но они работают "
                  "только вместе с манерой письма: пройди «✍️ Манера письма» в меню «Стиль писем», и я предложу правила.")


def schedule(ctx, letter_profile: str) -> None:
    """Fire-and-forget `learn` right after a send of a letter written on `letter_profile` (a letter without one is not a
    trigger). Needs a running loop. Never raises."""
    try:
        task = asyncio.get_running_loop().create_task(learn(ctx, letter_profile))
    except RuntimeError:
        return
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def learn(ctx, letter_profile: str) -> None:
    """One check. Never raises: a crash is a WARN, the pairs stay un-analysed."""
    if not letter_profile or flow.RUN_KEY in flow.RUNNING:
        return
    flow.RUNNING.add(flow.RUN_KEY)
    try:
        await _learn(ctx)
    except Exception as exc:  # noqa: BLE001 — сбой разбора не должен ломать отправку/аутрич
        _LOG.warning("Voice learning crashed: %s", type(exc).__name__)
    finally:
        flow.RUNNING.discard(flow.RUN_KEY)


async def _learn(ctx) -> None:
    letters = ctx.app.cfg.letters
    if getattr(ctx, "textgen", None) is None:
        return
    cursor = ctx.db.get_meta(person_voice.CURSOR_KEY)
    rows = await asyncio.to_thread(ctx.db.edited_letter_rows, cursor)      # all profiles together
    mine = vl.new_pairs(vl.edited_pairs(rows), cursor)
    if len(mine) < letters.voice_learn_every:
        return
    voice = person_voice.load(ctx.db)
    if manner_from_style(voice) is None:
        if ctx.db.get_meta(person_voice.TOLD_KEY) is None:
            await ctx.notifier.send(TEXT_NO_MANNER)
            ctx.db.set_meta(person_voice.TOLD_KEY, "1")      # only after a successful send: a failed one is retried
        return
    if flow.pending_draft(ctx) is not None:              # another proposal is still on screen: retry on the next send
        return
    rules = await asyncio.to_thread(ctx.textgen.learn_voice_from_edits, mine, vr.known_texts(voice), cfg=ctx.app.cfg)
    if rules is None:                                    # LLM failure ≠ «nothing systematic»: pairs stay un-analysed
        _LOG.warning("Voice learning: LLM unavailable, will retry on the next send")
        return
    if not rules:
        ctx.db.set_meta(person_voice.CURSOR_KEY, vl.next_cursor(mine))
        return
    draft = vr.new_draft(secrets.token_hex(3), rules, vr.DRAFT_EDITS)
    flow.save_draft(ctx.db, draft)                       # the buttons need the draft: save first, undo if the screen fails
    try:
        await ctx.notifier.send(flow.draft_text(draft), reply_markup=flow.draft_markup(draft))
    except Exception:
        ctx.db.delete_meta(flow.DRAFT_KEY)
        raise                                            # learn() logs a WARN; the cursor stays, the pairs are retried
    ctx.db.set_meta(person_voice.CURSOR_KEY, vl.next_cursor(mine))
