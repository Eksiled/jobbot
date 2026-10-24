"""Точка входа: собирает контекст, регистрирует части, запускает планировщик
и поллинг Telegram-бота.

Запуск:  python main.py
Останов: Ctrl+C
"""
from __future__ import annotations

import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from core.config import load_app
from core.context import AppContext
from core.db import DB
from core.diagnostics import setup as diagnostics_setup
from core.logging_setup import setup_logging
from core.metrics import setup as metrics_setup, snapshot_today
from core.notify import Notifier
from core.settings_menu import setup as settings_setup
from core.text_gen import TextGen

# части
from part_hh import setup as hh_setup
from part_linkedin import setup as linkedin_setup
from part_tg_monitor import setup as tg_monitor_setup
from part_tg_outreach import setup as tg_outreach_setup

PARTS = [
    ("part_tg_monitor", tg_monitor_setup),
    ("part_hh", hh_setup),
    ("part_tg_outreach", tg_outreach_setup),
    ("part_linkedin", linkedin_setup),
]


async def main() -> None:
    log = setup_logging()
    app = load_app()

    # Для старта бота критичны только TG-секреты (без них бот не поднять).
    missing = [n for n, v in (
        ("TG_BOT_TOKEN", app.settings.tg_bot_token),
        ("OWNER_TG_ID", app.settings.owner_tg_id),
    ) if not v]
    if missing:
        log.error("Не заданы TG-секреты в .env: %s", ", ".join(missing))
        log.error("Скопируй .env.example -> .env и заполни. Останов.")
        return
    db = DB(app.db_path)
    db.log("core", "startup", result="ok")

    notifier = Notifier(app.settings.tg_bot_token, app.settings.owner_tg_id)

    # Провайдер генерации/фильтра: ollama (локально) или anthropic (облако).
    m = app.cfg.models
    textgen = None
    try:
        if m.provider == "ollama":
            textgen = TextGen(provider="ollama", generation_model=m.generation,
                              relevance_model=m.relevance, ollama_host=m.ollama_host,
                              db=db)
            log.info("LLM: ollama (%s), фильтр релевантности включён", m.relevance)
        elif m.provider in ("gemini", "deepseek") and (
                app.settings.gemini_api_key if m.provider == "gemini"
                else app.settings.deepseek_api_key):
            key = (app.settings.gemini_api_key if m.provider == "gemini"
                   else app.settings.deepseek_api_key)
            fb = None
            try:  # локальный фолбэк на случай сбоя/лимита облака
                fb = TextGen(provider="ollama", generation_model="qwen2.5:7b",
                             relevance_model="qwen2.5:7b", ollama_host=m.ollama_host,
                             db=db)
            except Exception:
                fb = None
            textgen = TextGen(provider=m.provider, generation_model=m.generation,
                              relevance_model=m.relevance, api_key=key, db=db, fallback=fb)
            log.info("LLM: %s (%s) + фолбэк ollama(qwen2.5:7b): %s",
                     m.provider, m.relevance, "да" if fb else "нет")
        elif m.provider == "anthropic" and app.settings.anthropic_api_key:
            textgen = TextGen(provider="anthropic", generation_model=m.generation,
                              relevance_model=m.relevance,
                              api_key=app.settings.anthropic_api_key, db=db)
            log.info("LLM: anthropic (%s)", m.relevance)
        else:
            log.warning("LLM недоступна (provider=%s, ключ=%s) — только ключевые слова",
                        m.provider, bool(app.settings.anthropic_api_key))
    except Exception:
        log.exception("Не удалось инициализировать LLM — фильтр по ключевым словам")
    scheduler = AsyncIOScheduler(timezone=app.cfg.general.timezone)
    ctx = AppContext(app=app, db=db, notifier=notifier, textgen=textgen,
                     scheduler=scheduler, log=log)

    # Глобальный перехват необработанных исключений asyncio-задач: проглоченные
    # в create_task крэши (класс B — «тихий сбой», баг B11) больше не теряются —
    # пишутся в лог И прилетают в Telegram (рейт-лимит 30 мин на тип, без спама).
    _alert_last: dict[str, float] = {}

    def _async_exc_handler(loop, context):
        import time as _t
        exc = context.get("exception")
        where = context.get("message") or "asyncio"
        log.error("НЕПЕРЕХВАЧЕННОЕ asyncio-исключение (%s): %r", where, exc,
                  exc_info=exc if exc else None)
        if exc is None:
            return
        key = type(exc).__name__
        now = _t.monotonic()
        if now - _alert_last.get(key, 0.0) < 1800:
            return
        _alert_last[key] = now
        short = str(exc)[:200] or key
        try:
            asyncio.create_task(notifier.send(
                f"⚠️ Внутренняя ошибка ({key}): {short}. Подробности в логе."))
        except Exception:
            pass

    asyncio.get_running_loop().set_exception_handler(_async_exc_handler)

    await diagnostics_setup(ctx)
    await settings_setup(ctx)
    await metrics_setup(ctx)
    for name, setup_fn in PARTS:
        try:
            await setup_fn(ctx)
        except Exception:
            log.exception("Ошибка регистрации части %s", name)

    # Прогрев LLM: грузим модель в память сразу (не ждём первой вакансии) и
    # держим тёплой периодически — чтобы не было холодного старта/таймаутов.
    if textgen is not None and app.cfg.models.provider == "ollama":
        async def _warmup(initial: bool = False) -> None:
            if not initial and not ctx.monitoring_active:
                return   # после /stop модель держать выгруженной
            err = await asyncio.to_thread(textgen.warmup)
            if err:
                log.warning("Прогрев LLM не удался: %s "
                            "(модель скачана? `ollama list`)", err)
            elif initial:
                log.info("LLM прогрета — модель в памяти, фильтр готов.")
        asyncio.create_task(_warmup(initial=True))
        scheduler.add_job(_warmup, "interval", minutes=25, id="llm_keepwarm")

    # Ежедневный снапшот метрик (durable-тренд по дням + тег версии).
    async def _metrics_snapshot() -> None:
        try:
            snapshot_today(ctx)
        except Exception:
            log.exception("Снапшот метрик не удался")
    scheduler.add_job(_metrics_snapshot, "interval", minutes=60, id="metrics_snapshot")
    asyncio.create_task(_metrics_snapshot())

    scheduler.start()
    log.info("Jobbot запущен. Останов — Ctrl+C.")

    # Нативное меню команд Telegram (кнопка «Menu» + автодополнение по «/»).
    try:
        from aiogram.types import BotCommand
        # Нативное меню — одна точка входа: кнопка «Menu» -> /panel -> все действия кнопками.
        # Остальные команды остаются рабочими (их можно набрать) и видны в панели «❓ Команды».
        await notifier.bot.set_my_commands([
            BotCommand(command="panel", description="🎛 Панель управления (все кнопки)"),
        ])
    except Exception:
        log.exception("Не удалось выставить меню команд (set_my_commands)")

    try:
        await notifier.send("🤖 Jobbot запущен.")
    except Exception:
        log.exception("Не удалось отправить стартовое уведомление")

    try:
        await notifier.start_polling()  # блокирует до останова
    finally:
        scheduler.shutdown(wait=False)
        if ctx.tg_client is not None:
            try:
                await ctx.tg_client.disconnect()
            except Exception:
                pass
        db.log("core", "shutdown", result="ok")
        await notifier.close()
        db.close()
        logging.getLogger("jobbot").info("Остановлено.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
