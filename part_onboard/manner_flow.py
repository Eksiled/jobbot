"""Telegram I/O for the «манера письма» step (#185, S3): questions by buttons -> own samples -> `style.manner`.

Entry points (#190): the «✍️ Настроить манеру» button of `core.style_gate.ask` (-> `start`) and the «✍️ Манера письма»
button of the style menu (`omanner:menu`). `register(ctx)` is called from `part_onboard`; the rules reach the old
letters module through `core.text_gen.manner_block`. The old `style_flow` only got the menu button.
"""
from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import style_gate
from core.letter_manner import (
    QUESTIONS,
    ai_like_flags,
    ai_reject_text,
    infer_gender,
    is_ai_like,
    manner_to_dict,
    parse_answers,
    sample_stats,
)
from core.voice import Accepted, Reject, SampleInput, check_sample
from part_onboard import form_flow
from part_onboard import manner_state as state

_LOG = logging.getLogger(__name__)
PREFIX = "omanner:"
DRAFT_KEY = "manner_draft"
SAMPLES_KEY = "manner_samples:"      # + profile key; only masked text
DEFAULT_SAMPLES = 3

TEXT_INTRO = ("Настроим манеру твоих писем — пара вопросов кнопками, потом несколько твоих настоящих сообщений. "
              "Доступ к твоим чатам не нужен: образцы ты присылаешь сам. Контакты в них будут замаскированы.")
TEXT_SAMPLE = ("Пришли образец своей живой переписки (рабочей, как ты обычно пишешь), текстом — {n} из {total}. "
               "Только твой собственный текст, без правок нейросети: такие образцы я отклоняю.")


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows])


def _retry_markup(draft):
    return _kb([[("🔁 Повторить запись", f"{PREFIX}retry:{draft['run']}")], _nav(draft)])


def _nav(draft):
    row = []
    if draft["answers"] or draft["samples"]:
        row.append(("⬅ Назад", f"{PREFIX}back:{draft['run']}"))
    row.append(("✖ Отмена", f"{PREFIX}cancel:{draft['run']}"))
    return row


def question_markup(draft):
    question = state.current_question(draft)
    rows = [[(label, f"{PREFIX}a:{draft['run']}:{question.id}:{value}")] for value, label in question.options]
    rows.append(_nav(draft))
    return _kb(rows)


def load_draft(db):
    raw = db.get_meta(DRAFT_KEY)
    if raw is None:
        return None
    try:
        draft = state.check_draft(json.loads(raw))
    except (TypeError, ValueError) as exc:
        _LOG.warning("Could not decode manner draft: %s", type(exc).__name__)
        draft = None
    if draft is None:
        _LOG.warning("Manner draft is corrupt or has an unknown version")
    return draft


def save_draft(db, draft):
    db.set_meta(DRAFT_KEY, json.dumps(draft, ensure_ascii=False))


def _need(ctx) -> int:
    value = getattr(_letters(ctx), "manner_samples", DEFAULT_SAMPLES)
    return value if type(value) is int and value >= 1 else DEFAULT_SAMPLES


def _letters(ctx):
    return getattr(ctx.app.cfg, "letters", None)


def _limits(ctx):
    """Voice limits, with the looser chat-message minimums from `letters.manner_min_chars/words` when set."""
    limits = ctx.app.cfg.voice.sample_limits()
    letters = _letters(ctx)
    changes = {name: value for name, key in (("min_chars", "manner_min_chars"), ("min_words", "manner_min_words"))
               if type(value := getattr(letters, key, None)) is int and value >= 0}
    return replace(limits, **changes)


def _binding(ctx, key):
    return next((b for b in ctx.app.cfg.resumes if b.key == key), None)


def _wants_message(ctx):
    try:
        draft = load_draft(ctx.db)
        return bool(draft) and state.step(draft) == "sample" and not form_flow.is_busy(ctx)
    except Exception as exc:
        _LOG.warning("Could not read manner state: %s", type(exc).__name__)
        return False


async def _prompt(message, draft):
    question = state.current_question(draft)
    if question is not None:
        await message.answer(f"{len(draft['answers']) + 1}/{len(QUESTIONS)}. {question.text}",
                             reply_markup=question_markup(draft))
        return
    await message.answer(TEXT_SAMPLE.format(n=len(draft["samples"]) + 1, total=draft["need"]),
                         reply_markup=_kb([_nav(draft)]))


async def start(ctx, profile_key):
    """Entry for S4: begin (or restart) the step for one profile. Returns False when it cannot start."""
    import part_onboard
    if _binding(ctx, profile_key) is None or not part_onboard.profile_allowed(ctx.app.root, ctx.app.cfg.resumes):
        await ctx.notifier.send("Манера письма настраивается для профилей из меню; такого профиля сейчас нет.")
        return False
    if form_flow.is_busy(ctx):
        await ctx.notifier.send("Сначала закончи анкету.")
        return False
    draft = state.new_draft(profile_key, _need(ctx))
    save_draft(ctx.db, draft)
    question = state.current_question(draft)
    await ctx.notifier.send(f"{TEXT_INTRO}\n\n1/{len(QUESTIONS)}. {question.text}", reply_markup=question_markup(draft))
    return True


async def _finish(ctx, message, draft):
    import part_onboard
    from part_onboard import voice_rules_flow
    manner = parse_answers(draft["answers"])
    binding = _binding(ctx, draft["profile_key"])
    if manner is None or binding is None:
        await message.answer("Не удалось собрать манеру: профиль не найден. Начни шаг заново.")
        ctx.db.delete_meta(DRAFT_KEY)
        return
    stats = dict(sample_stats(draft["samples"]))
    manner = replace(manner, gender=infer_gender(draft["samples"]))
    record = {**manner_to_dict(manner), "stats": stats, "updated_at": datetime.now(UTC).isoformat()}
    try:
        profile = ctx.app.profiles.get(binding.key)
        if profile is None:
            raise LookupError("profile is not loaded")      # не затираем style пустым словарём
        current = dict(getattr(profile, "style", None) or {})
        part_onboard.update_profile_yaml(ctx, binding, {"style": {**current, "manner": record}})
    except Exception as exc:
        _LOG.warning("Could not save manner for profile %s: %s", binding.key, type(exc).__name__)
        await message.answer("Не удалось записать манеру в профиль. Нажми «Повторить запись» или «Назад», "
                             "чтобы заменить последний образец.", reply_markup=_retry_markup(draft))
        return
    ctx.db.set_meta(SAMPLES_KEY + binding.key, json.dumps(draft["samples"], ensure_ascii=False))
    ctx.db.delete_meta(DRAFT_KEY)
    gender = {"male": "мужской", "female": "женский"}.get(manner.gender, "не определён (пишем нейтрально)")
    await message.answer("Манера письма сохранена. Род по твоим образцам: " + gender + ".")
    try:       # #190 Ч2: сразу предложить правила голоса по этим образцам
        await voice_rules_flow.propose(ctx, message, binding.key)
    except Exception as exc:  # noqa: BLE001 — манера уже сохранена; сбой предложения не откатывает её
        _LOG.warning("Voice rules proposal failed: %s", type(exc).__name__)


async def on_message(ctx, message):
    if form_flow.is_busy(ctx):
        return
    draft = load_draft(ctx.db)
    if not draft or state.step(draft) != "sample":
        return
    incoming = SampleInput(message.text, "text" if message.text is not None else "other",
                           bool(getattr(message, "forward_origin", None)))
    accepted = check_sample(incoming, draft["samples"], _limits(ctx))
    if isinstance(accepted, Reject):
        await message.answer(accepted.reason, reply_markup=_kb([_nav(draft)]))
        return
    assert isinstance(accepted, Accepted)
    flags = ai_like_flags(accepted.text, _letters(ctx))
    if is_ai_like(flags, _letters(ctx)):
        await message.answer(ai_reject_text(flags), reply_markup=_kb([_nav(draft)]))
        return
    draft = state.accept_sample(draft, accepted.text)
    save_draft(ctx.db, draft)
    if state.step(draft) == "done":
        await _finish(ctx, message, draft)
    else:
        await _prompt(message, draft)


MENU_LABEL = "✍️ Манера письма"
MENU_TEXT = "Для какого профиля настроить манеру письма?"


def menu_button():
    """Row for the style menu: (label, callback data)."""
    return MENU_LABEL, PREFIX + "menu"


async def _menu(ctx, cb):
    keys = [b.key for b in ctx.app.cfg.resumes]
    await cb.answer()
    if len(keys) == 1:
        await start(ctx, keys[0])
    elif keys:
        await cb.message.answer(MENU_TEXT, reply_markup=_kb([[(key, f"{PREFIX}pick:{key}")] for key in keys]))
    else:
        await cb.message.answer("Манера письма настраивается для профилей из меню; такого профиля сейчас нет.")


async def on_callback(ctx, cb):
    action, _, rest = cb.data[len(PREFIX):].partition(":")
    if action == "menu":
        await _menu(ctx, cb)
        return
    if action == "pick":
        await cb.answer()
        await start(ctx, rest)
        return
    run, _, payload = rest.partition(":")
    draft = load_draft(ctx.db)
    if not draft or run != draft["run"]:
        await cb.answer("Кнопка устарела.", show_alert=True)
        return
    if action != "cancel" and form_flow.is_busy(ctx):
        await cb.answer("Сначала закончи анкету.", show_alert=True)
        return
    if action == "cancel":
        ctx.db.delete_meta(DRAFT_KEY)
        await cb.answer()
        await cb.message.answer("Шаг отменён: ничего не сохранено.")
        return
    if action == "back":
        previous = state.back(draft)
        if previous is None:
            await cb.answer("Это первый шаг.", show_alert=True)
            return
        save_draft(ctx.db, previous)
        await cb.answer()
        await _prompt(cb.message, previous)
        return
    if action == "retry":
        if state.step(draft) != "done":
            await cb.answer("Кнопка устарела.", show_alert=True)
            return
        await cb.answer()
        await _finish(ctx, cb.message, draft)
        return
    if action == "a":
        question_id, _, value = payload.partition(":")
        updated = state.answer(draft, question_id, value)
        if updated is None:
            await cb.answer("Кнопка устарела.", show_alert=True)
            return
        save_draft(ctx.db, updated)
        await cb.answer()
        await _prompt(cb.message, updated)
        return
    await cb.answer("Кнопка устарела.", show_alert=True)


def register(ctx):
    """Register handlers and the gate opener (called from `part_onboard.register`)."""
    owner = ctx.notifier.owner_id
    style_gate.set_manner_opener(start)

    async def message_handler(message):
        await on_message(ctx, message)

    async def callback_handler(cb):
        await on_callback(ctx, cb)

    ctx.notifier.dp.message.register(message_handler, F.from_user.id == owner,
                                     lambda message: not (message.text or "").startswith("/") and _wants_message(ctx))
    ctx.notifier.dp.callback_query.register(callback_handler, F.data.startswith(PREFIX), F.from_user.id == owner)
