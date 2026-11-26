"""Точка входа: собирает контекст, регистрирует части, запускает планировщик
и поллинг Telegram-бота.

Запуск:  python main.py
Останов: Ctrl+C
"""
from __future__ import annotations

import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from core.anomaly_job import check_anomalies
from core.background import refresh_profiles_ready
from core.catalog_autoload import autoload_catalog, stop_autoload
from core.config import load_app
from core.context import AppContext
from core.daily_summary import setup as daily_summary_setup
from core.db import DB
from core.diagnostics import setup as diagnostics_setup
from core.logging_setup import setup_logging
from core.metrics import setup as metrics_setup
from core.metrics import snapshot_today
from core.notify import Notifier, onboard_gate_keyboard
from core.onboard_gate import GATE_TEXT
from core.scoring_v2_shadow_io import setup as scoring_v2_setup
from core.settings_menu import setup as settings_setup
from core.text_gen import build_textgen

# части
from part_ats import setup as ats_setup
from part_habr import setup as habr_setup
from part_hh import setup as hh_setup
from part_linkedin import setup as linkedin_setup
from part_onboard import setup as onboard_setup
from part_tg_monitor import setup as tg_monitor_setup
from part_tg_outreach import setup as tg_outreach_setup

PARTS = [
    ("part_onboard", onboard_setup),
    ("part_tg_monitor", tg_monitor_setup),
    ("part_hh", hh_setup),
    ("part_habr", habr_setup),
    ("part_tg_outreach", tg_outreach_setup),
    ("part_linkedin", linkedin_setup),
    ("part_ats", ats_setup),
]


def _build_scheduler(timezone: str) -> AsyncIOScheduler:
    return AsyncIOScheduler(
        timezone=timezone,
        job_defaults={"misfire_grace_time": 60, "coalesce": True},
    )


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

    # Провайдер генерации/фильтра: фабрика по config.models + секретам (deepseek боевой
    # + ollama-фолбэк; поддержаны gemini/anthropic). None -> только keyword-фильтр.
    textgen = build_textgen(app.cfg.models, app.settings, db=db, log=log,
                            profiles=[app.profile, *app.profiles.values()],
                            country_names_ru=app.cfg.onboard_form.country_names_ru,
                            country_groups=app.cfg.scoring_v2.country_groups)
    scheduler = _build_scheduler(app.cfg.general.timezone)
    ctx = AppContext(app=app, db=db, notifier=notifier, textgen=textgen,
                     scheduler=scheduler, log=log)
    ctx.background_ready = refresh_profiles_ready(ctx)
    notifier.install_onboard_gate(lambda: bool(ctx.profiles_ready_cached))
    from core.flood import restore_flood_backoff
    restore_flood_backoff(ctx)
    from core.health import track_scheduler
    track_scheduler(ctx)

    recovered = db.recover_interrupted_outbound()
    if recovered["hh"] or recovered["tg"]:
        message = ("⚠️ После предыдущего завершения остались отклики с неоднозначным исходом. "
                   f"HH: {recovered['hh']}, TG: {recovered['tg']}. "
                   "Автоматически не повторяю — проверь отправленные отклики вручную.")
        log.warning("[recovery] ambiguous outbound marked for manual check: %s", recovered)
        await notifier.send(message)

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

    from core.balance import check_balance
    from core.balance import setup as balance_setup
    balance_setup(ctx)
    asyncio.create_task(check_balance(ctx))

    await diagnostics_setup(ctx)
    await settings_setup(ctx)
    await metrics_setup(ctx)
    try:
        await scoring_v2_setup(ctx)
    except Exception:
        log.exception("Ошибка инициализации скоринга v2 (v2 выключен, v1 работает)")
    try:
        await daily_summary_setup(ctx)
    except Exception:
        log.exception("Ошибка регистрации ежедневной сводки")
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
    scheduler.add_job(check_anomalies, "cron", hour=23, minute=55, args=[ctx], id="funnel_anomalies")
    asyncio.create_task(_metrics_snapshot())

    scheduler.start()
    log.info("Jobbot запущен. Останов — Ctrl+C.")

    # Нативное меню команд Telegram (кнопка «Menu» + автодополнение по «/»).
    try:
        from aiogram.types import BotCommand
        # Остальные команды доступны через панель «❓ Команды» и вручную.
        await notifier.bot.set_my_commands([
            BotCommand(command="panel", description="🎛 Панель управления (все кнопки)"),
        ])
    except Exception:
        log.exception("Не удалось выставить меню команд (set_my_commands)")

    try:
        await notifier.send("🤖 Jobbot запущен.")
    except Exception:
        log.exception("Не удалось отправить стартовое уведомление")

    if not ctx.background_ready:
        try:
            await notifier.send(GATE_TEXT, reply_markup=onboard_gate_keyboard())
        except Exception:
            log.exception("Не удалось отправить предупреждение об отсутствии профиля")

    catalog_task = None
    try:
        catalog_task = asyncio.create_task(autoload_catalog(ctx))
        await notifier.start_polling()  # блокирует до останова
    finally:
        scheduler.shutdown(wait=False)
        await stop_autoload(catalog_task)
        from core.background import stop_background_loops
        await stop_background_loops(ctx)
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
