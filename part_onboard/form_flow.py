"""Telegram flow of the onboarding questionnaire (#150): CV upload, questions, summary, finish.

All questionnaire state lives in `kv` under `onboard_draft` (re-read and re-saved by every handler), the CV
bytes in `data/cv/_draft/`. In memory there is only "waiting for a CV file" and the `engaged` flag. The
transitions themselves are pure (`part_onboard.form_state`); this module is the I/O shell around them.
"""

import asyncio
import itertools
import json
import logging
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import yaml
from aiogram import F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import config as app_config
from core import onboard_llm, settings_menu
from core.config import Profile, is_single_mode
from core.cv_read import read_cv
from core.cv_store import (
    archive_profile_version,
    clear_draft_cv,
    cv_rel_path,
    cv_target,
    read_draft_cv,
    safe_cv_filename,
    write_cv_atomic,
    write_draft_cv,
)
from core.diagnostics import queue_existing_subscriptions, start_starter_channels
from core.onboard import build_profile_yaml, extract_from_cv, select_hh_roles
from core.onboard_form import Refs
from core.onboard_gate import CB_START, DRAFT_KV_KEY
from core.timeutils import tz_of
from part_onboard import form_state as fs
from part_onboard import remind_state as remind
from part_onboard import sources_flow

_LOG = logging.getLogger(__name__)

DRAFT_KEY = DRAFT_KV_KEY
MAX_SIZE = 5 * 1024 * 1024
CV_SUFFIXES = frozenset({".docx", ".pdf", ".txt", ".md"})
TEXT_ASK_CV = "Пришли файл CV (.docx/.pdf/.txt/.md, до 5 МБ) одним сообщением.\n/onboard_cancel — отмена."
TEXT_WAIT = "⏳ Секунду, думаю…"
TEXT_SINGLE_MODE = ("Сейчас активен единственный профиль config/profile.local.yaml. Пока этот файл есть, "
                    "профили из бота не добавить.")
TEXT_READ_FAILED = "Не удалось прочитать черновик анкеты; проверь лог."
TEXT_SAVE_FAILED = "Не удалось сохранить ответ; проверь лог и попробуй ещё раз."
TEXT_STARTER_FAILED = (
    "⚠️ Стартовые каналы подключить не получилось — добери их командой /channels."
)
TEXT_SUBSCRIPTIONS_FAILED = "⚠️ Проверку твоих подписок поставить не получилось — подробности в логе."
TEXT_ALREADY_APPLIED = "✅ Профиль „{title}“ уже создан по этой анкете. Новую анкету — /onboard."
TEXT_CHANNELS_CLEARED = "Каналы из общего config/config.yaml отключены; перезапуск не нужен."
TEXT_CHANNELS_NOT_CLEARED = ("⚠️ Не удалось отключить каналы из общего config/config.yaml — бот продолжит их "
                             "слушать; проверь лог и подбери свои каналы командой /channels.")
TEXT_REMIND = "📝 Ты не закончил анкету — без неё бот не ищет вакансии. Продолжим с того же места?"
TEXT_REMIND_NEXT = "📝 У тебя осталась незаконченная анкета нового профиля. Продолжим с того же места?"
TEXT_REMIND_OFF = ("Ок, больше не напоминаю. Вернуться к анкете можно в любой момент: "
                   "⚙️ Настройки → Профили → «Продолжить анкету» (или /onboard).")
TEXT_SHADOW = ("👻 Тень — пробный режим автопилота: он ничего не отправляет, а только показывает, какие отклики "
               "отправил бы сам. Так ты проверишь, что он выбирает то, что нужно, — ничем не рискуя.")
TEXT_SHADOW_ON = "👻 Тень включена: ничего не отправляется, бот только показывает, что отправил бы."
APPLIED = "applied"

_waiting: dict[int, int] = {}
_processing: dict[int, int] = {}
_engaged: set[int] = set()
_locks: dict[int, asyncio.Lock] = {}
_tokens = itertools.count(1)


def reset_state() -> None:
    """Forget the in-memory part of the flow (what a process restart does)."""
    _waiting.clear()
    _processing.clear()
    _engaged.clear()
    _locks.clear()


def disengage(owner: int) -> None:
    """Stop consuming free text until the user returns to the questionnaire."""
    _engaged.discard(owner)


def build_refs(cfg) -> Refs:
    """Build questionnaire references from the application configuration."""
    scoring = cfg.scoring_v2
    form = cfg.onboard_form

    def mapping(name):
        value = getattr(scoring, name, None)
        if not isinstance(value, Mapping):
            _LOG.warning("Invalid scoring_v2.%s; using an empty mapping", name)
            return {}
        return dict(value)

    countries = getattr(scoring, "known_countries", None)
    if not isinstance(countries, (list, tuple)):
        _LOG.warning("Invalid scoring_v2.known_countries; using an empty list")
        countries = ()
    aliases = mapping("country_aliases")
    aliases.update(form.country_aliases)
    return Refs(
        known_countries=tuple(x for x in countries if isinstance(x, str)),
        country_aliases=aliases,
        country_groups=tuple(x for x in mapping("country_groups") if isinstance(x, str)),
        city_hints=form.city_hints,
        generic_keywords=frozenset(form.generic_keywords),
        fx_to_usd=mapping("fx_to_usd"),
        salary_min_usd=form.salary_min_usd,
        salary_max_usd=form.salary_max_usd,
        country_names_ru=dict(form.country_names_ru),
        language_level_words=dict(form.language_level_words),
    )


# --------------------------- draft storage ---------------------------

def load_draft(db) -> tuple[str, dict | None]:
    """Return ("none" | "ok" | "corrupt", draft). Database errors propagate to the caller."""
    raw = db.get_meta(DRAFT_KEY)
    if raw is None:
        return "none", None
    try:
        draft = fs.check_draft(json.loads(raw))
    except (TypeError, ValueError):
        draft = None
    if draft is None:
        _LOG.warning("Onboarding draft in kv is corrupt or has an unknown version")
        return "corrupt", None
    return "ok", draft


def save_draft(db, draft: dict) -> None:
    db.set_meta(DRAFT_KEY, json.dumps(draft, ensure_ascii=False))


def delete_draft(db) -> None:
    db.delete_meta(DRAFT_KEY)


def _applied_binding(ctx, draft: dict):
    key = draft.get(APPLIED)
    return next((b for b in ctx.app.cfg.resumes if b.key == key), None) if key is not None else None


def is_busy(ctx) -> bool:
    """Check questionnaire activity without settling or modifying its draft."""
    owner = ctx.notifier.owner_id
    if owner in _waiting or owner in _processing:
        return True
    status, draft = load_draft(ctx.db)
    if status == "ok" and not draft.get("redo") and _applied_binding(ctx, draft) is not None:
        return False
    return status in ("ok", "corrupt")


def _discard_draft(ctx, reason: str) -> None:
    """Delete the draft and its CV; failures are logged, not raised (the profile already exists)."""
    try:
        delete_draft(ctx.db)
    except Exception:
        _LOG.warning("%s, but the onboarding draft was not deleted", reason, exc_info=True)
    try:
        clear_draft_cv(Path(ctx.app.root))
    except Exception:
        _LOG.warning("%s, but the draft CV was not removed", reason, exc_info=True)


def load_active(ctx):
    """`load_draft` that settles a draft whose profile was already written at finish.

    Returns (status, draft, binding). A draft marked `applied` whose binding exists → status "applied" (the
    leftover draft is removed again); a marker without a binding (the write was rolled back) is cleared.
    Database read errors propagate.
    """
    status, draft = load_draft(ctx.db)
    if status != "ok" or draft.get("redo") or draft.get(APPLIED) is None:
        return status, draft, None
    binding = _applied_binding(ctx, draft)
    if binding is not None:
        _discard_draft(ctx, "Profile already created")
        _engaged.discard(ctx.notifier.owner_id)
        return APPLIED, None, binding
    draft = dict(draft)
    draft.pop(APPLIED)
    try:
        save_draft(ctx.db, draft)
    except Exception:
        _LOG.warning("Could not clear the finish marker of the onboarding draft", exc_info=True)
    return status, draft, None


def _applied_text(binding) -> str:
    return TEXT_ALREADY_APPLIED.format(title=binding.title or binding.key)


def _wants_text(ctx) -> bool:
    owner = ctx.notifier.owner_id
    if owner not in _engaged:
        return False
    try:
        status, draft = load_draft(ctx.db)
    except Exception:
        _LOG.warning("Could not read the onboarding draft", exc_info=True)
        return False
    return status == "corrupt" or (status == "ok" and draft["step"] == fs.STEP_FIELD)


# --------------------------- helpers ---------------------------

def _po():
    # Imported lazily: part_onboard imports this module.
    import part_onboard
    return part_onboard


def _lock(owner: int) -> asyncio.Lock:
    return _locks.setdefault(owner, asyncio.Lock())


def _markup(rows):
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows])


async def _send(message, messages) -> None:
    for item in messages:
        await message.answer(item.text, reply_markup=_markup(item.rows))


async def _answer_cb(cb, text=None, **kwargs) -> None:
    # A callback answered after a slow LLM call may already be expired; the reply messages still go out.
    try:
        await cb.answer(text, **kwargs)
    except Exception:
        _LOG.warning("Could not answer a questionnaire callback", exc_info=True)


async def _drop_buttons(cb) -> None:
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        _LOG.warning("Could not remove buttons of a questionnaire message", exc_info=True)


class _Assist:
    """LLM helpers for the transitions; any failure is "unknown" (None), never a verdict."""

    def __init__(self, textgen, refs: Refs, loop=None, message=None):
        self._textgen = textgen
        self._refs = refs
        self._loop = loop
        self._message = message
        self._notified = False

    def _notify(self) -> None:
        """Schedule the wait notice on the bot loop; a failure never breaks the questionnaire step.

        aiogram's `message.answer(...)` returns an awaitable method object, not a coroutine, and
        `run_coroutine_threadsafe` takes only coroutines — so the send is wrapped in a real coroutine.
        """
        if self._notified or self._loop is None or self._message is None:
            return
        self._notified = True
        message = self._message

        async def send_wait():
            await message.answer(TEXT_WAIT)

        coro = send_wait()
        try:
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except Exception:
            coro.close()
            _LOG.warning("Could not schedule the wait notice", exc_info=True)
            return

        def done(task):
            try:
                error = task.exception()
            except BaseException as exc:  # cancelled future
                error = exc
            if error is not None:
                _LOG.warning("Could not send the wait notice: %r", error)
        future.add_done_callback(done)

    def _run(self, name, function, *args):
        if self._textgen is None:
            return None
        try:
            self._notify()
        except Exception:
            _LOG.warning("Wait notice failed before questionnaire helper %s", name, exc_info=True)
        try:
            return function(*args)
        except Exception:
            _LOG.warning("Questionnaire helper %s failed", name, exc_info=True)
            return None

    def check_titles(self, items):
        return self._run("check_titles", onboard_llm.check_job_titles, items, self._textgen)

    def translate(self, roles):
        return self._run("translate", onboard_llm.translate_roles, roles, self._textgen)

    def suggest_adjacent(self, roles, profile):
        return self._run("suggest_adjacent", onboard_llm.suggest_adjacent_roles, roles, profile, self._textgen)

    def suggest_keywords(self, roles, profile):
        return self._run("suggest_keywords", onboard_llm.suggest_keywords, roles, profile,
                         self._refs.generic_keywords, self._textgen)


def _assist(ctx, refs, message) -> _Assist:
    return _Assist(getattr(ctx, "textgen", None), refs, asyncio.get_running_loop(), message)


async def _commit(ctx, message, result: fs.Result) -> bool:
    """Save the new draft (when changed), then send the replies."""
    if result.draft.get("redo") and result.draft["step"] == fs.STEP_SUMMARY:
        await _select_redo_summary(ctx, result, build_refs(ctx.app.cfg))
    if result.changed:
        try:
            save_draft(ctx.db, result.draft)
        except Exception:
            _LOG.warning("Could not save the onboarding draft", exc_info=True)
            await message.answer(TEXT_SAVE_FAILED)
            return False
    await _send(message, result.messages)
    return True


# --------------------------- entry points ---------------------------

async def start(ctx, message) -> None:
    """Start the questionnaire, or offer to continue the existing draft."""
    owner = ctx.notifier.owner_id
    if is_single_mode(Path(ctx.app.root)):
        await message.answer(TEXT_SINGLE_MODE)
        return
    async with _lock(owner):
        if owner in _processing:
            await message.answer("Я ещё читаю твоё CV — подожди немного.")
            return
        try:
            status, draft, binding = load_active(ctx)
        except Exception:
            _LOG.warning("Could not read the onboarding draft", exc_info=True)
            await message.answer(TEXT_READ_FAILED)
            return
        if status == APPLIED:
            await message.answer(_applied_text(binding))
            return
        if status == "corrupt":
            await _send(message, [fs.corrupt_view()])
            return
        if status == "ok":
            await _send(message, [fs.existing_view()])
            return
        _waiting[owner] = next(_tokens)
        await message.answer(TEXT_ASK_CV)


async def start_redo(ctx, cb, key) -> None:
    owner = ctx.notifier.owner_id
    async with _lock(owner):
        try:
            status, _, _ = load_active(ctx)
            if status != "none" or owner in _waiting or owner in _processing:
                await _answer_cb(cb)
                await _send(cb.message, [fs.corrupt_view() if status == "corrupt" else fs.existing_view()])
                return
            binding = next(b for b in ctx.app.cfg.resumes if b.key == key)
            profile = yaml.safe_load((Path(ctx.app.root) / binding.profile).read_text(encoding="utf-8"))
            if not isinstance(profile, dict):
                raise ValueError("Profile is not a mapping")
            draft = fs.new_draft(profile, [], "", [], "")
            draft["redo"] = key
            draft["original_target_roles"] = fs.target_role_names(draft)
            refs = build_refs(ctx.app.cfg)
            result = await asyncio.to_thread(fs.start, draft, refs, _assist(ctx, refs, cb.message))
            save_draft(ctx.db, result.draft)
        except Exception:
            _LOG.warning("Could not start profile questionnaire", exc_info=True)
            await _answer_cb(cb, "Не удалось открыть профиль; проверь лог.", show_alert=True)
            return
        _engaged.add(owner)
        await _answer_cb(cb)
        await _send(cb.message, result.messages)


async def cancel_command(ctx, message) -> None:
    owner = ctx.notifier.owner_id
    async with _lock(owner):
        if owner in _waiting or owner in _processing:
            _waiting.pop(owner, None)
            _processing.pop(owner, None)
            await message.answer("Ок, CV больше не жду.")
            return
        try:
            status, draft, binding = load_active(ctx)
        except Exception:
            _LOG.warning("Could not read the onboarding draft", exc_info=True)
            await message.answer(TEXT_READ_FAILED)
            return
        if status == APPLIED:
            await message.answer(_applied_text(binding))
        elif status == "ok":
            await _send(message, [fs.cancel_view(draft)])
        elif status == "corrupt":
            await _send(message, [fs.corrupt_view()])
        else:
            await message.answer("Сейчас отменять нечего.")


def _process_cv(path: Path, textgen, refs: Refs):
    data = extract_from_cv(read_cv(path), textgen, refs, refs.generic_keywords)
    selection = select_hh_roles(data["target_roles"], data["hh_role_names"], textgen)
    return data, selection


async def on_document(ctx, message) -> None:
    owner = ctx.notifier.owner_id
    doc = message.document
    async with _lock(owner):
        token = _waiting.get(owner)
        if token is None:
            return
        suffix = Path(doc.file_name or "").suffix.lower()
        if suffix not in CV_SUFFIXES or doc.file_size is None or doc.file_size > MAX_SIZE:
            await message.answer("Нужен файл .docx/.pdf/.txt/.md размером до 5 МБ.")
            return
        _waiting.pop(owner, None)
        _processing[owner] = token
    await message.answer("⏳ Читаю CV…")
    try:
        refs = build_refs(ctx.app.cfg)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("cv" + suffix)
            await ctx.notifier.bot.download(doc, destination=path)
            if path.stat().st_size > MAX_SIZE:
                raise ValueError("CV file exceeds 5 MB")
            cv_bytes = path.read_bytes()
            data, selection = await asyncio.to_thread(_process_cv, path, getattr(ctx, "textgen", None), refs)
    except Exception:
        _LOG.warning("Could not process the CV for the questionnaire", exc_info=True)
        async with _lock(owner):
            if _processing.get(owner) == token:
                _processing.pop(owner, None)
                _waiting[owner] = token
                await message.answer("Не удалось обработать CV; проверь лог и попробуй ещё раз.")
        return
    async with _lock(owner):
        if _processing.get(owner) != token:
            _LOG.info("Questionnaire CV result dropped: the upload was cancelled")
            return
        _processing.pop(owner, None)
        root = Path(ctx.app.root)
        cv_name = safe_cv_filename(doc.file_name, suffix)
        wrote_cv = False
        try:
            status, _ = load_draft(ctx.db)
            if status != "none":
                await _send(message, [fs.corrupt_view() if status == "corrupt" else fs.existing_view()])
                return
            draft = fs.new_draft(build_profile_yaml(data), selection["roles"], selection["source"],
                                 data.get("hh_role_names") or [], cv_name)
            write_draft_cv(root, cv_name, cv_bytes)
            wrote_cv = True
            result = await asyncio.to_thread(fs.start, draft, refs, _assist(ctx, refs, message))
            save_draft(ctx.db, result.draft)
        except Exception:
            _LOG.warning("Could not create the onboarding draft", exc_info=True)
            if wrote_cv:
                try:
                    clear_draft_cv(root)
                except Exception:
                    _LOG.warning("Could not remove the draft CV", exc_info=True)
            _waiting[owner] = token
            await message.answer("Не удалось обработать CV; проверь лог и попробуй ещё раз.")
            return
        _engaged.add(owner)
        await _send(message, result.messages)


async def on_text(ctx, message) -> None:
    owner = ctx.notifier.owner_id
    async with _lock(owner):
        if owner not in _engaged:
            raise SkipHandler()
        try:
            status, draft, binding = load_active(ctx)
        except Exception:
            _LOG.warning("Could not read the onboarding draft", exc_info=True)
            await message.answer(TEXT_READ_FAILED)
            return
        if status == APPLIED:
            await message.answer(_applied_text(binding))
            return
        if status == "corrupt":
            _engaged.discard(owner)
            await _send(message, [fs.corrupt_view()])
            return
        if status == "none" or draft["step"] != fs.STEP_FIELD:
            raise SkipHandler()
        draft = _touch(ctx, draft)
        refs = build_refs(ctx.app.cfg)
        result = await asyncio.to_thread(fs.on_text, draft, message.text or "", refs, _assist(ctx, refs, message))
        await _commit(ctx, message, result)


async def on_callback(ctx, cb) -> None:
    owner = ctx.notifier.owner_id
    data = cb.data or ""
    if data == CB_START:
        await _answer_cb(cb)
        await start(ctx, cb.message)
        return
    if data == fs.CB_LATER:
        await _drop_buttons(cb)
        await _answer_cb(cb)
        return
    if data == fs.CB_SHADOW:
        await _shadow_on(ctx, cb)
        return
    async with _lock(owner):
        try:
            status, draft, binding = load_active(ctx)
        except Exception:
            _LOG.warning("Could not read the onboarding draft", exc_info=True)
            await _answer_cb(cb, TEXT_READ_FAILED, show_alert=True)
            return
        if status == APPLIED:
            await _answer_cb(cb)
            await _drop_buttons(cb)
            await cb.message.answer(_applied_text(binding))
            return
        if data == fs.CB_NEW:
            await _start_over(ctx, cb, status)
            return
        if status == "corrupt":
            await _answer_cb(cb, fs.TEXT_CORRUPT, show_alert=True)
            await _send(cb.message, [fs.corrupt_view()])
            return
        if status == "none":
            await _answer_cb(cb, "Анкета не найдена — начни заново: /onboard", show_alert=True)
            return
        if data != fs.CB_REMIND_OFF:
            draft = _touch(ctx, draft)
        refs = build_refs(ctx.app.cfg)
        if data in (fs.CB_CONTINUE, fs.CB_BACK):
            _engaged.add(owner)
            await _answer_cb(cb)
            await _drop_buttons(cb)
            await _commit(ctx, cb.message, fs.Result(draft, fs.current_view(draft, refs), changed=False))
        elif data == fs.CB_REMIND_OFF:
            await _remind_off(ctx, cb, draft)
        elif data == fs.CB_CANCEL:
            await _answer_cb(cb)
            await _drop_buttons(cb)
            await _send(cb.message, [fs.cancel_view(draft)])
        elif data.startswith(fs.CB_CANCEL_YES + ":"):
            if data != f"{fs.CB_CANCEL_YES}:{draft['id']}":
                await _stale(ctx, cb, draft, refs)
            else:
                await _cancel(ctx, cb)
        elif data.startswith(fs.CB_FINISH + ":"):
            if data != f"{fs.CB_FINISH}:{draft['id']}" or draft["step"] != fs.STEP_SUMMARY:
                await _stale(ctx, cb, draft, refs)
            else:
                _engaged.add(owner)
                result = fs.Result(draft, [], changed=False)
                await _select_redo_summary(ctx, result, refs)
                if result.changed:
                    try:
                        save_draft(ctx.db, draft)
                    except Exception:
                        _LOG.warning("Could not save the onboarding draft", exc_info=True)
                        await _answer_cb(cb, TEXT_SAVE_FAILED, show_alert=True)
                        return
                    await _answer_cb(cb)
                    await _drop_buttons(cb)
                    await _send(cb.message, result.messages)
                    return
                await _finish(ctx, cb, draft, refs)
        elif data == fs.CB_REROLES or data.startswith(fs.CB_REROLES + ":"):
            if (data != f"{fs.CB_REROLES}:{draft['id']}" or draft["step"] != fs.STEP_SUMMARY
                    or (draft.get("redo") and not fs.redo_roles_changed(draft))):
                await _stale(ctx, cb, draft, refs, select=False)
            else:
                await _reroles(ctx, cb, draft, refs)
        else:
            result = await asyncio.to_thread(fs.on_button, draft, data, refs, _assist(ctx, refs, cb.message))
            await _select_redo_summary(ctx, result, refs)
            _engaged.add(owner)
            if result.stale:
                await _answer_cb(cb, fs.TEXT_STALE, show_alert=True)
                await _commit(ctx, cb.message, result)
                return
            await _answer_cb(cb)
            if result.changed:
                try:
                    save_draft(ctx.db, result.draft)
                except Exception:
                    _LOG.warning("Could not save the onboarding draft", exc_info=True)
                    await cb.message.answer(TEXT_SAVE_FAILED)
                    return
            if result.edit:
                try:
                    view = result.messages[0]
                    await cb.message.edit_text(view.text, reply_markup=_markup(view.rows))
                except Exception:
                    _LOG.warning("Could not edit questionnaire toggle message", exc_info=True)
                    await _send(cb.message, result.messages)
            else:
                await _drop_buttons(cb)
                await _send(cb.message, result.messages)


async def _stale(ctx, cb, draft, refs, *, select=True) -> None:
    _engaged.add(ctx.notifier.owner_id)
    await _answer_cb(cb, fs.TEXT_STALE, show_alert=True)
    if select:
        await _commit(ctx, cb.message, fs.Result(draft, fs.current_view(draft, refs), changed=False))
    else:
        await _send(cb.message, fs.current_view(draft, refs))


async def _start_over(ctx, cb, status) -> None:
    owner = ctx.notifier.owner_id
    if status != "corrupt":
        await _answer_cb(cb, fs.TEXT_STALE, show_alert=True)
        return
    try:
        delete_draft(ctx.db)
    except Exception:
        _LOG.warning("Could not delete the corrupt onboarding draft", exc_info=True)
        await _answer_cb(cb, "Не удалось удалить черновик; проверь лог.", show_alert=True)
        return
    try:
        clear_draft_cv(Path(ctx.app.root))
    except Exception:
        _LOG.warning("Could not remove the draft CV", exc_info=True)
    _engaged.discard(owner)
    await _answer_cb(cb)
    await _drop_buttons(cb)
    if is_single_mode(Path(ctx.app.root)):
        await cb.message.answer(TEXT_SINGLE_MODE)
        return
    _waiting[owner] = next(_tokens)
    await cb.message.answer(TEXT_ASK_CV)


async def _cancel(ctx, cb) -> None:
    try:
        delete_draft(ctx.db)
    except Exception:
        _LOG.warning("Could not delete the onboarding draft", exc_info=True)
        await _answer_cb(cb, "Не удалось удалить черновик; проверь лог.", show_alert=True)
        return
    try:
        clear_draft_cv(Path(ctx.app.root))
    except Exception:
        _LOG.warning("Could not remove the draft CV", exc_info=True)
    _engaged.discard(ctx.notifier.owner_id)
    await _answer_cb(cb)
    await _drop_buttons(cb)
    await cb.message.answer("Анкета удалена. Начать заново — /onboard.")


async def _reroles(ctx, cb, draft, refs) -> None:
    await _answer_cb(cb, "Подбираю роли…")
    try:
        selection = await asyncio.to_thread(select_hh_roles, fs.target_role_names(draft),
                                            draft["hh_role_names"], getattr(ctx, "textgen", None))
    except Exception:
        _LOG.warning("Could not re-select HH roles", exc_info=True)
        await cb.message.answer("Не удалось подобрать роли; попробуй ещё раз.")
        return
    updated = fs.with_hh_roles(draft, selection)
    if draft.get("redo"):
        updated["hh_roles_basis"] = fs.target_role_names(draft)
    if await _commit(ctx, cb.message, fs.Result(updated, [fs.summary_view(updated, refs)])):
        await _drop_buttons(cb)


async def _select_redo_summary(ctx, result, refs) -> None:
    draft = result.draft
    if draft["step"] != fs.STEP_SUMMARY or not fs.redo_roles_changed(draft):
        return
    roles = fs.target_role_names(draft)
    if ("hh_roles_basis" in draft and
            {x.strip().casefold() for x in roles} == {x.strip().casefold() for x in draft["hh_roles_basis"]}):
        return
    try:
        selection = await asyncio.to_thread(select_hh_roles, roles, [], getattr(ctx, "textgen", None))
    except Exception:
        _LOG.warning("Could not select HH roles for questionnaire", exc_info=True)
        selection = {"roles": [], "source": "unavailable"}
    draft.update(hh_roles=list(selection.get("roles") or []),
                 hh_roles_source=str(selection.get("source") or ""), hh_roles_basis=roles)
    result.changed = True
    result.messages[:] = [fs.summary_view(draft, refs)]


# --------------------------- finish ---------------------------

def _key_taken(ctx, key: str) -> bool:
    po = _po()
    root = Path(ctx.app.root)
    return (any(b.key.casefold() == key.casefold() for b in ctx.app.cfg.resumes)
            or po._profile_file_taken(root, key) or po._cv_dir_taken(root, key))


def write_profile(ctx, key: str, profile: dict, hh_roles: list, cv_name: str, cv_bytes: bytes):
    """Create the profile file, its CV and binding; roll every step back on failure."""
    po = _po()
    cfg = ctx.app.cfg
    root = Path(ctx.app.root)
    cv_path = cv_target(root, key, cv_name)
    binding = po._binding(key, profile, hh_roles, "", cv_rel_path(root, cv_path))
    path = root / binding.profile
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = list(cfg.resumes)
    created_dir = not cv_path.parent.exists()
    created_profile = wrote_cv = save_reached = False
    try:
        with path.open("x", encoding="utf-8") as fh:
            created_profile = True
            yaml.safe_dump(profile, fh, allow_unicode=True, sort_keys=False)
        write_cv_atomic(cv_path, cv_bytes)
        wrote_cv = True
        save_reached = True
        po._save_resumes(cfg, [*cfg.resumes, binding])
        if not po._reload_profiles(ctx):
            raise po._InvalidProfileChange
    except Exception:
        if save_reached:
            try:
                po._save_resumes(cfg, previous)
            except Exception as exc:
                _LOG.warning("Could not restore the resumes list during rollback", exc_info=True)
                raise po._IncompleteProfileRollback from exc
        if wrote_cv:
            try:
                cv_path.unlink(missing_ok=True)
            except Exception:
                _LOG.warning("Could not remove the CV during rollback", exc_info=True)
        try:
            if created_dir and cv_path.parent.exists() and not any(cv_path.parent.iterdir()):
                cv_path.parent.rmdir()
        except Exception:
            _LOG.warning("Could not remove the CV directory during rollback", exc_info=True)
        if created_profile:
            try:
                path.unlink(missing_ok=True)
            except Exception:
                _LOG.warning("Could not remove the profile file during rollback", exc_info=True)
        raise
    return binding


async def _refuse(cb, draft, refs, text: str) -> None:
    await _answer_cb(cb, text, show_alert=True)
    await _send(cb.message, [fs.summary_view(draft, refs)])


async def _finish(ctx, cb, draft, refs) -> None:
    po = _po()
    root = Path(ctx.app.root)
    if not fs.finish_ready(draft, refs):
        await _refuse(cb, draft, refs, "Сначала заполни: " + ", ".join(fs.missing_titles(draft, refs)))
        return
    if is_single_mode(root):
        await _answer_cb(cb, TEXT_SINGLE_MODE, show_alert=True)
        return
    if draft.get("redo"):
        await _finish_redo(ctx, cb, draft, refs)
        return
    profile = fs.final_profile(draft, refs)
    try:
        Profile.model_validate(profile)
    except ValueError:
        _LOG.warning("The questionnaire profile failed validation", exc_info=True)
        await _refuse(cb, draft, refs, "Профиль не прошёл проверку; проверь лог.")
        return
    problems = fs.final_problems(profile)
    if problems:
        await _refuse(cb, draft, refs, "Не заполнено: " + ", ".join(problems))
        return
    try:
        cv_bytes = read_draft_cv(root, draft["cv_name"])
    except Exception:
        _LOG.warning("Could not read the draft CV", exc_info=True)
        await _answer_cb(cb, "Не удалось прочитать CV из черновика; проверь лог.", show_alert=True)
        return
    if cv_bytes is None:
        await _answer_cb(cb)
        await cb.message.answer("Файл CV из черновика пропал, а без CV профиль не сохранить. Удали анкету "
                                "(«Отменить анкету») и начни заново: /onboard — пришлёшь CV ещё раз.",
                                reply_markup=_markup([[(fs.LABEL_CANCEL, fs.CB_CANCEL)]]))
        return
    first_profile = not ctx.app.cfg.resumes
    try:
        key = fs.unique_key(fs.key_base(profile), lambda value: _key_taken(ctx, value))
        # Persisted before writing: if the draft cannot be deleted afterwards, the next entry sees the marker
        # and the existing binding instead of creating a second profile (`load_active`).
        save_draft(ctx.db, {**draft, APPLIED: key})
    except Exception:
        _LOG.warning("Could not prepare the questionnaire profile", exc_info=True)
        await _answer_cb(cb, "Не удалось сохранить профиль; проверь лог и попробуй ещё раз.", show_alert=True)
        return
    channels_note = _clear_inherited_channels(po, ctx) if first_profile else ""
    try:
        binding = write_profile(ctx, key, profile, draft["hh_roles"], draft["cv_name"], cv_bytes)
    except po._IncompleteProfileRollback:
        await _answer_cb(cb, "Откат не завершён: профиль мог остаться в настройках; проверь лог.", show_alert=True)
        return
    except po._InvalidProfileChange:
        _LOG.warning("Profiles did not reload; the new profile was rolled back", exc_info=True)
        await _answer_cb(cb, "Профиль не прошёл проверку — ничего не сохранено; проверь лог.", show_alert=True)
        return
    except Exception:
        _LOG.warning("Could not save the questionnaire profile", exc_info=True)
        await _answer_cb(cb, "Не удалось сохранить профиль; проверь лог и попробуй ещё раз.", show_alert=True)
        return
    _discard_draft(ctx, "Profile saved")
    _engaged.discard(ctx.notifier.owner_id)
    starter_ok = False
    try:
        text = start_starter_channels(ctx, binding.key)
        starter_ok = getattr(text, "queued", 0) > 0   # структурно, не по тексту отчёта
    except Exception:
        _LOG.warning("Could not start the starter channels for profile %r", binding.key, exc_info=True)
        text = TEXT_STARTER_FAILED
    try:
        subs_text = await queue_existing_subscriptions(ctx, binding.key)
    except Exception:
        _LOG.warning("Could not queue the existing subscriptions check for profile %r", binding.key, exc_info=True)
        subs_text = TEXT_SUBSCRIPTIONS_FAILED
    await _answer_cb(cb)
    await _drop_buttons(cb)
    try:
        await cb.message.answer(
            f"✅ Профиль „{binding.title}“ добавлен и уже работает — перезапуск не нужен.\n"
            f"{fs.roles_line(draft['hh_roles'])}"
            + (f"\n{channels_note}" if channels_note else ""),
            reply_markup=_markup([[("🔗 Привязать HH-резюме", f"set:profedit_hh:{binding.key}")],
                                  [("Позже", fs.CB_LATER)]]))
        if text and text.strip():
            await cb.message.answer(text)
        if subs_text and subs_text.strip():
            await cb.message.answer(subs_text)
        if first_profile:
            from part_onboard import style_flow
            try:
                await style_flow.offer(ctx, cb.message)
            except Exception as exc:
                _LOG.warning("Could not offer the style step: %s", type(exc).__name__)
            await _offer_shadow(ctx, cb.message)
    finally:
        # #177: «Профиль добавлен» уходит сразу; проба LinkedIn и запись источников — после, и не зависят от успеха
        # отправок выше (finally); итоговое сообщение об источниках — последним.
        sources_result = None
        try:
            sources_result = await sources_flow.apply_autoenable(
                ctx, binding, first_profile=first_profile, starter_ok=starter_ok,
                roles_hint=settings_menu.ROLES_PATH_HINT, write=po.set_override)
        except Exception:
            _LOG.warning("Could not auto-enable the sources after the first questionnaire", exc_info=True)
        await sources_flow.send(cb.message, sources_result)


async def _offer_shadow(ctx, message) -> None:
    """#150 К4: объяснение тени + «Включить тень» (только после первой анкеты установки); не показываем, если тень или автопилот уже включены."""
    try:
        if settings_menu.tg_autopilot_mode(ctx.app.cfg) != "off":
            return
        await message.answer(TEXT_SHADOW, reply_markup=_markup([[("Включить тень", fs.CB_SHADOW)]]))
    except Exception:
        _LOG.warning("Could not offer the shadow mode", exc_info=True)


async def _shadow_on(ctx, cb) -> None:
    try:
        settings_menu.enable_tg_shadow(ctx.app.cfg)
    except Exception:
        _LOG.warning("Could not enable the shadow mode", exc_info=True)
        await _answer_cb(cb, "Не удалось включить тень; проверь лог.", show_alert=True)
        return
    await _answer_cb(cb)
    await _drop_buttons(cb)
    await cb.message.answer(TEXT_SHADOW_ON if settings_menu.tg_autopilot_mode(ctx.app.cfg) == "shadow"
                            else "Автопилот уже включён — тень не нужна.")


async def _finish_redo(ctx, cb, draft, refs) -> None:
    po = _po()
    root = Path(ctx.app.root)
    binding = next((b for b in ctx.app.cfg.resumes if b.key == draft["redo"]), None)
    if binding is None or not po.profile_allowed(root, ctx.app.cfg.resumes):
        await _answer_cb(cb, "Профиль не найден или изменение профилей недоступно в этом режиме.", show_alert=True)
        return
    path = root / binding.profile
    try:
        original = path.read_text(encoding="utf-8")
        current = yaml.safe_load(original)
        if not isinstance(current, dict):
            raise ValueError("Profile is not a mapping")
        profile = fs.final_profile_over(current, draft, refs)
        Profile.model_validate(profile)
        problems = fs.final_problems(profile)
        if problems:
            await _refuse(cb, draft, refs, "Не заполнено: " + ", ".join(problems))
            return
    except Exception:
        _LOG.warning("Could not read or validate current profile before questionnaire update", exc_info=True)
        await _answer_cb(cb, "Не удалось проверить текущий профиль; профиль не изменён.", show_alert=True)
        return
    try:
        archive = archive_profile_version(root, binding.key, path)
    except Exception:
        _LOG.warning("Could not archive profile before questionnaire update", exc_info=True)
        await _answer_cb(cb, "Не удалось сохранить прежнюю версию; профиль не изменён.", show_alert=True)
        return
    previous = list(ctx.app.cfg.resumes)
    save_reached = False
    try:
        po._atomic_profile_write(path, yaml.safe_dump(profile, allow_unicode=True, sort_keys=False))
        if fs.redo_roles_changed(draft) and draft.get("hh_roles"):
            roles = po._role_ids(draft["hh_roles"])
            if roles:
                save_reached = True
                po._save_resumes(ctx.app.cfg, [b.model_copy(update={"professional_role": roles}) if b.key == binding.key else b
                                                for b in previous])
        if not po._reload_profiles(ctx):
            raise po._InvalidProfileChange()
    except Exception:
        _LOG.warning("Could not update profile from questionnaire", exc_info=True)
        restored = True
        if save_reached:
            try:
                po._save_resumes(ctx.app.cfg, previous)
            except Exception:
                restored = False
                _LOG.warning("Could not restore the resumes list after failed update", exc_info=True)
        try:
            po._atomic_profile_write(path, original)
            if not po._reload_profiles(ctx):
                restored = False
                _LOG.warning("Could not reload restored profile after failed update")
        except Exception:
            restored = False
            _LOG.warning("Could not restore profile after failed update", exc_info=True)
        if not restored:
            await _answer_cb(cb, "Не удалось восстановить профиль; проверь лог.", show_alert=True)
            return
        await _answer_cb(cb, "Не удалось обновить профиль — ничего не изменено; проверь лог.", show_alert=True)
        return
    # No creation marker: an existing binding proves nothing about this overwrite. If draft deletion
    # fails, the draft remains resumable rather than falsely reporting a failed write as successful.
    try:
        delete_draft(ctx.db)
    except Exception:
        _LOG.warning("Profile updated but questionnaire draft could not be deleted", exc_info=True)
    _engaged.discard(ctx.notifier.owner_id)
    await _answer_cb(cb)
    await _drop_buttons(cb)
    await cb.message.answer(f"✅ Профиль „{binding.title or binding.key}“ обновлён, прежняя версия — в "
                            f"{archive.relative_to(root.resolve()).as_posix()}/")


def _clear_inherited_channels(po, ctx) -> str:
    """First profile of the installation: stop inheriting `tg_monitor.channels` of the shared config.yaml.

    Writes `tg_monitor.channels: []` to the overrides unless the operator's own settings define the key.
    Update the loaded configuration before releasing deferred monitoring.
    """
    try:
        if app_config.operator_defines_channels(app_config.CONFIG_LOCAL_PATH, app_config.OVERRIDES_PATH):
            return ""
        po.set_override(["tg_monitor", "channels"], [])
        inherited = ctx.app.config_file_channels
        channels = ctx.app.cfg.tg_monitor.channels
        channels[:] = [channel for channel in channels if channel.lstrip("@").lower() not in inherited]
    except Exception:
        _LOG.warning("Could not clear the channels inherited from config.yaml", exc_info=True)
        return TEXT_CHANNELS_NOT_CLEARED
    return TEXT_CHANNELS_CLEARED


async def remind_tick(ctx) -> None:
    """Задача планировщика (#150 К3): напомнить о брошенной анкете. Обычная отправка, без `confirm()`."""
    owner = ctx.notifier.owner_id
    cfg = ctx.app.cfg.onboard
    quiet = ctx.app.cfg.tg_outreach
    now = datetime.now(UTC)
    local_hour = datetime.now(tz_of(ctx.app.cfg)).hour
    async with _lock(owner):
        if owner in _waiting or owner in _processing:
            return
        try:
            status, draft = load_draft(ctx.db)
        except Exception:
            _LOG.warning("Could not read the onboarding draft for the reminder", exc_info=True)
            return
        if status != "ok" or not remind.due(draft, now, cfg.remind_after_hours, local_hour,
                                           quiet.autopilot_quiet_start, quiet.autopilot_quiet_end):
            return
        try:
            await ctx.notifier.bot.send_message(
                owner, TEXT_REMIND if not ctx.app.cfg.resumes else TEXT_REMIND_NEXT,
                reply_markup=_markup([[("Продолжить", fs.CB_CONTINUE), ("Не напоминать", fs.CB_REMIND_OFF)]]))
        except Exception:
            _LOG.warning("Could not send the questionnaire reminder", exc_info=True)
            return
        try:
            save_draft(ctx.db, remind.mark_reminded(draft, now))
        except Exception:
            _LOG.warning("Could not record the questionnaire reminder time", exc_info=True)


def _touch(ctx, draft: dict) -> dict:
    """Любое действие в анкете — активность: сдвигаем `updated_at` (сбой записи — WARN, анкета идёт дальше)."""
    draft["updated_at"] = fs.utcnow()
    try:
        save_draft(ctx.db, draft)
    except Exception:
        _LOG.warning("Could not record questionnaire activity", exc_info=True)
    return draft


def remind_is_off(ctx) -> bool:
    """Есть черновик с «Не напоминать» — в настройках показываем «Продолжить анкету»."""
    try:
        status, draft = load_draft(ctx.db)
    except Exception:
        _LOG.warning("Could not read the onboarding draft", exc_info=True)
        return False
    return status == "ok" and not draft.get("redo") and remind.is_off(draft)


async def _remind_off(ctx, cb, draft) -> None:
    try:
        save_draft(ctx.db, remind.mark_off(draft))
    except Exception:
        _LOG.warning("Could not save the questionnaire reminder switch", exc_info=True)
        await _answer_cb(cb, TEXT_SAVE_FAILED, show_alert=True)
        return
    await _answer_cb(cb)
    await _drop_buttons(cb)
    await cb.message.answer(TEXT_REMIND_OFF)


def register(ctx) -> None:
    dp, owner = ctx.notifier.dp, ctx.notifier.owner_id

    async def onboard_cancel(message):
        await cancel_command(ctx, message)

    async def onboard_document(message):
        await on_document(ctx, message)

    async def onboard_text(message):
        await on_text(ctx, message)

    async def onboard_callback(cb):
        await on_callback(ctx, cb)

    dp.message.register(onboard_cancel, Command("onboard_cancel"), F.from_user.id == owner)
    dp.message.register(onboard_document, F.document, F.from_user.id == owner, lambda message: owner in _waiting)
    dp.message.register(onboard_text, F.text & ~F.text.startswith("/"), F.from_user.id == owner,
                        lambda message: _wants_text(ctx))
    dp.callback_query.register(onboard_callback, F.data.startswith(fs.PREFIX), F.from_user.id == owner)
