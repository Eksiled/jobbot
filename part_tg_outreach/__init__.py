"""ЧАСТЬ 3 — Telegram-аутрич рекрутерам.

Статус: заглушка каркаса.
План: из tg_vacancies (Часть 1) парсим контакт рекрутера (регэксп + LLM-fallback),
если контакт есть — генерируем аутрич, подтверждаем, шлём через Telethon;
если нет — помечаем no_contact (команда /no_contact выводит список).
Защита: жёсткий дневной лимит, паузы в минуты, стоп на FloodWait.
"""
from __future__ import annotations

from core.context import AppContext


async def setup(ctx: AppContext) -> None:
    ctx.log.info("[part_tg_outreach] заглушка — ещё не реализовано")
