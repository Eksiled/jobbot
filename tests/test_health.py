import asyncio
import logging
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from core.background import mark_progress
from core.config import Config
from core.db import DB
from core.health import health_text, parse_restrictions, read_recent_logs, track_scheduler
from core.timeutils import local_day_bounds_utc


def _ctx(db):
    task = MagicMock()
    task.done.return_value = False
    task.cancelled.return_value = False
    client = MagicMock()
    client.is_connected.return_value = True
    return SimpleNamespace(
        app=SimpleNamespace(cfg=Config()), db=db, tg_client=client,
        monitoring_active=True, hh_running=False, tg_flood_until=0,
        background_tasks={"discovery": task},
        background_status={"discovery": {"state": "running", "phase": "бюджет исчерпан",
                                         "last_progress": 100, "next_run": 500, "restarts": 0}},
        scheduler=SimpleNamespace(running=True, get_jobs=lambda: []))


def test_report_distinguishes_budget_from_flood_and_does_not_probe(tmp_path):
    db = DB(tmp_path / "test.sqlite")
    try:
        ctx = _ctx(db)
        for n in range(20):
            db.reserve_discovery_screen_resolve(local_day_bounds_utc(ctx.app.cfg)[0], 20, str(n))
        text = health_text(ctx, "ordinary log", monotonic=200)
        assert "20/20" in text and "сбросится в 00:00" in text
        assert "Активного FloodWait" in text and "не найдено" in text
        assert "100 с назад" in text and "через 300 с" in text
        assert "hh_nanny: не зарегистрирован" in text
        ctx.tg_client.get_entity.assert_not_called()
        ctx.tg_client.get_me.assert_not_called()
        ctx.tg_client.assert_not_called()
        assert len(text) < 4096
    finally:
        db.close()


def test_dead_task_is_not_reported_running_and_missing_log_is_not_clean(tmp_path):
    db = DB(tmp_path / "test.sqlite")
    try:
        ctx = _ctx(db)
        ctx.background_tasks["discovery"].done.return_value = True
        ctx.tg_flood_until = 800
        text = health_text(ctx, "", monotonic=200, log_error=True)
        assert "discovery: завершился" in text
        assert "ожидание ещё 600 с" in text
        assert "проверка ограничений неполная" in text
    finally:
        db.close()


def test_parser_reports_protected_forward_as_specific_error_and_ignores_code():
    text = ("2026-10-28 10:00:00 WARNING jobbot: резолв 'testchannel' FloodWait 123s\n"
            "2026-10-28 10:01:00 ERROR jobbot: forward failed\n"
            "telethon.errors.rpcerrorlist.ChatForwardsRestrictedError: protected chat\n"
            '    if name == "UserRestrictedError":\n')
    events = parse_restrictions(text)
    assert len(events) == 2
    assert events[0]["target"] == "testchannel"
    assert events[0]["seconds"] == 123
    assert events[1]["kind"] == "ChatForwardsRestrictedError"
    assert events[1]["target"] is None


def test_malformed_log_timestamp_does_not_break_diagnostics():
    events = parse_restrictions("2026-99-99 99:99:99 WARNING jobbot: FloodWait 100s\n"
                                "2026-10-29 03:00:00 WARNING jobbot: FloodWait 30s")
    assert len(events) == 1 and events[0]["seconds"] == 30


def test_legacy_log_flood_is_visible_even_after_runtime_restart(tmp_path):
    db = DB(tmp_path / "test.sqlite")
    try:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        text = health_text(_ctx(db), f"{stamp} WARNING jobbot: FloodWait 600s")
        assert "FloodWait: ожидание ещё" in text
    finally:
        db.close()


def test_log_read_is_bounded_and_includes_rotation(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "jobbot.log.1").write_text("older\n", encoding="utf-8")
    (data / "jobbot.log").write_text("x" * 1_100_000 + "\nlatest\n", encoding="utf-8")
    text = read_recent_logs(tmp_path)
    assert "older" in text and "latest" in text
    assert len(text) < 1_000_100


def test_scheduler_events_and_real_progress_are_tracked():
    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_SUBMITTED
    scheduler = MagicMock()
    ctx = SimpleNamespace(scheduler=scheduler, background_status={})
    track_scheduler(ctx)
    listener = scheduler.add_listener.call_args.args[0]
    listener(SimpleNamespace(code=EVENT_JOB_SUBMITTED, job_id="tg_health"))
    assert ctx.background_status["scheduler:tg_health"]["phase"] == "выполняется"
    listener(SimpleNamespace(code=EVENT_JOB_ERROR, job_id="tg_health", exception=RuntimeError("private")))
    assert ctx.background_status["scheduler:tg_health"]["last_error"] == "RuntimeError"
    mark_progress(ctx, "discovery", "сбор", delay=300)
    assert ctx.background_status["discovery"]["next_run"] > time.monotonic()


def test_health_command_is_registered_and_calls_report(monkeypatch):
    import core.health as health
    from core.diagnostics import setup
    report = AsyncMock(return_value="local health report")
    monkeypatch.setattr(health, "health_report", report)
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=MagicMock(), owner_id=1, send=AsyncMock()),
                          log=logging.getLogger("test"))
    asyncio.run(setup(ctx))
    handler = next(call.args[0] for call in ctx.notifier.dp.message.register.call_args_list
                   if call.args[0].__name__ == "on_health")
    asyncio.run(handler(MagicMock()))
    report.assert_awaited_once_with(ctx)
    ctx.notifier.send.assert_awaited_once_with("local health report")


def test_daily_discovery_stats_are_bounded_and_not_new_subscriptions(tmp_path):
    db = DB(tmp_path / "test.sqlite")
    try:
        db.add_candidate("channel", "similar")
        db.update_candidate("channel", status="screened", tier="auto")
        db.log("discovery", "auto_add", target="old_subscription", result="ok")
        db.log("discovery", "add_channel", target="manual", result="ok")
        stats = db.discovery_health_counts("2000", "2100")
        assert stats["auto_added"] == 1 and stats["manual_added"] == 1
        assert stats["new"] == 1 and stats["ready"] == 1
        assert db.discovery_health_counts("1900", "1950")["auto_added"] == 0
    finally:
        db.close()


def test_status_command_accepts_progress_only_records(tmp_path):
    from core.diagnostics import _status_text
    db = DB(tmp_path / "test.sqlite")
    try:
        ctx = _ctx(db)
        ctx.textgen = None
        ctx.app.config_file_channels = set(ctx.app.cfg.tg_monitor.channels)
        ctx.background_status["tg_backfill"] = {"phase": "проход закончен"}
        ctx.background_status["scheduler:tg_health"] = {"phase": "завершено"}
        ctx.background_status["discovery"] = {"state": "running"}
        ctx.background_status["hh_access"] = {"state": "ошибка"}
        text = _status_text(ctx)
        assert "✓ discovery" in text and "✓ tg_health" in text
        assert "✓ tg_backfill" in text
        assert "   ⚠️ hh_access: ошибка" in text
    finally:
        db.close()


def test_status_shows_onboarding_and_deferred_tasks(tmp_path):
    from test_onboard_gate import complete_profile

    from core.config import Profile
    from core.diagnostics import _status_text
    from core.onboard_gate import DRAFT_KV_KEY
    db = DB(tmp_path / "status.sqlite")
    try:
        ctx = _ctx(db)
        ctx.textgen = None
        ctx.app.profile = Profile()
        ctx.app.profiles = {}
        ctx.app.config_file_channels = set()
        ctx.background_status["deferred"] = {"state": "ждёт профиль"}
        text = _status_text(ctx)
        assert "Профиль не настроен" in text and "⏸ фон ждёт первого профиля: 1" in text
        assert "⚠️ deferred" not in text
        db.set_meta(DRAFT_KV_KEY, "draft")
        assert "Анкета профиля не закончена" in _status_text(ctx)
        ctx.app.profile = complete_profile()
        from core.background import refresh_profiles_ready
        refresh_profiles_ready(ctx)
        assert "Анкета профиля не закончена" not in _status_text(ctx)
    finally:
        db.close()


def test_health_shows_deferred_loop(tmp_path):
    db = DB(tmp_path / "health-waiting.sqlite")
    try:
        ctx = _ctx(db)
        ctx.background_status["hh_nanny"] = {"state": "ждёт профиль"}
        assert "hh_nanny: ждёт профиль" in health_text(ctx, "", monotonic=200)
    finally:
        db.close()


def test_background_task_classification():
    from core.diagnostics import _classify_background_tasks

    ok, warnings = _classify_background_tasks({
        "hh_access": {"state": "няня: страница откликов доступна"},
        "tg_backfill": {"phase": "переподключение/догон истории"},
        "scheduler:job": {"phase": "проход закончен"},
        "other": {"state": "переподключение/догон истории"},
        "missing": {},
        "finished": {"state": "завершено"},
        "running": {"state": "running"},
    })
    assert ok == ["✓ finished", "✓ hh_access", "✓ running", "✓ job", "⟳ tg_backfill"]
    assert warnings == ["   ⚠️ missing: нет данных", "   ⚠️ other: переподключение/догон истории"]
