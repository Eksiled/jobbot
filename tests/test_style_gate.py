"""Rule 4b (#150 К7г): unapproved style → manual replies warn, live autopilot does not send."""
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import User
from test_tg_outreach import context

import part_hh.runner as runner
import part_tg_outreach as outreach
from core import style_gate
from core.config import Config, Profile
from core.notify import Decision
from core.voice import Tone, style_record

TONE = Tone('neutral', 'short', 'none', 'vy', 'neutral', (), (), ())
APPROVED = style_record(TONE, '2026-11-15T00:00:00Z')


def approve(profile):
    profile.style = APPROVED
    return profile


def gate_ctx(*profiles, triage='go'):
    app = SimpleNamespace(cfg=Config(), profile=profiles[0],
                          profiles={f'p{i}': p for i, p in enumerate(profiles)})
    return SimpleNamespace(app=app, log=logging.getLogger('test'),
                           notifier=SimpleNamespace(triage=AsyncMock(return_value=triage), send=AsyncMock()))


@pytest.fixture(autouse=True)
def _no_opener():
    style_gate.set_menu_opener(None)
    yield
    style_gate.set_menu_opener(None)


def test_style_missing_follows_approved_tone():
    empty = Profile()
    assert style_gate.style_missing(gate_ctx(empty), empty)
    broken = Profile(style={'tone': 'broken', 'approved_at': 'x'})
    assert style_gate.style_missing(gate_ctx(broken), broken)
    approved = Profile(style=APPROVED)
    assert not style_gate.style_missing(gate_ctx(approved), approved)


def test_tone_is_shared_between_profiles():
    approved, new = Profile(style=APPROVED), Profile()
    ctx = gate_ctx(approved, new)
    assert style_gate.effective_tone(ctx, new) == TONE
    assert not style_gate.style_missing(ctx, new)
    lone = Profile()
    assert style_gate.effective_tone(gate_ctx(lone, Profile()), lone) is None


def test_broken_tone_record_is_not_silent(caplog):
    broken = Profile(style={'tone': {'formality': 'x'}, 'approved_at': 'x'})
    with caplog.at_level(logging.WARNING):
        assert style_gate.style_missing(gate_ctx(broken), broken)
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_ask_go_style_later():
    opener = AsyncMock()
    style_gate.set_menu_opener(opener)
    ctx = gate_ctx(Profile(), triage='go')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.GO
    assert [key for key, _ in ctx.notifier.triage.await_args.args[1]] == ['style', 'go', 'later']
    opener.assert_not_awaited()
    ctx.notifier.triage = AsyncMock(return_value='later')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.LATER
    opener.assert_not_awaited()
    ctx.notifier.send.assert_not_awaited()
    ctx.notifier.triage = AsyncMock(return_value='style')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.STYLE
    opener.assert_awaited_once()
    ctx.notifier.send.assert_awaited_once_with(style_gate.STYLE_RETRY_TEXT)


def test_ask_without_opener_sends_menu_button():
    ctx = gate_ctx(Profile(), triage='style')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.STYLE
    markup = ctx.notifier.send.await_args_list[0].kwargs['reply_markup']
    assert markup.inline_keyboard[0][0].callback_data == 'ostyle:menu'


def test_style_flow_registers_the_menu_opener():
    import part_onboard.style_flow as style_flow
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()), callback_query=SimpleNamespace(register=Mock()))
    style_flow.register(SimpleNamespace(notifier=SimpleNamespace(owner_id=1, dp=dp)))
    assert style_gate._menu_opener is style_flow.menu


def test_ask_menu_failure_warns_and_still_stops(caplog):
    style_gate.set_menu_opener(AsyncMock(side_effect=RuntimeError('boom')))
    ctx = gate_ctx(Profile(), triage='style')
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(style_gate.ask(ctx)) == style_gate.STYLE
    assert any('style menu' in r.message for r in caplog.records)
    ctx.notifier.send.assert_awaited_once()


def tg_ctx(monkeypatch, choice):
    ctx = context()
    ctx.notifier.triage = AsyncMock(return_value=choice)
    monkeypatch.setattr(outreach, '_prepare', AsyncMock(return_value=('entity', '@recruiter')))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    return ctx, deliver


def test_manual_tg_unapproved_go_sends_neutral(monkeypatch):
    ctx, deliver = tg_ctx(monkeypatch, 'go')
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.notifier.triage.assert_awaited_once()
    ctx.notifier.confirm.assert_awaited_once()
    assert deliver.await_args.kwargs['letter_variant'] == 'neutral'


@pytest.mark.parametrize('choice', ['style', 'later'])
def test_manual_tg_unapproved_style_stops(monkeypatch, choice):
    style_gate.set_menu_opener(AsyncMock())
    ctx, deliver = tg_ctx(monkeypatch, choice)
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.textgen.outreach_draft.assert_not_called()
    ctx.notifier.confirm.assert_not_awaited()
    deliver.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'pending' or ctx.db.row['outreach_status'] is None


def test_manual_tg_uses_tone_approved_on_another_profile(monkeypatch):
    ctx, deliver = tg_ctx(monkeypatch, 'go')
    approve(ctx.app.profile)
    other = Profile()
    other.headline = 'Recruiter'
    ctx.app.profile_for = lambda key: other
    ctx.app.profiles = {'a': ctx.app.profile, 'b': other}
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.notifier.triage.assert_not_awaited()
    assert deliver.await_args.kwargs['letter_variant'] == 'tone'
    assert ctx.textgen.outreach_draft.call_args.kwargs['tone'] == TONE


@pytest.mark.parametrize('choice, drafted', [('go', True), ('later', False), ('style', False)])
def test_mail_task_warns_on_unapproved_style(monkeypatch, choice, drafted):
    style_gate.set_menu_opener(AsyncMock())
    ctx, _ = tg_ctx(monkeypatch, choice)
    ctx.db.row['apply_method'] = 'email'
    asyncio.run(outreach.mail_task(ctx, 1))
    ctx.notifier.triage.assert_awaited_once()
    assert bool(ctx.textgen.outreach_draft.called) is drafted


def test_manual_tg_approved_has_no_warning(monkeypatch):
    ctx, deliver = tg_ctx(monkeypatch, 'go')
    approve(ctx.app.profile)
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.notifier.triage.assert_not_awaited()
    assert deliver.await_args.kwargs['letter_variant'] == 'tone'


def autopilot_ctx(monkeypatch):
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.app.cfg.tg_outreach.autopilot_style_notice_hours = 24
    ctx.db.tg_outreach_autopilot_candidates = lambda *a, **kw: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    return ctx, deliver


def test_live_autopilot_unapproved_does_not_send(monkeypatch, caplog):
    ctx, deliver = autopilot_ctx(monkeypatch)
    status = ctx.db.row['outreach_status']
    with caplog.at_level(logging.WARNING):
        asyncio.run(outreach.autopilot_tick(ctx))
    deliver.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()
    assert ctx.db.row['outreach_status'] == status
    assert any('стиль писем не одобрен' in r.getMessage() for r in caplog.records)


def test_autopilot_style_notice_once_per_interval(monkeypatch):
    ctx, deliver = autopilot_ctx(monkeypatch)
    asyncio.run(outreach.autopilot_tick(ctx))
    ctx.notifier.send.assert_awaited_once()
    assert ctx.notifier.send.await_args.args[0] == style_gate.AUTOPILOT_NOTICE_TEXT
    assert ctx.notifier.send.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'ostyle:menu'
    asyncio.run(outreach.autopilot_tick(ctx))
    ctx.notifier.send.assert_awaited_once()
    ctx.db.set_meta(outreach.STYLE_NOTICE_KEY, (datetime.now(UTC) - timedelta(hours=25)).isoformat())
    asyncio.run(outreach.autopilot_tick(ctx))
    assert ctx.notifier.send.await_count == 2
    deliver.assert_not_awaited()


def test_autopilot_style_notice_bad_stamp_warns_and_resends(monkeypatch, caplog):
    ctx, _ = autopilot_ctx(monkeypatch)
    ctx.db.set_meta(outreach.STYLE_NOTICE_KEY, 'garbage')
    with caplog.at_level(logging.WARNING):
        asyncio.run(outreach.autopilot_tick(ctx))
    ctx.notifier.send.assert_awaited_once()
    assert any(outreach.STYLE_NOTICE_KEY in r.getMessage() for r in caplog.records)


def test_live_autopilot_approved_sends(monkeypatch):
    ctx, deliver = autopilot_ctx(monkeypatch)
    approve(ctx.app.profile)
    asyncio.run(outreach.autopilot_tick(ctx))
    deliver.assert_awaited_once()
    assert deliver.await_args.kwargs['letter_variant'] == 'tone'


def test_shadow_autopilot_is_not_gated(monkeypatch):
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'shadow'
    shadow = AsyncMock()
    monkeypatch.setattr(outreach, '_shadow_tick', shadow)
    monkeypatch.setattr(outreach, '_can_send', lambda _ctx: True)
    asyncio.run(outreach.autopilot_tick(ctx))
    shadow.assert_awaited_once()


def hh_ctx(profile, choice):
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(return_value=Decision('send', 'Draft')),
                         triage=AsyncMock(return_value=choice))
    db = SimpleNamespace(hh_get=Mock(return_value={}), hh_save_cover_draft=Mock(return_value=True))
    return SimpleNamespace(notifier=nf, db=db, log=logging.getLogger('test'),
                           app=SimpleNamespace(cfg=Config(), profile_for=lambda key: profile),
                           textgen=SimpleNamespace(cover_letter=Mock(return_value='Draft')))


def run_hh(ctx, monkeypatch):
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    return asyncio.run(runner.run_apply_dialog(ctx, vac_id='1', url='url', title='Role', decide_card='',
                                               triage_card=None, include_decide=False, text='vacancy'))


@pytest.mark.parametrize('choice, expected', [('go', 'submit'), ('style', 'style'), ('later', 'style')])
def test_manual_hh_unapproved(monkeypatch, choice, expected):
    style_gate.set_menu_opener(AsyncMock())
    ctx = hh_ctx(Profile(), choice)
    outcome = run_hh(ctx, monkeypatch)
    ctx.notifier.triage.assert_awaited_once()
    assert outcome.action == expected
    if expected == 'style':
        ctx.textgen.cover_letter.assert_not_called()
        ctx.db.hh_save_cover_draft.assert_not_called()
    else:
        ctx.db.hh_save_cover_draft.assert_called_once_with('1', 'Draft', variant='neutral')


def test_manual_hh_approved_has_no_warning(monkeypatch):
    ctx = hh_ctx(Profile(style=APPROVED), 'go')
    assert run_hh(ctx, monkeypatch).action == 'submit'
    ctx.notifier.triage.assert_not_awaited()
