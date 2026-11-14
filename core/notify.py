"""Уведомления владельцу в Telegram + human-in-the-loop подтверждение.

Сквозной принцип ТЗ: перед любой отправкой наружу бот показывает черновик
и ждёт нажатия кнопки. Здесь реализован примитив confirm(), который все части
используют одинаково.

Запускается через aiogram. Диспетчер поллинга стартует в main.py:
    notifier = Notifier(token, owner_id)
    asyncio.create_task(notifier.start_polling())
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.dispatcher.event.bases import UNHANDLED, SkipHandler
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from core.onboard_gate import ALLOW_IF_HANDLED, BLOCK, CB_START, GATE_TEXT, START_LABEL, decide

_TG_LIMIT = 4096
CHOOSE_CANCEL = "\x00choose_cancel"
CHOOSE_BACK = "\x00choose_back"

# Атрибуты Update, несущие отправителя (для фолбэка, если event_from_user не проставлен).
_USER_EVENT_ATTRS = (
    "message", "edited_message", "callback_query", "inline_query",
    "shipping_query", "pre_checkout_query", "poll_answer",
    "my_chat_member", "chat_member", "chat_join_request", "message_reaction",
)


def _event_user_id(update) -> int | None:
    for attr in _USER_EVENT_ATTRS:
        ev = getattr(update, attr, None)
        from_user = getattr(ev, "from_user", None) if ev is not None else None
        if from_user is not None:
            return from_user.id
    return None


class _OwnerOnlyMiddleware(BaseMiddleware):
    """Глобальный гейт авторизации: пропускаем апдейты ТОЛЬКО от владельца, чужие — тихо
    роняем (без ответа). Один choke-point на весь Dispatcher, чтобы не полагаться на то,
    что каждый хендлер помечен owner-фильтром: иначе команды (/stop /metrics /hh
    /new_channels…) отвечали бы любому, кто открыл бота по юзернейму."""

    def __init__(self, owner_id: int):
        self.owner_id = owner_id

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        uid = user.id if user is not None else _event_user_id(event)
        if uid != self.owner_id:
            return None   # не владелец — апдейт не обрабатываем
        return await handler(event, data)


def onboard_gate_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=START_LABEL, callback_data=CB_START)]])


class _OnboardGateMiddleware(BaseMiddleware):
    def __init__(self, is_ready: Callable[[], bool]):
        self.is_ready = is_ready

    async def __call__(self, handler, event, data):
        try:
            ready = self.is_ready()
        except Exception:
            logging.getLogger(__name__).warning("Could not check onboarding readiness", exc_info=True)
            ready = False
        message = getattr(event, "message", None) or getattr(event, "edited_message", None)
        callback = getattr(event, "callback_query", None)
        kind = "message" if message else "callback" if callback else "other"
        verdict = decide(ready=ready, kind=kind,
                         text=getattr(message, "text", None) or getattr(message, "caption", None),
                         callback_data=getattr(callback, "data", None))
        if verdict == BLOCK:
            if callback:
                try:
                    await callback.answer(GATE_TEXT[:200], show_alert=True)
                except Exception:
                    logging.getLogger(__name__).warning("Could not answer blocked callback", exc_info=True)
                message = getattr(callback, "message", None)
            if message:
                await _answer_gate_message(message)
            elif callback:
                logging.getLogger(__name__).info("Blocked callback has no accessible message")
            return None
        result = await handler(event, data)
        if verdict == ALLOW_IF_HANDLED and result is UNHANDLED:
            await _answer_gate_message(message)
        return result


async def _answer_gate_message(message):
    answer = getattr(message, "answer", None)
    if not callable(answer):
        logging.getLogger(__name__).info("Blocked update has no answerable message")
        return
    try:
        await answer(GATE_TEXT, reply_markup=onboard_gate_keyboard())
    except Exception:
        logging.getLogger(__name__).warning("Could not answer blocked message", exc_info=True)


@dataclass
class Decision:
    action: str   # "send" | "skip" | "back"
    text: str     # текст к отправке (возможно отредактированный владельцем)


class Notifier:
    def __init__(self, token: str, owner_id: int):
        if not token or not owner_id:
            raise ValueError("TG_BOT_TOKEN / OWNER_TG_ID не заданы (см. .env)")
        self.bot = Bot(token=token)
        self.owner_id = owner_id
        self.dp = Dispatcher()
        # Глобальный гейт: любой апдейт не от владельца роняем до хендлеров/фильтров.
        self.dp.update.outer_middleware(_OwnerOnlyMiddleware(owner_id))
        # token -> (future, полный текст черновика)
        self._pending: dict[str, tuple[asyncio.Future[Decision], str]] = {}
        self._choices: dict[str, tuple[asyncio.Future[str], list[tuple[str, str]]]] = {}
        self._edit_wait: dict[int, str] = {}   # owner_id -> token, ждём новый текст
        self._register()

    # ---------------- публичное API ----------------
    def install_onboard_gate(self, is_ready: Callable[[], bool]) -> None:
        gate = getattr(self, "_onboard_gate", None)
        if gate is None:
            self._onboard_gate = _OnboardGateMiddleware(is_ready)
            self.dp.update.outer_middleware(self._onboard_gate)
        else:
            gate.is_ready = is_ready

    async def send(self, text: str, parse_mode: str | None = None, reply_markup=None) -> int | None:
        """Одностороннее уведомление владельцу. parse_mode=None — обычный текст
        (дефолт, безопасно для произвольных строк); "HTML" — для карточек с разметкой,
        и тогда вызывающий ОБЯЗАН экранировать динамические вставки (html.escape),
        иначе спецсимволы из чужого текста сломают сообщение. Возвращает message_id
        последней части сообщения."""
        chunks = _split(text)
        for chunk in chunks[:-1]:
            await self.bot.send_message(self.owner_id, chunk, parse_mode=parse_mode)
        if reply_markup is None:
            message = await self.bot.send_message(self.owner_id, chunks[-1], parse_mode=parse_mode)
        else:
            message = await self.bot.send_message(self.owner_id, chunks[-1], parse_mode=parse_mode,
                                                  reply_markup=reply_markup)
        return message.message_id

    async def confirm(self, draft: str, *, header: str = "Черновик",
                      allow_edit: bool = True, send_label: str = "✅ Отправить",
                      skip_label: str = "⏭ Пропустить", allow_back: bool = False) -> Decision:
        """Показать черновик и дождаться решения владельца.

        Возвращает Decision(action="send"|"skip"|"back", text=...).
        Блокирует до нажатия кнопки — используй в последовательном потоке части.
        send_label/skip_label — подписи кнопок (для не-черновиков, напр. каналов).
        """
        token = secrets.token_urlsafe(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Decision] = loop.create_future()
        self._pending[token] = (fut, draft)

        buttons = [
            InlineKeyboardButton(text=send_label, callback_data=f"jb:send:{token}"),
            InlineKeyboardButton(text=skip_label, callback_data=f"jb:skip:{token}"),
        ]
        if allow_edit:
            buttons.append(
                InlineKeyboardButton(text="✏️ Редактировать", callback_data=f"jb:edit:{token}")
            )
        if allow_back:
            buttons.append(InlineKeyboardButton(text="⬅ Назад", callback_data=f"jb:back:{token}"))
        kb = InlineKeyboardMarkup(inline_keyboard=[buttons])

        body = f"{header}\n\n{draft}"
        chunks = _split(body)
        # клавиатуру вешаем на последнее сообщение
        for chunk in chunks[:-1]:
            await self.bot.send_message(self.owner_id, chunk)
        await self.bot.send_message(self.owner_id, chunks[-1], reply_markup=kb)

        return await fut

    async def choose(self, *, header: str, options: list[tuple[str, str]],
                     default_key: str, allow_cancel: bool = False,
                     allow_back: bool = False) -> str:
        """Wait for an owner selection from a scheduler or separate task."""
        if len(options) <= 1:
            return default_key
        token = secrets.token_urlsafe(8)
        fut = asyncio.get_running_loop().create_future()
        self._choices[token] = (fut, options)
        rows = [
            [InlineKeyboardButton(text=f"⭐ {label}" if key == default_key else label,
                                  callback_data=f"jbc:{token}:{idx}")]
            for idx, (key, label) in enumerate(options)
        ]
        if allow_back:
            rows.append([InlineKeyboardButton(text="⬅ Назад", callback_data=f"jbc:{token}:back")])
        if allow_cancel:
            rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data=f"jbc:{token}:cancel")])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        try:
            await self.bot.send_message(self.owner_id, header, reply_markup=kb)
            return await fut
        finally:
            self._choices.pop(token, None)

    async def triage(self, card: str, options: list[tuple[str, str]], *,
                     header: str | None = None, extra_rows: list | None = None) -> str:
        """Wait for a choice from a scheduler or separate task.

        `extra_rows` — готовые ряды кнопок под вариантами выбора (свои callback, выбор не завершают).
        """
        token = secrets.token_urlsafe(8)
        fut = asyncio.get_running_loop().create_future()
        self._choices[token] = (fut, options)
        rows = [[InlineKeyboardButton(text=label, callback_data=f"jbc:{token}:{idx}")]
                for idx, (_, label) in enumerate(options)]
        rows.extend(extra_rows or [])
        try:
            body = f"{header}\n\n{card}" if header else card
            if len(body) > 4000:
                prefix = f"{header}\n\n" if header else ""
                prefix = prefix[:3999]
                body = prefix + card[:3999 - len(prefix)] + "…"
            await self.bot.send_message(self.owner_id, body,
                                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            return await fut
        finally:
            self._choices.pop(token, None)

    async def start_polling(self) -> None:
        await self.dp.start_polling(self.bot)

    async def close(self) -> None:
        await self.bot.session.close()

    # ---------------- внутреннее ----------------
    def _register(self) -> None:
        self.dp.callback_query.register(self._on_callback, F.data.startswith("jb:"))
        self.dp.callback_query.register(self._on_choice, F.data.startswith("jbc:"))
        # ловец отредактированного текста: только от владельца и только не-команды
        # (команды /... уходят своим обработчикам диагностики/частей)
        self.dp.message.register(
            self._on_message,
            F.text,
            F.from_user.id == self.owner_id,
            ~F.text.startswith("/"),
        )

    async def _on_choice(self, cb: CallbackQuery) -> None:
        try:
            _, token, raw_idx = cb.data.split(":")
        except (ValueError, TypeError):
            await cb.answer()
            return
        entry = self._choices.get(token)
        if entry is None or entry[0].done():
            await cb.answer("Уже обработано", show_alert=False)
            return
        fut, options = entry
        if raw_idx in ("cancel", "back"):
            result = CHOOSE_CANCEL if raw_idx == "cancel" else CHOOSE_BACK
        else:
            try:
                idx = int(raw_idx)
            except ValueError:
                await cb.answer()
                return
            if idx < 0 or idx >= len(options):
                await cb.answer()
                return
            result = options[idx][0]
        self._choices.pop(token, None)
        fut.set_result(result)
        await cb.answer()
        await _mark(cb)

    async def _on_callback(self, cb: CallbackQuery) -> None:
        try:
            _, action, token = cb.data.split(":", 2)
        except ValueError:
            await cb.answer()
            return
        entry = self._pending.get(token)
        if entry is None or entry[0].done():
            await cb.answer("Уже обработано", show_alert=False)
            return
        fut, draft = entry

        if action == "send":
            self._pending.pop(token, None)
            fut.set_result(Decision("send", draft))
            await cb.answer("Отправляю")
            await _mark(cb)
        elif action == "skip":
            self._pending.pop(token, None)
            fut.set_result(Decision("skip", draft))
            await cb.answer("Пропущено")
            await _mark(cb)
        elif action == "back":
            self._pending.pop(token, None)
            fut.set_result(Decision("back", draft))
            await cb.answer()
            await _mark(cb)
        elif action == "edit":
            self._edit_wait[self.owner_id] = token
            await cb.answer()
            await self.bot.send_message(
                self.owner_id, "Пришли новый текст одним сообщением — отправлю его."
            )
        else:
            await cb.answer()

    async def _on_message(self, msg: Message) -> None:
        token = self._edit_wait.get(self.owner_id)
        if not token:
            raise SkipHandler()
        entry = self._pending.get(token)
        self._edit_wait.pop(self.owner_id, None)
        if entry is None or entry[0].done():
            raise SkipHandler()
        fut, _ = entry
        self._pending.pop(token, None)
        fut.set_result(Decision("send", msg.text or ""))
        await msg.answer("Принял, отправляю отредактированный текст.")


def _kept_rows(markup) -> list:
    """Ряды клавиатуры без кнопок выбора (`jb:`/`jbc:`): чужие кнопки (extra_rows) остаются."""
    rows = getattr(markup, "inline_keyboard", None) or []
    return [row for row in rows
            if row and not any((getattr(b, "callback_data", None) or "").startswith(("jb:", "jbc:")) for b in row)]


async def _mark(cb: CallbackQuery) -> None:
    try:
        kept = _kept_rows(getattr(cb.message, "reply_markup", None))
        await cb.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kept) if kept else None)
    except Exception:
        pass


def _split(text: str) -> list[str]:
    if len(text) <= _TG_LIMIT:
        return [text] if text else [""]
    out, buf = [], text
    while len(buf) > _TG_LIMIT:
        cut = buf.rfind("\n", 0, _TG_LIMIT)
        if cut <= 0:
            cut = _TG_LIMIT
        out.append(buf[:cut])
        buf = buf[cut:]
    if buf:
        out.append(buf)
    return out
