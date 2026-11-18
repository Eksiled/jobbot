"""I/O for «правка кодовых частей письма» (#262, решения 23–24а). После отправки письма-конструктора (фоновая задача, не обработчик
сообщений, `confirm()` не ждём) сверяем черновик бота с тем, что ушло: поправлено приветствие / завершение / формулировка представления →
сообщение с кнопками «добавить в набор» / «заменить все»; поправлен ФАКТ представления (имя, должность, срок, вакансия) → подсказка без шаблона.
Колбэки `ophr:` пишут набор в запись голоса (`person_voice`, ключ `phrases`). Чистая логика — `core/letter_phrases.py`. Тексты письма в лог не пишутся.

Тексты — `TEXTS`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import letter_phrases as lp
from core import person_voice
from core.letter_build import BuilderConfig, first_name, specialty_label
from core.letter_lang import is_russian

_LOG = logging.getLogger(__name__)
PREFIX = "ophr:"
OFFER_INDEX_KEY = "phrase_offer_index"      # JSON {id: unix-время создания}: чистка просроченных
OFFER_TTL_SEC = 7 * 24 * 3600
OFFER_KEY = "phrase_offer:"            # + id → JSON {kind, lang, text}
_TASKS: set[asyncio.Task] = set()
KIND_NAMES = {"greeting": "приветствие", "closing": "завершение", "intro": "представление"}
TEXTS = {
    "ask": "Запомнить эту формулировку?\nПоправлено ({kind}): «{text}»",
    "add": "➕ Как ещё один вариант", "replace": "🔁 Вместо всех прежних", "no": "✖ Не запоминать",
    "facts": "Это правка фактов, а не формулировки: факты письма берутся из профиля, поправь профиль, и в письмах будет новое.",
    "added": "Добавил в набор ({kind}, {lang}). Теперь вариантов: {n}.", "replaced": "Теперь {kind} ({lang}) — только эта формулировка.",
    "skipped": "Хорошо, оставляю как было.",
}


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=a, callback_data=b) for a, b in row] for row in rows])


def offer_text(kind: str, text: str) -> str:
    shown = text.replace("{name}", "<имя>").replace("{specialty}", "<специальность>").replace("{years_text}", "<срок>").replace("{years}", "<срок>").replace("{title}", "<вакансия>")
    return TEXTS["ask"].format(kind=KIND_NAMES[kind], text=shown)


def offer_markup(offer_id: str):
    return _kb([[(TEXTS["add"], f"{PREFIX}add:{offer_id}")], [(TEXTS["replace"], f"{PREFIX}rep:{offer_id}")], [(TEXTS["no"], f"{PREFIX}no:{offer_id}")]])


def intro_facts(profile, draft_intro: str, russian: bool) -> dict[str, str]:
    """Что код подставил в представление черновика: имя и специальность — из профиля, срок и вакансия — по самому тексту (цифры «N лет»; название в кавычках)."""
    years = re.search(r"(?<!\w)(\d{1,2})\s+(?:лет|года|год|years?)(?!\w)", draft_intro)
    title = re.search(r"[«\"“](.+?)[»\"”]", draft_intro)
    return {"name": first_name(getattr(profile, "name", "") or "", russian), "specialty": specialty_label(getattr(profile, "headline", "") or ""),
            "years": years.group(1) if years else "", "title": title.group(1) if title else ""}


def plan(draft: str, final: str, profile, voice: dict, cfg: BuilderConfig) -> tuple[list[lp.Edit], bool]:
    """(правки, которые стоит предложить; была ли правка ФАКТА представления). Уже известные наборам формулировки не предлагаются."""
    edits = lp.edge_edits(draft, final)
    facts_edit = False
    blocks = lp.paragraphs(draft)
    if len(blocks) >= 2:
        result = lp.intro_edit(draft, final, intro_facts(profile, blocks[1], is_russian(final)))
        if result is not None:
            if result[0] == "template" and result[1] is not None:
                edits.append(result[1])
            else:
                facts_edit = True
    return [e for e in edits if not lp.is_known(e, voice, cfg)], facts_edit


def schedule(ctx, draft: str | None, final: str | None, profile_key: str | None) -> None:
    """Fire-and-forget после отправки (из задачи): нужны черновик бота и итог. Никогда не бросает."""
    if not draft or not final or draft.strip() == final.strip():
        return
    try:
        task = asyncio.get_running_loop().create_task(offer(ctx, draft, final, profile_key))
    except RuntimeError:
        return
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def offer(ctx, draft: str, final: str, profile_key: str | None) -> None:
    try:
        cfg = BuilderConfig.from_mapping(ctx.app.cfg.letters.builder.model_dump())
        voice = person_voice.load(ctx.db)
        edits, facts_edit = plan(draft, final, ctx.app.profile_for(profile_key), voice, cfg)
        _purge_expired(ctx)
        for edit in edits:
            if _unsafe(edit.text, ctx.app.profile_for(profile_key), cfg.allowed_capitalized):
                continue
            offer_id = secrets.token_hex(8)
            ctx.db.set_meta(OFFER_KEY + offer_id, f"{edit.kind}\n{edit.lang}\n{edit.text}")
            _index_add(ctx, offer_id)
            await ctx.notifier.send(offer_text(edit.kind, edit.text), reply_markup=offer_markup(offer_id))
        if facts_edit:
            await ctx.notifier.send(TEXTS["facts"])
    except Exception as exc:  # noqa: BLE001 — сбой разбора правок не должен ломать отправку
        _LOG.warning("Phrase offer crashed: %s", type(exc).__name__)


def _unsafe(text: str, profile, allowed=()) -> bool:
    """В набор установки не берётся текст с названием компании или именем человека (решение 35а). WARN без текста письма."""
    from core.text_gen import letter_company_leaks
    if profile is None:      # профиль не найден: проверить нечем, не предлагаем (не молчаливое «чисто»)
        _LOG.warning("Phrase offer skipped: profile not found, the text cannot be checked")
        return True
    names = lp.name_like_words(text, allowed)      # включая имя самого кандидата: оно в шаблоне только через {name}
    own = [w for w in re.findall(r"\w{2,}", getattr(profile, "name", "") or "") if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text, re.IGNORECASE)]
    names += own      # имя кандидата в тексте: в шаблоне оно только через {name}
    leaks = letter_company_leaks(re.sub(r"\{[a-z_]+\}", "x", text), profile)
    if names or leaks:
        _LOG.warning("Phrase offer skipped: name or company inside (%d words, %d company names)", len(names), len(leaks))
        return True
    return False


def _index(ctx) -> dict:
    try:
        data = json.loads(ctx.db.get_meta(OFFER_INDEX_KEY) or "{}")
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _index_add(ctx, offer_id: str) -> None:
    data = _index(ctx)
    data[offer_id] = int(time.time())
    ctx.db.set_meta(OFFER_INDEX_KEY, json.dumps(data))


def _index_drop(ctx, offer_id: str) -> None:
    data = _index(ctx)
    if data.pop(offer_id, None) is not None:
        ctx.db.set_meta(OFFER_INDEX_KEY, json.dumps(data))


def _purge_expired(ctx) -> None:
    """Предложения старше `OFFER_TTL_SEC` удаляются при создании нового."""
    data, now = _index(ctx), time.time()
    fresh = {k: v for k, v in data.items() if isinstance(v, (int, float)) and now - v <= OFFER_TTL_SEC}
    for key in set(data) - set(fresh):
        ctx.db.delete_meta(OFFER_KEY + key)
    if len(fresh) != len(data):
        ctx.db.set_meta(OFFER_INDEX_KEY, json.dumps(fresh))


def _load(ctx, offer_id: str) -> lp.Edit | None:
    stamp = _index(ctx).get(offer_id)
    if not isinstance(stamp, (int, float)) or time.time() - stamp > OFFER_TTL_SEC:
        return None
    raw = ctx.db.get_meta(OFFER_KEY + offer_id)
    parts = (raw or "").split("\n", 2)
    if len(parts) != 3 or parts[0] not in lp.KINDS or parts[1] not in ("ru", "en"):
        return None
    return lp.Edit(parts[0], parts[2], parts[1])


async def on_callback(ctx, cb) -> None:
    action, _, offer_id = cb.data[len(PREFIX):].partition(":")
    edit = _load(ctx, offer_id)
    if edit is None or action not in ("add", "rep", "no"):
        await cb.answer("Кнопка устарела.", show_alert=True)
        return
    if action == "no":
        ctx.db.delete_meta(OFFER_KEY + offer_id)
        _index_drop(ctx, offer_id)
        await cb.answer()
        await cb.message.answer(TEXTS["skipped"])
        return
    cfg = BuilderConfig.from_mapping(ctx.app.cfg.letters.builder.model_dump())
    try:
        updated = person_voice.update(ctx.db, lambda voice: lp.with_edit(voice, edit, "add" if action == "add" else "replace", cfg))
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("Could not save the phrase set: %s", type(exc).__name__)
        await cb.answer("Не удалось записать — нажми ещё раз.", show_alert=True)
        return
    ctx.db.delete_meta(OFFER_KEY + offer_id)
    _index_drop(ctx, offer_id)
    await cb.answer()
    count = len(lp.effective(edit.kind, edit.lang, updated, cfg))
    text = (TEXTS["added"] if action == "add" else TEXTS["replaced"]).format(kind=KIND_NAMES[edit.kind], lang=edit.lang, n=count)
    await cb.message.answer(text)


def register(ctx):
    owner = ctx.notifier.owner_id

    async def callback_handler(cb):
        await on_callback(ctx, cb)

    ctx.notifier.dp.callback_query.register(callback_handler, F.data.startswith(PREFIX), F.from_user.id == owner)
