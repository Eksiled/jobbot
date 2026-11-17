"""Telegram I/O for the «манера письма» step (#185, S3): questions by buttons -> own samples -> the person's voice record
(`core.person_voice`: one manner for all profiles, #193).

Entry points (#190): the «✍️ Настроить манеру» button of `core.style_gate.ask` (-> `start`) and the «✍️ Манера письма»
button of the style menu (`omanner:menu`: saved manner -> the parameter screen #194, none -> starts the step). `register(ctx)` is called from `part_onboard`; the rules reach the old
letters module through `core.text_gen.manner_block`. The old `style_flow` only got the menu button.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import manner_edit, person_voice, style_gate
from core.letter_manner import (
    ALL_QUESTIONS,
    QUESTIONS,
    ai_like_flags,
    ai_reject_text,
    infer_gender,
    is_ai_like,
    manner_to_dict,
    paren_question_text,
    parse_answers,
    sample_stats,
)
from core.text_gen import letter_includes_salary
from core.voice import Accepted, Reject, SampleInput, check_sample
from part_onboard import form_flow
from part_onboard import manner_state as state

_LOG = logging.getLogger(__name__)
PREFIX = "omanner:"
DRAFT_KEY = "manner_draft"
DEFAULT_SAMPLES = 3

TEXT_INTRO = ("Настроим манеру твоих писем — пара вопросов кнопками, потом несколько твоих настоящих сообщений. "
              "Доступ к твоим чатам не нужен: образцы ты присылаешь сам. Контакты в них будут замаскированы. Манера общая для всех твоих профилей.")
TEXT_CONFLICT = ("Манера письма теперь одна на все твои профили, а в профилях они разные. Какую оставить?\n\n{items}\n\n"
                 "Пока не выберешь, письма пишутся нейтрально, без манеры.")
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
        if state.step(draft) == "paren":      # #252: asked after the samples, with the numbers from them
            text = paren_question_text(draft["samples"]) or question.text
        else:
            text = f"{len(draft['answers']) + 1}/{len(QUESTIONS)}. {question.text}"
        await message.answer(text, reply_markup=question_markup(draft))
        return
    await message.answer(TEXT_SAMPLE.format(n=len(draft["samples"]) + 1, total=draft["need"]),
                         reply_markup=_kb([_nav(draft)]))


async def start(ctx):
    """Entry for the gate and the menu: begin (or restart) the step. Returns False when it cannot start."""
    if form_flow.is_busy(ctx):
        await ctx.notifier.send("Сначала закончи анкету.")
        return False
    draft = state.new_draft(_need(ctx))
    save_draft(ctx.db, draft)
    question = state.current_question(draft)
    await ctx.notifier.send(f"{TEXT_INTRO}\n\n1/{len(QUESTIONS)}. {question.text}", reply_markup=question_markup(draft))
    return True


async def _finish(ctx, message, draft):
    from part_onboard import voice_rules_flow
    manner = parse_answers(state.final_answers(draft))
    if manner is None:
        await message.answer("Не удалось собрать манеру. Начни шаг заново.")
        ctx.db.delete_meta(DRAFT_KEY)
        return
    stats = dict(sample_stats(draft["samples"]))
    manner = replace(manner, gender=infer_gender(draft["samples"]))
    record = {**manner_to_dict(manner), "stats": stats, "updated_at": datetime.now(UTC).isoformat()}
    try:
        person_voice.save(ctx.db, person_voice.with_manner(person_voice.load(ctx.db), record, draft["samples"]))
    except Exception as exc:
        _LOG.warning("Could not save the manner: %s", type(exc).__name__)
        await message.answer("Не удалось записать манеру. Нажми «Повторить запись» или «Назад», "
                             "чтобы заменить последний образец.", reply_markup=_retry_markup(draft))
        return
    ctx.db.delete_meta(DRAFT_KEY)
    gender = {"male": "мужской", "female": "женский"}.get(manner.gender, "не определён (пишем нейтрально)")
    await message.answer("Манера письма сохранена. Род по твоим образцам: " + gender + ".")
    try:       # #190 Ч2: сразу предложить правила голоса по этим образцам
        await voice_rules_flow.propose(ctx, message)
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


def menu_button():
    """Row for the style menu: (label, callback data)."""
    return MENU_LABEL, PREFIX + "menu"


async def on_callback(ctx, cb):
    action, _, rest = cb.data[len(PREFIX):].partition(":")
    if action == "menu":
        await cb.answer()
        if _saved_manner(ctx) is not None:
            await show_screen(ctx, cb.message)
        else:
            await start(ctx)
        return
    if action in SCREEN_ACTIONS:
        await _screen_callback(ctx, cb, action, rest)
        return
    if action == "cv":
        await _conflict_pick(ctx, cb, rest)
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
        if state.step(updated) == "done":         # the last answer is the «)» one, asked after the samples
            await _finish(ctx, cb.message, updated)
        else:
            await _prompt(cb.message, updated)
        return
    await cb.answer("Кнопка устарела.", show_alert=True)


# ---------------------------------------- «✍️ Манера письма»: экран параметров (#194) ----------------------------------------

SCREEN_ACTIONS = frozenset({"sc", "p", "v", "sal", "num", "redo"})
TEXT_SCREEN = "✍️ Манера письма — общая для всех профилей.\nНажми на параметр, чтобы изменить. Образцы не понадобятся."
TEXT_SALARY_NOTE = "З/п в письмах — настройка профиля (по умолчанию «нет»)."


def _saved_manner(ctx) -> dict | None:
    """The saved manner record when it is valid, else None (no manner / broken record)."""
    manner = person_voice.load(ctx.db).get("manner")
    return manner if manner_edit.is_valid_record(manner) else None


def _single_mode(app) -> bool:
    """`config/profile.local.yaml` exists: the one profile is `app.profile` (resumes, if any, are ignored by the loader)."""
    from core.config import is_single_mode
    return is_single_mode(Path(app.root))


def salary_profiles(ctx) -> list[tuple[str, str, bool]]:
    """[(key, title, letter_include_salary)] of the loaded profiles; single-profile installs -> one row `default`."""
    app = ctx.app
    rows = []
    for binding in ([] if _single_mode(app) else getattr(getattr(app, "cfg", None), "resumes", None) or []):
        profile = (getattr(app, "profiles", None) or {}).get(binding.key)
        if profile is None:
            _LOG.warning("Profile %s is not loaded", binding.key)
            continue
        rows.append((binding.key, binding.title or binding.key, letter_includes_salary(profile)))
    if not rows and getattr(app, "profile", None) is not None:
        profile = app.profile
        rows.append(("default", getattr(profile, "headline", "") or "Профиль", letter_includes_salary(profile)))
    return rows


def screen_markup(manner: dict, profiles: list[tuple[str, str, bool]], numbers: str = person_voice.MODE_STORY):
    rows = [[(f"{title}: {value}", f"{PREFIX}p:{param}")] for param, title, value in manner_edit.describe(manner)]
    rows.append([(manner_edit.numbers_button_text(numbers), f"{PREFIX}num:{manner_edit.other_numbers_mode(numbers)}")])
    for key, title, flag in profiles:
        rows.append([(f"💰 {title}: з/п в письмах — {'да' if flag else 'нет'}", f"{PREFIX}sal:{key}:{0 if flag else 1}")])
    from part_onboard import voice_rules_flow
    rows.append([voice_rules_flow.menu_button()])              # #252: список правил с 🗑 — экран voice_rules_flow
    rows.append([("🔁 Пройти заново (вопросы + образцы)", f"{PREFIX}redo")])
    rows.append([("⬅ Назад", "ostyle:menu")])
    return _kb(rows)


def param_markup(manner: dict, param: str):
    current = manner_edit.current_value(manner, param)
    rows = [[(("✅ " if value == current else "") + label, f"{PREFIX}v:{param}:{value}")]
            for value, label in manner_edit.options(param)]
    rows.append([("⬅ Отмена", f"{PREFIX}sc")])
    return _kb(rows)


async def _edit(message, text, markup):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return                       # повторное нажатие: экран уже такой, дубль не нужен
        _LOG.info("Could not edit the manner screen (%s); sending a new message", type(exc).__name__)
        await message.answer(text, reply_markup=markup)
    except Exception as exc:  # noqa: BLE001 — сообщение могло устареть: шлём новое
        _LOG.info("Could not edit the manner screen (%s); sending a new message", type(exc).__name__)
        await message.answer(text, reply_markup=markup)


async def show_screen(ctx, message, note: str = ""):
    manner = _saved_manner(ctx)
    if manner is None:
        await start(ctx)
        return
    profiles = salary_profiles(ctx)
    voice = person_voice.load(ctx.db)
    text = ((f"{note}\n\n" if note else "") + TEXT_SCREEN + (f"\n{TEXT_SALARY_NOTE}" if profiles else "")
            + "\n" + manner_edit.NUMBERS_NOTE
            + "\n\n" + manner_edit.rules_text(voice))     # параметры и правила голоса — на одном экране (#252)
    await _edit(message, text, screen_markup(manner, profiles, person_voice.numbers_mode(voice)))


def _set_salary_single(ctx, value: bool):
    """Single-profile install: write config/profile.local.yaml and re-read the profile."""
    import yaml

    import part_onboard
    from core.config import Profile
    path = ctx.app.root / "config" / "profile.local.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("profile.local.yaml must be a YAML mapping")
    data["letter_include_salary"] = value
    profile = Profile.model_validate(data)
    part_onboard._atomic_profile_write(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    ctx.app.profile = profile


def set_salary(ctx, key: str, value: bool) -> bool:
    """Write `letter_include_salary` of one profile and reload. False — unknown profile; raises on a write error."""
    import part_onboard
    if _single_mode(ctx.app):
        if key != "default":
            return False
        _set_salary_single(ctx, value)
        return True
    binding = next((b for b in ctx.app.cfg.resumes if b.key == key), None)
    if binding is None:
        return False
    part_onboard.update_profile_yaml(ctx, binding, {"letter_include_salary": value})
    return True


async def _screen_callback(ctx, cb, action, rest):
    if form_flow.is_busy(ctx):
        await cb.answer("Сначала закончи анкету.", show_alert=True)
        return
    if action == "redo":
        await cb.answer()
        await start(ctx)
        return
    if _saved_manner(ctx) is None:
        await cb.answer("Манеры нет — начни шаг заново.", show_alert=True)
        await start(ctx)
        return
    if action == "sc":
        await cb.answer()
        await show_screen(ctx, cb.message)
    elif action == "p":
        text = manner_edit.question_text(rest)
        if text is None:
            await cb.answer("Кнопка устарела.", show_alert=True)
            return
        await cb.answer()
        await _edit(cb.message, text, param_markup(_saved_manner(ctx), rest))
    elif action == "v":
        param, _, value = rest.partition(":")
        updated = manner_edit.with_param(person_voice.load(ctx.db), param, value, datetime.now(UTC).isoformat())
        if updated is None:
            await cb.answer("Кнопка устарела.", show_alert=True)
            return
        try:
            person_voice.save(ctx.db, updated)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Could not save the manner parameter: %s", type(exc).__name__)
            await cb.answer("Не удалось записать, попробуй ещё раз.", show_alert=True)
            return
        label = next((lab for val, lab in manner_edit.options(param) if val == value), value)
        await cb.answer()
        await show_screen(ctx, cb.message, f"Сохранено: {manner_edit.TITLES[param]} — {label}")
    elif action == "num":
        updated = person_voice.with_numbers_mode(person_voice.load(ctx.db), rest)
        if updated is None:
            await cb.answer("Кнопка устарела.", show_alert=True)
            return
        try:
            person_voice.save(ctx.db, updated)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Could not save the numbers mode: %s", type(exc).__name__)
            await cb.answer("Не удалось записать, попробуй ещё раз.", show_alert=True)
            return
        await cb.answer()
        await show_screen(ctx, cb.message, f"Цифры в письмах: {manner_edit.NUMBERS_LABELS[rest]}")
    elif action == "sal":
        key, _, flag = rest.rpartition(":")
        if flag not in ("0", "1"):
            await cb.answer("Кнопка устарела.", show_alert=True)
            return
        try:
            known = set_salary(ctx, key, flag == "1")
        except Exception as exc:  # noqa: BLE001 — запись YAML не молчит
            _LOG.warning("Could not switch letter_include_salary of %s: %s", key, type(exc).__name__)
            await cb.answer("Не удалось записать профиль — проверь лог.", show_alert=True)
            return
        if not known:
            await cb.answer("Профиль не найден.", show_alert=True)
            return
        await cb.answer()
        await show_screen(ctx, cb.message, f"З/п в письмах: {'да' if flag == '1' else 'нет'}")


def _styles(ctx) -> dict:
    """`style` of every loaded profile ({key: dict}) — the source of the one-time move into the shared voice record.
    Single-profile installs (no `app.profiles`) use `app.profile` under the key `default`."""
    profiles = getattr(ctx.app, "profiles", None) or {}
    if not profiles and getattr(ctx.app, "profile", None) is not None:
        profiles = {"default": ctx.app.profile}
    return {key: dict(style) for key, profile in profiles.items()
            if isinstance(style := getattr(profile, "style", None), dict)}


def _summary(record) -> str:
    """One line «what the saved manner says» from the questionnaire labels (no sample text)."""
    parts = []
    for question in ALL_QUESTIONS:
        label = next((lab for value, lab in question.options if value == record.get(question.id)), None)
        if label:
            parts.append(label)
    return ", ".join(parts)


def _conflict_tag(candidate) -> str:
    return hashlib.sha1("|".join(candidate.keys).encode("utf-8")).hexdigest()[:6]


async def migrate_voice(ctx) -> None:
    """Start-up, idempotent: move `style.manner` / `style.voice_rules` of the profiles into the shared voice record (#193).

    Equal manners (everything but `stats`/`updated_at`) -> the freshest is taken silently; different ones are never chosen
    silently: WARN + the owner picks by a button, until then the person has no shared manner. Never raises.
    """
    try:
        status, plan = person_voice.migrate(ctx.db, _styles(ctx))
        if status == "done":
            _LOG.info("Voice moved from profiles into the shared record: %d manner(s), %d rule(s)",
                      len(plan.candidates), len(plan.rules))
        elif status == "conflict":
            _LOG.warning("Profiles have different manners (%d); the owner must choose the shared one", len(plan.candidates))
            lines = [f"{i + 1}. профили {', '.join(c.keys)} (от {c.updated_at[:10] or '?'}): {_summary(c.record)}"
                     for i, c in enumerate(plan.candidates)]
            rows = [[(f"{i + 1}. {', '.join(c.keys)}", f"{PREFIX}cv:{i}:{_conflict_tag(c)}")]
                    for i, c in enumerate(plan.candidates)]
            await ctx.notifier.send(TEXT_CONFLICT.format(items="\n".join(lines)), reply_markup=_kb(rows))
    except Exception as exc:  # noqa: BLE001 — перенос не должен ломать старт
        _LOG.warning("Could not move the voice from profiles: %s", type(exc).__name__)


async def _conflict_pick(ctx, cb, rest):
    index, _, tag = rest.partition(":")
    styles = _styles(ctx)
    plan = person_voice.plan_migration(styles)
    if not index.isdigit() or int(index) >= len(plan.candidates) or _conflict_tag(plan.candidates[int(index)]) != tag:
        await cb.answer("Кнопка устарела.", show_alert=True)
        return
    status, _ = person_voice.migrate(ctx.db, styles, chosen=int(index))
    if status != "done":
        await cb.answer("Кнопка устарела.", show_alert=True)
        return
    await cb.answer()
    await cb.message.answer("Готово: манера теперь одна на все профили.")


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
