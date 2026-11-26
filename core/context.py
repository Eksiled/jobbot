"""Общий контекст, который main.py собирает и передаёт всем частям.

Каждая часть реализует `async def setup(ctx: AppContext) -> None` и в нём
регистрирует свои задачи в ctx.scheduler и/или хендлеры в ctx.notifier.dp.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from core.config import App
from core.db import DB
from core.notify import Notifier
from core.text_gen import TextGen


@dataclass
class AppContext:
    app: App
    db: DB
    notifier: Notifier
    textgen: TextGen | None   # None, если не задан ANTHROPIC_API_KEY
    scheduler: AsyncIOScheduler
    log: logging.Logger
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    tg_client: Any = None     # Telethon-клиент (Часть 1/3); ставит part_tg_monitor
    # Управление мониторингом из бота (/stop /resume): ставит part_tg_monitor
    tg_pause: Any = None      # callable: снять обработчик (стоп парсинга)
    tg_resume: Any = None     # callable: вернуть обработчик (возобновить)
    tg_add_channel: Any = None  # async callable(username): подписка + горячее добавление
    tg_remove_channel: Any = None  # async callable(username): отписка + убрать из пула (пруннинг)
    tg_cleanup_channel: Any = None
    tg_onboard_join: Any = None
    tg_cleanup_task: Any = None
    tg_onboard_lock: Any = None
    tg_dialogs_cache: Any = None
    tg_dialogs_cached_at: float = 0.0
    tg_onboard_listen: Any = None
    tg_unlisten_channel: Any = None
    tg_unsubscribe_checked_at: float | None = None
    tg_backfill: Any = None     # async callable(): переподключить + досмотреть окно tg_monitor.backfill_max_hours (/resume)
    tg_health: Any = None       # состояние проверки связи и пульса TG
    do_stop: Any = None         # async callable(): логика /stop (для команды и панели-кнопки)
    do_resume: Any = None       # async callable(): логика /resume
    monitoring_active: bool = True
    # Кооперативная остановка HH-прогона из /stop (part_hh проверяет между вакансиями)
    hh_running: bool = False
    # ID вакансии -> карточка из поиска HH, не обработанная из-за лимита батча; только в памяти, #279.
    hh_pending: dict = field(default_factory=dict)
    # URL поиска, для которого собраны карточки очереди, #279.
    hh_pending_key: str = ""
    resume_ids: dict[str, str] = field(default_factory=dict)
    hh_resume_ids_resolved: bool = False
    hh_resume_ids_attempts: int = 0
    hh_stop_requested: bool = False
    # Кооперативная остановка просмотра отложенных (/отложенные) — отдельно от прогона
    hh_deferred_active: bool = False
    # До этого момента (time.monotonic) авто-подписки на паузе — бэкофф по FloodWait Telegram
    tg_flood_until: float = 0.0
    # Единый гейт резолвов Telegram (core/resolve_gate.gate_of создаёт лениво)
    tg_resolve_gate: Any = None
    # Long-running loops are named, tracked and restarted after uncaught failures.
    background_tasks: dict[str, Any] = field(default_factory=dict)
    background_status: dict[str, dict[str, Any]] = field(default_factory=dict)
    # main sets readiness from profiles; False defers part loops/jobs until the first complete profile.
    background_ready: bool = True
    background_deferred: dict[str, Any] = field(default_factory=dict)
    background_retry_tasks: set[Any] = field(default_factory=set)
    profiles_ready_cached: bool | None = None
    # Скоринг v2 в тени: True только после успешной проверки конфигурации на старте
    # (core/scoring_v2_shadow_io.init_scoring_v2). Читать через getattr(ctx, ..., False).
    scoring_v2_enabled: bool = False
    scoring_v2_disabled_profiles: frozenset[str] = frozenset()
    # Last invalid details per profile, used to detect changes for alerts.
    scoring_v2_invalid_profiles: dict[str, tuple[str, ...]] = field(default_factory=dict)
