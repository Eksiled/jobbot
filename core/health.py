"""On-demand local diagnostics. No username resolves, joins or outbound probes."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from core.background import mark_progress
from core.timeutils import local_day_bounds_utc, tz_of

_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s")
_ERROR = re.compile(r"\b(FloodWaitError|PeerFloodError|UserRestrictedError|UserBannedInChannelError|"
                    r"UserDeactivatedBanError|ChannelsTooMuchError|ChannelPrivateError|"
                    r"ChatWriteForbiddenError|ChatForwardsRestrictedError|AuthKeyUnregisteredError|"
                    r"SessionRevokedError)\b")
_FLOOD = re.compile(r"\bFloodWait\s+(\d+)s\b")


def parse_restrictions(text: str) -> list[dict]:
    """Extract only observed error classes, never entire exception/user message text."""
    events = []
    stamp = None
    target = None
    for line in text.splitlines():
        match = _STAMP.match(line)
        if match:
            try:
                stamp = datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S").astimezone(UTC)
            except ValueError:
                stamp = None
                continue
            channel = re.search(r"(?:@|'|скрининг\s+|similar_from\s+)([A-Za-z][A-Za-z0-9_]{3,31})", line)
            target = channel[1] if channel else None
        if stamp is None:
            continue
        flood = _FLOOD.search(line) if match else None
        error = _ERROR.search(line) if match or line.startswith("telethon.errors.") else None
        if flood or error:
            item = {"at": stamp, "kind": "FloodWait" if flood else error[1],
                    "seconds": int(flood[1]) if flood else None, "target": target}
            if not events or item != events[-1]:
                events.append(item)
    return events


def read_recent_logs(root: Path) -> str:
    chunks = []
    # Bounded I/O, including rotations. A missing log is not proof of no restrictions.
    for name in ("jobbot.log.3", "jobbot.log.2", "jobbot.log.1", "jobbot.log"):
        path = root / "data" / name
        if not path.exists():
            continue
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - 1_000_000))
            if size > 1_000_000:
                stream.readline()
            chunks.append(stream.read().decode("utf-8", errors="replace"))
    return "\n".join(chunks)


def track_scheduler(ctx) -> None:
    from apscheduler.events import (
        EVENT_JOB_ERROR,
        EVENT_JOB_EXECUTED,
        EVENT_JOB_MAX_INSTANCES,
        EVENT_JOB_MISSED,
        EVENT_JOB_SUBMITTED,
    )

    def event_received(event):
        phase = {EVENT_JOB_SUBMITTED: "выполняется", EVENT_JOB_EXECUTED: "завершено",
                 EVENT_JOB_ERROR: "ошибка", EVENT_JOB_MISSED: "пропущен запуск",
                 EVENT_JOB_MAX_INSTANCES: "предыдущий запуск ещё выполняется"}[event.code]
        error = getattr(event, "exception", None)
        mark_progress(ctx, "scheduler:" + event.job_id, phase,
                      error=type(error).__name__ if error else None)

    ctx.scheduler.add_listener(event_received, EVENT_JOB_SUBMITTED | EVENT_JOB_EXECUTED |
                               EVENT_JOB_ERROR | EVENT_JOB_MISSED | EVENT_JOB_MAX_INSTANCES)


def _age(now: float, stamp: float | None) -> str:
    return "нет данных" if stamp is None else f"{max(0, int(now - stamp))} с назад"


def health_text(ctx, log_text: str, *, now: datetime | None = None,
                monotonic: float | None = None, log_error: bool = False) -> str:
    now = now or datetime.now(UTC)
    mono = time.monotonic() if monotonic is None else monotonic
    cfg = ctx.app.cfg
    tz = tz_of(cfg)
    since, until, day = local_day_bounds_utc(cfg)
    stats = ctx.db.discovery_health_counts(since, until)
    connected = ctx.tg_client is not None and ctx.tg_client.is_connected()
    lines = [f"🩺 Диагностика {now.astimezone(tz):%d.%m %H:%M:%S} ({cfg.general.timezone})",
             f"Telegram: {'соединение установлено' if connected else 'нет соединения'}; "
             f"мониторинг {'включён' if ctx.monitoring_active else 'на паузе'}",
             f"HH: {'занят прогоном/подтверждением' if ctx.hh_running else 'свободен'}",
             "\nФоновые циклы:"]
    for name in ("discovery", "hh_screen", "hh_nanny"):
        task = ctx.background_tasks.get(name)
        status = ctx.background_status.get(name, {})
        state = (("ждёт профиль" if status.get("state") == "ждёт профиль" else "не зарегистрирован")
                 if task is None else "отменён" if task.cancelled()
                 else "завершился" if task.done() else status.get("state", "жив"))
        next_run = status.get("next_run")
        timing = ""
        if next_run is not None:
            timing = (f"; следующий шаг через {max(0, int(next_run - mono))} с" if next_run >= mono
                      else f"; шаг просрочен на {int(mono - next_run)} с")
        lines.append(f"• {name}: {state}; {status.get('phase', 'фаза неизвестна')}; "
                     f"прогресс {_age(mono, status.get('last_progress'))}{timing}; "
                     f"рестартов {status.get('restarts', 0)}")
        if status.get("last_error"):
            lines.append(f"  Последняя ошибка: {status['last_error']}")
    backfill = ctx.background_status.get("tg_backfill", {})
    lines.append(f"• TG-догон: {backfill.get('phase', 'нет данных')}; "
                 f"прогресс {_age(mono, backfill.get('last_progress'))}")
    lines.append(f"\nПланировщик: {'работает' if ctx.scheduler.running else 'не запущен'}")
    for job in ctx.scheduler.get_jobs():
        status = ctx.background_status.get("scheduler:" + job.id, {})
        next_time = getattr(job, "next_run_time", None)
        when = next_time.astimezone(tz).strftime("%d.%m %H:%M:%S") if next_time else "на паузе"
        lines.append(f"• {job.id}: {status.get('phase', 'нет данных о запуске')}; "
                     f"следующий {when}; прогресс {_age(mono, status.get('last_progress'))}")
        if status.get("last_error"):
            lines.append(f"  Последняя ошибка: {status['last_error']}")
    hh_access = ctx.background_status.get("hh_access", {})
    if hh_access:
        lines.append(f"HH, последняя проверка: {hh_access['phase']}; "
                     f"{_age(mono, hh_access.get('last_progress'))}")
    lines += [f"\nDiscovery за {day}:",
              f"Авто: {'вкл' if cfg.discovery.auto_enabled else 'выкл'}; тик {cfg.discovery.auto_interval_min} мин",
              f"Кандидаты: +{stats['new']}; с датой проверки сегодня: {stats['screened']}",
              f"Бюджет скрининга: {stats['resolves']}/{cfg.discovery.screen_resolve_daily_cap}",
              f"Очередь: {stats['queued']}; готовы к авто: {stats['ready']}; ревью: {stats['review']}",
              f"В прослушку: авто {stats['auto_added']}, вручную {stats['manual_added']} (не число новых подписок)"]
    if stats['resolves'] >= cfg.discovery.screen_resolve_daily_cap:
        lines.append("Бюджет скрининга сбросится в 00:00. Этот лимит не ограничивает сбор кандидатов и чтение каналов.")
    events = parse_restrictions(log_text)
    flood_left = max(0, getattr(ctx, "tg_flood_until", 0) - mono)
    for event in events:
        if event["seconds"] is not None:
            flood_left = max(flood_left, (event["at"] + timedelta(seconds=event["seconds"] + 30) - now).total_seconds())
    lines.append("\nОграничения:")
    lines.append(f"FloodWait: ожидание ещё {int(flood_left)} с" if flood_left > 0
                 else "Активного FloodWait по сохранённым данным и журналу не найдено.")
    recent = [e for e in events if e["at"] >= now - timedelta(hours=24)]
    for event in recent[-5:]:
        target = f" @{event['target']}" if event['target'] else " (канал не указан)"
        lines.append(f"• {event['at'].astimezone(tz):%d.%m %H:%M} {event['kind']}{target}")
    if not recent:
        lines.append("За последние 24 ч распознанных ограничений в доступном журнале нет.")
        floods = [e for e in events if e['kind'].startswith('FloodWait')]
        if floods:
            lines.append(f"Последний записанный FloodWait: {floods[-1]['at'].astimezone(tz):%d.%m %H:%M}.")
    if log_error or not log_text:
        lines.append("⚠️ Журнал недоступен/пуст: проверка ограничений неполная.")
    lines.append("Это наблюдения, не проверка аккаунта у Telegram: скрытые рестрикты не исключены. "
                 "Защита пересылки/закрытый канал ≠ бан аккаунта. Сетевых проб и резолвов не выполнял.")
    return "\n".join(lines)


async def health_report(ctx) -> str:
    from core.config import PROJECT_ROOT
    try:
        logs = await asyncio.to_thread(read_recent_logs, PROJECT_ROOT)
    except OSError:
        ctx.log.warning("[health] журнал недоступен")
        return health_text(ctx, "", log_error=True)
    return health_text(ctx, logs)
