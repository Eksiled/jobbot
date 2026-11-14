"""#150 К3 (напоминание о брошенной анкете) и К4 (тень-заглушка в конце анкеты)."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from core import settings_menu
from core.config import Config
from core.onboard_form import FIELDS
from part_onboard import form_flow, remind_state
from part_onboard import form_state as fs

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)


def draft(**kw):
    base = {"updated_at": (NOW - 30 * H).isoformat()}
    base.update(kw)
    return base


def due(d, hour=12, after=24, qs=22, qe=9):
    return remind_state.due(d, NOW, after, hour, qs, qe)


def test_due_after_silence():
    assert due(draft())
    assert not due(draft(updated_at=(NOW - 23 * H).isoformat()))


def test_reminded_at_resets_clock():
    assert not due(draft(reminded_at=(NOW - 2 * H).isoformat()))
    assert due(draft(reminded_at=(NOW - 25 * H).isoformat()))


def test_quiet_hours_block():
    assert not due(draft(), hour=23)
    assert not due(draft(), hour=3)
    assert due(draft(), hour=9)


def test_off_redo_applied_skipped():
    assert not due(draft(remind_off=True))
    assert not due(draft(redo="a"))
    assert not due(draft(applied="a"))


def test_unreadable_time_is_unknown_not_fresh_and_warns_once(caplog):
    from part_onboard import remind_state as rs
    rs._warned.clear()
    d = draft(updated_at="не дата", id="x1")
    assert due(d)  # неизвестно ≠ «свежая»: напоминаем
    assert due(d)
    assert caplog.text.count("unreadable updated_at") == 1
    assert not due(draft(updated_at="не дата", id="x1", reminded_at=(NOW - 2 * H).isoformat()))  # ритм по reminded_at
    assert due({})


def test_naive_time_treated_as_utc():
    assert due(draft(updated_at=(NOW - 30 * H).replace(tzinfo=None).isoformat()))


class DB:
    def __init__(self):
        self.kv = {}

    def get_meta(self, k):
        return self.kv.get(k)

    def set_meta(self, k, v):
        self.kv[k] = v

    def delete_meta(self, k):
        self.kv.pop(k, None)


def make_ctx(draft_value=None):
    cfg = Config()
    cfg.general.timezone = "UTC"
    cfg.tg_outreach.autopilot_quiet_start = cfg.tg_outreach.autopilot_quiet_end = 0  # без тихих часов
    db = DB()
    if draft_value is not None:
        form_flow.save_draft(db, draft_value)
    bot = NS(send_message=AsyncMock())
    return NS(app=NS(cfg=cfg), db=db, notifier=NS(owner_id=5, bot=bot))


def fresh_draft():
    d = fs.new_draft({}, [], "", [], "cv.txt")
    d["field"] = FIELDS[0].key
    return d


def old_draft():
    d = fresh_draft()
    d["updated_at"] = (NOW - 30 * H).isoformat()
    return d


class FakeDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(form_flow, "datetime", FakeDatetime)
    form_flow.reset_state()
    yield
    form_flow.reset_state()


def test_tick_sends_and_marks():
    ctx = make_ctx(old_draft())
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_awaited_once()
    kb = ctx.notifier.bot.send_message.call_args.kwargs["reply_markup"]
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert data == [fs.CB_CONTINUE, fs.CB_REMIND_OFF]
    assert form_flow.load_draft(ctx.db)[1]["reminded_at"]
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_awaited_once()  # раз в сутки


def test_tick_without_draft_or_fresh_silent():
    ctx = make_ctx()
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_not_awaited()
    ctx = make_ctx(fresh_draft())
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_not_awaited()


def test_tick_quiet_hours_silent():
    ctx = make_ctx(old_draft())
    ctx.app.cfg.tg_outreach.autopilot_quiet_start = 11
    ctx.app.cfg.tg_outreach.autopilot_quiet_end = 13
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_not_awaited()


def test_tick_send_failure_not_marked(caplog):
    ctx = make_ctx(old_draft())
    ctx.notifier.bot.send_message.side_effect = RuntimeError("net")
    asyncio.run(form_flow.remind_tick(ctx))
    assert "reminded_at" not in form_flow.load_draft(ctx.db)[1]
    assert "Could not send the questionnaire reminder" in caplog.text


def test_tick_corrupt_draft_silent():
    ctx = make_ctx()
    ctx.db.set_meta(form_flow.DRAFT_KEY, "{oops")
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_not_awaited()


def test_tick_while_waiting_for_cv_silent():
    ctx = make_ctx(old_draft())
    form_flow._waiting[5] = 1
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_not_awaited()


def cb(data):
    return NS(data=data, answer=AsyncMock(), message=NS(answer=AsyncMock(), edit_reply_markup=AsyncMock()))


def test_remind_off_button_silences_and_shows_in_settings():
    ctx = make_ctx(old_draft())
    assert not form_flow.remind_is_off(ctx)
    c = cb(fs.CB_REMIND_OFF)
    asyncio.run(form_flow.on_callback(ctx, c))
    assert form_flow.remind_is_off(ctx)
    assert "Продолжить анкету" in c.message.answer.call_args.args[0]
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_not_awaited()


def test_remind_is_off_without_draft():
    assert not form_flow.remind_is_off(make_ctx())


def test_profiles_menu_shows_continue_only_when_reminders_off():
    import part_onboard
    ctx = make_ctx(old_draft())
    ctx.app.cfg.resumes = []

    def labels():
        c = NS(message=NS(edit_text=AsyncMock()), answer=AsyncMock())
        asyncio.run(part_onboard.profile_menu(ctx, c, "prof"))
        kb = c.message.edit_text.call_args.kwargs["reply_markup"]
        return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]

    assert ("📝 Продолжить анкету", fs.CB_CONTINUE) not in labels()
    form_flow.save_draft(ctx.db, remind_state.mark_off(old_draft()))
    assert ("📝 Продолжить анкету", fs.CB_CONTINUE) in labels()


# ---------------- К4 ----------------

def test_shadow_functions(monkeypatch):
    override = Mock()
    monkeypatch.setattr(settings_menu, "set_override", override)
    cfg = Config()
    assert settings_menu.tg_autopilot_mode(cfg) == "off"
    assert settings_menu.enable_tg_shadow(cfg) is True
    assert cfg.general.autopilot.tg_outreach_mode == "shadow"
    assert override.call_args_list[0].args == (["general", "autopilot", "tg_outreach_mode"], "shadow")
    assert settings_menu.enable_tg_shadow(cfg) is False  # уже тень
    cfg.general.autopilot.tg_outreach_mode = "on"
    assert settings_menu.enable_tg_shadow(cfg) is False  # «вкл» не понижаем
    assert cfg.general.autopilot.tg_outreach_mode == "on"


def test_cycle_and_legacy_flag(monkeypatch):
    monkeypatch.setattr(settings_menu, "set_override", Mock())
    cfg = Config()
    cfg.general.autopilot.tg_outreach = True
    assert settings_menu.tg_autopilot_mode(cfg) == "on"
    assert settings_menu.cycle_tg_autopilot(cfg) == "off"
    assert [settings_menu.cycle_tg_autopilot(cfg) for _ in range(3)] == ["shadow", "on", "off"]


def test_offer_shadow_only_when_off():
    ctx = make_ctx()
    message = NS(answer=AsyncMock())
    asyncio.run(form_flow._offer_shadow(ctx, message))
    assert "Включить тень" in str(message.answer.call_args)
    for mode in ("shadow", "on"):
        ctx.app.cfg.general.autopilot.tg_outreach_mode = mode
        message = NS(answer=AsyncMock())
        asyncio.run(form_flow._offer_shadow(ctx, message))
        message.answer.assert_not_awaited()


def test_shadow_button_enables(monkeypatch):
    monkeypatch.setattr(settings_menu, "set_override", Mock())
    ctx = make_ctx()
    c = cb(fs.CB_SHADOW)
    asyncio.run(form_flow.on_callback(ctx, c))
    assert ctx.app.cfg.general.autopilot.tg_outreach_mode == "shadow"
    assert "Тень включена" in c.message.answer.call_args.args[0]


def test_reminder_text_for_next_profile():
    ctx = make_ctx(old_draft())
    ctx.app.cfg.resumes = [NS(key="a")]
    asyncio.run(form_flow.remind_tick(ctx))
    text = ctx.notifier.bot.send_message.call_args.args[1]
    assert "не ищет" not in text and "нового профиля" in text


def test_first_profile_reminder_text():
    ctx = make_ctx(old_draft())
    ctx.app.cfg.resumes = []
    asyncio.run(form_flow.remind_tick(ctx))
    assert "не ищет" in ctx.notifier.bot.send_message.call_args.args[1]


def test_button_without_save_counts_as_activity(monkeypatch):
    ctx = make_ctx(old_draft())
    monkeypatch.setattr(form_flow.fs, "utcnow", lambda: NOW.isoformat())
    c = cb(fs.CB_CONTINUE)
    asyncio.run(form_flow.on_callback(ctx, c))
    assert form_flow.load_draft(ctx.db)[1]["updated_at"] == NOW.isoformat()
    asyncio.run(form_flow.remind_tick(ctx))
    ctx.notifier.bot.send_message.assert_not_awaited()
