"""Telegram I/O for «правила голоса» (#190 Ч2): the bot's LLM extracts 3-6 rules from the saved manner samples, the person
switches each on/off with buttons and saves. Confirmed rules -> `style.voice_rules` (and into letters via
`core.text_gen.manner_block`), switched-off ones are stored as `rejected` and never offered again.

Entry points: `propose` right after the manner step (`manner_flow._finish`) and the «🧬 Правила голоса» button of the style
menu (`ovr:menu`). Rules/statuses/draft logic is pure — `core/voice_rules.py`. No sample text is written to the log.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from datetime import UTC, datetime

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import voice_rules as vr
from part_onboard.manner_flow import SAMPLES_KEY

_LOG = logging.getLogger(__name__)
PREFIX = "ovr:"
DRAFT_KEY = "voice_rules_draft"
RUNNING: set[str] = set()     # shared with voice_learning_flow; profile keys with an LLM call in flight (double click protection)

MENU_LABEL = "🧬 Правила голоса"
TEXT_WORKING = "Смотрю на твои образцы — выделяю черты манеры…"
TEXT_NO_SAMPLES = "Нет сохранённых образцов для этого профиля. Сначала пройди «✍️ Манера письма»."
TEXT_NO_LLM = "Нейросеть сейчас недоступна — попробуй позже из меню «Стиль писем» → «🧬 Правила голоса»."
TEXT_FAILED = "Не получилось выделить правила (нейросеть недоступна или ответила непонятно). Попробуем ещё раз?"
TEXT_NOTHING_NEW = "Новых черт не нашёл — всё, что заметно в образцах, ты уже обработал(а)."
TEXT_SCREEN_EDITS = ("В последних письмах ты несколько раз правил(а) мои черновики одинаково. Заметил:\n\n{items}\n\n"
                     "Запомнить как правила твоего голоса? Отметь кнопками (✅ — запомнить, ⬜ — убрать) и сохрани. "
                     "Убранные больше предлагать не буду.")
TEXT_SCREEN = ("По твоим образцам я заметил такие черты письма:\n\n{items}\n\nОтметь кнопками, какие из них про тебя "
               "(✅ — оставить, ⬜ — убрать), и сохрани. Убранные больше предлагать не буду.")


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows])


def menu_button():
    """Row for the style menu: (label, callback data)."""
    return MENU_LABEL, PREFIX + "menu"


def draft_markup(draft):
    run = draft["run"]
    toggles = [(f"{'⬜' if i in draft['off'] else '✅'} {i + 1}", f"{PREFIX}t:{run}:{i}") for i in range(len(draft["rules"]))]
    rows = [toggles[i:i + 3] for i in range(0, len(toggles), 3)]
    rows.append([("💾 Сохранить выбранные", f"{PREFIX}save:{run}")])
    if draft.get("kind") == vr.DRAFT_EDITS:     # the analysed edits are marked done: «redo» has nothing to re-read
        rows.append([("❌ Не надо", f"{PREFIX}no:{run}")])
    else:
        rows.append([("🔁 Переделать", f"{PREFIX}redo:{run}"), ("❌ Не надо", f"{PREFIX}no:{run}")])
    return _kb(rows)


def draft_text(draft):
    template = TEXT_SCREEN_EDITS if draft.get("kind") == vr.DRAFT_EDITS else TEXT_SCREEN
    return template.format(items="\n".join(f"{i + 1}. {text}" for i, text in enumerate(draft["rules"])))


def _retry_markup(key):
    return _kb([[("🔁 Повторить", f"{PREFIX}again:{key}"), ("Позже", f"{PREFIX}later")]])


def load_draft(db):
    raw = db.get_meta(DRAFT_KEY)
    if raw is None:
        return None
    try:
        draft = vr.check_draft(json.loads(raw))
    except (TypeError, ValueError) as exc:
        _LOG.warning("Could not decode voice rules draft: %s", type(exc).__name__)
        return None
    if draft is None:
        _LOG.warning("Voice rules draft is corrupt")
    return draft


def save_draft(db, draft):
    db.set_meta(DRAFT_KEY, json.dumps(draft, ensure_ascii=False))


def pending_draft(ctx):
    """The draft still waiting for an answer, or None. Expired (`letters.voice_draft_ttl_hours`) and corrupt drafts are
    removed so that they do not block new proposals."""
    if ctx.db.get_meta(DRAFT_KEY) is None:
        return None
    draft = load_draft(ctx.db)
    if draft is None or vr.draft_expired(draft, ctx.app.cfg.letters.voice_draft_ttl_hours):
        ctx.db.delete_meta(DRAFT_KEY)
        return None
    return draft


def _binding(ctx, key):
    return next((b for b in ctx.app.cfg.resumes if b.key == key), None)


def style_of(ctx, key):
    profile = ctx.app.profiles.get(key)
    return dict(getattr(profile, "style", None) or {}) if profile is not None else None


def _samples(ctx, key):
    raw = ctx.db.get_meta(SAMPLES_KEY + key)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return data if isinstance(data, list) and data and all(isinstance(x, str) and x for x in data) else None


async def propose(ctx, message, profile_key, *, extra_known=()):
    """Extract rules from the saved samples of `profile_key` and show the confirmation screen. Never raises."""
    if profile_key in RUNNING:
        await message.answer("Уже выделяю правила — подожди минуту.")
        return
    live = pending_draft(ctx)
    if live is not None and live["kind"] == vr.DRAFT_EDITS:
        await message.answer("Сначала ответь на предложение правил по твоим правкам выше (или нажми «❌ Не надо») — "
                             "потом выделю правила заново.")
        return
    style = style_of(ctx, profile_key)
    samples = _samples(ctx, profile_key)
    if style is None or samples is None:
        await message.answer(TEXT_NO_SAMPLES)
        return
    if getattr(ctx, "textgen", None) is None:
        await message.answer(TEXT_NO_LLM)
        return
    RUNNING.add(profile_key)
    try:
        await message.answer(TEXT_WORKING)
        known = [*vr.known_texts(style), *extra_known]
        try:
            rules = await asyncio.to_thread(ctx.textgen.extract_voice_rules, samples, known, cfg=ctx.app.cfg)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети ≠ «правил нет»
            _LOG.warning("Voice rules extraction crashed: %s", type(exc).__name__)
            rules = None
        if rules is None:
            await message.answer(TEXT_FAILED, reply_markup=_retry_markup(profile_key))
            return
        if not rules:
            await message.answer(TEXT_NOTHING_NEW)
            return
        draft = vr.new_draft(secrets.token_hex(3), profile_key, rules)
        save_draft(ctx.db, draft)
        await message.answer(draft_text(draft), reply_markup=draft_markup(draft))
    finally:
        RUNNING.discard(profile_key)


def _write(ctx, key, decisions):
    """Store decisions in `style.voice_rules` (other style fields kept). Raises on a failed write."""
    import part_onboard
    binding = _binding(ctx, key)
    current = style_of(ctx, key)
    if binding is None or current is None:
        raise LookupError("profile is not loaded")      # не затираем style пустым словарём
    rules = vr.with_decisions(current, decisions, datetime.now(UTC).isoformat())
    part_onboard.update_profile_yaml(ctx, binding, {"style": {**current, "voice_rules": rules}})


def current_text(ctx, key):
    texts = vr.confirmed_texts(style_of(ctx, key))
    if not texts:
        return "Подтверждённых правил голоса пока нет."
    return "Правила голоса, которые используются в письмах:\n\n" + "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))


def _tag(text):
    """Short stable id of a rule for the remove button: an index would hit another rule after an earlier removal."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def current_markup(ctx, key):
    texts = vr.confirmed_texts(style_of(ctx, key))
    buttons = [(f"🗑 {i + 1}", f"{PREFIX}rm:{key}:{_tag(t)}") for i, t in enumerate(texts)]
    rows = [buttons[n:n + 3] for n in range(0, len(buttons), 3)]
    rows.append([("🔁 Выделить заново", f"{PREFIX}again:{key}")])
    return _kb(rows)


async def _show_current(ctx, message, key):
    await message.answer(current_text(ctx, key), reply_markup=current_markup(ctx, key))


async def _menu(ctx, cb):
    keys = [b.key for b in ctx.app.cfg.resumes]
    await cb.answer()
    if len(keys) == 1:
        await _show_current(ctx, cb.message, keys[0])
    elif keys:
        await cb.message.answer("Для какого профиля показать правила голоса?",
                                reply_markup=_kb([[(key, f"{PREFIX}pick:{key}")] for key in keys]))
    else:
        await cb.message.answer("Правила голоса настраиваются для профилей из меню; такого профиля сейчас нет.")


async def on_callback(ctx, cb):
    action, _, rest = cb.data[len(PREFIX):].partition(":")
    if action == "menu":
        await _menu(ctx, cb)
        return
    if action in ("pick", "again", "later", "rm"):
        await _key_action(ctx, cb, action, rest)
        return
    run, _, payload = rest.partition(":")
    draft = load_draft(ctx.db)
    if not draft or run != draft["run"]:
        await cb.answer("Кнопка устарела.", show_alert=True)
        return
    if action == "t":
        updated = vr.toggle(draft, int(payload)) if payload.isdigit() else None
        if updated is None:
            await cb.answer("Кнопка устарела.", show_alert=True)
            return
        save_draft(ctx.db, updated)
        await cb.answer()
        await cb.message.edit_reply_markup(reply_markup=draft_markup(updated))
        return
    if action in ("save", "no"):
        decisions = vr.draft_decisions(draft) if action == "save" else [(t, vr.REJECTED) for t in draft["rules"]]
        try:
            _write(ctx, draft["profile_key"], decisions)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Could not save voice rules for %s: %s", draft["profile_key"], type(exc).__name__)
            await cb.answer("Не удалось записать в профиль — нажми ещё раз.", show_alert=True)
            return
        ctx.db.delete_meta(DRAFT_KEY)
        await cb.answer()
        kept = sum(1 for _, s in decisions if s == vr.CONFIRMED)
        await cb.message.answer(f"Сохранено правил: {kept} из {len(decisions)}. Они будут учитываться в письмах."
                                if kept else "Хорошо, эти правила использовать не буду и предлагать их больше не стану.")
        return
    if action == "redo" and draft.get("kind") == vr.DRAFT_SAMPLES:
        ctx.db.delete_meta(DRAFT_KEY)
        await cb.answer()
        await propose(ctx, cb.message, draft["profile_key"], extra_known=draft["rules"])
        return
    await cb.answer("Кнопка устарела.", show_alert=True)


async def _key_action(ctx, cb, action, key):
    if action == "later":
        await cb.answer()
        return
    if action != "rm" and _binding(ctx, key) is None:
        await cb.answer("Кнопка устарела.", show_alert=True)
        return
    await cb.answer()
    if action == "pick":
        await _show_current(ctx, cb.message, key)
    elif action == "again":
        await propose(ctx, cb.message, key)
    else:       # rm:<key>:<tag> — move a confirmed rule to rejected
        profile_key, _, tag = key.rpartition(":")
        texts = vr.confirmed_texts(style_of(ctx, profile_key)) if _binding(ctx, profile_key) else []
        text = next((t for t in texts if _tag(t) == tag), None)
        if text is None:
            await cb.message.answer("Кнопка устарела.")
            return
        try:
            _write(ctx, profile_key, [(text, vr.REJECTED)])
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Could not remove voice rule for %s: %s", profile_key, type(exc).__name__)
            await cb.message.answer("Не удалось записать в профиль — попробуй ещё раз.")
            return
        await _show_current(ctx, cb.message, profile_key)


def register(ctx):
    owner = ctx.notifier.owner_id

    async def callback_handler(cb):
        await on_callback(ctx, cb)

    ctx.notifier.dp.callback_query.register(callback_handler, F.data.startswith(PREFIX), F.from_user.id == owner)
