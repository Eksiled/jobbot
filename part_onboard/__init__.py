"""Загрузка CV и подтверждение предложенных настроек в Telegram."""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

import yaml
from aiogram import F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.config import CONFIG_DIR
from core.onboard import onboard

_awaiting: set[int] = set()
_pending: dict[int, dict] = {}
_generation: dict[int, int] = {}
_MAX_SIZE = 5 * 1024 * 1024
_LOG = logging.getLogger(__name__)


def apply_onboard(result: dict, out_dir=CONFIG_DIR) -> list[Path]:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    paths = [Path(out_dir) / "profile.local.yaml", Path(out_dir) / "config.local.yaml"]
    for path, content in zip(paths, (result["profile"], result["config"]), strict=False):
        with path.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(content, fh, allow_unicode=True, sort_keys=False)
    return paths


def summary_text(result: dict) -> str:
    profile = result.get("profile") or {}
    config = result.get("config") or {}
    keywords = ((config.get("tg_monitor") or {}).get("filter") or {}).get("keywords") or []
    def items(values):
        return ", ".join(str(value) for value in (values or [])) or "—"
    lines = ["📋 Предложенные настройки", f"Целевая сфера: {profile.get('target_sphere') or '—'}",
             f"Целевые роли: {items(profile.get('target_roles'))}",
             f"Целевые домены: {items(profile.get('target_domains'))}",
             f"Ключевые слова: {items(keywords[:12])}", "HH — роли-кандидаты:"]
    for group in result.get("hh_roles") or []:
        candidates = group.get("candidates") or []
        lines.append(f"{group.get('query') or '—'}: " +
                     (", ".join(f"{role.get('name', '—')} (ID: {role.get('id', '—')})"
                                for role in candidates) or "—"))
    if not result.get("hh_roles"):
        lines.append("—")
    return "\n".join(lines)


def _keyboard(force=False):
    action = ("⚠️ Да, перезаписать", "onb:apply_force") if force else ("✅ Применить", "onb:apply")
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=action[0], callback_data=action[1]),
        InlineKeyboardButton(text="✖ Отмена", callback_data="onb:cancel"),
    ]])


async def setup(ctx) -> None:
    dp, owner, bot, textgen = ctx.notifier.dp, ctx.notifier.owner_id, ctx.notifier.bot, ctx.textgen
    app = ctx.app

    def reset():
        _generation[owner] = _generation.get(owner, 0) + 1
        _awaiting.discard(owner)
        _pending.pop(owner, None)

    async def start(message):
        reset()
        _awaiting.add(owner)
        await message.answer("Пришли файл резюме (.docx/.pdf/.txt/.md) ОДНИМ сообщением.\n/onboard_cancel — отмена.")

    async def cancel(message):
        reset()
        await message.answer("Онбординг отменён.")

    async def on_document(message):
        if owner not in _awaiting:
            return
        document = message.document
        suffix = Path(document.file_name or "").suffix.lower()
        if suffix not in {".docx", ".pdf", ".txt", ".md"}:
            await message.answer("Нужен файл .docx/.pdf/.txt/.md")
            return
        if document.file_size is None or document.file_size > _MAX_SIZE:
            await message.answer("Размер файла неизвестен или превышает 5 МБ. Пришли файл меньшего размера.")
            return
        _awaiting.discard(owner)
        generation = _generation.get(owner, 0)
        await message.answer("⏳ Читаю CV…")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ("cv" + suffix)
                await bot.download(document, destination=path)
                if path.stat().st_size > _MAX_SIZE:
                    raise ValueError("файл превышает 5 МБ")
                result = await asyncio.to_thread(onboard, path, CONFIG_DIR, textgen)
        except Exception as exc:
            _LOG.warning("Не удалось обработать CV: %s", exc, exc_info=True)
            if _generation.get(owner, 0) == generation:
                await message.answer(f"Не удалось обработать CV: {str(exc)[:200] or type(exc).__name__}")
            return
        if _generation.get(owner, 0) != generation:
            return
        _pending[owner] = result
        await message.answer(summary_text(result), reply_markup=_keyboard())

    async def on_apply(cb):
        data = _pending.get(owner)
        if data is None:
            await cb.answer("Нет данных онбординга, начни /onboard", show_alert=True)
            return
        if cb.data == "onb:apply_force" and not data.get("_overwrite_confirmed"):
            await cb.answer("Сначала подтверди применение", show_alert=True)
            return
        # Переопределение существующего сетапа: локальные файлы ЛИБО активные resumes (у владельца
        # сетап в config.yaml через resumes — profile.local.yaml его перекроет, см. Фазу 2/1).
        would_override = ((CONFIG_DIR / "profile.local.yaml").exists()
                          or (CONFIG_DIR / "config.local.yaml").exists()
                          or bool(getattr(app.cfg, "resumes", None)))
        if would_override and cb.data != "onb:apply_force":
            data["_overwrite_confirmed"] = True
            await cb.message.edit_text(
                "⚠️ Применение создаст/перезапишет config/profile.local.yaml и config/config.local.yaml — они "
                "ПЕРЕОПРЕДЕЛЯТ текущий профиль (в т.ч. активные resumes). Точно применить?",
                reply_markup=_keyboard(True))
            await cb.answer()
            return
        try:
            apply_onboard(data, CONFIG_DIR)
        except Exception:
            _LOG.exception("Не удалось применить настройки онбординга")
            await cb.answer("Не удалось сохранить настройки; проверь лог.", show_alert=True)
            return
        _pending.pop(owner, None)
        await cb.message.edit_text("✅ Применено: config/profile.local.yaml / config/config.local.yaml. Перезапусти бота "
                                   "(stop_bot.bat → start_bot.bat), чтобы загрузить новый профиль. "
                                   "HH professional_role задай командой /addrole (кандидаты выше).")
        await cb.answer()

    async def on_cancel(cb):
        reset()
        await cb.message.edit_text("Онбординг отменён.")
        await cb.answer()

    dp.message.register(start, Command("onboard"), F.from_user.id == owner)
    dp.message.register(cancel, Command("onboard_cancel"), F.from_user.id == owner)
    dp.message.register(on_document, F.document, F.from_user.id == owner)
    dp.callback_query.register(on_apply, F.data.in_({"onb:apply", "onb:apply_force"}), F.from_user.id == owner)
    dp.callback_query.register(on_cancel, F.data == "onb:cancel", F.from_user.id == owner)
